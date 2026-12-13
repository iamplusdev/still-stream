# -*- coding: utf-8 -*-
"""章节列表刷新节流：容器 loop 每半小时一轮，不该每次都重拉 2632 集的列表。"""
from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from stillstream import runner
from stillstream.config import Config
from stillstream.domain.models import (Album, AlbumMeta, AlbumTrack, PlayUrl,
                                       Track)
from stillstream.ratelimit import RateLimiter
from stillstream.store import Store

SIZE = 64


class CountingSource:
    def __init__(self, n: int = 2):
        self.n = n
        self.album_calls = 0

    def album(self, album_id):
        self.album_calls += 1
        tracks = [AlbumTrack(track_id=f"{album_id}-{i}", title=f"第{i}集", index=i)
                  for i in range(1, self.n + 1)]
        return Album(album_id=album_id, title="书", total=self.n, tracks=tracks)

    def track(self, track_id, quality=None):
        return Track(track_id=track_id, title="第1集",
                     play_urls=[PlayUrl("M4A_128", f"http://x/{track_id}.m4a", SIZE)])


class FakeHttp:
    def __init__(self):
        self.calls = 0

    def download(self, url, dest, headers=None):
        self.calls += 1
        dest = Path(dest)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(b"\0" * SIZE)
        return SIZE, SIZE


@pytest.fixture(autouse=True)
def _meta(monkeypatch):
    monkeypatch.setattr(
        runner, "fetch_album_meta",
        lambda http, aid: AlbumMeta(album_id=aid, title="书", author="作者"))


def _run(cfg, store, source, http):
    return runner.run_album(
        cfg, "a1", source=source, store=store, limiter=Limiter(), http=http,
        staging=cfg.data_dir / "staging", log=lambda _m: None)


class Limiter(RateLimiter):
    def __init__(self):
        super().__init__(per_hour=100_000, gap=(0.0, 0.0),
                         sleeper=lambda _s: None)


def test_second_run_reuses_list_within_interval(tmp_path):
    cfg = Config(data_dir=tmp_path / "data", sync_minutes=60)
    store = Store(tmp_path / "t.db")
    source, http = CountingSource(), FakeHttp()

    _run(cfg, store, source, http)
    _run(cfg, store, source, http)

    assert source.album_calls == 1      # 第二次走了缓存
    store.close()


def test_sync_minutes_zero_always_refreshes(tmp_path):
    cfg = Config(data_dir=tmp_path / "data", sync_minutes=0)
    store = Store(tmp_path / "t.db")
    source, http = CountingSource(), FakeHttp()

    _run(cfg, store, source, http)
    _run(cfg, store, source, http)

    assert source.album_calls == 2
    store.close()


def test_no_sync_on_empty_cache_still_fetches_once(tmp_path):
    """库里没有章节清单时 --no-sync 也躲不掉：不知道有哪些集就没法下。"""
    cfg = Config(data_dir=tmp_path / "data", sync_minutes=60)
    store = Store(tmp_path / "t.db")
    source, http = CountingSource(), FakeHttp()

    runner.run_album(cfg, "a1", source=source, store=store, limiter=Limiter(),
                     http=http, staging=cfg.data_dir / "staging", sync=False,
                     log=lambda _m: None)
    assert source.album_calls == 1

    # 有缓存之后才真的不拉
    source2 = CountingSource()
    runner.run_album(cfg, "a1", source=source2, store=store, limiter=Limiter(),
                     http=http, staging=cfg.data_dir / "staging", sync=False,
                     log=lambda _m: None)
    assert source2.album_calls == 0
    store.close()


def test_legacy_db_gets_synced_at_column(tmp_path):
    """用户手上的 tasks.db 是旧 schema，不能靠重建表。"""
    db = tmp_path / "old.db"
    conn = sqlite3.connect(db)
    conn.execute(
        """CREATE TABLE album (album_id TEXT PRIMARY KEY,
               title TEXT DEFAULT '', author TEXT DEFAULT '',
               narrator TEXT DEFAULT '', cover_url TEXT DEFAULT '',
               total INTEGER DEFAULT 0, started_at REAL, updated_at REAL)""")
    conn.execute("INSERT INTO album (album_id, title) VALUES ('a1', '老书')")
    conn.commit()
    conn.close()

    store = Store(db)
    cols = {r["name"] for r in store._conn.execute("PRAGMA table_info(album)")}
    assert "synced_at" in cols
    assert store.album("a1")["title"] == "老书"      # 原有数据没动
    store.close()
