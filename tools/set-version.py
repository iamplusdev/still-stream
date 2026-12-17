#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""一处改版本号，八处一起动；也能反过来校验它们是不是同一个值。

为什么需要这个东西：版本号在仓库里躺在八处锚点——

    pyproject.toml            包元数据，`pip install` 与 `stillstream --version` 读它
    src/stillstream/__init__.py  `__version__`，Web 控制台右下角与 /api/state 读它
    docker-compose.yml        compose 钉的镜像 tag，决定「照 compose 起的人拉到哪一版」
    site/{index,install,usage,troubleshooting}.html  官网四页顶栏的版本徽章
    README.md                 「镜像 tag」那一句里的 `0.2.5` / `0.2`

手改的失败方式不是「改错」，是「改漏」：只改了 pyproject 就发了 tag，于是 Hub 上
多出一个自称 0.2.6、镜像里 `stillstream --version` 还是 0.2.5 的版本——推上去收不回来，
被人拉走的那份 manifest 永远错着。所以 CI 在构建之前先跑 `--check`，任何一处不一致直接红。

用法：

    python tools/set-version.py 0.2.6           # 各处一起写
    python tools/set-version.py 0.2.6 --dry-run # 只打印将要改的地方
    python tools/set-version.py --check         # 校验各处一致（CI 用）
    python tools/set-version.py --check --expect 0.2.6   # 再核对 tag 说的版本

