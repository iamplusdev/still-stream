# -*- coding: utf-8 -*-
"""JSON 接口层：把 Store / Worker / config 拼成前端要的形状。

前端只认三件事：任务列表现状、配额还剩多少、现在在下哪一集。
所有写操作都收敛成「改哪几个字段」，避免把 CLI 的一堆参数搬进浏览器。
"""
from __future__ import annotations

import time
import zlib
from pathlib import Path
from .. import __version__
from ..adapters.catalog import fetch_album_meta
from ..config import config_write_path, load_config, patch_config
from ..domain.models import parse_album_id
from ..naming import album_folder, book_name, safe_name
from ..net import HttpClient
from ..notify import DEFAULT_BODY as DEFAULT_NOTIFY_BODY, Notifier, NotifyError
from ..notify import validate as validate_notify
from ..store import Store

JOB_LABEL = {"pending": "排队", "running": "下载中", "paused": "已暂停",
             "done": "已完成", "failed": "待重试"}

# 允许前端改的项。白名单而不是黑名单：漏写一个字段最多是「改不了」，
# 反过来则可能让浏览器把 device_info 之类的敏感路径写坏。
QUALITY_CHOICES = ("high", "standard", "low")


def _mask(value: str) -> str:
    v = str(value or "")
    if not v:
        return ""
    if len(v) <= 16:
        return "已设置（" + str(len(v)) + " 字符）"
    return f"{v[:8]}……{v[-6:]}（{len(v)} 字符）"


