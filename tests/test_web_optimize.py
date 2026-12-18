# -*- coding: utf-8 -*-
"""本轮优化新增能力的回归测试。

覆盖：下载时段纯函数、版本检查、推送去重、配置/队列导出导入（不泄密）、
Cookie 校验、书籍级维护（重试失败集 / 重算 / 重排编号）、搜索接口解析、
以及新界面控件与 PWA 资源。
"""
from __future__ import annotations

import json
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest

from stillstream import notify as notify_mod
from stillstream import schedule, update
from stillstream.naming import album_folder
from stillstream.config import load_config
from stillstream.domain.models import AlbumMeta, AlbumTrack
from stillstream.notify import DEFAULT_BODY, Notifier
from stillstream.store import Store
from stillstream.web import api as api_mod
from stillstream.web import server as server_mod
from stillstream.web.api import Api, _parse_account, _parse_search
from stillstream.web.server import Handler
from stillstream.web.worker import Worker

from conftest import HttpSink

WEB = Path(__file__).parent.parent / "src" / "stillstream" / "web"


# ======================= 下载时段 =======================
def test_parse_window_accepts_common_spellings():
    assert schedule.parse_window("23:00-07:00") == (23 * 60, 7 * 60)
    assert schedule.parse_window(" 23：00 ～ 07：00 ") == (23 * 60, 7 * 60)
    assert schedule.parse_window("09:30~18:00") == (9 * 60 + 30, 18 * 60)
    assert schedule.normalize_window("23：00～7:05") == "23:00-07:05"
    assert schedule.window_label("") == "不限时段"
    assert schedule.window_label("7:00-9:00") == "07:00-09:00"


@pytest.mark.parametrize("raw", ["", "abc", "25:00-07:00", "07:60-08:00",
                                 "07:00-07:00", "07:00", "07:00-08:00-09:00"])
def test_parse_window_rejects_bad_input(raw):
    assert schedule.parse_window(raw) is None
    assert schedule.normalize_window(raw) == ""


def _local_ts(y, mo, d, h, mi):
    return time.mktime((y, mo, d, h, mi, 0, 0, 0, -1))


def test_window_status_plain_and_cross_midnight():
    # 用固定日期构造本地时间：不依赖运行测试时机器上的时钟
    day = _local_ts(2026, 6, 15, 0, 0)
    ok, nxt = schedule.window_status("09:00-18:00", now=_local_ts(2026, 6, 15, 10, 0))
    assert ok and nxt == _local_ts(2026, 6, 15, 18, 0)
    ok, nxt = schedule.window_status("09:00-18:00", now=_local_ts(2026, 6, 15, 20, 0))
    assert not ok and nxt == _local_ts(2026, 6, 16, 9, 0)

    # 跨零点：23:00-07:00，凌晨算允许，中午算不允许
    ok, nxt = schedule.window_status("23:00-07:00", now=_local_ts(2026, 6, 15, 1, 0))
    assert ok and nxt == _local_ts(2026, 6, 15, 7, 0)
    ok, nxt = schedule.window_status("23:00-07:00", now=_local_ts(2026, 6, 15, 12, 0))
    assert not ok and nxt == _local_ts(2026, 6, 15, 23, 0)
    assert day == _local_ts(2026, 6, 15, 0, 0)

    # 未设置 / 非法：恒允许
    assert schedule.window_status("", now=day) == (True, 0.0)
    assert schedule.window_status("乱填", now=day) == (True, 0.0)


# ======================= 版本检查 =======================
def test_version_tuple_and_is_newer():
    assert update.version_tuple("v0.2.14") == (0, 2, 14)
    assert update.version_tuple("V1.10.0") == (1, 10, 0)
    assert update.is_newer("0.2.15", "0.2.14")
    assert update.is_newer("v0.10.0", "0.9.9")
    assert not update.is_newer("0.2.14", "0.2.14")
    assert not update.is_newer("0.2.13", "0.2.14")


def test_fetch_latest_prefers_release(monkeypatch):
    seen = []
    monkeypatch.setattr(update, "_get_json", lambda url, timeout: (
        seen.append(url) or {
            "tag_name": "v9.9.9",
            "html_url": "https://example.invalid/release",
            "published_at": "2026-01-02T03:04:05Z",
            "body": "更新说明",
        }))
    info = update.fetch_latest(timeout=1)
    assert info["latest"] == "9.9.9" and info["tag"] == "v9.9.9"
    assert info["notes"] == "更新说明"
    assert seen == [update.RELEASES_API]


