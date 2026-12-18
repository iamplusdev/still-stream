# -*- coding: utf-8 -*-
"""JSON 接口层：路由、参数校验、落库与网络请求。

「拼成前端要的形状」在 `view.py` 里——那边没有一次 IO，同一份渲染逻辑被
`/api/board`、`/api/state`、`/api/jobs`、`/api/settings` 四条路由共用。
这个文件只负责「读什么、写成什么、写坏了回什么」，所以改接口行为只要看这里，
改字段含义只要看 `view.py`。

前端只认三件事：任务列表现状、配额还剩多少、现在在下哪一集。
所有写操作都收敛成「改哪几个字段」，避免把 CLI 的一堆参数搬进浏览器。
"""
from __future__ import annotations

import base64
import binascii
import time
import zlib
from pathlib import Path

from .. import __version__, platform
from .. import update as update_mod
from ..adapters.catalog import _abs_url, _dig, fetch_album_meta
from ..adapters.client_cookie import (ClientCookieError, cookie_from_db,
                                      cookie_from_upload, find_client_db)
from ..adapters.cookies import (is_logged_in, load_cookies_from_config,
                                to_header)
from ..adapters.source_pc import PcSource
from ..config import config_write_path, load_config, patch_config
from ..disk import check as disk_check
from ..domain.models import AlbumMeta, parse_album_id
from ..library import meta_from_store, scan_gaps
from ..maintenance import renumber_album
from ..naming import album_folder, book_name, safe_name
from ..net import HttpClient
from ..notify import DEFAULT_BODY as DEFAULT_NOTIFY_BODY, Notifier, NotifyError
from ..notify import validate as validate_notify
from ..runner import MAX_TRIES
from ..schedule import normalize_window, parse_window
from ..store import STATES, Store
from .view import (JOB_LABEL, TRACK_PAGE, eff_rate, mask, render_jobs,
                   render_settings, render_state, render_tracks)

# 允许前端改的项。白名单而不是黑名单：漏写一个字段最多是「改不了」，
# 反过来则可能让浏览器把 device_info 之类的敏感路径写坏。
QUALITY_CHOICES = ("high", "standard", "low")


def _num(raw, default: float, *, lo: float, hi: float) -> float:
    try:
        v = float(raw)
    except (TypeError, ValueError):
        return default
    return max(lo, min(hi, v))


def _within(path: Path, roots: list[Path]) -> bool:
    """`path` 是否落在 `roots` 之一里面（都解析成真实路径再比）。"""
    try:
        resolved = path.resolve()
    except OSError:
        return False
    for root in roots:
        try:
            resolved.relative_to(root.resolve())
            return True
        except (ValueError, OSError):
            continue
    return False


def _file_roots(cfg) -> list[Path]:
    """允许 Web 删文件的范围：媒体库、工作目录、数据目录。

    库里记的 `track.path` 是历史值：换过 `library_dir`、库被外部写过、
    甚至手改过数据库，都可能让一条路径指到这三个目录之外。删之前必须
    过一遍白名单，否则「不小心删任务」会把别处的文件带走。
    """
    roots = []
    for p in (cfg.library_dir, cfg.staging_dir or cfg.data_dir / "staging",
              cfg.data_dir):
        if p:
            roots.append(Path(p))
    return roots


def _clear_parts(cfg, store, row) -> list[str]:
    """删掉这一集残留的 `.part`，返回删掉的文件名。

    只在 `job.folder` 指向的暂存目录里找。**不能**按 `track.path` 推导：
    失败的集根本没有 path（那一列只有下成功时才写）。集号按文件名开头
    的数字认，不比对完整标题——断点可能是改名之前的旧标题留下的。
    """
    job = store.job(row.album_id) or {}
    folder = str(job.get("folder") or "").strip()
    if not folder:
        return []
    root = Path(cfg.staging_dir or Path(cfg.data_dir) / "staging")
    album_dir = root / folder
    roots = _file_roots(cfg)
    if not album_dir.is_dir() or not _within(album_dir, roots):
        return []
    removed: list[str] = []
    for part in album_dir.rglob("*.part"):
        head = part.name.split(" ")[0].split(".")[0]
        if not head.isdigit() or int(head) != int(row.idx):
            continue
        if not _within(part, roots):
            continue
        try:
            part.unlink()
        except OSError:
            continue
        removed.append(part.name)
    return removed


def _disk_snapshot(cfg) -> dict:
    """暂存区余量（设置页 / 体检卡用）。

    量不出来就 `known=False`，页面显示「测不出」而不是 0——0 会让人以为
    盘真的空了，而它可能只是目录还没建、或者权限不够。
    """
    gb = 1024 ** 3
    staging = cfg.staging_dir or Path(cfg.data_dir) / "staging"
    d = disk_check(staging, cfg.min_free_gb)
    return {
        "path": str(d.path),
        "known": d.known,
        "ok": d.ok,
        "free_gb": round(d.free / gb, 1) if d.known else None,
        "total_gb": round(d.total / gb, 1) if d.known else None,
        "used_pct": d.used_pct,
        "text": d.line(),
    }


def _db_stamp(path: Path) -> int:
    """任务库的廉价指纹：主库 + WAL 的 mtime/大小。

    WAL 模式下新写入先落在 `-wal` 上，只看主库会漏掉刚下的那几集；两个
    都看才能在「网页开着、命令行在容器里下」这种场景下及时看到变化。
    """
    out = 0
    for p in (path, path.with_name(path.name + "-wal")):
        try:
            s = p.stat()
        except OSError:
            continue
        out = (out * 1000003 + int(s.st_mtime_ns)) ^ int(s.st_size)
    return out


def _config_stamp(path: str | Path) -> int:
    """配置文件指纹：改了每小时上限 / 音质后，rev 必须变一次。

    原先 rev 只看库与日志，设置页保存后 `reload()` 拿到 `unchanged: true`，
    首页的 ETA、集速、本小时上限整段不刷新，直到下一次下载动作才更新。
    """
    try:
        st = Path(path).stat()
    except OSError:
        return 0
    return hash((int(st.st_mtime_ns), int(st.st_size))) & 0x7FFFFFFF


