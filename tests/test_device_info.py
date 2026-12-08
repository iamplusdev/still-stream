# -*- coding: utf-8 -*-
"""内置设备指纹的打包与缺失处理。

背景：`pyproject.toml` 的 package-data 只声明了 ui.html，`pip install .`
之后 `stillstream/data/device_info_default.json` 不在 wheel 里，容器首次
下载就报 `[Errno 2] No such file or directory: .../device_info_default.json`。
"""
from __future__ import annotations

import tomllib
from pathlib import Path

import pytest

from stillstream import platform
from stillstream.adapters import sign_py
from stillstream.errors import SignError

ROOT = Path(__file__).resolve().parents[1]


def test_package_data_declares_device_info():
    data = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    pkg = data["tool"]["setuptools"]["package-data"]
    assert "stillstream.data" in pkg, "少了这行，装出来的包里就没有设备指纹"
    assert any(p.endswith(".json") for p in pkg["stillstream.data"])


def test_package_data_declares_web_assets():
    """前端拆成多个文件后，任何一个没打进 wheel，容器里的页面就会 404。"""
    data = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    pkg = data["tool"]["setuptools"]["package-data"]
    web = pkg.get("stillstream.web") or []
    for name in ("ui.html", "ui.css", "ui.js"):
        assert name in web, f"package-data 少了 {name}"
    web_dir = ROOT / "src" / "stillstream" / "web"
    for name in ("ui.html", "ui.css", "ui.js"):
        assert (web_dir / name).exists()

    # ES module 目录：一条 "ui/*.js" 要真的覆盖到每个文件
    modules = sorted((web_dir / "ui").glob("*.js"))
    assert modules, "ui/ 下应该有前端模块"
    assert "ui/*.js" in web, "package-data 少了 ui/*.js，模块装不进 wheel"
    for f in modules:
        assert (web_dir / "ui" / f.name).stat().st_size > 200


def test_builtin_file_actually_exists():
    path = ROOT / "src" / "stillstream" / "data" / platform.DEFAULT_DEVICE_INFO_FILE
    assert path.exists() and path.stat().st_size > 100


def test_missing_builtin_raises_sign_error(monkeypatch):
    monkeypatch.setattr(platform, "DEFAULT_DEVICE_INFO_FILE", "no_such_file.json")
    with pytest.raises(SignError) as ei:
        sign_py.load_default_device_info()
    msg = str(ei.value)
    assert "安装不完整" in msg and "device_info" in msg


def test_signer_open_fails_fast(monkeypatch):
    """PcSource.open() 会提前 open 签名器：配置/安装问题不该等到第一集"""
    monkeypatch.setattr(platform, "DEFAULT_DEVICE_INFO_FILE", "no_such_file.json")
    signer = sign_py.PySignProvider()
    with pytest.raises(SignError):
        signer.open()


# ---- 采集回来的指纹体检（doctor「设备指纹」那一行） ----
def _snapshot() -> dict:
    return {
        "HW5": "t6pfoml9679z52kqw93uqu75eflqdg1bykhl",
        "GJ2": "31b33ada-785b-efc7-cbad-c985880ba125-fcs011",
        "HK3": {"iI1": 1},
        "acd": "D2t6yNNzRqtSbN4GtZw4eGLn8tfc0Y1EYzqzMOCd9GiGMX17",
        "adi": "070BF8:016D89:6BDE99:1600",
        "acd": "D2t6yNNzRqtSbN4GtZw4eGLn8tfc0Y1EYzqzMOCd9GiGMX17",
        "adi": "070BF8:016D89:6BDE99:1600",
        "ew1": {"Wg7": "Mozilla",
                "yV2": "5.0 (Windows NT 10.0; Win64; x64) Chrome/143.0.0.0"},
    }


def _save(tmp_path, data) -> Path:
    p = tmp_path / "device-info.json"
    p.write_text(__import__("json").dumps(data, ensure_ascii=False), encoding="utf-8")
    return p


def test_audit_accepts_a_real_browser_snapshot(tmp_path):
    from stillstream.cli import _audit_device_info

    msg, ok = _audit_device_info(_save(tmp_path, _snapshot()))
    assert ok and "6 字段" in msg


