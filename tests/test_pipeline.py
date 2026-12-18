# -*- coding: utf-8 -*-
"""编排层：队列整理策略、单专辑/队列同一入口、全局集数余额。"""
from __future__ import annotations

import time
from pathlib import Path

import pytest

from stillstream import runner
from stillstream.config import Config
from stillstream.domain.models import (Album, AlbumMeta, AlbumTrack, PlayUrl,
                                       Track)
from stillstream.pipeline import RunOutcome, heal_jobs, run_targets
from stillstream.ratelimit import RateLimiter
from stillstream.store import Store

SIZE = 100


class FakeHttp:
    def __init__(self):
        self.calls: list[str] = []

    def download(self, url, dest, headers=None):
        self.calls.append(url)
        dest = Path(dest)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(b"\0" * SIZE)
        return SIZE, SIZE


class FakeSource:
    def __init__(self, albums: dict[str, Album]):
        self._albums = albums

    def album(self, album_id):
        return self._albums[album_id]

    def track(self, track_id, quality=None):
        album_id, idx = track_id.rsplit("-", 1)
        return Track(track_id=track_id, title=f"第{idx}集",
                     play_urls=[PlayUrl("M4A_128", f"http://x/{track_id}.m4a",
                                        SIZE)])


def _album(album_id: str, n: int = 2) -> Album:
    tracks = [AlbumTrack(track_id=f"{album_id}-{i}", title=f"第{i}集", index=i)
              for i in range(1, n + 1)]
    return Album(album_id=album_id, title=f"书{album_id}", total=n, tracks=tracks)


def _limiter() -> RateLimiter:
    return RateLimiter(per_hour=100_000, gap=(0.0, 0.0),
                       sleeper=lambda _s: None)


@pytest.fixture(autouse=True)
def _meta(monkeypatch):
    monkeypatch.setattr(
        runner, "fetch_album_meta",
        lambda http, aid: AlbumMeta(album_id=aid, title=f"书{aid}",
                                    author="作者", narrator="演播"))


# ---- 队列整理：两种外壳，两种策略 ----
def test_heal_only_orphans_for_cli(tmp_path):
    """命令行有独立的 `xmd resume`，`xmd run` 不该替用户恢复暂停/失败。"""
    store = Store(tmp_path / "t.db")
    store.add_job("a1")
    store.add_job("a2")
    store.add_job("a3")
    store.set_job_state("a1", "running")
    store.set_job_state("a2", "paused")
    store.set_job_state("a3", "failed")

    healed = heal_jobs(store)          # 默认：只接孤儿

    assert (healed.stale, healed.resumed, healed.retried) == (1, 0, 0)
    assert store.job_state("a1") == "pending"
    assert store.job_state("a2") == "paused"      # 用户暂停，别动
    assert store.job_state("a3") == "failed"
    store.close()


def test_heal_everything_for_web(tmp_path):
    """网页的「开始下载」＝把队列跑起来，暂停和失败都接回来。"""
    store = Store(tmp_path / "t.db")
    store.add_job("a1")
    store.add_job("a2")
    store.add_job("a3")
    store.set_job_state("a1", "running")
    store.set_job_state("a2", "paused")
    store.set_job_state("a3", "failed")

    healed = heal_jobs(store, resume_paused=True, retry_failed=True)

    assert (healed.stale, healed.resumed, healed.retried) == (1, 1, 1)
    assert [store.job_state(a) for a in ("a1", "a2", "a3")] == ["pending"] * 3
    store.close()


def test_heal_counts_are_falsy_when_nothing_to_do(tmp_path):
    store = Store(tmp_path / "t.db")
    store.add_job("a1")
    healed = heal_jobs(store, resume_paused=True, retry_failed=True)
    assert not healed            # 没有改动就别往日志里多写一行
    store.close()