class Api:
    # 识别结果的复用时间：识别完想一会儿再点「加入队列」是常态，
    # 五分钟足够，过期就重新查，免得拿隔夜的集数。
    PROBE_TTL = 300.0

    def __init__(self, worker, config_path: str | Path | None = None):
        self.worker = worker
        self.config_path = str(config_path or worker.config_path
                              or config_write_path())
        # 刚识别过的专辑元信息：加入队列时直接复用。批量粘 10 个专辑就是
        # 10 次请求而不是 20 次，而「识别」这一步本来就查过。
        self._probe_cache: dict[str, tuple[float, object]] = {}
        # 最近一次 Cookie 校验结果（设置页展示用）；换 Cookie 后清空。
        self._cookie_status: dict | None = None
        # 版本检查缓存：{ts, data}
        self._update_cache: dict = {}

    # ---- 基础 ----
    def cfg(self):
        return load_config(self.config_path)

    def store(self) -> Store:
        cfg = self.cfg()
        return Store(cfg.data_dir / "tasks.db")

    # ---- 路由 ----
    def get(self, path: str, query: dict) -> tuple[int, object]:
        if path in ("/api/board", "/api/board/"):
            return self.board(query)
        if path in ("/api/state", "/api/state/"):
            return 200, self.state()
        if path in ("/api/jobs", "/api/jobs/"):
            return 200, {"jobs": self.jobs()}
        if path in ("/api/settings", "/api/settings/"):
            return 200, self.settings()
        if path in ("/api/settings/export", "/api/settings/export/"):
            return self.export_settings()
        if path in ("/api/jobs/export", "/api/jobs/export/"):
            return self.export_jobs()
        if path in ("/api/update", "/api/update/"):
            return self.update_check(query)
        if path in ("/api/search", "/api/search/"):
            return self.search_albums(query)
        if path in ("/api/logs", "/api/logs/"):
            try:
                seq = int(query.get("since", "0") or 0)
            except ValueError:
                seq = 0
            lines, last = self.worker.logs_since(seq)
            return 200, {"lines": lines, "last": last}
        if path.startswith("/api/jobs/") and path.rstrip("/").endswith("/tracks"):
            album_id = path[len("/api/jobs/"):].rstrip("/")
            album_id = album_id[:-len("/tracks")].strip("/")
            return self.job_tracks(album_id, query)
        return 404, {"error": "not found"}

    def post(self, path: str, query: dict, body: dict) -> tuple[int, object]:
        if path in ("/api/probe", "/api/probe/"):
            return self.probe_album(body.get("album_id") or "")
        if path in ("/api/add", "/api/add/"):
            return self.add_album(body.get("album_id") or "")
        if path in ("/api/jobs/order", "/api/jobs/order/"):
            return self.reorder_jobs(body)
        # 必须排在下面那条 `/api/jobs/<id>/<动作>` 之前：rest 里只有一个
        # 路径段时会被当成「按 ID 加专辑」，retry-all 会变成一个专辑 ID。
        if path in ("/api/jobs/retry-all", "/api/jobs/retry-all/"):
            return self.retry_all()
        if path in ("/api/jobs/import", "/api/jobs/import/"):
            return self.import_jobs(body)
        if path in ("/api/settings/import", "/api/settings/import/"):
            return self.import_settings(body)
        if path in ("/api/cookie/verify", "/api/cookie/verify/"):
            return self.cookie_verify()
        if path.startswith("/api/tracks/"):
            rest = path[len("/api/tracks/"):].strip("/")
            parts = rest.split("/")
            if len(parts) == 2 and parts[1] == "retry":
                return self.retry_track(parts[0], body)
            return 404, {"error": "not found"}
        if path.startswith("/api/jobs/"):
            rest = path[len("/api/jobs/"):].strip("/")
            parts = rest.split("/")
            if len(parts) == 2 and parts[1] == "pause":
                return self.set_paused(parts[0], True)
            if len(parts) == 2 and parts[1] == "resume":
                return self.set_paused(parts[0], False)
            if len(parts) == 2 and parts[1] == "start":
                return self.start_job(parts[0])
            if len(parts) == 2 and parts[1] == "retry":
                return self.retry_job(parts[0])
            if len(parts) == 2 and parts[1] == "move":
                to = str(body.get("to") or "top").lower()
                return self.move_job(parts[0], to)
            if len(parts) == 2 and parts[1] == "reconcile":
                return self.reconcile_job(parts[0])
            if len(parts) == 2 and parts[1] == "retry-failed":
                return self.retry_failed_job(parts[0])
            if len(parts) == 2 and parts[1] == "renumber":
                return self.renumber_job(parts[0], body)
            if len(parts) == 1:
                return self.add_album(parts[0])
        if path in ("/api/run", "/api/run/"):
            album_id = body.get("album_id") or None
            if album_id:
                try:
                    album_id = parse_album_id(str(album_id))
                except Exception:      # noqa: BLE001
                    return 400, {"error": "专辑 ID 不合法"}
            raw_limit = body.get("limit")
            # 空 / 0 = 不限；负数、小数、非数字直接拒绝。以前非法值被悄悄
            # 当成不限（或 -5 原样传给 TrackBudget，一轮开跑就说上限用完）。
            if raw_limit in (None, "", 0, "0"):
                limit = None
            else:
                try:
                    limit = int(raw_limit)
                except (TypeError, ValueError):
                    return 400, {"error": "「本次最多」要填 0 或正整数（留空 = 不限）"}
                if limit < 0 or (isinstance(raw_limit, float)
                                 and raw_limit != limit):
                    return 400, {"error": "「本次最多」要填 0 或正整数（留空 = 不限）"}
            # 手动点「开始」是一次明确的人工决定：如果之前拉过风控闸门，
            # 这里清掉（用户多半刚换了 Cookie / 修了 device_info）。
            # 自动调度那条路径不传这个参数，闸门照旧有效。
            ok, message = self.worker.start(album_id, limit, reset_risk=True)
            return (200 if ok else 409), {"ok": ok, "message": message}
        if path in ("/api/pause", "/api/pause/"):
            ok, message = self.worker.pause()
            return (200 if ok else 409), {"ok": ok, "message": message}
        if path in ("/api/stop", "/api/stop/"):
            ok, message = self.worker.stop()
            return (200 if ok else 409), {"ok": ok, "message": message}
        if path in ("/api/settings", "/api/settings/"):
            return self.save_settings(body)
        if path in ("/api/notify/test", "/api/notify/test/"):
            return self.notify_test(body)
        if path in ("/api/cookie/from-client", "/api/cookie/from-client/"):
            return self.cookie_from_client()
        if path in ("/api/cookie/from-db", "/api/cookie/from-db/"):
            return self.cookie_from_uploaded(body)
        return 404, {"error": "not found"}

    def delete(self, path: str, query: dict) -> tuple[int, object]:
        if not path.startswith("/api/jobs/"):
            return 404, {"error": "not found"}
        album_id = path[len("/api/jobs/"):].strip("/")
        if not album_id:
            return 404, {"error": "not found"}
        with_files = str(query.get("with_files", "")) in ("1", "true", "yes")
        yes = str(query.get("yes", "")) in ("1", "true", "yes")
        return self.remove_job(album_id, with_files=with_files, yes=yes)

    # ---- 读 ----
    def _snapshot(self) -> tuple[object, list[dict]]:
        """一次轮询只读一次配置、只开一次库。

        原先 `/api/state` 与 `/api/jobs` 各来一遍：配置 TOML 解析两次、
        SQLite 连接两次、`jobs()` 的三连子查询 COUNT 算两次，而前端两秒
        就轮一次。合成快照后这些各降一半。
        """
        cfg = self.cfg()
        store = self.store()
        try:
            rows = store.jobs()
        finally:
            store.close()
        return cfg, rows

    def board(self, query: dict) -> tuple[int, object]:
        """轮询专用：状态 + 任务 + 日志 + 版本号，一次给全。

        `rev` 是「这份数据有没有变」的廉价指纹（库文件 + 日志序号 + 线程
        当前位置）。前端把上次的 rev 带回来，没变就只回一个空壳，省掉
        重建 DOM 的那些开销，也避免每两秒把任务列表整块重画导致的闪烁。
        """
        cfg, rows = self._snapshot()
        # 只取一次线程状态：rev 与 payload 必须基于同一份快照，否则两次读取
        # 之间线程状态变化时，前端可能拿到「rev 是新的、内容是旧的」。
        st = self.worker.status()
        disk = _disk_snapshot(cfg)
        rev = self._rev(cfg, rows, st, disk)
        try:
            client_rev = int(query.get("rev", "-1") or -1)
        except ValueError:
            client_rev = -1
        if client_rev == rev:
            return 200, {"rev": rev, "unchanged": True}

        state = render_state(cfg, rows, worker_status=st,
                             config_path=self.config_path)
        # 磁盘余量只在设置页要算一次 statvfs；任务页要在「快满了 / 已低于下限」
        # 时提示「腾出多少空间可继续」，并进这里一起带下去。
        state["disk"] = disk
        payload = {
            "rev": rev,
            "state": state,
            # 把已经取到的线程状态传进去，省掉一次 worker.status()——
            # 两处各查一次的话，「有没有在下」这件事可能读到两个时刻
            "jobs": render_jobs(cfg, rows, running=bool(st.get("running"))),
        }
        if "since" in query:
            try:
                seq = int(query.get("since", "0") or 0)
            except ValueError:
                seq = 0
            lines, last = self.worker.logs_since(seq)
            payload["logs"] = {"lines": lines, "last": last}
        return 200, payload

    def _rev(self, cfg, rows: list[dict], st: dict | None = None,
             disk: dict | None = None) -> int:
        if st is None:
            st = self.worker.status()
        cur = st.get("current") or {}
        quota = st.get("quota") or {}
        budget = st.get("budget") or {}
        schedule = st.get("schedule") or {}
        disk_key = None
        if disk is None:
            disk = _disk_snapshot(cfg)
        if disk.get("known"):
            disk_key = int(round((disk.get("free_gb") or 0) * 10))
        # 时间类数字（熔断 / 冷却倒计时、配额等待、「本小时」滑动窗口）不会
        # 写库也不写日志：只要窗口里有时间戳或闸门还落着，就把 30 秒一格
        # 的时钟放进取指纹，倒计时与配额归零最多晚半分钟自己刷新。空闲且
        # 没有这些数字时不带时间，保持「没变就是没变」。
        # 冷却最长 75 分钟、窗口只有 60 分钟：窗口滑空后 cooldown_left_sec
        # 还在走，必须单列出来，不然冷却最后 15 分钟倒计时会冻住。
        time_driven = bool(quota.get("tripped") or quota.get("in_cooldown")
                           or quota.get("cooldown_left_sec")
                           or quota.get("quota_wait_sec")
                           or quota.get("window_used"))
        stamp = (
            self.worker.log_seq,
            bool(st.get("running")), bool(st.get("paused")),
            cur.get("album_id") or "", cur.get("index"), cur.get("pos"),
            cur.get("track_title") or "", cur.get("phase") or "",
            quota.get("served"), budget.get("used"),
            len(rows),
            _db_stamp(Path(cfg.data_dir) / "tasks.db"),
            _config_stamp(self.config_path),
            st.get("auth_error") or "",
            bool(schedule.get("allowed", True)),
            disk_key,
            int(time.time() // 30) if time_driven else 0,
        )
        # 同一进程里两侧算的是同一个值，但**不能**用内置 hash()：stamp 里有
        # 字符串，CPython 的 str 哈希带 PYTHONHASHSEED 随机化，进程一重启
        # rev 就整体变一遍，前端缓存的指纹必然作废一次。crc32 稳定且够用。
        return zlib.crc32(repr(stamp).encode("utf-8")) & 0x7FFFFFFF

    def state(self) -> dict:
        cfg, rows = self._snapshot()
        data = render_state(cfg, rows, worker_status=self.worker.status(),
                            config_path=self.config_path)
        data["disk"] = _disk_snapshot(cfg)
        return data

    def jobs(self) -> list[dict]:
        cfg, rows = self._snapshot()
        return render_jobs(cfg, rows,
                           running=bool(self.worker.status().get("running")))

    def settings(self) -> dict:
        cfg = self.cfg()
        data = render_settings(cfg, config_path=self.config_path)
        # view.py 只拼形状、不做 IO，量磁盘这件事在这里补：设置页要能
        # 直接看到「现在就剩多少」，否则「至少留 2 GB」是句没有参照的话。
        data["paths"]["min_free_gb"] = cfg.min_free_gb
        data["paths"]["disk"] = _disk_snapshot(cfg)
        # 设置页据此决定显不显示「从本机 PC 客户端读取」按钮（只有控制台
        # 自己跑在有客户端的 Windows 上才有意义）；「导入 PC 客户端数据库…」
        # 走上传，NAS / 远程部署也能用，不依赖这个标记。
        data["client_cookie"] = {"available": find_client_db() is not None}
        # 最近一次「校验 Cookie」的结果（没校验过为 None），设置页直接展示
        data["cookie"]["verify"] = self._cookie_status
        return data

    # ---- 识别（只读，不入队） ----
    def probe_album(self, raw: str) -> tuple[int, object]:
        """认一认这个链接/ID 是什么专辑，给前端一张确认卡。

        集数来自移动端详情的 totalCount（PC 的 simple 接口不给），平均单集
        时长取响应里那一页的 duration 均值，所以总时长是**估算**——前端
        必须标「约」，别让人当成精确值。这里不写库，识别一百次也不会弄脏
        任务列表。
        """
        try:
            album_id = parse_album_id(str(raw))
        except Exception:       # noqa: BLE001
            return 400, {"error": "专辑 ID 不合法（要数字，或粘贴专辑链接）"}

        cfg = self.cfg()
        http = HttpClient(cfg.impersonate, cfg.timeout, cfg.api_timeout)
        try:
            meta = fetch_album_meta(http, album_id)
        except Exception as e:      # noqa: BLE001 - 网络抖动不该 500
            return 502, {"error": f"查专辑信息失败：{e}"}
        if not book_name(meta):
            return 404, {"error": f"专辑 {album_id} 查不到（可能已下架/删除）"}
        self._probe_cache[album_id] = (time.time(), meta)

        store = self.store()
        try:
            job = next((r for r in store.jobs()
                        if r["album_id"] == album_id), None)
            cached = store.album(album_id) or {}
        finally:
            store.close()

        # 移动端接口挂了就退回库里的集数；都没有就显示「集数待定」，
        # 而不是编一个数出来。
        cached_total = int(cached.get("total") or 0)
        total = meta.track_count or cached_total
        per_hour = cfg.per_hour or 1
        avg = meta.avg_duration or 0
        state = (job or {}).get("state") or ""
        return 200, {
            "ok": True,
            "album_id": album_id,
            "title": book_name(meta),
            "author": meta.author,
            "narrator": meta.narrator,
            "cover": meta.cover_url,
            "category": meta.category,
            "finished": meta.finished,
            "track_count": total,
            "total_from_cache": bool(total and not meta.track_count),
            "avg_duration": avg,
            "total_seconds": total * avg if total and avg else 0,
            "eta_hours": round(total / per_hour, 1) if total else None,
            "per_hour": per_hour,
            "in_queue": bool(job),
            "state": state,
            "label": JOB_LABEL.get(state, ""),
            "done_count": int((job or {}).get("done_count") or 0),
        }

    # ---- 写 ----
    def _meta_for(self, album_id: str):
        """识别过且没过期的元信息；没有就返回 None 由调用方去查。"""
        hit = self._probe_cache.get(album_id)
        if hit and time.time() - hit[0] < self.PROBE_TTL:
            return hit[1]
        self._probe_cache.pop(album_id, None)
        return None

    def add_album(self, raw: str) -> tuple[int, object]:
        try:
            album_id = parse_album_id(str(raw))
        except Exception:       # noqa: BLE001
            return 400, {"error": "专辑 ID 不合法（要数字，或粘贴专辑链接）"}
        meta = self._meta_for(album_id)
        if meta is None:
            cfg = self.cfg()
            http = HttpClient(cfg.impersonate, cfg.timeout, cfg.api_timeout)
            try:
                meta = fetch_album_meta(http, album_id)
            except Exception as e:      # noqa: BLE001 - 网络抖动不该 500
                return 502, {"error": f"查专辑信息失败：{e}"}
        if not book_name(meta):
            return 404, {"error": f"专辑 {album_id} 查不到（可能已下架/删除）"}

        store = self.store()
        try:
            folder = album_folder(meta)
            is_new = store.add_job(album_id, title=book_name(meta),
                                   folder=folder,
                                   total=meta.track_count or 0)
            position = next((i for i, r in enumerate(store.jobs(), 1)
                             if r["album_id"] == album_id), None)
        finally:
            store.close()
        self._maybe_autostart()
        return 200, {"ok": True, "album_id": album_id, "new": is_new,
                     "title": book_name(meta), "folder": folder,
                     "position": position,
                     "message": ("已加入队列" if is_new else "已经在队列里")}

    def _maybe_autostart(self) -> None:
        """`[web] auto_start` 的另一半：加入队列就等于「让它跑」。

        两个前提不满足就不动：线程已经在跑（含暂停中）、或者上次是用户
        主动暂停/停止的——那种情况要等他点「开始下载」，不然点了停止又
        自己跑起来，比不自动更糟。
        """
        try:
            if self.worker.running or not self.cfg().auto_start:
                return
            if self.worker.run_state() in ("paused", "stopped"):
                return
            ok, message = self.worker.start()
            if ok:
                self.worker.log(f"[auto] {message}")
        except Exception as e:      # noqa: BLE001 - 自动开始失败不该影响入队
            self.worker.log(f"[warn] 自动开始失败：{e}")

    def set_paused(self, album_id: str, paused: bool) -> tuple[int, object]:
        """单任务暂停/继续。

        暂停正在跑的那张时，必须顺带把下载线程也停住——线程是单条，
        「只暂停这一个」在实现上就是整体暂停；只改库里的状态，用户会看到
        状态写着「已暂停」而日志还在往下滚，那是最让人不信任的一种不一致。
        暂停别的任务则只改状态，线程跑到它时会跳过（`next_job` 只捡 pending）。
        """
        store = self.store()
        try:
            job = store.job(album_id)
            if not job:
                return 404, {"error": f"{album_id} 不在队列里"}
            if paused:
                store.set_job_state(album_id, "paused", note="用户暂停")
            else:
                store.set_job_state(album_id, "pending", note="")
        finally:
            store.close()
        if paused and self.worker.current_album() == album_id:
            self.worker.pause()
            return 200, {"ok": True, "album_id": album_id,
                         "message": "本集结束后暂停整条队列（下载线程只有一条）"}
        return 200, {"ok": True, "album_id": album_id,
                     "message": "已暂停" if paused else "已恢复"}

    def start_job(self, album_id: str) -> tuple[int, object]:
        """单任务「开始」：只启动这一张，不动别的任务。

        线程空闲就只跑这一张（`resume_others=False`，暂停中的别的任务保持
        暂停）；线程正忙就把这张挪到队首，当前这张跑完就轮到它。
        """
        store = self.store()
        try:
            job = store.job(album_id)
            if not job:
                return 404, {"error": f"{album_id} 不在队列里"}
            if job["state"] == "done":
                return 409, {"error": "这张已经下完了"}
            if job["state"] == "failed":
                store.requeue(album_id, reset_tries=True)
            if job["state"] in ("paused", "failed"):
                store.set_job_state(album_id, "pending", note="")
            # 熔断时自动模式的线程虽然活着，但只是在等闸门——不算「正忙」，
            # 点单任务「开始」应该直接清闸门并跑这一张，而不是把卡片挪到队首
            # 然后回到「当前这张下完后开始它」。
            tripped = (self.worker.running and not self.worker.paused
                       and self.worker.tripped)
            busy = (self.worker.running and not self.worker.paused
                    and not tripped)
            if busy and self.worker.current_album() != album_id:
                store.move_job_front(album_id)
                return 200, {"ok": True, "album_id": album_id,
                             "message": "当前这张下完后开始它"}
        finally:
            store.close()
        # 单任务「开始」只跑这一张：autopilot 必须显式关掉，不然在
        # auto_start=true 的机器上，这本下完线程会继续把整个队列跑完。
        ok, message = self.worker.start(album_id, None, autopilot=False,
                                        reset_risk=True, resume_others=False)
        return (200 if ok else 409), {"ok": ok, "album_id": album_id,
                                      "message": message}

    def move_job(self, album_id: str, to: str) -> tuple[int, object]:
        """调整队列顺序：`top` / `up` / `down` / `bottom`。

        只动顺序不动状态。正在下载的那张被挪走也不会中断——`run_album`
        手里已经握着这一轮的任务，顺序只影响下一轮 `next_job()` 捡谁。
        """
        store = self.store()
        try:
            if not store.job(album_id):
                return 404, {"error": f"{album_id} 不在队列里"}
            moved = store.move_job(album_id, to)
            order = store.ordered_job_ids()
        finally:
            store.close()
        pos = order.index(album_id) + 1 if album_id in order else 0
        return 200, {"ok": True, "album_id": album_id, "position": pos,
                     "moved": moved, "order": order}

    def reorder_jobs(self, body: dict) -> tuple[int, object]:
        """整体重排：前端拖完把完整的 album_id 列表交回来。

        传完整列表而不是「A 放到 B 前面」：拖拽天生知道最终顺序，而
        服务端只存 `order_no` 一列，用全量重写最不容易出现「插到哪」的
        歧义，也不怕并发下两次交换互相覆盖。
        """
        order = body.get("order")
        if not isinstance(order, list) or not order:
            return 400, {"error": "需要 order 数组"}
        store = self.store()
        try:
            n = store.apply_job_order([str(i) for i in order])
            final = store.ordered_job_ids()
        finally:
            store.close()
        return 200, {"ok": True, "count": n, "order": final}

    def retry_job(self, album_id: str) -> tuple[int, object]:
        """把失败任务重新排队：失败的章节清零重试次数后放回 pending。

        只把任务状态改回 pending 是不够的——失败的章节本身还是 failed，
        `run_album` 按 pending 取活，会直接跑 0 集然后又一次结束。
        """
        store = self.store()
        try:
            if not store.job(album_id):
                return 404, {"error": f"{album_id} 不在队列里"}
            n = store.requeue(album_id, reset_tries=True)
            store.set_job_state(album_id, "pending", note="")
        finally:
            store.close()
        return 200, {"ok": True, "album_id": album_id,
                     "message": (f"已重排 {n} 集，点「开始下载」继续"
                                 if n else "已放回队列")}

    def retry_all(self) -> tuple[int, object]:
        """一键「全部重试并继续」：所有待重试的任务清零次数，然后立刻开跑。

        为什么要一条单独的路由，而不是让「全部开始」顺手做掉：`heal_jobs`
        重排失败集时**故意不清零** `tries`（否则每点一次开始就把死链重锤三遍）。
        于是撞满上限的集永远停在 failed，任务被接回 pending 也下不了一集——
        队列安静地停在「没有待下载的任务」，用户只看到按钮点了没反应。
        清零是一次明确的人工决定，需要单独一个动作。
        """
        store = self.store()
        jobs = tracks = 0
        try:
            for row in store.jobs():
                if row["state"] not in ("failed", "pending", "paused", "running"):
                    continue
                if not (row.get("failed_count") or 0):
                    continue
                n = store.requeue(row["album_id"], reset_tries=True)
                store.set_job_state(row["album_id"], "pending", note="")
                jobs += 1
                tracks += n
        finally:
            store.close()
        if not jobs:
            return 409, {"ok": False, "message": "没有待重试的集"}
        ok, message = self.worker.start(None, None, reset_risk=True)
        head = f"已重试 {jobs} 个任务、{tracks} 集"
        return (200 if ok else 409), {
            "ok": ok, "jobs": jobs, "tracks": tracks,
            "message": head if ok else f"{head}，但没能开跑：{message}"}

    # ---- 集级（任务卡的抽屉） ----
    # 之前只有「整本重排」：555 集的书里卡住 3 集，点一次「重试」会把 552 集
    # 的 `tries` 也清零重下一遍——用户不敢点，于是那 3 集永远躺在那里。
    # 下面两个接口就是为了让「哪一集、为什么、单独怎么办」能落到具体一行。
    def job_tracks(self, album_id: str, query: dict) -> tuple[int, object]:
        """某专辑的章节清单。`state=failed`（默认）/`all`/逗号分隔的状态。"""
        try:
            album_id = parse_album_id(album_id)
        except Exception:       # noqa: BLE001 - 任何非合法 ID 都当找不到
            return 404, {"error": "专辑 ID 不合法"}

        raw = str(query.get("state") or "failed").strip().lower()
        if raw in ("", "all", "*"):
            states: tuple[str, ...] | None = None
            label = "all"
        else:
            picked = tuple(s for s in raw.replace(" ", "").split(",")
                           if s in STATES)
            if not picked:
                return 400, {"error": f"未知的集状态：{raw}（可选 "
                                      f"{'/'.join(STATES)} 或 all）"}
            states, label = picked, ",".join(picked)

        limit = int(_num(query.get("limit"), TRACK_PAGE, lo=1, hi=500))
        offset = int(_num(query.get("offset"), 0, lo=0, hi=1_000_000))

        store = self.store()
        try:
            job = store.job(album_id)
            if not job:
                return 404, {"error": f"{album_id} 不在队列里"}
            title = (job.get("title")
                     or (store.album(album_id) or {}).get("title") or "")
            rows = store.tracks(album_id, states, limit=limit, offset=offset)
            matched = store.count_tracks(album_id, states)
            counts = store.counts(album_id)
        finally:
            store.close()

        return 200, render_tracks(
            rows, album_id=album_id,
            album_title=safe_name(title, drop_after_pipe=True, maxlen=60,
                                  default=""),
            counts=counts, matched=matched, limit=limit, offset=offset,
            max_tries=MAX_TRIES, filter_state=label)

    def retry_track(self, track_id: str, body: dict) -> tuple[int, object]:
        """单集重排。`clear_part=true` 时顺手删掉这一集的 `.part`。

        为什么需要删断点：对端不认 Range 时，那个 8 MiB 的 `.part` 每一轮
        都只能换回同一个 8 MiB 前缀，留着它等于永远补不上后面 2 MB。
        删掉之后下一次从 0 开始，反而可能一条连接拿完。
        """
        store = self.store()
        try:
            row = store.track(track_id)
            if not row:
                return 404, {"error": f"第 {track_id} 集不在库里"}
            clear = bool(body.get("clear_part"))
            removed = _clear_parts(self.cfg(), store, row) if clear else []
            store.retry_track(track_id)
            # 任务本身已经是 done/failed 时必须一起回到 pending：自动调度只
            # 捡 state=pending 的任务（`store.next_job`），任务卡在 done 上的话
            # 这一集放回队列也永远轮不到它。
            if store.job_state(row.album_id) in ("done", "failed"):
                store.set_job_state(row.album_id, "pending", note="")
            idx, album_id = row.idx, row.album_id
        finally:
            store.close()

        msg = f"第 {idx} 集已放回队列"
        if removed:
            msg += f"，删掉 {len(removed)} 个残留下载文件"
        elif clear:
            msg += "，没找到残留下载文件（可能已清过）"
        return 200, {"ok": True, "album_id": album_id, "track_id": str(track_id),
                     "idx": idx, "removed": removed,
                     "message": msg + "，点「开始下载」继续"}

    def remove_job(self, album_id: str, *, with_files: bool,
                   yes: bool) -> tuple[int, object]:
        store = self.store()
        try:
            if not store.job(album_id) and not store.album(album_id):
                return 404, {"error": f"{album_id} 不在任务库里"}
            roots = _file_roots(self.cfg())
            files: list[Path] = []
            outside: list[Path] = []
            for raw in store.recorded_paths(album_id):
                p = Path(raw)
                if not p.is_file() or p in files or p in outside:
                    continue
                (files if _within(p, roots) else outside).append(p)

            if with_files and not yes:
                # 预览不动库：确认时还要靠这条记录找出文件
                return 200, {"ok": False, "need_confirm": True,
                             "album_id": album_id,
                             "files": [str(p) for p in files],
                             "outside": [str(p) for p in outside],
                             "message": f"将删除任务并连带 {len(files)} 个文件"
                                        + (f"（另有 {len(outside)} 个不在库目录内，"
                                           "会保留）" if outside else "")}

            removed, failed, kept = 0, 0, len(outside)
            if with_files:
                for p in files:
                    try:
                        p.unlink()
                        removed += 1
                        # 只在库目录内清理空目录。上面已确认 p 在 roots 里，
                        # 但 p.parent 可能就是配置的库根目录本身（文件刚好是
                        # library_dir 下最后一个）——直接 rmdir 会把用户配置的
                        # 根目录一起删掉，下次下载找不到地方落盘。先排除根。
                        parent = p.parent.resolve()
                        root_set = {r.resolve() for r in roots}
                        if (parent not in root_set and p.parent.is_dir()
                                and not any(p.parent.iterdir())):
                            p.parent.rmdir()
                    except OSError:
                        failed += 1
            n, _ = store.delete_job(album_id)
        finally:
            store.close()
        return 200, {"ok": True, "album_id": album_id, "tracks": n,
                     "files_removed": removed, "files_failed": failed,
                     "files_kept": kept,
                     "message": f"已删除任务（{n} 条记录"
                                + (f"，{removed} 个文件" if with_files else "")
                                + (f"，{kept} 个在库目录外未删" if kept else "")
                                + "）"}

    def save_settings(self, body: dict) -> tuple[int, object]:
        """把前端提交的字段合并进 config.toml（就地改行，保留注释）。"""
        # 写盘之前的快照：判断「监听地址真的变了吗」只能拿它对比，
        # 写完再读回来永远等于新值。
        before = self.cfg()
        q = body.get("quality") or {}
        r = body.get("rate") or {}
        k = body.get("risk") or {}
        p = body.get("paths") or {}
        w = body.get("web") or {}
        c = body.get("cookie") or {}
        n = body.get("notify") or {}
        t = body.get("net") or {}
        sch = body.get("schedule") or {}

        updates: dict[str, dict] = {}

        prefer = str(q.get("prefer") or "").strip()
        if prefer:
            if prefer not in QUALITY_CHOICES:
                return 400, {"error": f"音质只能是 {'/'.join(QUALITY_CHOICES)}"}
            updates.setdefault("quality", {})["prefer"] = prefer
        if q.get("level") is not None:
            updates.setdefault("quality", {})["level"] = int(
                _num(q.get("level"), 3, lo=0, hi=3))

        per_hour = int(_num(r.get("per_hour"), 300, lo=1, hi=1500))
        gap_min = _num(r.get("gap_min"), 9, lo=0, hi=300)
        gap_max = _num(r.get("gap_max"), 16, lo=0, hi=600)
        if gap_max < gap_min:
            gap_max = gap_min
        updates.setdefault("rate", {}).update({
            "per_hour": per_hour,
            "gap_min": round(gap_min, 1),
            "gap_max": round(gap_max, 1),
            "sync_minutes": int(_num(r.get("sync_minutes"), 60, lo=0, hi=1440)),
        })
        updates.setdefault("risk", {}).update({
            "cooldown_min": round(_num(k.get("cooldown_min"), 60, lo=1, hi=600), 1),
            "cooldown_max": round(_num(k.get("cooldown_max"), 75, lo=1, hi=600), 1),
            "max_streak": int(_num(k.get("max_streak"), 3, lo=1, hi=20)),
            "trip_cooldown_min": int(_num(k.get("trip_cooldown_min"), 240,
                                          lo=30, hi=1440)),
        })

        if "library_dir" in p:
            updates.setdefault("paths", {})["library_dir"] = str(
                p.get("library_dir") or "").strip()
        if "staging_dir" in p:
            updates.setdefault("paths", {})["staging_dir"] = str(
                p.get("staging_dir") or "").strip()
        if "min_free_gb" in p:
            # 0 = 关掉这道闸（老用户盘紧、又不想被拦住时留着这个口子）；
            # 上限 1000 GB，比这更大的盘已经不需要这条兜底了。
            updates.setdefault("paths", {})["min_free_gb"] = round(
                _num(p.get("min_free_gb"), 2, lo=0, hi=1000), 1)

        if w:
            web_updates = {}
            if w.get("port") is not None:
                web_updates["port"] = int(_num(w.get("port"), 8765,
                                               lo=1024, hi=65535))
            if "host" in w:
                web_updates["host"] = str(w.get("host") or "127.0.0.1").strip()
            if "token" in w and "……" not in str(w.get("token") or ""):
                web_updates["token"] = str(w.get("token") or "")
            if "auto_start" in w:
                web_updates["auto_start"] = bool(w.get("auto_start"))
            if w.get("idle_seconds") is not None:
                web_updates["idle_seconds"] = int(_num(w.get("idle_seconds"),
                                                       300, lo=30, hi=86400))
            if web_updates:
                updates["web"] = web_updates

        # cookie 只在填了完整串时才覆盖（前端展示的是掩码，原样回传会写坏）
        raw_cookie = str(c.get("value") or "").strip()
        cookie_changed = False
        if raw_cookie and "……" not in raw_cookie:
            if len(raw_cookie) < 20:
                return 400, {"error": "Cookie 太短，粘贴浏览器里完整那段"}
            updates.setdefault("cookie", {})["value"] = raw_cookie
            cookie_changed = True

        # 下载时段：留空 = 不限时段；填了就必须是 HH:MM-HH:MM
        if "window" in sch:
            raw_window = str(sch.get("window") or "").strip()
            if raw_window and parse_window(raw_window) is None:
                return 400, {"error": "下载时段格式应为 HH:MM-HH:MM（例如 23:00-07:00）；留空表示不限时段"}
            updates["schedule"] = {"window": normalize_window(raw_window) if raw_window else ""}

        if n:
            cfg = self.cfg()
            # 键的插入顺序就是 config.toml 里新段的书写顺序，按「开关→地址→
            # 超时→模板→时机」排，第一次保存出来的段落读起来才顺。
            notify_updates: dict = {}
            if "enabled" in n:
                notify_updates["enabled"] = bool(n.get("enabled"))
            if "url" in n:
                url = str(n.get("url") or "").strip()
                if url and not url.lower().startswith(("http://", "https://")):
                    return 400, {"error": "推送地址要以 http:// 或 https:// 开头"}
                notify_updates["url"] = url
            if n.get("timeout") is not None:
                notify_updates["timeout"] = round(
                    _num(n.get("timeout"), 8, lo=1, hi=30), 1)
            if "body" in n:
                template = str(n.get("body") or "").strip()
                try:
                    validate_notify(template)
                except NotifyError as e:
                    return 400, {"error": str(e)}
                notify_updates["body"] = template or DEFAULT_NOTIFY_BODY
            for flag in ("on_done", "on_failed", "on_risk",
                         "on_paused", "on_start"):
                if flag in n:
                    notify_updates[flag] = bool(n.get(flag))
            url_now = notify_updates.get("url", cfg.notify_url)
            if notify_updates.get("enabled") and not str(url_now).strip():
                return 400, {"error": "启用推送要先填推送地址"}
            if notify_updates:
                updates["notify"] = notify_updates

        # 两档网络超时。取地址 0 = 自动（min(音频流, 12)）。
        # 只认提交上来的键：没传的不要顺手补默认值，否则会把用户手调的值改回去。
        net_updates: dict = {}
        if "timeout" in t:
            net_updates["timeout"] = int(_num(t.get("timeout"), 30,
                                               lo=5, hi=300))
        if "api_timeout" in t:
            raw = str(t.get("api_timeout")).strip()
            if t.get("api_timeout") is None or raw in ("", "auto", "自动"):
                value = 0.0
            else:
                value = round(_num(raw, 0, lo=0, hi=120), 1)
            net_updates["api_timeout"] = value
        if net_updates:
            # 键的插入顺序就是写进 config.toml 的顺序：音频流在前、接口在后，
            # 和 config.example.toml 一致，第一次保存出来的段落读起来顺。
            if "timeout" in net_updates:
                ordered = {"timeout": net_updates["timeout"]}
            else:
                ordered = {}
            if "api_timeout" in net_updates:
                ordered["api_timeout"] = net_updates["api_timeout"]
            updates["net"] = ordered

        if not updates:
            return 400, {"error": "没有可保存的字段"}

        path = Path(self.config_path)
        try:
            patch_config(path, updates)
        except OSError as e:
            return 409, {"error": f"配置文件不可写：{path}（{e.strerror or e}）"
                                  "。容器里 /config 若是只读挂载，"
                                  "请在宿主机改，或去掉 compose 里的 :ro"}
        # 只有「真的改了」才说要重启。设置页每次都把整块 web 提交上来，
        # 按「提交了 port」判断的话，改一个磁盘下限也会被告知「端口已变，
        # 重启生效」——攒几次之后没人再信这句话。
        web_out = updates.get("web", {})
        restart = (("port" in web_out and web_out["port"] != before.web_port)
                   or ("host" in web_out and web_out["host"] != before.web_host)
                   or ("token" in web_out
                       and web_out["token"] != before.web_token))
        if cookie_changed:
            # 换了 Cookie 之后旧的「已失效」提示和校验结果都不再可信
            self._cookie_status = None
            try:
                self.worker.clear_auth_error()
            except Exception:       # noqa: BLE001 - 清理提示失败不该影响保存
                pass
        # 回显只给字段名 + 非敏感值。token / Cookie 明文不进响应体：它们会被
        # 代理、日志、前端调试工具留存，而 render_settings 本来就只给掩码——
        # 这里回明文等于绕开了那层克制。前端只断言字段存在，不依赖回显的值。
        saved_view = {}
        for section, values in updates.items():
            if section == "web" and "token" in values:
                saved_view[section] = {**values, "token": mask(values["token"])}
            elif section == "cookie" and "value" in values:
                saved_view[section] = {**values, "value": mask(values["value"])}
            else:
                saved_view[section] = values
        return 200, {
            "ok": True,
            "saved": saved_view,
            "restart_needed": restart,
            "message": ("已保存。端口/监听地址/访问口令改动需要重启服务生效"
                        if restart else "已保存，下一轮下载生效"),
            "ts": time.time(),
        }

    def cookie_from_client(self) -> tuple[int, object]:
        """从本机 PC 客户端的 xima.db 读登录 Cookie 并直接写进配置。

        Windows 上客户端把 `1&_token` 等明文存在 `%APPDATA%\\Ximalaya
        SetUp\\db\\xima.db` 的 Cookie 表，比抓包简单得多。容器 / NAS 上没
        这个文件，走上传接口 `cookie_from_uploaded`。
        """
        db = find_client_db()
        if db is None:
            return 400, {"error": "这台机器上没找到喜马拉雅 PC 客户端的数据"
                                  "（%APPDATA%\\Ximalaya SetUp\\db\\xima.db）。"
                                  "控制台跑在 NAS / Docker 时读不到 PC 上的客户端，"
                                  "请点「导入 PC 客户端数据库…」上传 PC 的 xima.db。"}
        try:
            cookie = cookie_from_db(db)
        except ClientCookieError as e:
            return 400, {"error": str(e)}
        return self._store_cookie(
            cookie,
            "[cookie] 已从本机 PC 客户端读取并保存 Cookie（设置 → 账号与网络）",
            "已从本机 PC 客户端读取并保存 Cookie，下一轮下载生效")

    def cookie_from_uploaded(self, body: dict) -> tuple[int, object]:
        """解析浏览器上传的 xima.db（JSON 里 base64），读出 Cookie 写配置。

        NAS / 远程部署的标准入口：服务端拿不到 PC 的 APPDATA，由用户在 PC
        浏览器里选文件传上来。只回掩码，不回传整串明文；解析失败不改配置。
        """
        items = body.get("files")
        if not isinstance(items, list) or not items:
            return 400, {"error": "没有收到要导入的数据库文件"}
        files: list[tuple[str, bytes]] = []
        for it in items:
            if not isinstance(it, dict):
                return 400, {"error": "files 每一项要带 name 和 data"}
            name = str(it.get("name") or "").strip()
            data = it.get("data")
            if not isinstance(data, str):
                return 400, {"error": f"{name or '文件'} 缺少 data"}
            if data.startswith("data:") and "," in data[:100]:
                data = data.split(",", 1)[1]
            try:
                raw = base64.b64decode("".join(data.split()), validate=True)
            except (binascii.Error, ValueError):
                return 400, {"error": f"{name or '文件'} 不是合法的 base64 数据"}
            files.append((name, raw))
        try:
            cookie = cookie_from_upload(files)
        except ClientCookieError as e:
            return 400, {"error": str(e)}
        return self._store_cookie(
            cookie,
            "[cookie] 已从上传的 PC 客户端数据库导入并保存 Cookie"
            "（设置 → 账号与网络）",
            "已从上传的 PC 客户端数据库导入并保存 Cookie，下一轮下载生效")

    def _store_cookie(self, cookie: str, log_text: str,
                      message: str) -> tuple[int, object]:
        """把导入的 Cookie 写进配置；只回掩码，**不回传整串明文**。

        设置页本来就只显示掩码，这些口子要是把明文吐回响应，能打开控制台
        的人就能顺手导出账号票据。
        """
        path = Path(self.config_path)
        try:
            patch_config(path, {"cookie": {"value": cookie}})
        except OSError as e:
            return 409, {"error": f"配置文件不可写：{path}（{e.strerror or e}）。"
                                  "容器里 /config 若是只读挂载，"
                                  "请在宿主机改，或去掉 compose 里的 :ro"}
        self.worker.log(log_text)
        self._cookie_status = None
        try:
            self.worker.clear_auth_error()
        except Exception:           # noqa: BLE001 - 清理提示失败不该影响导入
            pass
        return 200, {
            "ok": True,
            "cookie": {"has_cookie": True, "masked": mask(cookie)},
            "message": message,
        }

    # ---- Cookie 校验 ----
    # 校验用轻量账号接口：能读到 uid/昵称/VIP 就说明登录态有效。接口地址
    # 有多个候选，某个改了或挂了还能换下一个；全部失败按网络错误报。
    COOKIE_CHECK_URLS = (
        ("https://www.ximalaya.com/revision/main/getCurrentUser", None),
        ("https://www.ximalaya.com/revision/user/getCurrentUser", None),
        ("https://mobile.ximalaya.com/mobile/user/v2/info",
         {"device": "iPhone", "version": "6.6.0"}),
    )

    def cookie_verify(self) -> tuple[int, object]:
        cfg = self.cfg()
        raw = cfg.cookie_string()
        if not raw:
            return 400, {"error": "还没有配置 Cookie，先粘贴或导入再校验"}
        try:
            cookies = load_cookies_from_config(cfg)
        except Exception as e:          # noqa: BLE001
            return 400, {"error": str(e)}
        now = time.time()
        if not is_logged_in(cookies):
            result = {
                "ok": False, "valid": False, "uid": "", "nickname": "",
                "vip": False, "checked_at": now,
                "message": "Cookie 里没有登录 token（1&_token），当前只是游客身份",
            }
            self._cookie_status = result
            return 200, result

        headers = {
            "Cookie": to_header(cookies),
            "Referer": "https://www.ximalaya.com/",
            "Accept": "application/json, text/plain, */*",
        }
        http = HttpClient(cfg.impersonate, cfg.timeout, cfg.api_timeout)
        last_err = ""
        for url, params in self.COOKIE_CHECK_URLS:
            try:
                body = http.get_json(url, params, headers)
            except Exception as e:      # noqa: BLE001 - 网络/解析失败换下一个
                last_err = str(e)[:160]
                continue
            parsed = _parse_account(body)
            if parsed is not None:
                self._cookie_status = parsed
                if parsed["valid"]:
                    self.worker.clear_auth_error()
                self.worker.log(
                    f"[cookie] 校验：{parsed['message']}")
                return 200, parsed
            last_err = "接口没有返回可识别的账号信息"
        self.worker.log(f"[cookie] 校验失败：{last_err}")
        return 502, {"error": f"校验失败：{last_err or '网络不可达'}"}

    # ---- 专辑搜索（尽力而为） ----
    def search_albums(self, query: dict) -> tuple[int, object]:
        """按书名/作者搜专辑，结果直接是可入队的识别卡形状。

        喜马拉雅搜索接口不在公开文档里，字段名与风控策略都可能变：这里对
        响应做宽容解析（多处候选字段/路径），失败时把真实原因回给前端，不
        假装「没搜到」。
        """
        kw = str(query.get("kw") or "").strip()[:60]
        if not kw:
            return 400, {"error": "输入关键词再搜索"}
        cfg = self.cfg()
        http = HttpClient(cfg.impersonate, cfg.timeout, cfg.api_timeout)
        headers = {
            "Referer": platform.BASE + "/",
            "Accept": "application/json, text/plain, */*",
        }
        candidates = (
            (platform.BASE + "/revision/search/main",
             {"kw": kw, "page": 1, "spellchecker": "true",
              "condition": "relation", "rows": 10, "core": "album"}),
            (platform.MOBILE_BASE + "/mobile/discovery/v1/search/album",
             {"kw": kw, "page": 1, "rows": 10, "device": "iPhone",
              "version": "6.6.0"}),
        )
        last_err = ""
        rows: list[dict] = []
        parsed_any = False
        for url, params in candidates:
            try:
                body = http.get_json(url, params, headers)
            except Exception as e:      # noqa: BLE001 - 换下一个候选接口
                last_err = str(e)[:160]
                continue
            parsed = _parse_search(body)
            if parsed is None:
                last_err = "搜索接口没有返回可识别的专辑列表"
                continue
            parsed_any = True
            rows = parsed
            if rows:
                break
        if not parsed_any:
            # 每个候选都调用失败或结构认不出来：如实报错，不假装「没搜到」
            return 502, {"error": f"搜索失败：{last_err or '接口没有返回可识别的内容'}"}
        store = self.store()
        try:
            jobs = {r["album_id"]: r for r in store.jobs()}
        finally:
            store.close()
        per_hour = cfg.per_hour or 1
        out = []
        for r in rows[:10]:
            job = jobs.get(r["album_id"]) or {}
            state = job.get("state") or ""
            r.update({
                "eta_hours": (round(r["track_count"] / per_hour, 1)
                              if r.get("track_count") else None),
                "per_hour": per_hour,
                "in_queue": bool(job),
                "state": state,
                "label": JOB_LABEL.get(state, ""),
                "done_count": int(job.get("done_count") or 0),
            })
            out.append(r)
        return 200, {"ok": True, "kw": kw, "results": out}

    # ---- 版本检查 ----
    def update_check(self, query: dict | None = None) -> tuple[int, object]:
        now = time.time()
        query = query or {}
        force = str(query.get("force") or "") in ("1", "true", "yes")
        cache = self._update_cache or {}
        prev = cache.get("data") or {}
        ttl = 24 * 3600 if prev.get("latest") else 3600
        if not force and cache.get("ts") and now - cache["ts"] < ttl:
            return 200, prev
        try:
            info = update_mod.fetch_latest()
        except Exception as e:          # noqa: BLE001 - 查不到就当没有更新
            data = {"current": __version__, "latest": "", "has_update": False,
                    "url": "", "published_at": "", "notes": "",
                    "checked_at": now, "error": str(e)[:200]}
            self._update_cache = {"ts": now, "data": data}
            return 200, data
        latest = str(info.get("latest") or "")
        data = {
            "current": __version__, "latest": latest,
            "has_update": update_mod.is_newer(latest, __version__),
            "url": info.get("url", ""),
            "published_at": info.get("published_at", ""),
            "notes": info.get("notes", ""),
            "checked_at": now, "error": "",
        }
        self._update_cache = {"ts": now, "data": data}
        return 200, data

    # ---- 配置 / 队列 导出导入 ----
    def export_settings(self) -> tuple[int, object]:
        """导出可分享的配置：**不含** Cookie 与访问口令。

        一个是账号票据，一个是局域网控制台的门禁；导出的文件多半会发到
        群里或丢进网盘备份，这两个字段绝不能跟着走。
        """
        cfg = self.cfg()
        return 200, {
            "app": "still-stream", "kind": "config",
            "version": __version__, "exported_at": time.time(),
            "excluded": ["cookie", "web.token"],
            "config": {
                "quality": {"prefer": cfg.quality, "level": cfg.level},
                "rate": {"per_hour": cfg.per_hour,
                         "sync_minutes": cfg.sync_minutes,
                         "gap_min": cfg.gap_min, "gap_max": cfg.gap_max},
                "risk": {"cooldown_min": cfg.cooldown_min,
                         "cooldown_max": cfg.cooldown_max,
                         "max_streak": cfg.max_risk_streak,
                         "trip_cooldown_min": cfg.trip_cooldown_min},
                "paths": {"library_dir": str(cfg.library_dir or ""),
                          "staging_dir": str(cfg.staging_dir or ""),
                          "min_free_gb": cfg.min_free_gb},
                "web": {"host": cfg.web_host, "port": cfg.web_port,
                        "auto_start": cfg.auto_start,
                        "idle_seconds": cfg.idle_seconds},
                "notify": {"enabled": cfg.notify_enabled,
                           "url": cfg.notify_url,
                           "timeout": cfg.notify_timeout,
                           "body": cfg.notify_body,
                           "on_done": cfg.notify_on_done,
                           "on_failed": cfg.notify_on_failed,
                           "on_risk": cfg.notify_on_risk,
                           "on_paused": cfg.notify_on_paused,
                           "on_start": cfg.notify_on_start},
                "net": {"timeout": cfg.timeout,
                        "api_timeout": cfg.api_timeout},
                "schedule": {"window": cfg.download_window},
            },
        }

    def import_settings(self, body: dict) -> tuple[int, object]:
        """导入导出的配置文件。口令与 Cookie 即使出现在文件里也不接受。"""
        payload = body.get("config")
        if not isinstance(payload, dict):
            payload = body.get("settings") if isinstance(body.get("settings"), dict) else body
        allowed = ("quality", "rate", "risk", "paths", "web", "notify",
                   "net", "schedule")
        cfg_in = {k: payload[k] for k in allowed
                  if isinstance(payload.get(k), dict)}
        if not cfg_in:
            return 400, {"error": "文件里没有可导入的配置段（quality/rate/risk/…）"}
        if "web" in cfg_in:
            # 导出的文件不带口令；就算有人手改塞进来也剥掉
            cfg_in["web"] = {k: v for k, v in cfg_in["web"].items()
                             if k in ("host", "port", "auto_start",
                                      "idle_seconds")}
            if not cfg_in["web"]:
                cfg_in.pop("web")
        if "paths" in cfg_in:
            cfg_in["paths"] = {k: v for k, v in cfg_in["paths"].items()
                               if k in ("library_dir", "staging_dir",
                                        "min_free_gb")}
        # 导入文件不应顺手改动登录态
        cfg_in.pop("cookie", None)
        if not cfg_in:
            return 400, {"error": "文件里没有可导入的字段"}
        status, res = self.save_settings(cfg_in)
        if status == 200:
            res["imported"] = True
            res["message"] = ("已导入配置；端口/监听地址改动需要重启服务生效"
                              if res.get("restart_needed")
                              else "已导入配置，下一轮下载生效")
        return status, res

    def export_jobs(self) -> tuple[int, object]:
        """导出队列（顺序 + 每本的标题/目录），用于备份或在另一台机器恢复。"""
        store = self.store()
        try:
            rows = store.jobs()
        finally:
            store.close()
        jobs = [{
            "album_id": r["album_id"],
            "title": r.get("title") or "",
            "folder": r.get("folder") or "",
            "total": r.get("track_count") or 0,
            "state": r.get("state") or "",
            "order_no": r.get("order_no") or 0,
        } for r in rows]
        return 200, {
            "app": "still-stream", "kind": "queue",
            "version": __version__, "exported_at": time.time(),
            "jobs": jobs,
        }

    def import_jobs(self, body: dict) -> tuple[int, object]:
        """导入队列：已有任务按导入的顺序重排，没有的补建为「排队」。

        只恢复「任务列表与顺序」，不携带任何已下载章节——章节状态在各自
        机器的 tasks.db 里，导出的队列文件里没有，也不该伪造。
        """
        items = body.get("jobs")
        if not isinstance(items, list):
            items = body.get("order")
        if not isinstance(items, list) or not items:
            return 400, {"error": "需要 jobs 数组（导出的队列文件）"}
        store = self.store()
        added = 0
        order: list[str] = []
        skipped = 0
        try:
            for it in items:
                if isinstance(it, dict):
                    raw = str(it.get("album_id") or "")
                    title = str(it.get("title") or "")
                    folder = str(it.get("folder") or "")
                    try:
                        total = int(it.get("total") or 0)
                    except (TypeError, ValueError):
                        total = 0
                else:
                    raw, title, folder, total = str(it), "", "", 0
                try:
                    album_id = parse_album_id(raw)
                except Exception:       # noqa: BLE001 - 跳过非法条目
                    skipped += 1
                    continue
                if album_id not in order:
                    order.append(album_id)
                if not store.job(album_id):
                    if not folder and title:
                        folder = album_folder(AlbumMeta(album_id=album_id,
                                                        title=title))
                    store.add_job(album_id, title=title, folder=folder,
                                  total=total or 0)
                    added += 1
            if order:
                store.apply_job_order(order)
            final = store.ordered_job_ids()
        finally:
            store.close()
        msg = f"已导入队列：新增 {added} 个任务，共 {len(final)} 个"
        if skipped:
            msg += f"（跳过 {skipped} 条无法识别的记录）"
        return 200, {"ok": True, "added": added, "skipped": skipped,
                     "order": final, "message": msg}

    # ---- 书籍级维护（集级抽屉 / 任务卡入口） ----
    def retry_failed_job(self, album_id: str) -> tuple[int, object]:
        """只把这本书里失败的集放回队列（清零重试次数），不动已完成集。

        和「重试整本」的区别：`retry_job` 会 requeue 所有 failed 集并改任务
        状态；这里同样是只动 failed，但明确只处理失败集且给抽屉用。已完成
        的集一集都不会重下。
        """
        store = self.store()
        try:
            if not store.job(album_id):
                return 404, {"error": f"{album_id} 不在队列里"}
            n = store.requeue(album_id, "failed", reset_tries=True)
            if n and store.job_state(album_id) in ("done", "failed"):
                store.set_job_state(album_id, "pending", note="")
        finally:
            store.close()
        if not n:
            return 200, {"ok": True, "album_id": album_id, "requeued": 0,
                         "message": "这本书没有失败的集"}
        return 200, {
            "ok": True, "album_id": album_id, "requeued": n,
            "message": f"已把 {n} 集失败集放回队列，点「开始」继续下载",
        }

    def reconcile_job(self, album_id: str) -> tuple[int, object]:
        """重新对账：校验磁盘上的文件 + 重新拉一次章节目录补齐缺集。

        「对账」两个方向都做：
        - 库里 done、盘上文件却不见了的 → 退回 pending（`scan_gaps` + `reopen`）；
        - 线上专辑新增了章节 → 通过 `PcSource.album` 拉全量目录 `sync_tracks`。
        网络拉目录失败时，磁盘这一半仍然生效，并在 message 里说明。
        """
        try:
            album_id = parse_album_id(album_id)
        except Exception:       # noqa: BLE001
            return 404, {"error": "专辑 ID 不合法"}
        cfg = self.cfg()
        store = self.store()
        added = reopened = 0
        sync_err = ""
        counts: dict = {}
        try:
            if not store.job(album_id):
                return 404, {"error": f"{album_id} 不在队列里"}
            ghosts = scan_gaps(store, album_id)
            if ghosts:
                reopened = store.reopen([g.track_id for g in ghosts])
            try:
                http = HttpClient(cfg.impersonate, cfg.timeout, cfg.api_timeout)
                with PcSource(cfg, http=http) as src:
                    album = src.album(album_id)
                total = len(album.tracks)
                if album.tracks:
                    added = store.sync_tracks(album_id, album.tracks)
                    if album.title:
                        store.upsert_album(album_id, title=album.title,
                                           total=total)
                    store.mark_synced(album_id)
            except Exception as e:      # noqa: BLE001 - 网络问题只降级不报错
                sync_err = str(e)[:160]
            if (added or reopened) and store.job_state(album_id) in ("done",
                                                                    "failed"):
                store.set_job_state(album_id, "pending", note="重新对账后有待下集")
            counts = store.counts(album_id)
        finally:
            store.close()
        if sync_err and not (added or reopened):
            return 502, {"error": f"重新对账失败：{sync_err}"}
        bits = []
        if added:
            bits.append(f"新增 {added} 集")
        if reopened:
            bits.append(f"修复 {reopened} 集缺失文件")
        detail = "、".join(bits) if bits else "章节与磁盘都对得上，没有缺集"
        msg = f"对账完成：{detail}"
        if sync_err:
            msg += f"（线上章节同步失败：{sync_err}）"
        self.worker.log(f"[reconcile] {album_id} {msg}")
        return 200, {"ok": True, "album_id": album_id, "added": added,
                     "reopened": reopened, "counts": counts,
                     "warning": sync_err, "message": msg}

    def renumber_job(self, album_id: str, body: dict) -> tuple[int, object]:
        """按当前命名规则重排这本书已落地文件的编号与目录（支持预演）。"""
        try:
            album_id = parse_album_id(album_id)
        except Exception:       # noqa: BLE001
            return 404, {"error": "专辑 ID 不合法"}
        dry = bool((body or {}).get("dry_run"))
        cfg = self.cfg()
        store = self.store()
        try:
            album = store.album(album_id)
            if not album:
                return 404, {"error": f"任务库里没有专辑 {album_id}"}
            meta = meta_from_store(store, album_id)
            folder = album_folder(meta)
            total = int(album.get("total") or 0) or sum(
                store.counts(album_id).values())
            roots = [Path(p) for p in (
                cfg.library_dir,
                cfg.staging_dir or (Path(cfg.data_dir) / "staging"),
            ) if p and Path(p).is_dir()]
            # 从已记录的 path 反推实际目录：老命名规则留下的目录不能靠
            # 当前规则去拼，否则找不到。
            dirs: list[Path] = []
            for row in store.all_tracks(album_id):
                if not row.path:
                    continue
                p = Path(row.path)
                for root in roots:
                    try:
                        rel = p.resolve().relative_to(root.resolve())
                    except (ValueError, OSError):
                        continue
                    if len(rel.parts) >= 2:
                        cand = root / rel.parts[0]
                        if cand.is_dir() and cand not in dirs:
                            dirs.append(cand)
                    break
            if not dirs:
                dirs = [r / folder for r in roots if (r / folder).is_dir()]
            if not dirs:
                return 404, {"error": "找不到专辑目录（还没有已落地的音频文件）"}
            moved = same = 0
            conflicts = 0
            for album_dir in dirs:
                root = next((r for r in roots if _within(album_dir, [r])),
                            album_dir.parent)
                target = root / folder
                budget = max(60, 240 - len(str(target)))
                report = renumber_album(
                    store, album_dir, total=total, max_chars=budget,
                    dest_root=target, album_title=meta.title,
                    dry_run=dry, log=lambda *_a, **_k: None)
                moved += report.done
                same += report.skipped
                conflicts += len(report.collisions)
            head = "预演：" if dry else ""
            msg = (f"{head}改名 {moved} 个，已是新名 {same} 个，"
                   f"冲突 {conflicts} 个")
            if conflicts:
                msg += "（冲突文件标题重复，未改名）"
            if not dry:
                self.worker.log(f"[renumber] {album_id} {msg}")
            return 200, {
                "ok": True, "album_id": album_id, "dry_run": dry,
                "moved": moved, "same": same, "conflicts": conflicts,
                "dirs": [str(d) for d in dirs], "message": msg,
            }
        finally:
            store.close()

    def notify_test(self, body: dict) -> tuple[int, object]:
        """用表单里当前的值真发一条，不保存也能先验证。

        没传的字段回落到已保存的配置，所以「先填地址→点测试→再保存」也顺。
        """
        cfg = self.cfg()
        n = body.get("notify") or body or {}
        url = str(n.get("url") or cfg.notify_url or "").strip()
        if not url:
            return 400, {"error": "先填推送地址再测试"}
        if not url.lower().startswith(("http://", "https://")):
            return 400, {"error": "推送地址要以 http:// 或 https:// 开头"}
        template = str(n.get("body") or cfg.notify_body or DEFAULT_NOTIFY_BODY)
        try:
            validate_notify(template)
        except NotifyError as e:
            return 400, {"error": str(e)}
        notifier = Notifier(
            url, template,
            timeout=_num(n.get("timeout"), cfg.notify_timeout, lo=1, hi=30),
            events={"test"})
        ok, detail = notifier.test()
        self.worker.log(f"[notify] {'测试推送成功' if ok else '测试推送失败'}"
                        f"：{detail[:160]}")
        # 「发送测试」用的是表单当前值，不看 enabled 与订阅开关；真实事件走的是
        # 已保存配置。两边不一致时，测试成功会给人「已经配好了」的错觉。把
        # 保存后的真实状态一并返回，让设置页直接说清楚会不会真的推送。
        saved = Notifier.from_config(cfg)
        effective = {
            "enabled": bool(cfg.notify_enabled),
            "url_set": bool(str(cfg.notify_url or "").strip()),
            "events": sorted(saved.events) if saved else [],
        }
        warning = ""
        if ok and not effective["enabled"]:
            warning = "测试已发出，但「启用推送」没打开且未保存——真实下载事件不会推送。请勾选启用并点「保存设置」。"
        elif ok and not effective["events"]:
            warning = "测试已发出，但已保存配置里没勾选任何推送时机——真实下载事件不会推送。"
        elif ok and effective["url_set"] and url != cfg.notify_url.strip():
            warning = "测试用的是表单里尚未保存的地址，真实事件仍按已保存的地址推送。"
        if warning:
            self.worker.log(f"[notify] {warning}")
        return (200 if ok else 502), {
            "ok": ok, "detail": detail[:400], "url": url,
            "effective": effective, "warning": warning,
            "message": "已发出，去看看手机" if ok else f"发送失败：{detail[:120]}",
        }


def _parse_search(body) -> list[dict] | None:
    """宽容解析搜索响应；完全认不出结构（不是搜索接口的响应）时返回 None。"""
    if not isinstance(body, dict):
        return None
    data = body.get("data") if isinstance(body.get("data"), dict) else body
    docs = None
    for path in (("album", "docs"), ("album", "list"), ("albums", "docs"),
                 ("docs",), ("albums",), ("list",), ("album",)):
        cur = data
        for key in path:
            if isinstance(cur, dict) and isinstance(cur.get(key), (list, dict)):
                cur = cur.get(key)
            else:
                cur = None
                break
        if isinstance(cur, list):
            docs = cur
            break
        if isinstance(cur, dict):
            inner = cur.get("docs") or cur.get("list") or cur.get("albums")
            if isinstance(inner, list):
                docs = inner
                break
    if docs is None:
        def walk(obj, depth=0):
            if depth > 5:
                return None
            if isinstance(obj, dict):
                for value in obj.values():
                    found = walk(value, depth + 1)
                    if found is not None:
                        return found
            elif isinstance(obj, list) and obj and isinstance(obj[0], dict):
                if any(k in obj[0] for k in ("albumId", "tracks", "trackCount")):
                    return obj
            return None
        docs = walk(data)
    if not isinstance(docs, list):
        # 空列表也算「认出了结构但没结果」（例如 data.album.docs = []）
        if isinstance(data, dict) and any(
                isinstance(data.get(k), dict) and "album" in str(k).lower()
                for k in data):
            return []
        return None
    out: list[dict] = []
    seen: set[str] = set()
    for d in docs:
        if not isinstance(d, dict):
            continue
        aid = d.get("albumId") or d.get("id") or _dig(d, "albumId")
        if aid in (None, "", 0, "0"):
            continue
        aid = str(aid)
        if aid in seen:
            continue
        seen.add(aid)
        title = str(d.get("title") or d.get("albumTitle")
                    or _dig(d, "albumTitle") or "").strip()
        author = str(d.get("author") or _dig(d, "author") or "").strip()
        narrator = str(d.get("anchorName") or d.get("nickname")
                       or _dig(d, "anchorName") or "").strip()
        cover = _abs_url(str(d.get("coverPath") or d.get("coverLarge")
                             or d.get("coverMiddle") or d.get("cover") or ""))
        count_raw = (d.get("tracks") if not isinstance(d.get("tracks"), dict)
                     else d["tracks"].get("totalCount"))
        try:
            count = int(count_raw or d.get("trackCount") or 0)
        except (TypeError, ValueError):
            count = 0
        out.append({
            "ok": True, "album_id": aid, "title": title,
            "author": author, "narrator": narrator, "cover": cover,
            "category": "", "finished": False, "track_count": count,
            "total_from_cache": False, "avg_duration": 0, "total_seconds": 0,
        })
    return out


def _truthy(value) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    return str(value or "").strip().lower() in ("1", "true", "yes", "vip", "svip")


def _vip_flag(data) -> bool:
    """从账号响应里尽量认出 VIP 状态：不同接口字段名不一样。"""
    if not isinstance(data, dict):
        return False
    for key in ("isVip", "isVipUser", "isVipMember", "vipStatus", "vip",
                "vipType", "vipLevel"):
        v = _dig(data, key)
        if isinstance(v, dict):
            if any(_truthy(v.get(k)) for k in ("isVip", "status", "level")):
                return True
        elif _truthy(v):
            return True
    return False


def _parse_account(body) -> dict | None:
    """解析账号接口响应；完全认不出结构时返回 None（换下一个候选地址）。"""
    if not isinstance(body, dict):
        return None
    ret = body.get("ret", body.get("code"))
    data = body.get("data")
    if not isinstance(data, dict):
        data = body
    inner = data.get("userInfo") if isinstance(data.get("userInfo"), dict) else data
    uid = (_dig(inner, "uid") or _dig(inner, "userId") or _dig(inner, "id")
           or _dig(data, "uid") or _dig(data, "userId"))
    now = time.time()
    if uid in (None, "", 0, "0"):
        msg = str(body.get("msg") or body.get("message") or "").strip()
        if ret not in (None, 0, 200, "0", "200") or body.get("error"):
            return {"ok": False, "valid": False, "uid": "", "nickname": "",
                    "vip": False, "checked_at": now,
                    "message": "Cookie 已失效：" + (msg or "登录态无效")}
        return {"ok": False, "valid": False, "uid": "", "nickname": "",
                "vip": False, "checked_at": now,
                "message": "Cookie 已失效或未登录（接口没返回账号信息）"}
    nickname = str(_dig(inner, "nickname") or _dig(inner, "userName")
                   or _dig(inner, "name") or "").strip()
    vip = _vip_flag(inner) or _vip_flag(data)
    who = nickname or f"UID {uid}"
    return {
        "ok": True, "valid": True, "uid": str(uid), "nickname": nickname,
        "vip": vip, "checked_at": now,
        "message": f"已登录 · {who}" + (" · VIP 会员" if vip else " · 普通用户"),
    }
