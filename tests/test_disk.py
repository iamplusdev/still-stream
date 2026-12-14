# -*- coding: utf-8 -*-
"""磁盘守卫：余量判定、开跑前拦、跑到一半拦、写满时拦。

守的东西很具体——**盘满不该被记成「这一集下不动」**。以前它走的是
`OSError` → 整轮中止 → 退回队列 → 半小时后再撞一次，日志只有一句
「本轮异常」，集被一轮轮扣次数，最后只能 `--requeue` 一条条捞回来。
"""
from __future__ import annotations

import errno
import sqlite3
from pathlib import Path

import pytest

from stillstream import disk, pipeline, runner
from stillstream.config import Config, load_config, patch_config
from stillstream.domain.models import (Album, AlbumMeta, AlbumTrack, PlayUrl,
                                       Track)
from stillstream.errors import NetworkError
from stillstream.ratelimit import RateLimiter
from stillstream.store import Store

SIZE = 100


# ---- 纯判定 ----

def test_check_measures_the_partition_that_will_be_written(tmp_path):
    """目录还没建也要能量：量的是将来要写进去的那个分区。"""
    d = disk.check(tmp_path / "staging" / "三体 - 刘慈欣", 2)
    assert d.known is True
    assert d.total > 0 and d.free > 0
    assert d.path.name == "三体 - 刘慈欣"        # 报的是用户给的那个路径
    assert d.ok is True


def test_unknown_never_blocks(tmp_path, monkeypatch):
    """量不出来就不拦。权限不足/路径怪异时把下载停掉，比盘满更难解释。"""
    def boom(_path):
        raise OSError(errno.EACCES, "denied")

    monkeypatch.setattr(disk.shutil, "disk_usage", boom)
    d = disk.check(tmp_path, 2)
    assert d.known is False
    assert d.ok is True
    assert d.brief() == ""
    assert "测不出" in d.line()


def test_floor_zero_disables_the_guard(tmp_path):
    d = disk.Disk(path=tmp_path, total=10 ** 12, free=1024, floor_gb=0)
    assert d.ok is True and d.brief() == ""


def test_brief_says_how_much_is_left_and_what_the_floor_is(tmp_path):
    d = disk.Disk(path=tmp_path, total=10 ** 12, free=1258291, floor_gb=2)
    assert d.ok is False
    text = d.brief()
    assert str(tmp_path) in text
    assert "1.2 MB" in text and "2 GB" in text


@pytest.mark.parametrize("err, expected", [
    (OSError(errno.ENOSPC, "No space left on device"), True),
    (OSError(errno.EACCES, "Permission denied"), False),
    # SQLite 盘满是 OperationalError，不是 OSError，也没有 errno
    (sqlite3.OperationalError("database or disk is full"), True),
    (NetworkError("下载中断"), False),
    (ValueError("disk is full"), True),
])
def test_is_full_catches_both_oserror_and_sqlite(err, expected):
    assert disk.is_full(err) is expected


# ---- 配置 ----

def test_min_free_gb_reads_from_paths_and_env(tmp_path, monkeypatch):
    cfg = tmp_path / "config.toml"
    cfg.write_text('[paths]\nmin_free_gb = 5.5\n', encoding="utf-8")
    assert load_config(str(cfg)).min_free_gb == 5.5

    monkeypatch.setenv("STILLSTREAM_MIN_FREE_GB", "0")
    assert load_config(str(cfg)).min_free_gb == 0.0

    cfg.write_text('[paths]\nmin_free_gb = "很大"\n', encoding="utf-8")
    monkeypatch.delenv("STILLSTREAM_MIN_FREE_GB")
    assert load_config(str(cfg)).min_free_gb == disk.FREE_FLOOR_GB  # 写歪了不炸


# ---- 下载循环 ----

class FakeHttp:
    def __init__(self, *, error: Exception | None = None):
        self.error = error
        self.calls: list[str] = []

    def download(self, url, dest, headers=None):
        self.calls.append(url)
        if self.error is not None:
            raise self.error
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


def _album(n: int) -> Album:
    tracks = [AlbumTrack(track_id=f"t{i}", title=f"第{i}集 科学边界", index=i)
              for i in range(1, n + 1)]
    return Album(album_id="a1", title="三体", total=n, tracks=tracks)


def _track(tid: str) -> Track:
    return Track(track_id=tid, title=f"第{tid[-1]}集 科学边界", play_urls=[
        PlayUrl("M4A_128", f"http://x/{tid}.m4a", SIZE)])