def _eff_rate(cfg) -> float:
    """有效集速：配额与曲间抖动里较小的那一层。

    页面上的「剩余约 x 小时」原先直接拿 `per_hour` 算，但实际节流是三层串联：
    配额、曲间 9~16s 抖动（均值 12.5s ≈ 288 集/h）、撞风控冷却。默认设置下
    按 300/h 报时间会乐观 4% 左右，几百集的专辑差出小半个钟头；配额调低时
    抖动不再起作用，这时又以配额为准。取两层的最小值，宁可报得慢一点。

    冷却按「不该发生」处理，没算进去——真要天天撞风控，先该看的是节奏太急。
    """
    per_hour = max(1.0, float(cfg.per_hour or 1))
    gap = (float(cfg.gap_min or 0) + float(cfg.gap_max or 0)) / 2
    if gap <= 0:                     # 抖动关掉了（gap 填 0），只看配额
        return per_hour
    return max(1.0, min(per_hour, 3600.0 / gap))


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
        if path in ("/api/logs", "/api/logs/"):
            try:
                seq = int(query.get("since", "0") or 0)
            except ValueError:
                seq = 0
            lines, last = self.worker.logs_since(seq)
            return 200, {"lines": lines, "last": last}
        return 404, {"error": "not found"}

    def post(self, path: str, query: dict, body: dict) -> tuple[int, object]:
        if path in ("/api/probe", "/api/probe/"):
            return self.probe_album(body.get("album_id") or "")
        if path in ("/api/add", "/api/add/"):
            return self.add_album(body.get("album_id") or "")
        if path.startswith("/api/jobs/"):
            rest = path[len("/api/jobs/"):].strip("/")
            parts = rest.split("/")
            if len(parts) == 2 and parts[1] == "pause":
                return self.set_paused(parts[0], True)
            if len(parts) == 2 and parts[1] == "resume":
                return self.set_paused(parts[0], False)
            if len(parts) == 2 and parts[1] == "retry":
                return self.retry_job(parts[0])
            if len(parts) == 1:
                return self.add_album(parts[0])
        if path in ("/api/run", "/api/run/"):
            album_id = body.get("album_id") or None
            limit = body.get("limit")
            if album_id:
                try:
                    album_id = parse_album_id(str(album_id))
                except Exception:      # noqa: BLE001
                    return 400, {"error": "专辑 ID 不合法"}
            try:
                limit = int(limit) if limit not in (None, "", 0, "0") else None
            except (TypeError, ValueError):
                limit = None
            ok, message = self.worker.start(album_id, limit)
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
        rev = self._rev(cfg, rows)
        try:
            client_rev = int(query.get("rev", "-1") or -1)
        except ValueError:
            client_rev = -1
        if client_rev == rev:
            return 200, {"rev": rev, "unchanged": True}

        st = self._render_state(cfg, rows)
        payload = {
            "rev": rev,
            "state": st,
            # 把已经取到的线程状态传进去，省掉一次 worker.status()——
            # 两处各查一次的话，「有没有在下」这件事可能读到两个时刻
            "jobs": self._render_jobs(cfg, rows,
                                      running=bool(st["worker"].get("running"))),
        }
        if "since" in query:
            try:
                seq = int(query.get("since", "0") or 0)
            except ValueError:
                seq = 0
            lines, last = self.worker.logs_since(seq)
            payload["logs"] = {"lines": lines, "last": last}
        return 200, payload

    def _rev(self, cfg, rows: list[dict]) -> int:
        st = self.worker.status()
        cur = st.get("current") or {}
        quota = st.get("quota") or {}
        budget = st.get("budget") or {}
        stamp = (
            self.worker.log_seq,
            bool(st.get("running")), bool(st.get("paused")),
            cur.get("album_id") or "", cur.get("index"), cur.get("pos"),
            cur.get("track_title") or "",
            quota.get("served"), budget.get("used"),
            len(rows),
            _db_stamp(Path(cfg.data_dir) / "tasks.db"),
        )
        # 同一进程里两侧算的是同一个值，但**不能**用内置 hash()：stamp 里有
        # 字符串，CPython 的 str 哈希带 PYTHONHASHSEED 随机化，进程一重启
        # rev 就整体变一遍，前端缓存的指纹必然作废一次。crc32 稳定且够用。
        return zlib.crc32(repr(stamp).encode("utf-8")) & 0x7FFFFFFF

    def state(self) -> dict:
        cfg, rows = self._snapshot()
        return self._render_state(cfg, rows)

    def _render_state(self, cfg, rows: list[dict]) -> dict:
        # 「待下载」= 队列里迟早要下的集数，不能只看 pending/running：
        # 用户手动暂停的任务仍然是队列的一部分（这正是它的常态），把它
        # 排除会让首页显示「待下载 0 集、预计 0 分钟」，看着像已经下完。
        # forbidden 是会员专享、永远下不动的，扣掉才不至于让 ETA 虚高。
        pending = sum(max(0, (r["track_count"] or 0) - (r["done_count"] or 0)
                          - (r["forbidden_count"] or 0))
                      for r in rows if r["state"] != "done")
        done = sum(r["done_count"] or 0 for r in rows)
        total = sum(r["track_count"] or 0 for r in rows)
        jobs_done = sum(1 for r in rows if r["state"] == "done")
        rate = _eff_rate(cfg)
        return {
            "version": __version__,
            "worker": self.worker.status(),
            "queue": {"jobs": len(rows), "done": done, "total": total,
                      "pending": pending, "jobs_done": jobs_done,
                      "rate": round(rate, 1),
                      "eta_hours": round(pending / rate, 1)},
            "paths": {
                "data": str(cfg.data_dir),
                "library": str(cfg.library_dir or ""),
                "staging": str(cfg.staging_dir or cfg.data_dir / "staging"),
                "config": self.config_path,
            },
            "settings_brief": {
                "quality": cfg.quality, "per_hour": cfg.per_hour,
                "gap": [cfg.gap_min, cfg.gap_max],
                "auto_start": cfg.auto_start,
                "has_cookie": bool(cfg.cookie_string()),
            },
        }

    def jobs(self) -> list[dict]:
        cfg, rows = self._snapshot()
        return self._render_jobs(cfg, rows)

    def _render_jobs(self, cfg, rows: list[dict],
                     *, running: bool | None = None) -> list[dict]:
        rate = _eff_rate(cfg)
        if running is None:
            running = bool(self.worker.status().get("running"))
        out = []
        for r in rows:
            total = r["track_count"] or 0
            done = r["done_count"] or 0
            # left 与首页「待下载」同口径：扣掉会员专享、下不动的那些集
            left = max(0, total - done - (r["forbidden_count"] or 0))
            # 库里写着「下载中」、线程其实没在跑（进程被杀 / 容器重启过），
            # 这张卡就是假的：顶栏明明「空闲」，卡片却说在下载。别改状态，
            # 只换标签——点「继续」还能把它接回来，改状态反而会让自愈逻辑
            # 分不清哪些是真的在下。
            interrupted = r["state"] == "running" and not running
            state = r["state"]
            out.append({
                "album_id": r["album_id"],
                "title": safe_name(r["title"], drop_after_pipe=True,
                                   maxlen=60, default=""),
                "folder": r["folder"] or "",
                "state": state,
                "label": "已中断" if interrupted else JOB_LABEL.get(state, state),
                "interrupted": interrupted,
                "track_count": total,
                "done_count": done,
                "forbidden_count": r["forbidden_count"] or 0,
                "left": left,
                "percent": round(done * 100 / total, 1) if total else 0,
                "eta_hours": round(left / rate, 1) if total else None,
                "finished_at": r.get("finished_at"),
                "note": r["note"] or "",
                "order_no": r["order_no"],
            })
        return out

    def settings(self) -> dict:
        cfg = self.cfg()
        return {
            "quality": {"prefer": cfg.quality, "level": cfg.level},
            "rate": {"per_hour": cfg.per_hour, "gap_min": cfg.gap_min,
                     "gap_max": cfg.gap_max, "sync_minutes": cfg.sync_minutes},
            "risk": {"cooldown_min": cfg.cooldown_min,
                     "cooldown_max": cfg.cooldown_max,
                     "max_streak": cfg.max_risk_streak},
            "paths": {"library_dir": str(cfg.library_dir or ""),
                      "staging_dir": str(cfg.staging_dir or ""),
                      "data_dir": str(cfg.data_dir)},
            "web": {"host": cfg.web_host, "port": cfg.web_port,
                    "token_masked": _mask(cfg.web_token),
                    "has_token": bool(cfg.web_token),
                    "auto_start": cfg.auto_start,
                    "idle_seconds": cfg.idle_seconds},
            "cookie": {"masked": _mask(cfg.cookie_string()),
                       "has_cookie": bool(cfg.cookie_string())},
            "notify": {
                "enabled": cfg.notify_enabled,
                "url": cfg.notify_url,
                "body": cfg.notify_body,
                "timeout": cfg.notify_timeout,
                "on_done": cfg.notify_on_done,
                "on_failed": cfg.notify_on_failed,
                "on_risk": cfg.notify_on_risk,
                "on_paused": cfg.notify_on_paused,
                "on_start": cfg.notify_on_start,
            },
            "config_path": self.config_path,
        }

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
        http = HttpClient(cfg.impersonate, cfg.timeout)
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
            http = HttpClient(cfg.impersonate, cfg.timeout)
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
        return 200, {"ok": True, "album_id": album_id,
                     "message": "已暂停" if paused else "已恢复"}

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
                        # 只在库目录内清理空目录：上面已经确认 p 在 roots 里，
                        # 但父目录可能是根本身，rmdir 会失败（OSError 已被兜住）。
                        if p.parent.is_dir() and not any(p.parent.iterdir()):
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
        q = body.get("quality") or {}
        r = body.get("rate") or {}
        k = body.get("risk") or {}
        p = body.get("paths") or {}
        w = body.get("web") or {}
        c = body.get("cookie") or {}
        n = body.get("notify") or {}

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
        })

        if "library_dir" in p:
            updates.setdefault("paths", {})["library_dir"] = str(
                p.get("library_dir") or "").strip()
        if "staging_dir" in p:
            updates.setdefault("paths", {})["staging_dir"] = str(
                p.get("staging_dir") or "").strip()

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
        if raw_cookie and "……" not in raw_cookie:
            if len(raw_cookie) < 20:
                return 400, {"error": "Cookie 太短，粘贴浏览器里完整那段"}
            updates.setdefault("cookie", {})["value"] = raw_cookie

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

        if not updates:
            return 400, {"error": "没有可保存的字段"}

        path = Path(self.config_path)
        try:
            patch_config(path, updates)
        except OSError as e:
            return 409, {"error": f"配置文件不可写：{path}（{e.strerror or e}）"
                                  "。容器里 /config 若是只读挂载，"
                                  "请在宿主机改，或去掉 compose 里的 :ro"}
        restart = any(k in updates.get("web", {}) for k in ("host", "port"))
        return 200, {
            "ok": True,
            "saved": updates,
            "restart_needed": restart,
            "message": ("已保存。端口/监听地址改动需要重启服务生效"
                        if restart else "已保存，下一轮下载生效"),
            "ts": time.time(),
        }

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
        return (200 if ok else 502), {
            "ok": ok, "detail": detail[:400], "url": url,
            "message": "已发出，去看看手机" if ok else f"发送失败：{detail[:120]}",
        }
