# -*- coding: utf-8 -*-
"""专辑循环测试：用假音源 + 假 HTTP，不碰网络。

覆盖：正常落地、重启不重复下、尺寸异常丢弃、无权限不重试，以及网络
失败熔断的两条分支（取地址超时 / 取地址成功但下载断流）。
"""
from __future__ import annotations

from pathlib import Path

import pytest

from stillstream import pipeline, runner
from stillstream.config import Config
from stillstream.domain.models import (Album, AlbumMeta, AlbumTrack, PlayUrl,
                                       Track)
from stillstream.errors import AuthError, RiskControlError
from stillstream.ratelimit import RateLimiter
from stillstream.store import Store

SIZE = 100


class FakeHttp:
    """写固定字节数的假下载器。

    `served` 模拟服务端 Content-Length：默认跟写出去的一样（文件完整）；
    传 0 就是分块传输、判不出总长（这时才轮到接口报的 fileSize 说话）。
    """

    def __init__(self, *, write_size: int = SIZE, fail_urls: tuple = (),
                 served: int | None = None):
        self.write_size = write_size
        self.fail_urls = fail_urls
        self.served = write_size if served is None else served
        self.calls: list[str] = []

    def download(self, url, dest, headers=None):
        self.calls.append(url)
        if url in self.fail_urls:
            from stillstream.errors import NetworkError
            raise NetworkError("模拟断流")
        dest = Path(dest)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(b"\0" * self.write_size)
        return self.write_size, self.served


class FakeSource:
    def __init__(self, album: Album, tracks: dict, *, error=None):
        self._album = album
        self._tracks = tracks
        self._error = error

    def album(self, _album_id):
        return self._album

    def track(self, track_id, quality=None):
        if self._error:
            raise self._error
        return self._tracks[track_id]


def _album(n: int = 2) -> Album:
    tracks = [AlbumTrack(track_id=f"t{i}", title=f"第{i}集 科学边界", index=i)
              for i in range(1, n + 1)]
    return Album(album_id="a1", title="三体", total=n, tracks=tracks)


def _track(tid: str) -> Track:
    return Track(track_id=tid, title=f"第{tid[-1]}集 科学边界", play_urls=[
        PlayUrl("M4A_128", f"http://x/{tid}.m4a", SIZE),
        PlayUrl("128KMP3", f"http://x/{tid}.mp3", SIZE),
    ])


@pytest.fixture(autouse=True)
def _meta(monkeypatch):
    monkeypatch.setattr(
        runner, "fetch_album_meta",
        lambda http, aid: AlbumMeta(album_id=aid, title="三体",
                                    author="刘慈欣", narrator="紫襟"))


def _limiter() -> RateLimiter:
    return RateLimiter(per_hour=100_000, gap=(0.0, 0.0), sleeper=lambda _s: None)


def _run(tmp_path, source, http, *, max_tracks=None, dry_run=False, logs=None,
         notify=None, limiter=None):
    store = Store(tmp_path / "t.db")
    logs = logs if logs is not None else []
    cfg = Config(data_dir=tmp_path / "data")
    report = runner.run_album(
        cfg, "a1", source=source, store=store, limiter=limiter or _limiter(),
        http=http,
        staging=tmp_path / "staging", max_tracks=max_tracks,
        dry_run=dry_run, notify=notify, log=logs.append)
    return report, store, logs


def test_downloads_into_ting_layout(tmp_path):
    src = FakeSource(_album(2), {"t1": _track("t1"), "t2": _track("t2")})
    http = FakeHttp()
    report, store, _logs = _run(tmp_path, src, http)

    assert report.done == 2 and report.failed == 0
    folder = tmp_path / "staging" / "三体 - 刘慈欣 ／ 紫襟"
    assert (folder / "001 第1集 科学边界.m4a").exists()
    assert (folder / "002 第2集 科学边界.m4a").exists()

    done = [t for t in store.all_tracks("a1") if t.state == "done"]
    assert len(done) == 2
    assert done[0].qtype == "M4A_128" and done[0].bitrate == 128
    store.close()


