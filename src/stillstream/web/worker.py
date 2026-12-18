# -*- coding: utf-8 -*-
"""Web 形态的后台下载器。

一个进程里只有**一个** worker 线程在下载——这不是省事，是必要条件：
并发下载会同时吃掉多份配额，风控信号也会混在一起，分不清是哪本专辑触发的。

Web 请求线程只读状态和写「暂停/开始」这类标志，碰不到下载逻辑：

    HTTP 线程 ──快照读──> Worker._state
              ──置位───> _stop_evt / _paused / job.state='paused'

「暂停」走的是任务库状态（和命令行 `stillstream pause` 同一条路径），所以浏览器关掉
也不影响；「停止」额外置 `_stop_evt`，让 autopilot 不再开下一轮。
"""
from __future__ import annotations

import threading
import time
from collections import deque
from pathlib import Path

from ..adapters.source_pc import PcSource
from ..config import config_write_path, load_config
from ..disk import is_full as disk_full
from ..errors import AuthError, XmdError
from ..net import HttpClient
from ..pipeline import RunOutcome, heal_jobs, run_targets
from ..ratelimit import RateLimiter, fmt_span
from ..schedule import normalize_window, window_status
from ..naming import safe_name
from ..notify import Notifier, warn_if_silent
from ..runner import MAX_TRIES, TrackBudget
from ..store import Store