def test_fetch_latest_falls_back_to_tags(monkeypatch):
    calls = []

    def fake(url, timeout):
        calls.append(url)
        if url == update.RELEASES_API:
            raise urllib.error.HTTPError(url, 404, "Not Found", {}, None)
        return [{"name": "v0.2.9"}, {"name": "v0.2.14"}, {"name": "v0.3.0"}]

    monkeypatch.setattr(update, "_get_json", fake)
    info = update.fetch_latest(timeout=1)
    assert info["latest"] == "0.3.0"
    assert calls == [update.RELEASES_API, update.TAGS_API]


def test_fetch_latest_raises_when_all_fail(monkeypatch):
    def boom(url, timeout):
        raise urllib.error.URLError("offline")

    monkeypatch.setattr(update, "_get_json", boom)
    with pytest.raises(RuntimeError):
        update.fetch_latest(timeout=1)


# ======================= 推送去重 =======================
def test_notify_dedupes_same_event_within_window(sink):
    notify_mod._DEDUPE.clear()
    logs = []
    n = Notifier(sink.url, DEFAULT_BODY, timeout=5,
                 events={"album_done", "album_failed"}, dedupe=90,
                 log=logs.append)
    try:
        n.emit("album_done", "《三体》下载完成", "全部入库", album_id="1001")
        n.emit("album_done", "《三体》下载完成", "全部入库", album_id="1001")
        assert len(sink.requests) == 1
        assert any("合并跳过" in m for m in logs)
        # 不同任务 / 不同事件不互相吞
        n.emit("album_done", "《另一本》下载完成", "全部入库", album_id="2002")
        n.emit("album_failed", "《三体》有失败集", "2 集失败", album_id="1001")
        assert len(sink.requests) == 3
    finally:
        notify_mod._DEDUPE.clear()


def test_notify_without_dedupe_sends_every_time(sink):
    notify_mod._DEDUPE.clear()
    n = Notifier(sink.url, DEFAULT_BODY, timeout=5, events={"album_done"})
    n.emit("album_done", "标题", "正文", album_id="1001")
    n.emit("album_done", "标题", "正文", album_id="1001")
    assert len(sink.requests) == 2
    notify_mod._DEDUPE.clear()


# ======================= Web 接口夹具 =======================
class Client:
    def __init__(self, base: str):
        self.base = base

    def text(self, path: str) -> tuple[int, str]:
        with urllib.request.urlopen(self.base + path, timeout=10) as resp:
            return resp.status, resp.read().decode("utf-8")

    def raw(self, path: str) -> tuple[int, str, bytes]:
        with urllib.request.urlopen(self.base + path, timeout=10) as resp:
            return (resp.status, resp.headers.get("Content-Type", ""),
                    resp.read())

    def request(self, method: str, path: str, body: dict | None = None):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(self.base + path, data=data, method=method)
        if data:
            req.add_header("Content-Type", "application/json")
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
def web(tmp_path):
    cfg = tmp_path / "config.toml"
    cfg.write_text(
        "# 用户注释要保住\n"
        "[paths]\n"
        f'data_dir = "{(tmp_path / "data").as_posix()}"\n'
        f'staging_dir = "{(tmp_path / "staging").as_posix()}"\n'
        "\n[web]\n"
        "port = 8765\n"
        'token = "s3cret"\n'
        "auto_start = false\n",
        encoding="utf-8",
    )
    worker = Worker(config_path=cfg, default_autopilot=False)
    api = Api(worker, config_path=cfg)
    Handler.api = api
    Handler.token = ""
    Handler.ui_bytes = server_mod.UI_FILE.read_bytes()
    Handler.assets = server_mod.load_assets()
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()

    store = Store(tmp_path / "data" / "tasks.db")
    store.add_job("1001", title="三体 | 全本", total=2)
    store.sync_tracks("1001", [
        AlbumTrack(track_id="t1", index=1, title="第一章"),
        AlbumTrack(track_id="t2", index=2, title="第二章"),
    ])
    store.close()
    yield Client(f"http://127.0.0.1:{httpd.server_address[1]}"), tmp_path, cfg, api
    httpd.shutdown()
    httpd.server_close()


# ======================= 配置导出导入 =======================
def test_settings_export_never_leaks_cookie_or_token(web):
    client, _tmp, _cfg, _api = web
    status, _ = client.request("PUT", "/api/settings",
                               {"cookie": {"value": "1&_token=sekret; web_login=abc"}})
    assert status == 200
    status, body = client.request("GET", "/api/settings/export")
    assert status == 200 and body["kind"] == "config"
    assert "cookie" in body["excluded"] and "web.token" in body["excluded"]
    raw = json.dumps(body, ensure_ascii=False)
    assert "sekret" not in raw and "web_login" not in raw and "s3cret" not in raw
    assert "cookie" not in body["config"]
    assert "token" not in body["config"]["web"]
    assert body["config"]["schedule"]["window"] == ""


