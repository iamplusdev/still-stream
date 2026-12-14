#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""控制台左上角那枚 logo → favicon.ico（多尺寸 PNG 打包）+ 官网站标 SVG。

图形抄自 `web/ui.html` 的侧栏品牌块：天蓝渐变（145deg，#38bdf8 → #0284c7）圆角方块
里三道白色波浪线（21px 的 SVG 摆在 34px 的方块里，笔画 1.9/24，第三道 45% 透明）。
下面 `LOGO_FULL` 是按同一组比例坐标换算到 64 视窗的复刻，34px 下与原图并排看基本
看不出差别。

`LOGO_FULL` 同时是官网页头与 hero 的 `site/assets/img/mark.svg`：同一份字符串
原样落盘（`--svg-out`），而不是各画一版——图标从青绿换成蓝色后，页面上挂着的
还是旧标就是两边漂移的典型。栅格化只服务 ICO，SVG 不需要浏览器。

为什么不用现成库：项目只依赖标准库，本机 .venv 里既没有 Pillow 也没有 cairosvg。
浏览器本来就能把 SVG 栅格化，headless Chromium 截一张透明底 PNG 就行，剩下的
ICO 容器格式只有 6 字节头 + 每条 16 字节目录项，用 struct 拼一下即可。

尺寸按 Windows 与浏览器的惯例给：16（标签页）、32（任务栏/高分屏标签）、
48（桌面快捷方式）、64、256（Win10 大图标）。ICO 里每个条目都直接内嵌 PNG
（Vista 起支持），所以不需要 BMP 的拾色板那套。

16px 用单独的简化字形（`LOGO_SMALL`）：原图三道波浪缩到 16px 笔画只剩 0.78px，
三道线糊成一片灰。简化版改成两道、加粗到约 1.7px、间距拉大——放大看能认出两道
波浪，32px 及以上仍用原图（三道都分得开）。

用法：

    python tools/make-favicon.py            # 写控制台与官网两份 favicon.ico，外加官网 mark.svg
    python tools/make-favicon.py --svg-only # 只刷官网品牌标 SVG（不重新栅格化）
    python tools/make-favicon.py --out x.ico

依赖 playwright（仅开发机，不进包依赖）。
"""
from __future__ import annotations

import argparse
import struct
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_OUT = ROOT / "src" / "stillstream" / "web" / "favicon.ico"
DEFAULT_SITE_OUT = ROOT / "site" / "assets" / "img" / "favicon.ico"
# 官网页头与 hero 的站标就是同一枚图形的矢量版：从同一份 LOGO_FULL 写出，
# 免得图标换成蓝色了、页面还挂着旧标。
DEFAULT_SVG_OUT = ROOT / "site" / "assets" / "img" / "mark.svg"
SIZES = (16, 32, 48, 64, 256)

# ---- 图形 ----
# 64 视窗里的圆角方块：圆角 11/34 → 20.7，渐变方向按 CSS 145deg 换算到 userSpaceOnUse。
_SHELL = (
    '<defs><linearGradient id="g" gradientUnits="userSpaceOnUse" '
    'x1="6.4" y1="-4.5" x2="57.6" y2="68.5">'
    '<stop offset="0" stop-color="#38bdf8"/><stop offset="1" stop-color="#0284c7"/>'
    '</linearGradient></defs>'
    '<rect width="64" height="64" rx="20.7" fill="url(#g)"/>'
)

# 原图：三道平行波浪（x 4→21，y 9 / 14 / 19，第三道 45%），
# 21px SVG 居中放进 34px 方块 → 64 视窗里 translate 12.24、缩放 1.647。
LOGO_FULL = (
    '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64" role="img" aria-label="静流">'
    + _SHELL +
    '<g transform="translate(12.24 12.24) scale(1.647)" fill="none" stroke="#fff" '
    'stroke-width="1.9" stroke-linecap="round">'
    '<path d="M4 9c2.2-2.4 4.4-2.4 6.6 0S15 11.4 17.2 9 21 6.6 21 6.6"/>'
    '<path d="M4 14c2.2-2.4 4.4-2.4 6.6 0S15 16.4 17.2 14 21 11.6 21 11.6"/>'
    '<path d="M4 19c2.2-2.4 4.4-2.4 6.6 0S15 21.4 17.2 19 21 16.6 21 16.6" opacity=".45"/>'
    '</g></svg>'
)


def _wave(y: float, a: float) -> str:
    """同一条波浪形状，按幅度 a（对应原图的 2.4）生成路径。"""
    return (f"M4 {y}c{a * 0.92:.2f}-{a:.2f} {a * 1.83:.2f}-{a:.2f} {a * 2.75:.2f} 0"
            f"S15 {y + a:.2f} 17.2 {y} 21 {y - a:.2f} 21 {y - a:.2f}")


# 16px 专用：两道、加粗、拉开间距、放大占位（同一形状语言，不是另一个标）。
LOGO_SMALL = (
    '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64" role="img" aria-label="静流">'
    + _SHELL +
    '<g transform="translate(2 -1.6) scale(2.4)" fill="none" stroke="#fff" '
    'stroke-width="2.9" stroke-linecap="round">'
    f'<path d="{_wave(9.6, 2.9)}"/>'
    f'<path d="{_wave(17.2, 2.9)}"/>'
    '</g></svg>'
)
SMALL_MAX = 16


def write_svg(path: Path) -> None:
    """把 LOGO_FULL 原样写成官网站标（内容没变就不落盘，免得白改 mtime）。"""
    data = (LOGO_FULL + "\n").encode("utf-8")
    if path.exists() and path.read_bytes() == data:
        print(f"站标未变 {path}")
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    print(f"写出 {path}（{len(data)} 字节）")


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
    ap = argparse.ArgumentParser(description="控制台 logo → favicon.ico + 官网站标 SVG")
    ap.add_argument("--out", type=Path, default=DEFAULT_OUT)
    # 控制台与官网共用同一份图标：默认顺手复制一份到官网，免得两边漂移。
    ap.add_argument("--site-out", type=Path, default=DEFAULT_SITE_OUT,
                    help="同时写到官网（与 --out 同路径时只写一次）")
    ap.add_argument("--svg-out", type=Path, default=DEFAULT_SVG_OUT,
                    help="同时把 LOGO_FULL 写成官网站标 mark.svg")
    ap.add_argument("--no-svg", action="store_true", help="只动 favicon，不碰站标 SVG")
    ap.add_argument("--svg-only", action="store_true",
                    help="只写站标 SVG，不渲染 favicon")
    ap.add_argument("--sizes", default=",".join(str(s) for s in SIZES),
                    help="逗号分隔的尺寸列表（默认 16,32,48,64,256）")
    args = ap.parse_args(argv)

    if args.svg_out and not args.no_svg:
        write_svg(args.svg_out)
    if args.svg_only:
        return 0

    sizes = [int(s) for s in args.sizes.split(",") if s.strip()]
    entries = [(s, render_png(LOGO_SMALL if s <= SMALL_MAX else LOGO_FULL, s))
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
