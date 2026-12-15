# -*- coding: utf-8 -*-
"""限速器：小时配额（按集）+ 曲间抖动 + 风控冷却 + 熔断。

为什么不复用上游：
- 844704781 的 `-s` 是 0.5~5s/曲，均值 2.75s ≈ 1300 曲/h，是它自己 README
  写的 400/h 封控线的 3 倍多 —— 「开了慢速还是被风控」是算得出来的必然。
- Next 版是「撞到风控才停」，属于事后补救。

配额口径统一为**集**：`acquire()` 每集调用一次。抖动（默认 9~16s，均值
12.5s）本身就是约 288 集/h 的硬上限，配额闸（默认 300）是兜底而不是主约束，
调小 gap 时才由它接管。

这里的顺序是：先等冷却 → 再抖一下 → 再查小时配额，三步都过才放行。
单进程串行调用，天然并发 1，不需要锁。
"""
from __future__ import annotations

import random
import time
from collections import deque

from .errors import CircuitOpenError, RiskControlError

WINDOW = 3600.0          # 配额统计的滑动窗口（秒）
DEFAULT_PER_HOUR = 300   # 单位是「集」；9~16s 抖动本身就是约 288 集/h 的硬上限
DEFAULT_GAP = (9.0, 16.0)
DEFAULT_COOLDOWN = (60.0, 75.0)   # 命中风控后停 60~75 分钟（分钟数）
MAX_RISK_STREAK = 3

# 熔断后拉闸多久（分钟）。第一次 4 小时，之后每次翻倍，封顶一天。
# 为什么不是「冷却一次 60 分钟就接着试」：连续命中说明账号或出口 IP 已被
# 打上标记，这种惩罚是按小时甚至按天计的。折中按小时试一次，比每 5 分钟
# 送一次人头好——后者只会让标记越积越重。
DEFAULT_TRIP_COOLDOWN = 240.0
MAX_TRIP_MINUTES = 1440.0


def fmt_span(minutes: float) -> str:
    """「4 小时」/「66 分钟」：日志和推送文案共用。

    分界放在 2 小时是刻意的：冷却通常 60~75 分钟，写成「1.1 小时」既不直观
    也不方便心算；超过两小时才换成小时。
    """
    minutes = max(0.0, float(minutes))
    if minutes >= 120:
        hours = minutes / 60.0
        return f"{hours:.1f}".rstrip("0").rstrip(".") + " 小时"
    return f"{minutes:.0f} 分钟"


