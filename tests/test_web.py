# -*- coding: utf-8 -*-
"""Web 接口：起一个真的 HTTP 服务打请求，不 mock 传输层。

这些测试全部在临时目录里跑，碰不到用户的真实任务库和媒体库。
"""
from __future__ import annotations

import json
import re
import struct
import time
import threading
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest

from stillstream.domain.models import AlbumMeta, AlbumTrack
from stillstream.net import HttpClient
from stillstream.ratelimit import RateLimiter
from stillstream.store import Store
from stillstream.web import api as api_mod
from stillstream.web import server as server_mod
from stillstream.web.api import Api
from stillstream.web.server import Handler
from stillstream.web import worker as worker_mod
from stillstream.web.worker import Worker

TOKEN = "s3cret"


def _config(tmp_path: Path, *, token: str = "", data_dir: Path | None = None) -> Path:
    data = data_dir or (tmp_path / "data")
    cfg = tmp_path / "config.toml"
    cfg.write_text(
        "# 用户注释要保住\n"
        "[paths]\n"
        f'data_dir = "{data.as_posix()}"\n'
        f'staging_dir = "{(tmp_path / "staging").as_posix()}"\n'
        "\n[rate]\n"
        "per_hour = 300\n"
        "gap_min = 9\n"
        "gap_max = 16\n"
        "\n[web]\n"
        "port = 8765\n"
        f'token = "{token}"\n'
        "auto_start = false\n",
        encoding="utf-8",
    )
    return cfg


class Client:
    def __init__(self, base: str, token: str = ""):
        self.base = base
        self.token = token

    def text(self, path: str) -> tuple[int, str]:
        """取非 JSON 资源（页面、样式、脚本）。"""
        with urllib.request.urlopen(self.base + path, timeout=10) as resp:
            return resp.status, resp.read().decode("utf-8")

    def raw(self, path: str) -> tuple[int, str, bytes]:
        """取二进制资源（favicon 之类）：返回状态码、Content-Type 与原始字节。"""
        with urllib.request.urlopen(self.base + path, timeout=10) as resp:
            return (resp.status, resp.headers.get("Content-Type", ""),
                    resp.read())

    def request(self, method: str, path: str, body: dict | None = None):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(self.base + path, data=data, method=method)
        if data:
            req.add_header("Content-Type", "application/json")
        if self.token:
            req.add_header("X-Stillstream-Token", self.token)
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                return resp.status, json.loads(resp.read().decode() or "{}")
        except urllib.error.HTTPError as e:
            raw = e.read().decode()
            try:
                return e.code, json.loads(raw or "{}")
            except json.JSONDecodeError:
                return e.code, {"raw": raw}


@pytest.fixture()
def server(tmp_path, monkeypatch):
    cfg = _config(tmp_path)
    worker = Worker(config_path=cfg, default_autopilot=False)
    api = Api(worker, config_path=cfg)

    Handler.api = api
    Handler.token = ""          # 不带口令的实例，token 单独测
    Handler.ui_bytes = b"<html>ui</html>"
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    port = httpd.server_address[1]

    store = Store(tmp_path / "data" / "tasks.db")
    store.add_job("1001", title="三体 | 全本")
    store.sync_tracks("1001", [])
    store.close()

    yield Client(f"http://127.0.0.1:{port}"), tmp_path, cfg, api
    httpd.shutdown()
    httpd.server_close()


def test_ui_and_state(server):
    client, tmp_path, _cfg, _api = server
    status, body = client.request("GET", "/api/state")
    assert status == 200
    assert body["queue"]["jobs"] == 1
    assert body["worker"]["running"] is False
    assert body["paths"]["data"].endswith("data")
    assert body["settings_brief"]["per_hour"] == 300


def test_jobs_uses_clean_title(server):
    client, *_ = server
    status, body = client.request("GET", "/api/jobs")
    assert status == 200
    job = body["jobs"][0]
    assert job["album_id"] == "1001"
    assert job["title"] == "三体"          # 竖线后的运营说明去掉了
    assert job["state"] == "pending"


def test_add_rejects_bad_and_delisted(server, monkeypatch):
    client, *_ = server

    status, body = client.request("POST", "/api/add", {"album_id": "abc"})
    assert status == 400

    # 已下架专辑：接口字段全空
    monkeypatch.setattr(api_mod, "fetch_album_meta",
                        lambda http, aid: AlbumMeta(album_id=aid))
    status, body = client.request("POST", "/api/add", {"album_id": "2002"})
    assert status == 404
    assert "下架" in body["error"]


def test_add_ok(server, monkeypatch):
    client, *_ = server
    monkeypatch.setattr(
        api_mod, "fetch_album_meta",
        lambda http, aid: AlbumMeta(album_id=aid, title="沙丘 | 第一部",
                                    author="弗兰克", narrator="某人"))
    status, body = client.request("POST", "/api/add", {"album_id": "3003"})
    assert status == 200
    assert body["title"] == "沙丘"
    assert "沙丘" in body["folder"]
    status, body = client.request("GET", "/api/jobs")
    assert [j["album_id"] for j in body["jobs"]] == ["1001", "3003"]


def test_settings_roundtrip_keeps_comments(server):
    client, tmp_path, cfg, _api = server
    status, body = client.request("PUT", "/api/settings", {
        "rate": {"per_hour": 150, "gap_min": 5, "gap_max": 9},
        "risk": {"max_streak": 4, "trip_cooldown_min": 360},
        "web": {"auto_start": True, "idle_seconds": 120},
    })
    assert status == 200, body
    text = cfg.read_text(encoding="utf-8")
    assert "# 用户注释要保住" in text
    assert "per_hour = 150" in text
    assert "max_streak = 4" in text
    assert "trip_cooldown_min = 360" in text
    assert "auto_start = true" in text

    status, body = client.request("GET", "/api/settings")
    assert body["rate"]["per_hour"] == 150
    assert body["risk"]["max_streak"] == 4
    assert body["risk"]["trip_cooldown_min"] == 360


def test_settings_rejects_bad_quality(server):
    client, *_ = server
    status, body = client.request("PUT", "/api/settings",
                                  {"quality": {"prefer": "ultra"}})
    assert status == 400


def test_notify_settings_roundtrip(server):
    client, _tmp, cfg, _api = server
    status, body = client.request("GET", "/api/settings")
    assert body["notify"]["enabled"] is False
    assert "{log}" in body["notify"]["body"]

    status, body = client.request("PUT", "/api/settings", {"notify": {
        "enabled": True,
        "url": "http://192.168.2.11:7404/message",
        "timeout": 6,
        "body": '{"title": "{t}", "content": "{log}", "level": "{level}"}',
        "on_done": True, "on_failed": True, "on_risk": True,
        "on_paused": False, "on_start": True,
    }})
    assert status == 200, body
    status, body = client.request("GET", "/api/settings")
    assert body["notify"]["url"] == "http://192.168.2.11:7404/message"
    assert body["notify"]["enabled"] is True
    assert body["notify"]["on_start"] is True
    assert body["notify"]["on_paused"] is False
    # 模板存进去要还能读回来（字面量字符串，不带一堆转义）
    assert '"title": "{t}"' in cfg.read_text(encoding="utf-8")


def test_notify_settings_reject_bad_url_template_and_empty_url(server):
    client, *_ = server
    status, body = client.request("PUT", "/api/settings",
                                  {"notify": {"url": "192.168.2.11:7404"}})
    assert status == 400 and "http" in body["error"]

    status, body = client.request("PUT", "/api/settings",
                                  {"notify": {"body": '{"a": }'}})
    assert status == 400 and "JSON" in body["error"]

    # 开了推送却没填地址：拦在保存之前，别等下载完才发现发不出去
    status, body = client.request("PUT", "/api/settings",
                                  {"notify": {"enabled": True, "url": ""}})
    assert status == 400 and "地址" in body["error"]


def test_notify_test_endpoint_posts_current_form(server, sink):
    client, _tmp, _cfg, _api = server
    status, body = client.request("POST", "/api/notify/test", {
        "url": sink.url,
        "body": '{"title": "{t}", "content": "{log}", "level": "{level}"}',
        "timeout": 5,
    })
    assert status == 200, body
    assert body["ok"] is True
    assert len(sink.requests) == 1
    sent = json.loads(sink.requests[0]["body"])
    assert "测试推送" in sent["title"]
    assert sent["level"] == "info"


def test_notify_test_endpoint_warns_saved_push_is_disabled(server, sink):
    """测试推送不看 enabled；测试成功但不能把它当成「真实事件会推送」。"""
    client, *_ = server
    status, body = client.request("POST", "/api/notify/test", {"url": sink.url})
    assert status == 200, body
    assert body["ok"] is True
    assert body["effective"]["enabled"] is False
    assert body["effective"]["url_set"] is False
    assert "真实下载事件不会推送" in body["warning"]
    assert "启用推送" in body["warning"]


def test_notify_test_endpoint_warns_saved_events_are_empty(server, sink):
    """只测试地址/模板，不检查订阅时机，会把「一个时机都没勾」藏起来。"""
    client, *_ = server
    status, body = client.request("PUT", "/api/settings", {"notify": {
        "enabled": True,
        "url": sink.url,
        "on_done": False, "on_failed": False, "on_risk": False,
        "on_paused": False, "on_start": False,
    }})
    assert status == 200, body

    status, body = client.request("POST", "/api/notify/test", {"url": sink.url})
    assert status == 200, body
    assert body["effective"]["enabled"] is True
    assert body["effective"]["events"] == []
    assert "没勾选任何推送时机" in body["warning"]


def test_notify_test_endpoint_warns_form_url_is_not_saved(server, sink):
    """表单地址可能与已保存地址不同：测试成功只证明表单地址能收。"""
    client, *_ = server
    saved_url = "http://127.0.0.1:9/saved-hook"
    status, body = client.request("PUT", "/api/settings", {"notify": {
        "enabled": True,
        "url": saved_url,
        "on_done": True, "on_failed": True, "on_risk": True,
    }})
    assert status == 200, body

    status, body = client.request("POST", "/api/notify/test", {"url": sink.url})
    assert status == 200, body
    assert body["effective"]["url_set"] is True
    assert body["effective"]["events"] == [
        "album_done", "album_failed", "risk"]
    assert "尚未保存的地址" in body["warning"]


