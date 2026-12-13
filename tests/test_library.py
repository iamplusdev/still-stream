# -*- coding: utf-8 -*-
"""入库与对账测试：整本下完才搬进媒体库，缺件先补再搬。

这里不碰网络、不碰真实音频：`finalize` 对非音频字节只是读不出容器信息，
返回空 `AudioInfo`，不会抛异常——正好够验证「文件搬到哪、路径记得对不对」。
"""
from __future__ import annotations

from pathlib import Path

import pytest

from stillstream import runner
from stillstream.config import Config
from stillstream.domain.models import (Album, AlbumMeta, AlbumTrack, PlayUrl,
                                       Track)
from stillstream.library import (archive_album, ready_to_archive, scan_gaps)
from stillstream.ratelimit import RateLimiter
from stillstream.store import Store

SIZE = 100
FOLDER = "三体 - 刘慈欣 ／ 紫襟"


class FakeHttp:
    def __init__(self, *, fail_urls: tuple = ()):
        self.fail_urls = fail_urls
        self.calls: list[str] = []

    def download(self, url, dest, headers=None):
        self.calls.append(url)
        if url in self.fail_urls:
            from stillstream.errors import NetworkError
            raise NetworkError("模拟断流")
        dest = Path(dest)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(b"\0" * SIZE)
        return SIZE, SIZE


class FakeSource:
    def __init__(self, album: Album, tracks: dict):
        self._album = album
        self._tracks = tracks

    def album(self, _album_id):
        return self._album

    def track(self, track_id, quality=None):
        return self._tracks[track_id]


def _album(n: int = 2) -> Album:
    tracks = [AlbumTrack(track_id=f"t{i}", title=f"第{i}集 科学边界", index=i)
              for i in range(1, n + 1)]
    return Album(album_id="a1", title="三体", total=n, tracks=tracks)


def _track(tid: str) -> Track:
    return Track(track_id=tid, title=f"第{tid[-1]}集 科学边界", play_urls=[
        PlayUrl("M4A_128", f"http://x/{tid}.m4a", SIZE),
    ])


@pytest.fixture(autouse=True)
def _meta(monkeypatch):
    monkeypatch.setattr(
        runner, "fetch_album_meta",
        lambda http, aid: AlbumMeta(album_id=aid, title="三体",
                                    author="刘慈欣", narrator="紫襟"))


def _limiter() -> RateLimiter:
    return RateLimiter(per_hour=100_000, gap=(0.0, 0.0), sleeper=lambda _s: None)


def _seed(store: Store, n: int, *, state: str = "pending") -> None:
    store.upsert_album("a1", title="三体", author="刘慈欣",
                       narrator="紫襟", total=n)
    for i in range(1, n + 1):
        store._conn.execute(                       # noqa: SLF001 - 测试直插
            "INSERT INTO track (track_id, album_id, idx, title, state) "
            "VALUES (?,?,?,?,?)", (f"t{i}", "a1", i, f"第{i}集 科学边界", state))
    store._conn.commit()                            # noqa: SLF001


def _run(tmp_path, source, http, *, library=True, **kw):
    store = Store(tmp_path / "t.db")
    cfg = Config(data_dir=tmp_path / "data")
    logs: list[str] = []
    report = runner.run_album(
        cfg, "a1", source=source, store=store, limiter=_limiter(), http=http,
        staging=tmp_path / "staging",
        library=(tmp_path / "library") if library else None,
        log=logs.append, **kw)
    return report, store, logs


# ---------- 口径 ----------

def test_ready_blocks_on_pending(tmp_path):
    store = Store(tmp_path / "t.db")
    _seed(store, 3)
    store.mark("t1", "done", path=str(tmp_path / "x.m4a"))
    ok, why = ready_to_archive(store, "a1")
    assert not ok and "没下" in why
    store.close()


def test_ready_blocks_on_failed(tmp_path):
    store = Store(tmp_path / "t.db")
    _seed(store, 2, state="done")
    store.mark("t2", "failed", note="403")
    ok, why = ready_to_archive(store, "a1")
    assert not ok and "待重试" in why
    store.close()


def test_ready_ignores_forbidden(tmp_path):
    """会员专享的集永远下不动，不该把整本书永久锁在暂存区。"""
    store = Store(tmp_path / "t.db")
    _seed(store, 2, state="done")
    store.mark("t2", "forbidden", note="VIP")
    ok, _why = ready_to_archive(store, "a1")
    assert ok
    store.close()


def test_ready_needs_something_done(tmp_path):
    store = Store(tmp_path / "t.db")
    _seed(store, 2)
    ok, why = ready_to_archive(store, "a1")
    assert not ok and "已完成" in why
    store.close()


# ---------- 对账 ----------

def test_scan_gaps_finds_deleted_file(tmp_path):
    store = Store(tmp_path / "t.db")
    _seed(store, 2, state="done")
    a = tmp_path / "a.m4a"
    a.write_bytes(b"\0" * SIZE)
    store.mark("t1", "done", path=str(a))
    store.mark("t2", "done", path=str(tmp_path / "gone.m4a"))

    ghosts = scan_gaps(store, "a1")
    assert [g.track_id for g in ghosts] == ["t2"]
    store.close()