@pytest.fixture(autouse=True)
def _meta(monkeypatch):
    monkeypatch.setattr(
        runner, "fetch_album_meta",
        lambda http, aid: AlbumMeta(album_id=aid, title="三体",
                                    author="刘慈欣", narrator="紫襟"))


def _limiter() -> RateLimiter:
    return RateLimiter(per_hour=100_000, gap=(0.0, 0.0), sleeper=lambda _s: None)


def _run(tmp_path, source, http, *, logs=None, cfg=None):
    store = Store(tmp_path / "t.db")
    logs = logs if logs is not None else []
    report = runner.run_album(
        cfg or Config(data_dir=tmp_path / "data"), "a1", source=source,
        store=store, limiter=_limiter(), http=http,
        staging=tmp_path / "staging", log=logs.append)
    return report, store, logs


def _low(**kw) -> disk.Disk:
    return disk.Disk(path=Path("/data/staging"), total=10 ** 12,
                     free=1258291, floor_gb=2, **kw)


def test_insufficient_space_stops_before_the_first_request(tmp_path, monkeypatch):
    """开工前就拦住：一次请求都不发，一集都不标失败，次数一个都不扣。

    这是 P0 的核心——盘满时以前的链路会让每一集都「失败」并烧掉一次重试，
    三轮之后它们被「累计失败 3 次，跳过」永久挡在门外。
    """
    monkeypatch.setattr(disk, "check", lambda *_a, **_kw: _low())
    src = FakeSource(_album(3), {f"t{i}": _track(f"t{i}") for i in (1, 2, 3)})
    http = FakeHttp()
    report, store, logs = _run(tmp_path, src, http)

    assert http.calls == []
    assert report.disk_tripped is True
    assert "磁盘不足" in report.stopped and "1.2 MB" in report.stopped
    assert report.planned == 0, "一集都没试，别把 --limit 的余额吃掉"
    counts = store.counts("a1")
    assert counts["pending"] == 3 and counts["failed"] == 0
    assert all(t.tries == 0 for t in store.all_tracks("a1"))
    assert any("腾地方" in line for line in logs)
    store.close()


def test_recheck_midway_stops_on_a_track_boundary(tmp_path, monkeypatch):
    """长专辑跑到一半盘满了：停在集边界，之后的集留在 pending、不扣次数。"""
    calls = {"n": 0}
    real = disk.check

    def flaky(path, floor_gb=disk.FREE_FLOOR_GB):
        calls["n"] += 1
        return real(path, floor_gb) if calls["n"] == 1 else _low()

    monkeypatch.setattr(disk, "check", flaky)
    n = runner.DISK_RECHECK_EVERY + 5
    src = FakeSource(_album(n), {f"t{i}": _track(f"t{i}") for i in range(1, n + 1)})
    http = FakeHttp()
    report, store, _logs = _run(tmp_path, src, http)

    assert report.done == runner.DISK_RECHECK_EVERY
    assert len(http.calls) == runner.DISK_RECHECK_EVERY
    assert report.stopped.startswith("磁盘不足")
    counts = store.counts("a1")
    assert (counts["done"], counts["pending"], counts["failed"]) == (
        runner.DISK_RECHECK_EVERY, 5, 0)
    assert all(t.tries == 0 for t in store.all_tracks("a1"))
    store.close()


def test_enospc_while_writing_stops_without_marking_the_track_failed(
        tmp_path, monkeypatch):
    """写到一半 ENOSPC：这一集不是「失败」，剩下的留待下一轮。

    以前它冒到 Web 外壳，整轮中止 + 所有 running 退回 pending，日志只有
    一句「本轮异常：OSError」，看不出是盘的事。
    """
    real = disk.check
    monkeypatch.setattr(disk, "check",
                        lambda p, f=disk.FREE_FLOOR_GB: real(p, f))
    src = FakeSource(_album(3), {f"t{i}": _track(f"t{i}") for i in (1, 2, 3)})
    http = FakeHttp(error=OSError(errno.ENOSPC, "No space left on device"))
    report, store, logs = _run(tmp_path, src, http)

    assert len(http.calls) == 1, "第一次写不进去就该停，别对着同一块满盘再试两遍"
    assert report.disk_tripped is True
    assert report.stopped.startswith("磁盘不足") or "磁盘写不进去" in report.stopped
    assert report.failed == 0
    counts = store.counts("a1")
    assert counts["failed"] == 0 and counts["pending"] == 3
    assert all(t.tries == 0 for t in store.all_tracks("a1"))
    store.close()


