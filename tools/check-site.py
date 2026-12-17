#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""官网自检：发布之前先把「点了会 404」的那几类问题在这里拦下来。

    python tools/check-site.py            # 检查 site/
    python tools/check-site.py --root site

检查四件事，每一条都对应一次真实事故：

1. **没有根绝对路径**（`href="/x"`）。GitHub Pages 的项目站地址带仓库名
   （`https://<owner>.github.io/still-stream/`），`/x` 会指到域名根去。本机双击
   打开、或者用静态服务器在 `/` 上预览，这条错都看不出来——只有上线后才 404。
2. **本地链接与图片都真的存在**。`assets/img/console.png` 少一个字母，页面上
   就是一块空白，而 HTML 本身合法。
3. **跨页链接指向的 .html 在不在**。导航栏里多写一个还没建的页面，等于首页上
   挂着一条死链。
4. **`.nojekyll` 在**。Pages 用分支做源时，没有它就会走一遍 Jekyll，以下划线
   开头的文件会被吃掉。

只依赖标准库，不需要 Node。
"""
from __future__ import annotations

import argparse
import re
import sys
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import unquote, urlsplit

REF = re.compile(r'^(?:[a-z][a-z0-9+.-]*:|//|#|mailto:|tel:|data:)', re.I)


class Refs(HTMLParser):
    """收集一个 HTML 里的 href/src，以及它有没有 lang / viewport。"""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.refs: list[tuple[str, str]] = []      # (标签名, 值)
        self.has_lang = False
        self.has_viewport = False

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "html" and (a.get("lang") or "").strip():
            self.has_lang = True
        if tag == "meta" and (a.get("name") or "").lower() == "viewport":
            self.has_viewport = True
        for key in ("href", "src"):
            val = a.get(key)
            if val:
                self.refs.append((tag, val.strip()))
        # <picture><source srcset="x.webp" type="image/webp">：WebP 与 PNG 双份资源，
        # 少了它反向检查会把精简后的 WebP 当成没人引用的残留。
        srcset = a.get("srcset")
        if srcset:
            first = srcset.split(",", 1)[0].strip().split()
            if first:
                self.refs.append((tag, first[0]))


def local_target(page: Path, ref: str) -> Path | None:
    """把一个相对引用解析成仓库里的文件路径；外链/锚点/根绝对路径返回 None。"""
    if not ref or REF.match(ref):
        return None
    parts = urlsplit(ref)
    path = unquote(parts.path)
    if not path or path.startswith("/"):
        return None            # 根绝对路径：由第 1 条检查单独报错，这里不重复
    return (page.parent / path).resolve()


def check(root: Path) -> list[str]:
    errors: list[str] = []
    pages = sorted(root.rglob("*.html"))
    if not pages:
        return [f"{root} 里没有 .html——官网是空的"]

    if not (root / ".nojekyll").exists():
        errors.append("缺少 site/.nojekyll：Pages 会拿 Jekyll 处理这份静态站")

    for page in pages:
        rel = page.relative_to(root).as_posix()
        html = page.read_text(encoding="utf-8")
        parser = Refs()
        parser.feed(html)

        if 'href="/' in html or 'src="/' in html:
            for line_no, line in enumerate(html.splitlines(), 1):
                if re.search(r'(?:href|src)="/', line):
                    errors.append(f"{rel}:{line_no} 用了根绝对路径，站点挂在子路径下会 404")
        if not parser.has_lang:
            errors.append(f"{rel} <html> 没写 lang")
        if not parser.has_viewport:
            errors.append(f"{rel} 缺 viewport meta，手机上会被缩成桌面版")
        if "<title>" not in html:
            errors.append(f"{rel} 没有 <title>")

        for tag, ref in parser.refs:
            target = local_target(page, ref)
            if target is None:
                continue
            if not target.exists():
                errors.append(f"{rel} 引用了不存在的 {ref}（<{tag}>）")
            elif target.is_dir():
                errors.append(f"{rel} 的 {ref} 指向目录，服务器不会当成目录索引")

    # 反向检查：site/ 里的文件有没有根本没人引用（多半是改名后的残留）
    referenced = set()
    for page in pages:
        parser = Refs()
        parser.feed(page.read_text(encoding="utf-8"))
        for _tag, ref in parser.refs:
            target = local_target(page, ref)
            if target:
                referenced.add(target)
    for path in root.rglob("*"):
        if not path.is_file() or path.name.startswith("."):
            continue
        if path.suffix.lower() in {".png", ".jpg", ".jpeg", ".webp", ".svg", ".ico"}:
            if path.resolve() not in referenced:
                errors.append(f"{path.relative_to(root).as_posix()} 没有被任何页面引用")

    # 独立取 Cookie 脚本：site/ 那份给官网一条命令下载，tools/ 那份给仓库用户
    # 直接跑；两份内容必须一致，改一份忘同步另一份就会线上线下行为不一样。
    shipped = root / "get-cookie.ps1"
    mirror = root.parent / "tools" / "get-cookie.ps1"
    if shipped.is_file() and mirror.is_file():
        if shipped.read_bytes() != mirror.read_bytes():
            errors.append("site/get-cookie.ps1 与 tools/get-cookie.ps1 不一致，改一份要同步另一份")
    return errors


def main(argv: list[str] | None = None) -> int:
    here = Path(__file__).resolve().parent.parent
    ap = argparse.ArgumentParser(description="官网自检（链接、路径、必备文件）")
    ap.add_argument("--root", default=str(here / "site"), help="站点根目录")
    args = ap.parse_args(argv)

    root = Path(args.root).resolve()
    if not root.is_dir():
        print(f"[失败] 找不到目录 {root}", file=sys.stderr)
        return 1

    errors = check(root)
    if errors:
        print(f"[失败] {len(errors)} 个问题：", file=sys.stderr)
        for e in errors:
            print(f"  - {e}", file=sys.stderr)
        return 1
    pages = len(list(root.rglob("*.html")))
    print(f"[通过] site/ 自检通过（{pages} 个页面）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
