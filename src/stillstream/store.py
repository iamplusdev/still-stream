# -*- coding: utf-8 -*-
"""任务库：SQLite 记录专辑与章节状态，重启后接着下。

设计原则：
- **状态机在库里，不在内存**。挂服务器跑几万集，断电/重启是常态，
  「已下载」必须落盘，否则每次都从第 1 集重来。
- 章节用 `INSERT OR IGNORE` 同步：专辑更新只新增，不覆盖已 done 的状态。
- 一个 track_id 一行（喜马拉雅同一集可能属于多个专辑，但音频是同一份）。
"""
from __future__ import annotations

import sqlite3
import threading
import time
from dataclasses import dataclass
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS album (
    album_id   TEXT PRIMARY KEY,
    title      TEXT DEFAULT '',
    author     TEXT DEFAULT '',
    narrator   TEXT DEFAULT '',
    cover_url  TEXT DEFAULT '',
    total      INTEGER DEFAULT 0,
    synced_at  REAL,
    started_at REAL,
    updated_at REAL
);

CREATE TABLE IF NOT EXISTS track (
    track_id   TEXT PRIMARY KEY,
    album_id   TEXT NOT NULL,
    idx        INTEGER NOT NULL,
    title      TEXT NOT NULL DEFAULT '',
    state      TEXT NOT NULL DEFAULT 'pending',
    qtype      TEXT DEFAULT '',
    bitrate    INTEGER DEFAULT 0,
    file_size  INTEGER DEFAULT 0,
    path       TEXT DEFAULT '',
    tries      INTEGER DEFAULT 0,
    note       TEXT DEFAULT '',
    updated_at REAL
);

CREATE INDEX IF NOT EXISTS ix_track_album ON track(album_id, state, idx);
CREATE INDEX IF NOT EXISTS ix_track_state ON track(state);

CREATE TABLE IF NOT EXISTS job (
    album_id   TEXT PRIMARY KEY,
    title      TEXT DEFAULT '',
    folder     TEXT DEFAULT '',
    state      TEXT NOT NULL DEFAULT 'pending',
    order_no   INTEGER NOT NULL DEFAULT 0,
    note       TEXT DEFAULT '',
    created_at REAL,
    updated_at REAL,
    started_at REAL,
    finished_at REAL
);

CREATE INDEX IF NOT EXISTS ix_job_state ON job(state, order_no);