def test_notify_test_endpoint_has_no_warning_when_saved_config_ready(server, sink):
    """启用、地址、订阅时机都落盘后，测试成功就不该再吓唬人。"""
    client, *_ = server
    status, body = client.request("PUT", "/api/settings", {"notify": {
        "enabled": True,
        "url": sink.url,
        "on_done": True, "on_failed": True, "on_risk": True,
    }})
    assert status == 200, body

    status, body = client.request("POST", "/api/notify/test", {"url": sink.url})
    assert status == 200, body
    assert body["effective"] == {
        "enabled": True, "url_set": True,
        "events": ["album_done", "album_failed", "risk"],
    }
    assert body["warning"] == ""


def test_notify_test_endpoint_rejects_garbage(server):
    client, *_ = server
    status, body = client.request("POST", "/api/notify/test", {"url": ""})
    assert status == 400
    status, body = client.request("POST", "/api/notify/test",
                                  {"url": "ftp://x/y"})
    assert status == 400


def test_settings_masks_cookie_and_accepts_new_one(server):
    client, _tmp, cfg, _api = server
    status, body = client.request("GET", "/api/settings")
    assert body["cookie"]["has_cookie"] is False

    status, _ = client.request("PUT", "/api/settings",
                               {"cookie": {"value": "1&_token=" + "x" * 40}})
    assert status == 200
    assert "1&_token=" in cfg.read_text(encoding="utf-8")

    status, body = client.request("GET", "/api/settings")
    assert body["cookie"]["has_cookie"] is True
    assert "……" in body["cookie"]["masked"]          # 只回掩码


def test_save_settings_response_hides_token_and_cookie(server):
    """回归：保存设置响应不回显明文口令/Cookie（代理与日志会留存响应体）。"""
    client, _tmp, _cfg, _api = server
    secret_token = "MySup3rSecretToken99"
    secret_cookie = "1&_token=" + "z" * 40
    status, body = client.request("PUT", "/api/settings", {
        "web": {"token": secret_token},
        "cookie": {"value": secret_cookie},
    })
    assert status == 200
    raw = json.dumps(body, ensure_ascii=False)
    assert secret_token not in raw, "响应泄露了明文口令"
    assert secret_cookie not in raw, "响应泄露了明文 Cookie"
    # 字段仍要回，前端据此判断保存了哪些段
    assert "web" in body["saved"] and "cookie" in body["saved"]


def test_delete_keeps_library_root_when_last_file_removed(server):
    """回归：删掉库根目录下最后一个文件，不应把配置里的库根目录一起删掉。"""
    client, tmp_path, cfg, _api = server
    # 文件直接放在 staging 根下：p.parent 就是白名单根本身，旧代码会把它
    # 当空目录 rmdir 掉，把用户配置的库根一起删了。
    root = tmp_path / "staging"
    root.mkdir(parents=True, exist_ok=True)
    audio = root / "0001 第1集.m4a"
    audio.write_bytes(b"x" * 10)

    store = Store(tmp_path / "data" / "tasks.db")
    store._conn.execute(
        "INSERT INTO track (track_id, album_id, idx, title, state, path) "
        "VALUES ('t1','1001',1,'第1集','done',?)", (str(audio),))
    store._conn.commit()
    store.close()

    status, body = client.request("DELETE", "/api/jobs/1001?with_files=1&yes=1")
    assert status == 200 and body["files_removed"] == 1
    assert not audio.exists()
    assert root.exists(), "库根目录不该被 rmdir 掉"


def test_delete_preview_then_confirm(server):
    client, tmp_path, _cfg, _api = server
    audio = tmp_path / "staging" / "1001" / "0001 第1集.m4a"
    audio.parent.mkdir(parents=True)
    audio.write_bytes(b"x" * 10)

    store = Store(tmp_path / "data" / "tasks.db")
    store._conn.execute(
        "INSERT INTO track (track_id, album_id, idx, title, state, path) "
        "VALUES ('t1','1001',1,'第1集','done',?)", (str(audio),))
    store._conn.commit()
    store.close()

    status, body = client.request("DELETE", "/api/jobs/1001?with_files=1")
    assert status == 200
    assert body["need_confirm"] is True
    assert body["files"] == [str(audio)]
    assert audio.exists()                       # 预览不动文件

    store = Store(tmp_path / "data" / "tasks.db")
    assert store.job("1001") is not None        # 预览也不动库
    store.close()

    status, body = client.request("DELETE", "/api/jobs/1001?with_files=1&yes=1")
    assert status == 200
    assert body["files_removed"] == 1
    assert not audio.exists()
    store = Store(tmp_path / "data" / "tasks.db")
    assert store.job("1001") is None
    store.close()


def test_board_returns_snapshot_then_unchanged(server):
    """/api/board 一次给全；rev 没变时只回空壳，前端连 DOM 都不用碰。"""
    client, *_ = server
    status, body = client.request("GET", "/api/board")
    assert status == 200
    assert body["state"]["queue"]["jobs"] == 1
    assert [j["album_id"] for j in body["jobs"]] == ["1001"]
    assert "logs" not in body          # 没传 since 就不带日志

    status, again = client.request("GET", f"/api/board?rev={body['rev']}")
    assert status == 200
    assert again == {"rev": body["rev"], "unchanged": True}

    status, full = client.request("GET", f"/api/board?rev=0&since=0")
    assert "logs" in full              # 带 since 才回日志


def test_board_rev_changes_after_write(server):
    client, tmp_path, *_ = server
    _, first = client.request("GET", "/api/board")

    store = Store(tmp_path / "data" / "tasks.db")
    store.set_job_state("1001", "paused", note="用户暂停")
    store.close()

    _, second = client.request("GET", f"/api/board?rev={first['rev']}")
    assert second.get("unchanged") is not True
    assert second["jobs"][0]["state"] == "paused"


def test_running_job_without_worker_is_marked_interrupted(server):
    """库里写着「下载中」而线程其实没跑（进程被杀 / 容器重启过）。

    这时顶栏是「空闲」，卡片却还挂着绿色的「下载中」——看着像在下，其实
    一动不动。状态不能改（自愈逻辑靠它认孤儿），但标签必须说实话。
    """
    client, tmp_path, *_ = server
    store = Store(tmp_path / "data" / "tasks.db")
    store.set_job_state("1001", "running")
    store.close()

    _, body = client.request("GET", "/api/jobs")
    job = body["jobs"][0]
    assert job["state"] == "running"          # 状态留着，交给 heal_jobs 接回
    assert job["interrupted"] is True
    assert job["label"] == "已中断"


def test_running_job_with_live_worker_is_not_interrupted(server):
    """线程在跑时，同一个状态就该是正常的「下载中」。"""
    client, tmp_path, _, api = server
    store = Store(tmp_path / "data" / "tasks.db")
    store.set_job_state("1001", "running")
    store.close()

    class _FakeWorker:
        def status(self):
            return {"running": True, "current": {}, "quota": {}, "budget": {}}

        log_seq = 0

    api.worker = _FakeWorker()
    _, body = client.request("GET", "/api/jobs")
    job = body["jobs"][0]
    assert job["interrupted"] is False
    assert job["label"] == "下载中"


def test_finished_job_reports_finished_at(server):
    """下完的卡片右下角要能说清「什么时候下完的」，而不是留一片空白。"""
    client, tmp_path, *_ = server
    store = Store(tmp_path / "data" / "tasks.db")
    store.set_job_state("1001", "done")
    store.close()

    _, body = client.request("GET", "/api/jobs")
    job = body["jobs"][0]
    assert job["label"] == "已完成"
    assert job["finished_at"] and job["finished_at"] > 0


def test_queue_reports_effective_rate_and_finished_jobs(server):
    """ETA 按「配额与曲间抖动里较小的那层」算。

    配额 300 集/h，曲间 9~16s（均值 12.5s ≈ 288 集/h），真实速度是 288。
    按 300 报时间会乐观 4%，几百集的专辑差出小半个钟头。
    """
    client, tmp_path, *_ = server
    _, body = client.request("GET", "/api/state")
    assert body["queue"]["rate"] == 288.0
    assert body["queue"]["jobs_done"] == 0

    store = Store(tmp_path / "data" / "tasks.db")
    store.set_job_state("1001", "done")
    store.close()
    _, body = client.request("GET", "/api/state")
    assert body["queue"]["jobs_done"] == 1


def test_add_writes_total_so_queue_shows_count(server, monkeypatch):
    """刚识别完就入队时还没同步章节，读 album.total 才不会显示「0 集」。"""
    client, *_ = server
    monkeypatch.setattr(
        api_mod, "fetch_album_meta",
        lambda http, aid: AlbumMeta(album_id=aid, title="沙丘",
                                    track_count=42))
    status, body = client.request("POST", "/api/add", {"album_id": "4004"})
    assert status == 200

    _, jobs = client.request("GET", "/api/jobs")
    added = next(j for j in jobs["jobs"] if j["album_id"] == "4004")
    assert added["track_count"] == 42
    assert added["left"] == 42


def test_autostart_skips_after_user_stop(tmp_path, monkeypatch):
    """上次是用户主动停止的，容器重启不该自己又跑起来。"""
    cfg = tmp_path / "config.toml"
    cfg.write_text('[paths]\n'
                   f'data_dir = "{(tmp_path / "data").as_posix()}"\n'
                   '\n[web]\nauto_start = true\n', encoding="utf-8")
    worker = Worker(config_path=cfg, default_autopilot=False)

    store = Store(tmp_path / "data" / "tasks.db")
    store.add_job("7001", title="有待下的")
    store.set_flag("run_state", "stopped")
    store.close()

    started: list = []
    monkeypatch.setattr(worker, "start",
                        lambda **kw: (started.append(kw), (True, "开跑"))[1])
    ok, message = worker.autostart_if_needed()
    assert ok is False
    assert "停止" in message
    assert started == []               # 没有偷偷开线程


def test_autostart_runs_when_last_state_is_idle(tmp_path, monkeypatch):
    cfg = tmp_path / "config.toml"
    cfg.write_text('[paths]\n'
                   f'data_dir = "{(tmp_path / "data").as_posix()}"\n'
                   '\n[web]\nauto_start = true\n', encoding="utf-8")
    worker = Worker(config_path=cfg, default_autopilot=False)
    store = Store(tmp_path / "data" / "tasks.db")
    store.add_job("7002", title="有待下的")
    store.set_flag("run_state", "idle")
    store.close()

    started: list = []
    monkeypatch.setattr(worker, "start",
                        lambda **kw: (started.append(kw), (True, "开跑"))[1])
    ok, _msg = worker.autostart_if_needed()
    assert ok is True and started and started[0]["autopilot"] is True


def test_autostart_respects_auto_start_off(tmp_path):
    cfg = _config(tmp_path)            # 这份配置 auto_start = false
    worker = Worker(config_path=cfg, default_autopilot=False)
    ok, message = worker.autostart_if_needed()
    assert ok is False
    assert "auto_start" in message


