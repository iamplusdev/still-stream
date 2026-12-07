# -*- coding: utf-8 -*-
"""选质算法测试：这正是上游 JS 版出错的地方（取 playUrlList[0]）。"""
from __future__ import annotations

from stillstream.domain.models import (PlayUrl, Quality, Track, type_score)


def test_type_score():
    assert type_score("M4A_64") == (64, 2)
    assert type_score("MP3_64") == (64, 1)
    assert type_score("MP3_128") == (128, 1)
    assert type_score("") == (0, 0)


def test_type_score_compact_reversed_form():
    """实测里存在「码率+编码」写法：128KMP3 就是 128k MP3。

    早期只认「编码_码率」，128KMP3 解析出 0k 被排到最末，
    导致 probe 把「128k MP3」误报成「上限 64k」。这里是回归测试。
    """
    assert type_score("128KMP3") == (128, 1)
    assert type_score("64KMP3") == (64, 1)
    assert type_score("128Kaac") == (128, 2)


def test_compact_form_metadata():
    u = PlayUrl("128KMP3", "http://x/a.mp3")
    assert u.bitrate == 128
    assert u.codec == "MP3"
    assert u.ext == ".mp3"


def test_paid_set_396842431_best_is_128k_mp3():
    """实测 trackId=396842431：四档都只有这 6 个，最高应为 128KMP3（7.9MB）。"""
    track = Track(track_id="396842431", title="t", play_urls=[
        PlayUrl("MP3_64", "http://x/64.mp3"),
        PlayUrl("M4A_64", "http://x/64.m4a"),
        PlayUrl("MP3_32", "http://x/32.mp3"),
        PlayUrl("M4A_24", "http://x/24.m4a"),
        PlayUrl("AAC_24", "http://x/24.aac"),
        PlayUrl("128KMP3", "http://x/128.mp3"),
    ])
    best = track.select(Quality.HIGH)
    assert best.type == "128KMP3"
    assert best.bitrate == 128


def test_paid_set_307639686_aac_wins_on_tie():
    """实测 trackId=307639686：码率并列 128k 时，AAC 优于 MP3。"""
    track = Track(track_id="307639686", title="t", play_urls=[
        PlayUrl("M4A_128", "http://x/128.m4a"),
        PlayUrl("MP3_64", "http://x/64.mp3"),
        PlayUrl("M4A_64", "http://x/64.m4a"),
        PlayUrl("MP3_32", "http://x/32.mp3"),
        PlayUrl("M4A_24", "http://x/24.m4a"),
        PlayUrl("AAC_24", "http://x/24.aac"),
        PlayUrl("128KMP3", "http://x/128.mp3"),
    ])
    ordered = [p.type for p in track.available()]
    assert ordered[:3] == ["M4A_128", "128KMP3", "M4A_64"]


def test_candidates_is_a_fallback_chain():
    """同码率有两个地址时，首选失败要能自动降到下一个。"""
    track = Track(track_id="1", title="t", play_urls=[
        PlayUrl("M4A_128", "http://x/128.m4a"),
        PlayUrl("128KMP3", "http://x/128.mp3"),
        PlayUrl("MP3_64", "http://x/64.mp3"),
    ])
    chain = track.candidates(Quality.HIGH)
    assert [p.type for p in chain] == ["M4A_128", "128KMP3", "MP3_64"]
    assert [p.type for p in track.candidates(Quality.LOW)] == ["MP3_64", "128KMP3", "M4A_128"]
    assert track.candidates(Quality.STANDARD)[0].type == "128KMP3"


def test_high_picks_max_bitrate_not_first():
    track = Track(track_id="1", title="t", play_urls=[
        PlayUrl("MP3_32", "http://x/32.mp3"),
        PlayUrl("M4A_64", "http://x/64.m4a"),
        PlayUrl("MP3_128", "http://x/128.mp3"),
    ])
    assert track.select(Quality.HIGH).type == "MP3_128"
    assert track.select(Quality.LOW).type == "MP3_32"
    assert track.select(Quality.STANDARD).type == "M4A_64"


def test_same_bitrate_prefers_aac():
    track = Track(track_id="1", title="t", play_urls=[
        PlayUrl("MP3_64", "http://x/64.mp3"),
        PlayUrl("M4A_64", "http://x/64.m4a"),
    ])
    assert track.select(Quality.HIGH).type == "M4A_64"


def test_free_tier_realistic_set():
    """免费集实测可用的 5 档：最高 MP3_128，最低 M4A_24（码率 24k，比 MP3_32 还低）。"""
    track = Track(track_id="1", title="t", play_urls=[
        PlayUrl("M4A_64", "http://x/aac64.m4a"),
        PlayUrl("MP3_64", "http://x/mp364.mp3"),
        PlayUrl("MP3_128", "http://x/hq.mp3"),
        PlayUrl("M4A_24", "http://x/aac24.m4a"),
        PlayUrl("MP3_32", "http://x/mp332.mp3"),
    ])
    ordered = [p.type for p in track.available()]
    assert ordered == ["MP3_128", "M4A_64", "MP3_64", "MP3_32", "M4A_24"]


def test_extension():
    assert PlayUrl("M4A_64", "u").ext == ".m4a"
    assert PlayUrl("MP3_128", "u").ext == ".mp3"


def test_quality_parse():
    assert Quality.parse("HIGH") is Quality.HIGH
    assert Quality.parse(None) is Quality.HIGH