def test_settings_import_strips_secrets_and_saves_window(web):
    client, _tmp, cfg, _api = web
    payload = {
        "app": "still-stream", "kind": "config",
        "config": {
            "schedule": {"window": " 23：00 ～ 7:00 "},
            "rate": {"per_hour": 120},
            "web": {"host": "127.0.0.1", "port": 8765, "token": "evil",
                    "auto_start": False, "idle_seconds": 300,
                    "extra": "x"},
            "paths": {"min_free_gb": 5, "data_dir": "/etc"},
            "cookie": {"value": "1&_token=evil"},
        },
    }
    status, body = client.request("POST", "/api/settings/import", payload)
    assert status == 200 and body.get("imported")
    text = cfg.read_text(encoding="utf-8")
    assert "evil" not in text
    assert "data_dir = \"/etc\"" not in text
    assert "# 用户注释要保住" in text
    back = load_config(cfg)
    assert back.download_window == "23:00-07:00"
    assert back.per_hour == 120
    assert back.min_free_gb == 5
    assert back.web_token == "s3cret"        # 导入不覆盖口令


def test_settings_rejects_bad_window_and_exposes_schedule(web):
    client, _tmp, _cfg, _api = web
    status, body = client.request("PUT", "/api/settings",
                                  {"schedule": {"window": "25:00-07:00"}})
    assert status == 400 and "下载时段" in body["error"]

    status, body = client.request("PUT", "/api/settings",
                                  {"schedule": {"window": "7:00-9:30"}})
    assert status == 200
    status, s = client.request("GET", "/api/settings")
    assert status == 200
    assert s["schedule"]["window"] == "07:00-09:30"
    assert s["defaults"]["schedule"]["window"] == ""
    assert s["defaults"]["rate"]["per_hour"] == 300


# ======================= 队列导出导入 =======================
def test_jobs_export_import_restores_order_and_adds_new(web):
    client, tmp, _cfg, _api = web
    status, exported = client.request("GET", "/api/jobs/export")
    assert status == 200 and exported["kind"] == "queue"
    assert [j["album_id"] for j in exported["jobs"]] == ["1001"]

    status, res = client.request("POST", "/api/jobs/import", {
        "jobs": [
            {"album_id": "2002", "title": "新书", "total": 10},
            {"album_id": "1001"},
            "bad-id!!",
        ],
    })
    assert status == 200 and res["added"] == 1 and res["skipped"] == 1
    assert res["order"][0] == "2002"
    status, jobs = client.request("GET", "/api/jobs")
    assert status == 200
    assert [j["album_id"] for j in jobs["jobs"]][:2] == ["2002", "1001"]
    assert client.request("POST", "/api/jobs/import", {"jobs": []})[0] == 400


# ======================= Cookie 校验 =======================
def test_cookie_verify_requires_cookie_and_token(web):
    client, _tmp, _cfg, _api = web
    status, body = client.request("POST", "/api/cookie/verify", {})
    assert status == 400 and "Cookie" in body["error"]

    # 有 Cookie 但没有登录 token：不该发网络请求，直接判游客
    status, saved = client.request(
        "PUT", "/api/settings", {"cookie": {"value": "foo=bar; baz=quux1234567890"}})
    assert status == 200, saved
    status, body = client.request("POST", "/api/cookie/verify", {})
    assert status == 200
    assert body["valid"] is False and "token" in body["message"]

    # 校验结果记进 /api/settings，设置页刷新后还能看到
    status, s = client.request("GET", "/api/settings")
    assert s["cookie"]["verify"]["valid"] is False


def test_parse_account_handles_shapes():
    assert _parse_account({"ret": 200, "data": {"uid": 42, "nickname": "阿甲",
                                               "isVip": True}})["valid"] is True
    bad = _parse_account({"ret": 1, "msg": "请登录"})
    assert bad["valid"] is False and "请登录" in bad["message"]
    assert _parse_account(["not", "a", "dict"]) is None


# ======================= 书籍级维护 =======================
def test_retry_failed_job_requeues_only_failed_tracks(web):
    client, tmp, _cfg, _api = web
    store = Store(tmp / "data" / "tasks.db")
    store._conn.execute(
        "UPDATE track SET state='failed', tries=3 WHERE track_id='t1'")
    store._conn.commit()
    store.close()

    status, body = client.request("POST", "/api/jobs/1001/retry-failed", {})
    assert status == 200 and body["requeued"] == 1
    store = Store(tmp / "data" / "tasks.db")
    t1 = store.track("t1")
    t2 = store.track("t2")
    store.close()
    assert t1.state == "pending" and t1.tries == 0
    assert t2.state == "pending"             # 另一集不受影响
    assert client.request("POST", "/api/jobs/9999/retry-failed", {})[0] == 404


