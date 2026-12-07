# -*- coding: utf-8 -*-
"""限速器测试：用假时钟，不真的 sleep。

这层逻辑比下载逻辑更值得测——写错了不会报错，只会安静地把账号送进风控。
"""
from __future__ import annotations

import random

import pytest

from stillstream.errors import CircuitOpenError
from stillstream.ratelimit import RateLimiter

HOUR = 3600


class FakeTime:
    def __init__(self, start: float = 10_000.0):
        self.t = start

    def clock(self) -> float:
        return self.t

    def sleep(self, seconds: float) -> None:
        self.t += max(0.0, seconds)


def make(**kw) -> tuple[RateLimiter, FakeTime]:
    ft = FakeTime()
    limiter = RateLimiter(clock=ft.clock, sleeper=ft.sleep,
                          rng=random.Random(0), **kw)
    return limiter, ft


def test_gap_is_enforced_between_requests():
    limiter, ft = make(per_hour=1000, gap=(10.0, 10.0))
    start = ft.t
    limiter.acquire()
    limiter.acquire()
    limiter.acquire()
    # 3 次请求 = 3 段抖动（第一次也等，宁可慢）
    assert ft.t - start == pytest.approx(30.0)
    assert limiter.served == 3


def test_hour_quota_blocks_and_releases():
    limiter, _ft = make(per_hour=2, gap=(0.0, 0.0))
    assert limiter.acquire() == 0.0
    assert limiter.acquire() == 0.0
    waited = limiter.acquire()               # 第 3 次必须等到窗口滑过
    assert waited >= HOUR
    assert limiter.served == 3


def test_quota_is_a_sliding_window_not_a_counter():
    limiter, ft = make(per_hour=2, gap=(0.0, 0.0))
    limiter.acquire()
    limiter.acquire()
    ft.t += HOUR / 2                          # 半小时后，名额仍未释放
    waited = limiter.acquire()
    assert waited > HOUR / 2


def test_risk_puts_everything_on_cooldown():
    limiter, _ft = make(per_hour=1000, gap=(0.0, 0.0), cooldown_min=(60.0, 60.0))
    seconds = limiter.penalize("ret=1001")
    assert seconds == pytest.approx(3600.0)
    assert limiter.in_cooldown
    waited = limiter.acquire()
    assert waited >= 3600.0
    assert not limiter.in_cooldown


def test_three_risks_in_a_row_opens_circuit():
    limiter, _ft = make(per_hour=1000, gap=(0.0, 0.0))
    limiter.penalize("1")
    limiter.penalize("2")
    with pytest.raises(CircuitOpenError):
        limiter.penalize("3")


def test_success_resets_risk_streak():
    limiter, _ft = make(per_hour=1000, gap=(0.0, 0.0))
    limiter.penalize("1")
    limiter.penalize("2")
    limiter.mark_ok()                         # 中间成功过一次，计数归零
    limiter.penalize("3")
    assert limiter.risk_streak == 1