只依赖标准库；不读 git，不发网络请求。
"""
from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SEMVER = re.compile(r"^\d+\.\d+\.\d+$")

# 官网每一页顶栏都挂着同一个版本徽章。只登记 index 会漏掉 install / usage——
# 0.2.12 发完还挂着 0.2.5，是用户自己看出来的；新增 troubleshooting 后同样要登记。
# 逐页登记，缺了只跳过不算错。
SITE_PAGES = ("index", "install", "usage", "troubleshooting")

# 每一处：怎么读、怎么写、以及读不到时该说什么。
# 写的时候一律用「整行锚定」的正则，不做字符串全局替换——README 里 `0.2` 这种
# 短串到处都是，全局替换会把 `0.2.5` 改完再撞上 `0.2` 的残留。
TARGETS = [
    {
        "name": "pyproject.toml",
        "path": "pyproject.toml",
        "read": re.compile(r'(?m)^version = "([^"]+)"'),
        "write": 'version = "{v}"',
        "golden": True,          # 这个文件是版本号的唯一真源
        "hint": 'pyproject.toml 里没找到 `version = "x.y.z"`',
    },
    {
        "name": "stillstream.__version__",
        "path": "src/stillstream/__init__.py",
        "read": re.compile(r'(?m)^__version__ = "([^"]+)"'),
        "write": '__version__ = "{v}"',
        "hint": 'src/stillstream/__init__.py 里没找到 `__version__ = "x.y.z"`',
    },
    {
        "name": "docker-compose.yml",
        "path": "docker-compose.yml",
        "read": re.compile(r'(?m)^(\s*image:\s*iamplusdev/still-stream:)(\S+)\s*$'),
        "value_group": 2,        # 第一个捕获组是前缀，版本号在第二个
        "write": None,           # 只换冒号后面那一段，前缀原样保留
        "hint": "docker-compose.yml 里没找到 `image: iamplusdev/still-stream:<tag>`",
    },
    *[
        {
            "name": f"site/{page}.html",
            "path": f"site/{page}.html",
            "read": re.compile(r'<span class="ver">([^<]+)</span>'),
            "write": '<span class="ver">{v}</span>',
            "hint": f'site/{page}.html 里没找到版本徽章 `<span class="ver">x.y.z</span>`',
            "optional_missing": True,   # 站点先于本脚本存在时，缺了不算错
        }
        for page in SITE_PAGES
    ],
    {
        "name": "README.md",
        "path": "README.md",
        "read": re.compile(r"另有 `([^`]+)` / `([^`]+)` 版本 tag"),
        "write": "另有 `{v}` / `{minor}` 版本 tag",
        "hint": "README.md 里没找到 `另有 `x.y.z` / `x.y` 版本 tag` 这一句",
    },
]


def _read_text(path: Path) -> str:
    # newline="" 保留原有行尾：仓库里是 LF，Windows 上默认写回会整篇变成 CRLF，
    # 于是「只改了一个版本号」变成五千行 diff。
    with open(path, "r", encoding="utf-8", newline="") as fh:
        return fh.read()


def _write_text(path: Path, text: str) -> None:
    with open(path, "w", encoding="utf-8", newline="") as fh:
        fh.write(text)


def current(target: dict) -> tuple[str | None, str | None]:
    """返回 (读到的值, 缺失说明)。

    compose 的正则有两个捕获组（前缀 + 版本），所以取值组号写在 target 里；
    其余各处默认取第一个组。
    """
    path = ROOT / target["path"]
    if not path.exists():
        return None, f'{target["path"]} 不存在'
    text = _read_text(path)
    m = target["read"].search(text)
    if not m:
        return None, target["hint"]
    return m.group(target.get("value_group", 1)), None


def write(target: dict, version: str) -> bool:
    """把某处的版本改成 version，返回是否真的改了。"""
    path = ROOT / target["path"]
    text = _read_text(path)
    minor = version.rsplit(".", 1)[0]
    replacement = (target["write"] or "").format(v=version, minor=minor) if target["write"] else ""

    if target["write"] is not None:
        new_text, n = target["read"].subn(lambda _m: replacement, text)
    else:
        # compose：只替换第二个捕获组，保住缩进与前缀
        def _sub(m: re.Match) -> str:
            return f"{m.group(1)}{version}"

        new_text, n = target["read"].subn(_sub, text)

    if n == 0:
        raise SystemExit(f"[错误] {target['hint']}")
    if new_text == text:
        return False
    _write_text(path, new_text)
    return True


def cmd_check(expect: str | None) -> int:
    golden = next(t for t in TARGETS if t.get("golden"))
    base, err = current(golden)
    if not base:
        print(f"[失败] {err}", file=sys.stderr)
        return 1

    print(f"==> 校验 {len(TARGETS)} 处版本号（基准 {golden['path']} = {base}）")
    bad = 0
    for t in TARGETS:
        got, err = current(t)
        if got is None:
            if t.get("optional_missing") and err and "不存在" in err:
                print(f"    跳过  {t['name']:<26} （{err}）")
                continue
            print(f"    [缺失] {t['name']:<24} {err}")
            bad += 1
            continue
        ok = got == base
        print(f"    {'一致' if ok else '[不一致]'} {t['name']:<26} {got}")
        if not ok:
            bad += 1

    if expect and expect != base:
        print(f"    [不一致] tag 说 {expect}，仓库里写的却是 {base}")
        bad += 1

    if bad:
        print(
            "\n[失败] 有 {} 处不一致。先跑 `python tools/set-version.py {}` 并提交，"
            "再重新打 tag——不能推一个自称 {} 里跑着 {} 的镜像，推送不可逆。".format(
                bad, expect or base, expect or base, base
            ),
            file=sys.stderr,
        )
        return 1
    print("    全部一致")
    return 0


def cmd_write(version: str, dry_run: bool) -> int:
    if not SEMVER.match(version):
        raise SystemExit(f"[错误] 版本号要写成 x.y.z，收到 {version!r}")
    old, err = current(next(t for t in TARGETS if t.get("golden")))
    print(f"==> {old} -> {version}{'（dry-run，不落盘）' if dry_run else ''}")
    if old == version:
        print("    基准版本已经是这个值，其余各处仍按它校正一遍")
    changed = 0
    for t in TARGETS:
        got, miss = current(t)
        if got is None:
            if t.get("optional_missing"):
                print(f"    跳过  {t['name']:<26} （{miss}）")
                continue
            raise SystemExit(f"[错误] {miss}")
        if got == version:
            print(f"    不变  {t['name']:<26} {got}")
            continue
        print(f"    改    {t['name']:<26} {got} -> {version}")
        if not dry_run:
            write(t, version)
            changed += 1
    if dry_run:
        return 0
    print(f"\n已改 {changed} 处。下一步：")
    print("    git add -A && git commit -m '发版 {0}'".format(version))
    print(f"    git tag v{version} && git push origin main v{version}")
    return 0


def cmd_read() -> int:
    """只把基准版本号打出来（CI 里要把它塞进 tag/label，不想为此再写一遍正则）。"""
    base, err = current(next(t for t in TARGETS if t.get("golden")))
    if not base:
        print(f"[错误] {err}", file=sys.stderr)
        return 1
    print(base)
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description="同步/校验仓库里的版本号（pyproject / __init__ / compose / 官网三页 / README）",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__.split("用法：")[1] if "用法：" in __doc__ else None,
    )
    ap.add_argument("version", nargs="?", help="新的版本号，形如 0.2.6")
    ap.add_argument("--check", action="store_true", help="只校验，不写")
    ap.add_argument("--print", dest="print_only", action="store_true",
                    help="只打印当前版本号（取 pyproject.toml 那处）")
    ap.add_argument("--expect", help="配合 --check：再核对一个外部版本（CI 里传 tag 那一段）")
    ap.add_argument("--dry-run", action="store_true", help="只打印将要做的事")
    args = ap.parse_args(argv)

    if args.print_only:
        return cmd_read()
    if args.check:
        return cmd_check(args.expect)
    if not args.version:
        ap.error("要么给一个版本号，要么用 --check / --print")
    return cmd_write(args.version, args.dry_run)


if __name__ == "__main__":
    sys.exit(main())