class Worker:
    """后台下载线程 + 可读状态。整个进程只实例化一个。"""

    def __init__(self, config_path: str | Path | None = None,
                 log_limit: int = 800,
                 default_autopilot: bool | None = None):
        self.config_path = (str(config_path) if config_path
                            else str(config_write_path()))
        # CLI 的 --no-autostart 要能压过 config，而不是改用户的配置文件
        self._autopilot_default = default_autopilot
        self._lock = threading.RLock()
        # 启动专用互斥锁：把「检查是否在跑 → 整理队列 → 建线程 → start」
        # 整体串行。没有它，两个并发的 /api/run 都能通过 `if self.running`，
        # 各起一条下载线程，self._thread 只记住后一条，第一条从此脱离控制。
        self._start_lock = threading.Lock()
        self._stop_evt = threading.Event()   # 停止（不再自动开下一轮）
        self._wake = threading.Event()       # 唤醒自动模式的等待
        self._paused = False
        self._thread: threading.Thread | None = None
        self._logs: deque[tuple[int, float, str]] = deque(maxlen=log_limit)
        self._seq = 0
        self._autopilot = False
        self._mode = "single"                # single | queue
        self._album_id = ""
        # 线程每轮读这两个字段：暂停中再次 start(album_id) 改的是「下一轮跑谁」，
        # 不能只改 self._album_id（旧实现里传进来的参数被整段忽略）。
        self._run_album: str | None = None
        self._run_limit: int | None = None
        self._started_at = 0.0
        self._total_started = 0.0
        self._tally = {"done": 0, "skipped": 0, "failed": 0, "forbidden": 0}
        self._current = {"album_id": "", "album_title": "", "index": 0,
                         "track_title": "", "pos": 0, "total": 0, "cover": "",
                         "phase": "downloading"}
        self._limiter: RateLimiter | None = None
        self._limiter_key: tuple | None = None
        self._trip_logged = 0.0          # 上一次为哪个闸门打过日志（防刷屏）
        self._stop_logged = ("", 0.0)    # 上一条 [stop] 与其时间（同类不重复刷）
        self._warned_no_tls = False      # 「没装 curl_cffi」只提示一次
        self._budget: TrackBudget | None = None
        self._http: HttpClient | None = None
        self._last = ""
        # 登录态失效（AuthError）时记下原因：任务页据此给一条带「去更新
        # Cookie」按钮的提示条；换好 Cookie 或下一轮真的下成功就清掉。
        self._auth_error = ""
        # 下载时段状态：{window, allowed, next_change}
        self._window_state = {"window": "", "allowed": True, "next_change": 0.0}

    # ---- 日志 ----
    def log(self, message: str) -> None:
        text = str(message).rstrip()
        if not text:
            return
        with self._lock:
            self._seq += 1
            self._logs.append((self._seq, time.time(), text))
            self._last = text
        # 同时写 stdout：docker logs 里也要能看到，排查问题不能只靠网页
        print(text, flush=True)

    def logs_since(self, seq: int) -> tuple[list[dict], int]:
        with self._lock:
            rows = [{"seq": s, "ts": t, "text": m}
                    for s, t, m in self._logs if s > int(seq)]
            return rows, self._seq

    @property
    def log_seq(self) -> int:
        """当前日志序号，给「数据变没变」的指纹用。"""
        with self._lock:
            return self._seq

    # ---- 状态 ----
    @property
    def running(self) -> bool:
        return bool(self._thread and self._thread.is_alive())

    @property
    def paused(self) -> bool:
        """线程还活着但停在暂停分支。单任务「开始」要据此判断是不是「忙」。"""
        return self._paused

    @property
    def tripped(self) -> bool:
        """限速器闸门还落着（自动模式下线程活着但两轮之间不干活）。"""
        limiter = self._limiter
        return bool(limiter is not None and limiter.tripped)

    def clear_auth_error(self) -> None:
        """换过 Cookie / 重新登录后调用：把旧的「登录态失效」提示清掉。"""
        with self._lock:
            self._auth_error = ""

    def status(self) -> dict:
        with self._lock:
            limiter = self._limiter
            budget = self._budget
            current = dict(self._current)
            if limiter is not None and limiter.tripped:
                # 熔断时线程可能在自动模式的等待里，_current 还停在上一集：
                # 不改 phase 的话界面会一直挂着绿色「下载中」。
                current["phase"] = "tripped"
            snapshot = {
                "running": self.running,
                "paused": self._paused,
                "autopilot": self._autopilot,
                "mode": self._mode,
                "current": current,
                "tally": dict(self._tally),
                "started_at": self._started_at,
                "last": self._last,
                "http_calls": getattr(self._http, "request_count", 0),
                "auth_error": self._auth_error,
                "schedule": dict(self._window_state),
            }
        stats = limiter.stats() if limiter else None
        snapshot["quota"] = stats
        snapshot["budget"] = budget.brief() if budget else None
        return snapshot

    # ---- 控制 ----
    def start(self, album_id: str | None = None, limit: int | None = None,
              *, autopilot: bool | None = None,
              reset_risk: bool = False,
              resume_others: bool = True) -> tuple[bool, str]:
        """`reset_risk` 只给手动点「开始」用：清掉风控闸门。

        自动调度重开时不能清——那等于把退避机制关掉。

        `resume_others=False` 是「只开始这一个任务」：别的暂停/失败任务
        保持原样。默认的「全部开始」才把它们一起接回来。
        """
        # 整个「检查 → 整理队列 → 建线程 → start」序列必须串行。前端按钮
        # disabled 只挡得住同一页重复点击，挡不住并发 HTTP 请求（双击、
        # 多标签、网络重试）；锁在 _start_locked 里完成，这里只做门禁。
        with self._start_lock:
            return self._start_locked(
                album_id, limit, autopilot=autopilot,
                reset_risk=reset_risk, resume_others=resume_others)

    def _start_locked(self, album_id: str | None = None,
                      limit: int | None = None, *,
                      autopilot: bool | None = None,
                      reset_risk: bool = False,
                      resume_others: bool = True) -> tuple[bool, str]:
        """原 start() 方法体；调用方必须持有 self._start_lock。"""
        if self.running:
            if not self._paused:
                # 熔断时自动模式的线程还活着，只是停在两轮之间的等待里；
                # 界面这时把「开始下载」留成可点（用来手动清闸门）。原先
                # 走到这里只会回「已经在跑了」，按钮等于白给。
                if (reset_risk and self._limiter is not None
                        and self._limiter.tripped):
                    with self._lock:
                        if album_id:
                            self._mode = "single"
                            self._album_id = album_id
                            self._run_album = album_id
                            if autopilot is None:
                                autopilot = False
                            self._current.update({
                                "album_id": album_id, "album_title": "",
                                "index": 0, "track_title": "", "pos": 0,
                                "total": 0, "cover": "",
                                "phase": "downloading"})
                        else:
                            self._mode = "queue"
                            self._album_id = ""
                            self._run_album = None
                        self._run_limit = limit
                        self._budget = TrackBudget(limit)
                        if autopilot is not None:
                            self._autopilot = bool(autopilot)
                    self._clear_risk_gate()
                    self._write_run_state("running")
                    self._wake.set()
                    return True, "已清掉风控闸门，继续下载"
                return False, "已经在跑了"
            # 自动模式（容器）下线程还活着，只是停在暂停分支：唤醒它继续。
            # 必须先整理队列、把下一轮目标 / 预算 / phase 全配好，最后才清
            # `_paused` 并 set `_wake`——否则线程 5 秒轮询正好醒来，会读到
            # 旧的 `_run_album=None`，把用户只想跑的那一张变成整条队列。
            stale, resumed, retried, fixed = self._prepare_queue(resume_others)
            if reset_risk:
                self._clear_risk_gate()
            with self._lock:
                if album_id:
                    # 暂停中点单任务「开始」：只跑这一张，不把整条队列放出来
                    # （旧实现只清 _paused，传进来的 album_id / limit /
                    # autopilot 全被忽略，自动模式机器上会顺手跑完整个队列）。
                    self._mode = "single"
                    self._album_id = album_id
                    self._run_album = album_id
                    if autopilot is None:
                        autopilot = False
                    self._current.update({
                        "album_id": album_id, "album_title": "",
                        "index": 0, "track_title": "", "pos": 0, "total": 0,
                        "cover": "", "phase": "downloading"})
                else:
                    self._mode = "queue"
                    self._album_id = ""
                self._run_limit = limit
                # 和全新启动同口径：这次点「开始」带的 limit 就是本次预算；
                # 旧实现只有 limit 非空才重建，暂停时留着的旧余额（可能已经
                # 用完）会把新点的单任务「开始」直接拦下。
                self._budget = TrackBudget(limit)
                if autopilot is not None:
                    self._autopilot = bool(autopilot)
                self._stop_evt.clear()
                self._paused = False
            self._write_run_state("running")
            self._wake.set()
            self.log("[pause] 已继续。")
            return True, _with_extra("已继续", stale, resumed, retried, fixed)
        stale, resumed, retried, fixed = self._prepare_queue(resume_others)
        # 队列是空的就别起线程：起了也是 0.2 秒后自己结束，
        # 界面上看起来就是「点了开始什么也没发生」。
        if not album_id and not self._has_pending():
            stuck_jobs, stuck_tracks = self._stuck_summary()
            if stuck_jobs:
                # 这是「点了开始还是没反应」最常见的来源：失败集撞满重试
                # 上限后既不会自己再试，也说不清为什么不动。给一条能点的出路。
                return False, (f"队列里只剩 {stuck_jobs} 个任务的 {stuck_tracks} 集"
                               "待重试（都已撞满重试上限），点「全部重试」清零后再跑")
            return False, "队列里没有待下载的任务，先在上面识别并加入专辑"
        cfg = load_config(self.config_path)
        if reset_risk:
            self._clear_risk_gate()
        # 点「开始」是最该说清「出事不会通知你」的时刻；每进程只提示一次
        warn_if_silent(cfg, self.log)
        self._paused = False
        self._stop_evt.clear()
        self._wake.clear()
        if autopilot is None:
            autopilot = (self._autopilot_default if self._autopilot_default
                         is not None else cfg.auto_start)
        self._autopilot = bool(autopilot)
        self._mode = "single" if album_id else "queue"
        self._album_id = album_id or ""
        self._run_album = album_id
        self._run_limit = limit
        # 「本次上限」是整轮运行的余额，跨专辑、跨自动调度的每一轮共享。
        # 每轮 autopilot 重新给满额的话，用户填的 1 会变成每 30 分钟 1 集。
        self._budget = TrackBudget(limit)
        self._started_at = time.time()
        self._total_started = 0.0
        with self._lock:
            self._tally = {"done": 0, "skipped": 0, "failed": 0, "forbidden": 0}
            self._current = {"album_id": album_id or "", "album_title": "",
                             "index": 0, "track_title": "", "pos": 0,
                             "total": 0, "cover": "", "phase": "downloading"}
        self._thread = threading.Thread(
            target=self._run, name="stillstream-worker", daemon=True)
        self._write_run_state("running")
        self._thread.start()
        base = ("开始下载队列" if not album_id else f"开始下载 {album_id}")
        return True, _with_extra(base, stale, resumed, retried, fixed)

    def _prepare_queue(self, resume_others: bool = True
                       ) -> tuple[int, int, int, int]:
        """启动前把队列整理到能跑的状态，返回 (接回孤儿, 恢复暂停, 重试失败, 修复风控误伤)。

        具体怎么整理在 `pipeline.heal_jobs`，这里只是选策略：网页的「开始
        下载」＝「把队列跑起来」，所以 running / paused / failed 三者都接回。
        单任务「开始」只接孤儿（`resume_others=False`）——点一张专辑的
        「开始」不该把用户特意暂停的其它任务一起放出来。
        （命令行那边有独立的 `stillstream resume`，所以只接孤儿。）
        """
        try:
            cfg = load_config(self.config_path)
            with Store(cfg.data_dir / "tasks.db") as store:
                healed = heal_jobs(store, resume_paused=resume_others,
                                   retry_failed=resume_others,
                                   max_tries=MAX_TRIES)
        except Exception as e:      # noqa: BLE001 - 整理失败不该拦住启动
            self.log(f"[warn] 整理队列失败：{e}")
            return 0, 0, 0, 0
        if healed.stale:
            self.log(f"[warn] 接回 {healed.stale} 个上次中断的任务"
                     "（状态卡在「下载中」）")
        if healed.recovered:
            self.log(f"[warn] 修复 {healed.recovered} 集：风控误伤的重试次数已归零")
        return healed.stale, healed.resumed, healed.retried, healed.recovered

    def _has_pending(self) -> bool:
        """队列里还有「真能下」的集吗。

        只看 `job.state='pending'` 是不够的：失败集撞满重试上限后，任务被
        接回 pending 也一集都下不了，线程起来 0.2 秒就结束——用户看到的就是
        「点了开始，什么也没发生」。

        「没有待下的集、但也没有失败集」仍算有活：那种任务停在「音频都下完了
        还没归档」的中间态，跑一轮能把它收尾成 done。
        """
        try:
            cfg = load_config(self.config_path)
            with Store(cfg.data_dir / "tasks.db") as store:
                for job in store.jobs(("pending",)):
                    counts = store.counts(job["album_id"])
                    if counts.get("pending") or not counts.get("failed"):
                        return True
                return False
        except Exception:       # noqa: BLE001
            return True         # 查不出来就别拦着用户

    def _stuck_summary(self) -> tuple[int, int]:
        """(只剩待重试的任务数, 其中的集数)：给「点了没反应」一句人话。"""
        jobs = tracks = 0
        try:
            cfg = load_config(self.config_path)
            with Store(cfg.data_dir / "tasks.db") as store:
                for state in ("pending", "failed"):
                    for job in store.jobs((state,)):
                        counts = store.counts(job["album_id"])
                        if counts.get("failed") and not counts.get("pending"):
                            jobs += 1
                            tracks += counts["failed"]
        except Exception:       # noqa: BLE001
            return 0, 0
        return jobs, tracks

    # ---- 运行状态（落库，重启后要知道上次是谁喊停的） ----
    RUN_STATE_KEY = "run_state"

    def _write_run_state(self, value: str) -> None:
        """把「现在是谁让它在跑/停」写进任务库。

        内存标志一重启就没了，而 `[web] auto_start` 又会自己开跑——
        用户「我明明暂停过」的体感就是这么来的。
        """
        try:
            cfg = load_config(self.config_path)
            with Store(cfg.data_dir / "tasks.db") as store:
                store.set_flag(self.RUN_STATE_KEY, value)
        except Exception as e:      # noqa: BLE001 - 记状态失败不该拦住下载
            self.log(f"[warn] 记录运行状态失败：{e}")

    def run_state(self) -> str:
        try:
            cfg = load_config(self.config_path)
            with Store(cfg.data_dir / "tasks.db") as store:
                return store.get_flag(self.RUN_STATE_KEY, "")
        except Exception:       # noqa: BLE001
            return ""

    def autostart_if_needed(self) -> tuple[bool, str]:
        """`[web] auto_start` 的落地：进程起来后自己开跑。

        但上次如果是用户主动暂停/停止的，就不自动开——用户点了停，
        容器重启又自己跑起来，是最让人恼火的那种「智能」。
        """
        try:
            cfg = load_config(self.config_path)
        except Exception as e:      # noqa: BLE001
            return False, f"读配置失败：{e}"
        if not cfg.auto_start:
            return False, "[web] auto_start 关着，等你点「开始下载」"
        last = self.run_state()
        if last in ("paused", "stopped"):
            what = "暂停" if last == "paused" else "停止"
            return False, f"上次是你主动{what}的，不自动开始，点「开始下载」继续"
        return self.start(autopilot=True)

    def _heal_running_jobs(self, store: Store | None = None) -> None:
        """本轮异常退出时把「下载中」放回队列，别让任务被永久跳过。

        `store` 有就复用（`_run_once` 里那个连接还开着，另开一条写同一张表
        容易撞 database is locked）。
        """
        own = store is None
        try:
            if own:
                cfg = load_config(self.config_path)
                store = Store(cfg.data_dir / "tasks.db")
            n = 0
            for job in store.jobs(("running",)):
                store.set_job_state(job["album_id"], "pending",
                                    note="上次运行中断，已放回队列")
                n += 1
            if n:
                self.log(f"[warn] {n} 个任务放回队列（上次运行中断）")
        except Exception as e:      # noqa: BLE001
            self.log(f"[warn] 复位中断任务失败：{e}")
        finally:
            if own and store is not None:
                store.close()

    def current_album(self) -> str:
        """正在处理哪张专辑（没进到某张之前是空串）。给单任务暂停判断用。"""
        with self._lock:
            return self._album_id or ""

    def pause(self) -> tuple[bool, str]:
        """软暂停：当前这集下完后停，并把在跑的任务标成 paused。

        标记范围是「所有 state=running 的任务」而不是 `self._album_id`
        一个：队列模式下 `_album_id` 只有在跑进某张专辑后才有值，
        漏标的话暂停只停了这一集，库里状态还是 running，下次启动
        就被 `_prepare_queue` 当孤儿接回——用户的体感是「暂停没生效」。
        """
        if not self.running:
            return False, "当前没有在跑"
        self._paused = True
        self._write_run_state("paused")
        marked = 0
        try:
            with Store(Path(load_config(self.config_path).data_dir)
                       / "tasks.db") as store:
                for job in store.jobs(("running",)):
                    store.set_job_state(job["album_id"], "paused",
                                        note="用户暂停")
                    marked += 1
                # 兜底：状态还没落库（刚开始跑）时按当前专辑记一笔
                if not marked and self._album_id:
                    store.set_job_state(self._album_id, "paused",
                                        note="用户暂停")
                    marked = 1
        except Exception as e:      # noqa: BLE001 - 暂停不该因写库失败而失效
            self.log(f"[warn] 写暂停状态失败：{e}")
        self.log("[pause] 收到暂停指令，本集下载完后停止。")
        return True, "本集结束后暂停"

    def stop(self) -> tuple[bool, str]:
        """硬停止：本集开始前退出，不再自动开下一轮。"""
        if not self.running:
            self._paused = False
            self._stop_evt.clear()
            return False, "当前没有在跑"
        self._paused = False
        self._stop_evt.set()
        self._wake.set()
        self._write_run_state("stopped")
        self.log("[stop] 收到停止指令，本集开始前退出。")
        return True, "正在停止"

    def wait_idle(self, timeout: float = 5.0) -> bool:
        if self._thread:
            self._thread.join(timeout)
        return not self.running

    # ---- 线程主体 ----
    def _run(self) -> None:
        try:
            while True:
                if self._stop_evt.is_set():
                    break
                if self._paused:
                    # 暂停期间别空转查库：5 秒醒一次看有没有恢复/停止
                    self._wake.wait(5)
                    self._wake.clear()
                    continue
                with self._lock:
                    album_id, limit = self._run_album, self._run_limit
                worked = self._run_once(album_id, limit)
                self._run_album = None   # 指定专辑只跑第一轮
                if not self._autopilot:
                    break
                if self._budget is not None and self._budget.exhausted:
                    self.log(f"[stop] 本次上限 {self._budget.limit} 集已用完。")
                    break
                if not worked:
                    # 非下载时段：睡到窗口打开（最多 30 分钟醒一次，方便改设置
                    # 或手动开始时及时响应），别把「时段外停手」说成「队列空」。
                    if self._current.get("phase") == "offhours":
                        nxt = self._window_state.get("next_change") or 0
                        wait = max(30.0, min(1800.0, nxt - time.time()))
                        if self._wake.wait(wait):
                            self._wake.clear()
                            if self._stop_evt.is_set():
                                break
                        continue
                    left = self._trip_left()
                    if left > 0:
                        self._log_trip(left)
                    else:
                        self.log("队列里没有待下载的任务，"
                                 f"{self._idle_seconds()} 秒后再看。")
                if self._wake.wait(self._wait_seconds()):
                    self._wake.clear()
                    if self._stop_evt.is_set():
                        break
        except Exception as e:      # noqa: BLE001 - 线程不能把异常吞成静默
            self.log(f"[error] 下载线程异常退出：{e}")
        finally:
            with self._lock:
                # 限速器**不**清空：小时配额是滑动窗口，线程结束后再点开始
                # 应该接着算这一小时用掉多少，而不是从头给满额。
                self._current.update({"index": 0, "track_title": "",
                                      "pos": 0, "total": 0,
                                      "phase": "downloading"})
            self._thread = None
            if not self._stop_evt.is_set():
                self._write_run_state("idle")
                self.log("本轮结束。")

    def _idle_seconds(self) -> float:
        try:
            return max(30, int(load_config(self.config_path).idle_seconds))
        except Exception:       # noqa: BLE001
            return 300.0

    # ---- 风控闸门 ----
    def _clear_risk_gate(self) -> None:
        """人工续跑：内存和任务库两处一起清，否则下一轮又从库里接回来了。"""
        if self._limiter is not None and self._limiter.tripped:
            self._limiter.reset_trip()
            self.log("[risk] 手动开始，清掉风控闸门"
                     "（刚换过 Cookie 这是对的；否则很可能又撞一次）")
        try:
            cfg = load_config(self.config_path)
            with Store(cfg.data_dir / "tasks.db") as store:
                store.set_risk_trip_until(0)
        except Exception as e:      # noqa: BLE001 - 清不掉也不该拦住开始
            self.log(f"[warn] 清除风控闸门失败：{e}")

    def _trip_left(self) -> float:
        limiter = self._limiter
        return limiter.trip_left if limiter else 0.0

    def _log_trip(self, left: float) -> None:
        """闸门期内只报一次（同一个闸门重复报就是刷屏）。"""
        limiter = self._limiter
        if limiter is None:
            return
        if self._trip_logged == limiter.trip_until:
            return
        self._trip_logged = limiter.trip_until
        when = time.strftime("%m-%d %H:%M",
                             time.localtime(limiter.trip_until))
        self.log(f"[risk] 风控熔断中，还有 {fmt_span(left / 60)}（{when} 起可重试）。"
                 "这段时间不发任何请求，到点自动接着下。")

    def _warn_if_degraded_tls(self) -> None:
        """没装 curl_cffi 时只提示一次。

        这条很关键却不显眼：界面一切正常，只是每个请求的 TLS 握手都不是
        浏览器指纹，风控概率比别人高，而日志里看不出来。
        """
        if self._warned_no_tls or self._http is None:
            return
        if not self._http.tls_fingerprint.startswith("requests"):
            return
        self._warned_no_tls = True
        self.log("[warn] 未安装 curl_cffi：请求用的是 requests 的 TLS 指纹，"
                 "比浏览器指纹更容易被风控。"
                 "装 `pip install \"still-stream[tls]\"` 或重建镜像即可恢复。")

    def _wait_seconds(self) -> float:
        """自动模式两轮之间等多久。

        闸门期内按闸门剩余时间等，但最多 15 分钟醒一次：设置页改完参数、
        手动续跑都要能较快生效，没必要一睡四小时。
        """
        idle = self._idle_seconds()
        left = self._trip_left()
        return min(left, max(idle, 900.0)) if left > 0 else idle

    def _run_once(self, album_id: str | None, limit: int | None) -> bool:
        cfg = load_config(self.config_path)
        db = cfg.data_dir / "tasks.db"
        # 每轮重新读配置：设置页改完推送不用重启服务。没开就是 None，
        # 下面所有调用点都用 `notify=notify` 一个形式传，不需要分叉。
        notify = Notifier.from_config(cfg, log=self.log)
        if notify is None:
            warn_if_silent(cfg, self.log)
        store = Store(db)
        try:
            if not album_id and not store.jobs(("pending",)):
                return False

            # 下载时段：窗口外一个请求都不发，线程按自动调度节拍等窗口打开。
            allowed, next_change = window_status(cfg.download_window)
            self._window_state = {"window": cfg.download_window,
                                  "allowed": allowed,
                                  "next_change": next_change}
            if not allowed:
                when = (time.strftime("%H:%M", time.localtime(next_change))
                        if next_change else "")
                with self._lock:
                    self._current.update({"phase": "offhours",
                                          "track_title": ""})
                self._log_stop(
                    f"非下载时段（允许 {normalize_window(cfg.download_window)}），"
                    f"{when} 再继续" if when else "非下载时段，等待窗口打开")
                return False
            with self._lock:
                if self._current.get("phase") == "offhours":
                    self._current["phase"] = "downloading"

            limiter = self._limiter_for(cfg)
            self._limiter = limiter
            # 闸门还落着就别开这一轮：连 HttpClient 都不用建。真去跑的话
            # `acquire()` 会睡到闸门结束——线程挂着、界面一直「下载中」，
            # 比干脆停着更让人困惑。
            limiter.restore_trip(store.risk_trip_until())
            if limiter.tripped:
                return False
            self._http = HttpClient(cfg.impersonate, cfg.timeout, cfg.api_timeout)
            self._warn_if_degraded_tls()

            # 一本书的标题 + 封面在一轮里不会变，查一次就够。
            brief_cache: dict[str, tuple[str, str]] = {}

            def brief_for(album_id: str) -> tuple[str, str]:
                hit = brief_cache.get(album_id)
                if hit is None:
                    hit = brief_cache[album_id] = _album_brief(store, album_id)
                return hit

            def on_track(row, pos, total):
                # 封面在「正在下载」那条上：一张封面比「第 554 集」更快让人
                # 确认「现在下的是哪本」。按专辑缓存，别每集都查一遍库。
                title, cover = brief_for(row.album_id)
                with self._lock:
                    self._current.update({
                        "album_id": row.album_id, "index": row.idx,
                        "album_title": title or self._current.get("album_title", ""),
                        "cover": cover, "track_title": row.title,
                        "pos": pos, "total": total,
                        "phase": "downloading"})

            with PcSource(cfg, http=self._http) as src:
                outcome = run_targets(
                    cfg, store=store, source=src, limiter=limiter,
                    http=self._http, album_id=album_id,
                    budget=self._budget, max_tracks=limit,
                    # 音频先落暂存区，整张下完由 runner 收尾时搬进媒体库。
                    # 以前这两项没传，网页端等于「配了 library_dir 也不入库」，
                    # 文件永远堆在 /data/staging 里等人工归档。
                    staging=cfg.staging_dir or (cfg.data_dir / "staging"),
                    library=cfg.library_dir,
                    on_track=on_track,
                    on_album=lambda aid: self._enter_album(aid, *brief_for(aid)),
                    should_stop=self._stop_evt.is_set,
                    notify=notify, log=self.log)
            self._accumulate(outcome)
            return True
        except AuthError as e:
            with self._lock:
                self._auth_error = str(e)[:200]
            self.log(f"[error] 登录态失效：{e}")
            self._heal_running_jobs(store)
            return True
        except XmdError as e:
            self.log(f"[error] {e}")
            self._heal_running_jobs(store)
            return True
        except Exception as e:      # noqa: BLE001 - 未知异常也不能把线程带走
            # 之前这里只兜 XmdError，裸 OSError（比如打包漏了 data 里的
            # device_info_default.json）会一路冒到 _run，线程直接死掉，
            # 任务状态永远停在 running，用户再点开始就永远捡不到它。
            if disk_full(e):
                # 盘满是最常见的「什么都没干就整轮中止」：留在任务库里的状态
                # 已经被 _heal 接回去了，但日志必须说清是盘，而不是「异常」。
                self._log_stop(f"磁盘写不进去（{type(e).__name__}: {e}），本轮中止")
            else:
                self.log(f"[error] 本轮异常：{type(e).__name__}: {e}")
            self._heal_running_jobs(store)
            return True
        finally:
            store.close()

    def _limiter_for(self, cfg) -> RateLimiter:
        """限速器跨轮复用。

        以前每轮 `_run_once` 都新建一个，滑动窗口从 0 开始：自动调度
        30 分钟一轮，一小时内就能跑出 2×per_hour 集，界面的「本小时配额」
        也跟着每轮归零。只有设置页真改了节奏参数才换新的。
        """
        key = (int(cfg.per_hour), float(cfg.gap_min), float(cfg.gap_max),
               float(cfg.cooldown_min), float(cfg.cooldown_max),
               int(cfg.max_risk_streak), float(cfg.trip_cooldown_min))
        with self._lock:
            if self._limiter is not None and self._limiter_key == key:
                return self._limiter
            fresh = RateLimiter(
                per_hour=cfg.per_hour, gap=(cfg.gap_min, cfg.gap_max),
                cooldown_min=(cfg.cooldown_min, cfg.cooldown_max),
                max_risk_streak=cfg.max_risk_streak,
                trip_cooldown_min=cfg.trip_cooldown_min)
            fresh.on_phase = self._on_limiter_phase
            if self._limiter is not None:
                # 配额按「已放行集数」展示；换了参数就从这一轮重新计数，
                # 但别让界面上的数字突然掉回 0 像是丢了任务。
                fresh.served = self._limiter.served
                self.log("[warn] 下载节奏参数变了，限速器按新参数重置")
            self._limiter = fresh
            self._limiter_key = key
            return fresh

    def _on_limiter_phase(self, phase: str) -> None:
        """限速器要睡长觉时别让界面继续报「下载中」。

        cooling = 风控冷却（有 cooldown_left_sec），quota = 小时配额窗口满了
        （等最早那笔滑出去，有 quota_wait_sec）。两者剩余时间来源不同，不能
        合并成一个阶段——否则配额等待会被显示成「冷却中 · 还有 0 分钟」。
        进入等待前清掉 track_title：下一集其实一个字节都还没发。
        """
        with self._lock:
            cur = self._current
            if phase in ("cooling", "quota"):
                if cur.get("phase") != phase or cur.get("track_title"):
                    cur["phase"] = phase
                    cur["track_title"] = ""
            elif phase == "downloading":
                if cur.get("phase") != "downloading":
                    cur["phase"] = "downloading"

    def _enter_album(self, album_id: str, title: str = "",
                     cover: str = "") -> None:
        """队列切到下一张专辑时记下来：暂停要知道该把谁标成 paused。"""
        with self._lock:
            self._album_id = album_id
            self._current.update({"album_id": album_id, "album_title": title,
                                  "cover": cover,
                                  "index": 0, "track_title": "",
                                  "pos": 0, "total": 0,
                                  "phase": "downloading"})

    def _accumulate(self, outcome: RunOutcome) -> None:
        """把一轮的结果累加进计数并打日志；单专辑和队列同一个形状。"""
        with self._lock:
            self._tally["done"] += outcome.done
            self._tally["skipped"] += outcome.skipped
            self._tally["failed"] += outcome.failed
            self._tally["forbidden"] += outcome.forbidden
            # 真下成功过就说明当前登录态是好的，把之前的失效提示清掉
            if outcome.done > 0:
                self._auth_error = ""
        head = "本轮" if len(outcome.reports) > 1 else ""
        self.log(f"{head}完成 {outcome.done} 集，跳过 {outcome.skipped}，"
                 f"失败 {outcome.failed}，无权限 {outcome.forbidden}")
        if outcome.stopped:
            self._log_stop(outcome.stopped)

    # 同一条停止原因最多隔这么久说一次（秒）
    _STOP_REPEAT = 1800.0

    def _log_stop(self, message: str) -> None:
        """停止原因去重。

        自动模式下队列每 5 分钟看一眼，而「磁盘不足」这种原因是**不会自己
        好的**：不去重就是每 5 分钟一条，一晚上几百条，把日志环形缓冲里
        真正有用的那几条（哪一集开始失败、换了什么通道）全顶出去。
        同一条半小时说一次，原因一变立刻说。
        """
        now = time.time()
        with self._lock:
            last, at = self._stop_logged
            if message == last and now - at < self._STOP_REPEAT:
                return
            self._stop_logged = (message, now)
        self.log(f"[stop] {message}")