def test_rerun_does_not_redownload(tmp_path):
    src = FakeSource(_album(2), {"t1": _track("t1"), "t2": _track("t2")})
    http = FakeHttp()
    _r1, store, _ = _run(tmp_path, src, http)
    store.close()

    calls_before = len(http.calls)
    report2, store2, _ = _run(tmp_path, src, http)
    # 全部已 done → 不该再发请求
    assert report2.planned == 0
    assert len(http.calls) == calls_before
    store2.close()


def test_existing_file_is_skipped_without_requery(tmp_path):
    folder = tmp_path / "staging" / "三体 - 刘慈欣 ／ 紫襟"
    folder.mkdir(parents=True)
    (folder / "001 第1集 科学边界.m4a").write_bytes(b"\0" * SIZE)

    src = FakeSource(_album(1), {"t1": _track("t1")})
    http = FakeHttp()
    report, store, _ = _run(tmp_path, src, http)

    assert report.skipped == 1
    assert http.calls == []
    assert store.counts("a1")["done"] == 1
    store.close()


def test_size_mismatch_discards_file_and_tries_next(tmp_path):
    """接口说 100 字节，实际只来 30，而且服务端没给总长 —— 丢掉，不能进库。

    「文件是残缺的」和「接口报错了尺寸」必须分开判：前者要丢，后者要留。
    这里模拟前者（分块传输，没有 Content-Length 可核对）。
    """
    src = FakeSource(_album(1), {"t1": _track("t1")})
    http = FakeHttp(write_size=30, served=0)
    report, store, logs = _run(tmp_path, src, http)

    assert report.failed == 1 and report.done == 0
    folder = tmp_path / "staging" / "三体 - 刘慈欣 ／ 紫襟"
    assert not list(folder.glob("*.m4a"))
    assert store.counts("a1")["failed"] == 1
    assert any("尺寸异常" in line for line in logs)
    store.close()


def test_complete_file_is_kept_when_api_size_is_wrong(tmp_path):
    """服务端长度对得上、接口报的却是别人的尺寸 —— 留下，别把好文件反复丢掉。

    2026-12 实测：客户端通道申请 256k，账号实际只给 192k，downloadAacSize
    仍是 256k 的（每集都差 25%）。以前一律丢弃，每轮重试都是同一个偏差，
    三轮撞满 MAX_TRIES 就永久跳过——「重试后无法下载」。
    """
    src = FakeSource(_album(1), {"t1": _track("t1")})
    http = FakeHttp(write_size=75, served=75)     # 接口报 100，服务端说 75
    report, store, logs = _run(tmp_path, src, http)

    assert report.done == 1 and report.failed == 0
    assert store.all_tracks("a1")[0].file_size == 75
    assert any("文件完整" in line and "-25%" in line for line in logs)
    store.close()


def test_size_mismatch_does_not_burn_retries(tmp_path):
    """尺寸不符不是这一集下不下来：地址每轮都一样，烧次数等于永久跳过。"""
    src = FakeSource(_album(1), {"t1": _track("t1")})
    http = FakeHttp(write_size=30, served=0)
    _run(tmp_path, src, http)

    store = Store(tmp_path / "t.db")
    try:
        row = store.all_tracks("a1")[0]
        assert row.tries == 0
        assert "尺寸" in (row.note or "")
    finally:
        store.close()


def test_fallback_to_next_url_on_network_error(tmp_path):
    src = FakeSource(_album(1), {"t1": _track("t1")})
    http = FakeHttp(fail_urls=("http://x/t1.m4a",))
    report, store, _ = _run(tmp_path, src, http)

    assert report.done == 1
    assert store.all_tracks("a1")[0].qtype == "128KMP3"
    assert (tmp_path / "staging" / "三体 - 刘慈欣 ／ 紫襟"
            / "001 第1集 科学边界.mp3").exists()
    store.close()


