# -*- coding: utf-8 -*-
"""下载时段：只在指定时间窗口内下载（如 ``23:00-07:00``，支持跨零点）。

长时间挂 NAS 的人常有一个朴素诉求：白天别占带宽、别在家人用网时跑，
放到半夜再下。这里只做「现在允不允许下载、下一次切换是什么时候」两件
纯函数的事，线程怎么睡、界面怎么显示由调用方决定。
"""
from __future__ import annotations

import time

_DASHES = ("—", "–", "－", "~", "～", "至", "到")


def _to_minutes(text: str) -> int:
    h, _, m = str(text).strip().partition(":")
    h = int(h)
    m = int(m or 0)
    if not (0 <= h <= 23 and 0 <= m <= 59):
        raise ValueError("时间超出范围")
    return h * 60 + m


def parse_window(raw: str) -> tuple[int, int] | None:
    """解析 ``HH:MM-HH:MM``；空串或非法格式返回 None。

    起止相同不算合法（那样窗口长度是 0 或 24 小时，用户多半是填错了），
    也返回 None，由调用方决定是报错还是忽略。
    """
    text = str(raw or "").strip()
    if not text:
        return None
    text = text.replace("：", ":")
    for dash in _DASHES:
        text = text.replace(dash, "-")
    if text.count("-") != 1:
        return None
    left, right = (p.strip() for p in text.split("-", 1))
    try:
        start, end = _to_minutes(left), _to_minutes(right)
    except (ValueError, TypeError):
        return None
    if start == end:
        return None
    return start, end


def normalize_window(raw: str) -> str:
    """把用户输入规范成 ``HH:MM-HH:MM``；解析不了返回空串。"""
    span = parse_window(raw)
    if span is None:
        return ""
    a, b = span
    return f"{a // 60:02d}:{a % 60:02d}-{b // 60:02d}:{b % 60:02d}"


def window_label(raw: str) -> str:
    """给日志/界面看的时段说明：没设置时返回「不限时段」。"""
    norm = normalize_window(raw)
    return norm or "不限时段"


def window_status(raw: str, now: float | None = None) -> tuple[bool, float]:
    """返回 ``(现在是否允许下载, 下一次状态切换的时间戳)``。

    没设置窗口时恒为 ``(True, 0.0)``。跨零点的窗口（start > end，如
    23:00-07:00）在 ``>= start`` 或 ``< end`` 时都算允许。
    """
    span = parse_window(raw)
    t = time.time() if now is None else float(now)
    if span is None:
        return True, 0.0
    start, end = span
    lt = time.localtime(t)
    cur = lt.tm_hour * 60 + lt.tm_min + lt.tm_sec / 60.0
    day0 = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, 0, 0, 0, 0, 0, -1))

    def ts(day_offset: int, minutes: int) -> float:
        return day0 + day_offset * 86400 + minutes * 60

    if start < end:
        allowed = start <= cur < end
        if allowed:
            return True, ts(0, end)
        nxt = ts(0, start) if cur < start else ts(1, start)
        return False, nxt
    # 跨零点：例如 23:00-07:00
    allowed = cur >= start or cur < end
    if allowed:
        nxt = ts(0, end) if cur < end else ts(1, end)
        return True, nxt
    return False, ts(0, start)
