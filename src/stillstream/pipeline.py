# -*- coding: utf-8 -*-
"""CLI 与 Web 共用的编排层。

两个外壳各自拼一遍「建库 / 建 source / 跑单专辑还是跑队列 / 把结果写回
任务状态」，是好几轮 bug 的共同来源：

- 命令行启动前只把 `running` 接回队列，网页还会恢复 `paused`、重试
  `failed`，两边对「队列该长什么样」的理解不一样；
- 单专辑和队列两条分支里的 `finish_job`、`--limit` 预算、`on_track`
  回调各写一遍，改一处漏一处。

所以这里只放三件事：**把队列整理到能跑的状态**（`heal_jobs`）、
**按目标跑一轮**（`run_targets`）和**把结局落成任务状态**（`finish_job`）。
外壳只负责参数解析、线程、日志快照；执行层（`runner`）只负责下集。

最后一条是刻意的边界：`runner` 不再直接写 `job.state`，它给结论
（`resolve_outcome`），由这里决定什么时候写、写成什么。
"""
from __future__ import annotations

from dataclasses import dataclass, field

from .runner import (MAX_TRIES, RunReport, TrackBudget, announce_outcome,
                     resolve_outcome, run_album, run_queue)


def _call(fn, *args) -> None:
    """回调是旁路：它抛异常不该让下载跟着死。"""
    if not fn:
        return
    try:
        fn(*args)
    except Exception:       # noqa: BLE001 - 回调只做展示/通知，不能反向打断
        pass


@dataclass
class HealReport:
    """队列整理的结果，几个计数对应几种残留。"""

    stale: int = 0        # 状态卡在 running 的孤儿（线程已经不在了）
    resumed: int = 0      # paused 放回队列
    retried: int = 0      # failed 里还有剩余次数的
    recovered: int = 0    # 因风控被烧掉重试次数的集（修数据，不是策略）

    def __bool__(self) -> bool:      # 有改动就要往日志里说一句
        return bool(self.stale or self.resumed or self.retried or self.recovered)


def heal_jobs(store, *, resume_paused: bool = False,
              retry_failed: bool = False, max_tries: int = MAX_TRIES) -> HealReport:
    """把队列整理到「按下开始就能跑」的状态。

    `resume_paused` / `retry_failed` 是**策略**，不是实现细节，所以显式传：

    - 网页的「开始下载」语义是「把队列跑起来」，暂停过的、失败过的都要接回来；
    - 命令行有独立的 `stillstream resume`，`stillstream run` 不该替用户改主意，只接孤儿。

    `running` 无论哪种外壳都要接回：`next_job()` 只捡 pending，状态卡在
    「下载中」的任务会被永久跳过——这正是「按钮点了没反应」的来源。
    """
    states = ["running"]
    if resume_paused:
        states.append("paused")
    if retry_failed:
        states.append("failed")

    out = HealReport()
    # 先修数据再整理任务：这批集在「failed 且 tries 撞满」时连任务接回来
    # 也进不了队列，不修的话用户只能手动 --requeue。
    out.recovered = store.recover_risk_tracks()
    for job in store.jobs(tuple(states)):
        state = job["state"]
        if state == "failed":
            # tries 不清零：撞满上限的死链不该因为点一次开始就重锤 3 遍
            store.requeue(job["album_id"], reset_tries=False, max_tries=max_tries)
            out.retried += 1
        store.set_job_state(job["album_id"], "pending", note="")
        if state == "running":
            out.stale += 1
        elif state == "paused":
            out.resumed += 1
    return out


@dataclass
class RunOutcome:
    """一轮运行的结果。单专辑和队列用同一个形状，外壳不用分叉。"""

    reports: list[RunReport] = field(default_factory=list)
    stopped: str = ""

    @property
    def done(self) -> int:
        return sum(r.done for r in self.reports)

    @property
    def skipped(self) -> int:
        return sum(r.skipped for r in self.reports)

    @property
    def failed(self) -> int:
        return sum(r.failed for r in self.reports)

    @property
    def forbidden(self) -> int:
        return sum(r.forbidden for r in self.reports)

    @property
    def planned(self) -> int:
        return sum(r.planned for r in self.reports)


