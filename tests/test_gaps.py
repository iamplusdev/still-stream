# -*- coding: utf-8 -*-
"""`gaps` 缺集定位：任务库 × 磁盘三方对账。

用户的真实场景：一个 3063 集的专辑，jobs 显示 3016/3063，但文件夹里中间
空着几十集——「少了哪几集、为什么少、怎么补」谁也说不清。这个命令就是回答它。
"""
from __future__ import annotations

from pathlib import Path

from stillstream.cli import main
from stillstream.store import Store


def _setup(tmp_path: Path, n: int = 6) -> Path:
    """建一个 6 集的专辑：1、2 完成（文件在）；3、4 失败；5 无权限；6 完成但文件没了。"""
    data = tmp_path / "data"
    media = tmp_path / "media"
    media.mkdir(parents=True)
    cfg = tmp_path / "config.toml"
    cfg.write_text(f'[paths]\ndata_dir = "{data.as_posix()}"\n', encoding="utf-8")

    store = Store(data / "tasks.db")
    store.add_job("1912", title="谍影风云【单播版】")
    store.sync_tracks("1912", [])
    rows = []
    for i in range(1, n + 1):
        f = media / f"{i:03d} 第{i}章.m4a"
        if i in (1, 2):
            f.write_bytes(b"x")
            rows.append((f"t{i}", i, f"第{i}章-接受任务", "done", "", 0))
        elif i in (3, 4):
            rows.append((f"t{i}", i, f"第{i}章-接受任务", "failed",
                         "地址鉴权被拒（下一轮重取地址）", 0))
        elif i == 5:
            rows.append((f"t{i}", i, f"第{i}章-接受任务", "forbidden", "付费未购", 0))
        else:
            # done 但盘上没有：记了路径，文件不存在
            rows.append((f"t{i}", i, f"第{i}章-接受任务", "done",
                         "", 0))
    store._conn.executemany(
        "INSERT INTO track (track_id, album_id, idx, title, state, note, tries, path) "
        "VALUES (?,?,?,?,?,?,?,?)",
        [(t, "1912", i, ti, st, note, tries,
          str(media / f"{i:03d} 第{i}章.m4a") if st == "done" else "")
         for t, i, ti, st, note, tries in rows])
    store._conn.commit()
    store.close()
    return cfg


def test_gaps_lists_missing_and_ghosts(tmp_path, capsys):
    cfg = _setup(tmp_path)
    assert main(["--config", str(cfg), "gaps", "1912"]) == 0
    out = capsys.readouterr().out

    assert "1912" in out
    assert "缺 3" in out, "3、4、5 三集没落地"
    assert "失败 2" in out and "无权限 1" in out
    assert "地址鉴权被拒" in out, "原因要跟着集号一起显示"
    assert "标记为「完成」但盘上没有" in out, "ghost 要单独报"
    assert "resume 1912 --requeue" in out, "要给出下一步命令"


def test_gaps_is_quiet_when_everything_is_there(tmp_path, capsys):
    cfg = _setup(tmp_path)
    store = Store(tmp_path / "data" / "tasks.db")
    media = tmp_path / "media"
    for t in store.all_tracks("1912"):
        f = media / f"{t.idx:03d} 第{t.idx}章.m4a"
        f.write_bytes(b"x")
        store.mark(t.track_id, "done", path=str(f))
    store.close()

    assert main(["--config", str(cfg), "gaps", "1912"]) == 0
    assert "完好" in capsys.readouterr().out


