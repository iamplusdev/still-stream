# -*- coding: utf-8 -*-
"""维护操作：重排编号、清理空目录。

只解决一个现实问题：**命名规则会变**。

第一版用固定三位补零，遇到 2632 集的专辑就出错了——`999` 之后是 `1000`，
字典序把第 1000 集排到了最前。修好算法之后，已经落地的文件还叫旧名字，
重跑下载会认为是「缺集」而全部重下一遍。所以需要一个只改名、不动内容的
迁移命令。

重排不重算标题：从磁盘上的文件名反读 `序号 + 标题 + 后缀`，只换序号位宽和
分组目录。这样即使清洗规则后来又调过，也不会把已经起好的名字再洗一遍。
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

from .naming import clean_title, index_width, track_path

# `0001 标题.m4a` / `999 标题.mp3`；标题本身允许带点，所以后缀单独匹配
FILE_RE = re.compile(r"^(\d{1,6})\s+(.+?)(\.[A-Za-z0-9]{1,5})$")
NON_AUDIO = {"cover.jpg", "cover.jpeg", "cover.png", "folder.jpg"}


@dataclass
class RenumberReport:
    moves: list[tuple[Path, Path]] = field(default_factory=list)
    done: int = 0
    skipped: int = 0
    failed: int = 0
    width: int = 3
    collisions: list[Path] = field(default_factory=list)


def scan_album_dir(album_dir: Path) -> list[tuple[Path, int, str, str]]:
    """找出专辑目录里所有 `序号 标题.后缀` 形式的文件。"""
    found = []
    if not album_dir.exists():
        return found
    for path in sorted(album_dir.rglob("*")):
        if not path.is_file() or path.name.lower() in NON_AUDIO:
            continue
        m = FILE_RE.match(path.name)
        if not m:
            continue
        found.append((path, int(m.group(1)), m.group(2), m.group(3)))
    return found


def plan_renumber(album_dir: Path, *, total: int,
                  max_chars: int = 240,
                  dest_root: Path | None = None,
                  album_title: str = "") -> RenumberReport:
    """算出「旧路径 → 新路径」清单，不碰磁盘。

    `dest_root` 与 `album_dir` 不同时，等于顺带把整个专辑目录改成新命名
    （`上门龙婿 ／ 演播 经致听书` → `上门龙婿 - 经致听书`）。

    `album_title` 传进来时会顺手清洗标题：早期版本没去推广尾巴，文件名里
    还挂着 `（网剧-《进击的叶辰》TX正在热播！！！）`。`clean_title` 对已经
    干净的名字是幂等的，所以重复跑不会越洗越短。

    同名冲突（两集标题清洗后一样）直接跳过并记录，交给人工判断——
    猜错会把一集覆盖掉，比不排序严重得多。
    """
    root = Path(dest_root) if dest_root else album_dir
    report = RenumberReport(width=index_width(total))
    targets: dict[Path, Path] = {}

    for path, idx, title, ext in scan_album_dir(album_dir):
        name = clean_title(title, album_title) if album_title else title
        rel = track_path(idx, name or title, ext, total=total, max_chars=max_chars)
        dest = root / rel
        if dest == path:
            report.skipped += 1
            continue
        if dest in targets or dest.exists() and dest != path:
            report.collisions.append(path)
            continue
        targets[dest] = path
        report.moves.append((path, dest))

    return report


def apply_renumber(report: RenumberReport, *, dry_run: bool = False,
                   log=print) -> RenumberReport:
    """执行改名（同盘内 rename，不复制内容）。"""
    for src, dest in report.moves:
        if dry_run:
            log(f"  {_rel(src, dest)}")
            report.done += 1
            continue
        try:
            dest.parent.mkdir(parents=True, exist_ok=True)
            src.rename(dest)
        except OSError as e:
            report.failed += 1
            log(f"  [warn] {src.name} 改名失败：{e}")
            continue
        # 旧的分组目录空了就删掉，免得 Ting 扫描出一堆空分组
        _prune_empty_dirs(src.parent)
        report.done += 1

    for path in report.collisions:
        log(f"  [skip] {path.name} 目标已存在（标题重复），未改名")
    return report


def _rel(src: Path, dest: Path) -> str:
    """显示成 `旧名 → [分组/]新名`，不铺满一屏绝对路径。"""
    parts = dest.parts
    tail = f"{parts[-2]}/{parts[-1]}" if len(parts) >= 2 else dest.name
    return f"{src.name}  →  {tail}"


def _prune_empty_dirs(start: Path) -> None:
    """向上删掉因改名而空掉的分组目录，停在专辑目录之上。"""
    cur = start
    for _ in range(3):
        try:
            if cur.is_dir() and not any(cur.iterdir()):
                cur.rmdir()
                cur = cur.parent
            else:
                break
        except OSError:
            break


def renumber_album(store, album_dir: Path, *, total: int,
                   max_chars: int = 240, dest_root: Path | None = None,
                   album_title: str = "", dry_run: bool = False,
                   log=print) -> RenumberReport:
    """重排编号并同步任务库里的 path，避免续传时误判「缺集」。"""
    report = plan_renumber(album_dir, total=total, max_chars=max_chars,
                           dest_root=dest_root, album_title=album_title)
    apply_renumber(report, dry_run=dry_run, log=log)
    root = Path(dest_root) if dest_root else album_dir

    if dry_run or not report.moves:
        return report

    # 旧路径 → track_id，改名后把库里的 path 一起更新
    by_path = {}
    for row in store.all_tracks_for_dir(album_dir):
        if row.path:
            by_path[Path(row.path)] = row.track_id

    for src, dest in report.moves:
        tid = by_path.get(src)
        if tid and dest.exists():
            store.mark(tid, "done", path=str(dest),
                       file_size=dest.stat().st_size)
    return report