def test_all_urls_timeout_fails_one_track_and_round_goes_on(tmp_path):
    """一集所有档位都超时，只该让这一集失败，不该把整轮下停。

    `net.download` 以前让 curl_cffi 的 Timeout 以裸异常穿过去，于是它既没被
    降级链（`except XmdError`）接住，也没被「记一次失败继续下一集」接住，
    一路冒到 worker 最外层——用户看到的就是一句看不懂的 curl 原文，加
    「本轮异常」，整轮从头再来。
    """
    src = FakeSource(_album(2), {"t1": _track("t1"), "t2": _track("t2")})
    http = FakeHttp(fail_urls=("http://x/t1.m4a", "http://x/t1.mp3"))
    report, store, logs = _run(tmp_path, src, http)

    assert report.failed == 1 and report.done == 1, "第 2 集必须照下"
    assert any("全部档位失败" in line for line in logs)
    assert store.counts("a1")["failed"] == 1
    store.close()


def test_forbidden_is_not_retried(tmp_path):
    src = FakeSource(_album(1), {}, error=AuthError("付费未购"))
    report, store, _ = _run(tmp_path, src, FakeHttp())

    assert report.forbidden == 1 and report.failed == 0
    assert store.counts("a1")["forbidden"] == 1
    # forbidden 不再出现在待下队列里
    assert store.pending("a1") == []
    store.close()


def test_risk_control_counts_as_failed(tmp_path):
    src = FakeSource(_album(1), {}, error=RiskControlError("ret=1001", ret=1001))
    report, store, _ = _run(tmp_path, src, FakeHttp())

    assert report.failed == 1
    assert store.counts("a1")["failed"] == 1
    store.close()


def test_risk_log_carries_ret_and_platform_message(tmp_path):
    """风控那一行必须带 ret 和平台原话。

    `ret=1001` 可能是限流、可能是账号没这张专辑的权限、也可能是签名对不上，
    三种原因的处置完全不同（等 / 换账号 / 修签名），日志糊成「风控」就没法查。
    """
    src = FakeSource(_album(1), {}, error=RiskControlError(
        "触发风控（ret=1001 msg=系统繁忙）。", ret=1001, msg="系统繁忙，请稍后再试"))
    _report, store, logs = _run(tmp_path, src, FakeHttp())

    line = next(line for line in logs if "风控" in line)
    assert "ret=1001" in line
    assert "系统繁忙" in line
    # 没有说话内容时不留空括号
    assert runner._risk_tag(RiskControlError("风控")) == ""
    store.close()


def test_risk_does_not_burn_track_retries(tmp_path):
    """风控是账号级的全局条件，不该烧掉这一集自己的 3 次机会。

    早先这里 bump_tries=True，连撞几次后这些集就被「累计失败 3 次，跳过」
    永久挡在门外——可它们一次都没真正下过。
    """
    src = FakeSource(_album(1), {}, error=RiskControlError("ret=1001", ret=1001))
    report, store, _ = _run(tmp_path, src, FakeHttp())

    row = store.all_tracks("a1")[0]
    assert row.state == "failed"
    assert row.tries == 0            # 旧行为会是 1
    assert "风控" in (row.note or "")
    store.close()


def test_risk_pushes_first_hit_and_trip_only(tmp_path):
    """一张专辑里连撞多次只推两条：第一条风控 + 拉闸那条。"""
    notify = _recorder()
    src = FakeSource(_album(3), {}, error=RiskControlError("ret=1001", ret=1001))
    report, store, _ = _run(tmp_path, src, FakeHttp(), notify=notify)

    risks = [c for c in notify.calls if c[0] == "risk"]
    assert len(risks) == 2
    assert "命中风控" in risks[0][1]
    assert "已停手" in risks[1][1]
    assert "之后才可重试" in risks[1][2]
    assert report.tripped and report.stopped
    store.close()


