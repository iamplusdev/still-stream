# -*- coding: utf-8 -*-
"""入库：把暂存区的一整张专辑搬进媒体库，并写标签、嵌封面。

为什么要「先暂存、后入库」而不是边下边进库：Ting Reader 这类扫描器看到的
是**目录快照**。一边下一边写，用户看到的是一本残缺的书——150 集里躺着
3 集，还夹着一个没写完的 `.part`。整张下完再一次性搬进去，扫描器一次就
见到完整的一本。

三条实现约定：

1. **搬之前先对账**。状态是 done 但文件不在的集，先退回队列重下，别把
   一张缺页的书搬进库（`scan_gaps` 负责这一步，归档只搬真实存在的文件）。
2. **标签在搬移之后写**。mutagen 改标签要重写整个文件，在暂存区写完再搬
   等于白写一次；搬到库里的位置再写，只写一次。
3. **搬不动不装成功**。源文件缺失、目标已存在同名文件、标签写坏，都逐条
   记账返回，由调用方决定要不要报警——绝不悄悄跳过当成功。
"""
from __future__ import annotations

import shutil
from dataclasses import dataclass, field
from pathlib import Path

from .archive import AudioInfo, fetch_cover, finalize, save_cover
from .domain.models import AlbumMeta
from .errors import XmdError
from .naming import album_folder, book_name, clean_title, track_path

# 「这张专辑算下完了」的口径：没有排队中的、没有待重试的。
# forbidden（会员专享、账号没权限）和 skipped 是**下不动**的，不该挡着
# 整本书入库——否则一张有 3 集 VIP 的专辑永远进不了媒体库，用户读到的
# 是 0 集而不是 147 集。
BLOCKING_STATES = ("pending", "failed")


@dataclass
class ArchiveResult:
    album_id: str = ""
    title: str = ""
    dest_root: Path | None = None
    moved: int = 0
    in_place: int = 0          # 本来就在库里，只补写了标签
    skipped: int = 0           # 目标已存在同名文件，没覆盖
    missing: int = 0           # 库里记着 done，源文件却不在
    failed: int = 0
    cover: str = ""
    samples: list[tuple[str, AudioInfo]] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not (self.missing or self.failed)

    @property
    def total(self) -> int:
        return self.moved + self.in_place + self.skipped

    def brief(self) -> str:
        bits = [f"入库 {self.moved + self.in_place} 集"]
        if self.skipped:
            bits.append(f"跳过 {self.skipped}")
        if self.missing:
            bits.append(f"缺源 {self.missing}")
        if self.failed:
            bits.append(f"失败 {self.failed}")
        return "，".join(bits)


def meta_from_store(store, album_id: str) -> AlbumMeta:
    album = store.album(album_id) or {}
    meta = AlbumMeta(album_id=album_id, title=album.get("title") or "")
    meta.author = album.get("author") or ""
    meta.narrator = album.get("narrator") or ""
    meta.cover_url = album.get("cover_url") or ""
    meta.category = album.get("category") or ""
    return meta


def pending_states(store, album_id: str) -> dict[str, int]:
    counts = store.counts(album_id)
    return {s: counts.get(s, 0) for s in BLOCKING_STATES}


def ready_to_archive(store, album_id: str) -> tuple[bool, str]:
    """这张专辑现在能不能入库：`(能否, 不能的原因)`。

    只认「排队中的和待重试的都清零」。风控/暂停导致的中断不算下完——
    那些集还会再跑，这时候入库等于把半本书摆上书架。
    """
    counts = store.counts(album_id)
    done = counts.get("done", 0)
    if not done:
        return False, "还没有已完成的章节"
    left = counts.get("pending", 0)
    retry = counts.get("failed", 0)
    if left:
        return False, f"还有 {left} 集没下"
    if retry:
        return False, f"还有 {retry} 集待重试"
    return True, ""


def scan_gaps(store, album_id: str, *, library: Path | None = None,
              staging: Path | None = None) -> list:
    """三方对账，返回「记录为完成、盘上却找不到」的那些集（ghosts）。

    三方指的是：**章节清单**（应该有哪些）× **每集状态**（以为下到哪）
    × **磁盘**（真的有什么）。只信任何一方都会被骗——状态 done 而文件
    被删、被挪走、换了盘符，任务列表照样显示 100%。作者本人就是这么
    发现「150 集里少了 7 集」却查不出原因的。
    """
    ghosts = []
    for t in store.all_tracks(album_id):
        if t.state != "done":
            continue
        path = Path(t.path) if t.path else None
        if path and path.exists() and path.stat().st_size > 0:
            continue
        ghosts.append(t)
    return ghosts


