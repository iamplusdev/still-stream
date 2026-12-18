# -*- coding: utf-8 -*-
"""签名上报通道：断连重试、连接复用、错误提示。

现场报错是
`签名不可用：设备指纹上报失败: ('Connection aborted.', RemoteDisconnected(...))`
——hdaa 反作弊边缘偶发丢连接。旧实现用 `requests.post` 一次性发，
既不复用连接也不重试，一断就整轮停手，还把错误原文丢给用户。
"""
from __future__ import annotations

import base64
import json

import pytest

from stillstream import platform
from stillstream.adapters import sign_py
from stillstream.errors import SignError


class _Resp:
    """够用的响应壳：只看 status_code / text。"""

    def __init__(self, code: int, text: str = ""):
        self.status_code = code
        self.text = text


def _encrypted_reply(cadd: str = "cadd-1", sid: str = "sid-1") -> str:
    raw = json.dumps({"cadd": cadd, "sid": sid}).encode()
    return base64.b64encode(
        sign_py._aes_encrypt(raw, platform.HDAA_KEY)).decode("ascii")


class _FlakyTransport(sign_py._ReportTransport):
    """前 n 次抛断连，之后返回正常响应。"""

    def __init__(self, fails: int, **kw):
        kw.setdefault("sleeper", lambda _s: None)
        super().__init__(**kw)
        self.fails = fails
        self.calls = 0
        self.sleeps: list[float] = []
        self._sleep = self.sleeps.append

    def _post_once(self, url: str, body: bytes, headers: dict) -> str:
        self.calls += 1
        if self.calls <= self.fails:
            raise sign_py._Retry(
                "ConnectionError: ('Connection aborted.', "
                "RemoteDisconnected('Remote end closed connection without response'))")
        return _encrypted_reply()


def test_transient_disconnect_is_retried(monkeypatch):
    """断一次不该让整张专辑停手：重试后拿到 cadd&&sid。"""
    transport = _FlakyTransport(fails=2)
    signer = sign_py.PySignProvider(transport=transport)
    signer.open()

    assert signer.sign() == "cadd-1&&sid-1"
    assert transport.calls == 3
    assert transport.sleeps == [0.6, 1.8]      # 退避真的有等
    signer.close()


def test_exhausted_retries_give_actionable_message():
    """重试也不通时，错误里要写清「试了几次 / 是哪个域名 / 怎么办」。"""
    transport = _FlakyTransport(fails=99)
    signer = sign_py.PySignProvider(transport=transport)
    signer.open()

    with pytest.raises(SignError) as ei:
        signer.sign()
    msg = str(ei.value)
    assert "已试 3 次" in msg
    assert "hdaa.shuzilm.cn" in msg
    assert "curl_cffi" in msg          # 指向 TLS 指纹这条线索
    signer.close()


def test_missing_fields_error_does_not_echo_response_values(monkeypatch):
    """回归：缺 cadd/sid 时异常不能把第三方响应原文（含设备字段）拼进去。"""
    secret = "SUPER_SECRET_DEVICE_FINGERPRINT_XYZ"
    raw = json.dumps({"deviceId": secret, "token": secret}).encode()
    poisonous = base64.b64encode(
        sign_py._aes_encrypt(raw, platform.HDAA_KEY)).decode("ascii")

    class _Poison(sign_py._ReportTransport):
        def _post_once(self, url, body, headers):
            return poisonous

    signer = sign_py.PySignProvider(
        transport=_Poison(sleeper=lambda _s: None))
    signer.open()
    with pytest.raises(SignError) as ei:
        signer.sign()
    msg = str(ei.value)
    assert secret not in msg, "异常回显了第三方响应原文"
    assert "缺少 cadd/sid" in msg
    assert "deviceId" in msg          # 只留键名，够定位缺哪个字段
    signer.close()


def test_client_error_is_not_retried():
    """4xx 是端点改了或直接拒绝，重试只是白打三次。"""
    with pytest.raises(SignError) as ei:
        sign_py._ReportTransport._read(_Resp(403, "denied"))
    assert "HTTP 403" in str(ei.value)


def test_server_error_counts_as_retryable():
    with pytest.raises(sign_py._Retry):
        sign_py._ReportTransport._read(_Resp(503))


def test_session_is_reused_until_close():
    """一集一次上报：连接必须复用，否则每集重走一次 TLS 握手。"""
    transport = sign_py._ReportTransport()
    first = transport._plain_session()
    assert transport._plain_session() is first
    transport.close()
    assert transport._plain_session() is not first
    transport.close()


def test_report_headers_are_minimal():
    """别手写 Host：libcurl 会自己填，重复设置反而可能被对端当异常。"""
    sent: dict = {}

    class _Capture(sign_py._ReportTransport):
        def _post_once(self, url, body, headers):
            sent.update(headers)
            sent["__url"] = url
            return _encrypted_reply()

    signer = sign_py.PySignProvider(transport=_Capture(sleeper=lambda _s: None))
    signer.open()
    assert signer.sign() == "cadd-1&&sid-1"

    assert "Host" not in sent
    assert sent["Content-Type"] == "application/octet-stream"
    assert sent["User-Agent"].startswith("Mozilla/")
    assert "/report?v=1.2.0" in sent["__url"]