def test_limiter_is_reused_across_rounds(tmp_path):
    """限速器跨轮复用：每轮新建等于每小时配额被清零。"""
    from stillstream.config import load_config, patch_config

    cfg_path = _config(tmp_path)
    worker = Worker(config_path=cfg_path, default_autopilot=False)
    cfg = load_config(cfg_path)

    first = worker._limiter_for(cfg)
    assert worker._limiter_for(cfg) is first       # 同一份配置不重建

    first.served = 7
    patch_config(cfg_path, {"rate": {"per_hour": 120}})
    changed = worker._limiter_for(load_config(cfg_path))
    assert changed is not first                    # 参数变了才换新的
    assert changed.per_hour == 120
    assert changed.served == 7                     # 界面上的数字别掉回 0


def test_delete_keeps_files_outside_library_roots(server):
    """库目录外的路径一律不删：换过目录 / 库被外部写过时，那可能是别人的文件。"""
    client, tmp_path, _cfg, _api = server
    inside = tmp_path / "staging" / "1001" / "0001 第1集.m4a"
    outside = tmp_path / "elsewhere" / "别处.m4a"
    for p in (inside, outside):
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b"x" * 10)

    store = Store(tmp_path / "data" / "tasks.db")
    store._conn.executemany(
        "INSERT INTO track (track_id, album_id, idx, title, state, path) "
        "VALUES (?,?,'1','x','done',?)",
        [("t1", "1001", str(inside)), ("t2", "1001", str(outside))])
    store._conn.commit()
    store.close()

    status, body = client.request("DELETE", "/api/jobs/1001?with_files=1")
    assert status == 200
    assert body["files"] == [str(inside)]
    assert body["outside"] == [str(outside)]

    status, body = client.request("DELETE", "/api/jobs/1001?with_files=1&yes=1")
    assert status == 200
    assert body["files_removed"] == 1
    assert body["files_kept"] == 1
    assert not inside.exists()
    assert outside.exists()             # 白名单外的文件必须还在
    assert "未删" in body["message"]


def test_ui_assets_are_served_from_disk(tmp_path):
    """ui.html 引用的 css/js 与 `ui/` 下的模块都必须真的能取到。

    拆成 ES module 之后最容易漏的就是这个：入口改好了、某个模块忘了登记，
    浏览器只报一个 404，页面停在骨架不动。
    """
    from stillstream.web import server as server_mod

    cfg = _config(tmp_path)
    worker = Worker(config_path=cfg, default_autopilot=False)
    Handler.api = Api(worker, config_path=cfg)
    Handler.token = ""
    Handler.ui_bytes = server_mod.UI_FILE.read_bytes()
    Handler.assets = server_mod.load_assets()
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{httpd.server_address[1]}"
    try:
        client = Client(base)
        status, html = client.text("/")
        assert status == 200
        assert "/ui.css" in html and "/ui.js" in html
        assert 'type="module"' in html          # 模块加载方式变了，别退回成普通脚本

        status, css = client.text("/ui.css")
        assert status == 200 and "--accent" in css

        status, js = client.text("/ui.js")
        assert status == 200 and "import" in js

        # 每个模块都得有自己的 URL，且内容非空
        modules = sorted(server_mod.MODULE_DIR.glob("*.js"))
        assert len(modules) >= 5               # core/jobs/settings/logs/board
        for f in modules:
            status, body = client.text(f"/ui/{f.name}")
            assert status == 200, f"{f.name} 没被服务出来"
            assert len(body) > 200, f"{f.name} 内容像是空的"

        status, board = client.text("/ui/board.js")
        assert status == 200 and "api/board" in board

        # 标签页图标：以前 /favicon.ico 回 204 空响应，标签页是默认白纸。
        # 现在必须真把打包好的 ICO 发出去，且页面要显式声明它。
        assert 'href="/favicon.ico"' in html
        status, ctype, ico = client.raw("/favicon.ico")
        assert status == 200
        assert ctype.startswith("image/x-icon"), ctype
        magic, kind, count = struct.unpack_from("<HHH", ico, 0)
        assert (magic, kind) == (0, 1), "不是 ICO 头（应为 00 00 01 00）"
        assert count >= 3, f"ICO 里只有 {count} 个尺寸，标签页/任务栏都要够用"
        # 每个条目都应指向合法的 PNG（ICO 条目里内嵌 PNG，偏移别越界）
        for i in range(count):
            w, _h, _cc, _res, _planes, _bpp, size, off = struct.unpack_from(
                "<BBBBHHII", ico, 6 + 16 * i)
            assert w in (0, 16, 32, 48, 64, 256), w
            assert ico[off:off + 8] == b"\x89PNG\r\n\x1a\n", f"条目 {i} 不是 PNG"
            assert off + size <= len(ico)
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_frontend_imports_resolve():
    """入口与模块之间的相对 import 都要落在真实文件上。

    这是「拆模块」第二类常见故障：改名了但引用没跟上。浏览器报错在控制台，
    服务端日志一片安静，只能靠这条测试兜住。
    """
    from stillstream.web import server as server_mod

    web = server_mod.WEB_DIR
    entry = (web / "ui.js").read_text(encoding="utf-8")
    targets = set(re.findall(r'from\s+"\./([^"]+)"', entry))
    assert targets, "ui.js 应该只是装配入口，靠 import 把模块拉进来"
    for rel in targets:
        assert (web / rel).is_file(), f"ui.js 引用了不存在的 {rel}"

    for f in sorted((web / "ui").glob("*.js")):
        text = f.read_text(encoding="utf-8")
        for rel in re.findall(r'from\s+"\./([^"]+)"', text):
            assert (f.parent / rel).is_file(), f"{f.name} 引用了不存在的 {rel}"


def test_web_assets_are_declared_as_package_data():
    """web 目录下的前端文件必须都在 pyproject 的 package-data 里。

    `load_assets()` 启动时无条件读 ui.html/css/js 和 favicon.ico：源码里跑测试
    全都找得到，但 wheel / 容器里少一个就是进程起不来。这类错只能靠这里拦。
    """
    import fnmatch
    import tomllib
    from pathlib import Path

    from stillstream.web import server as server_mod

    root = Path(__file__).resolve().parent.parent
    meta = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))
    patterns = meta["tool"]["setuptools"]["package-data"]["stillstream.web"]

    web = server_mod.WEB_DIR
    files = [p for p in web.iterdir()
             if p.is_file() and p.suffix in (".html", ".css", ".js", ".ico")]
    files += list((web / "ui").glob("*.js"))
    assert files
    for f in files:
        rel = f.relative_to(web).as_posix()
        assert any(fnmatch.fnmatch(rel, pat) for pat in patterns), \
            f"{rel} 没写进 pyproject 的 package-data，打包后容器里会缺文件"


def test_token_required(tmp_path):
    cfg = _config(tmp_path, token=TOKEN)
    worker = Worker(config_path=cfg, default_autopilot=False)
    api = Api(worker, config_path=cfg)
    Handler.api = api
    Handler.token = TOKEN
    Handler.ui_bytes = b"<html>ui</html>"
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{httpd.server_address[1]}"
    try:
        anon = Client(base)
        assert anon.request("GET", "/api/state")[0] == 401
        ok = Client(base, token=TOKEN)
        assert ok.request("GET", "/api/state")[0] == 200
        # 页面本身不校验，口令只挡数据
        with urllib.request.urlopen(base + "/", timeout=5) as resp:
            assert resp.status == 200
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_startup_banner_never_prints_token(tmp_path, capsys, monkeypatch):
    """回归：访问口令不得出现在启动日志（docker logs 会持久化它）。"""
    cfg = _config(tmp_path, token=TOKEN)
    monkeypatch.setattr(server_mod.ThreadingHTTPServer, "serve_forever",
                        lambda self, *a, **k: None)
    monkeypatch.setattr(server_mod.ThreadingHTTPServer, "shutdown",
                        lambda self, *a, **k: None)
    # kickoff 线程也别真的去 autostart（会改任务库/打日志干扰断言）
    monkeypatch.setattr(Worker, "autostart_if_needed",
                        lambda self: (False, "test"))
    server_mod.serve(cfg_from_toml(cfg))
    out = capsys.readouterr().out
    assert TOKEN not in out, "启动横幅泄露了明文口令"
    assert "口令   已启用" in out


def cfg_from_toml(path: Path):
    """把测试用的 config.toml 读成 serve() 要的 Config 对象。"""
    from stillstream.config import load_config
    return load_config(path)


def test_500_does_not_echo_exception_text(tmp_path, monkeypatch):
    """回归：兜底 500 不再把 str(e)（路径/堆栈细节）回给客户端。"""
    cfg = _config(tmp_path)
    worker = Worker(config_path=cfg, default_autopilot=False)
    api = Api(worker, config_path=cfg)
    Handler.api = api
    Handler.token = ""
    Handler.ui_bytes = b"x"

    def explode(*a, **k):
        raise RuntimeError("/home/secret/内部路径 不该出现在响应里")

    monkeypatch.setattr(api, "get", explode)
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{httpd.server_address[1]}"
    try:
        status, body = Client(base).request("GET", "/api/state")
        assert status == 500
        assert body["error"] == "服务器内部错误，请查看控制台日志"
        assert "内部路径" not in json.dumps(body)
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_oversized_body_does_not_poison_connection(tmp_path):
    """回归：超限 body 被排空并断开连接，下一条请求不会读到残留字节。"""
    cfg = _config(tmp_path)
    worker = Worker(config_path=cfg, default_autopilot=False)
    api = Api(worker, config_path=cfg)
    Handler.api = api
    Handler.token = ""
    Handler.ui_bytes = b"x"
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{httpd.server_address[1]}"
    try:
        # 发一个超过 2MB 的 POST body，服务端应回 400/500 并断开
        big = json.dumps({"x": "a" * (3 * 1024 * 1024)}).encode()
        req = urllib.request.Request(base + "/api/settings", data=big,
                                     method="POST")
        req.add_header("Content-Type", "application/json")
        try:
            urllib.request.urlopen(req, timeout=10).read()
        except urllib.error.HTTPError:
            pass
        # 同一连接视角：新请求仍能正常拿到 health（服务端进程没被污染）
        with urllib.request.urlopen(base + "/api/health", timeout=10) as r:
            assert r.status == 200 and json.loads(r.read())["ok"] is True
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_stop_when_idle_is_harmless(tmp_path):
    worker = Worker(config_path=_config(tmp_path), default_autopilot=False)
    ok, message = worker.stop()
    assert ok is False
    assert "没有在跑" in message
    assert worker.status()["running"] is False


