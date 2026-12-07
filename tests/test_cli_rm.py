# -*- coding: utf-8 -*-
"""`rm --with-files` 的删除边界：只删任务库里记过路径的文件，且必须 --yes。"""
from __future__ import annotations

from pathlib import Path

import pytest

from stillstream.cli import main
from stillstream.store import Store


def _setup(tmp_path: Path) -> tuple[Path, Store]:
    data = tmp_path / "data"
    staging = tmp_path / "staging"
    staging.mkdir(parents=True)
    cfg = tmp_path / "config.toml"
    cfg.write_text(
        f'[paths]\ndata_dir = "{data.as_posix()}"\n'
        f'staging_dir = "{staging.as_posix()}"\n', encoding="utf-8")

    keep = staging / "别的书" / "0001 不该删.m4a"
    keep.parent.mkdir(parents=True)
    keep.write_bytes(b"x")

    store = Store(data / "tasks.db")
    store.add_job("1001", title="书")
    store.sync_tracks("1001", [])
    store._conn.execute(
        "INSERT INTO track (track_id, album_id, idx, title, state, path) "
        "VALUES ('t1','1001',1,'第1集','done',?)", (str(staging / "1001" / "0001 第1集.m4a"),))
    store._conn.commit()
    return cfg, store


def test_with_files_lists_then_needs_yes(tmp_path):
    cfg, store = _setup(tmp_path)
    target = Path(store.all_tracks("1001")[0].path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(b"audio")
    store.close()

    assert main(["--config", str(cfg), "rm", "1001", "--with-files"]) == 0
    assert target.exists()          # 没 --yes 只列清单

    assert main(["--config", str(cfg), "rm", "1001", "--with-files", "--yes"]) == 0
    assert not target.exists()      # 有 --yes 才真删
    assert not target.parent.exists()   # 空掉的分组目录一起清
    assert (tmp_path / "staging" / "别的书" / "0001 不该删.m4a").exists()


def test_rm_without_files_keeps_file(tmp_path):
    cfg, store = _setup(tmp_path)
    target = Path(store.all_tracks("1001")[0].path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(b"audio")
    store.close()

    assert main(["--config", str(cfg), "rm", "1001"]) == 0
    assert target.exists()          # 默认只删任务，文件留着
