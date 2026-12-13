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
    size, total = HttpClient().download(f"{base_url}/a.mp3", dest)
    assert size == len(DATA)
    assert total == len(DATA), "服务端的 Content-Length 要一起报上来"
    assert dest.read_bytes() == DATA
    assert not (tmp_path / "a.mp3.part").exists()


def test_download_resumes_from_part(tmp_path, base_url):
    """已有 .part 时走 Range 续传，只补缺的部分。"""
    dest = tmp_path / "b.m4a"
    part = tmp_path / "b.m4a.part"
    part.write_bytes(DATA[:40000])

    size, total = HttpClient().download(f"{base_url}/b.m4a", dest)
    assert size == len(DATA)
    # 206 的 Content-Length 只是这一段，总数要从 Content-Range 里读
    assert total == len(DATA)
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
    """断在流中间要报成人话，并把断点留在 .part 里。"""
    from stillstream import net

    monkeypatch.setattr(net, "TRANSPORT_ERRORS", (_CurlTimeout,))
    monkeypatch.setattr(net, "_RESUME_BACKOFF", 0)
    monkeypatch.setattr(net.HttpClient, "get",
                        lambda self, *a, **k: _BrokenStream())

    dest = tmp_path / "d.m4a"
    with pytest.raises(NetworkError) as ei:
        net.HttpClient().download("http://example.invalid/x.m4a", dest)

    msg = str(ei.value)
    assert "已收 2.0 KB" in msg and "断点已留" in msg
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


# ---- 两套超时：取地址用少的，音频流用多的 ----
def test_api_requests_use_short_timeout():
    """JSON 接口 12 秒，音频流 30 秒——同一个 `[net] timeout` 不该两边共用。

    接口正常 TTFB 不到 1 秒；用 30 秒等它，只会让「通道断了」晚 25 倍被发现
    （2026-12：连续 6 集各白等 30 秒，日志里只有六行一模一样的超时）。
    而音频流是低速超时（N 秒不足 1 字节/秒），30 秒才不会误杀慢慢传的大文件。
    """
    from stillstream import net

    seen: list = []

    class _Resp:
        status_code = 200

        def json(self):
            return {"ok": True}

    class _Session:
        def get(self, url, params=None, headers=None, timeout=None, stream=False):
            seen.append(timeout)
            return _Resp()

    http = net.HttpClient(timeout=30)
    http._impersonate = "chrome146"
    http._session = _Session()

    http.get_json("http://x/api")
    http.get("http://x/a.mp3", stream=True)

    assert seen == [12, 30]
    assert http.api_timeout == 12


def test_api_timeout_message_says_which_timeout(monkeypatch):
    """日志里「12 秒无数据」= 取地址，「30 秒无数据」= 音频流，一眼分得开。"""
    from stillstream import net

    class _Slow(Exception):
        code = 28                     # CURLE_OPERATION_TIMEDOUT

    class _DeadSession:
        def get(self, *a, **k):
            raise _Slow("Operation too slow")

    monkeypatch.setattr(net, "TRANSPORT_ERRORS", (_Slow,))

    http = net.HttpClient(timeout=30)
    http._impersonate = "chrome146"
    http._session = _DeadSession()

    with pytest.raises(NetworkError) as ei:
        http.get_json("http://x/api?sign=abc")
    assert "12 秒无数据" in str(ei.value)
    assert "sign=abc" not in str(ei.value), "日志别把签名串出来"


def test_api_timeout_config_and_auto_clamp(tmp_path):
    """`api_timeout = 0` 是自动，且绝不超过音频流那档。"""
    from stillstream import net
    from stillstream.config import load_config

    cfg_file = tmp_path / "config.toml"
    cfg_file.write_text("[net]\ntimeout = 30\napi_timeout = 5\n", encoding="utf-8")
    cfg = load_config(str(cfg_file))
    assert cfg.api_timeout == 5
    http = net.HttpClient(cfg.impersonate, cfg.timeout, cfg.api_timeout)
    assert http.api_timeout == 5

    cfg_file.write_text("[net]\ntimeout = 8\n", encoding="utf-8")
    cfg = load_config(str(cfg_file))
    assert cfg.api_timeout == 0, "没写就是 0（自动）"
    http = net.HttpClient(cfg.impersonate, cfg.timeout, cfg.api_timeout)
    assert http.api_timeout == 8, "用户把 timeout 调到 8 秒时，接口不该等得更久"


class _ShortResp:
    """对端说了 5000 字节，只发 300 就「正常」收工——不抛异常的那种残缺。"""

    status_code = 200
    headers = {"Content-Length": "5000"}

    def iter_content(self, chunk_size=None):
        yield b"z" * 300


