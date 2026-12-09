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


# ---- 传输层异常必须变成 NetworkError（而不是裸 curl 异常） ----
#
# curl_cffi 把 timeout 实现成「低速超时」，卡住时抛的是
# `Failed to perform, curl: (28) Operation too slow. Less than 1 bytes/sec
# transferred the last 30 seconds`。这类异常既不是 requests 的、也不是
# XmdError，所以以前会一路穿过降级链和逐集失败处理，冒到 worker 最外层：
# 一次 CDN 卡 30 秒 = 整轮下停，日志只有一句看不懂的 curl 原文。
class _CurlTimeout(Exception):
    code = 28

    def __str__(self):
        return ("Failed to perform, curl: (28) Operation too slow. Less than "
                "1 bytes/sec transferred the last 30 seconds")


class _BrokenStream:
    """前两块能读，第三块断——模拟 CDN 传到一半停住。"""

    status_code = 200

    def __init__(self):
        self._blocks = [b"x" * 1000, b"y" * 1000]

    def iter_content(self, chunk_size=None):
        for b in self._blocks:
            yield b
        raise _CurlTimeout


def test_download_midstream_timeout_becomes_network_error(tmp_path, monkeypatch):
    from stillstream import net

    monkeypatch.setattr(net, "TRANSPORT_ERRORS", (_CurlTimeout,))
    monkeypatch.setattr(net.HttpClient, "get",
                        lambda self, *a, **k: _BrokenStream())

    dest = tmp_path / "d.m4a"
    with pytest.raises(NetworkError) as ei:
        net.HttpClient().download("http://example.invalid/x.m4a", dest)

    msg = str(ei.value)
    assert "已收 2000 字节" in msg and "续传" in msg
    assert "Operation too slow" not in msg, "curl 原文不该直接丢给用户"

    # 已收到的字节必须留在 .part 里，下次 Range 接着下
    assert (tmp_path / "d.m4a.part").stat().st_size == 2000
    assert not dest.exists(), "没下完的不能落地成正式文件"


def test_get_timeout_does_not_retry_with_requests(tmp_path, monkeypatch):
    """超时不退到 requests 再试一次：同一条 URL 只会再等一个 timeout。"""
    from stillstream import net

    class _BoomSession:
        def get(self, *a, **k):
            raise _CurlTimeout

    def _no_requests(*a, **k):
        raise AssertionError("超时不该再用 requests 重打一次")

    monkeypatch.setattr(net, "TRANSPORT_ERRORS", (_CurlTimeout,))
    monkeypatch.setattr(net.requests, "get", _no_requests)

    http = net.HttpClient(timeout=30)
    http._impersonate = "chrome146"
    http._session = _BoomSession()

    with pytest.raises(NetworkError) as ei:
        http.get("http://example.invalid/api?sign=abc&trackId=1")
    assert "超时" in str(ei.value)
    assert "sign=abc" not in str(ei.value), "日志别把签名串出来"


def test_non_timeout_curl_error_still_falls_back(tmp_path, monkeypatch):
    """连接重置这类才该换 requests 兜底——超时换了也没用。"""
    from stillstream import net

    class _Reset(Exception):
        code = 56

    calls = []

    class _Dead:
        def get(self, *a, **k):
            raise _Reset("Connection reset by peer")

    class _Resp:
        status_code = 200

        def json(self):
            return {"ok": True}

    monkeypatch.setattr(net, "TRANSPORT_ERRORS", (_Reset,))
    monkeypatch.setattr(net.requests, "get",
                        lambda *a, **k: calls.append(1) or _Resp())

    http = net.HttpClient()
    http._impersonate = "chrome146"
    http._session = _Dead()

    assert http.get_json("http://example.invalid/api") == {"ok": True}
    assert calls == [1], "非超时的 curl 失败应该退回 requests 再试一次"


# ---- 4xx 要说清原因（Tengine 的 X-TENGINE-ERROR 直接给结论） ----
class _Fail400:
    def __init__(self, status=403, tengine=None):
        self.status_code = status
        self.headers = {"X-TENGINE-ERROR": tengine} if tengine else {}