def test_reconcile_reopens_missing_files_even_when_offline(web, monkeypatch):
    client, tmp, _cfg, _api = web
    store = Store(tmp / "data" / "tasks.db")
    store._conn.execute(
        "UPDATE track SET state='done', path=? WHERE track_id='t1'",
        (str(tmp / "missing.mp3"),))
    store._conn.commit()
    store.close()

    class Offline:
        def __init__(self, *a, **k):
            raise RuntimeError("offline")

    monkeypatch.setattr(api_mod, "PcSource", Offline)
    status, body = client.request("POST", "/api/jobs/1001/reconcile", {})
    assert status == 200
    assert body["reopened"] == 1 and "offline" in body["warning"]
    store = Store(tmp / "data" / "tasks.db")
    assert store.track("t1").state == "pending"
    store.close()
    assert client.request("POST", "/api/jobs/9999/reconcile", {})[0] == 404


def test_renumber_dry_run_reports_preview(web):
    client, tmp, _cfg, _api = web
    title = "三体全本"
    folder = album_folder(AlbumMeta(album_id="4004", title=title))
    album_dir = tmp / "staging" / folder
    album_dir.mkdir(parents=True)
    audio = album_dir / "01.mp3"
    audio.write_bytes(b"x")
    store = Store(tmp / "data" / "tasks.db")
    store.add_job("4004", title=title, total=1)
    store.sync_tracks("4004", [
        AlbumTrack(track_id="a1", index=1, title="第一章")])
    store._conn.execute(
        "UPDATE track SET state='done', path=? WHERE track_id='a1'",
        (str(audio),))
    store._conn.commit()
    store.close()

    status, body = client.request("POST", "/api/jobs/4004/renumber",
                                  {"dry_run": True})
    assert status == 200
    assert body["dry_run"] is True and "预演" in body["message"]
    assert audio.exists()                    # 预演不动文件
    # 没有落地目录的书：明确报找不到
    status, body = client.request("POST", "/api/jobs/1001/renumber",
                                  {"dry_run": True})
    assert status == 404 and "找不到" in body["error"]


# ======================= 版本 / 搜索接口 =======================
def test_update_endpoint_reports_and_caches(web, monkeypatch):
    client, _tmp, _cfg, api = web
    calls = []

    def fake():
        calls.append(1)
        return {"latest": "9.9.9", "tag": "v9.9.9", "url": "https://x.invalid",
                "published_at": "", "notes": "n"}

    monkeypatch.setattr(api_mod.update_mod, "fetch_latest", fake)
    status, body = client.request("GET", "/api/update?force=1")
    assert status == 200 and body["latest"] == "9.9.9"
    assert body["has_update"] is True and body["error"] == ""
    # 第二次走缓存，不再打网络
    status, body2 = client.request("GET", "/api/update")
    assert status == 200 and body2["latest"] == "9.9.9"
    assert len(calls) == 1

    # 网络失败：不抛错，返回 error 且 has_update=False
    monkeypatch.setattr(api_mod.update_mod, "fetch_latest",
                        lambda: (_ for _ in ()).throw(RuntimeError("offline")))
    status, body3 = client.request("GET", "/api/update?force=1")
    assert status == 200 and body3["has_update"] is False
    assert "offline" in body3["error"]


def test_search_requires_keyword_and_parses_results(web, monkeypatch):
    client, _tmp, _cfg, _api = web
    assert client.request("GET", "/api/search")[0] == 400
    assert client.request("GET", "/api/search?kw=%20")[0] == 400

    canned = {"data": {"album": {"docs": [
        {"albumId": 12345, "title": "三体", "nickname": "刘慈欣",
         "trackCount": 100, "cover": "http://img.example/c.jpg"},
        {"albumId": 12346, "title": "三体 II", "nickname": "刘慈欣",
         "trackCount": 80},
    ]}}}

    class FakeHttp:
        def __init__(self, *a, **k):
            pass

        def get_json(self, url, params=None, headers=None):
            return canned

    monkeypatch.setattr(api_mod, "HttpClient", FakeHttp)
    status, body = client.request("GET", "/api/search?kw=" +
                                  urllib.parse.quote("三体"))
    assert status == 200 and len(body["results"]) == 2
    first = body["results"][0]
    assert first["album_id"] == "12345" and first["title"] == "三体"
    assert first["track_count"] == 100 and first["in_queue"] is False
    assert first["eta_hours"] and first["cover"].endswith("c.jpg")


def test_parse_search_tolerates_unknown_shape():
    assert _parse_search({"error": "boom"}) is None
    found = _parse_search({"data": {"albums": [
        {"albumId": "7", "title": "书", "trackCount": 3}]}})
    assert found and found[0]["album_id"] == "7"