def test_short_body_is_incomplete_not_success(tmp_path, monkeypatch):
    """服务端说了多大就必须收到多大，少一个字节都是残缺。

    以前根本不看 Content-Length：对端正常收工（没抛异常）时，300 字节会被
    当成「下完了」直接入库——残缺文件混进媒体库最难查。现在不但要拦住，
    还要先试着续传（这个假服务端永远回 200，等于「不认断点」：续一次整份
    重下仍只给 300，就到此为止）。
    """
    from stillstream import net

    monkeypatch.setattr(net, "_RESUME_BACKOFF", 0)
    monkeypatch.setattr(net.HttpClient, "get",
                        lambda self, *a, **k: _ShortResp())

    dest = tmp_path / "e.m4a"
    with pytest.raises(NetworkError) as ei:
        net.HttpClient().download("http://example.invalid/e.m4a", dest)

    msg = str(ei.value)
    assert "下载中断" in msg and "已收 300 B / 4.9 KB" in msg
    assert "断点已留" in msg
    assert (tmp_path / "e.m4a.part").stat().st_size == 300
    assert not dest.exists()


# ---- 连接被按体积掐断（2026-12 实测：正好 8 MiB） ----

class _IncompleteRead(Exception):
    """requests 在 CDN 提前关连接时抛的那一类。"""


def _capped_get(total: int, cap: int, honor_range: bool = True):
    """每次连接最多给 cap 字节就断；honor_range=False 模拟对端不认 Range。"""

    calls: list[int] = []

    class _Resp:
        def __init__(self, status, headers, left):
            self.status_code = status
            self.headers = headers
            self._left = left

        def iter_content(self, chunk_size=None):
            take = min(cap, self._left)      # 这条连接只给 cap 字节
            sent = 0
            while sent < take:
                n = min(256 * 1024, take - sent)
                yield b"z" * n
                sent += n
            raise _IncompleteRead("Connection broken: IncompleteRead("
                                  f"0 bytes read, {self._left - sent} more expected)")

    def _get(self, url, params=None, headers=None, *, stream=False,
             timeout=None):
        rng = str((headers or {}).get("Range") or "")
        start = int(rng.split("=")[1].rstrip("-")) if (honor_range and rng) else 0
        left = total - start
        hdrs = {"Content-Length": str(left)}
        if start:
            hdrs["Content-Range"] = f"bytes {start}-{total - 1}/{total}"
        calls.append(start)
        return _Resp(206 if start else 200, hdrs, left)

    return _get, calls


def test_capped_connection_resumes_within_the_same_attempt(tmp_path, monkeypatch):
    """每条连接只给 8 MiB 时，一轮之内用 Range 补连接把剩下的拿完。

    这就是「重试也下不下来」的真身：8388608 处断流、文件 10.03 MiB，
    而客户端通道每轮只发一条地址、没有第二个档位可换。以前这一轮直接记
    失败并扣次数，三轮后撞满 MAX_TRIES 被永久跳过——明明再要一条连接就行。
    """
    from stillstream import net

    total = 8 * 1024 * 1024 + 2127750          # 10.03 MB，断口正好 8 MiB
    get, calls = _capped_get(total, cap=8 * 1024 * 1024)
    monkeypatch.setattr(net, "TRANSPORT_ERRORS", (_IncompleteRead,))
    monkeypatch.setattr(net, "_RESUME_BACKOFF", 0)
    monkeypatch.setattr(net.HttpClient, "get", get)

    dest = tmp_path / "a.m4a"
    size, declared = net.HttpClient().download("http://x/a.m4a", dest)

    assert (size, declared) == (total, total)
    assert dest.stat().st_size == total
    assert not (tmp_path / "a.m4a.part").exists()
    assert calls == [0, 8 * 1024 * 1024], "第二条连接必须从断点开始，不是从 0 重来"


