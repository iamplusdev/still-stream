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
except ImportError:                   # pragma: no cover - 取决于环境
    cffi_requests = None
    CurlError = ()
    CffiError = ()
    _HAS_CFFI = False


class HttpClient:
    def __init__(self, impersonate: str = "chrome146", timeout: int = 30):
        self._impersonate = impersonate if _HAS_CFFI else ""
        self._timeout = timeout
        self._session = None
        self._degraded = not _HAS_CFFI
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
            except (CurlError, CffiError) as e:     # TLS 抖动，退回 requests 再试一次
                print(f"[warn] curl_cffi 请求失败，改用 requests 兜底: {e}")
                self._session = None
        headers.setdefault("User-Agent", platform.UA)
        try:
            return requests.get(url, params=params or {}, headers=headers,
                                timeout=self._timeout, stream=stream)
        except requests.RequestException as e:
            raise NetworkError(f"请求失败: {e}") from e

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
            raise NetworkError(
                f"HTTP {status} 下载失败：{url.split('?')[0]}")

        # 服务端忽略 Range 时返回 200，此时必须从 0 重写，不能追加
        mode = "ab" if (existing and status == 206) else "wb"
        written = existing if mode == "ab" else 0
        with open(part, mode) as fh:
            for block in resp.iter_content(chunk_size=chunk):
                if not block:
                    continue
                fh.write(block)
                written += len(block)
        part.replace(dest)
        return written

    @property
    def tls_fingerprint(self) -> str:
        return "requests(默认)" if self._degraded else f"curl_cffi({self._impersonate})"
