# -*- coding: utf-8 -*-
"""专辑元信息解析：集数只在移动端详情里，PC 的 simple 接口不给。

这里用假 http 卡住两个源的响应形状，确认：
- PC 给了标题+封面也不会提前跳出，还会去问移动端要集数；
- totalCount / duration 缺失时退回 0，而不是编数字或抛异常。
"""
from __future__ import annotations

from stillstream import platform
from stillstream.adapters.catalog import fetch_album_meta

PC_URL = platform.BASE + "/revision/album/v1/simple"
MOBILE_URL = platform.MOBILE_BASE + "/mobile/v1/album"


class FakeHttp:
    """按 URL 返回预置响应；没预置的源就当网络失败。"""

    def __init__(self, responses: dict):
        self.responses = responses
        self.calls: list[str] = []

    def get_json(self, url, params, headers):
        self.calls.append(url)
        if url not in self.responses:
            raise RuntimeError("network down")
        return self.responses[url]


def test_track_count_and_avg_duration_from_mobile():
    http = FakeHttp({
        PC_URL: {"data": {"albumPageMainInfo": {
            "albumTitle": "沙丘 | 第一部", "coverLarge": "//img.example/c.jpg"}}},
        MOBILE_URL: {"data": {
            "anchorName": "某人",
            "album": {"title": "沙丘"},
            "tracks": {"totalCount": 100,
                       "list": [{"duration": 600}, {"duration": 900}]},
        }},
    })
    meta = fetch_album_meta(http, "123")
    # 这里保留原始标题（含运营后缀），去后缀是 naming.book_name 的事
    assert meta.title == "沙丘 | 第一部"
    assert meta.cover_url.startswith("https://")   # 协议相对地址补了 scheme
    assert meta.track_count == 100
    assert meta.avg_duration == 750                # (600 + 900) / 2
    # PC 的 simple 拿不到集数，所以必须真的去问移动端
    assert http.calls == [PC_URL, MOBILE_URL]


def test_zero_durations_are_ignored():
    http = FakeHttp({
        MOBILE_URL: {"data": {"album": {"title": "书"},
                              "tracks": {"totalCount": 5,
                                         "list": [{"duration": 0},
                                                  {"duration": 120}]}}},
    })
    meta = fetch_album_meta(http, "9")
    assert meta.track_count == 5
    assert meta.avg_duration == 120                # 0 的样本不参与平均


def test_missing_fields_stay_zero():
    http = FakeHttp({MOBILE_URL: {"data": {"album": {"title": "书"}, "tracks": {}}}})
    meta = fetch_album_meta(http, "9")
    assert meta.track_count == 0
    assert meta.avg_duration == 0


def test_both_sources_fail_is_not_fatal():
    meta = fetch_album_meta(FakeHttp({}), "9")
    assert meta.album_id == "9"
    assert meta.title == ""
    assert meta.track_count == 0
