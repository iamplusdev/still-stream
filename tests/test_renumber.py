# -*- coding: utf-8 -*-
"""编号重排：只改名、清洗旧标题、同步任务库路径。"""
from __future__ import annotations

from stillstream.domain.models import AlbumTrack
from stillstream.maintenance import (apply_renumber, plan_renumber,
                                     renumber_album)
from stillstream.naming import index_width, track_path
from stillstream.store import Store

ALBUM_TITLE = "上门龙婿|至尊龙婿叶辰萧初然"
OLD = "上门龙婿 ／ 演播 经致听书"
NEW = "上门龙婿 - 经致听书"

OLD_FILES = [
    "001 上门龙婿片花（欢乐集结，网剧-《进击的叶辰》TX正在热播！！！）.m4a",
    "002 上门龙婿001 受尽屈辱（网剧-《进击的叶辰》TX正在热播！！！）.m4a",
    "003 上门龙婿002 现金一百亿（点右上角订阅，快速获取最新章节）.m4a",
]


def _make_old(tmp_path):
    src = tmp_path / "staging" / OLD
    src.mkdir(parents=True)
    for name in OLD_FILES:
        (src / name).write_bytes(b"\0" * 10)
    return src


def test_index_width_follows_total():
    assert index_width(0) == 3
    assert index_width(999) == 3
    assert index_width(1000) == 4
    assert index_width(2632) == 4
    assert index_width(12000) == 5


def test_track_path_uses_total_width_and_group():
    rel = track_path(1, "科学边界", "m4a", total=2632)
    assert rel == "0001-0150/0001 科学边界.m4a"
    assert track_path(150, "x", "m4a", total=2632) == "0001-0150/0150 x.m4a"
    assert track_path(151, "x", "m4a", total=2632) == "0151-0300/0151 x.m4a"
    # 千集以内仍是三位；不足 150 集不分目录
    assert track_path(1, "x", "m4a", total=120) == "001 x.m4a"
    assert track_path(1, "x", "m4a", total=300) == "001-150/001 x.m4a"


def test_plan_renumber_fixes_width_group_and_titles(tmp_path):
    src = _make_old(tmp_path)
    dest = tmp_path / "staging" / NEW

    report = plan_renumber(src, total=2632, dest_root=dest,
                          album_title=ALBUM_TITLE)

    names = sorted(d.name for _s, d in report.moves)
    assert names == [
        "0001 上门龙婿片花（欢乐集结）.m4a",
        "0002 受尽屈辱.m4a",
        "0003 现金一百亿.m4a",
    ]
    assert all(d.parent.name == "0001-0150" for _s, d in report.moves)
    assert report.collisions == []


def test_apply_renumber_moves_files_and_prunes_old_dir(tmp_path):
    src = _make_old(tmp_path)
    dest = tmp_path / "staging" / NEW
    report = plan_renumber(src, total=2632, dest_root=dest,
                           album_title=ALBUM_TITLE)
    apply_renumber(report, log=lambda _m: None)

    assert (dest / "0001-0150" / "0002 受尽屈辱.m4a").exists()
    assert not src.exists()                 # 旧目录空了会被删掉
    assert report.done == 3 and report.failed == 0


def test_dry_run_changes_nothing(tmp_path):
    src = _make_old(tmp_path)
    dest = tmp_path / "staging" / NEW
    report = plan_renumber(src, total=2632, dest_root=dest,
                           album_title=ALBUM_TITLE)
    apply_renumber(report, dry_run=True, log=lambda _m: None)

    assert len(list(src.glob("*.m4a"))) == 3
    assert not dest.exists()


def test_renumber_updates_store_paths(tmp_path):
    src = _make_old(tmp_path)
    dest = tmp_path / "staging" / NEW
    store = Store(tmp_path / "t.db")
    store.add_job("a1", title=ALBUM_TITLE)
    store.upsert_album("a1", title=ALBUM_TITLE, author="", narrator="经致听书",
                       total=3)
    store.sync_tracks("a1", [AlbumTrack(f"t{i}", f"raw{i}", i) for i in (1, 2, 3)])
    for i, name in enumerate(OLD_FILES, 1):
        store.mark(f"t{i}", "done", path=str(src / name))

    renumber_album(store, src, total=2632, dest_root=dest,
                   album_title=ALBUM_TITLE, log=lambda _m: None)

    paths = sorted(r.path for r in store.all_tracks("a1"))
    assert all(NEW in p for p in paths), paths
    assert all("／ 演播" not in p for p in paths)
    # 续传不会再把这些文件当成缺集
    assert store.pending("a1") == []
    store.close()
