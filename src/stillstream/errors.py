# -*- coding: utf-8 -*-
"""类型化异常：每个异常带 retryable / category，供上层决定重试策略。

语义与 Ximalaya-Downloader-Next（AGPL-3.0）保持一致，便于两边口径对齐。
"""
from __future__ import annotations


class XmdError(Exception):
    retryable = False
    category = "generic"


class ConfigError(XmdError):
    category = "config"


class AuthError(XmdError):
    """未登录 / 会话过期 / 未授权。"""

    category = "auth"


class SignError(XmdError):
    """签名生成失败，通常可重试。"""

    retryable = True
    category = "sign"


class NetworkError(XmdError):
    """超时 / 连接重置等，可重试。"""

    retryable = True
    category = "network"


class DecodeError(XmdError):
    """播放地址解密失败。"""

    category = "decode"


class ApiError(XmdError):
    """接口层错误（限流 / 被拒 / 不存在 / 响应异常）。"""

    category = "api"

    def __init__(self, message: str, ret: int | None = None,
                 retryable: bool = False):
        super().__init__(message)
        self.ret = ret
        self.retryable = retryable


class RiskControlError(ApiError):
    """平台反滥用/限流响应。

    收到后应暂停整批请求，而不是继续逐项重试——这是 M2 限速器的主要信号。
    """

    category = "risk_control"

    def __init__(self, message: str, ret: int | None = None, msg: str = ""):
        super().__init__(message, ret=ret, retryable=True)
        # 平台原话单独留一份：`ret=1001` 本身看不出是限流、无权限还是签名
        # 对不上，多种原因处置完全不同，日志得把这句话带出来。
        self.msg = msg or ""


class CircuitOpenError(XmdError):
    """连续多次命中风控，本轮直接停手。

    不设这个闸的后果：账号被判定为机器人后，不是「暂停一小时」能恢复的，
    可能整周都拿不到付费地址。宁可一晚少下几十集。
    """

    category = "circuit_open"


class StagingError(XmdError):
    """落地文件不可用（尺寸不符 / 校验失败）。"""

    category = "staging"
