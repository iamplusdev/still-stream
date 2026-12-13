# -*- coding: utf-8 -*-
"""任务队列：入队顺序、外部暂停、状态回写、删除。"""
from __future__ import annotations

from pathlib import Path

import pytest

from stillstream import pipeline, runner
from stillstream.config import Config
from stillstream.domain.models import (Album, AlbumMeta, AlbumTrack, PlayUrl,
                                       Track)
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


def _album(album_id: str, n: int = 2) -> Album:
    tracks = [AlbumTrack(track_id=f"{album_id}-{i}", title=f"第{i}集",
                         index=i) for i in range(1, n + 1)]
    return Album(album_id=album_id, title=f"书{album_id}", total=n,
                 tracks=tracks)


class MultiSource:
    """按 album_id 返回不同专辑，章节 id 也带专辑前缀，避免两本书互相覆盖。"""

    def __init__(self, albums: dict[str, Album]):
        self._albums = albums

    def album(self, album_id):
        return self._albums[album_id]

    def track(self, track_id, quality=None):
        album_id = track_id.rsplit("-", 1)[0]
        return Track(track_id=track_id, title=f"第{track_id.rsplit('-', 1)[1]}集",
                     play_urls=[PlayUrl("M4A_128", f"http://x/{track_id}.m4a",
                                        SIZE)])


@pytest.fixture(autouse=True)
def _meta(monkeypatch):
    monkeypatch.setattr(
        runner, "fetch_album_meta",
        lambda http, aid: AlbumMeta(album_id=aid, title=f"书{aid}",
                                    author="作者", narrator="演播"))


def _limiter() -> RateLimiter:
    return RateLimiter(per_hour=100_000, gap=(0.0, 0.0),
                       sleeper=lambda _s: None)


# ---- 库层 ----
def test_add_job_is_idempotent_and_keeps_order(tmp_path):
    store = Store(tmp_path / "t.db")
    assert store.add_job("a2", title="二") is True
    assert store.add_job("a1", title="一") is True
    assert store.add_job("a2", title="二") is False       # 重复添加不新建

    rows = store.jobs()
    assert [r["album_id"] for r in rows] == ["a2", "a1"]   # 入队顺序
    assert [r["order_no"] for r in rows] == [1, 2]
    assert store.next_job()["album_id"] == "a2"
    store.close()


def test_paused_job_is_not_picked_up(tmp_path):
    store = Store(tmp_path / "t.db")
    store.add_job("a1")
    store.set_job_state("a1", "paused", note="用户暂停")
    assert store.next_job() is None
    store.close()


def test_delete_job_returns_recorded_paths(tmp_path):
    store = Store(tmp_path / "t.db")
    store.add_job("a1", title="三体")
    store.sync_tracks("a1", _album("a1", 2).tracks)
    store.mark("a1-1", "done", path=str(tmp_path / "a.m4a"))
    store.mark("a1-2", "done", path=str(tmp_path / "b.m4a"))

    n, paths = store.delete_job("a1")
    assert n == 2
    assert sorted(Path(p).name for p in paths) == ["a.m4a", "b.m4a"]
    assert store.job("a1") is None
    assert store.album("a1") is None
    assert store.all_tracks("a1") == []
    store.close()


# ---- 循环层 ----
def test_pause_takes_effect_at_track_boundary(tmp_path):
    """库里已是 paused 时，循环在取地址之前就停，一次请求都不发。"""
    store = Store(tmp_path / "t.db")
    store.add_job("a1")
    store.set_job_state("a1", "paused")
    http = FakeHttp()
    cfg = Config(data_dir=tmp_path / "data")

    report = runner.run_album(
        cfg, "a1", source=MultiSource({"a1": _album("a1", 3)}),
        store=store, limiter=_limiter(), http=http,
        staging=tmp_path / "staging", log=lambda _m: None)

    assert report.stopped == "用户暂停"
    assert http.calls == []
    store.close()


def test_queue_runs_albums_in_order_and_marks_done(tmp_path):
    store = Store(tmp_path / "t.db")
    albums = {"a1": _album("a1", 2), "a2": _album("a2", 2)}
    store.add_job("a2")
    store.add_job("a1")            # 故意反序入队
    http = FakeHttp()

    queue = pipeline.run_targets(
        Config(data_dir=tmp_path / "data"),
        source=MultiSource(albums), store=store, limiter=_limiter(),
        http=http, staging=tmp_path / "staging", log=lambda _m: None)

    assert [r.album_id for r in queue.reports] == ["a2", "a1"]
    assert queue.done == 4
    assert store.job_state("a2") == "done"
    assert store.job_state("a1") == "done"
    assert store.next_job() is None
    store.close()


