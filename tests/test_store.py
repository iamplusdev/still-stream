# -*- coding: utf-8 -*-
"""任务库测试：重点是「重跑不重复下」和「状态不被覆盖」。"""
from __future__ import annotations

from stillstream.domain.models import AlbumTrack
from stillstream.store import Store


def _tracks(n: int = 3):
    return [AlbumTrack(track_id=str(100 + i), title=f"第{i}集", index=i)
            for i in range(1, n + 1)]


def test_add_job_keeps_total_before_sync(tmp_path):
    """识别完就入队、还没同步章节时，列表要有集数而不是「0 集」。"""
    with Store(tmp_path / "t.db") as store:
        store.add_job("a1", title="新书", total=42)
        row = store.jobs()[0]
        assert row["track_count"] == 42
        assert row["title"] == "新书"

        # 章节同步后以真实条数为准（列表可能被截断，别一直用 album.total）
        store.sync_tracks("a1", _tracks(3))
        assert store.jobs()[0]["track_count"] == 3


def test_flags_roundtrip(tmp_path):
    with Store(tmp_path / "t.db") as store:
        assert store.get_flag("run_state") == ""
        store.set_flag("run_state", "paused")
        assert store.get_flag("run_state") == "paused"
        store.set_flag("run_state", "running")      # 覆盖同一行
        assert store.get_flag("run_state") == "running"


def test_sync_is_idempotent(tmp_path):
    db = tmp_path / "t.db"
    with Store(db) as store:
        assert store.sync_tracks("a1", _tracks(3)) == 3
        assert store.sync_tracks("a1", _tracks(3)) == 0      # 重复同步不新增


def test_done_state_survives_resync(tmp_path):
    with Store(tmp_path / "t.db") as store:
        store.sync_tracks("a1", _tracks(3))
        store.mark("101", "done", path="/x/001.m4a", qtype="M4A_128", bitrate=128)
        store.sync_tracks("a1", _tracks(3))                  # 专辑“更新”了
        done = [t for t in store.all_tracks("a1") if t.state == "done"]
        assert len(done) == 1
        assert done[0].path == "/x/001.m4a"
        assert done[0].bitrate == 128


def test_pending_excludes_done_and_forbidden(tmp_path):
    with Store(tmp_path / "t.db") as store:
        store.sync_tracks("a1", _tracks(3))
        store.mark("101", "done")
        store.mark("102", "forbidden")
        pending = store.pending("a1")
        assert [t.track_id for t in pending] == ["103"]


def test_pending_includes_failed_and_can_be_limited(tmp_path):
    with Store(tmp_path / "t.db") as store:
        store.sync_tracks("a1", _tracks(5))
        store.mark("102", "failed", note="风控")
        assert len(store.pending("a1", limit=2)) == 2
        assert "102" in [t.track_id for t in store.pending("a1")]


def test_counts_and_requeue(tmp_path):
    with Store(tmp_path / "t.db") as store:
        store.sync_tracks("a1", _tracks(3))
        store.mark("101", "failed")
        store.mark("102", "failed")
        counts = store.counts("a1")
        assert counts["failed"] == 2 and counts["pending"] == 1
        assert store.requeue("a1") == 2
        assert store.counts("a1")["pending"] == 3


def test_mark_rejects_unknown_state(tmp_path):
    with Store(tmp_path / "t.db") as store:
        store.sync_tracks("a1", _tracks(1))
        try:
            store.mark("101", "whatever")
        except ValueError as e:
            assert "未知状态" in str(e)
        else:
            raise AssertionError("应当拒绝未知状态")


def test_tries_accumulate(tmp_path):
    with Store(tmp_path / "t.db") as store:
        store.sync_tracks("a1", _tracks(1))
        store.mark("101", "failed", bump_tries=True)
        store.mark("101", "failed", bump_tries=True)
        assert store.all_tracks("a1")[0].tries == 2


def test_reopen_keeps_data(tmp_path):
    db = tmp_path / "t.db"
    with Store(db) as store:
        store.upsert_album("a1", title="三体", author="刘慈欣", total=3)
        store.sync_tracks("a1", _tracks(3))
        store.mark("101", "done", path="/x/1.m4a")
    with Store(db) as store:                                 # 模拟重启
        assert store.album("a1")["title"] == "三体"
        assert store.counts("a1")["done"] == 1


def test_requeue_without_reset_keeps_exhausted_tracks_failed(tmp_path):
    """「全局开始」用 reset_tries=False：只放回还有次数的，不清零。"""
    with Store(tmp_path / "t.db") as store:
        store.sync_tracks("a1", _tracks(2))
        store.mark("101", "failed", bump_tries=True)     # tries=1，用光
        store.mark("102", "failed")                       # tries=0
        assert store.requeue("a1", reset_tries=False, max_tries=1) == 1
        state = {t.track_id: (t.state, t.tries) for t in store.all_tracks("a1")}
        assert state["102"] == ("pending", 0)
        assert state["101"][0] == "failed"