def test_trip_leaves_job_queued_not_failed(tmp_path):
    """拉闸不是这张专辑的失败：留在队列里，闸门到期后接着下。"""
    src = FakeSource(_album(3), {}, error=RiskControlError("ret=1001", ret=1001))
    report, store, _ = _run(tmp_path, src, FakeHttp())

    outcome = runner.resolve_outcome(store, "a1", report)
    assert outcome.state == "pending"
    store.close()


def test_trip_does_not_push_album_failed_too(tmp_path):
    """拉闸那条风控推送已经说清了，别再补一条「有 N 集失败」。"""
    notify = _recorder()
    store = Store(tmp_path / "t.db")
    store.add_job("a1", title="三体")
    src = FakeSource(_album(3), {}, error=RiskControlError("ret=1001", ret=1001))
    report = runner.run_album(
        Config(data_dir=tmp_path / "data"), "a1", source=src, store=store,
        limiter=_limiter(), http=FakeHttp(), staging=tmp_path / "staging",
        notify=notify, log=lambda _m: None)

    pipeline.finish_job(store, "a1", report, notify=notify)
    assert [c[0] for c in notify.calls].count("album_failed") == 0
    store.close()


def test_dry_run_touches_nothing(tmp_path):
    src = FakeSource(_album(2), {"t1": _track("t1"), "t2": _track("t2")})
    http = FakeHttp()
    report, store, logs = _run(tmp_path, src, http, dry_run=True)

    assert http.calls == []
    assert not (tmp_path / "staging").exists()
    assert report.planned == 2
    assert any("dry-run" in line for line in logs)
    store.close()


def test_limit_caps_this_run_but_keeps_rest_pending(tmp_path):
    src = FakeSource(_album(3), {"t1": _track("t1"), "t2": _track("t2"),
                                 "t3": _track("t3")})
    report, store, _ = _run(tmp_path, src, FakeHttp(), max_tracks=1)

    assert report.done == 1
    assert store.counts("a1")["pending"] == 2
    store.close()


def test_track_with_too_many_tries_is_left_alone(tmp_path):
    """失败 3 次的章节不再消耗配额，避免每轮都去撞同一堵墙。"""
    store = Store(tmp_path / "t.db")
    src = FakeSource(_album(1), {})
    http = FakeHttp()
    cfg = Config(data_dir=tmp_path / "data")
    store.upsert_album("a1", title="三体", total=1)
    store.sync_tracks("a1", _album(1).tracks)
    for _ in range(3):
        store.mark("t1", "failed", bump_tries=True)

    report = runner.run_album(cfg, "a1", source=src, store=store,
                              limiter=_limiter(), http=http,
                              staging=tmp_path / "staging",
                              log=lambda _m: None)
    assert report.failed == 1
    assert http.calls == []                  # 一次都没请求
    store.close()


# ---------- 推送：只验「在正确的时机、用正确的口径发出去了」 ----------
def _recorder():
    calls: list[tuple] = []

    def notify(event, title, content, **fields):
        calls.append((event, title, content, fields))

    notify.calls = calls
    return notify


def test_finish_job_pushes_album_done(tmp_path):
    store = Store(tmp_path / "t.db")
    store.add_job("a1", title="三体")
    store.sync_tracks("a1", _album(2).tracks)
    for tid in ("t1", "t2"):
        store.mark(tid, "done", path=f"{tid}.m4a")
    notify = _recorder()

    report = runner.RunReport(album_id="a1", title="三体", done=2, elapsed=65)
    assert pipeline.finish_job(store, "a1", report, notify=notify) == "done"

    event, title, content, fields = notify.calls[-1]
    assert event == "album_done"
    assert "三体" in title
    assert "2 集" in content and "1m05s" in content
    assert fields["total"] == 2 and fields["album_id"] == "a1"
    store.close()