def test_settings_keeps_crlf_line_endings(tmp_path):
    """Windows 上的 config.toml 是 CRLF，写回别把整份文件改成 LF。"""
    data = tmp_path / "data"
    cfg = tmp_path / "config.toml"
    cfg.write_bytes(
        ("# 注释\r\n[paths]\r\n"
         f'data_dir = "{data.as_posix()}"\r\n'
         "\r\n[rate]\r\nper_hour = 300\r\n").encode("utf-8"))

    worker = Worker(config_path=cfg, default_autopilot=False)
    api = Api(worker, config_path=cfg)
    status, _ = api.save_settings({"rate": {"per_hour": 200}})
    assert status == 200
    raw = cfg.read_bytes()
    assert b"\r\n" in raw and raw.count(b"\n") == raw.count(b"\r\n")
    assert b"per_hour = 200" in raw
    assert b"# \xe6\xb3\xa8\xe9\x87\x8a" in raw      # 注释还在


def test_settings_on_empty_dir_writes_clean_config(tmp_path):
    """容器里没有 config.toml 时，网页保存是唯一入口——写出来的文件要能直接用。

    之前这里是「空文件 -> 先补一个空行 -> 再写 section」，结果是开头一个
    孤零零的换行，看着像文件坏了（内容其实能解析）。顺带确认多段之间有空行。
    """
    from stillstream.config import load_config
    from stillstream.web.api import Api
    from stillstream.web.worker import Worker

    data = tmp_path / "data"
    cfg = tmp_path / "config.toml"
    assert not cfg.exists()

    worker = Worker(config_path=cfg, default_autopilot=False)
    api = Api(worker, config_path=cfg)
    status, _ = api.save_settings({"rate": {"per_hour": 240, "sync_minutes": 30}})
    assert status == 200

    text = cfg.read_text(encoding="utf-8")
    assert not text.startswith("\n")          # 别在开头留空行
    assert text.startswith("[rate]\n")
    assert "sync_minutes = 30" in text
    assert "\n\n[risk]\n" in text             # 段与段之间要断开

    back = load_config(cfg)
    assert back.per_hour == 240
    assert back.sync_minutes == 30
    assert back.cooldown_min == 60            # 没提交的段用默认值，不是被写坏


def test_paused_job_still_counts_as_pending(tmp_path):
    """暂停是队列的常态，首页不能因此显示「待下载 0 集」。"""
    cfg = _config(tmp_path)
    store = Store(tmp_path / "data" / "tasks.db")
    store.add_job("1001", title="三体")
    store.sync_tracks("1001", [AlbumTrack(f"t{i}", f"第{i}集", i) for i in (1, 2, 3)])
    store.mark("t1", "done", path="a.m4a")
    store.set_job_state("1001", "paused")
    store.close()

    api = Api(Worker(config_path=cfg, default_autopilot=False), config_path=cfg)
    status, body = api.get("/api/state", {})
    assert status == 200
    assert body["queue"]["done"] == 1
    assert body["queue"]["pending"] == 2
    # 300 集/小时下 2 集不足 0.1 小时，ETA 会取整成 0；只验口径不验具体值
    assert body["queue"]["eta_hours"] >= 0


# ---- 识别（只读，不入队） ----
def test_probe_reports_counts_and_does_not_enqueue(server, monkeypatch):
    client, tmp_path, cfg, api = server
    monkeypatch.setattr(
        api_mod, "fetch_album_meta",
        lambda http, aid: AlbumMeta(album_id=aid, title="沙丘 | 第一部",
                                    author="弗兰克", narrator="某人",
                                    track_count=100, avg_duration=600))
    status, body = client.request("POST", "/api/probe", {"album_id": "4004"})
    assert status == 200
    assert body["title"] == "沙丘"                 # 竖线后的说明去掉
    assert body["track_count"] == 100
    assert body["avg_duration"] == 600
    assert body["total_seconds"] == 60000
    assert body["eta_hours"] == 0.3                # 100 集 / 300 集每小时
    assert body["per_hour"] == 300
    assert body["in_queue"] is False
    # 只是认一认，不该写进队列
    status, body = client.request("GET", "/api/jobs")
    assert [j["album_id"] for j in body["jobs"]] == ["1001"]


def test_probe_marks_album_already_in_queue(server, monkeypatch):
    client, *_ = server
    monkeypatch.setattr(
        api_mod, "fetch_album_meta",
        lambda http, aid: AlbumMeta(album_id=aid, title="三体",
                                    track_count=10, avg_duration=60))
    status, body = client.request("POST", "/api/probe", {"album_id": "1001"})
    assert status == 200
    assert body["in_queue"] is True
    assert body["state"] == "pending"
    assert body["label"] == "排队"


def test_probe_rejects_bad_id(server):
    client, *_ = server
    status, body = client.request("POST", "/api/probe", {"album_id": "not-an-id"})
    assert status == 400
    assert "不合法" in body["error"]


def test_probe_unknown_album(server, monkeypatch):
    client, *_ = server
    monkeypatch.setattr(api_mod, "fetch_album_meta",
                        lambda http, aid: AlbumMeta(album_id=aid))
    status, body = client.request("POST", "/api/probe", {"album_id": "9999"})
    assert status == 404


# ---- 全局控制：开始 / 暂停 / 停止 要真的能管整个队列 ----
def test_prepare_queue_heals_orphan_running_job(tmp_path):
    """线程死掉后任务卡在 running：next_job 只捡 pending，会被永久跳过。

    这正是「点开始下载没反应」的来源，启动前必须接回来。
    """
    cfg = _config(tmp_path)
    worker = Worker(config_path=cfg, default_autopilot=False)
    store = Store(tmp_path / "data" / "tasks.db")
    store.add_job("2002", title="孤儿任务")
    store.set_job_state("2002", "running")
    store.close()

    stale, resumed, retried, fixed = worker._prepare_queue()
    assert (stale, resumed, retried, fixed) == (1, 0, 0, 0)
    store = Store(tmp_path / "data" / "tasks.db")
    assert store.job("2002")["state"] == "pending"
    store.close()


def test_prepare_queue_resumes_paused_and_failed(tmp_path):
    cfg = _config(tmp_path)
    worker = Worker(config_path=cfg, default_autopilot=False)
    db = tmp_path / "data" / "tasks.db"
    store = Store(db)
    store.add_job("3001", title="暂停的")
    store.add_job("3002", title="失败的")
    store.sync_tracks("3002", [AlbumTrack(track_id="t1", title="第1集", index=1)])
    store.mark("t1", "failed", bump_tries=True)
    store.set_job_state("3001", "paused", note="用户暂停")
    store.set_job_state("3002", "failed", note="剩余 1 集待重试")
    store.close()

    assert worker._prepare_queue() == (0, 1, 1, 0)
    store = Store(db)
    assert {j["album_id"] for j in store.jobs(("pending",))} == {"3001", "3002"}
    # 没撞满上限的失败集放回 pending，tries 不清零
    assert store.counts("3002")["pending"] == 1
    store.close()


def test_start_on_empty_queue_says_why(tmp_path):
    worker = Worker(config_path=_config(tmp_path), default_autopilot=False)
    ok, msg = worker.start()
    assert ok is False
    assert "没有待下载" in msg
    assert not worker.running


def test_concurrent_start_spawns_only_one_thread(tmp_path, monkeypatch):
    """回归：两个并发 /api/run 只能起一条下载线程。

    start() 的「检查 running → 建线程 → start」没有互斥时，双击/多标签/
    网络重试会让两个请求都通过 `if self.running`，各起一条线程；_thread
    只记住后一条，第一条从此脱离 pause/stop/wait_idle 控制——双份配额、
    风控信号混叠、两条线程抢写同一个 tasks.db。
    """
    cfg = _config(tmp_path)
    worker = Worker(config_path=cfg, default_autopilot=False)
    db = tmp_path / "data" / "tasks.db"
    store = Store(db)
    store.add_job("1001", title="三体")
    store.sync_tracks("1001", [])
    store.close()

    # 让第一个 start 停在「检查 running 之后、建线程之前」。修复前，第二个
    # start 会一起穿过这段窗口、各自建一条线程；修复后它被 _start_lock 挡在
    # 入口，等第一个建好线程后看到 running=True 而返回「已经在跑了」。
    entered = threading.Event()
    release = threading.Event()
    calls = []

    real_prepare = worker._prepare_queue

    def gated_prepare(*a, **kw):
        calls.append(1)
        if len(calls) == 1:
            entered.set()
            release.wait(5)
        return real_prepare(*a, **kw)

    monkeypatch.setattr(worker, "_prepare_queue", gated_prepare)
    # 别让真线程去下载：用一个能停住的事件代替 _run 主体
    hold = threading.Event()

    def fake_run():
        hold.wait(5)

    monkeypatch.setattr(worker, "_run", fake_run)

    results = []

    def fire():
        results.append(worker.start())

    t1 = threading.Thread(target=fire)
    t1.start()
    assert entered.wait(5), "第一个 start 没有进入临界区"
    t2 = threading.Thread(target=fire)
    t2.start()
    time.sleep(0.2)          # 给第二个 start 足够时间撞上 _start_lock
    release.set()            # 放行第一个，让它走完建线程
    for t in (t1, t2):
        t.join(timeout=10)

    assert not any(t.is_alive() for t in (t1, t2)), "start 调用不应挂住"
    assert sum(1 for ok, _ in results if ok) == 1, (
        f"只允许一个 start 成功起线程，实际 {results}")
    assert any("已经在跑了" in msg for ok, msg in results if not ok), results
    workers = [t for t in threading.enumerate()
               if t.name == "stillstream-worker"]
    assert len(workers) == 1, f"应只有一条 worker 线程，实际 {len(workers)}"
    worker.stop()
    hold.set()
    worker.wait_idle(timeout=5)


def test_pause_marks_every_running_job(tmp_path, monkeypatch):
    """队列模式下 _album_id 可能还是空的，只按它标就会漏。"""
    cfg = _config(tmp_path)
    worker = Worker(config_path=cfg, default_autopilot=False)
    db = tmp_path / "data" / "tasks.db"
    store = Store(db)
    for aid in ("4001", "4002"):
        store.add_job(aid, title=aid)
        store.set_job_state(aid, "running")
    store.close()

    monkeypatch.setattr(Worker, "running", property(lambda self: True))
    ok, _msg = worker.pause()
    assert ok and worker._paused is True
    store = Store(db)
    assert {j["album_id"] for j in store.jobs(("paused",))} == {"4001", "4002"}
    store.close()


