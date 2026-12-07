# -*- coding: utf-8 -*-
"""下载层测试：Range 续传、尺寸一致、错误码。

用一个本地 HTTP 服务模拟 CDN，避免测试依赖外网。
"""
from __future__ import annotations

import http.server
import threading

import pytest

from stillstream.errors import NetworkError
from stillstream.net import HttpClient

DATA = bytes(range(256)) * 400          # 102400 字节，内容可校验


class _Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):                    # noqa: N802 - 基类命名
        if self.path.startswith("/missing"):
            self.send_error(404)
            return
        rng = self.headers.get("Range", "")
        if rng.startswith("bytes="):
            start = int(rng.split("=", 1)[1].split("-")[0])
            body = DATA[start:]
            self.send_response(206)
            self.send_header("Content-Range",
                             f"bytes {start}-{len(DATA) - 1}/{len(DATA)}")
        else:
            body = DATA
            self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_args):        # 静音
        pass


@pytest.fixture(scope="module")
def base_url():
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()
    server.server_close()


def test_download_full(tmp_path, base_url):
    dest = tmp_path / "a.mp3"
    size = HttpClient().download(f"{base_url}/a.mp3", dest)
    assert size == len(DATA)
    assert dest.read_bytes() == DATA
    assert not (tmp_path / "a.mp3.part").exists()


def test_download_resumes_from_part(tmp_path, base_url):
    """已有 .part 时走 Range 续传，只补缺的部分。"""
    dest = tmp_path / "b.m4a"
    part = tmp_path / "b.m4a.part"
    part.write_bytes(DATA[:40000])

    size = HttpClient().download(f"{base_url}/b.m4a", dest)
    assert size == len(DATA)
    assert dest.read_bytes() == DATA
    assert not part.exists()


def test_download_http_error(tmp_path, base_url):
    with pytest.raises(NetworkError):
        HttpClient().download(f"{base_url}/missing", tmp_path / "c.mp3")
