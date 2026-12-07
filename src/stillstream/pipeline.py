# -*- coding: utf-8 -*-
"""CLI 与 Web 共用的编排层。

两个外壳各自拼一遍「建库 / 建 source / 跑单专辑还是跑队列 / 把结果写回
任务状态」，是好几轮 bug 的共同来源：

- 命令行启动前只把 `running` 接回队列，网页还会恢复 `paused`、重试
  `failed`，两边对「队列该长什么样」的理解不一样；
- 单专辑和队列两条分支里的 `finish_job`、`--limit` 预算、`on_track`
  回调各写一遍，改一处漏一处。

所以这里只放两件事：**把队列整理到能跑的状态**（`heal_jobs`）和
**按目标跑一轮**（`run_targets`）。外壳只负责参数解析、线程、日志快照。
"""
from __future__ import annotations

from dataclasses import dataclass, field

from .runner import (MAX_TRIES, RunReport, TrackBudget, finish_job,
                     run_album, run_queue)


@dataclass
class HealReport:
    """队列整理的结果，三个计数对应三种残留状态。"""

    stale: int = 0        # 状态卡在 running 的孤儿（线程已经不在了）
    resumed: int = 0      # paused 放回队列
    retried: int = 0      # failed 里还有剩余次数的

    def __bool__(self) -> bool:      # 有改动就要往日志里说一句
        return bool(self.stale or self.resumed or self.retried)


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


def run_targets(cfg, *, store, source, limiter, http, album_id: str | None = None,
                budget: TrackBudget | None = None,
                max_tracks: int | None = None,
                quality=None, staging=None, library=None,
                dry_run: bool = False, sync: bool = True,
                on_track=None, on_album=None, should_stop=None,
                notify=None, log=print) -> RunOutcome:
    """带 `album_id` 就只跑这张专辑，不带就按入队顺序跑队列。

    两条分支的差异只有「要不要先置 running」「要不要 finish_job」，
    其余参数、回调、预算口径全部一致。
    """
    quality_arg = {"quality": quality} if quality is not None else {}

    if album_id:
        if not dry_run:
            store.add_job(album_id)
            store.set_job_state(album_id, "running", note="")
        if on_album:
            try:
                on_album(album_id)
            except Exception:       # noqa: BLE001 - 回调不该影响下载
                pass
        limit = budget.left if budget is not None else max_tracks
        if limit == 0:              # 余额已经用完，别为 0 集起一轮
            return RunOutcome([], "本次上限已用完")
        report = run_album(
            cfg, album_id, source=source, store=store, limiter=limiter,
            http=http, staging=staging, library=library, max_tracks=limit,
            dry_run=dry_run, sync=sync, on_track=on_track,
            should_stop=should_stop, notify=notify, log=log, **quality_arg)
        if not dry_run:
            finish_job(store, album_id, report, notify=notify)
            if budget is not None:
                budget.consume(report.planned)
        return RunOutcome([report], report.stopped)

    queue = run_queue(
        cfg, source=source, store=store, limiter=limiter, http=http,
        staging=staging, library=library, max_tracks=max_tracks, budget=budget,
        dry_run=dry_run, sync=sync, on_track=on_track, on_album=on_album,
        should_stop=should_stop, notify=notify, log=log, **quality_arg)
    return RunOutcome(list(queue.albums), queue.stopped)