class _DummySrc:
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def test_run_once_heals_job_when_round_raises(tmp_path, monkeypatch):
    """未知异常（曾经是缺 device_info 的裸 OSError）不能把线程带走。"""
    cfg = _config(tmp_path)
    worker = Worker(config_path=cfg, default_autopilot=False)
    db = tmp_path / "data" / "tasks.db"
    store = Store(db)
    store.add_job("5001", title="会崩的")
    store.close()

    def boom(*_a, **_k):
        s = Store(db)
        s.set_job_state("5001", "running", note="")
        s.close()
        raise OSError("模拟打包漏了 device_info_default.json")

    # 编排已经收到 pipeline，Worker 只是把 run_targets 引进自己命名空间
    monkeypatch.setattr(worker_mod, "run_targets", boom)
    monkeypatch.setattr(worker_mod, "PcSource", lambda *_a, **_k: _DummySrc())

    assert worker._run_once(None, None) is True      # 不抛
    store = Store(db)
    job = store.job("5001")
    assert job["state"] == "pending"
    assert "中断" in job["note"]
    store.close()


def test_retry_requeues_failed_tracks(server):
    client, tmp_path, _cfg, _api = server
    db = tmp_path / "data" / "tasks.db"
    store = Store(db)
    store.sync_tracks("1001", [AlbumTrack(track_id=f"9{i}", title=f"第{i}集",
                                          index=i) for i in (1, 2, 3)])
    for tid in ("91", "92", "93"):
        for _ in range(3):
            store.mark(tid, "failed", bump_tries=True)   # tries 撞满
    store.set_job_state("1001", "failed", note="剩余 3 集待重试")
    store.close()

    status, body = client.request("POST", "/api/jobs/1001/retry")
    assert status == 200
    assert "3" in body["message"]
    store = Store(db)
    assert store.job("1001")["state"] == "pending"
    assert store.counts("1001")["pending"] == 3
    assert all(t.tries == 0 for t in store.all_tracks("1001"))
    store.close()


def test_retry_unknown_job(server):
    client, *_ = server
    status, body = client.request("POST", "/api/jobs/9999/retry")
    assert status == 404


def test_retry_all_clears_counts_and_starts(server, monkeypatch):
    """「全部重试并继续」：撞满上限的集要清零，然后立刻开跑。

    这条路由存在的理由：`heal_jobs` 重排失败集时**故意**不清零 `tries`，
    于是撞满上限的集永远停在 failed，任务被接回 pending 也一集都下不了——
    队列安静地停在「没有待下载的任务」，用户只看到点开始没反应。
    """
    client, tmp_path, _cfg, api = server
    db = tmp_path / "data" / "tasks.db"
    store = Store(db)
    store.sync_tracks("1001", [AlbumTrack(track_id=f"8{i}", title=f"第{i}集",
                                          index=i) for i in (1, 2)])
    for tid in ("81", "82"):
        for _ in range(3):
            store.mark(tid, "failed", bump_tries=True)
    store.set_job_state("1001", "failed", note="剩余 2 集待重试")
    store.close()

    calls = []
    monkeypatch.setattr(api.worker, "start",
                        lambda *a, **k: (calls.append((a, k)) or (True, "开始下载队列")))

    status, body = client.request("POST", "/api/jobs/retry-all", {})
    assert status == 200, body
    assert body["jobs"] == 1 and body["tracks"] == 2
    assert calls and calls[0][1]["reset_risk"] is True   # 人工动作，顺手清风控闸门

    store = Store(db)
    assert store.job("1001")["state"] == "pending"
    assert store.counts("1001")["pending"] == 2
    assert all(t.tries == 0 for t in store.all_tracks("1001"))
    store.close()


def test_retry_all_without_failures_is_409(server):
    """没有任何失败集时别假装成功：那会让「点了没反应」换个马甲回来。"""
    client, _tmp, _cfg, api = server
    called = []
    api.worker.start = lambda *a, **k: called.append(1) or (True, "")
    status, body = client.request("POST", "/api/jobs/retry-all", {})
    assert status == 409
    assert "没有待重试" in body["message"]
    assert not called


def test_album_brief_only_trusts_http_covers(tmp_path):
    """「正在下载」那条上的封面只认 http(s)。

    老库里存过相对路径，塞进 `<img src>` 只会得到一个破图标——不如不给，
    前端退回按书名首字的色块。
    """
    cfg = _config(tmp_path)
    worker = Worker(config_path=cfg, default_autopilot=False)  # noqa: F841
    store = Store(tmp_path / "data" / "tasks.db")
    store.upsert_album("6001", title="沙丘 | 第一部",
                       cover_url="https://imagev2.xmcdn.com/a.jpg")
    store.add_job("6001", title="沙丘 | 第一部")
    store.upsert_album("6002", title="红月", cover_url="/cover/local.png")
    store.add_job("6002", title="红月")
    title, cover = worker_mod._album_brief(store, "6001")
    assert title == "沙丘"                  # 竖线后的运营说明去掉了
    assert cover.startswith("https://")
    _title, cover2 = worker_mod._album_brief(store, "6002")
    assert cover2 == ""                    # 相对路径不给前端
    store.close()


def test_start_points_at_retry_when_only_exhausted_tracks_left(tmp_path):
    """只剩撞满上限的失败集时，「开始」要指一条能走的路，而不是静默起线程。"""
    cfg = _config(tmp_path)
    worker = Worker(config_path=cfg, default_autopilot=False)
    store = Store(tmp_path / "data" / "tasks.db")
    store.add_job("5001", title="卡住的")
    store.sync_tracks("5001", [AlbumTrack(track_id="71", title="第1集", index=1)])
    for _ in range(3):
        store.mark("71", "failed", bump_tries=True)
    store.set_job_state("5001", "failed", note="剩余 1 集待重试")
    store.close()

    assert worker._has_pending() is False
    ok, message = worker.start(None, None)
    assert ok is False
    assert "全部重试" in message and "1" in message
    assert worker.running is False        # 一个线程都别起


def test_worker_skips_rounds_while_risk_gate_is_closed(tmp_path):
    """闸门落着时连 HttpClient 都不建：这一轮一个请求都不发。"""
    cfg = _config(tmp_path)
    worker = Worker(config_path=cfg, default_autopilot=False)
    store = Store(tmp_path / "data" / "tasks.db")
    store.add_job("4001", title="被风控的")
    store.set_risk_trip_until(time.time() + 3600)
    store.close()

    assert worker._run_once(None, None) is False
    assert worker._trip_left() > 0
    # 闸门期内别一睡四小时：最多 15 分钟醒一次，设置改动能较快生效
    assert worker._wait_seconds() <= 900
    store = Store(tmp_path / "data" / "tasks.db")
    assert store.job_state("4001") == "pending"       # 任务没被碰
    store.close()


def test_manual_start_clears_the_gate(tmp_path):
    """换了 Cookie 点「开始」：内存和任务库两处都要清，否则下一轮又接回来。"""
    cfg = _config(tmp_path)
    worker = Worker(config_path=cfg, default_autopilot=False)
    store = Store(tmp_path / "data" / "tasks.db")
    store.set_risk_trip_until(time.time() + 3600)
    store.close()

    worker._limiter = RateLimiter(per_hour=100, gap=(1.0, 1.0))
    worker._limiter.restore_trip(time.time() + 3600)
    assert worker._limiter.tripped

    worker._clear_risk_gate()

    assert not worker._limiter.tripped
    store = Store(tmp_path / "data" / "tasks.db")
    assert store.risk_trip_until() == 0.0
    store.close()


def test_degraded_tls_is_reported_once(tmp_path):
    """没装 curl_cffi 不是错误，但必须让用户知道指纹降级了——只提示一次。"""
    worker = Worker(config_path=_config(tmp_path), default_autopilot=False)
    worker._http = HttpClient("chrome", 10)
    worker._http._degraded = True          # 模拟没装 curl_cffi

    worker._warn_if_degraded_tls()
    worker._warn_if_degraded_tls()

    hits = [t for _s, _ts, t in worker._logs if "curl_cffi" in t]
    assert len(hits) == 1 and "TLS 指纹" in hits[0]


# ---------------- 单任务控制（每个任务自己一个「开始」） ----------------

def _fake_start(record):
    def start(album_id=None, limit=None, *, autopilot=None,
              reset_risk=False, resume_others=True):
        record.update(album_id=album_id, reset_risk=reset_risk,
                      resume_others=resume_others, autopilot=autopilot)
        return True, "已开始"
    return start


def test_start_single_job_only_resumes_that_one(server, monkeypatch):
    """单任务「开始」不能把别的暂停任务一起接回来——那是「全部开始」的语义。"""
    client, tmp_path, _cfg, api = server
    store = Store(tmp_path / "data" / "tasks.db")
    store.set_job_state("1001", "paused", note="用户暂停")
    store.close()

    record: dict = {}
    monkeypatch.setattr(api.worker, "start", _fake_start(record))
    status, body = client.request("POST", "/api/jobs/1001/start")
    assert status == 200, body
    assert record["album_id"] == "1001"
    assert record["resume_others"] is False
    # 手动点开始才清风控闸门；自动调度不能清
    assert record["reset_risk"] is True
    # 单任务开始不能把整个队列交给自动调度（auto_start=true 的机器会一路跑完）
    assert record["autopilot"] is False

    store = Store(tmp_path / "data" / "tasks.db")
    assert store.job("1001")["state"] == "pending"
    store.close()


def test_start_single_job_rejects_done_and_missing(server, monkeypatch):
    client, tmp_path, _cfg, api = server
    monkeypatch.setattr(api.worker, "start", _fake_start({}))
    store = Store(tmp_path / "data" / "tasks.db")
    store.set_job_state("1001", "done")
    store.close()

    status, body = client.request("POST", "/api/jobs/1001/start")
    assert status == 409
    assert "下完" in body["error"]

    status, body = client.request("POST", "/api/jobs/9999/start")
    assert status == 404


def test_start_single_job_jumps_queue_when_busy(server, monkeypatch):
    """线程正忙：不打断当前这张，只把它挪到队首。"""
    client, tmp_path, _cfg, api = server
    store = Store(tmp_path / "data" / "tasks.db")
    store.add_job("2002", title="沙丘")
    store.close()

    class Alive:
        def is_alive(self):
            return True

    monkeypatch.setattr(api.worker, "_thread", Alive())
    monkeypatch.setattr(api.worker, "_paused", False)
    monkeypatch.setattr(api.worker, "_album_id", "1001")
    started = []
    monkeypatch.setattr(api.worker, "start",
                        lambda *a, **k: started.append(a) or (True, "x"))

    status, body = client.request("POST", "/api/jobs/2002/start")
    assert status == 200, body
    assert "下完后开始" in body["message"]
    assert started == []            # 不该重启线程

    store = Store(tmp_path / "data" / "tasks.db")
    assert [j["album_id"] for j in store.jobs()][0] == "2002"
    store.close()


