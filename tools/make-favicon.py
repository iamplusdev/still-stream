#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""把官网的 mark.svg 渲染成 favicon.ico（多尺寸 PNG 打包）。

为什么不用现成库：项目只依赖标准库，本机 .venv 里既没有 Pillow 也没有 cairosvg。
浏览器本来就能把 SVG 栅格化，headless Chromium 截一张透明底 PNG 就行，剩下的
ICO 容器格式只有 6 字节头 + 每条 16 字节目录项，用 struct 拼一下即可。

尺寸按 Windows 与浏览器的惯例给：16（标签页）、32（任务栏/高分屏标签）、
48（桌面快捷方式）、64、256（Win10 大图标）。ICO 里每个条目都直接内嵌 PNG
（Vista 起支持），所以不需要 BMP 的拾色板那套。

用法：

    python tools/make-favicon.py            # 默认写 src/stillstream/web/favicon.ico
    python tools/make-favicon.py --out x.ico --svg some.svg

依赖 playwright（仅开发机，不进包依赖）。
"""
from __future__ import annotations

import argparse
import struct
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_SVG = ROOT / "site" / "assets" / "img" / "mark.svg"
DEFAULT_OUT = ROOT / "src" / "stillstream" / "web" / "favicon.ico"
DEFAULT_SITE_OUT = ROOT / "site" / "assets" / "img" / "favicon.ico"
SIZES = (16, 32, 48, 64, 256)

# 16px 专用简化字形：原 logo 的笔画只有 4.4/64，缩到 16px 是 1.1px，
# 小尾线与圆点会跟主弧线糊成一团（实测 16px 放大 8 倍就是一团灰）。
# 这里只留主弧线、笔画加到 7、去掉尾线、圆点放大到 r=4.6——牺牲细节换辨识度。
# 32px 及以上仍用原 mark.svg，笔画够清楚。
SMALL_SVG = (
    '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64" role="img" aria-label="静流">'
    '<rect width="64" height="64" rx="14" fill="#12545c"/>'
    '<g fill="none" stroke="#eaf4f5" stroke-width="7" stroke-linecap="round">'
    '<path d="M13.5 24h21c6.2 0 10 3.4 10 8s-3.8 8-10 8h-20"/>'
    '</g>'
    '<circle cx="47" cy="47.5" r="4.6" fill="#8fd3dc"/></svg>'
)
SMALL_MAX = 16


def render_png(svg: str, size: int) -> bytes:
    """用 headless Chromium 把 SVG 按目标像素渲染成透明底 PNG。"""
    from playwright.sync_api import sync_playwright

    # 给根元素直接塞宽高：缩放到目标尺寸由浏览器矢量栅格化完成，
    # 比先出大图再缩放清楚（小尺寸尤其明显）。
    inline = svg.replace("<svg ", f'<svg width="{size}" height="{size}" ', 1)
    html = (
        "<!doctype html><meta charset='utf-8'>"
        "<body style='margin:0;background:transparent'>"
        f"{inline}</body>"
    )
    with sync_playwright() as p:
        browser = p.chromium.launch(channel="chrome", headless=True)
        try:
            page = browser.new_context(
                viewport={"width": size, "height": size},
                device_scale_factor=1,
            ).new_page()
            page.set_content(html, wait_until="load")
            return page.screenshot(omit_background=True, clip={
                "x": 0, "y": 0, "width": size, "height": size})
        finally:
            browser.close()


def pack_ico(entries: list[tuple[int, bytes]]) -> bytes:
    """把若干 (尺寸, PNG 字节) 打包成 ICO。"""
    count = len(entries)
    head = struct.pack("<HHH", 0, 1, count)
    offset = 6 + 16 * count
    dir_bytes, blobs = b"", b""
    for size, png in entries:
        w = 0 if size >= 256 else size          # 0 表示 256
        dir_bytes += struct.pack(
            "<BBBBHHII", w, w, 0, 0, 1, 32, len(png), offset)
        offset += len(png)
        blobs += png
    return head + dir_bytes + blobs


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="mark.svg → favicon.ico")
    ap.add_argument("--svg", type=Path, default=DEFAULT_SVG)
    ap.add_argument("--out", type=Path, default=DEFAULT_OUT)
    # 控制台与官网共用同一份图标：默认顺手复制一份到官网，免得两边漂移。
    ap.add_argument("--site-out", type=Path, default=DEFAULT_SITE_OUT,
                    help="同时写到官网（与 --out 同路径时只写一次）")
    ap.add_argument("--sizes", default=",".join(str(s) for s in SIZES),
                    help="逗号分隔的尺寸列表（默认 16,32,48,64,256）")
    args = ap.parse_args(argv)

    svg = args.svg.read_text(encoding="utf-8")
    sizes = [int(s) for s in args.sizes.split(",") if s.strip()]
    entries = [(s, render_png(SMALL_SVG if s <= SMALL_MAX else svg, s))
               for s in sizes]

    # 冒烟校验：每张都必须是合法 PNG 签名，别把空图或错误页写进 ICO。
    for s, png in entries:
        if not png.startswith(b"\x89PNG\r\n\x1a\n"):
            print(f"渲染 {s}px 失败：不是 PNG（{png[:16]!r}）", file=sys.stderr)
            return 1

    blob = pack_ico(entries)
    outs = [args.out]
    if args.site_out and args.site_out.resolve() != args.out.resolve():
        outs.append(args.site_out)
    for path in outs:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(blob)
        print(f"写出 {path}（{len(blob)} 字节）")
    print("  " + " / ".join(f"{s}px {len(png)}B" for s, png in entries))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
