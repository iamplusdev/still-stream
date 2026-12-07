# -*- coding: utf-8 -*-
"""改名（xmd-archive → still-stream）后的兼容层。

改名是有代价的：已经在跑的人手里有旧的配置目录、旧的环境变量、旧的书签。
这几条测试守住的不是新功能，而是「换个名字别把人正在用的东西弄丢」。
"""
from __future__ import annotations

import importlib
import threading
from http.server import ThreadingHTTPServer

import pytest

from stillstream import config as config_mod
from stillstream.config import _pick_data_dir, env_get


# ---- 环境变量 ----


def test_env_get_prefers_new_prefix(monkeypatch):
    monkeypatch.setenv("STILLSTREAM_WEB_PORT", "9000")
    monkeypatch.setenv("XMD_WEB_PORT", "8765")
    assert env_get("WEB_PORT") == "9000"


def test_env_get_falls_back_to_old_prefix(monkeypatch):
    monkeypatch.delenv("STILLSTREAM_WEB_PORT", raising=False)
    monkeypatch.setenv("XMD_WEB_PORT", "8765")
    assert env_get("WEB_PORT") == "8765"


def test_env_get_default_when_absent(monkeypatch):
    monkeypatch.delenv("STILLSTREAM_WEB_PORT", raising=False)
    monkeypatch.delenv("XMD_WEB_PORT", raising=False)
    assert env_get("WEB_PORT") is None
    assert env_get("WEB_PORT", "") == ""


def test_load_config_reads_old_env_names(tmp_path, monkeypatch):
    """老部署只设了 XMD_* 的话，新版本照样能用。"""
    data = tmp_path / "data"
    monkeypatch.delenv("STILLSTREAM_DATA_DIR", raising=False)
    monkeypatch.setenv("XMD_DATA_DIR", str(data))
    cfg = config_mod.load_config(tmp_path / "missing.toml")
    assert cfg.data_dir == data


# ---- 配置目录 ----


def test_data_dir_keeps_old_home_when_it_exists(tmp_path):
    old = tmp_path / ".xmd-archive"
    old.mkdir()
    new = tmp_path / ".still-stream"
    assert _pick_data_dir(new, old) == old


def test_data_dir_switches_once_new_exists(tmp_path):
    old = tmp_path / ".xmd-archive"
    old.mkdir()
    new = tmp_path / ".still-stream"
    new.mkdir()
    assert _pick_data_dir(new, old) == new


def test_data_dir_fresh_install_uses_new_name(tmp_path):
    assert _pick_data_dir(tmp_path / ".still-stream",
                          tmp_path / ".xmd-archive") == \
        tmp_path / ".still-stream"


# ---- 鉴权头 ----


def test_legacy_token_header_still_accepted(tmp_path, monkeypatch):
    """旧头 X-Xmd-Token 继续认：老书签、老脚本不该突然 401。"""
    from stillstream.web import server as server_mod

    cfg = tmp_path / "config.toml"
    cfg.write_text(
        f'[paths]\ndata_dir = "{(tmp_path / "data").as_posix()}"\n'
        f'\n[web]\ntoken = "s3cret"\n', encoding="utf-8")
    api = server_mod.Api(None, config_path=cfg)
    handler = server_mod.Handler
    handler.api = api
    handler.token = "s3cret"
    handler.assets = {"/": (b"<html></html>", "text/html; charset=utf-8")}
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{httpd.server_address[1]}"
    try:
        import urllib.error
        import urllib.request

        def status(header: str, value: str) -> int:
            req = urllib.request.Request(base + "/api/health")
            req.add_header(header, value)
            try:
                with urllib.request.urlopen(req, timeout=5) as resp:
                    return resp.status
            except urllib.error.HTTPError as e:
                return e.code

        assert status("X-Stillstream-Token", "s3cret") == 200
        assert status("X-Xmd-Token", "s3cret") == 200
        assert status("X-Xmd-Token", "wrong") == 401
    finally:
        httpd.shutdown()
        httpd.server_close()


@pytest.mark.parametrize("module", ["stillstream", "stillstream.cli"])
def test_package_importable_under_new_name(module):
    assert importlib.import_module(module) is not None