def test_finish_job_pushes_failure_and_pause(tmp_path):
    store = Store(tmp_path / "t.db")
    store.add_job("a1", title="三体")
    store.sync_tracks("a1", _album(2).tracks)
    store.mark("t1", "done", path="t1.m4a")
    store.mark("t2", "failed", note="所有档位均下载失败", bump_tries=True)
    notify = _recorder()

    report = runner.RunReport(album_id="a1", title="三体", done=1, failed=1,
                              failures=[("t2", "所有档位均下载失败")])
    assert pipeline.finish_job(store, "a1", report, notify=notify) == "failed"
    event, title, content, _ = notify.calls[-1]
    assert event == "album_failed"
    assert "1 集" in title and "所有档位均下载失败" in content

    # 用户暂停是另一类结局，不该被当成失败
    paused = runner.RunReport(album_id="a1", title="三体", stopped="用户暂停")
    assert pipeline.finish_job(store, "a1", paused, notify=notify) == "paused"
    assert notify.calls[-1][0] == "paused"
    store.close()


def test_notify_errors_never_break_download(tmp_path):
    """推送炸了只能影响推送，不能把这一轮下载连坐。"""
    src = FakeSource(_album(1), {"t1": _track("t1")})
    http = FakeHttp()

    def boom(*_a, **_kw):
        raise RuntimeError("webhook 挂了")

    report, store, _ = _run(tmp_path, src, http, notify=boom)
    assert report.done == 1
    store.close()


def test_risk_event_is_pushed(tmp_path):
    notify = _recorder()
    src = FakeSource(_album(1), {}, error=RiskControlError("ret=1001", ret=1001))
    report, store, _ = _run(tmp_path, src, FakeHttp(), notify=notify)
    assert report.failed == 1
    events = [c[0] for c in notify.calls]
    assert "risk" in events
    risk = notify.calls[events.index("risk")]
    assert "风控" in risk[1] and risk[3]["cooldown"].endswith("分钟")
    store.close()


def test_sign_error_stops_round_instead_of_failing_every_track(tmp_path):
    """签名器坏了（比如容器里漏了设备指纹）是全局问题。

    以前这会一路冒到 worker 线程，裸 OSError 把线程带走；就算包成 XmdError，
    也会把整张专辑几千集全标成 failed、每集之间还照等配额间隔。
    现在只记一集失败并停下本轮。
    """
    from stillstream.errors import SignError

    src = FakeSource(_album(3), {}, error=SignError("设备指纹缺失"))
    report, store, logs = _run(tmp_path, src, FakeHttp())

    assert report.done == 0
    assert report.failed == 1                     # 不是 3
    assert "签名不可用" in report.stopped
    counts = store.counts("a1")
    assert counts["failed"] == 1 and counts["pending"] == 2
    assert any("签名不可用" in line for line in logs)
    store.close()


def test_address_rejected_does_not_burn_retries(tmp_path):
    """403 是「这条地址被拒」，不是「这一集没救了」——不能烧重试次数。

    烧了会怎样：三轮之后 tries 撞满 MAX_TRIES，这一集被永久跳过，用户看到的
    就是「一个大专辑中间少了几集」，而且点多少次开始都补不回来。
    """
    from stillstream.errors import NetworkError

    class RejectedHttp(FakeHttp):
        def download(self, url, dest, headers=None):
            raise NetworkError("HTTP 403 下载失败：x（CDN: auth failed - expired）",
                               status=403)

    src = FakeSource(_album(1), {"t1": _track("t1")})
    report, store, logs = _run(tmp_path, src, RejectedHttp())

    row = store.all_tracks("a1")[0]
    assert report.failed == 1
    assert row.state == "failed" and row.tries == 0, "403 不该计入 tries"
    assert "地址鉴权被拒" in row.note
    assert any("expired" in line for line in logs), "原因要进日志"
    store.close()