def test_gaps_json_is_machine_readable(tmp_path, capsys):
    import json

    cfg = _setup(tmp_path)
    assert main(["--config", str(cfg), "gaps", "1912", "--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert len(data) == 1
    assert data[0]["album_id"] == "1912"
    assert [m["idx"] for m in data[0]["missing"]] == [3, 4, 5]
    assert [g["idx"] for g in data[0]["ghosts"]] == [6]


def test_gaps_limit_hides_but_counts(tmp_path, capsys):
    cfg = _setup(tmp_path, n=12)
    assert main(["--config", str(cfg), "gaps", "1912", "--limit", "2"]) == 0
    out = capsys.readouterr().out

    assert "还有" in out, "截断时要说明还剩多少条"
    assert main(["--config", str(cfg), "gaps", "1912", "--all"]) == 0
    assert "还有" not in capsys.readouterr().out


def test_gaps_repair_puts_ghosts_back_in_queue(tmp_path, capsys):
    """`--repair` 只动 ghost：状态回 pending、路径清空、次数归零。

    为什么需要它：ghost（done 但文件不在）以前只能手工改库。而
    `requeue` 是按状态批量放回的——同一张专辑里几千集好端端躺着，
    全放回等于重下整张。ghost 是**具体哪几集**，得按 id 放。
    """
    cfg = _setup(tmp_path)
    assert main(["--config", str(cfg), "gaps", "1912", "--repair"]) == 0
    out = capsys.readouterr().out
    assert "已修复" in out and "退回 pending" in out

    store = Store(tmp_path / "data" / "tasks.db")
    try:
        rows = {t.idx: t for t in store.all_tracks("1912")}
        assert rows[6].state == "pending", "ghost 回到队列"
        assert not rows[6].path, "旧路径要清掉，否则下一轮会以为有文件"
        assert rows[6].tries == 0
        # 好集不受影响——这是 --repair 与 requeue 的关键差别
        assert rows[1].state == "done" and rows[1].path
        assert rows[3].state == "failed", "failed 不归 --repair 管"
    finally:
        store.close()

    # 修完再查，ghost 应该消失
    assert main(["--config", str(cfg), "gaps", "1912"]) == 0
    assert "标记为「完成」但盘上没有" not in capsys.readouterr().out


def test_repair_without_gaps_is_a_noop(tmp_path, capsys):
    cfg = _setup(tmp_path)
    store = Store(tmp_path / "data" / "tasks.db")
    for t in store.all_tracks("1912"):
        if t.state == "done":
            store.mark(t.track_id, "done",
                       path=str(tmp_path / "media" / f"{t.idx:03d} 第{t.idx}章.m4a"))
    (tmp_path / "media" / "006 第6章.m4a").unlink(missing_ok=True)
    store.close()
    assert main(["--config", str(cfg), "gaps", "1912", "--repair"]) == 0
    assert "已修复" in capsys.readouterr().out


def test_gaps_repair_puts_ghosts_back_in_queue(tmp_path, capsys):
    """`--repair` 只动 ghost：状态回 pending、路径清空、次数归零。

    为什么需要它：ghost（done 但文件不在）以前只能手工改库。而
    `requeue` 是按状态批量放回的——同一张专辑里几千集好端端躺着，
    全放回等于重下整张。ghost 是**具体哪几集**，得按 id 放。
    """
    cfg = _setup(tmp_path)
    assert main(["--config", str(cfg), "gaps", "1912", "--repair"]) == 0
    out = capsys.readouterr().out
    assert "已修复" in out and "退回 pending" in out

    store = Store(tmp_path / "data" / "tasks.db")
    try:
        rows = {t.idx: t for t in store.all_tracks("1912")}
        assert rows[6].state == "pending", "ghost 回到队列"
        assert not rows[6].path, "旧路径要清掉，否则下一轮会以为有文件"
        assert rows[6].tries == 0
        # 好集不受影响——这是 --repair 与 requeue 的关键差别
        assert rows[1].state == "done" and rows[1].path
        assert rows[3].state == "failed", "failed 不归 --repair 管"
    finally:
        store.close()

    # 修完再查，ghost 应该消失
    assert main(["--config", str(cfg), "gaps", "1912"]) == 0
    assert "标记为「完成」但盘上没有" not in capsys.readouterr().out


def test_repair_without_gaps_is_a_noop(tmp_path, capsys):
    cfg = _setup(tmp_path)
    store = Store(tmp_path / "data" / "tasks.db")
    for t in store.all_tracks("1912"):
        if t.state == "done":
            store.mark(t.track_id, "done",
                       path=str(tmp_path / "media" / f"{t.idx:03d} 第{t.idx}章.m4a"))
    (tmp_path / "media" / "006 第6章.m4a").unlink(missing_ok=True)
    store.close()
    assert main(["--config", str(cfg), "gaps", "1912", "--repair"]) == 0
    assert "已修复" in capsys.readouterr().out


def test_gaps_survives_tracks_without_note(tmp_path, capsys):
    """刚入队、一集没跑的专辑：note 全是空的，`gaps` 不能崩。

    `"".splitlines()` 返回 `[]`，取 `[0]` 就是 IndexError——这条以前只在
    `--repair` 把 ghost 退回 pending（note 被清空）之后才暴露出来。
    """
    data = tmp_path / "data"
    cfg = tmp_path / "config.toml"
    cfg.write_text(f'[paths]\ndata_dir = "{data.as_posix()}"\n', encoding="utf-8")
    store = Store(data / "tasks.db")
    store.add_job("1912", title="新加的任务")
    store.sync_tracks("1912", [])
    store._conn.executemany(
        "INSERT INTO track (track_id, album_id, idx, title, state) VALUES (?,?,?,?,'pending')",
        [("t1", "1912", 1, "第1章"), ("t2", "1912", 2, "第2章")])
    store._conn.commit()
    store.close()

    assert main(["--config", str(cfg), "gaps", "1912"]) == 0
    out = capsys.readouterr().out
    assert "排队 2" in out


def test_gaps_survives_tracks_without_note(tmp_path, capsys):
    """刚入队、一集没跑的专辑：note 全是空的，`gaps` 不能崩。

    `"".splitlines()` 返回 `[]`，取 `[0]` 就是 IndexError——这条以前只在
    `--repair` 把 ghost 退回 pending（note 被清空）之后才暴露出来。
    """
    data = tmp_path / "data"
    cfg = tmp_path / "config.toml"
    cfg.write_text(f'[paths]\ndata_dir = "{data.as_posix()}"\n', encoding="utf-8")
    store = Store(data / "tasks.db")
    store.add_job("1912", title="新加的任务")
    store.sync_tracks("1912", [])
    store._conn.executemany(
        "INSERT INTO track (track_id, album_id, idx, title, state) VALUES (?,?,?,?,'pending')",
        [("t1", "1912", 1, "第1章"), ("t2", "1912", 2, "第2章")])
    store._conn.commit()
    store.close()

    assert main(["--config", str(cfg), "gaps", "1912"]) == 0
    out = capsys.readouterr().out
    assert "排队 2" in out