# ======================= 资源 / 界面控件 =======================
def test_pwa_assets_are_served_and_declared(web):
    import fnmatch
    import tomllib

    client, _tmp, _cfg, _api = web
    status, ctype, raw = client.raw("/manifest.webmanifest")
    assert status == 200 and "manifest" in ctype
    manifest = json.loads(raw.decode("utf-8"))
    assert manifest["display"] == "standalone"
    assert any(i["src"] == "/icon-256.png" for i in manifest["icons"])

    status, js = client.text("/sw.js")
    assert status == 200 and "caches" in js and "/api/" in js
    req = urllib.request.Request(client.base + "/sw.js")
    with urllib.request.urlopen(req, timeout=10) as resp:
        assert resp.headers.get("Service-Worker-Allowed") == "/"

    for path in ("/icon.svg", "/icon-256.png", "/apple-touch-icon.png"):
        status, ctype, data = client.raw(path)
        assert status == 200 and data, path

    status, html = client.text("/")
    for needle in ('rel="manifest"', 'href="/icon.svg"',
                   'href="/apple-touch-icon.png"'):
        assert needle in html

    root = Path(__file__).parent.parent
    meta = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))
    patterns = meta["tool"]["setuptools"]["package-data"]["stillstream.web"]
    for name in ("icon.svg", "icon-256.png", "apple-touch-icon.png",
                 "manifest.webmanifest", "sw.js"):
        assert any(fnmatch.fnmatch(name, pat) for pat in patterns), name


def test_ui_exposes_new_controls_and_wiring():
    html = (WEB / "ui.html").read_text(encoding="utf-8")
    ids = [
        "verBadge", "authBar", "diskBar", "btnFixCookie", "btnGoPaths",
        "jobSearch", "btnFailOnly", "btnSortMode", "btnQueueExport",
        "btnQueueImport", "f-queue-file", "searchKw", "btnSearch",
        "searchResults", "doneToggle", "jobPager", "jobPageInfo",
        "jobPrev", "jobPages", "jobNext",
        "f-window", "windowHint", "btnCookieVerify", "cookieVerifyState",
        "restartHost", "restartPort", "restartToken", "f-notify-preset",
        "notifyPresetHint", "notifyVars", "btnResetDefaults", "btnExportCfg",
        "btnImportCfg", "f-config-file",
        "logLevel", "logSearch", "logCount", "btnCopyLog", "btnDownloadLog",
        "btnLogBottom", "autoScroll",
    ]
    for i in ids:
        assert f'id="{i}"' in html, f"ui.html 缺少 #{i}"

    jobs_js = (WEB / "ui" / "jobs.js").read_text(encoding="utf-8")
    for needle in ("#jobSearch", "#btnFailOnly", "#btnSortMode", "#doneToggle",
                   "#jobPager", "#jobPrev", "#jobNext", "#jobPages",
                   "/api/jobs/export", "/api/jobs/import",
                   "PAGE_SIZE", "visibleJobs", "pageNumbers", "goPage"):
        assert needle in jobs_js, needle

    logs_js = (WEB / "ui" / "logs.js").read_text(encoding="utf-8")
    for needle in ("#logLevel", "#logSearch", "#logCount", "#btnCopyLog",
                   "#btnDownloadLog", "#btnLogBottom", "classify"):
        assert needle in logs_js, needle

    settings_js = (WEB / "ui" / "settings.js").read_text(encoding="utf-8")
    for needle in ("#f-window", "/api/cookie/verify", "/api/settings/export",
                   "/api/settings/import", "#f-notify-preset", "NOTIFY_PRESETS",
                   "windowOk", "syncRestartTags", "insertAtCursor"):
        assert needle in settings_js, needle

    tracks_js = (WEB / "ui" / "tracks.js").read_text(encoding="utf-8")
    for needle in ('"retry-failed"', '"reconcile"', '"renumber"', "dry_run"):
        assert needle in tracks_js, needle

    search_js = (WEB / "ui" / "search.js").read_text(encoding="utf-8")
    assert "/api/search?kw=" in search_js and "probeCard" in search_js

    entry = (WEB / "ui.js").read_text(encoding="utf-8")
    assert "/api/update" in entry and 'register("/sw.js")' in entry
    assert "initSearch" in entry and "hashchange" in entry


