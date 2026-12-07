# -*- coding: utf-8 -*-
"""probe 结论文案测试：用两条实测数据离线复现，防止再给出错误建议。

数据来自真实 probe 输出（trackId 307639686 / 396842431，2026-12）。
"""
from __future__ import annotations

import pytest

from stillstream import cli
from stillstream.adapters.source_pc import ProbeResult
from stillstream.domain.models import PlayUrl

MB = 1024 * 1024


def _result(track_id: str, paid: dict[int, list[PlayUrl]]) -> ProbeResult:
    r = ProbeResult(track_id=track_id, title="测试曲目")
    r.paid = {lv: sorted(urls, key=lambda p: p.bitrate, reverse=True)
              for lv, urls in paid.items()}
    return r


# 307639686：level 0/1 无 M4A_128，level 2/3 有（且两档一致）
_REAL_307639686 = {
    0: [PlayUrl("MP3_64", "http://x/64.mp3", 3 * MB),
        PlayUrl("M4A_64", "http://x/64.m4a", 2 * MB),
        PlayUrl("128KMP3", "http://x/128.mp3", 6 * MB)],
    1: [PlayUrl("MP3_64", "http://x/64.mp3", 3 * MB),
        PlayUrl("M4A_64", "http://x/64.m4a", 2 * MB),
        PlayUrl("128KMP3", "http://x/128.mp3", 6 * MB)],
    2: [PlayUrl("M4A_128", "http://x/128.m4a", 6 * MB),
        PlayUrl("MP3_64", "http://x/64.mp3", 3 * MB),
        PlayUrl("128KMP3", "http://x/128.mp3", 6 * MB)],
    3: [PlayUrl("M4A_128", "http://x/128.m4a", 6 * MB),
        PlayUrl("MP3_64", "http://x/64.mp3", 3 * MB),
        PlayUrl("128KMP3", "http://x/128.mp3", 6 * MB)],
}

# 396842431：四个 level 完全相同，最高 128KMP3
_REAL_396842431 = {
    lv: [PlayUrl("MP3_64", "http://x/64.mp3", 4 * MB),
         PlayUrl("M4A_64", "http://x/64.m4a", 4 * MB),
         PlayUrl("MP3_32", "http://x/32.mp3", 2 * MB),
         PlayUrl("M4A_24", "http://x/24.m4a", 1.5 * MB),
         PlayUrl("AAC_24", "http://x/24.aac", 2 * MB),
         PlayUrl("128KMP3", "http://x/128.mp3", 8 * MB)]
    for lv in (0, 1, 2, 3)
}


class _StubSource:
    def __init__(self, *_a, **_kw):
        self._result = None

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False

    def probe(self, track_id, levels, with_paid):
        return _result(  # noqa: F821
            track_id,
            _REAL_307639686 if track_id == "307639686" else _REAL_396842431,
        )


@pytest.fixture(autouse=True)
def _patch(monkeypatch):
    monkeypatch.setattr(cli, "PcSource", _StubSource)


def test_level_matters_and_aac_wins(capsys):
    cli.main(["probe", "307639686"])
    out = capsys.readouterr().out
    # 并列 128k 时 M4A_128 该排第一
    assert "M4A_128" in out
    assert "需要 level >= 2" in out
    assert "level = 2" in out
    # 不该再出现「上限 64k」这种误判
    assert "该集音质上限：M4A_128（128k" in out


def test_level_has_no_effect(capsys):
    cli.main(["probe", "396842431"])
    out = capsys.readouterr().out
    assert "对音质无影响" in out
    assert "该集音质上限：128KMP3（128k" in out
    # 集合完全一致时不应建议改 level
    assert "写入 config.toml" not in out