def archive_album(store, album_id: str, *, library: Path,
                  http=None, refresh_meta: bool = False, retag: bool = False,
                  dry_run: bool = False, log=print) -> ArchiveResult:
    """把一张专辑的已下载章节搬进媒体库。幂等：重复调用只补缺的。

    `refresh_meta=True` 时联网刷一次元信息（书名/作者/分类可能改过）。
    下载流程里不用它——`run_album` 刚写过一份，再拉一次纯属浪费配额。

    `retag=True` 让「本来就在库里」的集也重写一遍标签。默认不写：mutagen
    改一个文件要整文件重写，几千集重扫一遍是几分钟的纯 IO 浪费。
    """
    library = Path(library)
    result = ArchiveResult(album_id=album_id)
    meta = meta_from_store(store, album_id)

    if refresh_meta and http is not None:
        from .adapters.catalog import fetch_album_meta
        try:
            fetched = fetch_album_meta(http, album_id)
        except Exception as e:          # noqa: BLE001 - 元信息不该阻断入库
            log(f"[warn] 元信息拉取失败，用任务库缓存：{e}")
        else:
            meta.title = fetched.title or meta.title
            meta.author = fetched.author or meta.author
            meta.narrator = fetched.narrator or meta.narrator
            meta.cover_url = fetched.cover_url or meta.cover_url
            meta.category = fetched.category or meta.category

    result.title = meta.title
    if not meta.title:
        return result

    folder = album_folder(meta)
    dest_root = library / folder
    result.dest_root = dest_root
    album = store.album(album_id) or {}
    rows = [r for r in store.all_tracks(album_id) if r.state == "done"]
    if not rows:
        return result
    # 集数口径必须和下载时一致（`run_album` 用的是 album.total），否则
    # 分组目录的有无会不一样，归档会把文件搬到一套新路径上。
    total = int(album.get("total") or 0) or len(rows)

    budget = max(60, 240 - len(str(dest_root)))
    cover = None
    if not dry_run and meta.cover_url and http is not None:
        cover = fetch_cover(http, meta.cover_url)
        if cover:
            try:
                cover_path = save_cover(cover, dest_root)
                result.cover = cover_path.name
            except OSError as e:
                log(f"[warn] 封面写入失败：{e}")

    for row in rows:
        src = Path(row.path) if row.path else None
        title = clean_title(row.title, meta.title)
        ext = (src.suffix if src and src.suffix else ".m4a")

        # 源文件不在了：库里说 done，盘上没有。这不是「已经入库」，是缺件。
        if not src or not src.exists():
            result.missing += 1
            if len(result.errors) < 5:
                result.errors.append(f"第 {row.idx} 集源文件不存在：{row.path or '(空)'}")
            continue

        dest = dest_root / track_path(row.idx, title, ext, total=total,
                                      max_chars=budget)
        in_place = dest.exists() and dest.resolve() == src.resolve()

        if dry_run:
            result.moved += 1
            continue

        if dest.exists() and not in_place:
            # 目标已有同名文件：多半是上次搬过一半、或者两集标题撞了。
            # 覆盖会丢数据，所以记一笔放着。
            result.skipped += 1
            if len(result.errors) < 5:
                result.errors.append(f"第 {row.idx} 集目标已存在：{dest.name}")
            continue

        if in_place and not retag:
            result.in_place += 1
            continue

        try:
            dest.parent.mkdir(parents=True, exist_ok=True)
            if not in_place:
                shutil.move(str(src), str(dest))
        except OSError as e:
            result.failed += 1
            if len(result.errors) < 5:
                result.errors.append(f"第 {row.idx} 集搬移失败：{e}")
            continue

        try:
            dest, info = finalize(
                dest, title=title, album=book_name(meta),
                artist=meta.author or meta.narrator or "", index=row.idx,
                total=total, genre=meta.category or "",
                comment=f"ximalaya:{album_id}/{row.track_id}", cover=cover)
        except XmdError as e:
            # 文件已经搬到位了，只是标签没写。算失败但不算丢失——
            # 下一轮 `archive` 会因为 in_place 再补写一次。
            result.failed += 1
            if len(result.errors) < 5:
                result.errors.append(f"第 {row.idx} 集标签失败：{e}")
            store.mark(row.track_id, "done", path=str(dest),
                       file_size=dest.stat().st_size if dest.exists() else None)
            continue

        store.mark(row.track_id, "done", path=str(dest),
                   bitrate=info.bitrate or row.bitrate,
                   file_size=dest.stat().st_size)
        if in_place:
            result.in_place += 1
        else:
            result.moved += 1
        if len(result.samples) < 5:
            result.samples.append((dest.name, info))

    return result


def prune_empty_album_dir(album_dir: Path) -> bool:
    """搬空之后把暂存目录收掉，返回是否真的删掉了。

    只删这一层和它下面的空目录；父目录是公共的暂存根，绝对不能动。
    搬不空（还有 `.part`、还有别的专辑）时什么都不做——删了等于丢续传点。
    """
    album_dir = Path(album_dir)
    if not album_dir.is_dir():
        return False
    for d in sorted(album_dir.rglob("*"), reverse=True):
        if d.is_dir():
            try:
                d.rmdir()
            except OSError:
                return False
    try:
        album_dir.rmdir()
        return True
    except OSError:
        return False