# ---- 同一入口：单专辑 / 队列 ----
def test_run_targets_single_album_marks_done(tmp_path):
    store = Store(tmp_path / "t.db")
    store.add_job("a1")

    outcome = run_targets(
        Config(data_dir=tmp_path / "data"), store=store,
        source=FakeSource({"a1": _album("a1", 2)}), limiter=_limiter(),
        http=FakeHttp(), album_id="a1", staging=tmp_path / "staging",
        log=lambda _m: None)

    assert isinstance(outcome, RunOutcome)
    assert outcome.done == 2
    assert outcome.reports[0].album_id == "a1"
    assert store.job_state("a1") == "done"
    store.close()


def test_run_targets_queue_marks_done(tmp_path):
    store = Store(tmp_path / "t.db")
    store.add_job("a2")
    store.add_job("a1")

    outcome = run_targets(
        Config(data_dir=tmp_path / "data"), store=store,
        source=FakeSource({"a1": _album("a1", 1), "a2": _album("a2", 1)}),
        limiter=_limiter(), http=FakeHttp(), staging=tmp_path / "staging",
        log=lambda _m: None)

    assert [r.album_id for r in outcome.reports] == ["a2", "a1"]
    assert outcome.done == 2
    store.close()


def test_run_targets_budget_limits_single_album(tmp_path):
    store = Store(tmp_path / "t.db")
    store.add_job("a1")

    outcome = run_targets(
        Config(data_dir=tmp_path / "data"), store=store,
        source=FakeSource({"a1": _album("a1", 3)}), limiter=_limiter(),
        http=FakeHttp(), album_id="a1", budget=runner.TrackBudget(1),
        staging=tmp_path / "staging", log=lambda _m: None)

    assert outcome.done == 1
    assert store.job_state("a1") == "pending"     # 还有集没轮到
    store.close()


def test_exhausted_budget_does_not_leave_job_running(tmp_path):
    """回归：余额为 0 的单专辑不该把任务写成 running 后空手返回。

    旧实现先 enter()（置 running）再判断 limit==0 提前返回，任务卡在
    running；next_job() 只捡 pending，这张专辑被永久跳过。
    """
    store = Store(tmp_path / "t.db")
    store.add_job("a1")
    budget = runner.TrackBudget(1)
    budget.consume(1)                 # 用光余额，left == 0

    outcome = run_targets(
        Config(data_dir=tmp_path / "data"), store=store,
        source=FakeSource({"a1": _album("a1", 3)}), limiter=_limiter(),
        http=FakeHttp(), album_id="a1", budget=budget,
        staging=tmp_path / "staging", log=lambda _m: None)

    assert outcome.done == 0
    assert "上限" in (outcome.stopped or "")
    assert store.job_state("a1") == "pending", "不能把任务卡在 running"
    store.close()


def test_run_targets_dry_run_does_not_touch_jobs(tmp_path):
    store = Store(tmp_path / "t.db")
    store.add_job("a1")

    outcome = run_targets(
        Config(data_dir=tmp_path / "data"), store=store,
        source=FakeSource({"a1": _album("a1", 2)}), limiter=_limiter(),
        http=FakeHttp(), album_id="a1", dry_run=True,
        staging=tmp_path / "staging", log=lambda _m: None)

    assert outcome.done == 0
    assert outcome.reports[0].planned == 2         # 只是列了计划
    assert store.job_state("a1") == "pending"
    store.close()


# ---- 风控闸门：跨进程退避 + 修数据 ----
def test_gate_round_trips_through_the_queue_db(tmp_path):
    store = Store(tmp_path / "t.db")
    store.set_risk_trip_until(1_800_000_000)
    assert store.risk_trip_until() == 1_800_000_000
    store.set_risk_trip_until(0)                  # 到期/解除
    assert store.risk_trip_until() == 0.0
    store.close()


def test_run_targets_bails_out_while_the_gate_is_closed(tmp_path):
    """闸门落着时一次请求都不能发：FakeSource 是空的，被调用就会 KeyError。"""
    store = Store(tmp_path / "t.db")
    store.add_job("a1")
    store.set_risk_trip_until(time.time() + 3600)
    logs: list[str] = []

    outcome = run_targets(
        Config(data_dir=tmp_path / "data"), store=store, source=FakeSource({}),
        limiter=_limiter(), http=FakeHttp(), log=logs.append)

    assert outcome.reports == []
    assert "之后才可重试" in outcome.stopped
    assert any(line.startswith("[risk]") for line in logs)
    assert store.job_state("a1") == "pending"     # 任务没被碰
    store.close()


