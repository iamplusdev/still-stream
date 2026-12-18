# -*- coding: utf-8 -*-
"""纯 Python 生成 xm-sign（付费集 baseInfo 需要）。

算法（与 easy-sign / Next 版一致）：

    device_info(dict) ─JSON序列化─► URL编码 ─► zlib压缩 ─► AES-ECB加密 ─► 原始密文
        │
        ▼
    POST hdaa.shuzilm.cn/report?v=1.2.0&e=1&c=1&r=<uuid>  (application/octet-stream)
        │
        ▼
    Base64解码 ─► AES-ECB解密 ─► JSON ─► 取 cadd+sid ─► xm-sign = "cadd&&sid"

只生成一个请求签名字段；不替代登录 Cookie、内容授权或服务端风控判断。
端点与算法都可能变，失败一律抛 SignError（可重试 / 可切 Node sidecar）。

移植自 Ximalaya-Downloader-Next（AGPL-3.0）adapters/sign/py_sign.py。
"""
from __future__ import annotations

import base64
import copy
import json
import os
import re
import threading
import time
import uuid
import zlib
from importlib import resources

import requests
from Crypto.Cipher import AES
from Crypto.Util.Padding import pad, unpad

from .. import platform
from ..errors import SignError

try:                                  # 可选依赖，与 net.py 同一口径
    from curl_cffi import requests as cffi_requests
    _HAS_CFFI = True
except ImportError:                   # pragma: no cover - 取决于环境
    cffi_requests = None
    _HAS_CFFI = False

# JS encodeURIComponent 对部分保留字符的特殊处理，与 du_web_sdk 内部行为对齐
_URL_SAFE_CHARS = ")!~*'("

# 上报重试：RemoteDisconnected 这类断连基本都是瞬时的（对端边缘丢连接、
# 中间设备掐 TLS），隔几百毫秒重来一次就能过；连试 3 次都不行才是真坏了。
REPORT_ATTEMPTS = 3
_REPORT_BACKOFF = (0.6, 1.8)

_REPORT_HINT = (
    "  ── 这是第三方设备指纹端点（hdaa.shuzilm.cn），不是喜马拉雅接口。\n"
    "     1) 本机到该域名被代理 / 防火墙 / DNS 拦：换网络或设直连再试；\n"
    "     2) 对端按 TLS 指纹断连（UA 是 Chrome、握手却不是）：\n"
    "        装 `pip install \"still-stream[tls]\"`，上报也会走 curl_cffi；\n"
    "     3) 端点已改版：`stillstream doctor --sign` 可单独复现这一条。"
)