def test_plain_network_failure_still_burns_retries(tmp_path):
    """一个字节都没收到（`partial=0`）的失败照旧计数，不然死链会被无限重试。"""
    src = FakeSource(_album(1), {"t1": _track("t1")})
    http = FakeHttp(fail_urls=("http://x/t1.m4a", "http://x/t1.mp3"))
    _run(tmp_path, src, http)
    store = Store(tmp_path / "t.db")
    try:
        assert store.all_tracks("a1")[0].tries == 1
    finally:
        store.close()


def test_cut_midway_does_not_burn_track_retries(tmp_path):
    """断在流中间但已经收到一半：`.part` 就是断点，不能当死链烧次数。

    2026-12 的「重试后无法下载」正是这个形状：CDN 每连接只给 8 MiB，
    10 MB 的集每次都在 8388608 字节处断，而旧代码每轮都扣一次次数，
    三轮后撞满 MAX_TRIES 被永久跳过。它其实每轮都在往前走。
    """
    from stillstream.errors import NetworkError

    src = FakeSource(_album(1), {"t1": _track("t1")})

    class _CutHttp(FakeHttp):
        def download(self, url, dest, headers=None):
            self.calls.append(url)
            Path(dest).parent.mkdir(parents=True, exist_ok=True)
            Path(dest).with_name(Path(dest).name + ".part").write_bytes(b"\0" * 4096)
            raise NetworkError("下载中断（已收 4.0 KB / 9.0 MB）：断流",
                               partial=4096)

    http = _CutHttp()
    report, store, logs = _run(tmp_path, src, http)

    row = store.all_tracks("a1")[0]
    assert report.failed == 1
    assert row.tries == 0, "有断点的失败不该计数"
    assert "断点" in row.note and "续传" in row.note
    store.close()


def test_address_timeout_does_not_burn_track_retries(tmp_path):
    """取地址超时是通道的问题，不该记在这一集头上。

    扣了会怎么死：三轮通道抽风之后 tries 撞满 MAX_TRIES，这些集被
    「累计失败 3 次，跳过」永久挡在门外，只能 --requeue 一条条捞回来。
    2026-12 实测就是这种局面：第 25 集起连着六集超时，每集都被扣一次。
    """
    from stillstream.errors import NetworkError

    src = FakeSource(_album(3), {},
                     error=NetworkError("请求超时（30 秒无数据）：/track/quality"))
    report, store, _logs = _run(tmp_path, src, FakeHttp())

    assert report.failed == 3
    rows = store.all_tracks("a1")
    assert all(r.tries == 0 for r in rows), "超时不该计入 tries"
    assert all(r.state == "failed" for r in rows)
    assert all("网络：" in (r.note or "") for r in rows)
    assert not report.net_tripped, "3 次还没到收工的线"
    store.close()


def test_consecutive_timeouts_stop_the_round(tmp_path):
    """连着 MAX_NET_STREAK 集一个字都收不到，就是通道断了，别再空转。

    不设这道闸的后果：243 集 × 40 秒 ≈ 2.7 小时，一集都下不下来，而且每集
    先过 `limiter.acquire()`，把 300 集/h 的配额按 12.5 秒一个烧干净。
    """
    from stillstream.errors import NetworkError

    src = FakeSource(_album(10), {},
                     error=NetworkError("请求超时（30 秒无数据）：/track/quality"))
    report, store, logs = _run(tmp_path, src, FakeHttp())

    assert report.failed == runner.MAX_NET_STREAK, "不该把 10 集全撞一遍"
    assert report.net_tripped and "网络失败" in report.stopped
    counts = store.counts("a1")
    assert counts["failed"] == runner.MAX_NET_STREAK
    assert counts["pending"] == 10 - runner.MAX_NET_STREAK
    assert any("[stop]" in line for line in logs)
    # 断网不是这张专辑的失败：回队列，下一轮自动调度接着试
    outcome = runner.resolve_outcome(store, "a1", report)
    assert outcome.state == "pending"
    store.close()