def test_ui_has_per_job_and_global_controls(server):
    """顶栏要能全局控制，每张卡要能单独控制——两边都得有。"""
    client, *_ = server
    text = (Path(__file__).parent.parent / "src" / "stillstream" / "web" / "ui.html").read_text(
        encoding="utf-8")
    for node in ("btnAllStart", "btnAllPause", "btnAllStop", "tabBtn-jobs",
                 "tabBtn-settings", "tabBtn-logs"):
        assert node in text
    js = (Path(__file__).parent.parent / "src" / "stillstream" / "web" / "ui" / "jobs.js").read_text(
        encoding="utf-8")
    # 每张卡的操作按钮由 actionButtons 生成，走 /api/jobs/<id>/<动作>
    assert "function actionButtons" in js
    assert "/api/jobs/${id}/${action}" in js
    for action in ('"start"', '"pause"', '"retry"'):
        assert action in js


def test_jobs_filter_and_drag_are_wired(server):
    """筛选（进行中 / 已完成）与拖拽手柄都必须真的接上。

    这两处坏起来都「看着没事」：筛选没做，一个号攒几百本下完的书会把要盯的
    那几张挤到首屏外；手柄漏设 `draggable`，dragstart 永不触发，界面上明明
    有个抓手、拖起来毫无反应——上一版重做卡片时就是这么掉的。
    """
    client, *_ = server
    root = Path(__file__).parent.parent / "src" / "stillstream" / "web"
    html = (root / "ui.html").read_text(encoding="utf-8")
    js = (root / "ui" / "jobs.js").read_text(encoding="utf-8")

    assert 'id="jobFilter"' in html, "任务页要有筛选控件"
    for key in ("active", "done", "all"):
        assert f'data-filter="{key}"' in html
    assert 'data-filter="active"' in html and 'class="seg on"' in html, \
        "默认选中的必须是「进行中」"

    assert 'return "active"' in js, "没存过偏好时默认进行中"
    assert "grip.draggable = true" in js, "手柄不可拖 = 拖拽永远不触发"
    assert '"/api/jobs/order"' in js, "拖完要把完整顺序提交回去"


# ---------------- 单任务控制（每个任务自己一个「开始」） ----------------


# ---------------- 取地址超时能在页面上调 ----------------

def test_settings_can_save_api_timeout(tmp_path):
    """`[net] api_timeout` 以前只能在 config.toml 手改，设置页要能调。

    0 是「自动」（min(音频流, 12)），得原样写回 0 而不是被 clamp 成别的数。
    """
    from stillstream.config import load_config
    from stillstream.web.api import Api
    from stillstream.web.worker import Worker

    cfg = _config(tmp_path)
    api = Api(Worker(config_path=cfg, default_autopilot=False), config_path=cfg)

    status, _ = api.save_settings({"net": {"api_timeout": 20}})
    assert status == 200
    text = cfg.read_text(encoding="utf-8")
    assert "[net]" in text and "api_timeout = 20" in text
    assert load_config(cfg).api_timeout == 20

    status, _ = api.save_settings({"net": {"api_timeout": 0}})
    assert status == 200
    assert load_config(cfg).api_timeout == 0          # 0 还是 0，没被当成缺失


def test_settings_net_does_not_touch_audio_timeout(tmp_path):
    """只提交 api_timeout 时，同段的 `timeout`（音频流）不能被顺手改回默认。"""
    from stillstream.config import load_config
    from stillstream.web.api import Api
    from stillstream.web.worker import Worker

    cfg = _config(tmp_path)
    cfg.write_text(cfg.read_text(encoding="utf-8") + "\n[net]\ntimeout = 45\n",
                   encoding="utf-8")
    api = Api(Worker(config_path=cfg, default_autopilot=False), config_path=cfg)
    status, _ = api.save_settings({"net": {"api_timeout": 8}})
    assert status == 200
    back = load_config(cfg)
    assert back.timeout == 45
    assert back.api_timeout == 8


def test_settings_shows_effective_api_timeout(tmp_path):
    """填 0 时页面要能看到真正生效的秒数，而不是让人猜 min(30, 12)。"""
    from stillstream.web.api import Api
    from stillstream.web.worker import Worker

    cfg = _config(tmp_path)
    api = Api(Worker(config_path=cfg, default_autopilot=False), config_path=cfg)

    status, body = api.get("/api/settings", {})
    assert status == 200
    assert body["net"]["api_timeout"] == 0
    assert body["net"]["api_timeout_effective"] == 12
    assert body["net"]["timeout"] == 30


def test_ui_exposes_api_timeout_field():
    """前端要真有这个 input。少一个 id，loadSettings 会在那一行炸掉，
    整个设置页停在空白——比「调不了」更糟（tokenState 那次就是这样）。"""
    root = Path(__file__).parent.parent / "src" / "stillstream" / "web"
    html = (root / "ui.html").read_text(encoding="utf-8")
    js = (root / "ui" / "settings.js").read_text(encoding="utf-8")
    assert 'id="f-api-timeout"' in html
    assert 'id="apiTimeoutState"' in html
    assert '#f-api-timeout' in js
    assert "net: {" in js              # 保存时要带上这一段


def test_ui_exposes_api_timeout_field():
    """前端要真有这个 input。少一个 id，loadSettings 会在那一行炸掉，
    整个设置页停在空白——比「调不了」更糟（tokenState 那次就是这样）。"""
    root = Path(__file__).parent.parent / "src" / "stillstream" / "web"
    html = (root / "ui.html").read_text(encoding="utf-8")
    js = (root / "ui" / "settings.js").read_text(encoding="utf-8")
    assert 'id="f-api-timeout"' in html
    assert 'id="apiTimeoutState"' in html
    assert '#f-api-timeout' in js
    assert "net: {" in js              # 保存时要带上这一段


def test_settings_can_save_audio_timeout_and_auto_follows(tmp_path):
    """音频流超时也能在页面上调；取地址填 0（自动）时要跟着它走。"""
    from stillstream.config import load_config
    from stillstream.web.api import Api
    from stillstream.web.worker import Worker

    cfg = _config(tmp_path)
    api = Api(Worker(config_path=cfg, default_autopilot=False), config_path=cfg)

    status, _ = api.save_settings({"net": {"timeout": 60, "api_timeout": 0}})
    assert status == 200
    back = load_config(cfg)
    assert back.timeout == 60
    assert back.api_timeout == 0

    status, body = api.get("/api/settings", {})
    assert status == 200
    assert body["net"]["timeout"] == 60
    assert body["net"]["api_timeout_effective"] == 12      # 仍是 min(60, 12)

    # 音频流调到 8 秒时，自动的接口超时不能反超它
    api.save_settings({"net": {"timeout": 8, "api_timeout": 0}})
    _, body = api.get("/api/settings", {})
    assert body["net"]["api_timeout_effective"] == 8


def test_settings_clamps_net_timeouts(tmp_path):
    """乱填的值要落在合理区间，别写出 0 秒超时（那样每次请求都立刻失败）。"""
    from stillstream.config import load_config
    from stillstream.web.api import Api
    from stillstream.web.worker import Worker

    cfg = _config(tmp_path)
    api = Api(Worker(config_path=cfg, default_autopilot=False), config_path=cfg)

    api.save_settings({"net": {"timeout": 0, "api_timeout": 999}})
    back = load_config(cfg)
    assert back.timeout == 5              # 下限
    assert back.api_timeout == 120        # 上限


def test_settings_can_save_audio_timeout_and_auto_follows(tmp_path):
    """音频流超时也能在页面上调；取地址填 0（自动）时要跟着它走。"""
    from stillstream.config import load_config
    from stillstream.web.api import Api
    from stillstream.web.worker import Worker

    cfg = _config(tmp_path)
    api = Api(Worker(config_path=cfg, default_autopilot=False), config_path=cfg)

    status, _ = api.save_settings({"net": {"timeout": 60, "api_timeout": 0}})
    assert status == 200
    back = load_config(cfg)
    assert back.timeout == 60
    assert back.api_timeout == 0

    status, body = api.get("/api/settings", {})
    assert status == 200
    assert body["net"]["timeout"] == 60
    assert body["net"]["api_timeout_effective"] == 12      # 仍是 min(60, 12)

    # 音频流调到 8 秒时，自动的接口超时不能反超它
    api.save_settings({"net": {"timeout": 8, "api_timeout": 0}})
    _, body = api.get("/api/settings", {})
    assert body["net"]["api_timeout_effective"] == 8


def test_new_key_lands_above_section_separator(tmp_path):
    """给已有段落补键时，空行要留在段与段之间，别把一段劈成两截。

    第一次从设置页保存 `api_timeout` 就会走这条路：原来写出的是
    `timeout = 25` / 空行 / `api_timeout = 9` / `[rate]`。
    """
    from stillstream.config import load_config, patch_config

    cfg = tmp_path / "config.toml"
    cfg.write_text("[net]\ntimeout = 25\n\n[rate]\nper_hour = 300\n",
                   encoding="utf-8")
    patch_config(cfg, {"net": {"api_timeout": 9}})

    text = cfg.read_text(encoding="utf-8")
    assert "timeout = 25\napi_timeout = 9\n\n[rate]" in text
    assert load_config(cfg).api_timeout == 9
    assert load_config(cfg).per_hour == 300


def test_jobs_carry_cover_and_credits(tmp_path):
    """任务卡要能显示封面与作者：这两个字段在 album 表里躺着，但以前没被带出来。

    前端拿不到就只能画一个灰方块，`同名专辑` 也分不清。
    """
    from stillstream.store import Store
    from stillstream.web.view import render_jobs
    from stillstream.config import load_config

    cfg = _config(tmp_path)
    made = load_config(cfg)
    store = Store(tmp_path / "data" / "tasks.db")
    store.upsert_album("1001", title="三体 | 全本", author="刘慈欣",
                       narrator="紫襟",
                       cover_url="https://img.example/c.jpg")
    store.add_job("1001", title="三体 | 全本")
    rows = store.jobs()
    store.close()

    job = render_jobs(made, rows, running=False)[0]
    assert job["author"] == "刘慈欣"
    assert job["narrator"] == "紫襟"
    assert job["cover"] == "https://img.example/c.jpg"
    # 没同步过的专辑也不能因为 SQL 改成 LEFT JOIN 而丢字段
    assert job["title"] == "三体"