def test_limit_run_goes_back_to_pending_not_failed(tmp_path):
    """--limit 截断只是「没轮完」，不该被标成待重试。"""
    store = Store(tmp_path / "t.db")
    store.add_job("a1")
    queue = pipeline.run_targets(
        Config(data_dir=tmp_path / "data"),
        source=MultiSource({"a1": _album("a1", 3)}), store=store,
        limiter=_limiter(), http=FakeHttp(), staging=tmp_path / "staging",
        max_tracks=1, log=lambda _m: None)

    assert queue.done == 1
    assert store.job_state("a1") == "pending"     # 还有 2 集没轮到
    assert "剩余 2 集未下" in (store.job("a1")["note"] or "")
    store.close()


def test_limit_does_not_ping_pong_in_one_pass(tmp_path):
    """限流的专辑回到 pending 后，同一轮里不能被反复捡起来。"""
    store = Store(tmp_path / "t.db")
    store.add_job("a1")
    store.add_job("a2")
    queue = pipeline.run_targets(
        Config(data_dir=tmp_path / "data"),
        source=MultiSource({"a1": _album("a1", 2), "a2": _album("a2", 2)}),
        store=store, limiter=_limiter(), http=FakeHttp(),
        staging=tmp_path / "staging", max_tracks=1, log=lambda _m: None)

    assert [r.album_id for r in queue.reports] == ["a1", "a2"]   # 各跑一次
    assert queue.done == 2
    store.close()


def test_budget_is_shared_across_albums(tmp_path):
    """「本次上限」是整轮运行的总余额，不是每张专辑各给一份。"""
    store = Store(tmp_path / "t.db")
    store.add_job("a1")
    store.add_job("a2")
    budget = runner.TrackBudget(2)
    queue = pipeline.run_targets(
        Config(data_dir=tmp_path / "data"),
        source=MultiSource({"a1": _album("a1", 3), "a2": _album("a2", 3)}),
        store=store, limiter=_limiter(), http=FakeHttp(),
        staging=tmp_path / "staging", budget=budget, log=lambda _m: None)

    assert queue.done == 2                      # 不能在第二张专辑再下 2 集
    assert budget.used == 2 and budget.exhausted
    assert store.job_state("a2") == "pending"   # 第二张一点没动
    store.close()


def test_budget_exhausted_stops_before_next_album(tmp_path):
    """余额刚好用完时，不为 0 集再起一张专辑（那会把它的状态改成 running）。"""
    store = Store(tmp_path / "t.db")
    store.add_job("a1")
    store.add_job("a2")
    queue = pipeline.run_targets(
        Config(data_dir=tmp_path / "data"),
        source=MultiSource({"a1": _album("a1", 1), "a2": _album("a2", 1)}),
        store=store, limiter=_limiter(), http=FakeHttp(),
        staging=tmp_path / "staging", budget=runner.TrackBudget(1),
        log=lambda _m: None)

    assert [r.album_id for r in queue.reports] == ["a1"]
    assert store.job_state("a2") == "pending"
    store.close()


def test_budget_none_means_unlimited(tmp_path):
    store = Store(tmp_path / "t.db")
    store.add_job("a1")
    queue = pipeline.run_targets(
        Config(data_dir=tmp_path / "data"),
        source=MultiSource({"a1": _album("a1", 3)}), store=store,
        limiter=_limiter(), http=FakeHttp(), staging=tmp_path / "staging",
        budget=runner.TrackBudget(None), log=lambda _m: None)

    assert queue.done == 3
    store.close()


def test_album_with_real_failures_still_marks_failed(tmp_path, monkeypatch):
    """真失败（所有档位都挂）仍然落到 failed，等 resume。"""
    store = Store(tmp_path / "t.db")
    store.add_job("a1")

    class BrokenHttp(FakeHttp):
        def download(self, url, dest, headers=None):
            raise AssertionError("不该走到这里")

    def boom(track_id, quality=None):
        from stillstream.errors import XmdError
        raise XmdError("接口挂了")

    source = MultiSource({"a1": _album("a1", 2)})
    monkeypatch.setattr(source, "track", boom)

    pipeline.run_targets(
        Config(data_dir=tmp_path / "data"), source=source, store=store,
        limiter=_limiter(), http=BrokenHttp(), staging=tmp_path / "staging",
        log=lambda _m: None)

    assert store.job_state("a1") == "failed"
    assert "待重试" in (store.job("a1")["note"] or "")
    store.close()


def test_dry_run_walks_queue_once_and_leaves_states_alone(tmp_path):
    """--dry-run 不改任务状态，别让 next_job 把同一张专辑反复跑成死循环。"""
    store = Store(tmp_path / "t.db")
    store.add_job("a1")
    store.add_job("a2")
    http = FakeHttp()

    queue = pipeline.run_targets(
        Config(data_dir=tmp_path / "data"),
        source=MultiSource({"a1": _album("a1", 2), "a2": _album("a2", 2)}),
        store=store, limiter=_limiter(), http=http,
        staging=tmp_path / "staging", dry_run=True, log=lambda _m: None)

    assert [r.album_id for r in queue.reports] == ["a1", "a2"]
    assert http.calls == []                       # 试跑不下载
    assert store.job_state("a1") == "pending"     # 队列状态原样保留
    assert store.job_state("a2") == "pending"
    store.close()
