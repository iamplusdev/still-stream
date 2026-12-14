"""暂存区余量守卫。

盘满不是「这一集下不动」，是**整台都下不了**：音频写不进去，SQLite 的
commit 也会失败。以前的处置链路是这样的——`OSError(ENOSPC)` 从下载循环一路
冒到 Web 外壳的通用 `except Exception` → 整轮中止 → `_heal_running_jobs()`
把 running 退回 pending → 30 分钟后自动调度又跑一遍 → 盘还是满的。日志里
只有一句「本轮异常：OSError」，用户看到的是「全都下不动」，还得自己去猜。

所以这里只做一件事：**在下手之前先问一句「还有地方写吗」**。判定必须便宜
（一次 `statvfs`，两个系统调用，每 20 集问一次也不到 1 毫秒），而且
**测不出来就不拦**——目录还没建、权限不足、平台不支持，一律当「不知道」，
宁可不拦，也不能因为量不出空间把下载停了。
"""

from __future__ import annotations

import errno
import shutil
from dataclasses import dataclass
from pathlib import Path

# 默认下限（GB）。一集 192k 大约 5~12 MB，2 GB 够下几百集，也够跑完一轮
# 「先落暂存区、整本再入库」的收尾动作——收尾要在同一挂载上做 rename，
# 空间不足时那一步同样会失败。
FREE_FLOOR_GB = 2.0

_GB = 1024 ** 3


def _size(n: int) -> str:
    """字节说成人话。日志里 `1258291` 没人愿意自己换算。

    100 MB 以下留一位小数：盘快满的时候「还剩 1 MB」和「还剩 1.2 MB」
    是两回事，而人正是靠这个决定要不要马上去清。
    """
    if n >= _GB:
        return f"{n / _GB:.1f} GB"
    if n >= 1024 * 1024:
        mb = n / (1024 * 1024)
        return f"{mb:.0f} MB" if mb >= 100 else f"{mb:.1f} MB"
    return f"{n / 1024:.0f} KB"


def _fmt_floor(gb: float) -> str:
    return f"{gb:g} GB"


def _existing(path: Path) -> Path | None:
    """找到第一个真正存在的祖先目录。

    暂存区在第一次下载之前是不存在的，`disk_usage()` 会直接抛
    `FileNotFoundError`；沿着父目录往上找，量的是**将来要写进去的那个
    分区**，不是别处。
    """
    for candidate in (path, *path.parents):
        try:
            if candidate.exists():
                return candidate
        except OSError:       # 路径本身不可访问（权限/超长/坏字符）
            return None
    return None


@dataclass(frozen=True)
class Disk:
    """某个目录所在分区的余量快照。`total == 0` 表示「测不出来」。"""

    path: Path
    total: int = 0
    free: int = 0
    floor_gb: float = FREE_FLOOR_GB

    @property
    def known(self) -> bool:
        return self.total > 0

    @property
    def floor(self) -> int:
        return int(max(self.floor_gb, 0) * _GB)

    @property
    def ok(self) -> bool:
        """能不能继续写。

        三件事都不拦：没设下限（0）、量不出来、余量够。
        """
        if self.floor <= 0 or not self.known:
            return True
        return self.free >= self.floor

    @property
    def used_pct(self) -> int:
        if not self.known:
            return 0
        return round((1 - self.free / self.total) * 100)

    def brief(self) -> str:
        """一句话结论（任务备注 / 停止原因）。够用时返回空串。"""
        if self.ok:
            return ""
        return (f"磁盘不足：{self.path} 只剩 {_size(self.free)}，"
                f"至少留 {_fmt_floor(self.floor_gb)}")

    def line(self) -> str:
        """给 doctor / 设置页的一行。"""
        if not self.known:
            return f"{self.path}（余量测不出）"
        text = f"剩余 {_size(self.free)} / {_size(self.total)}（已用 {self.used_pct}%）"
        if self.floor > 0:
            text += f"，下限 {_fmt_floor(self.floor_gb)}"
        return f"{self.path}  {text}"


def check(path: str | Path, floor_gb: float = FREE_FLOOR_GB) -> Disk:
    """量一下 `path` 所在分区还剩多少。任何异常都退化成「不知道」。"""
    target = Path(path)
    probe = _existing(target)
    if probe is None:
        return Disk(path=target, floor_gb=floor_gb)
    try:
        usage = shutil.disk_usage(probe)
    except OSError:
        return Disk(path=target, floor_gb=floor_gb)
    return Disk(path=target, total=usage.total, free=usage.free, floor_gb=floor_gb)


_SPACE_HINTS = ("no space left on device", "disk is full", "not enough space",
                "disk full", "no space left")


def is_full(err: BaseException) -> bool:
    """这个异常是不是「写不进去」。

    两种情况都要认：

    - `ENOSPC`（磁盘满）/ `EDQUOT`（配额用完，NAS 上很常见，症状一样：
      写到一半突然失败）。Windows 没有 EDQUOT，用 getattr 兜住。
    - SQLite 的 `database or disk is full`。它是 `sqlite3.OperationalError`，
      **不是** `OSError`，也没有 errno——只看 errno 会漏掉「下完了但记不上账」
      这一半，而它比下不动更难查（文件在，库说没有）。

    所以除了 errno，还按文案兜一层。宁可错认一次（把某个未知异常当成盘满，
    结果是「停在集边界、不扣次数」），也不要让盘满从这两条路漏过去。
    """
    if isinstance(err, OSError):
        quota = getattr(errno, "EDQUOT", None)
        if err.errno in ({errno.ENOSPC} | ({quota} if quota else set())):
            return True
    text = str(err).lower()
    return any(hint in text for hint in _SPACE_HINTS)
