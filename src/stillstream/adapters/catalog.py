# -*- coding: utf-8 -*-
"""专辑元信息（书名 / 作者 / 演播 / 封面）。

M1 里是 best-effort：任何失败都不抛异常，只返回已知字段。
真正用于归档的字段校准放到 M3。
"""
from __future__ import annotations

from .. import platform
from ..domain.models import AlbumMeta
from ..net import HttpClient


def _dig(obj, key, depth: int = 0):
    """在嵌套 dict/list 里找第一个同名 key，容忍响应结构调整。"""
    if depth > 8:
        return None
    if isinstance(obj, dict):
        if key in obj and obj[key] not in (None, ""):
            return obj[key]
        for v in obj.values():
            found = _dig(v, key, depth + 1)
            if found not in (None, "", []):
                return found
    elif isinstance(obj, list):
        for v in obj:
            found = _dig(v, key, depth + 1)
            if found not in (None, "", []):
                return found
    return None


def _abs_url(url: str) -> str:
    """喜马拉雅的封面常返回协议相对地址 `//imagev2.xmcdn.com/...`，
    不补 scheme 的话 requests 会直接报 MissingSchema。也顺手转 http→https。"""
    url = str(url or "").strip()
    if url.startswith("//"):
        return "https:" + url
    if url.startswith("http://"):
        return "https://" + url[len("http://"):]
    return url


def fetch_album_meta(http: HttpClient, album_id: str) -> AlbumMeta:
    meta = AlbumMeta(album_id=album_id)
    headers = {
        "Referer": platform.ALBUM_URL.format(album_id=album_id),
        "Accept": "application/json, text/plain, */*",
    }

    # 1) PC 端专辑详情（与曲目列表同域，登录态下最稳）
    for url, params in (
        (platform.BASE + "/revision/album/v1/simple",
         {"albumId": album_id}),
        (platform.MOBILE_BASE + "/mobile/v1/album",
         {"albumId": album_id}),
    ):
        try:
            body = http.get_json(url, params, headers)
        except Exception:            # noqa: BLE001 - best effort，失败换下一个源
            continue
        if not isinstance(body, dict):
            continue
        data = body.get("data") if isinstance(body.get("data"), dict) else body

        meta.title = meta.title or str(
            _dig(data, "albumTitle") or _dig(data, "title") or "")
        meta.narrator = meta.narrator or str(
            _dig(data, "nickname") or _dig(data, "anchorName") or "")
        meta.author = meta.author or str(_dig(data, "author") or "")
        meta.cover_url = meta.cover_url or _abs_url(str(
            _dig(data, "coverLarge") or _dig(data, "cover")
            or _dig(data, "coverMiddle") or ""))
        meta.category = meta.category or str(
            _dig(data, "categoryTitle") or _dig(data, "categoryName") or "")
        meta.intro = meta.intro or str(_dig(data, "intro") or _dig(data, "shortIntro") or "")
        finished = _dig(data, "isFinished")
        if finished is not None:
            meta.finished = bool(int(finished)) if str(finished).isdigit() else bool(finished)

        # 总集数只有移动端详情里有（data.tracks.totalCount），PC 的 simple
        # 接口不给。顺手取这一页的 duration 算平均单集时长，用来估总时长。
        # 少这一项不影响归档，所以失败就当没有。
        if not meta.track_count:
            tracks = _dig(data, "tracks")
            if isinstance(tracks, dict):
                try:
                    meta.track_count = int(tracks.get("totalCount")
                                           or tracks.get("total") or 0)
                except (TypeError, ValueError):
                    meta.track_count = 0
                items = tracks.get("list")
                if isinstance(items, list) and not meta.avg_duration:
                    durs = [int(t.get("duration") or 0) for t in items
                            if isinstance(t, dict)]
                    durs = [d for d in durs if d > 0]
                    if durs:
                        meta.avg_duration = int(sum(durs) / len(durs))

        # 集数也齐了才算够：两个源各有短板，PC 给标题、移动端给集数。
        if meta.title and meta.cover_url and meta.track_count:
            break

    return meta
