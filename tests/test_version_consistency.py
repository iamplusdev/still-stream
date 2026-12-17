"""版本号多处一致：CI 会拿它当发版闸门，所以它自己也要有人看着。

这里只跑脚本、不 import：脚本是给人手敲的 CLI，`--check` 的退出码就是契约本身。
"""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "tools" / "set-version.py"


def run(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(SCRIPT), *args],
        cwd=ROOT, capture_output=True, text=True, timeout=60,
    )


def test_versions_are_consistent():
    """pyproject / __version__ / compose / 三页站点徽章 / README 是同一个值。"""
    r = run("--check")
    assert r.returncode == 0, r.stdout + r.stderr
    assert "全部一致" in r.stdout


def test_check_rejects_foreign_tag():
    """tag 说 9.9.9、仓库里写的不是它时，闸门必须红——推送不可逆，这一条不能软。"""
    r = run("--check", "--expect", "9.9.9")
    assert r.returncode == 1
    assert "9.9.9" in (r.stdout + r.stderr)


def test_dry_run_does_not_touch_files():
    """--dry-run 只打印。真写盘的那条路径由发版时的 set-version 走，不在这里动仓库。"""
    before = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    r = run("0.9.9", "--dry-run")
    assert r.returncode == 0, r.stderr
    assert (ROOT / "pyproject.toml").read_text(encoding="utf-8") == before
    assert '0.9.9' in r.stdout