class RateLimiter:
    """串行节流器。`acquire()` 在允许发下一个请求前阻塞。"""

    def __init__(self, per_hour: int = DEFAULT_PER_HOUR,
                 gap: tuple[float, float] = DEFAULT_GAP,
                 cooldown_min: tuple[float, float] = DEFAULT_COOLDOWN,
                 max_risk_streak: int = MAX_RISK_STREAK,
                 trip_cooldown_min: float = DEFAULT_TRIP_COOLDOWN,
                 *, clock=time.time, sleeper=time.sleep,
                 rng: random.Random | None = None):
        self.per_hour = max(1, int(per_hour))
        self.gap = gap
        self.cooldown_min = cooldown_min
        self.max_risk_streak = max(1, int(max_risk_streak))
        self.trip_cooldown_min = float(trip_cooldown_min or DEFAULT_TRIP_COOLDOWN)
        self._clock = clock
        self._sleep = sleeper
        self._rng = rng or random.Random()

        self._stamps: deque[float] = deque()
        self._cooldown_until = 0.0
        self._trip_until = 0.0
        self._trip_count = 0
        self._risk_streak = 0
        self.served = 0          # 已放行的请求数
        self.waited = 0.0        # 累计等待秒数
        # 进入/离开「冷却 / 配额等待」时的通知（Web 用来把状态条从「下载中」
        # 改成「冷却中」，而不是让界面停在某一集上一直骗人）。
        self.on_phase = None

    # ---- 主路径 ----
    def acquire(self) -> float:
        """等到可以发下一个请求；返回本次等待秒数。"""
        slept = 0.0

        # 1) 风控冷却期：整批停住，不要「慢慢试」
        now = self._clock()
        if now < self._cooldown_until:
            self._emit_phase("cooling")
            slept += self._nap(self._cooldown_until - now)

        # 2) 曲间抖动：固定间隔的流量特征太明显
        low, high = self.gap
        if high > 0:
            slept += self._nap(self._rng.uniform(low, high))

        # 3) 小时配额：滑出窗口的请求才释放名额
        while True:
            now = self._clock()
            while self._stamps and now - self._stamps[0] >= WINDOW:
                self._stamps.popleft()
            if len(self._stamps) < self.per_hour:
                break
            # 睡到最早那笔请求滑出窗口，再多给 1s 抖动避免整点齐发。
            # 和风控冷却分开报：配额等待没有 cooldown_left_sec，界面上要是
            # 也写「冷却中 · 还有 0 分钟」，等于换了个姿势骗人。
            self._emit_phase("quota")
            need = WINDOW - (now - self._stamps[0]) + 1.0
            slept += self._nap(max(need, 1.0))

        self._stamps.append(self._clock())
        self.served += 1
        self.waited += slept
        self._emit_phase("downloading")

        # 单次等待超过 5 分钟视为跨窗口，值得打一行日志让用户知道在等什么
        return slept

    # ---- 风控反馈 ----
    def penalize(self, reason: str = "") -> float:
        """命中风控：冷却 + 连续计数。返回冷却秒数。

        连续第 `max_risk_streak` 次命中时**拉闸**：先落一段长冷却
        （`trip_cooldown_min`，每次翻倍、封顶一天），再抛 CircuitOpenError。
        顺序很重要——只抛异常不设冷却的话，调用方退出后下一轮会立刻再发一次
        请求（自动调度 5 分钟一轮），风控标记越刷越重，这也是「连续 48 次」
        的来历：熔断本身没拦住任何东西，只是把计数一路加上去了。
        """
        self._risk_streak += 1
        if self._risk_streak >= self.max_risk_streak:
            minutes = self.trip()
            raise CircuitOpenError(self.trip_message(reason, minutes))

        low, high = self.cooldown_min
        seconds = self._rng.uniform(low, high) * 60.0
        self._cooldown_until = max(self._cooldown_until, self._clock() + seconds)
        return seconds

    def trip(self, reason: str = "") -> float:
        """拉闸：落一段长冷却，返回本次闸门分钟数。**不抛异常**。

        时长按次数翻倍（4h → 8h → 16h → 封顶 24h）：第一次可能是节奏问题，
        第二次基本就是账号/IP 被打标了，得给足时间让标记冷下来。
        """
        self._trip_count += 1
        factor = 2 ** min(self._trip_count - 1, 4)
        minutes = min(self.trip_cooldown_min * factor, MAX_TRIP_MINUTES)
        self._trip_until = max(self._trip_until,
                               self._clock() + minutes * 60.0)
        # 闸门内 acquire() 也会等（兜底：万一调用方没看闸门），
        # 但正常情况下外壳看到 tripped 就该直接收工，不该坐着等到天亮。
        self._cooldown_until = max(self._cooldown_until, self._trip_until)
        # 计数归零：闸门结束后从零重数，否则一放行就立刻又熔断。
        self._risk_streak = 0
        return minutes

    def trip_message(self, reason: str = "", minutes: float | None = None) -> str:
        """给人看的一句话：几点能再试、还要等多久、为什么。

        `minutes` 不传就按闸门剩余时间算——跨进程接回来的闸门只知道
        「到几点为止」，说「还需等待」比编一个「已停手 N」准确。
        """
        span = fmt_span(minutes if minutes is not None
                        else (self._trip_until - self._clock()) / 60.0)
        when = time.strftime("%m-%d %H:%M",
                             time.localtime(self._trip_until or time.time()))
        why = f"（{reason}）" if reason else ""
        return (f"连续 {self.max_risk_streak} 次命中风控{why}，"
                f"{when} 之后才可重试（还需 {span}）。"
                f"现在重试只会加深风控标记——建议改到夜间再跑，"
                f"并检查 device_info 是否为真实浏览器采集。")

    def mark_ok(self) -> None:
        """一次正常请求：清掉连续计数（离散命中不该累积成熔断）。"""
        self._risk_streak = 0

    # ---- 闸门 ----
    def restore_trip(self, until: float) -> None:
        """承接别的进程落下的闸门（loop 模式每轮都是新进程）。

        不接的话，`loop` 模式里 30 分钟后的新进程会把闸门忘干净，
        又老老实实去挨一次风控——退避等于没有。
        """
        if until > self._trip_until:
            self._trip_until = float(until)
        if self.tripped:
            self._cooldown_until = max(self._cooldown_until, self._trip_until)

    def reset_trip(self) -> None:
        """人工续跑：闸门与计数一起清零（换了 Cookie / 修了 device_info 时用）。"""
        self._trip_until = 0.0
        self._cooldown_until = 0.0
        self._trip_count = 0
        self._risk_streak = 0

    @property
    def trip_until(self) -> float:
        return self._trip_until

    @property
    def tripped(self) -> bool:
        return self._clock() < self._trip_until

    @property
    def trip_left(self) -> float:
        return max(0.0, self._trip_until - self._clock())

    # ---- 观测 ----
    @property
    def risk_streak(self) -> int:
        return self._risk_streak

    @property
    def in_cooldown(self) -> bool:
        return self._clock() < max(self._trip_until, self._cooldown_until)

    def stats(self) -> dict:
        # 「本小时用了多少」必须现数窗口里的时间戳，不能拿 `served`：
        # `served` 是进程启动以来的累计值，挂在 NAS 上跑两天就是一万多集，
        # 界面上「本小时 4823 / 300」直接把人吓一跳（而且条永远是满的）。
        # 这里不裁剪 `_stamps`：只在 acquire() 里 pop 是刻意的（省一次遍历），
        # 统计时按时间过滤即可，反正长度不超过 per_hour。
        now = self._clock()
        in_window = [t for t in self._stamps if now - t < WINDOW]
        used = len(in_window)
        # 小时配额满时，窗口里最早那笔滑出去还要多久。前端拿它显示
        # 「配额等待 · 约 X 后继续」；没满就是 0。
        quota_wait = (max(0.0, WINDOW - (now - in_window[0]))
                      if used >= self.per_hour and in_window else 0.0)
        return {
            "served": self.served,
            "window_used": used,
            "window_sec": int(WINDOW),
            "quota_wait_sec": round(quota_wait, 1),
            "waited_sec": round(self.waited, 1),
            "per_hour": self.per_hour,
            "gap": self.gap,
            "risk_streak": self._risk_streak,
            "in_cooldown": self.in_cooldown,
            "cooldown_left_sec": round(max(0.0, self._cooldown_until
                                           - self._clock()), 1),
            "tripped": self.tripped,
            "trip_left_sec": round(self.trip_left, 1),
            "trip_count": self._trip_count,
        }

    def _emit_phase(self, phase: str) -> None:
        cb = self.on_phase
        if cb is None:
            return
        try:
            cb(phase)
        except Exception:       # noqa: BLE001 - 界面提示失败不该打断下载
            pass

    def _nap(self, seconds: float) -> float:
        if seconds <= 0:
            return 0.0
        self._sleep(seconds)
        return seconds


def classify(exc: BaseException) -> str:
    """把异常映射成任务状态，避免上层写一长串 isinstance。"""
    if isinstance(exc, CircuitOpenError):
        return "circuit"
    if isinstance(exc, RiskControlError):
        return "risk"
    if isinstance(exc, Exception) and getattr(exc, "category", "") == "auth":
        return "forbidden"
    if getattr(exc, "retryable", False):
        return "retry"
    return "failed"