-- 进程级的零碎状态（比如「上次是暂停还是停止」）。放库里而不是内存：
-- 容器重启后要能知道用户上次是主动喊停的，别自己又开跑。
CREATE TABLE IF NOT EXISTS kv (
    k TEXT PRIMARY KEY,
    v TEXT DEFAULT ''
);
"""

# pending → 待下；done → 已落地；failed → 可重试失败；forbidden → 无权限，别重试
STATES = ("pending", "done", "failed", "forbidden", "skipped")

# 任务状态：pending 排队 / running 正在跑 / paused 用户暂停 / done 全部完成
# failed 跑完但有失败集（可继续）；只有 paused 会被下载循环实时响应
JOB_STATES = ("pending", "running", "paused", "done", "failed")


@dataclass
class TrackRow:
    track_id: str
    album_id: str
    idx: int
    title: str
    state: str
    qtype: str = ""
    bitrate: int = 0
    file_size: int = 0
    path: str = ""
    tries: int = 0
    note: str = ""
    updated_at: float = 0.0


# 建表 / 迁移每个库文件在进程内只做一次。Web 每两秒轮询一次，每个请求都
# 新开一个 Store；原先每次连接都跑 PRAGMA journal_mode + executescript +
# 迁移，纯白耗，还跟下载线程的写入抢 schema 锁。路径 + 文件状态（不存在 /
# 0 字节 / 被删后重建）变了才重新初始化，测试里删库重来也不会误判。
_SCHEMA_READY: set[str] = set()
_SCHEMA_LOCK = threading.Lock()


class Store:
    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        key = str(self.path.resolve())
        try:
            fresh = not self.path.exists() or self.path.stat().st_size == 0
        except OSError:
            fresh = True
        need_init = fresh or key not in _SCHEMA_READY
        self._conn = sqlite3.connect(str(self.path), timeout=15)
        self._conn.row_factory = sqlite3.Row
        if need_init:
            with _SCHEMA_LOCK:
                self._conn.execute("PRAGMA journal_mode=WAL")
                self._conn.executescript(SCHEMA)
                self._migrate()
                self._conn.commit()
                _SCHEMA_READY.add(key)

    def _migrate(self) -> None:
        """老库补列。`CREATE TABLE IF NOT EXISTS` 不会给已存在的表加字段，
        而用户手里的 tasks.db 里已经有几万条记录，不能靠重建。"""
        for table, column, decl in (("album", "synced_at", "REAL"),):
            cols = {r["name"] for r in
                    self._conn.execute(f"PRAGMA table_info({table})")}
            if column not in cols:
                self._conn.execute(
                    f"ALTER TABLE {table} ADD COLUMN {column} {decl}")

    def close(self) -> None:
        self._conn.commit()
        self._conn.close()

    def __enter__(self) -> "Store":
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    # ---- 专辑 ----
    def upsert_album(self, album_id: str, *, title: str = "", author: str = "",
                     narrator: str = "", cover_url: str = "", total: int = 0) -> None:
        now = time.time()
        self._conn.execute(
            """INSERT INTO album (album_id, title, author, narrator, cover_url,
                                  total, started_at, updated_at)
               VALUES (?,?,?,?,?,?,?,?)
               ON CONFLICT(album_id) DO UPDATE SET
                   title=excluded.title,
                   author=CASE WHEN excluded.author<>'' THEN excluded.author
                               ELSE album.author END,
                   narrator=CASE WHEN excluded.narrator<>'' THEN excluded.narrator
                                 ELSE album.narrator END,
                   cover_url=CASE WHEN excluded.cover_url<>'' THEN excluded.cover_url
                                  ELSE album.cover_url END,
                   total=MAX(album.total, excluded.total),
                   updated_at=excluded.updated_at""",
            (album_id, title, author, narrator, cover_url, total, now, now))
        self._conn.commit()

    def album(self, album_id: str) -> dict | None:
        row = self._conn.execute(
            "SELECT * FROM album WHERE album_id=?", (album_id,)).fetchone()
        return dict(row) if row else None

    def mark_synced(self, album_id: str) -> None:
        """记一次章节列表刷新时间，给「同一专辑 N 分钟才刷一次」用。"""
        self._conn.execute("UPDATE album SET synced_at=? WHERE album_id=?",
                           (time.time(), album_id))
        self._conn.commit()

    # ---- 章节 ----
    def sync_tracks(self, album_id: str, tracks) -> int:
        """插入新章节；已存在的保持原状态（关键：不覆盖 done）。"""
        now = time.time()
        rows = [(str(t.track_id), album_id, int(t.index), str(t.title), now)
                for t in tracks]
        before = self._conn.total_changes
        self._conn.executemany(
            """INSERT OR IGNORE INTO track
                   (track_id, album_id, idx, title, state, updated_at)
               VALUES (?,?,?,?,'pending',?)""", rows)
        self._conn.commit()
        return self._conn.total_changes - before

    def pending(self, album_id: str, *, limit: int | None = None,
                include_failed: bool = True) -> list[TrackRow]:
        states = ("pending", "failed") if include_failed else ("pending",)
        marks = ",".join("?" * len(states))
        sql = (f"SELECT * FROM track WHERE album_id=? AND state IN ({marks}) "
               "ORDER BY idx")
        args: list = [album_id, *states]
        if limit:
            sql += " LIMIT ?"
            args.append(int(limit))
        return [TrackRow(**dict(r)) for r in self._conn.execute(sql, args)]

    def all_tracks(self, album_id: str) -> list[TrackRow]:
        rows = self._conn.execute(
            "SELECT * FROM track WHERE album_id=? ORDER BY idx", (album_id,))
        return [TrackRow(**dict(r)) for r in rows]

    def mark(self, track_id: str, state: str, *, path: str | None = None,
             qtype: str | None = None, bitrate: int | None = None,
             file_size: int | None = None, note: str | None = None,
             bump_tries: bool = False) -> None:
        if state not in STATES:
            raise ValueError(f"未知状态: {state}")
        sets = ["state=?", "updated_at=?"]
        args: list = [state, time.time()]
        for name, value in (("path", path), ("qtype", qtype),
                            ("bitrate", bitrate), ("file_size", file_size),
                            ("note", note)):
            if value is not None:
                sets.append(f"{name}=?")
                args.append(value)
        if bump_tries:
            sets.append("tries=tries+1")
        args.append(track_id)
        self._conn.execute(f"UPDATE track SET {', '.join(sets)} WHERE track_id=?",
                           args)
        self._conn.commit()

    def reopen(self, track_ids) -> int:
        """把若干集退回 `pending`，并清空路径与重试计数。

        专门给「状态说 done、文件却不在」那种集用（被删、被移走、换了硬盘
        盘符）。它不是普通的 requeue：requeue 按**状态**批量放回，而这里
        要按**具体哪几集**放回——同一张专辑里绝大多数集的文件好端端躺着，
        全放回等于重下几千集。
        """
        ids = [str(t) for t in track_ids]
        if not ids:
            return 0
        marks = ",".join("?" * len(ids))
        cur = self._conn.execute(
            f"UPDATE track SET state='pending', path=NULL, file_size=NULL, "
            f"note='', tries=0, updated_at=? WHERE track_id IN ({marks})",
            [time.time(), *ids])
        self._conn.commit()
        return cur.rowcount

    def track(self, track_id: str) -> TrackRow | None:
        row = self._conn.execute(
            "SELECT * FROM track WHERE track_id=?", (str(track_id),)).fetchone()
        return TrackRow(**dict(row)) if row else None

    def tracks(self, album_id: str, states: tuple[str, ...] | None = None,
               *, limit: int = 200, offset: int = 0) -> list[TrackRow]:
        """某专辑的章节，按集号排；`states` 为空取全部。

        抽屉里看的是「哪几集出事」，所以按 idx 排而不是按更新时间——
        失败集散落在一本书各处，乱序等于让用户自己找。
        """
        sql = "SELECT * FROM track WHERE album_id=?"
        args: list = [album_id]
        if states:
            sql += f" AND state IN ({','.join('?' * len(states))})"
            args.extend(states)
        sql += " ORDER BY idx LIMIT ? OFFSET ?"
        args.extend([max(1, int(limit)), max(0, int(offset))])
        return [TrackRow(**dict(r)) for r in self._conn.execute(sql, args)]

    def count_tracks(self, album_id: str,
                     states: tuple[str, ...] | None = None) -> int:
        """`tracks()` 的匹配总数：`limit` 截断时界面要能说「还有多少没列出」。"""
        sql = "SELECT COUNT(*) AS n FROM track WHERE album_id=?"
        args: list = [album_id]
        if states:
            sql += f" AND state IN ({','.join('?' * len(states))})"
            args.extend(states)
        row = self._conn.execute(sql, args).fetchone()
        return int(row["n"] if row else 0)

    def retry_track(self, track_id: str) -> bool:
        """单集重排：清掉重试计数放回待下载。

        只动这一集。整本 `requeue` 会把同专辑其它集的 `tries` 也清零，
        对「555 集里只有 3 集卡住」的书是灾难——那 552 集要重下一遍。
        `path`/`file_size` 一并清空：它们描述的是上一次的落地结果，留着
        会让界面显示一个并不存在的文件。
        """
        cur = self._conn.execute(
            "UPDATE track SET state='pending', tries=0, note='', "
            "path=NULL, file_size=NULL, updated_at=? WHERE track_id=?",
            (time.time(), str(track_id)))
        self._conn.commit()
        return cur.rowcount > 0

    # ---- 统计 ----
    def counts(self, album_id: str) -> dict[str, int]:
        rows = self._conn.execute(
            "SELECT state, COUNT(*) AS n FROM track WHERE album_id=? "
            "GROUP BY state", (album_id,))
        counts = {s: 0 for s in STATES}
        for r in rows:
            counts[r["state"]] = r["n"]
        return counts

    def requeue(self, album_id: str, state: str = "failed", *,
                reset_tries: bool = True, max_tries: int = 3) -> int:
        """把某专辑里处于 `state` 的章节放回 pending。

        `reset_tries=False` 用于「全局开始」：只给还没撞满上限的失败集
        剩下的次数，不清零。否则每点一次开始就会把死链重新锤满
        MAX_TRIES 遍。
        """
        if reset_tries:
            cur = self._conn.execute(
                "UPDATE track SET state='pending', note='', tries=0 "
                "WHERE album_id=? AND state=?", (album_id, state))
        else:
            cur = self._conn.execute(
                "UPDATE track SET state='pending', note='' "
                "WHERE album_id=? AND state=? AND tries < ?",
                (album_id, state, int(max_tries)))
        self._conn.commit()
        return cur.rowcount

    # ---- 任务队列 ----
    def add_job(self, album_id: str, *, title: str = "",
                folder: str = "", total: int = 0) -> bool:
        """加入下载队列；已存在时只更新标题/目录/集数，**不改状态**。

        返回 True 表示新建，False 表示本来就在队列里。一个专辑只允许
        一个任务，重复添加是幂等的——否则同一个专辑会被两个任务抢着下。

        `total` 是识别时拿到的集数：先写进 album 表，列表在第一次同步
        章节之前就能显示「共 N 集 / 待下 N 集」，而不是「待下载 0 集」。
        """
        now = time.time()
        if not title:
            # 已同步过章节的专辑，从 album 表拿书名，免得列表里显示成空
            row = self._conn.execute(
                "SELECT title FROM album WHERE album_id=?", (album_id,)).fetchone()
            if row and row["title"]:
                title = row["title"]
        if title or total:
            self.upsert_album(album_id, title=title, total=int(total or 0))
        # 先查再插：ON CONFLICT 的 UPDATE 也会计入 total_changes，
        # 用 total_changes 判断「是否新建」会把重复添加误判成新建。
        existed = self._conn.execute(
            "SELECT 1 FROM job WHERE album_id=?", (album_id,)).fetchone() is not None
        self._conn.execute(
            """INSERT INTO job (album_id, title, folder, state, order_no,
                               created_at, updated_at)
               VALUES (?,?,?,'pending',
                       (SELECT COALESCE(MAX(order_no),0)+1 FROM job), ?, ?)
               ON CONFLICT(album_id) DO UPDATE SET
                   title=CASE WHEN excluded.title<>'' THEN excluded.title
                              ELSE job.title END,
                   folder=CASE WHEN excluded.folder<>'' THEN excluded.folder
                               ELSE job.folder END,
                   updated_at=excluded.updated_at""",
            (album_id, title, folder, now, now))
        self._conn.commit()
        return not existed

    def job(self, album_id: str) -> dict | None:
        row = self._conn.execute(
            "SELECT * FROM job WHERE album_id=?", (album_id,)).fetchone()
        return dict(row) if row else None

    def job_state(self, album_id: str) -> str | None:
        row = self._conn.execute(
            "SELECT state FROM job WHERE album_id=?", (album_id,)).fetchone()
        return row["state"] if row else None

    def jobs(self, states: tuple[str, ...] | None = None) -> list[dict]:
        """任务列表，附带进度；按入队顺序。书名缺失时回落到 album 表。

        `track_count` 优先数章节表；一张还没同步过章节的专辑（刚识别完
        就入队）退回 album.total，列表才不会显示成「0 集」。
        """
        sql = ("SELECT j.album_id, "
               "  COALESCE(NULLIF(j.title,''), a.title, '') AS title, "
               # 作者/演播/封面本来只服务识别卡与归档，任务列表要用就得一起带出来：
               # 封面缩略图是任务卡的识别锚点，作者行让「同名专辑」不至于认错。
               "  COALESCE(a.author, '') AS author, "
               "  COALESCE(a.narrator, '') AS narrator, "
               "  COALESCE(a.cover_url, '') AS cover_url, "
               "  j.folder, j.state, j.order_no, j.note, "
               "  j.created_at, j.updated_at, j.started_at, j.finished_at, "
               "  COALESCE(NULLIF((SELECT COUNT(*) FROM track t "
               "      WHERE t.album_id=j.album_id), 0), a.total, 0) "
               "      AS track_count, "
               "  (SELECT COUNT(*) FROM track t WHERE t.album_id=j.album_id "
               "      AND t.state='done') AS done_count, "
               "  (SELECT COUNT(*) FROM track t WHERE t.album_id=j.album_id "
               "      AND t.state='forbidden') AS forbidden_count, "
               # 失败集数：任务卡上的「N 集失败」入口靠它。没有这一列，
               # 用户只知道「这本书 98%」却不知道有 3 集已经放弃了。
               "  (SELECT COUNT(*) FROM track t WHERE t.album_id=j.album_id "
               "      AND t.state='failed') AS failed_count, "
               # 已落地体积 / 平均每集体积：任务卡显示「剩余约 x GB」、
               # 总览估算还要下多久都靠它，避免前端自己循环查几百次库。
               "  (SELECT COALESCE(SUM(t.file_size),0) FROM track t "
               "      WHERE t.album_id=j.album_id AND t.state='done') "
               "      AS done_size, "
               "  (SELECT COALESCE(AVG(t.file_size),0) FROM track t "
               "      WHERE t.album_id=j.album_id AND t.state='done' "
               "        AND t.file_size>0) AS avg_size "
               "FROM job j LEFT JOIN album a ON a.album_id=j.album_id")
        args: list = []
        if states:
            sql += f" WHERE j.state IN ({','.join('?' * len(states))})"
            args.extend(states)
        sql += " ORDER BY j.order_no"
        return [dict(r) for r in self._conn.execute(sql, args)]

    def move_job_front(self, album_id: str) -> bool:
        """把任务挪到队首：单任务「开始」在别人正跑时用它插队。

        不改状态，只动 `order_no`。用 MIN-1 而不是重排全表——重排要写
        每一行、还要处理并发，而顺序只需要「比所有都小」。
        """
        row = self._conn.execute(
            "SELECT MIN(order_no) AS m FROM job WHERE album_id<>?",
            (album_id,)).fetchone()
        front = (row["m"] if row and row["m"] is not None else 0) - 1
        cur = self._conn.execute(
            "UPDATE job SET order_no=?, updated_at=? WHERE album_id=?",
            (front, time.time(), album_id))
        self._conn.commit()
        return cur.rowcount > 0

    # ---- 队列顺序 ----
    # 用户要能手工决定「先下哪本」。顺序只存在 `order_no` 一列里，排序
    # 结果是全量重排——不做「交换两行的 order_no」，因为那样遇到重复
    # 值（老库里有大量 order_no=0）就排不动，而全量重写一次最多几十行。
    JOB_ORDER = ("top", "up", "down", "bottom")

    def ordered_job_ids(self) -> list[str]:
        rows = self._conn.execute(
            "SELECT album_id FROM job ORDER BY order_no, created_at, album_id")
        return [r["album_id"] for r in rows]

    def apply_job_order(self, ids: list[str]) -> int:
        """按给定顺序重写 `order_no`，返回真正改动的行数。

        只认库里已有的 album_id：前端传来的列表里若混进了已删除的任务
        （另一个标签页刚删的），跳过而不是插一条幽灵行。
        """
        known = set(self.ordered_job_ids())
        keep = [str(i) for i in ids if str(i) in known]
        if not keep:
            return 0
        # 没被列出来的任务接在后面，保持它们原来的相对顺序
        rest = [i for i in self.ordered_job_ids() if i not in set(keep)]
        final = keep + rest
        now = time.time()
        self._conn.executemany(
            "UPDATE job SET order_no=?, updated_at=? WHERE album_id=?",
            [(n, now, aid) for n, aid in enumerate(final)])
        self._conn.commit()
        return len(final)

    def move_job(self, album_id: str, to: str) -> bool:
        """把任务挪到 `top` / `up` / `down` / `bottom`。"""
        if to not in self.JOB_ORDER:
            raise ValueError(f"未知方向: {to}")
        ids = self.ordered_job_ids()
        if album_id not in ids:
            return False
        i = ids.index(album_id)
        if to == "top":
            j = 0
        elif to == "bottom":
            j = len(ids) - 1
        elif to == "up":
            j = max(0, i - 1)
        else:
            j = min(len(ids) - 1, i + 1)
        if i == j:
            return False
        ids.pop(i)
        ids.insert(j, album_id)
        self.apply_job_order(ids)
        return True

    def next_job(self, states: tuple[str, ...] = ("pending",),
                 exclude: set[str] | None = None) -> dict | None:
        """按入队顺序取下一个任务；`exclude` 里的专辑本次跳过。

        `--limit` 跑完的专辑会回到 pending（还有集没轮到，不算失败），
        如果循环不带 exclude，同一轮里会立刻把它再捡起来，变成死循环。
        """
        marks = ",".join("?" * len(states))
        sql = f"SELECT * FROM job WHERE state IN ({marks})"
        args: list = list(states)
        if exclude:
            sql += f" AND album_id NOT IN ({','.join('?' * len(exclude))})"
            args.extend(exclude)
        sql += " ORDER BY order_no LIMIT 1"
        row = self._conn.execute(sql, args).fetchone()
        return dict(row) if row else None

    def set_job_state(self, album_id: str, state: str, *,
                      note: str | None = None, title: str | None = None,
                      folder: str | None = None) -> None:
        if state not in JOB_STATES:
            raise ValueError(f"未知任务状态: {state}")
        now = time.time()
        sets = ["state=?", "updated_at=?"]
        args: list = [state, now]
        if state == "running":
            sets.append("started_at=COALESCE(started_at, ?)")
            args.append(now)
        if state in ("done", "failed"):
            sets.append("finished_at=?")
            args.append(now)
        if note is not None:
            sets.append("note=?")
            args.append(note)
        if title is not None:
            sets.append("title=?")
            args.append(title)
        if folder is not None:
            sets.append("folder=?")
            args.append(folder)
        args.append(album_id)
        self._conn.execute(
            f"UPDATE job SET {', '.join(sets)} WHERE album_id=?", args)
        self._conn.commit()

    def recorded_paths(self, album_id: str) -> list[str]:
        rows = self._conn.execute(
            "SELECT path FROM track WHERE album_id=? AND path<>''",
            (album_id,)).fetchall()
        return [r["path"] for r in rows]

    def delete_job(self, album_id: str) -> tuple[int, list[str]]:
        """删除任务及其章节记录，返回 (章节数, 已落地文件路径)。

        只删库，不删文件——是否连文件一起删由调用方决定，且必须显式确认。
        """
        rows = self._conn.execute(
            "SELECT path FROM track WHERE album_id=? AND path<>''",
            (album_id,)).fetchall()
        paths = [r["path"] for r in rows]
        n = self._conn.execute("DELETE FROM track WHERE album_id=?",
                               (album_id,)).rowcount
        self._conn.execute("DELETE FROM album WHERE album_id=?", (album_id,))
        self._conn.execute("DELETE FROM job WHERE album_id=?", (album_id,))
        self._conn.commit()
        return n, paths

    def all_tracks_for_dir(self, album_dir) -> list[TrackRow]:
        """某个目录下的章节（改名后同步 path 用）。"""
        rows = self._conn.execute(
            "SELECT * FROM track WHERE path LIKE ? ORDER BY idx",
            (f"{album_dir}%",))
        return [TrackRow(**dict(r)) for r in rows]

    # ---- 杂项状态 ----
    def set_flag(self, key: str, value: str) -> None:
        self._conn.execute(
            "INSERT INTO kv (k, v) VALUES (?, ?) "
            "ON CONFLICT(k) DO UPDATE SET v=excluded.v", (key, str(value)))
        self._conn.commit()

    def get_flag(self, key: str, default: str = "") -> str:
        row = self._conn.execute("SELECT v FROM kv WHERE k=?", (key,)).fetchone()
        return row["v"] if row and row["v"] is not None else default

    # ---- 风控闸门 ----
    # 存在库里而不是内存里：`loop` 模式和命令行都是每次新进程，
    # 记住闸门才叫退避，否则重启即重置，等于没有。
    def risk_trip_until(self) -> float:
        try:
            return float(self.get_flag("risk_trip_until") or 0.0)
        except (TypeError, ValueError):
            return 0.0

    def set_risk_trip_until(self, ts: float) -> None:
        self.set_flag("risk_trip_until", f"{max(0.0, float(ts)):.0f}" if ts > 0 else "")

    def recover_risk_tracks(self) -> int:
        """把「因风控被记成失败」的集放回队列，tries 清零。

        风控是账号/IP 级的全局条件，跟这一集的链接好不好没有关系。
        早先的版本命中风控时 `bump_tries=True`，把单集的重试次数烧光；
        撞满 MAX_TRIES 之后每轮都被「累计失败 3 次，跳过」挡在门外，
        而这些集其实一次都没真正下过。这里是**修数据**，不是策略，
        所以两个外壳都无条件跑，且天然幂等。
        """
        cur = self._conn.execute(
            "UPDATE track SET state='pending', note='', tries=0 "
            "WHERE state='failed' AND note LIKE '%风控%'")
        self._conn.commit()
        return cur.rowcount