def finish_job(store, album_id: str, report: RunReport, *, notify=None) -> str:
    """把一张专辑的结局落库并发推送，返回最终状态。

    `runner.resolve_outcome` 只算「该是什么」，这里才真正写 `job.state`。
    放在编排层的好处：CLI 的单专辑、CLI 的队列、Web 的队列三条路径共用
    一次写库，不会各写一遍再写得不一样。
    """
    outcome = resolve_outcome(store, album_id, report)
    store.set_job_state(album_id, outcome.state, note=outcome.note,
                        title=report.title or None,
                        folder=report.folder or None)
    announce_outcome(outcome, report, album_id, notify=notify)
    return outcome.state


def run_targets(cfg, *, store, source, limiter, http, album_id: str | None = None,
                budget: TrackBudget | None = None,
                max_tracks: int | None = None,
                quality=None, staging=None, library=None,
                dry_run: bool = False, sync: bool = True,
                on_track=None, on_album=None, should_stop=None,
                notify=None, log=print) -> RunOutcome:
    """带 `album_id` 就只跑这张专辑，不带就按入队顺序跑队列。

    进出的两件事在这里统一做（其他调用点一律不用管）：

    - **进**：从任务库接上一次进程落下的风控闸门；闸门还落着就直接返回，
      一次请求都不发。`loop` 模式和命令行都是新进程，不接就等于没有退避。
    - **出**：把闸门写回任务库（没拉闸就清空），下一轮/下一个进程接着认。

    两条分支的差异只有「要不要先置 running」「要不要写结局」，
    其余参数、回调、预算口径全部一致。
    """
    if not dry_run:
        limiter.restore_trip(store.risk_trip_until())
        if limiter.tripped:
            message = limiter.trip_message()
            log(f"[risk] {message}")
            return RunOutcome([], message)

    try:
        return _plan(cfg, store=store, source=source, limiter=limiter, http=http,
                     album_id=album_id, budget=budget, max_tracks=max_tracks,
                     quality=quality, staging=staging, library=library,
                     dry_run=dry_run, sync=sync, on_track=on_track,
                     on_album=on_album, should_stop=should_stop,
                     notify=notify, log=log)
    finally:
        if not dry_run:
            store.set_risk_trip_until(
                limiter.trip_until if limiter.tripped else 0.0)


def _plan(cfg, *, store, source, limiter, http, album_id, budget, max_tracks,
          quality, staging, library, dry_run, sync, on_track, on_album,
          should_stop, notify, log) -> RunOutcome:
    """`run_targets` 的正体：闸门的事在外面，这里只管跑。"""
    quality_arg = {"quality": quality} if quality is not None else {}

    def enter(aid: str) -> None:
        """起一张专辑：置「下载中」，再把书名交给外壳（Web 顶栏要显示）。"""
        if not dry_run:
            store.set_job_state(aid, "running", note="")
        _call(on_album, aid)

    def settle(report: RunReport) -> None:
        if not dry_run:
            finish_job(store, report.album_id, report, notify=notify)

    if album_id:
        limit = budget.left if budget is not None else max_tracks
        # 余额用完就别起这一轮：enter() 会把任务写成 running，若先 enter
        # 再提前返回，任务会永远停在 running，next_job() 只捡 pending，
        # 这张专辑被永久跳过（表现为「点了开始没反应」）。
        if limit == 0:
            return RunOutcome([], "本次上限已用完")
        if not dry_run:
            store.add_job(album_id)
        enter(album_id)
        report = run_album(
            cfg, album_id, source=source, store=store, limiter=limiter,
            http=http, staging=staging, library=library, max_tracks=limit,
            dry_run=dry_run, sync=sync, on_track=on_track,
            should_stop=should_stop, notify=notify, log=log, **quality_arg)
        if not dry_run:
            settle(report)
            if budget is not None:
                budget.consume(report.planned)
        return RunOutcome([report], report.stopped)

    queue = run_queue(
        cfg, source=source, store=store, limiter=limiter, http=http,
        staging=staging, library=library, max_tracks=max_tracks, budget=budget,
        dry_run=dry_run, sync=sync, on_track=on_track, on_album=enter,
        on_finish=settle, should_stop=should_stop, notify=notify, log=log,
        **quality_arg)
    return RunOutcome(list(queue.albums), queue.stopped)
