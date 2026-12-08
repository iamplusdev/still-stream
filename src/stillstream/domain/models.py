# -*- coding: utf-8 -*-
"""领域模型：Album / AlbumTrack / Track / PlayUrl / Quality。

选质算法移植自 Ximalaya-Downloader-Next（AGPL-3.0）src/xdl/domain/models.py。
关键点：音质类型有两种写法（M4A_64 / MP3_128 / AAC_24 与 128KMP3），
按 (码率, 编码优先级) 排序，而不是依赖服务端返回顺序——上游 JS 版正是
直接取 playUrlList[0] 才导致音质与官方客户端不一致。
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from enum import Enum

# 同码率时编码优先级：无损 > AAC/M4A > MP3（同码率 AAC 优于 MP3）
_CODEC_RANK = {"FLAC": 4, "WAV": 4, "APE": 4,
               "M4A": 2, "AAC": 2, "MP3": 1}

# 喜马拉雅 playUrlList[].type 有两套写法，实测都存在：
#   「编码_码率」  M4A_128 / MP3_64 / AAC_24
#   「码率+编码」  128KMP3          ← 曾因只认第一种而被判成 0k，排到最末
_TYPE_CODEC_BITRATE = re.compile(r"^([A-Za-z][A-Za-z0-9]*)_(\d+)$")
_TYPE_BITRATE_CODEC = re.compile(r"^(\d+)\s*[Kk]?[_-]?\s*([A-Za-z][A-Za-z0-9]*)$")


def parse_type(t: str) -> tuple[int, str]:
    """解析音质类型 → (码率 kbps, 编码名)。无法解析时码率记 0。"""
    s = (t or "").strip()
    if not s:
        return 0, "?"
    m = _TYPE_CODEC_BITRATE.match(s)
    if m:
        return int(m.group(2)), m.group(1).upper()
    m = _TYPE_BITRATE_CODEC.match(s)
    if m:
        return int(m.group(1)), m.group(2).upper()
    # 兜底：抓第一个数字当码率，剩余字母当编码
    nums = re.findall(r"\d+", s)
    codec = re.sub(r"[^A-Za-z]", "", s).upper()
    return (int(nums[0]) if nums else 0), (codec or "?")


def type_score(t: str) -> tuple[int, int]:
    """可比较的排序键 (码率, 编码优先级)，越大越优。"""
    bitrate, codec = parse_type(t)
    return bitrate, _CODEC_RANK.get(codec, 0)


class Quality(Enum):
    """音质档位：high=最高档，standard=次优，low=最低。"""

    HIGH = "high"
    STANDARD = "standard"
    LOW = "low"

    def negotiate(self, available_types: list[str]) -> str | None:
        types = [t for t in available_types if t]
        if not types:
            return None
        ranked = sorted(types, key=type_score, reverse=True)
        if self is Quality.HIGH:
            return ranked[0]
        if self is Quality.LOW:
            return ranked[-1]
        return ranked[1] if len(ranked) >= 2 else ranked[0]

    @classmethod
    def parse(cls, raw: str | None) -> "Quality":
        text = (raw or "high").strip().lower()
        for q in cls:
            if q.value == text:
                return q
        raise ValueError(f"未知音质偏好: {raw!r}（可选 high/standard/low）")


@dataclass
class PlayUrl:
    """单个可播放资源；url 为已解码、可直接 GET 的地址。"""

    type: str
    url: str
    file_size: int = 0

    @property
    def codec(self) -> str:
        return parse_type(self.type)[1]

    @property
    def bitrate(self) -> int:
        return parse_type(self.type)[0]

    @property
    def ext(self) -> str:
        return ".m4a" if self.codec in ("M4A", "AAC") else ".mp3"

    @property
    def host(self) -> str:
        m = re.match(r"^https?://([^/]+)", self.url or "")
        return m.group(1) if m else "?"


@dataclass
class Track:
    track_id: str
    title: str
    play_urls: list[PlayUrl] = field(default_factory=list)
    is_paid: bool = False
    # 地址是哪个通道给的（quality / client / baseinfo）。风控是分通道算的，
    # 日志里说清楚走的是哪条，出问题时才知道该换哪条。
    channel: str = ""

    def available(self) -> list[PlayUrl]:
        return sorted((p for p in self.play_urls if p.url),
                      key=lambda p: type_score(p.type), reverse=True)

    def candidates(self, quality: Quality) -> list[PlayUrl]:
        """按偏好给出**降级顺序**：某个档位下载失败就试下一个。

        付费集的 AAC 地址在 audiopay CDN 上，偶发 403/超时；
        同码率的 MP3 地址在普通 CDN 上通常更稳，所以降级链有实际意义。
        """
        ranked = self.available()
        if quality is Quality.LOW:
            return list(reversed(ranked))
        if quality is Quality.STANDARD:
            return ranked[1:] + ranked[:1]
        return ranked

    def select(self, quality: Quality) -> PlayUrl | None:
        chain = self.candidates(quality)
        return chain[0] if chain else None


@dataclass
class AlbumTrack:
    track_id: str
    title: str
    index: int
    is_paid: bool = False


@dataclass
class Album:
    album_id: str
    title: str
    total: int = 0
    tracks: list[AlbumTrack] = field(default_factory=list)

    @property
    def is_complete(self) -> bool:
        return self.total <= 0 or len(self.tracks) >= self.total


@dataclass
class AlbumMeta:
    """专辑元信息（归档用）。字段缺失是常态，不要当错误。"""

    album_id: str
    title: str = ""
    author: str = ""
    narrator: str = ""
    cover_url: str = ""
    category: str = ""
    intro: str = ""
    finished: bool | None = None
    # 识别预览用：接口只在移动端专辑详情里给 totalCount，
    # 拿不到时留 0，由调用方回退到任务库里的缓存值。
    track_count: int = 0
    # 前若干集的平均时长（秒），用来估总时长，不参与下载决策。
    avg_duration: int = 0


_SOUND_RE = re.compile(r"/sound/(\d+)")
_ALBUM_RE = re.compile(r"/album/(\d+)")
_TAIL_RE = re.compile(r"(\d+)(?:\?|$)")
_NUM_RE = re.compile(r"\d+")


def parse_track_id(raw: str) -> str:
    raw = (raw or "").strip()
    if raw.isdigit():
        return raw
    m = _SOUND_RE.search(raw) or _TAIL_RE.search(raw)
    if m:
        return m.group(1)
    nums = _NUM_RE.findall(raw)
    if nums:
        return nums[-1]
    raise ValueError(f"无法从输入解析 trackId: {raw!r}")


def parse_album_id(raw: str) -> str:
    raw = (raw or "").strip()
    if raw.isdigit():
        return raw
    m = _ALBUM_RE.search(raw) or _TAIL_RE.search(raw)
    if m:
        return m.group(1)
    nums = _NUM_RE.findall(raw)
    if nums:
        return nums[-1]
    raise ValueError(f"无法从输入解析 albumId: {raw!r}")
