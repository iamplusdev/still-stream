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


# ---- 熔断闸门：只抛异常不落冷却，等于什么都没拦 ----
def test_circuit_sets_a_long_gate_and_resets_streak():
    limiter, _ft = make(per_hour=1000, gap=(0.0, 0.0))
    limiter.penalize("1")
    limiter.penalize("2")
    with pytest.raises(CircuitOpenError):
        limiter.penalize("3")

    assert limiter.tripped
    assert limiter.trip_left == pytest.approx(240 * 60)   # 默认停 4 小时
    # 计数要归零：不归零的话闸门一放开，第一集就立刻又熔断
    assert limiter.risk_streak == 0


def test_gate_doubles_then_caps_at_a_day():
    limiter, _ft = make(per_hour=1000, gap=(0.0, 0.0))
    assert limiter.trip() == 240
    assert limiter.trip() == 480
    for _ in range(4):
        minutes = limiter.trip()
    assert minutes == 1440


def test_acquire_waits_out_the_gate():
    """兜底：调用方没看闸门直接 acquire，也不能悄悄把请求发出去。"""
    limiter, ft = make(per_hour=1000, gap=(0.0, 0.0))
    limiter.trip()
    waited = limiter.acquire()
    assert waited >= 4 * HOUR
    assert not limiter.tripped


def test_gate_survives_restart_via_restore():
    """loop 模式每轮都是新进程，闸门得从库里接回来。"""
    limiter, ft = make(per_hour=1000, gap=(0.0, 0.0))
    limiter.restore_trip(ft.t + HOUR)
    assert limiter.tripped
    assert limiter.trip_left == pytest.approx(HOUR)
    assert limiter.acquire() >= HOUR


def test_manual_reset_clears_gate_for_a_fresh_try():
    """用户换了 Cookie 点「开始」，要能立刻重试。"""
    limiter, _ft = make(per_hour=1000, gap=(0.0, 0.0))
    limiter.trip()
    limiter.reset_trip()
    assert not limiter.tripped
    assert limiter.trip_left == 0.0
    assert limiter.acquire() == 0.0


def test_stats_expose_the_gate_for_the_console():
    limiter, _ft = make(per_hour=1000, gap=(0.0, 0.0))
    limiter.trip()
    stats = limiter.stats()
    assert stats["tripped"] is True
    assert stats["trip_left_sec"] > 0
    assert stats["trip_count"] == 1


def test_window_used_counts_only_this_hour():
    """「本小时」要数窗口内的，不是数进程启动以来的。

    界面上原来读 `served`（累计值）：挂着跑两天就是一万多集，
    「本小时 4823 / 300」既不可能也不可用——条永远是满的。
    """
    limiter, ft = make(per_hour=1000, gap=(0.0, 0.0))
    for _ in range(3):
        limiter.acquire()
    assert limiter.stats()["window_used"] == 3

    # 时间往前走 40 分钟：还在窗口里
    ft.t += 2400
    assert limiter.stats()["window_used"] == 3

    # 再走 20 分钟（共 61 分钟）：三条都滑出去了，但累计值不该跟着归零
    ft.t += 1260
    stats = limiter.stats()
    assert stats["window_used"] == 0
    assert stats["served"] == 3


def test_phase_callback_reports_quota_wait_separately():
    """小时配额满和风控冷却是两件事：一个看 quota_wait_sec，一个看 cooldown_left_sec。"""
    limiter, _ft = make(per_hour=2, gap=(0.0, 0.0))
    seen = []
    limiter.on_phase = seen.append
    limiter.acquire()
    limiter.acquire()
    assert seen == ["downloading", "downloading"]
    st = limiter.stats()
    assert st["window_used"] == 2
    assert st["quota_wait_sec"] > 0              # 窗口满着，最早那笔还要多久滑出
    limiter.acquire()
    assert "quota" in seen and seen[-1] == "downloading"
    assert limiter.stats()["quota_wait_sec"] == 0.0


def test_phase_callback_reports_risk_cooldown():
    limiter, _ft = make(per_hour=100, gap=(0.0, 0.0), cooldown_min=(10.0, 10.0))
    seen = []
    limiter.on_phase = seen.append
    limiter.penalize("risk")
    assert limiter.stats()["cooldown_left_sec"] > 0
    limiter.acquire()
    assert seen == ["cooling", "downloading"]