def test_job_list_uses_pagination_instead_of_show_more():
    """任务多了要分页翻，不是一路「显示更多」把整列越叠越长。"""
    html = (WEB / "ui.html").read_text(encoding="utf-8")
    assert 'id="jobPager"' in html and 'id="jobsMore"' not in html
    for ctrl in ("jobPageInfo", "jobPrev", "jobNext", "jobPages"):
        assert f'id="{ctrl}"' in html, ctrl
    js = (WEB / "ui" / "jobs.js").read_text(encoding="utf-8")
    assert "const PAGE_SIZE = 10;" in js
    assert "shownLimit" not in js
    assert "function pageNumbers(" in js and "function renderPager(" in js
    assert "function goPage(" in js and "scrollJobsTop();" in js
    assert 'b.setAttribute("aria-current", "page")' in js
    # 切筛选 / 搜索 / 只看失败 / 排序 / 展开收起都要回到第 1 页
    for marker in ('search = searchInput.value || "";\n        page = 1;',
                   "failOnly = !failOnly;\n    page = 1;",
                   "sortMode = !sortMode;\n    saveBool(SORT_KEY, sortMode);\n    page = 1;",
                   "doneOpen = !doneOpen;\n    saveBool(DONE_KEY, doneOpen);\n    page = 1;",
                   "filter = next;\n  page = 1;"):
        assert marker in js, marker
    css = (WEB / "ui.css").read_text(encoding="utf-8")
    for sel in (".job-pager {", ".job-pager-info {", ".job-page {", ".job-page.on {"):
        assert sel in css, sel


def test_pager_buttons_survive_polling_repaint():
    """下载中轮询每 2 秒重画列表，分页按钮不能每次被销毁重建——
    否则键盘焦点掉回 body、鼠标点击可能落在销毁与重建的空档里。"""
    js = (WEB / "ui" / "jobs.js").read_text(encoding="utf-8")
    # 「页码序列 + 当前页」做签名；签名命中时必须直接返回、不碰 DOM
    assert "nums.dataset.sig" in js
    assert "if (nums.dataset.sig === sig) return;" in js
    assert 'join(",") + "@" + page' in js, "签名必须含当前页，否则翻页后高亮不更新"
    assert 'nums.textContent = "";' in js
    # 页面信息只在变化时写，避免轮询里反复重建文本节点
    assert "info.textContent !== label" in js


def _contrast(hex_a: str, hex_b: str) -> float:
    """WCAG 2.1 相对亮度对比度；只用于断言设计变量，不依赖浏览器。"""
    def luminance(value: str) -> float:
        channels = [int(value[i:i + 2], 16) / 255 for i in (1, 3, 5)]
        linear = [c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4
                  for c in channels]
        return 0.2126 * linear[0] + 0.7152 * linear[1] + 0.0722 * linear[2]

    la, lb = luminance(hex_a), luminance(hex_b)
    hi, lo = max(la, lb), min(la, lb)
    return (hi + 0.05) / (lo + 0.05)


def _css_vars(css: str, selector: str) -> dict[str, str]:
    block = css.split(selector, 1)[1].split("}", 1)[0]
    return dict(re.findall(r"(--[\w-]+):\s*(#[0-9a-fA-F]{6})", block))


def test_theme_colors_meet_wcag_aa():
    """次级文字和主按钮白字都要过 4.5:1；浅色/深色两套变量都算一遍。

    原浅色 --text-3 在页面底色上只有 2.73:1，白字 on --accent 2.77:1；
    深色 --text-3 在 --bg-sub 上也只有 4.22:1，一并锁住。
    """
    css = (WEB / "ui.css").read_text(encoding="utf-8")
    light = _css_vars(css, ":root {")
    dark = _css_vars(css, ":root[data-theme=\"dark\"] {")
    auto = _css_vars(css, ":root[data-theme=\"auto\"] {")
    assert auto["--text-3"] == dark["--text-3"], "深色 auto / dark 两套变量别漂移"

    for bg in ("bg", "bg-elev", "bg-sub", "bg-sunken"):
        assert _contrast(light["--text-3"], light[f"--{bg}"]) >= 4.5, bg
        assert _contrast(dark["--text-3"], dark[f"--{bg}"]) >= 4.5, bg
    assert _contrast(light["--on-accent"], light["--accent"]) >= 4.5
    assert _contrast(light["--on-accent"], light["--accent-strong"]) >= 4.5
    assert _contrast(dark["--on-accent"], dark["--accent"]) >= 4.5


def test_probe_enter_cannot_reenter_while_busy():
    """识别中按 Enter 不能并发打第二串 /api/probe，更不能清空刚出的卡片。

    按钮在飞行中 disabled，回车键却直接调函数绕过按钮状态；守门必须放在
    probeAlbums 入口，且要在 box.innerHTML = "" 之前。
    """
    js = (WEB / "ui" / "jobs.js").read_text(encoding="utf-8")
    fn = js.split("async function probeAlbums() {", 1)[1].split("\n}\n", 1)[0]
    head = fn.split('box.innerHTML = "";', 1)[0]
    assert 'const btn = $("#btnProbe");' in head
    assert "if (btn.disabled) return;" in head
    assert head.index('const btn = $("#btnProbe");') < head.index(
        "if (btn.disabled) return;")
    assert fn.index("if (btn.disabled) return;") < fn.index('box.innerHTML = "";')
    assert "btn.disabled = true;" in fn and "btn.disabled = false;" in fn
    assert 'if (e.key === "Enter") probeAlbums();' in js