def _album_brief(store, album_id: str) -> tuple[str, str]:
    """(书名, 封面地址)：任务库里的标题（去掉竖线后的运营说明）+ 封面。

    封面只认 http(s)：老库里可能存着相对路径或空串，前端把它塞进 `<img src>`
    只会得到一个破图标，不如干脆不给，退回按书名的首字块。
    """
    job = store.job(album_id) or {}
    album = store.album(album_id) or {}
    title = safe_name(job.get("title") or album.get("title"),
                      drop_after_pipe=True, maxlen=60, default="")
    cover = str(album.get("cover_url") or "").strip()
    if cover and not cover.lower().startswith(("http://", "https://")):
        cover = ""
    return title, cover


def _with_extra(base: str, stale: int, resumed: int, retried: int,
                fixed: int = 0) -> str:
    """把「接回 / 恢复 / 重试 / 修复」的条数拼进提示，没有就不啰嗦。"""
    parts = []
    if stale:
        parts.append(f"接回 {stale} 个中断任务")
    if resumed:
        parts.append(f"恢复 {resumed} 个暂停任务")
    if retried:
        parts.append(f"重试 {retried} 个失败任务")
    if fixed:
        parts.append(f"修复 {fixed} 集风控误伤")
    return f"{base}（{'，'.join(parts)}）" if parts else base
