"""官网不能有死链：这条测试守的是 site/ 里那些「点了才 404」的错。

静态站没有构建步骤兜底，改一个文件名、挪一张截图，页面照旧能打开——
只有点下去才知道坏了。所以把发布前的那套检查也挂进单测，PR 上就红。
"""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def test_site_links_are_intact():
    r = subprocess.run([sys.executable, "tools/check-site.py"], cwd=str(ROOT),
                       capture_output=True, text=True, timeout=120)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "通过" in r.stdout


def test_site_has_nojekyll():
    """Pages 用分支做源时，没有 .nojekyll 就会走一遍 Jekyll。"""
    assert (ROOT / "site" / ".nojekyll").exists()


def test_site_version_matches_package():
    """顶栏那个版本徽章由 tools/set-version.py 维护，别让它单独漂走。

    新增页面（例如 troubleshooting）时最容易漏登记——逐页校验，不只盯首页。
    """
    from stillstream import __version__

    pages = sorted((ROOT / "site").glob("*.html"))
    assert pages
    for page in pages:
        html = page.read_text(encoding="utf-8")
        assert f'<span class="ver">{__version__}</span>' in html, page.name
