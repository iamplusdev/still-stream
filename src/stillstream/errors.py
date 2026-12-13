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

    def __init__(self, message: str, status: int | None = None,
                 partial: int = 0, no_resume: bool = False):
        super().__init__(message)
        # 只有「服务器真回了一个错误码」时才有值。
        # 上层靠它区分两类失败：401/403/410 是**这一条地址**的鉴权问题
        # （过期、签名不匹配、被 CDN 拒），同一条重试没用但下一轮重取地址
        # 可能就好了；所以不能像死链那样把重试次数烧光——烧光了这一集就被
        # 永久挡在门外，用户看到的正是「中间少了几集」。
        self.status = status
        # 已经落到 `.part` 里的字节数。0 = 连一条数据都没收到（多半是死链，
        # 该按次计数）；>0 = 断在流中间，`.part` 就是断点，下一轮 Range 能从
        # 这儿接着下。这两类在重试策略上必须分开：前者越重试越确定是坏的，
        # 后者每重试一次就离下完更近一步。
        self.partial = partial
        # 对端不认断点（带 Range 去问，回 200 从头给）。有它就别再指望「下一轮
        # 接着下」：同一个地址每轮只会重下同一个前缀，换地址才可能好。上层据此
        # 换个说法，用户也不用再问「是不是该删掉 .part 重下」——程序已经试过了。
        self.no_resume = no_resume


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