def test_disk_stop_keeps_the_job_in_the_queue():
    """盘满的书要留在队列里：记成 failed 就再也不会被自动调度捡起来了。"""
    class FakeStore:
        def counts(self, _aid):
            return {"pending": 3, "done": 0, "failed": 0, "forbidden": 0}

    report = runner.RunReport(album_id="a1", planned=0,
                              stopped="磁盘不足：只剩 1.2 MB", disk_tripped=True)
    outcome = runner.resolve_outcome(FakeStore(), "a1", report)
    assert outcome.state == "pending"
    assert outcome.note.startswith("磁盘不足")


def test_queue_gate_touches_no_job(tmp_path, monkeypatch):
    """队列模式下不达标就一张都不起：任务状态一个都不动。"""
    monkeypatch.setattr(disk, "check", lambda *_a, **_kw: _low())
    store = Store(tmp_path / "t.db")
    store.add_job("a1")
    src = FakeSource(_album(2), {"t1": _track("t1"), "t2": _track("t2")})
    http = FakeHttp()
    logs: list[str] = []

    queue = runner.run_queue(
        Config(data_dir=tmp_path / "data"), source=src, store=store,
        limiter=_limiter(), http=http, staging=tmp_path / "staging",
        log=logs.append)

    assert queue.albums == [] and http.calls == []
    assert queue.stopped.startswith("磁盘不足")
    assert store.job_state("a1") == "pending"
    assert any("腾地方" in line for line in logs)
    store.close()


# ---- 设置页 / 状态 ----

def test_settings_expose_floor_and_current_free_space(tmp_path):
    from stillstream.web.api import Api
    from stillstream.web.worker import Worker

    cfg = tmp_path / "config.toml"
    cfg.write_text("[paths]\n"
                   f'data_dir = "{(tmp_path / "data").as_posix()}"\n'
                   f'staging_dir = "{(tmp_path / "staging").as_posix()}"\n'
                   "min_free_gb = 3\n", encoding="utf-8")
    api = Api(Worker(config_path=cfg, default_autopilot=False), config_path=cfg)
    body = api.settings()["paths"]
    assert body["min_free_gb"] == 3
    assert body["disk"]["known"] is True
    assert body["disk"]["ok"] is True
    assert body["disk"]["free_gb"] > 0


def test_save_settings_clamps_the_floor(tmp_path):
    from stillstream.web.api import Api
    from stillstream.web.worker import Worker

    cfg = tmp_path / "config.toml"
    cfg.write_text("[paths]\n"
                   f'data_dir = "{(tmp_path / "data").as_posix()}"\n',
                   encoding="utf-8")
    api = Api(Worker(config_path=cfg, default_autopilot=False), config_path=cfg)

    api.save_settings({"paths": {"min_free_gb": -5}})
    assert load_config(str(cfg)).min_free_gb == 0        # 0 = 关掉，不是负数

    api.save_settings({"paths": {"min_free_gb": 5000}})
    assert load_config(str(cfg)).min_free_gb == 1000     # 上限

    # 空串/不传不能把用户手调的值改回默认
    api.save_settings({"paths": {"min_free_gb": 6}})
    api.save_settings({"paths": {"library_dir": ""}})
    assert load_config(str(cfg)).min_free_gb == 6
    text = cfg.read_text(encoding="utf-8")
    assert "min_free_gb = 6" in text and text.count("min_free_gb") == 1


# ---- 日志去重 ----

def test_repeated_disk_stop_is_logged_once(monkeypatch):
    """自动模式 5 分钟一轮：不重复说，否则一晚上几百条把有用的顶出缓冲。"""
    from stillstream.web.worker import Worker

    w = Worker(config_path=Path("unused.toml"))
    for _ in range(5):
        w._log_stop("磁盘不足：只剩 1.2 MB")
    lines = [m for _, _, m in w._logs if "[stop]" in m]
    assert len(lines) == 1

    w._log_stop("网络断了")
    lines = [m for _, _, m in w._logs if "[stop]" in m]
    assert len(lines) == 2, "换了一条原因要立刻说"

    # 超过重复窗口，同一句再说一次
    monkeypatch.setattr(w, "_STOP_REPEAT", 0.0)
    w._log_stop("网络断了")
    assert len([m for _, _, m in w._logs if "[stop]" in m]) == 3
