"""文档事实自检自己的测试：脚本是发版闸的一部分，它漏报比页面写错更糟。

每个用例都在 tmp_path 里搭一个最小仓库，不碰真实 README / site。
"""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "tools" / "check-docs.py"


def current_version() -> str:
    r = subprocess.run(
        [sys.executable, str(ROOT / "tools" / "set-version.py"), "--print"],
        cwd=ROOT, capture_output=True, text=True, timeout=30,
    )
    assert r.returncode == 0, r.stderr
    return r.stdout.strip()


def make_root(tmp_path: Path) -> Path:
    version = current_version()
    (tmp_path / "site" / "assets" / "img").mkdir(parents=True)
    (tmp_path / "src" / "stillstream").mkdir(parents=True)
    (tmp_path / "README.md").write_text(
        f"docker pull iamplusdev/still-stream:{version}\n", encoding="utf-8")
    (tmp_path / "site" / "assets" / "img" / "VERSION.txt").write_text(
        f"{version}\n", encoding="utf-8")
    (tmp_path / "site" / "usage.html").write_text(
        '<nav class="side"><a href="#disk">盘</a></nav>'
        '<main><h2 id="disk">盘</h2></main>\n', encoding="utf-8")
    (tmp_path / "src" / "stillstream" / "cli.py").write_text(
        'sub.add_parser("doctor")\n', encoding="utf-8")
    return tmp_path


def run(root: Path) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(SCRIPT), "--root", str(root)],
        cwd=ROOT, capture_output=True, text=True, timeout=60,
    )


def test_clean_docs_pass_with_tmp(tmp_path):
    r = run(make_root(tmp_path))
    assert r.returncode == 0, r.stdout + r.stderr


def test_stale_image_tag_is_caught(tmp_path):
    root = make_root(tmp_path)
    readme = root / "README.md"
    readme.write_text("docker pull iamplusdev/still-stream:0.2.14\n", encoding="utf-8")
    r = run(root)
    assert r.returncode == 1
    assert "镜像示例版本 0.2.14" in r.stderr


def test_missing_sidebar_anchor_is_caught(tmp_path):
    root = make_root(tmp_path)
    page = root / "site" / "usage.html"
    page.write_text(
        '<nav class="side"><a href="#disk">盘</a></nav>'
        '<main><h2 id="disk">盘</h2><h2 id="pwa">桌面</h2></main>\n',
        encoding="utf-8",
    )
    r = run(root)
    assert r.returncode == 1
    assert "侧栏漏了章节：pwa" in r.stderr