def load_default_device_info() -> dict:
    """内置兜底指纹（Chrome/Windows）。与本机不符时更容易触发风控。

    文件缺失说明安装不完整（典型：打包时漏了 data 目录的 package-data，
    容器里 `pip install .` 之后只剩 .py）。这里转成 SignError，
    让调用方按「签名不可用」处理——抛裸的 FileNotFoundError 会被当成未知
    异常，直接崩掉整个下载线程。
     """
    try:
        with resources.files("stillstream.data").joinpath(
                platform.DEFAULT_DEVICE_INFO_FILE).open("r", encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError as e:
        raise SignError(
            f"内置设备指纹缺失（{platform.DEFAULT_DEVICE_INFO_FILE}），安装不完整。"
            "源码运行请确认 src/stillstream/data 完整；容器请在 [sign] 段用"
            " device_info 指定一个存在的指纹文件，或重建镜像。") from e
    except ValueError as e:
        raise SignError(f"内置设备指纹不是合法 JSON：{e}") from e


def load_device_info(path: str | os.PathLike | None) -> dict:
    """读用户指纹；不存在则回退内置模板，并明确告警（不要静默错配）。"""
    if path:
        p = os.path.expanduser(str(path))
        if os.path.exists(p):
            try:
                with open(p, "r", encoding="utf-8") as f:
                    return json.load(f)
            except (OSError, ValueError) as e:
                print(f"[warn] 设备指纹 {p} 读取失败（{e}），回退内置模板")
        else:
            print(f"[warn] 设备指纹 {p} 不存在，回退内置模板"
                  "（Chrome/Windows，与本机不符时更易触发风控）")
    return load_default_device_info()


def _json_dumps_compact(data: dict) -> str:
    return json.dumps(data, separators=(",", ":"), ensure_ascii=False)


def _decode_uri_special(encoded: str) -> str:
    """模拟 JS decodeURIComponent：兼容 %uXXXX 与 %XX。"""
    out: list[str] = []
    i, n = 0, len(encoded)
    while i < n:
        ch = encoded[i]
        if ch == "%":
            if i + 5 <= n and encoded[i + 1] == "u":
                h = encoded[i + 2: i + 6]
                if re.match(r"^[0-9A-Fa-f]{4}$", h):
                    out.append(chr(int(h, 16)))
                    i += 6
                    continue
            if i + 2 <= n:
                h = encoded[i + 1: i + 3]
                if re.match(r"^[0-9A-Fa-f]{2}$", h):
                    out.append(chr(int(h, 16)))
                    i += 3
                    continue
        out.append(ch)
        i += 1
    return "".join(out)


def _string_to_uint8(text: str) -> bytes:
    encoded = requests.utils.quote(text, safe=_URL_SAFE_CHARS)
    decoded = _decode_uri_special(encoded)
    return bytes(ord(c) for c in decoded)


def _aes_encrypt(plaintext: bytes, key: str) -> bytes:
    return AES.new(key.encode(), AES.MODE_ECB).encrypt(pad(plaintext, 16))


def _aes_decrypt(ciphertext: bytes, key: str) -> bytes:
    return unpad(AES.new(key.encode(), AES.MODE_ECB).decrypt(ciphertext), 16)


def _process_payload(device_info: dict, key: str) -> bytes:
    json_str = _json_dumps_compact(device_info)
    return _aes_encrypt(zlib.compress(_string_to_uint8(json_str), 6), key)


def _refresh_zf5(device_info: dict) -> dict:
    """Zf5 是采集时间戳，每次上报必须刷新为当前毫秒。"""
    info = copy.deepcopy(device_info)
    info["Zf5"] = int(time.time() * 1000)
    return info


def _atbash(text: str) -> str:
    out: list[str] = []
    for ch in text:
        if "A" <= ch <= "Z":
            out.append(chr(25 - (ord(ch) - 65) + 65))
        elif "a" <= ch <= "z":
            out.append(chr(25 - (ord(ch) - 97) + 97))
        else:
            out.append(ch)
    return "".join(out)


def _encode_le3(user_agent: str) -> str:
    return base64.b64encode(_atbash(user_agent).encode("utf-8")).decode(
        "ascii").rstrip("=")


def user_agent_from_device_info(device_info: dict | None) -> str | None:
    if not isinstance(device_info, dict):
        return None
    ew1 = device_info.get("ew1")
    if not isinstance(ew1, dict):
        return None
    yv2 = str(ew1.get("yV2") or "")
    if not yv2:
        return None
    if yv2.startswith("Mozilla/"):
        return yv2
    return f"{str(ew1.get('Wg7') or 'Mozilla')}/{yv2}"


# 浏览器 collector 快照里夹带的 SDK 内部 storage / 嵌套对象。
# 原样上报会让服务端看到"采集器对象"而不是"设备报告"，更容易被钉回旧身份。
_REPORT_DROP_KEYS = frozenset({
    "_caddStorage", "_checkdetects", "_checkextensions", "_checkintacts",
    "_cidStorage", "_getmousetest", "_idstor", "_ipfStorage", "_ipflagStorage",
    "_pkgStorage", "infoCallback", "url_host",
})


def prepare_device_info_for_report(device_info: dict) -> tuple[dict, bool]:
    """清洗 UA 的 Headless 痕迹 + 丢掉内部 collector 字段。

    不改写 HW5/GJ2 等设备身份键——那些只能由浏览器侧重生。
    """
    if not isinstance(device_info, dict) or not device_info:
        return device_info, False
    info = copy.deepcopy(device_info)
    changed = False

    ew1 = info.get("ew1")
    if isinstance(ew1, dict):
        yv2 = str(ew1.get("yV2") or "")
        if "HeadlessChrome" in yv2:
            ew1["yV2"] = yv2.replace("HeadlessChrome", "Chrome")
            changed = True
        elif "Headless" in yv2:
            ew1["yV2"] = yv2.replace("Headless", "")
            changed = True
        if changed:
            ua = user_agent_from_device_info({"ew1": ew1})
            if ua:
                ew1["Le3"] = _encode_le3(ua)

    dropped = [k for k in list(info.keys())
               if k in _REPORT_DROP_KEYS or (k.startswith("_") and isinstance(info[k], dict))]
    for k in dropped:
        info.pop(k, None)
    return info, changed or bool(dropped)


def report_transport_name() -> str:
    """上报实际用的传输栈（`doctor` 里显示，便于判断 TLS 指纹这层）。"""
    if _HAS_CFFI:
        return "curl_cffi（浏览器 TLS 指纹）"
    return "requests（未装 curl_cffi，建议 pip install \"still-stream[tls]\"）"


class _Retry(Exception):
    """一次值得重试的失败：连接被掐断、超时、5xx。"""


class _ReportTransport:
    """hdaa 上报通道：连接复用 + 瞬时断连重试 + curl_cffi 优先。

    为什么不用 `requests.post(...)` 直接发：那是每次新建 Session，
    每集付费内容都要重走一次 TCP + TLS 握手。而 device_info 的 UA 是
    Chrome，握手却是 urllib3 的指纹——反作弊边缘最常见的处理就是
    直接断连，症状正是
    `RemoteDisconnected('Remote end closed connection without response')`。
    复用连接把一整张专辑的上报压到一条通道上，重试兜住偶发丢包。
    """

    def __init__(self, timeout: float = 15, attempts: int = REPORT_ATTEMPTS,
                 *, sleeper=time.sleep):
        self._timeout = timeout
        self._attempts = max(1, int(attempts))
        self._sleep = sleeper
        self._cffi = None
        self._cffi_tried = False
        self._plain = None
        self._lock = threading.RLock()

    def close(self) -> None:
        with self._lock:
            for sess in (self._cffi, self._plain):
                try:
                    if sess is not None:
                        sess.close()
                except Exception:       # noqa: BLE001 - 关连接不该报错
                    pass
            self._cffi = None
            self._cffi_tried = False
            self._plain = None

    # ---- 内部 ----
    def _cffi_session(self):
        if not _HAS_CFFI:
            return None
        with self._lock:
            if not self._cffi_tried:
                self._cffi_tried = True
                for name in ("chrome", "chrome124", "chrome120"):
                    try:
                        self._cffi = cffi_requests.Session(impersonate=name)
                        break
                    except Exception:   # noqa: BLE001 - 版本认不出这个指纹名
                        self._cffi = None
            return self._cffi

    def _plain_session(self):
        with self._lock:
            if self._plain is None:
                self._plain = requests.Session()
            return self._plain

    @staticmethod
    def _read(resp) -> str:
        code = int(getattr(resp, "status_code", 0) or 0)
        text = getattr(resp, "text", "") or ""
        if code >= 500:
            raise _Retry(f"HTTP {code}")
        if code >= 400:
            raise SignError(
                f"设备指纹上报被拒：HTTP {code}，响应 {text[:120]!r}\n{_REPORT_HINT}")
        return text

    def _post_once(self, url: str, body: bytes, headers: dict) -> str:
        sess = self._cffi_session()
        if sess is not None:
            try:
                return self._read(sess.post(url, data=body, headers=headers,
                                            timeout=self._timeout))
            except _Retry:
                raise
            except Exception as e:      # noqa: BLE001 - 换个栈再试一次
                with self._lock:
                    self._cffi = None
                    self._cffi_tried = True
                print(f"[warn] 签名上报走 curl_cffi 失败"
                      f"（{type(e).__name__}: {e}），改用 requests")
        try:
            return self._read(self._plain_session().post(
                url, data=body, headers=headers, timeout=self._timeout))
        except _Retry:
            raise
        except Exception as e:          # noqa: BLE001
            raise _Retry(f"{type(e).__name__}: {e}") from e

    def post(self, url: str, body: bytes, headers: dict) -> str:
        last = ""
        for attempt in range(1, self._attempts + 1):
            try:
                return self._post_once(url, body, headers)
            except _Retry as e:
                last = str(e)
                if attempt < self._attempts:
                    self._sleep(_REPORT_BACKOFF[
                        min(attempt - 1, len(_REPORT_BACKOFF) - 1)])
        raise SignError(
            f"设备指纹上报失败（已试 {self._attempts} 次）：{last}\n{_REPORT_HINT}")


class PySignProvider:
    """device_info → hdaa 上报 → cadd&&sid。每次 sign() 上报一次。"""

    def __init__(self, device_info_path: str | None = None,
                 key: str = platform.HDAA_KEY,
                 report_url: str = platform.HDAA_REPORT_URL,
                 http_timeout: int = 15,
                 user_agent: str | None = None,
                 transport: _ReportTransport | None = None):
        self._path = device_info_path
        self._key = key
        self._report_url = report_url
        self._timeout = http_timeout
        self._ua = user_agent
        self._transport = transport or _ReportTransport(timeout=http_timeout)
        self._device_info: dict | None = None
        self._lock = threading.RLock()

    def open(self) -> None:
        with self._lock:
            if self._device_info is None:
                info = load_device_info(self._path)
                cleaned, changed = prepare_device_info_for_report(info)
                if changed:
                    print("[warn] device_info 已整理为上报载荷"
                          "（UA 消毒 / 去掉 collector 内部字段）")
                self._device_info = cleaned

    def close(self) -> None:
        with self._lock:
            self._device_info = None
            self._transport.close()

    def sign(self) -> str:
        with self._lock:
            if self._device_info is None:
                self.open()
            cadd, sid = self._report()
            return f"{cadd}&&{sid}"

    def reload(self, device_info: dict | None = None) -> None:
        with self._lock:
            if device_info is None:
                info = load_device_info(self._path)
            else:
                info = copy.deepcopy(device_info)
            cleaned, _ = prepare_device_info_for_report(info)
            self._device_info = cleaned

    # ---- 内部 ----
    def _report_ua(self) -> str:
        if self._ua:
            return self._ua
        ua = user_agent_from_device_info(self._device_info)
        if ua and "Headless" not in ua:
            return ua
        return platform.UA

    def _report(self) -> tuple[str, str]:
        assert self._device_info is not None
        payload = _refresh_zf5(self._device_info)
        try:
            body = _process_payload(payload, self._key)
        except Exception as e:      # noqa: BLE001
            raise SignError(f"组装签名载荷失败: {e}") from e

        url = self._report_url.format(uuid=str(uuid.uuid4()))
        headers = {
            "Content-Type": "application/octet-stream",
            "User-Agent": self._report_ua(),
        }
        text = self._transport.post(url, body, headers)

        try:
            obj = json.loads(_aes_decrypt(base64.b64decode(text), self._key))
        except Exception as e:      # noqa: BLE001
            raise SignError(f"解析上报响应失败: {e}") from e

        cadd = str(obj.get("cadd") or "")
        sid = str(obj.get("sid") or "")
        if not cadd or not sid:
            # obj 是第三方响应原文（可能含设备指纹/会话字段），别拼进异常：
            # 它会沿 source_pc → worker 冒泡进日志与前端日志页。只给键名和长度，
            # 足够定位「缺哪个字段」又不把原文铺开。
            raise SignError(
                f"上报响应缺少 cadd/sid（cadd={len(cadd)} 字符, "
                f"sid={len(sid)} 字符, 顶层键={list(obj)[:8]}）")
        return cadd, sid
