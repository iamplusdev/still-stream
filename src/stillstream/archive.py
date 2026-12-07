# -*- coding: utf-8 -*-
"""归档层（M3）：判真实编码 → 改正后缀 → 写标签 → 嵌封面。

为什么不用 ffprobe：母带级的格式判断用 mutagen 就够（它能嗅探容器），
而且 mutagen 是纯 Python，NAS 上不用额外装 ffmpeg。真需要精确 codec
profile 时才值得上 ffprobe。

两个必须做的事：

1. **别信后缀**。上游是按 HTTP `Content-Type` 推扩展名的，`audio/mpeg`
   会变成 `.mpeg`、`audio/mp4` 会变成 `.mp4`；降级换档后后缀也可能和实际
   内容不符。这里按容器重新判一次，不对就改名。
2. **写标签**。Ting Reader 在没有内置标签时才退回文件名解析，有标签时
   优先用标签；而且它按文件夹名取书名，标签里的 album/artist 用于展示
   和刮削重排。喜马拉雅返回的音频只有 `©too: Lavf`，等于全裸。
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

from .errors import XmdError

# 容器 → 期望后缀
_KIND_EXT = {
    "MP4": ".m4a",
    "MP3": ".mp3",
    "FLAC": ".flac",
    "OGG": ".ogg",
    "WAVE": ".wav",
    "AAC": ".aac",
    "WMA": ".wma",
}
_AUDIO_EXT = {".m4a", ".m4b", ".mp4", ".mp3", ".flac", ".ogg", ".oga",
              ".opus", ".wav", ".aac", ".wma", ".mpeg", ".m4p"}
MAX_COVER = 8 * 1024 * 1024        # 封面超过 8MB 就不下，别为一张图耗配额


@dataclass
class AudioInfo:
    kind: str = ""            # MP4 / MP3 / FLAC ...
    duration: float = 0.0
    bitrate: int = 0          # 实测平均码率 kbps（不是接口标称）
    codec: str = ""

    @property
    def ext(self) -> str:
        return _KIND_EXT.get(self.kind.upper(), "")

    @property
    def playable(self) -> bool:
        return bool(self.kind)


def probe_audio(path: str | Path) -> AudioInfo:
    """读容器信息；读不出来返回空 AudioInfo，不抛异常（归档不该因它中断）。"""
    path = Path(path)
    try:
        from mutagen import File as MutagenFile
    except ImportError as e:          # pragma: no cover - 依赖缺失时给明确提示
        raise XmdError("缺少 mutagen，无法写标签：pip install mutagen") from e

    f = MutagenFile(str(path))
    if f is None:
        return AudioInfo()
    info = getattr(f, "info", None)
    kind = type(f).__name__.upper()
    duration = float(getattr(info, "length", 0.0) or 0.0)
    size = path.stat().st_size if path.exists() else 0
    # 用「字节数 / 时长」算实测码率：mutagen 对 VBR 的 bitrate 有时给的是
    # 标称值，而这里要的是文件里真实装了多少数据（128KMP3 vs M4A_128 谁更
    # 实在，只有这个数说了算）。
    bitrate = int(size * 8 / duration / 1000) if duration > 0 else \
        int(getattr(info, "bitrate", 0) / 1000)
    codec = ""
    for attr in ("codec", "codec_description"):
        codec = codec or str(getattr(info, attr, "") or "")
    return AudioInfo(kind=kind, duration=duration, bitrate=bitrate, codec=codec)


def fix_extension(path: Path, info: AudioInfo | None = None) -> Path:
    """按真实容器改正后缀；已经对了就原样返回。"""
    path = Path(path)
    info = info or probe_audio(path)
    ext = info.ext
    if not ext or path.suffix.lower() == ext:
        return path
    # 只改音频扩展名，别把 `.part` 之类误伤
    if path.suffix.lower() not in _AUDIO_EXT and path.suffix:
        return path
    target = path.with_suffix(ext)
    if target.exists():
        # 同目录已有同名文件：保留现名，别覆盖别人的文件
        return path
    path.rename(target)
    return target


def _clean(text: str) -> str:
    return str(text or "").replace("\x00", "").strip()


def write_tags(path: Path, *, title: str, album: str = "", artist: str = "",
               index: int = 0, total: int = 0, genre: str = "",
               comment: str = "", cover: bytes | None = None) -> bool:
    """写 MP4 原子 / ID3v2.4 标签；返回是否真的写了。"""
    from mutagen import File as MutagenFile
    from mutagen.id3 import (APIC, COMM, ID3, ID3NoHeaderError, TALB, TCON,
                             TIT2, TPE1, TPE2, TRCK)
    from mutagen.mp4 import MP4, MP4Cover

    f = MutagenFile(str(path))
    if f is None:
        return False
    kind = type(f).__name__.upper()

    if kind == "MP4":
        if f.tags is None:
            f.add_tags()
        f["\xa9nam"] = [_clean(title)]
        if album:
            f["\xa9alb"] = [_clean(album)]
        if artist:
            f["\xa9ART"] = [_clean(artist)]
            f["aART"] = [_clean(artist)]
        if index:
            f["trkn"] = [(int(index), int(total or 0))]
        if genre:
            f["\xa9gen"] = [_clean(genre)]
        if comment:
            f["\xa9cmt"] = [_clean(comment)]
        if cover:
            fmt = (MP4Cover.FORMAT_PNG if cover[:8] == b"\x89PNG\r\n\x1a\n"
                   else MP4Cover.FORMAT_JPEG)
            f["covr"] = [MP4Cover(cover, imageformat=fmt)]
        f.save()
        return True

    if kind == "MP3":
        try:
            tags = ID3(str(path))
        except ID3NoHeaderError:
            tags = ID3()
        tags.delall("TIT2")
        tags.add(TIT2(encoding=3, text=[_clean(title)]))
        if album:
            tags.delall("TALB")
            tags.add(TALB(encoding=3, text=[_clean(album)]))
        if artist:
            tags.delall("TPE1")
            tags.add(TPE1(encoding=3, text=[_clean(artist)]))
            tags.delall("TPE2")
            tags.add(TPE2(encoding=3, text=[_clean(artist)]))
        if index:
            tags.delall("TRCK")
            tags.add(TRCK(encoding=3, text=[f"{int(index)}/{int(total or 0)}"
                                           if total else str(int(index))]))
        if genre:
            tags.delall("TCON")
            tags.add(TCON(encoding=3, text=[_clean(genre)]))
        if comment:
            tags.delall("COMM")
            tags.add(COMM(encoding=3, lang="chi", desc="", text=[_clean(comment)]))
        if cover:
            tags.delall("APIC")
            tags.add(APIC(encoding=3, mime="image/jpeg", type=3, desc="Cover",
                          data=cover))
        tags.save(str(path), v2_version=4)
        return True

    return False                      # FLAC/OGG 等暂不写，别写坏文件


def fetch_cover(http, url: str) -> bytes | None:
    """下载封面；失败返回 None（封面不该阻断归档）。"""
    if not url:
        return None
    try:
        resp = http.get(url)
    except Exception:                 # noqa: BLE001 - 封面是可选件
        return None
    if getattr(resp, "status_code", 0) != 200:
        return None
    data = resp.content or b""
    if not data or len(data) > MAX_COVER:
        return None
    # 喜马拉雅的封面偶尔会返回 html 错误页，按魔数挡一下
    if not (data[:8] == b"\x89PNG\r\n\x1a\n" or data[:2] == b"\xff\xd8"
            or data[:4] == b"RIFF"):
        return None
    return data


def save_cover(data: bytes, album_dir: Path, *, name: str = "cover") -> Path:
    """落成 `cover.jpg`（Ting/Emby 都认这个文件名）。"""
    album_dir = Path(album_dir)
    album_dir.mkdir(parents=True, exist_ok=True)
    ext = ".png" if data[:8] == b"\x89PNG\r\n\x1a\n" else ".jpg"
    path = album_dir / f"{name}{ext}"
    path.write_bytes(data)
    return path


def finalize(path: str | Path, *, title: str, album: str = "", artist: str = "",
             index: int = 0, total: int = 0, genre: str = "",
             comment: str = "", cover: bytes | None = None) -> tuple[Path, AudioInfo]:
    """改正后缀 + 写标签，返回最终路径与实测信息。"""
    path = Path(path)
    info = probe_audio(path)
    path = fix_extension(path, info)
    if path.suffix.lower() != (info.ext or path.suffix.lower()):
        info = probe_audio(path)
    try:
        write_tags(path, title=title, album=album, artist=artist, index=index,
                   total=total, genre=genre, comment=comment, cover=cover)
    except Exception as e:            # noqa: BLE001 - 标签失败不该让文件作废
        raise XmdError(f"写标签失败（{path.name}）：{e}") from e
    return path, info


def sanitize_piece(text: str) -> str:
    """留给调用方做轻量清洗（archive 命令里复用的钩子）。"""
    return re.sub(r"[\x00-\x1f]", "", str(text or "")).strip()
