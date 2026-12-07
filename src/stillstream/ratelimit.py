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


class RateLimiter:
    """串行节流器。`acquire()` 在允许发下一个请求前阻塞。"""

    def __init__(self, per_hour: int = DEFAULT_PER_HOUR,
                 gap: tuple[float, float] = DEFAULT_GAP,
                 cooldown_min: tuple[float, float] = DEFAULT_COOLDOWN,
                 max_risk_streak: int = MAX_RISK_STREAK,
                 *, clock=time.time, sleeper=time.sleep,
                 rng: random.Random | None = None):
        self.per_hour = max(1, int(per_hour))
        self.gap = gap
        self.cooldown_min = cooldown_min
        self.max_risk_streak = max_risk_streak
        self._clock = clock
        self._sleep = sleeper
        self._rng = rng or random.Random()

        self._stamps: deque[float] = deque()
        self._cooldown_until = 0.0
        self._risk_streak = 0
        self.served = 0          # 已放行的请求数
        self.waited = 0.0        # 累计等待秒数

    # ---- 主路径 ----
    def acquire(self) -> float:
        """等到可以发下一个请求；返回本次等待秒数。"""
        slept = 0.0

        # 1) 风控冷却期：整批停住，不要「慢慢试」
        now = self._clock()
        if now < self._cooldown_until:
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
            # 睡到最早那笔请求滑出窗口，再多给 1s 抖动避免整点齐发
            need = WINDOW - (now - self._stamps[0]) + 1.0
            slept += self._nap(max(need, 1.0))

        self._stamps.append(self._clock())
        self.served += 1
        self.waited += slept

        # 单次等待超过 5 分钟视为跨窗口，值得打一行日志让用户知道在等什么
        return slept

    # ---- 风控反馈 ----
    def penalize(self, reason: str = "") -> float:
        """命中风控：冷却 + 连续计数。返回冷却秒数。

        第 3 次连续命中抛 CircuitOpenError —— 这是「今晚别下了」的信号，
        上层应该保存进度后退出，而不是继续重试。
        """
        self._risk_streak += 1
        if self._risk_streak >= self.max_risk_streak:
            raise CircuitOpenError(
                f"连续 {self._risk_streak} 次命中风控（{reason}），本轮停止。"
                "建议改到夜间再跑，并检查 device_info 是否为真实浏览器采集。")

        low, high = self.cooldown_min
        seconds = self._rng.uniform(low, high) * 60.0
        self._cooldown_until = self._clock() + seconds
        return seconds

    def mark_ok(self) -> None:
        """一次正常请求：清掉连续计数（离散命中不该累积成熔断）。"""
        self._risk_streak = 0

    # ---- 观测 ----
    @property
    def risk_streak(self) -> int:
        return self._risk_streak

    @property
    def in_cooldown(self) -> bool:
        return self._clock() < self._cooldown_until

    def stats(self) -> dict:
        return {
            "served": self.served,
            "waited_sec": round(self.waited, 1),
            "per_hour": self.per_hour,
            "gap": self.gap,
            "risk_streak": self._risk_streak,
            "in_cooldown": self.in_cooldown,
            "cooldown_left_sec": round(max(0.0, self._cooldown_until - self._clock()), 1),
        }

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