def test_scan_gaps_treats_empty_file_as_missing(tmp_path):
    """0 字节的残留文件不算「下好」——上次的 `.part` 改名失败就是这种。"""
    store = Store(tmp_path / "t.db")
    _seed(store, 1, state="done")
    empty = tmp_path / "empty.m4a"
    empty.write_bytes(b"")
    store.mark("t1", "done", path=str(empty))
    assert [g.track_id for g in scan_gaps(store, "a1")] == ["t1"]
    store.close()


# ---------- 搬移 ----------

def test_archive_moves_and_rewrites_paths(tmp_path):
    staging = tmp_path / "staging" / FOLDER
    staging.mkdir(parents=True)
    (staging / "001 第1集 科学边界.m4a").write_bytes(b"\0" * SIZE)
    (staging / "002 第2集 科学边界.m4a").write_bytes(b"\0" * SIZE)

    store = Store(tmp_path / "t.db")
    _seed(store, 2, state="done")
    store.mark("t1", "done", path=str(staging / "001 第1集 科学边界.m4a"))
    store.mark("t2", "done", path=str(staging / "002 第2集 科学边界.m4a"))

    result = archive_album(store, "a1", library=tmp_path / "library",
                           log=lambda *_a: None)
    assert result.moved == 2 and result.ok
    dest = tmp_path / "library" / FOLDER
    assert (dest / "001 第1集 科学边界.m4a").exists()
    assert (dest / "002 第2集 科学边界.m4a").exists()
    # 路径要跟着改，否则下一次对账会把它们全判成 ghost
    paths = [t.path for t in store.all_tracks("a1")]
    assert all(str(dest) in p for p in paths)
    assert not (staging / "001 第1集 科学边界.m4a").exists()
    store.close()


def test_archive_is_idempotent(tmp_path):
    """再跑一次不该重搬、也不该把已成库的文件当缺件。"""
    staging = tmp_path / "staging" / FOLDER
    staging.mkdir(parents=True)
    (staging / "001 第1集 科学边界.m4a").write_bytes(b"\0" * SIZE)

    store = Store(tmp_path / "t.db")
    _seed(store, 1, state="done")
    store.mark("t1", "done", path=str(staging / "001 第1集 科学边界.m4a"))
    library = tmp_path / "library"
    archive_album(store, "a1", library=library, log=lambda *_a: None)

    result = archive_album(store, "a1", library=library, log=lambda *_a: None)
    assert result.moved == 0 and result.in_place == 1
    assert result.missing == 0 and result.failed == 0
    store.close()


# ---------- 端到端 ----------

def test_not_archived_until_whole_album_done(tmp_path):
    """只下了一部分：文件必须留在暂存区，媒体库里什么都不该出现。"""
    src = FakeSource(_album(3), {f"t{i}": _track(f"t{i}") for i in (1, 2, 3)})
    report, store, _logs = _run(tmp_path, src, FakeHttp(), max_tracks=2)

    assert report.done == 2
    staging = tmp_path / "staging" / FOLDER
    assert (staging / "001 第1集 科学边界.m4a").exists()
    assert not (tmp_path / "library" / FOLDER).exists()
    store.close()


def test_archived_after_all_done(tmp_path):
    src = FakeSource(_album(2), {"t1": _track("t1"), "t2": _track("t2")})
    report, store, logs = _run(tmp_path, src, FakeHttp())

    assert report.done == 2
    dest = tmp_path / "library" / FOLDER
    assert (dest / "001 第1集 科学边界.m4a").exists()
    assert (dest / "002 第2集 科学边界.m4a").exists()
    # 暂存目录搬空后收掉
    assert not (tmp_path / "staging" / FOLDER).exists()
    assert any("入库" in line for line in logs)
    store.close()


def test_no_library_leaves_files_in_staging(tmp_path):
    """没配媒体库的用户：下完也留在暂存区，不能被自动搬走。"""
    src = FakeSource(_album(2), {"t1": _track("t1"), "t2": _track("t2")})
    report, store, _logs = _run(tmp_path, src, FakeHttp(), library=False)

    assert report.done == 2
    assert (tmp_path / "staging" / FOLDER / "001 第1集 科学边界.m4a").exists()
    assert not (tmp_path / "library").exists()
    store.close()


def test_missing_file_is_redownloaded_before_archive(tmp_path):
    """状态 done 但文件被删：先退回队列重下，再入库。"""
    src = FakeSource(_album(2), {"t1": _track("t1"), "t2": _track("t2")})
    report, store, logs = _run(tmp_path, src, FakeHttp())
    assert report.done == 2
    store.close()

    dest = tmp_path / "library" / FOLDER
    (dest / "002 第2集 科学边界.m4a").unlink()

    http2 = FakeHttp()
    report2, store2, logs2 = _run(tmp_path, src, http2)
    # 重跑只补那一集，不该把整本重下
    assert http2.calls == ["http://x/t2.m4a"]
    assert report2.done == 1
    assert (dest / "002 第2集 科学边界.m4a").exists()
    assert any("退回队列" in line for line in logs2)
    store2.close()
