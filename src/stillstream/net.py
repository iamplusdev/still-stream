# -*- coding: utf-8 -*-
"""HTTP 传输层：优先 curl_cffi（真实 TLS 指纹），不可用时退回 requests。

为什么要 curl_cffi：PC 通道的 play/v1/* 虽然只校验一个可伪造的 xm-sign，
但网关仍会看 TLS/JA3。requests 的默认指纹在长批量下更容易被限流。
"""
from __future__ import annotations

from typing import Any

import requests

from . import platform
from .errors import ApiError, NetworkError

try:                                  # 可选依赖
    from curl_cffi import requests as cffi_requests
    from curl_cffi.curl import CurlError
    from curl_cffi.requests.exceptions import RequestException as CffiError
    _HAS_CFFI = True
    _CFFI_ERRORS: tuple = (CurlError, CffiError)
except ImportError:                   # pragma: no cover - 取决于环境
    cffi_requests = None
    CurlError = ()
    CffiError = ()
    _HAS_CFFI = False
    _CFFI_ERRORS = ()

# 传输层能抛出来的东西。curl_cffi 的异常**不继承** requests 的异常体系，
# 所以两套都得列上；漏掉任何一个，那类网络错误就会以裸异常的形式冒到最外层，
# 上层按 `XmdError` 分流的重试/降级逻辑全部失效（见 download() 里的说明）。
TRANSPORT_ERRORS: tuple = (requests.RequestException,) + _CFFI_ERRORS

# curl 的 CURLE_OPERATION_TIMEDOUT。curl_cffi 把 timeout 实现成「低速超时」，
# 所以卡住时报的是 (28) Operation too slow 而不是常见的 read timeout。
_CURL_TIMEOUT = 28


def _is_timeout(e: BaseException) -> bool:
    code = getattr(e, "code", None)
    try:
        if code is not None and int(code) == _CURL_TIMEOUT:
            return True
    except (TypeError, ValueError):
        pass
    return type(e).__name__ in ("Timeout", "ReadTimeout", "ConnectTimeout")


def _describe(e: BaseException) -> str:
    """把 curl / requests 的原话压成一句能看懂的话。

    原文长这样：`Failed to perform, curl: (28) Operation too slow. Less than
    1 bytes/sec transferred the last 30 seconds`——用户看到只会以为程序坏了。
    """
    if _is_timeout(e):
        return "超时（对端长时间没有数据；[net] timeout 嫌短可调大）"
    text = str(e).strip()
    return (text.splitlines()[0] if text else type(e).__name__)[:160]


def _short(url: str) -> str:
    """URL 只留路径：查询串里有签名和 trackId，日志里没必要，也太长。"""
    return url.split("?", 1)[0]


def _query_keys(url: str) -> list[str]:
    """只取查询串的**参数名**。

    签名的值本身就是凭据（`auth_key=...`），不能进日志；但「有没有参数」
    「参数叫什么」正是判断 403 的关键：Tengine 说 `missing necessary arg`
    时，先要看地址里到底带没带。
    """
    qs = url.partition("?")[2]
    return [kv.split("=", 1)[0] for kv in qs.split("&") if kv]


def _download_error(url: str, resp: Any) -> NetworkError:
    """把 HTTP 4xx 的原因说清楚，而不是只留一句 `HTTP 403`。

    audiopay CDN 前面是 Tengine，鉴权失败时会把原因直接写进
    `X-TENGINE-ERROR` 响应头：

        auth failed - expired           地址过期，重取一次就好
        auth failed - missing ... arg   地址被截断 / 拼接错了
        auth failed - invalid ...       签名对不上（多半是 UA/指纹不一致）

    这四种以前在日志里都长得一样，只能靠猜。带上它，一行日志就能定位。
    """
    head = f"HTTP {resp.status_code} 下载失败：{_short(url)}"
    extra: list[str] = []
    keys = _query_keys(url)
    extra.append("参数 " + ",".join(keys[:4]) if keys else "地址不带鉴权参数")
    try:
        teng = resp.headers.get("X-TENGINE-ERROR") or ""
    except Exception:              # noqa: BLE001 - 假响应/流式响应没有 headers
        teng = ""
    if teng:
        extra.append(f"CDN: {teng}")
    return NetworkError(f"{head}（{'；'.join(extra)}）", status=resp.status_code)


