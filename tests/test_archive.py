# -*- coding: utf-8 -*-
"""归档层测试：格式判断、后缀纠正、封面过滤。

真实音频的打标签验证跑不进单测（仓库里不放音频），但每个 M3 迭代都会
拿实际下载的文件跑一遍 `xmd archive` 验 tag 回读，见 README 的验收清单。
"""
from __future__ import annotations

from types import SimpleNamespace

from stillstream.archive import (AudioInfo, fetch_cover, fix_extension,
                                probe_audio, save_cover)


def test_audio_info_ext_mapping():
    assert AudioInfo(kind="MP4").ext == ".m4a"
    assert AudioInfo(kind="MP3").ext == ".mp3"
    assert AudioInfo(kind="FLAC").ext == ".flac"
    assert AudioInfo(kind="ZZZ").ext == ""


def test_probe_unknown_file_is_empty_not_error(tmp_path):
    f = tmp_path / "x.m4a"
    f.write_bytes(b"not audio at all")
    info = probe_audio(f)
    assert info == AudioInfo()
    assert info.playable is False


def test_fix_extension_leaves_unknown_untouched(tmp_path):
    f = tmp_path / "x.m4a"
    f.write_bytes(b"nope")
    assert fix_extension(f) == f


def test_fix_extension_does_not_clobber_existing_target(tmp_path):
    """判出是 mp3 但同名 .mp3 已存在时，宁可保留原名也不覆盖别人的文件。"""
    src = tmp_path / "a.m4a"
    src.write_bytes(b"nope")
    (tmp_path / "a.mp3").write_bytes(b"other")
    assert fix_extension(src) == src
    assert (tmp_path / "a.mp3").read_bytes() == b"other"


class _StubHttp:
    def __init__(self, body: bytes, status: int = 200):
        self._body = body
        self._status = status

    def get(self, url, params=None, headers=None):
        return SimpleNamespace(status_code=self._status, content=self._body)


def test_fetch_cover_accepts_jpeg():
    data = b"\xff\xd8\xff\xe0" + b"0" * 100
    assert fetch_cover(_StubHttp(data), "http://x/c.jpg") == data


def test_fetch_cover_accepts_png():
    data = b"\x89PNG\r\n\x1a\n" + b"0" * 100
    assert fetch_cover(_StubHttp(data), "http://x/c.png") == data


def test_fetch_cover_rejects_html_error_page():
    """CDN 有时回 200 + HTML 错误页，别把它当封面嵌进音频。"""
    html = b"<html><body>404 not found</body></html>"
    assert fetch_cover(_StubHttp(html), "http://x/c.jpg") is None


def test_fetch_cover_rejects_oversized():
    data = b"\xff\xd8" + b"0" * (9 * 1024 * 1024)
    assert fetch_cover(_StubHttp(data), "http://x/c.jpg") is None


def test_fetch_cover_empty_url():
    assert fetch_cover(_StubHttp(b"\xff\xd8"), "") is None


def test_save_cover_uses_matching_extension(tmp_path):
    png = tmp_path / "a"
    path = save_cover(b"\x89PNG\r\n\x1a\n" + b"0" * 10, png)
    assert path.name == "cover.png" and path.exists()


def test_save_cover_jpeg(tmp_path):
    path = save_cover(b"\xff\xd8" + b"0" * 10, tmp_path / "b")
    assert path.name == "cover.jpg" and path.exists()