def test_download_error_carries_tengine_reason():
    from stillstream import net

    err = net._download_error(
        "https://audiopaydl.ali.xmcdn.com/x/a.m4a?auth_key=SECRET&expires=1",
        _Fail400(403, "auth failed - expired"))

    msg = str(err)
    assert err.status == 403
    assert "auth_key,expires" in msg, "参数名要留下，才知道地址带没带鉴权"
    assert "SECRET" not in msg, "参数值就是凭据，不能进日志"
    assert "auth failed - expired" in msg, "CDN 的结论比 HTTP 码有用得多"


def test_download_error_without_query_says_so():
    from stillstream import net

    err = net._download_error("https://x/y.m4a", _Fail400(403))
    assert "地址不带鉴权参数" in str(err)


# ---- 4xx 要说清原因（Tengine 的 X-TENGINE-ERROR 直接给结论） ----
class _Fail400:
    def __init__(self, status=403, tengine=None):
        self.status_code = status
        self.headers = {"X-TENGINE-ERROR": tengine} if tengine else {}


def test_download_error_carries_tengine_reason():
    from stillstream import net

    err = net._download_error(
        "https://audiopaydl.ali.xmcdn.com/x/a.m4a?auth_key=SECRET&expires=1",
        _Fail400(403, "auth failed - expired"))

    msg = str(err)
    assert err.status == 403
    assert "auth_key,expires" in msg, "参数名要留下，才知道地址带没带鉴权"
    assert "SECRET" not in msg, "参数值就是凭据，不能进日志"
    assert "auth failed - expired" in msg, "CDN 的结论比 HTTP 码有用得多"


def test_download_error_without_query_says_so():
    from stillstream import net

    err = net._download_error("https://x/y.m4a", _Fail400(403))
    assert "地址不带鉴权参数" in str(err)


# ---- 关掉 TLS 指纹的开关（诊断 403 用） ----
def test_impersonate_off_falls_back_to_requests(tmp_path):
    """`[net] impersonate = ""` 要真的关掉 curl_cffi。

    以前这行是 `str(net.get("impersonate") or cfg.impersonate)`：写空串等于
    没写，开关是坏的。而 403 到底是地址问题还是指纹/HTTP2 问题，全靠它来切。
    """
    from stillstream.config import load_config

    cfg_file = tmp_path / "config.toml"
    cfg_file.write_text('[net]\nimpersonate = "off"\n', encoding="utf-8")
    assert load_config(str(cfg_file)).impersonate == ""

    cfg_file.write_text('[net]\nimpersonate = "chrome124"\n', encoding="utf-8")
    assert load_config(str(cfg_file)).impersonate == "chrome124"

    cfg_file.write_text("[net]\ntimeout = 45\n", encoding="utf-8")
    assert load_config(str(cfg_file)).impersonate == "chrome146", "没写就保持默认"


# ---- 关掉 TLS 指纹的开关（诊断 403 用） ----
def test_impersonate_off_falls_back_to_requests(tmp_path):
    """`[net] impersonate = ""` 要真的关掉 curl_cffi。

    以前这行是 `str(net.get("impersonate") or cfg.impersonate)`：写空串等于
    没写，开关是坏的。而 403 到底是地址问题还是指纹/HTTP2 问题，全靠它来切。
    """
    from stillstream.config import load_config

    cfg_file = tmp_path / "config.toml"
    cfg_file.write_text('[net]\nimpersonate = "off"\n', encoding="utf-8")
    assert load_config(str(cfg_file)).impersonate == ""

    cfg_file.write_text('[net]\nimpersonate = "chrome124"\n', encoding="utf-8")
    assert load_config(str(cfg_file)).impersonate == "chrome124"

    cfg_file.write_text("[net]\ntimeout = 45\n", encoding="utf-8")
    assert load_config(str(cfg_file)).impersonate == "chrome146", "没写就保持默认"