class HttpClient:
    def __init__(self, impersonate: str = "chrome146", timeout: int = 30):
        self._impersonate = impersonate if _HAS_CFFI else ""
        self._timeout = timeout
        self._session = None
        self._degraded = not _HAS_CFFI or not self._impersonate
        # 实际打出去的 HTTP 次数（含音频流）。限额是按「集」算的，
        # 但一集要 2~3 个请求，所以报出真实数才能判断离风控线有多远。
        self.request_count = 0

    # ---- 内部 ----
    def _session_or_none(self):
        if not self._impersonate:
            return None
        if self._session is None:
            try:
                self._session = cffi_requests.Session(impersonate=self._impersonate)
            except Exception:                       # 版本不支持该指纹名
                try:
                    self._session = cffi_requests.Session(impersonate="chrome124")
                except Exception:
                    self._session = None
                    self._impersonate = ""
                    self._degraded = True
        return self._session

    def get(self, url: str, params: dict | None = None,
            headers: dict | None = None, *, stream: bool = False):
        headers = dict(headers or {})
        self.request_count += 1
        session = self._session_or_none()
        if session is not None:
            try:
                return session.get(url, params=params or {}, headers=headers,
                                   timeout=self._timeout, stream=stream)
            except TRANSPORT_ERRORS as e:
                if _is_timeout(e):
                    # 超时不是 TLS 指纹的问题：同一条 URL 换 requests 只会再等
                    # 一个 timeout，还多打一次请求（多烧一份配额）。直接报上去，
                    # 让降级链去换下一个地址，或者让这一集算失败继续下一集。
                    raise NetworkError(
                        f"请求超时（{self._timeout} 秒无数据）：{_short(url)}"
                    ) from e
                print(f"[warn] curl_cffi 请求失败，改用 requests 兜底: {_describe(e)}")
                self._session = None
        headers.setdefault("User-Agent", platform.UA)
        try:
            return requests.get(url, params=params or {}, headers=headers,
                                timeout=self._timeout, stream=stream)
        except requests.RequestException as e:
            raise NetworkError(f"请求失败（{_short(url)}）：{_describe(e)}") from e

    def get_json(self, url: str, params: dict | None = None,
                 headers: dict | None = None) -> dict[str, Any]:
        resp = self.get(url, params, headers)
        if resp.status_code >= 400:
            raise ApiError(
                f"HTTP {resp.status_code}：{url} —— {resp.text[:200]!r}",
                ret=resp.status_code, retryable=resp.status_code >= 500,
            )
        try:
            return resp.json()
        except ValueError as e:
            raise ApiError(
                f"响应不是 JSON：{url} —— {resp.text[:200]!r}",
                ret=None, retryable=True,
            ) from e

    def download(self, url: str, dest, headers: dict | None = None,
                 chunk: int = 256 * 1024) -> int:
        """流式下载到 dest，带 .part 断点续传；返回落地字节数。

        Range 续传在这里很实用：CDN 偶发断流时不用从 0 重来，
        从而少一次请求——对限流敏感的账号等于省配额。
        """
        from pathlib import Path

        dest = Path(dest)
        part = dest.with_name(dest.name + ".part")
        part.parent.mkdir(parents=True, exist_ok=True)

        existing = part.stat().st_size if part.exists() else 0
        req_headers = dict(headers or {})
        if existing:
            req_headers["Range"] = f"bytes={existing}-"

        resp = self.get(url, headers=req_headers, stream=True)
        status = resp.status_code
        if status == 416:                       # 已经下完
            part.replace(dest)
            return dest.stat().st_size
        if status >= 400:
            raise _download_error(url, resp)

        # 服务端忽略 Range 时返回 200，此时必须从 0 重写，不能追加
        mode = "ab" if (existing and status == 206) else "wb"
        written = existing if mode == "ab" else 0
        with open(part, mode) as fh:
            try:
                for block in resp.iter_content(chunk_size=chunk):
                    if not block:
                        continue
                    fh.write(block)
                    written += len(block)
            except TRANSPORT_ERRORS as e:
                # 断在流中间。以前这里什么都不接：curl_cffi 的 Timeout 不继承
                # requests 的异常，也不是 XmdError，于是一路穿过 `except XmdError`
                # 的降级链和逐集失败处理，冒到 worker 最外层——一次 CDN 卡 30 秒
                # 就把整轮下停，日志只有一句看不懂的 curl 原文。
                # `.part` 故意留着：下次 Range 从这里接着下，不白下已经收到的字节。
                raise NetworkError(
                    f"下载中断（已收 {written} 字节，重试会续传）：{_describe(e)}"
                ) from e
        part.replace(dest)
        return written

    @property
    def tls_fingerprint(self) -> str:
        return "requests(默认)" if self._degraded else f"curl_cffi({self._impersonate})"