def test_endpoint_ignoring_range_gives_up_instead_of_looping(tmp_path, monkeypatch):
    """对端不认 Range（永远 200 从头给）：收手 + 清断点整份重下一次，之后不再空转。

    这条护栏是给「续传」这个新循环兜底的——没有它，一个不认断点的地址
    会被反复从 0 重下，每一轮都白烧流量和配额。
    """
    from stillstream import net

    total = 8 * 1024 * 1024 + 2127750
    get, calls = _capped_get(total, cap=8 * 1024 * 1024, honor_range=False)
    monkeypatch.setattr(net, "TRANSPORT_ERRORS", (_IncompleteRead,))
    monkeypatch.setattr(net, "_RESUME_BACKOFF", 0)

    ranges: list[str] = []

    def recording(url, params=None, headers=None, *, stream=False,
                  timeout=None):
        ranges.append(str((headers or {}).get("Range") or ""))
        return get(url, params, headers, stream=stream, timeout=timeout)

    monkeypatch.setattr(net.HttpClient, "get", recording)

    dest = tmp_path / "b.m4a"
    with pytest.raises(NetworkError) as ei:
        net.HttpClient().download("http://x/b.m4a", dest)

    msg = str(ei.value)
    # 两条连接：整份 8 MiB → 带 Range 去问一句。对端回的是 200（不认断点），
    # 那一趟就是「整份重下」，读完还是 8 MiB 就到头——不会再来第三、第四趟，
    # 每趟白读 8 MiB 正是以前「重试多次也下不下来」的流量浪费。
    assert ranges == ["", "bytes=8388608-"], "带 Range 只问一次，问完就下结论"
    assert len(calls) == 2, "对端不认断点时，整份重下只给一次机会"
    assert "不认断点" in msg and "整份重下" in msg
    assert ei.value.no_resume is True
    # 断点仍留着：换一条地址（下一轮）它还是有用的续传点
    assert (tmp_path / "b.m4a.part").stat().st_size == 8 * 1024 * 1024
    assert not dest.exists()


def test_clean_restart_wins_when_the_cap_was_transient(tmp_path, monkeypatch):
    """整份重下不是白做：掐断只发生在第一条连接上时，那一趟能一次拿完。

    这就是用户问的「删掉 .part 重新下载」——程序在同一个地址上已经自己试过了，
    成功就直接入库，不用人手去删文件。
    """
    from stillstream import net

    total = 8 * 1024 * 1024 + 2127750
    get, calls = _capped_get(total, cap=8 * 1024 * 1024, honor_range=False)
    calls_seen = {"n": 0}

    def flaky(url, params=None, headers=None, *, stream=False, timeout=None):
        # 第一条连接照旧掐断；之后（带 Range 问出的那个 200）不再掐
        calls_seen["n"] += 1
        if calls_seen["n"] == 1:
            return get(url, params, headers, stream=stream, timeout=timeout)
        return _capped_get(total, cap=total, honor_range=False)[0](
            url, params, headers, stream=stream, timeout=timeout)

    monkeypatch.setattr(net, "TRANSPORT_ERRORS", (_IncompleteRead,))
    monkeypatch.setattr(net, "_RESUME_BACKOFF", 0)
    monkeypatch.setattr(net.HttpClient, "get", flaky)

    dest = tmp_path / "c.m4a"
    size, declared = net.HttpClient().download("http://x/c.m4a", dest)

    assert (size, declared) == (total, total)
    assert dest.stat().st_size == total
    assert not (tmp_path / "c.m4a.part").exists()



# ---- 代理：静默生效，而且是「8 MB 就断」的头号嫌疑 ----

def test_env_proxies_reads_upper_and_lower(monkeypatch):
    """大小写两种写法都算——代理是 trust_env 静默生效的，配置里看不见。"""
    from stillstream import net

    for name in ("http_proxy", "https_proxy", "all_proxy",
                 "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"):
        monkeypatch.delenv(name, raising=False)
    assert net.env_proxies() == {}

    monkeypatch.setenv("HTTPS_PROXY", "http://10.0.0.2:3128")
    monkeypatch.setenv("http_proxy", "http://10.0.0.1:8080")
    got = net.env_proxies()
    assert got == {"https_proxy": "http://10.0.0.2:3128",
                   "http_proxy": "http://10.0.0.1:8080"}


def test_no_resume_error_names_the_proxy_when_one_is_set(monkeypatch):
    """「对端不认断点」时把代理点出来：先怀疑它，别去服务端瞎找。"""
    from stillstream import net

    for name in ("http_proxy", "https_proxy", "all_proxy",
                 "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"):
        monkeypatch.delenv(name, raising=False)
    msg = net._incomplete("http://x/a", 8 * 1024 * 1024, 10 * 1024 * 1024,
                          None, 1, True)
    assert "不认断点" in msg and "proxy" not in msg

    monkeypatch.setenv("https_proxy", "http://127.0.0.1:7890")
    msg = net._incomplete("http://x/a", 8 * 1024 * 1024, 10 * 1024 * 1024,
                          None, 1, True)
    assert "https_proxy=http://127.0.0.1:7890" in msg
    assert "Range" in msg