# ---- 集级抽屉：哪一集、为什么、单独怎么办 ----

def _seed_three_tracks(tmp_path: Path, *, folder: str = "三体") -> str:
    """造一本 3 集的书：1 集成功、1 集失败 3 次（撞满上限）、1 集待下。"""
    from types import SimpleNamespace

    cfg = _config(tmp_path)
    store = Store(tmp_path / "data" / "tasks.db")
    store.upsert_album("1001", title="三体", total=3)
    store.add_job("1001", title="三体", folder=folder, total=3)
    store.sync_tracks("1001", [
        SimpleNamespace(track_id="t1", index=1, title="第1集 科学边界"),
        SimpleNamespace(track_id="t2", index=2, title="第2集 台球"),
        SimpleNamespace(track_id="t3", index=3, title="第3集 射手"),
    ])
    store.mark("t1", "done", path="/x/0001.m4a", file_size=1024)
    for _ in range(3):
        store.mark("t2", "failed", note="下载中断（已收 8.0 MB / 10.0 MB）",
                   bump_tries=True)
    store.close()
    return cfg


def test_job_tracks_defaults_to_failed_and_marks_exhausted(tmp_path):
    """默认只看失败集，且要标明「撞满上限」——不然用户会一直点任务级重试。"""
    from stillstream.web.api import Api
    from stillstream.web.worker import Worker

    cfg = _seed_three_tracks(tmp_path)
    api = Api(Worker(config_path=cfg, default_autopilot=False), config_path=cfg)

    status, body = api.get("/api/jobs/1001/tracks", {})
    assert status == 200
    assert body["filter"] == "failed"
    assert body["counts"] == {"pending": 1, "done": 1, "failed": 1,
                              "forbidden": 0, "skipped": 0}
    assert body["matched"] == 1
    assert len(body["tracks"]) == 1
    t = body["tracks"][0]
    assert (t["track_id"], t["idx"]) == ("t2", 2)
    assert t["tries"] == 3 and t["exhausted"] is True
    # 备注要原样带出来：那一行字就是「为什么」本身
    assert "已收 8.0 MB" in t["note"]
    assert body["title"] == "三体"


def test_job_tracks_all_state_and_limit(tmp_path):
    """`all` 取全部；limit 截断时要报出匹配总数，否则用户以为只剩这么多。"""
    from stillstream.web.api import Api
    from stillstream.web.worker import Worker

    cfg = _seed_three_tracks(tmp_path)
    api = Api(Worker(config_path=cfg, default_autopilot=False), config_path=cfg)

    status, body = api.get("/api/jobs/1001/tracks", {"state": "all"})
    assert status == 200
    assert [t["idx"] for t in body["tracks"]] == [1, 2, 3]
    assert body["matched"] == 3

    status, body = api.get("/api/jobs/1001/tracks",
                           {"state": "all", "limit": "2"})
    assert status == 200
    assert [t["idx"] for t in body["tracks"]] == [1, 2]
    assert body["matched"] == 3, "截断了也要说总共几集"


def test_job_tracks_rejects_unknown_state_and_missing_job(tmp_path):
    from stillstream.web.api import Api
    from stillstream.web.worker import Worker

    cfg = _seed_three_tracks(tmp_path)
    api = Api(Worker(config_path=cfg, default_autopilot=False), config_path=cfg)

    status, body = api.get("/api/jobs/1001/tracks", {"state": "bogus"})
    assert status == 400 and "未知的集状态" in body["error"]

    status, _ = api.get("/api/jobs/9999/tracks", {})
    assert status == 404


def test_retry_track_only_touches_that_track(tmp_path):
    """单集重排不能连带别人：555 集的书里卡 1 集，不该让 554 集重下。"""
    from stillstream.web.api import Api
    from stillstream.web.worker import Worker
    from stillstream.store import Store

    cfg = _seed_three_tracks(tmp_path)
    api = Api(Worker(config_path=cfg, default_autopilot=False), config_path=cfg)

    store = Store(tmp_path / "data" / "tasks.db")
    for tid in ("t2", "t3"):
        store.mark(tid, "failed", note="断了", bump_tries=True)
    store.set_job_state("1001", "failed", note="有失败集")
    store.close()

    status, body = api.post("/api/tracks/t2/retry", {}, {})
    assert status == 200 and body["ok"] is True
    assert body["idx"] == 2

    store = Store(tmp_path / "data" / "tasks.db")
    t2, t3 = store.track("t2"), store.track("t3")
    assert (t2.state, t2.tries, t2.note) == ("pending", 0, "")
    assert (t3.state, t3.tries) == ("failed", 1), "别动别的集"
    # 任务本身是 failed 时必须回到 pending：自动调度只捡 pending
    assert store.job_state("1001") == "pending"
    store.close()


def test_retry_track_can_clear_the_part_file(tmp_path):
    """对端不认断点时，那个 `.part` 留着每轮只能换回同一个前缀，得能删。"""
    from stillstream.web.api import Api
    from stillstream.web.worker import Worker

    cfg = _seed_three_tracks(tmp_path, folder="三体")
    api = Api(Worker(config_path=cfg, default_autopilot=False), config_path=cfg)

    album_dir = tmp_path / "staging" / "三体"
    album_dir.mkdir(parents=True)
    mine = album_dir / "0002 第2集 台球.m4a.part"
    other = album_dir / "0001 第1集 科学边界.m4a.part"
    mine.write_bytes(b"x" * 64)
    other.write_bytes(b"y" * 64)

    # 不带 clear_part：只重排，断点留着（下一轮还能续传）
    status, body = api.post("/api/tracks/t2/retry", {}, {})
    assert status == 200 and body["removed"] == []
    assert mine.exists()

    status, body = api.post("/api/tracks/t2/retry", {}, {"clear_part": True})
    assert status == 200
    assert body["removed"] == ["0002 第2集 台球.m4a.part"]
    assert not mine.exists()
    assert other.exists(), "别删别的集的断点"


def test_retry_track_missing_track_is_404(tmp_path):
    from stillstream.web.api import Api
    from stillstream.web.worker import Worker

    cfg = _seed_three_tracks(tmp_path)
    api = Api(Worker(config_path=cfg, default_autopilot=False), config_path=cfg)
    status, body = api.post("/api/tracks/nope/retry", {}, {})
    assert status == 404 and "不在库里" in body["error"]


def test_job_list_carries_failed_count(tmp_path):
    """任务卡上的「N 集失败」入口靠这个字段；没有它入口永远显示不出来。"""
    from stillstream.config import load_config
    from stillstream.store import Store
    from stillstream.web.view import render_jobs

    cfg = _seed_three_tracks(tmp_path)
    made = load_config(cfg)
    store = Store(tmp_path / "data" / "tasks.db")
    rows = store.jobs()
    store.close()

    job = render_jobs(made, rows, running=False)[0]
    assert job["failed_count"] == 1
    assert job["done_count"] == 1


def test_restart_hint_only_when_endpoint_really_changed(tmp_path):
    """设置页整块 web 每次都提交：不动端口就不该说「重启生效」。

    以前按「提交里有没有 port」判断，改一个磁盘下限也会被告知
    「端口/监听地址已变，重启服务后生效」——这句话说多了就没人信了。
    """
    from stillstream.web.api import Api
    from stillstream.web.worker import Worker

    cfg = _config(tmp_path)
    api = Api(Worker(config_path=cfg, default_autopilot=False), config_path=cfg)
    same = {"host": "127.0.0.1", "port": 8765}

    _, body = api.save_settings({"paths": {"min_free_gb": 3}, "web": dict(same)})
    assert body["restart_needed"] is False
    assert body["message"] == "已保存，下一轮下载生效"

    _, body = api.save_settings({"web": {**same, "port": 8899}})
    assert body["restart_needed"] is True
    assert "重启" in body["message"]


def test_board_rev_changes_after_settings_save(server):
    """设置保存后 rev 必须变：否则首页 ETA / 集速 / 本小时上限整段不刷新。"""
    client, _tmp, _cfg, _api = server
    _, first = client.request("GET", "/api/board")
    status, body = client.request("PUT", "/api/settings",
                                  {"rate": {"per_hour": 120}})
    assert status == 200 and body["ok"] is True
    _, second = client.request("GET", f"/api/board?rev={first['rev']}")
    assert second.get("unchanged") is not True
    assert second["state"]["queue"]["rate"] == 120.0


def test_start_while_paused_only_runs_the_named_album(tmp_path):
    """暂停中点单任务「开始」：只跑这一张，不能顺手把整条队列放出来。"""
    cfg = _config(tmp_path)
    worker = Worker(config_path=cfg, default_autopilot=True)

    class Alive:
        def is_alive(self):
            return True

    worker._thread = Alive()
    worker._paused = True
    worker._autopilot = True
    calls = []
    worker._prepare_queue = lambda resume_others=True: (
        calls.append(resume_others) or (0, 0, 0, 0))

    ok, _msg = worker.start("1001", 5, autopilot=False, resume_others=False)
    assert ok
    assert calls == [False]
    assert worker._paused is False
    assert worker._mode == "single"
    assert worker._album_id == "1001"
    assert worker._run_album == "1001"
    assert worker._run_limit == 5
    assert worker._autopilot is False
    assert worker._budget.limit == 5
    # 暂停写进库的是 paused；恢复必须改回 running，否则容器重启后会被
    # autostart_if_needed 当成「用户主动暂停」而不再自动开跑。
    assert worker.run_state() == "running"
    # 暂停写进库的是 paused；恢复必须改回 running，否则容器重启后会被
    # autostart_if_needed 当成「用户主动暂停」而不再自动开跑。
    assert worker.run_state() == "running"


def test_forbidden_tracks_excluded_from_progress(tmp_path):
    """会员专享集不该拉低进度：100 集里 3 集无权限，进度分母是 97。"""
    from stillstream.config import load_config
    from stillstream.store import Store
    from stillstream.web.view import render_jobs, render_state

    cfg = _config(tmp_path)
    made = load_config(cfg)
    store = Store(tmp_path / "data" / "tasks.db")
    store.add_job("1001", title="三体", total=10)
    store.sync_tracks("1001", [AlbumTrack(f"t{i}", f"第{i}集", i)
                               for i in range(1, 11)])
    for i in range(1, 8):
        store.mark(f"t{i}", "done", path=f"/x/{i}.m4a")
    for i in range(8, 11):
        store.mark(f"t{i}", "forbidden", note="会员专享")
    rows = store.jobs()
    store.close()

    job = render_jobs(made, rows, running=False)[0]
    assert job["forbidden_count"] == 3
    assert job["left"] == 0
    assert job["percent"] == 100.0
    state = render_state(made, rows, worker_status={})
    assert state["queue"]["total"] == 7
    assert state["queue"]["done"] == 7