def test_reset_defaults_confirms_then_saves():
    """恢复默认值会覆盖正在用的限速/端口/口令，必须先确认再落盘。

    早先点一下就悄悄把表单改成出厂值、还得自己再点保存；现在拆成
    「填表」与「确认后填表 + 保存」两步——取消时表单必须原封不动。
    """
    js = (WEB / "ui" / "settings.js").read_text(encoding="utf-8")
    assert "function fillDefaultValues()" in js
    assert "function resetDefaults()" in js
    assert "mountModal(mask, modal" in js, "确认框要复用统一的弹窗挂载"
    assert "确认恢复并保存" in js
    assert "cancel.onclick = () => mask.remove();" in js
    # 关键：确认回调里先填表再保存，取消分支不能调用 fillDefaultValues
    confirm = js.split("ok.onclick = async () => {", 1)[1].split("};", 1)[0]
    assert "fillDefaultValues();" in confirm
    assert "await saveSettings();" in confirm
    # 按钮确实绑到带确认的那个入口，而不是直接绑到填表函数
    assert "resetBtn.onclick = resetDefaults" in js


def test_notify_test_surfaces_saved_config_warning():
    """测试按钮必须把「测试成功但真实事件不会推送」的差异显示出来。"""
    js = (WEB / "ui" / "settings.js").read_text(encoding="utf-8")
    fn = js.split("async function testNotify() {", 1)[1].split("\n}\n", 1)[0]
    assert "if (r.warning)" in fn
    assert 'hint.textContent += " · " + r.warning;' in fn
    assert 'toast(r.warning, "err")' in fn
    assert 'toast("测试消息已发出，去看看手机", "ok")' in fn


def test_wrap_reserves_scrollbar_gutter_for_filter_switching():
    """切换任务分类不能让滚动条出现/消失时把内容左右挤一下。

    `.wrap` 是唯一的整页滚动容器；Windows 经典滚动条会占宽度，所以必须
    给滚动条槽位恒定留位，并在不支持 scrollbar-gutter 的浏览器上退回常驻
    滚动条。日志盒自己也会滚动，同样要留位。
    """
    css = (WEB / "ui.css").read_text(encoding="utf-8")
    wrap = css.split(".wrap {", 1)[1].split("}", 1)[0]
    assert "overflow-y: auto" in wrap
    assert "scrollbar-gutter: stable" in wrap
    assert "display: flex; flex-direction: column" in wrap
    logbox = css.split(".logbox {", 1)[1].split("}", 1)[0]
    assert "overflow: auto" in logbox and "scrollbar-gutter: stable" in logbox
    assert "@supports not (scrollbar-gutter: stable)" in css


def test_logs_page_floats_jump_button_and_counts_visible_new_lines():
    """日志页：滚动容器满高、回到底部悬浮在日志区、新日志只数筛选后可见的行。"""
    html = (WEB / "ui.html").read_text(encoding="utf-8")
    assert 'class="log-panel"' in html
    panel = html.split('class="log-panel"', 1)[1].split("</section>", 1)[0]
    assert 'id="logbox"' in panel and 'id="btnLogBottom"' in panel
    assert 'id="logbox" tabindex="0" aria-label="运行日志内容"' in html

    css = (WEB / "ui.css").read_text(encoding="utf-8")
    panel_css = css.split(".log-panel {", 1)[1].split("}", 1)[0]
    assert "position: relative" in panel_css and "flex: 1 1 auto" in panel_css
    jump_css = css.split(".log-jump {", 1)[1].split("}", 1)[0]
    assert "position: absolute" in jump_css and "bottom: 12px" in jump_css
    logs_section = css.split("#tab-logs:not([hidden]) {", 1)[1].split("}", 1)[0]
    assert "flex: 1 1 auto" in logs_section and "min-height: 0" in logs_section

    logs_js = (WEB / "ui" / "logs.js").read_text(encoding="utf-8")
    assert "const away = !atBottom(box);" in logs_js
    assert 'btn.textContent = unseen > 0' in logs_js
    assert '"↓ 回到底部"' in logs_js
    assert "unseen += fresh.filter((node) => !node.hidden).length;" in logs_js


def test_github_link_sits_left_of_theme_toggle():
    """左下角主题按钮左边要有 GitHub 图标链接，新标签打开且不透传来源。"""
    html = (WEB / "ui.html").read_text(encoding="utf-8")
    assert 'id="ghLink"' in html
    assert 'href="https://github.com/iamplusdev/still-stream"' in html
    assert 'target="_blank"' in html and 'rel="noopener noreferrer"' in html
    assert 'aria-label="在 GitHub 上查看项目"' in html
    # 链接必须在主题按钮之前，且两者装在同一个 side-tools 里靠右
    tools = html.split('class="side-tools"', 1)[1].split("</div>", 1)[0]
    assert tools.index("ghLink") < tools.index("btnTheme")
    css = (WEB / "ui.css").read_text(encoding="utf-8")
    assert ".side-tools" in css and "margin-left: auto" in css


