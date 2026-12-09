# -*- coding: utf-8 -*-
"""队列排序：谁先跑由 `order_no` 决定，用户要能手工改。

两句要守住的话：
- 排序结果必须是**全量重写**，否则老库里一堆 `order_no=0` 的重复值排不动；
- 前端传来的列表里可能有别的标签页刚删掉的任务，不能凭它插出幽灵行。
"""
from __future__ import annotations

import json
import threading
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

import pytest

from stillstream.store import Store
from stillstream.web.api import Api
from stillstream.web.server import Handler
from stillstream.web.worker import Worker


def _store(tmp_path, ids=("a", "b", "c", "d")) -> Store:
    store = Store(tmp_path / "tasks.db")
    for aid in ids:
        store.add_job(aid, title=f"书 {aid}")
    return store


def test_initial_order_is_insertion_order(tmp_path):
    store = _store(tmp_path)
    assert store.ordered_job_ids() == ["a", "b", "c", "d"]
    store.close()


def test_move_to_top(tmp_path):
    store = _store(tmp_path)
    assert store.move_job("c", "top")
    assert store.ordered_job_ids() == ["c", "a", "b", "d"]
    store.close()


def test_move_to_bottom(tmp_path):
    store = _store(tmp_path)
    assert store.move_job("a", "bottom")
    assert store.ordered_job_ids() == ["b", "c", "d", "a"]
    store.close()


def test_move_up_and_down(tmp_path):
    store = _store(tmp_path)
    assert store.move_job("b", "up")
    assert store.ordered_job_ids() == ["b", "a", "c", "d"]
    assert store.move_job("b", "down")
    assert store.ordered_job_ids() == ["a", "b", "c", "d"]
    store.close()


def test_move_at_boundary_is_noop(tmp_path):
    store = _store(tmp_path)
    assert not store.move_job("a", "up")
    assert not store.move_job("d", "down")
    assert store.ordered_job_ids() == ["a", "b", "c", "d"]
    store.close()


def test_move_unknown_album(tmp_path):
    store = _store(tmp_path)
    assert not store.move_job("nope", "top")
    store.close()


def test_apply_order_rewrites_every_row(tmp_path):
    """老库里 order_no 可能全是 0（`add_job` 之前不写它），全量重写才排得动。"""
    store = _store(tmp_path)
    store._conn.execute("UPDATE job SET order_no=0")     # noqa: SLF001
    store._conn.commit()                                  # noqa: SLF001
    store.apply_job_order(["d", "c", "b", "a"])
    assert store.ordered_job_ids() == ["d", "c", "b", "a"]
    store.close()


def test_apply_order_drops_unknown_and_keeps_rest(tmp_path):
    """前端列表里混进已删任务：跳过它，其余照排，未列出的接在后面。"""
    store = _store(tmp_path)
    store.apply_job_order(["ghost", "c"])
    assert store.ordered_job_ids() == ["c", "a", "b", "d"]
    store.close()


def test_apply_order_ignores_empty(tmp_path):
    store = _store(tmp_path)
    assert store.apply_job_order([]) == 0
    assert store.ordered_job_ids() == ["a", "b", "c", "d"]
    store.close()


# ---------- HTTP ----------

def _config(tmp_path):
    cfg = tmp_path / "config.toml"
    cfg.write_text(
        "[paths]\n"
        f'data_dir = "{(tmp_path / "data").as_posix()}"\n'
        f'staging_dir = "{(tmp_path / "staging").as_posix()}"\n'
        "\n[web]\nport = 8765\nauto_start = false\n", encoding="utf-8")
    return cfg


@pytest.fixture()
def client(tmp_path):
    cfg = _config(tmp_path)
    worker = Worker(config_path=cfg, default_autopilot=False)
    Handler.api = Api(worker, config_path=cfg)
    Handler.token = ""
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()

    store = Store(tmp_path / "data" / "tasks.db")
    for aid in ("a", "b", "c"):
        store.add_job(aid, title=f"书 {aid}")
    store.close()

    base = f"http://127.0.0.1:{httpd.server_address[1]}"

    def call(method: str, path: str, body: dict | None = None):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(base + path, data=data, method=method)
        if data:
            req.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                return resp.status, json.loads(resp.read().decode() or "{}")
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read().decode() or "{}")

    yield call
    httpd.shutdown()
    httpd.server_close()


def test_api_move(client):
    status, body = client("POST", "/api/jobs/c/move", {"to": "top"})
    assert status == 200
    assert body["order"] == ["c", "a", "b"]
    assert body["position"] == 1

    status, body = client("GET", "/api/jobs")
    assert [j["album_id"] for j in body["jobs"]] == ["c", "a", "b"]


def test_api_move_unknown(client):
    status, body = client("POST", "/api/jobs/zzz/move", {"to": "top"})
    assert status == 404


def test_api_reorder(client):
    status, body = client("POST", "/api/jobs/order", {"order": ["b", "c", "a"]})
    assert status == 200
    assert body["order"] == ["b", "c", "a"]

    status, body = client("GET", "/api/jobs")
    assert [j["album_id"] for j in body["jobs"]] == ["b", "c", "a"]


def test_api_reorder_rejects_empty(client):
    status, _body = client("POST", "/api/jobs/order", {"order": []})
    assert status == 400


def test_cli_order_accepts_positional_and_flag(tmp_path, monkeypatch):
    """`order 1912 top` 和 `order 1912 --to top` 必须是同一件事。

    位置参数是手打字时最顺的写法，`--to` 是脚本里的写法；只支持一种，
    另一个就会在用户手里静默失败——argparse 会把 `top` 当成多余参数
    直接报错退出，命令整体不生效，还不改任何顺序。
    """
    from stillstream import cli

    # albumId 是纯数字（`parse_album_id` 会拒绝 "a"/"d" 这种），
    # 所以这里另建一份库，不用 _store 的字母 id。
    db = str(tmp_path / "tasks.db")
    s = Store(db)
    for aid in ("1111", "2222", "3333", "4444"):
        s.add_job(aid, title=f"书 {aid}")
    s.close()

    def ids():
        s = Store(db)
        try:
            return s.ordered_job_ids()
        finally:
            s.close()

    assert cli.main(["order", "4444", "top", "--db", db]) == 0
    assert ids() == ["4444", "1111", "2222", "3333"]

    assert cli.main(["order", "4444", "--to", "bottom", "--db", db]) == 0
    assert ids() == ["1111", "2222", "3333", "4444"]


def test_cli_order_accepts_positional_and_flag(tmp_path, monkeypatch):
    """`order 1912 top` 和 `order 1912 --to top` 必须是同一件事。

    位置参数是手打字时最顺的写法，`--to` 是脚本里的写法；只支持一种，
    另一个就会在用户手里静默失败——argparse 会把 `top` 当成多余参数
    直接报错退出，命令整体不生效，还不改任何顺序。
    """
    from stillstream import cli

    # albumId 是纯数字（`parse_album_id` 会拒绝 "a"/"d" 这种），
    # 所以这里另建一份库，不用 _store 的字母 id。
    db = str(tmp_path / "tasks.db")
    s = Store(db)
    for aid in ("1111", "2222", "3333", "4444"):
        s.add_job(aid, title=f"书 {aid}")
    s.close()

    def ids():
        s = Store(db)
        try:
            return s.ordered_job_ids()
        finally:
            s.close()

    assert cli.main(["order", "4444", "top", "--db", db]) == 0
    assert ids() == ["4444", "1111", "2222", "3333"]

    assert cli.main(["order", "4444", "--to", "bottom", "--db", db]) == 0
    assert ids() == ["1111", "2222", "3333", "4444"]