def test_worker_log_buffer_matches_page_limit(tmp_path):
    """页面写「最多留 800 行」，服务端缓冲也得是 800。"""
    worker = Worker(config_path=_config(tmp_path), default_autopilot=False)
    for i in range(805):
        worker.log(f"line {i}")
    lines, _last = worker.logs_since(0)
    assert len(lines) == 800
    assert lines[0]["text"] == "line 5"


def test_resume_from_pause_resets_stale_budget_and_limit(tmp_path):
    """暂停时残留的已用尽预算，不能把恢复后的新一轮直接拦下。"""
    from stillstream.runner import TrackBudget

    cfg = _config(tmp_path)
    worker = Worker(config_path=cfg, default_autopilot=True)

    class Alive:
        def is_alive(self):
            return True

    worker._thread = Alive()
    worker._paused = True
    worker._run_limit = 10
    worker._budget = TrackBudget(10)
    worker._budget.consume(10)                 # 上一轮刚好用完
    worker._prepare_queue = lambda resume_others=True: (0, 0, 0, 0)

    ok, _msg = worker.start(None, None, reset_risk=True)
    assert ok
    assert worker.run_state() == "running"
    assert worker._run_limit is None
    assert worker._budget.limit is None and worker._budget.used == 0
    assert worker._budget.exhausted is False


def test_start_while_tripped_auto_thread_clears_gate(tmp_path):
    """熔断时自动模式的线程还活着，点「开始」必须真的清闸门，而不是回「已经在跑了」。"""
    cfg = _config(tmp_path)
    worker = Worker(config_path=cfg, default_autopilot=True)

    class Alive:
        def is_alive(self):
            return True

    worker._thread = Alive()
    worker._paused = False
    limiter = RateLimiter(per_hour=100, gap=(0.0, 0.0))
    limiter.trip()
    worker._limiter = limiter

    ok, _msg = worker.start(None, None, reset_risk=False)
    assert not ok and limiter.tripped

    ok, msg = worker.start(None, None, reset_risk=True)
    assert ok and "风控" in msg
    assert limiter.tripped is False
    assert worker._wake.is_set()
    assert worker.run_state() == "running"


def test_quota_wait_phase_clears_track_title(tmp_path):
    """配额等待不是「冷却中 · 还有 0 分钟」：阶段要独立，且不能挂着下一集标题。"""
    worker = Worker(config_path=_config(tmp_path), default_autopilot=False)
    worker._current.update({"track_title": "第 8 集", "phase": "downloading"})
    worker._on_limiter_phase("quota")
    cur = worker.status()["current"]
    assert cur["phase"] == "quota"
    assert cur["track_title"] == ""


def test_rev_ticks_during_cooldown_when_window_is_empty(tmp_path, monkeypatch):
    """冷却最长 75 分钟、窗口只有 60 分钟：窗口滑空后倒计时不能冻住。"""
    from stillstream.config import load_config
    from stillstream.web import api as api_mod
    from stillstream.web.api import Api
    from stillstream.web.worker import Worker

    cfg = _config(tmp_path)
    made = load_config(cfg)
    api = Api(Worker(config_path=cfg, default_autopilot=False), config_path=cfg)
    st = {
        "running": True, "paused": False, "current": {}, "budget": None,
        "quota": {"in_cooldown": True, "cooldown_left_sec": 1800.0,
                  "window_used": 0, "served": 1, "tripped": False},
    }
    seen = iter((1000.0, 1040.0))
    monkeypatch.setattr(api_mod.time, "time", lambda: next(seen))
    first = api._rev(made, [], st)
    second = api._rev(made, [], st)
    assert second != first


def test_start_single_job_while_tripped_is_not_treated_as_busy(server, monkeypatch):
    """熔断等待不算正忙：点卡片「开始」要走启动并清闸门，不是挪队首后干等。"""
    client, tmp_path, _cfg, api = server
    store = Store(tmp_path / "data" / "tasks.db")
    store.add_job("2002", title="沙丘")
    store.close()

    class Alive:
        def is_alive(self):
            return True

    limiter = RateLimiter(per_hour=100, gap=(0.0, 0.0))
    limiter.trip()
    monkeypatch.setattr(api.worker, "_thread", Alive())
    monkeypatch.setattr(api.worker, "_paused", False)
    monkeypatch.setattr(api.worker, "_album_id", "1001")
    monkeypatch.setattr(api.worker, "_limiter", limiter)
    record: dict = {}
    monkeypatch.setattr(api.worker, "start", _fake_start(record))

    status, body = client.request("POST", "/api/jobs/2002/start")
    assert status == 200, body
    assert record["album_id"] == "2002"
    assert record["reset_risk"] is True
    assert body["message"] == "已开始"

    store = Store(tmp_path / "data" / "tasks.db")
    assert [j["album_id"] for j in store.jobs()][0] == "1001"  # 没被挪队首
    store.close()


def _fake_client_db(tmp_path: Path, token: str) -> Path:
    """造一个与 PC 客户端同结构的 xima.db（只有 Cookie 表）。"""
    import sqlite3
    db = tmp_path / "appdata" / "Ximalaya SetUp" / "db" / "xima.db"
    db.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(str(db))
    con.execute("CREATE TABLE Cookie(name Text unique,value Text,path Text,domain Text)")
    con.executemany("INSERT INTO Cookie VALUES (?,?,?,?)", [
        ("1&remember_me", "y", "/", "ximalaya.com"),
        ("1&_token", token, "/", "ximalaya.com"),
    ])
    con.commit()
    con.close()
    return db


def test_cookie_from_local_client_saves_without_echoing_secret(server, monkeypatch):
    """本机 PC 客户端的 Cookie 直接导入：写进配置，但响应里不能带明文。"""
    from stillstream.config import load_config

    client, tmp_path, cfg, _api = server
    secret = "190894694&" + "S" * 80
    _fake_client_db(tmp_path, secret)
    monkeypatch.setenv("APPDATA", str(tmp_path / "appdata"))
    monkeypatch.delenv("LOCALAPPDATA", raising=False)

    status, body = client.request("POST", "/api/cookie/from-client")
    assert status == 200, body
    assert body["ok"] is True
    assert body["cookie"]["has_cookie"] is True
    assert secret not in json.dumps(body)

    loaded = load_config(cfg)
    assert f"1&_token={secret}" in loaded.cookie
    assert "1&remember_me=y" in loaded.cookie

    _, st = client.request("GET", "/api/settings")
    assert st["client_cookie"]["available"] is True
    assert st["cookie"]["has_cookie"] is True
    assert secret not in json.dumps(st)


def test_cookie_from_local_client_reports_missing_client(server, monkeypatch):
    """没有客户端库（Docker/NAS/没装客户端）时给出明确错误，不改配置。"""
    from stillstream.config import load_config

    client, tmp_path, cfg, _api = server
    monkeypatch.setenv("APPDATA", str(tmp_path / "empty-appdata"))
    monkeypatch.delenv("LOCALAPPDATA", raising=False)

    _, st = client.request("GET", "/api/settings")
    assert st["client_cookie"]["available"] is False
    status, body = client.request("POST", "/api/cookie/from-client")
    assert status == 400
    assert "PC 客户端" in body["error"]
    assert load_config(cfg).cookie == ""


def test_cookie_upload_works_without_local_client(server, monkeypatch):
    """NAS / 容器部署：本机没有客户端库，上传 PC 的 xima.db 照样能导入。"""
    import base64
    from stillstream.config import load_config

    client, tmp_path, cfg, _api = server
    secret = "190894694&" + "U" * 80
    db = _fake_client_db(tmp_path, secret)
    # 模拟 NAS：本机 APPDATA 下找不到客户端库
    monkeypatch.setenv("APPDATA", str(tmp_path / "empty-appdata"))
    monkeypatch.delenv("LOCALAPPDATA", raising=False)
    _, st = client.request("GET", "/api/settings")
    assert st["client_cookie"]["available"] is False

    payload = {"files": [{
        "name": "xima.db",
        "data": base64.b64encode(db.read_bytes()).decode("ascii"),
    }]}
    status, body = client.request("POST", "/api/cookie/from-db", payload)
    assert status == 200, body
    assert body["ok"] is True
    assert body["cookie"]["has_cookie"] is True
    assert secret not in json.dumps(body)
    loaded = load_config(cfg)
    assert f"1&_token={secret}" in loaded.cookie
    assert "1&remember_me=y" in loaded.cookie


def test_cookie_upload_rejects_garbage_and_keeps_config(server, monkeypatch):
    import base64
    from stillstream.config import load_config

    client, tmp_path, cfg, _api = server
    monkeypatch.setenv("APPDATA", str(tmp_path / "empty-appdata"))
    monkeypatch.delenv("LOCALAPPDATA", raising=False)

    def upload(items):
        return client.request("POST", "/api/cookie/from-db", {"files": items})

    status, body = upload([{"name": "xima.db",
                            "data": base64.b64encode(b"not a sqlite db").decode()}])
    assert status == 400
    assert "结构不认识" in body["error"]
    status, body = upload([])
    assert status == 400
    status, body = upload([{"name": "xima.db", "data": "!!not-base64!!"}])
    assert status == 400
    assert "base64" in body["error"]
    assert load_config(cfg).cookie == ""



def test_run_rejects_invalid_limit(server):
    """「本次最多」传负数 / 小数 / 乱码要直接拒绝。

    以前非法值静默变成不限（用户以为限了 5 集，实际不限），负数更会原样
    传给 TrackBudget，一轮开跑就报「本次上限 -5 集已用完」。
    """
    client, _tmp, _cfg, api = server
    for bad in (-5, -1, 1.5, "1.5", "abc"):
        status, body = client.request("POST", "/api/run", {"limit": bad})
        assert status == 400, (bad, body)
        assert "本次最多" in body["error"]
    assert api.worker.running is False


def test_run_passes_positive_limit(server, monkeypatch):
    client, _tmp, _cfg, api = server
    calls = []
    monkeypatch.setattr(api.worker, "start",
                        lambda *a, **k: calls.append((a, k)) or (True, "开始下载"))
    status, body = client.request("POST", "/api/run", {"limit": "5"})
    assert status == 200 and body["ok"] is True
    assert calls and calls[0][0][1] == 5