def test_audit_flags_headless_ua(tmp_path):
    """无头浏览器采的指纹「看起来成功」，跑起来每集都被风控打回来。"""
    from stillstream.cli import _audit_device_info

    data = _snapshot()
    data["ew1"]["yV2"] = "5.0 (Windows NT 10.0) HeadlessChrome/158.0.0.0"
    msg, ok = _audit_device_info(_save(tmp_path, data))
    assert not ok and "无头" in msg


def test_audit_flags_missing_identity_fields(tmp_path):
    """粘贴被截断：JSON 还是合法的，只是少一半字段。"""
    from stillstream.cli import _audit_device_info

    data = _snapshot()
    data.pop("GJ2")
    msg, ok = _audit_device_info(_save(tmp_path, data))
    assert not ok and "GJ2" in msg


def test_audit_survives_broken_json(tmp_path):
    from stillstream.cli import _audit_device_info

    p = tmp_path / "device-info.json"
    p.write_text("{not json", encoding="utf-8")
    msg, ok = _audit_device_info(p)
    assert not ok and "JSON" in msg


# ---- 采集回来的指纹体检（doctor「设备指纹」那一行） ----
def _snapshot() -> dict:
    return {
        "HW5": "t6pfoml9679z52kqw93uqu75eflqdg1bykhl",
        "GJ2": "31b33ada-785b-efc7-cbad-c985880ba125-fcs011",
        "HK3": {"iI1": 1},
        "acd": "D2t6yNNzRqtSbN4GtZw4eGLn8tfc0Y1EYzqzMOCd9GiGMX17",
        "adi": "070BF8:016D89:6BDE99:1600",
        "acd": "D2t6yNNzRqtSbN4GtZw4eGLn8tfc0Y1EYzqzMOCd9GiGMX17",
        "adi": "070BF8:016D89:6BDE99:1600",
        "ew1": {"Wg7": "Mozilla",
                "yV2": "5.0 (Windows NT 10.0; Win64; x64) Chrome/143.0.0.0"},
    }


def _save(tmp_path, data) -> Path:
    p = tmp_path / "device-info.json"
    p.write_text(__import__("json").dumps(data, ensure_ascii=False), encoding="utf-8")
    return p


def test_audit_accepts_a_real_browser_snapshot(tmp_path):
    from stillstream.cli import _audit_device_info

    msg, ok = _audit_device_info(_save(tmp_path, _snapshot()))
    assert ok and "6 字段" in msg


def test_audit_flags_headless_ua(tmp_path):
    """无头浏览器采的指纹「看起来成功」，跑起来每集都被风控打回来。"""
    from stillstream.cli import _audit_device_info

    data = _snapshot()
    data["ew1"]["yV2"] = "5.0 (Windows NT 10.0) HeadlessChrome/158.0.0.0"
    msg, ok = _audit_device_info(_save(tmp_path, data))
    assert not ok and "无头" in msg


def test_audit_flags_missing_identity_fields(tmp_path):
    """粘贴被截断：JSON 还是合法的，只是少一半字段。"""
    from stillstream.cli import _audit_device_info

    data = _snapshot()
    data.pop("GJ2")
    msg, ok = _audit_device_info(_save(tmp_path, data))
    assert not ok and "GJ2" in msg


def test_audit_survives_broken_json(tmp_path):
    from stillstream.cli import _audit_device_info

    p = tmp_path / "device-info.json"
    p.write_text("{not json", encoding="utf-8")
    msg, ok = _audit_device_info(p)
    assert not ok and "JSON" in msg


def test_audit_flags_empty_canvas_fingerprint(tmp_path):
    """只等到身份齐就导出：acd/adi 是空的，比不换还糟（真实浏览器不会交白卷）。"""
    from stillstream.cli import _audit_device_info

    data = _snapshot()
    data["acd"] = None
    data["adi"] = None
    msg, ok = _audit_device_info(_save(tmp_path, data))
    assert not ok and "canvas" in msg


def test_audit_flags_empty_canvas_fingerprint(tmp_path):
    """只等到身份齐就导出：acd/adi 是空的，比不换还糟（真实浏览器不会交白卷）。"""
    from stillstream.cli import _audit_device_info

    data = _snapshot()
    data["acd"] = None
    data["adi"] = None
    msg, ok = _audit_device_info(_save(tmp_path, data))
    assert not ok and "canvas" in msg
