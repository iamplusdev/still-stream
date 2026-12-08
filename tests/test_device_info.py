# -*- coding: utf-8 -*-
"""内置设备指纹的打包与缺失处理。

背景：`pyproject.toml` 的 package-data 只声明了 ui.html，`pip install .`
之后 `stillstream/data/device_info_default.json` 不在 wheel 里，容器首次
下载就报 `[Errno 2] No such file or directory: .../device_info_default.json`。
"""
from __future__ import annotations

import shutil
import subprocess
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


def test_builtin_file_is_tracked_by_git():
    """上一条只能证明文件在磁盘上，证明不了它在仓库里。

    本机跑的是 `pip install -e .`，Python 直接读源码目录，文件躺在磁盘上就够了；
    所以 `.gitignore` 里一条裸 `data/` 会把 `src/stillstream/data/` 整个吞掉，
    本地 237 条测试全绿，干净 clone 出来的副本却根本没有这个包。CI 上线第一天
    就是这么红的：`ModuleNotFoundError: No module named 'stillstream.data'`。

    这里问的是版本控制，不是磁盘——两者的差别正好藏住这个 bug。
    """
    git = shutil.which("git")
    if not git or not (ROOT / ".git").exists():
        pytest.skip("不在 git 工作副本里（sdist 安装场景）")

    out = subprocess.run([git, "ls-files", "--", "src/stillstream/data"],
                         cwd=ROOT, capture_output=True, text=True, check=True).stdout
    names = {Path(p).name for p in out.split()}
    assert platform.DEFAULT_DEVICE_INFO_FILE in names, (
        "包内设备指纹没进版本控制：检查 .gitignore 里是不是写了裸 `data/`"
    )
    assert "__init__.py" in names, "少了 __init__.py，stillstream.data 不是包"

    # 光看已跟踪的文件不够：规则被人写回裸 `data/` 时，老文件仍被跟踪（gitignore
    # 管不着已跟踪的），只是往这个目录里新增的文件会被悄悄跳过。拿一个不存在的
    # 名字探一下，问的是「将来加文件会不会被吞」。
    probe = "src/stillstream/data/_new_package_file.json"
    ignored = subprocess.run([git, "check-ignore", "--no-index", "-q", probe],
                             cwd=ROOT, capture_output=True).returncode == 0
    assert not ignored, (
        f"{probe} 会被 .gitignore 忽略——包内数据目录必须保持可入库，"
        "忽略规则请写成 /data/ 而不是裸 data/"
    )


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
def test_audit_flags_empty_canvas_fingerprint(tmp_path):
    """只等到身份齐就导出：acd/adi 是空的，比不换还糟（真实浏览器不会交白卷）。"""
    from stillstream.cli import _audit_device_info

    data = _snapshot()
    data["acd"] = None
    data["adi"] = None
    msg, ok = _audit_device_info(_save(tmp_path, data))
    assert not ok and "canvas" in msg


def test_pc_device_uuid_is_stable_across_restarts(tmp_path):
    """补出来的设备号必须跨重启不变。

    早先每次启动都 uuid4()，容器重启一次就等于换了台机器，而登录票据还挂在
    上一个身份上——服务端看到「同一个 token 忽然换设备」，更容易被风控盯上。
    """
    from stillstream.adapters.cookies import ensure_pc_device_cookies

    first = ensure_pc_device_cookies([{"name": "1&_token", "value": "t"}],
                                     data_dir=tmp_path)
    stored = (tmp_path / "device-id").read_text(encoding="utf-8").strip()   # 必须落盘
    assert len(stored) == 36

    again = ensure_pc_device_cookies([{"name": "1&_token", "value": "t"}],
                                     data_dir=tmp_path)
    assert first == again
    device = [c for c in first if c["name"] == "1&_device"][0]["value"]
    assert stored in device                      # win32&<uuid>&4.0.14

    other = ensure_pc_device_cookies([], data_dir=tmp_path / "other")
    assert other[0]["value"] != first[0]["value"]


def test_pc_device_uuid_survives_broken_file(tmp_path):
    """文件坏了不能让下载起不来，退回「生成一个」。"""
    from stillstream.adapters.cookies import ensure_pc_device_cookies

    (tmp_path / "device-id").write_text("垃圾内容", encoding="utf-8")
    out = ensure_pc_device_cookies([], data_dir=tmp_path)
    assert len(out[0]["value"]) == 36