def test_settings_required_inputs_use_defaults_when_blank():
    """设置页必填项：空值回填默认值，填了越界才报错；保存不再误报未加载完。"""
    html = (WEB / "ui.html").read_text(encoding="utf-8")
    required_ids = [
        "f-quality", "f-level", "f-per-hour", "f-sync", "f-gap-min", "f-gap-max",
        "f-cool-min", "f-cool-max", "f-streak", "f-trip", "f-min-free",
        "f-idle", "f-notify-timeout", "f-notify-body", "f-host", "f-port",
        "f-api-timeout", "f-net-timeout",
    ]
    for fid in required_ids:
        tag = html.split(f'id="{fid}"', 1)[1].split(">", 1)[0]
        assert "required" in tag.split(), f"#{fid} 缺少 required 标记"

    js = (WEB / "ui" / "settings.js").read_text(encoding="utf-8")
    assert "FALLBACK_DEFAULTS" in js and "NUM_FIELDS" in js
    assert "function fieldDefault(" in js
    assert "function readNum(" in js and "input.value = dv;" in js
    assert "if (loadPromise) return loadPromise;" in js
    assert "if (loadPromise) await loadPromise;" in js
    assert "let settingsLoaded = false" in js
    assert "设置读取失败：" in js
    # 旧的误报：字段为空就当成「页面还没加载完」
    assert "设置还没加载完，稍等一下再点保存" not in js
    assert 'aria-invalid="true"' in js
    assert "function fieldErrors()" in js
    for needle in ("#f-per-hour", "#f-gap-min", "#f-cool-max", "#f-port",
                   "#f-notify-timeout", "消息模板不是合法 JSON"):
        assert needle in js, needle

    css = (WEB / "ui.css").read_text(encoding="utf-8")
    assert '.field input[aria-invalid="true"]' in css
    assert "var(--danger)" in css


def test_same_class_false_reports_fixed_across_pages():
    """其他页面的同类误报：把「还没读完」说成错、失败被当成功、非法输入静默吞。"""
    settings = (WEB / "ui" / "settings.js").read_text(encoding="utf-8")
    # 恢复默认值：等读取落定，读取失败才报失败，不再说「默认值还没加载出来」
    reset_fn = settings.split("async function resetDefaults() {", 1)[1].split("\n}\n", 1)[0]
    assert "if (loadPromise) await loadPromise;" in reset_fn
    assert "if (!settingsLoaded) return toast(loadFailedMessage()" in reset_fn
    assert "默认值还没加载出来" not in settings
    assert "function defaultSection(" in settings
    fill_fn = settings.split("function fillDefaultValues() {", 1)[1].split("\n}\n", 1)[0]
    for name in ("quality", "rate", "risk", "paths", "net", "web", "notify"):
        assert f'defaultSection("{name}")' in fill_fn
    # 发送测试：表单未加载时先等读取；超时留空按默认值，不再 +"" 变 0
    test_fn = settings.split("async function testNotify() {", 1)[1].split("\n}\n", 1)[0]
    assert "if (loadPromise && !urlEl.value.trim()) await loadPromise;" in test_fn
    assert "loadFailedMessage()" in test_fn
    assert "readNum(timeoutField)" in test_fn
    # 磁盘状态只有 known === true 才展示数字，缺失时不能显示成 0 GB
    assert "d.known !== true" in settings

    jobs = (WEB / "ui" / "jobs.js").read_text(encoding="utf-8")
    btn = jobs.split('$("#btnAllStart").onclick = async () => {', 1)[1].split("};", 1)[0]
    assert "Number(rawLimit)" in btn and "Number.isInteger(n) || n < 0" in btn
    assert 'parseInt($("#runLimit").value, 10) || null' not in jobs

    core = (WEB / "ui" / "core.js").read_text(encoding="utf-8")
    assert "if (!res.ok)" in core
    assert "data.error || data.message" in core
    assert "pill.title = title;" in core

    board = (WEB / "ui" / "board.js").read_text(encoding="utf-8")
    assert 'setStatus("risk", "服务异常", e.message || "")' in board
    assert "e instanceof TypeError" in board
    assert 'setStatus("", "连接断开")' in board

    tracks = (WEB / "ui" / "tracks.js").read_text(encoding="utf-8")
    assert "let loadSeq = 0;" in tracks
    assert "if (seq !== loadSeq) return;" in tracks
    assert 'sub.textContent = "读取失败"' in tracks
