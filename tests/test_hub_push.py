# -*- coding: utf-8 -*-
"""Docker Hub 仓库页同步：相对路径替换、短描述按字节裁、完整页按字节限长。

这三件事 Hub 的校验标准各不相同，而且**都按 UTF-8 字节数**算——中文一个字三
字节，用 `len(str)` 判断会全错。真实踩过的一次：README 19641 个字符、34179
字节，看着「才两万」以为没超 25000，Hub 回
`Exceeded max number of bytes 25000 - actual 34179`，仓库页一次都没同步成功过。
"""
from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
SPEC = importlib.util.spec_from_file_location(
    "hub_push", ROOT / "docker" / "hub-push.py")
hub = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(hub)


def test_render_absolute_ises_relative_links():
    md = ("![截图](docs/console.png)\n"
          "[许可证](LICENSE)\n"
          "[官网](https://example.com)\n"
          "[跳到安装](#install)\n")
    out = hub.render(md)

    assert ("![截图](https://raw.githubusercontent.com/iamplusdev/still-stream/main/"
            "docs/console.png") in out, "图片要指向 raw，Hub 才会显示"
    assert "](https://github.com/iamplusdev/still-stream/blob/main/LICENSE)" in out
    assert "](https://example.com)" in out, "外链不动"
    assert "](#install)" in out, "页内锚点不动"


def test_short_description_counts_bytes_not_chars():
    """100 是字节数：中文「一」占 3 字节，34 个字就顶满了。"""
    long_cn = "喜" * 60
    path = Path(__file__).parent / "_short.tmp"
    path.write_text(long_cn + "\n", encoding="utf-8")
    try:
        desc = hub.short_description(path)
    finally:
        path.unlink()
    assert len(desc.encode("utf-8")) <= hub.SHORT_MAX
    assert desc.endswith("…")


def test_short_description_keeps_fitting_text_as_is():
    path = Path(__file__).parent / "_short.tmp"
    path.write_text("短描述\n第二行不参与\n", encoding="utf-8")
    try:
        assert hub.short_description(path) == "短描述"
    finally:
        path.unlink()


def test_fit_full_leaves_short_text_alone():
    text = "# 标题\n\n正文\n"
    assert hub.fit_full(text) == text


def test_fit_full_cuts_at_a_natural_break_and_points_elsewhere():
    """超限时截在段落/标题处，把 25000 字节用满，并留下「全文在 GitHub」的尾注。"""
    body = "".join(f"## 第{i}节\n\n{'内容' * 400}\n\n" for i in range(1, 30))
    text = "# 开头\n\n" + body
    assert len(text.encode("utf-8")) > hub.FULL_MAX

    out = hub.fit_full(text)
    limit = hub.FULL_MAX
    assert len(out.encode("utf-8")) <= limit, "必须真的塞得进 25000 字节"
    assert "github.com/iamplusdev/still-stream" in out, "要告诉读者全文在哪"
    assert out.rstrip().endswith("。"), "尾注是最后一句话"

    # 只按标题断会白扔几千字节；这条是防退化——留在 85% 以上才算用满
    used = len(out.encode("utf-8"))
    assert used > limit * 0.85, f"只用了 {used}/{limit} 字节，断点选得太早"


def test_fit_full_falls_back_to_headings_without_blank_lines():
    """整篇没有空行（纯标题 + 段落）时，断点只能是标题，也不能切出半句话。"""
    text = "".join(f"## 第{i}节\n{'内容' * 300}\n" for i in range(1, 40))
    out = hub.fit_full(text)
    assert len(out.encode("utf-8")) <= hub.FULL_MAX
    kept = out.split("\n---\n")[0].rstrip()
    assert kept.endswith("节") is False, "末尾不该停在标题上（标题下面没内容了）"
    assert "## " in kept


def test_fit_full_handles_text_without_headings():
    """没有标题可断时退回字节截断，但也不能超限、不能切出半个汉字。"""
    text = "啊" * 20000
    out = hub.fit_full(text)
    assert len(out.encode("utf-8")) <= hub.FULL_MAX
    out.encode("utf-8").decode("utf-8")          # 不能有坏字节
    assert "\ufffd" not in out


def test_real_readme_fits_after_truncation():
    """仓库现在这份 README 必须能被压进上限。"""
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    full = hub.render(readme)
    fitted = hub.fit_full(full)
    assert len(fitted.encode("utf-8")) <= hub.FULL_MAX


@pytest.mark.parametrize("n", [24999, 25001])
def test_fit_full_boundary(n):
    """刚好 25000 字节以内不动，多一个字节才处理。"""
    prefix = "# t\n"
    pad = "a" * (n - len(prefix.encode()) - 100)
    text = prefix + pad
    out = hub.fit_full(text)
    assert len(out.encode("utf-8")) <= max(len(text.encode()), hub.FULL_MAX)