def test_expired_gate_is_cleared_after_a_normal_run(tmp_path):
    """闸门过期后跑一轮，顺手把库里的旧时间清掉，别一直挂着。"""
    store = Store(tmp_path / "t.db")
    store.add_job("a1")
    store.set_risk_trip_until(time.time() - 60)

    run_targets(
        Config(data_dir=tmp_path / "data"), store=store,
        source=FakeSource({"a1": _album("a1", 1)}), limiter=_limiter(),
        http=FakeHttp(), staging=tmp_path / "staging", log=lambda _m: None)

    assert store.risk_trip_until() == 0.0
    store.close()


def test_heal_recovers_tracks_whose_retries_were_burned_by_risk(tmp_path):
    """风控误伤的集：tries 烧到上限后每轮都被跳过，heal 要能把它们救回来。"""
    store = Store(tmp_path / "t.db")
    store.add_job("a1")
    store.sync_tracks("a1", [AlbumTrack(track_id="a1-1", title="第1集", index=1)])
    for _ in range(3):
        store.mark("a1-1", "failed", note="风控：触发风控（ret=1001）",
                   bump_tries=True)
    assert store.all_tracks("a1")[0].tries == 3

    healed = heal_jobs(store)

    assert healed.recovered == 1
    row = store.all_tracks("a1")[0]
    assert row.state == "pending" and row.tries == 0 and row.note == ""
    store.close()


# ---- 风控闸门：跨进程退避 + 修数据 ----
def test_gate_round_trips_through_the_queue_db(tmp_path):
    store = Store(tmp_path / "t.db")
    store.set_risk_trip_until(1_800_000_000)
    assert store.risk_trip_until() == 1_800_000_000
    store.set_risk_trip_until(0)                  # 到期/解除
    assert store.risk_trip_until() == 0.0
    store.close()


def test_run_targets_bails_out_while_the_gate_is_closed(tmp_path):
    """闸门落着时一次请求都不能发：FakeSource 是空的，被调用就会 KeyError。"""
    store = Store(tmp_path / "t.db")
    store.add_job("a1")
    store.set_risk_trip_until(time.time() + 3600)
    logs: list[str] = []

    outcome = run_targets(
        Config(data_dir=tmp_path / "data"), store=store, source=FakeSource({}),
        limiter=_limiter(), http=FakeHttp(), log=logs.append)

    assert outcome.reports == []
    assert "之后才可重试" in outcome.stopped
    assert any(line.startswith("[risk]") for line in logs)
    assert store.job_state("a1") == "pending"     # 任务没被碰
    store.close()


def test_expired_gate_is_cleared_after_a_normal_run(tmp_path):
    """闸门过期后跑一轮，顺手把库里的旧时间清掉，别一直挂着。"""
    store = Store(tmp_path / "t.db")
    store.add_job("a1")
    store.set_risk_trip_until(time.time() - 60)

    run_targets(
        Config(data_dir=tmp_path / "data"), store=store,
        source=FakeSource({"a1": _album("a1", 1)}), limiter=_limiter(),
        http=FakeHttp(), staging=tmp_path / "staging", log=lambda _m: None)

    assert store.risk_trip_until() == 0.0
    store.close()


def test_heal_recovers_tracks_whose_retries_were_burned_by_risk(tmp_path):
    """风控误伤的集：tries 烧到上限后每轮都被跳过，heal 要能把它们救回来。"""
    store = Store(tmp_path / "t.db")
    store.add_job("a1")
    store.sync_tracks("a1", [AlbumTrack(track_id="a1-1", title="第1集", index=1)])
    for _ in range(3):
        store.mark("a1-1", "failed", note="风控：触发风控（ret=1001）",
                   bump_tries=True)
    assert store.all_tracks("a1")[0].tries == 3

    healed = heal_jobs(store)

    assert healed.recovered == 1
    row = store.all_tracks("a1")[0]
    assert row.state == "pending" and row.tries == 0 and row.note == ""
    store.close()
