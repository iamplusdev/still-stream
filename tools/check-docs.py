#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""文档事实自检：把「自检全绿但页面还在教人拉旧镜像」这类漂移拦在发布前。

`check-site.py` 管链接与文件存在，`set-version.py --check` 管七个版本锚点；
它们都看不到正文里的示例命令、硬编码测试数和文档目录漏项。本脚本补这一层，
只依赖标准库，不联网、不改文件。

检查五件事：
1. README / site / 用户向 docs 里的镜像示例版本号 = 当前版本（或次版本 / latest）。
2. 截图版本戳 `site/assets/img/VERSION.txt` = 当前版本：截图没重拍就不许发版。
3. 文档里不再硬编码「292 条测试 / 292 passed」这类会随时间失效的数字。
4. 文档页侧栏锚点与正文 h2 id 一一对应（漏一项就是用户滚不到的章节）。
5. `stillstream <cmd>` 示例里的子命令在 cli.py 里真的存在。

用法：
    python tools/check-docs.py
    python tools/check-docs.py --root /path/to/repo
"""
from __future__ import annotations

import argparse
import re
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent

TAG_RE = re.compile(r"iamplusdev/still-stream:([0-9][\w.-]*)")
COUNT_RE = re.compile(r"\b\d{2,4}\s*(?:条测试|passed)\b")
CLI_RE = re.compile(r"\bstillstream\s+([a-z][a-z-]*)\b")
ADD_PARSER_RE = re.compile(r"add_parser\(\s*['\"]([a-z][\w-]*)")


def baseline() -> str:
    """版本号只有一个真源：pyproject.toml，经 set-version.py 读出来。"""
    r = subprocess.run(
        [sys.executable, str(HERE / "set-version.py"), "--print"],
        cwd=ROOT, capture_output=True, text=True, timeout=30,
    )
    if r.returncode != 0:
        raise SystemExit(f"[错误] 读不到基准版本：{r.stderr.strip()}")
    return r.stdout.strip()


def user_docs(root: Path) -> list[Path]:
    paths = [root / "README.md", *sorted((root / "site").glob("*.html"))]
    paths += [root / "docs" / name for name in ("FAQ.md", "ARCHITECTURE.md")]
    return [p for p in paths if p.is_file()]


def check_version_tags(root: Path, files: list[Path], base: str) -> list[str]:
    errors: list[str] = []
    minor = base.rsplit(".", 1)[0]
    allowed = {base, minor, "latest"}
    for path in files:
        text = path.read_text(encoding="utf-8")
        for m in TAG_RE.finditer(text):
            tag = m.group(1)
            if tag not in allowed:
                line = text.count("\n", 0, m.start()) + 1
                errors.append(
                    f"{path.relative_to(root)}:{line} 镜像示例版本 {tag} "
                    f"与当前版本 {base} 不一致"
                )

    marker = root / "site" / "assets" / "img" / "VERSION.txt"
    if not marker.is_file():
        errors.append("缺少 site/assets/img/VERSION.txt：截图版本戳没有维护")
    else:
        got = marker.read_text(encoding="utf-8").strip()
        if got != base:
            errors.append(
                f"site/assets/img/VERSION.txt 写的是 {got}，截图应在 {base} 重拍"
            )
    return errors


def check_counts(root: Path, files: list[Path]) -> list[str]:
    errors: list[str] = []
    for path in files:
        text = path.read_text(encoding="utf-8")
        for m in COUNT_RE.finditer(text):
            line = text.count("\n", 0, m.start()) + 1
            errors.append(
                f"{path.relative_to(root)}:{line} 硬编码了会失效的测试数 "
                f"{m.group(0)}，改成「pytest 全绿」即可"
            )
    return errors


def check_nav(root: Path) -> list[str]:
    errors: list[str] = []
    for page in sorted((root / "site").glob("*.html")):
        html = page.read_text(encoding="utf-8")
        nav = re.search(r'<nav class="side".*?</nav>', html, re.S)
        if not nav:
            continue
        anchors = set(re.findall(r'href="#([\w-]+)"', nav.group(0)))
        headings = set(re.findall(r'<h2 id="([\w-]+)"', html))
        missing = sorted(headings - anchors)
        extra = sorted(anchors - headings)
        if missing:
            errors.append(
                f"{page.relative_to(root)} 侧栏漏了章节：{', '.join(missing)}"
            )
        if extra:
            errors.append(
                f"{page.relative_to(root)} 侧栏锚点指向不存在的章节：{', '.join(extra)}"
            )
    return errors


def check_cli(root: Path, files: list[Path]) -> list[str]:
    cli = (root / "src" / "stillstream" / "cli.py").read_text(encoding="utf-8")
    commands = set(ADD_PARSER_RE.findall(cli))
    errors: list[str] = []
    for path in files:
        text = path.read_text(encoding="utf-8")
        for m in CLI_RE.finditer(text):
            cmd = m.group(1)
            if cmd in commands:
                continue
            line = text.count("\n", 0, m.start()) + 1
            errors.append(
                f"{path.relative_to(root)}:{line} 示例了不存在的命令 stillstream {cmd}"
            )
    return errors


def check(root: Path) -> list[str]:
    base = baseline()
    files = user_docs(root)
    errors: list[str] = []
    errors += check_version_tags(root, files, base)
    errors += check_counts(root, files)
    errors += check_nav(root)
    errors += check_cli(root, files)
    return errors


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="文档/官网事实自检（版本、锚点、命令、数字）")
    ap.add_argument("--root", default=str(ROOT), help="仓库根目录")
    args = ap.parse_args(argv)

    root = Path(args.root).resolve()
    if not (root / "README.md").is_file():
        print(f"[失败] {root} 下没有 README.md", file=sys.stderr)
        return 1

    errors = check(root)
    if errors:
        print(f"[失败] {len(errors)} 个问题：", file=sys.stderr)
        for e in errors:
            print(f"  - {e}", file=sys.stderr)
        return 1
    print(f"[通过] 文档事实自检通过（{len(user_docs(root))} 个用户向文件，基准 {baseline()}）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