def test_net_streak_resets_after_a_success(tmp_path):
    """抖两下就恢复的算抖动，不该把整轮停掉。"""
    from stillstream.errors import NetworkError

    class BlipSource(FakeSource):
        def track(self, track_id, quality=None):
            if int(track_id[1:]) % 2:          # 奇数集超时
                raise NetworkError("请求超时（30 秒无数据）")
            return super().track(track_id, quality)

    tracks = {f"t{i}": _track(f"t{i}") for i in range(1, 11)}
    src = BlipSource(_album(10), tracks)
    report, store, _logs = _run(tmp_path, src, FakeHttp())

    assert report.done == 5 and report.failed == 5
    assert not report.stopped and not report.net_tripped
    store.close()


def test_download_stall_trips_net_breaker(tmp_path):
    """回归：地址拿到了、但下载一个字节都读不到，也必须触发连续失败闸门。

    这是 net_streak 最想防的场景（2026-12：mobile 域「连上了但不回一个字」）。
    修复前归零点放在「取地址成功」处，每集走 0→1→0→1，MAX_NET_STREAK
    永远达不到，243 集空转两小时、配额被按 12.5 秒一个烧光。
    本例用 FakeHttp.fail_urls 走下载阶段断流（不是 FakeSource.error），
    正是原三个 net_streak 用例都没覆盖的那条分支。
    """
    tracks = {f"t{i}": _track(f"t{i}") for i in range(1, 11)}
    src = FakeSource(_album(10), tracks)
    fail = tuple(u.url for t in tracks.values() for u in t.play_urls)
    report, store, logs = _run(tmp_path, src, FakeHttp(fail_urls=fail))

    assert report.done == 0
    assert report.failed == runner.MAX_NET_STREAK, "断流也该连续计数并收工"
    assert report.net_tripped and "网络失败" in report.stopped
    counts = store.counts("a1")
    assert counts["failed"] == runner.MAX_NET_STREAK
    assert counts["pending"] == 10 - runner.MAX_NET_STREAK
    assert any("[stop]" in line for line in logs)
    store.close()


def test_download_stall_streak_resets_after_a_real_success(tmp_path):
    """断流几集后只要有一集真正落盘，计数归零，不能误停整轮。"""
    class RecoverHttp(FakeHttp):
        def __init__(self):
            super().__init__()
            self.n = 0

        def download(self, url, dest, headers=None):
            self.n += 1
            if self.n <= 6:      # 前 3 集断流（每集两个档位各一次）
                from stillstream.errors import NetworkError
                raise NetworkError("模拟断流")
            return super().download(url, dest, headers)

    tracks = {f"t{i}": _track(f"t{i}") for i in range(1, 9)}
    src = FakeSource(_album(8), tracks)
    report, store, _logs = _run(tmp_path, src, RecoverHttp())

    assert report.failed == 3 and report.done == 5
    assert not report.net_tripped and not report.stopped
    store.close()


def test_tiny_complete_file_is_still_rejected(tmp_path):
    """「完整」也要看量级：只有三成的文件多半是试听片段，不能入库。

    服务端长度对得上只证明「没传丢」，不证明「这是这一集」。
    """
    src = FakeSource(_album(1), {"t1": _track("t1")})
    http = FakeHttp(write_size=30, served=30)      # 完整，但只有接口报的 30%
    report, store, logs = _run(tmp_path, src, http)

    assert report.failed == 1 and report.done == 0
    assert any("疑似试听片段" in line for line in logs)
    store.close()


def test_tiny_complete_file_is_still_rejected(tmp_path):
    """「完整」也要看量级：只有三成的文件多半是试听片段，不能入库。

    服务端长度对得上只证明「没传丢」，不证明「这是这一集」。
    """
    src = FakeSource(_album(1), {"t1": _track("t1")})
    http = FakeHttp(write_size=30, served=30)      # 完整，但只有接口报的 30%
    report, store, logs = _run(tmp_path, src, http)

    assert report.failed == 1 and report.done == 0
    assert any("疑似试听片段" in line for line in logs)
    store.close()
