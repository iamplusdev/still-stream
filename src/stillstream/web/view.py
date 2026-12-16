# -*- coding: utf-8 -*-
"""前端要的形状：把 Store 的行和 config 拼成 JSON。

这里**只做形状**，没有一次 IO：不读配置、不开库、不发网络请求。这样
同一份渲染逻辑能被 `/api/board`（一次取全）、`/api/state`、`/api/jobs`、
`/api/settings` 四条路由共用，也能在测试里直接喂字典验算，不用起服务。

分出这个文件之前，这些函数是挂在 `Api` 上的方法，却又只用 `cfg` 和
`rows` 两个入参——除了「挂在 handler 上」没有任何理由。
"""
from __future__ import annotations

from pathlib import Path

from .. import __version__
from ..naming import safe_name
from ..net import DEFAULT_API_TIMEOUT, resolve_api_timeout

JOB_LABEL = {"pending": "排队", "running": "下载中", "paused": "已暂停",
             "done": "已完成", "failed": "待重试"}

# 章节状态的人话。`forbidden` 不当成失败：那是会员专享，重试一万次也一样。
TRACK_LABEL = {"pending": "待下载", "done": "已下载", "failed": "失败",
               "forbidden": "无权限", "skipped": "已跳过"}

# 抽屉里一屏能看多少条。失败集通常个位数，200 是给「整本筛选」留的余量。
TRACK_PAGE = 200

# 「库里写着 running、线程其实没在跑」时的标签。不改状态本身——自愈逻辑
# 还要靠 running 认孤儿任务——只改给人看的那个词。
INTERRUPTED_LABEL = "已中断"

# 设置页「恢复默认值」用的出厂值。和 `config.Config` 的默认值保持一致，
# 单独列出来是因为渲染层不做 IO、也不该去构造 Config 对象（它的 data_dir
# 会去碰用户主目录）。
DEFAULT_SETTINGS = {
    "quality": {"prefer": "high", "level": 3},
    "rate": {"per_hour": 300, "sync_minutes": 60, "gap_min": 9, "gap_max": 16},
    "risk": {"cooldown_min": 60, "cooldown_max": 75, "max_streak": 3,
             "trip_cooldown_min": 240},
    "paths": {"min_free_gb": 2},
    "net": {"api_timeout": 0, "timeout": 30},
    "web": {"auto_start": True, "idle_seconds": 300},
    "notify": {
        "enabled": False, "url": "", "timeout": 8,
        "body": '{"title": "{t}", "content": "{log}", "level": "{level}"}',
        "on_done": True, "on_failed": True, "on_risk": True,
        "on_paused": False, "on_start": False,
    },
    "schedule": {"window": ""},
}


def mask(value: str) -> str:
    """口令/Cookie 的展示串：够长就露头尾，短的就只报长度。"""
    v = str(value or "")
    if not v:
        return ""
    if len(v) <= 16:
        return "已设置（" + str(len(v)) + " 字符）"
    return f"{v[:8]}……{v[-6:]}（{len(v)} 字符）"


def eff_rate(cfg) -> float:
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


def render_state(cfg, rows: list[dict], *,
                 worker_status: dict, config_path: str = "") -> dict:
    """顶栏 + 四格统计 + 「正在下载」那一条。

    `worker_status` 由调用方给：`/api/board` 已经取过一次线程状态，这里再问
    一遍的话，「有没有在下」可能读到两个不同的时刻。
    """
    # 「待下载」= 队列里迟早要下的集数，不能只看 pending/running：
    # 用户手动暂停的任务仍然是队列的一部分（这正是它的常态），把它
    # 排除会让首页显示「待下载 0 集、预计 0 分钟」，看着像已经下完。
    # forbidden 是会员专享、永远下不动的，扣掉才不至于让 ETA 虚高。
    pending = sum(max(0, (r["track_count"] or 0) - (r["done_count"] or 0)
                      - (r["forbidden_count"] or 0))
                  for r in rows if r["state"] != "done")
    done = sum(r["done_count"] or 0 for r in rows)
    # 总进度分母同样扣掉会员专享（永远下不动的那些集）：否则 100 集里
    # 3 集是会员专享，总环最高只能走到 97%，任务卡却写着 100%。
    total = sum(max(0, (r["track_count"] or 0) - (r["forbidden_count"] or 0))
                for r in rows)
    jobs_done = sum(1 for r in rows if r["state"] == "done")
    rate = eff_rate(cfg)
    # 剩余体积估算：按每本已下完集的平均大小 × 剩余集数。没有已下完集时
    # 估不出来就给 0，宁可少说一句也不编数字。
    left_bytes = 0
    for r in rows:
        if r["state"] == "done":
            continue
        denom = max(0, (r["track_count"] or 0) - (r["forbidden_count"] or 0))
        left = max(0, denom - (r["done_count"] or 0))
        avg = r.get("avg_size") or 0
        if avg and left:
            left_bytes += int(avg * left)
    done_bytes = sum(int(r.get("done_size") or 0) for r in rows)
    return {
        "version": __version__,
        "worker": worker_status,
        # 下载中登录态失效：任务页顶部据此给一条「去更新 Cookie」的提示条
        "auth": {"error": str(worker_status.get("auth_error") or "")},
        # 下载时段：窗口外线程会停手，界面显示「非下载时段 · HH:MM 继续」
        "schedule": dict(worker_status.get("schedule") or {}),
        "queue": {"jobs": len(rows), "done": done, "total": total,
                  "pending": pending, "jobs_done": jobs_done,
                  "rate": round(rate, 1),
                  "eta_hours": round(pending / rate, 1),
                  "left_bytes": left_bytes,
                  "done_bytes": done_bytes},
        "paths": {
            "data": str(cfg.data_dir),
            "library": str(cfg.library_dir or ""),
            "staging": str(cfg.staging_dir or Path(cfg.data_dir) / "staging"),
            "config": config_path,
        },
        "settings_brief": {
            "quality": cfg.quality, "per_hour": cfg.per_hour,
            "gap": [cfg.gap_min, cfg.gap_max],
            "auto_start": cfg.auto_start,
            "has_cookie": bool(cfg.cookie_string()),
            "min_free_gb": cfg.min_free_gb,
        },
    }


def render_jobs(cfg, rows: list[dict], *, running: bool) -> list[dict]:
    """任务卡列表。`running` 是线程此刻在不在跑，用来识别假「下载中」。"""
    rate = eff_rate(cfg)
    out = []
    for r in rows:
        total = r["track_count"] or 0
        done = r["done_count"] or 0
        # left / percent 与首页「待下载」同口径：扣掉会员专享、下不动的那些集
        forbidden = r["forbidden_count"] or 0
        denom = max(0, total - forbidden)
        left = max(0, denom - done)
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
            # 作者 / 演播 / 封面：任务卡的「这本书长什么样」。
            # 三个都可能为空（老库、识别时移动端接口没给），前端按空处理，
            # 不要在这里编占位串——「未知作者」比留白更吵。
            "author": r.get("author") or "",
            "narrator": r.get("narrator") or "",
            "cover": r.get("cover_url") or "",
            "folder": r["folder"] or "",
            "state": state,
            "label": INTERRUPTED_LABEL if interrupted else JOB_LABEL.get(state, state),
            "interrupted": interrupted,
            "track_count": total,
            "done_count": done,
            "forbidden_count": r["forbidden_count"] or 0,
            # 失败集数：任务卡上那个「N 集失败」入口的触发条件。
            # 老库/老测试构造的行可能没这一列，按 0 处理。
            "failed_count": r.get("failed_count") or 0,
            "left": left,
            "percent": (round(done * 100 / denom, 1) if denom
                        else (100 if total else 0)),
            "eta_hours": round(left / rate, 1) if denom else None,
            # 体积：已下完的和、平均每集大小、按平均值估算的剩余体积
            "done_bytes": int(r.get("done_size") or 0),
            "avg_bytes": int(r.get("avg_size") or 0),
            "left_bytes": int((r.get("avg_size") or 0) * left),
            "finished_at": r.get("finished_at"),
            "note": r["note"] or "",
            "order_no": r["order_no"],
        })
    return out


def render_tracks(rows, *, album_id: str, album_title: str = "",
                  counts: dict[str, int] | None = None,
                  matched: int = 0, limit: int = TRACK_PAGE,
                  offset: int = 0, max_tries: int = 3,
                  filter_state: str = "") -> dict:
    """集级抽屉的数据：这本书每一集怎么了。

    这里刻意**不做 IO**（不探 `.part` 在不在、不读文件大小之外的属性）：
    抽屉每点一次「重试」就会重新拉一次，为了显示一个「有断点」的小圆点
    去 stat 几百个文件，得不偿失。`file_size`/`qtype` 已经能说明问题。
    """
    out = []
    for r in rows:
        tries = int(r.tries or 0)
        # 撞满上限的集，下一轮会被 `if row.tries >= MAX_TRIES: continue` 直接
        # 跳过——用户看到的「重试了多次还是不下」就是这个状态，必须标出来，
        # 否则他会一直点「重试任务」而每轮都白跑。
        exhausted = bool(tries >= max_tries and r.state == "failed")
        out.append({
            "track_id": r.track_id,
            "idx": r.idx,
            "title": (r.title or "")[:80],
            "state": r.state,
            "label": TRACK_LABEL.get(r.state, r.state),
            "tries": tries,
            "max_tries": max_tries,
            "exhausted": exhausted,
            "note": (r.note or "")[:200],
            "qtype": r.qtype or "",
            "bitrate": r.bitrate or 0,
            "file_size": r.file_size or 0,
        })
    return {
        "album_id": album_id,
        "title": album_title,
        "filter": filter_state or "all",
        "counts": {s: int((counts or {}).get(s, 0)) for s in TRACK_LABEL},
        "matched": matched,
        "limit": limit,
        "offset": offset,
        "tracks": out,
    }


def render_settings(cfg, *, config_path: str = "") -> dict:
    """设置页表单的初值。口令与 Cookie 只给掩码，原文永远不出服务端。"""
    return {
        "quality": {"prefer": cfg.quality, "level": cfg.level},
        "rate": {"per_hour": cfg.per_hour, "gap_min": cfg.gap_min,
                 "gap_max": cfg.gap_max, "sync_minutes": cfg.sync_minutes},
        "risk": {"cooldown_min": cfg.cooldown_min,
                 "cooldown_max": cfg.cooldown_max,
                 "max_streak": cfg.max_risk_streak,
                 "trip_cooldown_min": cfg.trip_cooldown_min},
        "paths": {"library_dir": str(cfg.library_dir or ""),
                  "staging_dir": str(cfg.staging_dir or ""),
                  "data_dir": str(cfg.data_dir)},
        "web": {"host": cfg.web_host, "port": cfg.web_port,
                "token_masked": mask(cfg.web_token),
                "has_token": bool(cfg.web_token),
                "auto_start": cfg.auto_start,
                "idle_seconds": cfg.idle_seconds},
        "cookie": {"masked": mask(cfg.cookie_string()),
                   "has_cookie": bool(cfg.cookie_string())},
        "net": {
            # 表单里填的是「显式值」，0 = 自动。生效值单独给一份：
            # 页面上要能显示「现在是 12 秒」，而不是让用户去猜 min(30, 12)。
            "api_timeout": cfg.api_timeout or 0,
            "api_timeout_effective": resolve_api_timeout(
                cfg.timeout, cfg.api_timeout),
            "api_timeout_auto": DEFAULT_API_TIMEOUT,
            "timeout": cfg.timeout,
        },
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
        "schedule": {"window": getattr(cfg, "download_window", "") or ""},
        "defaults": DEFAULT_SETTINGS,
        "config_path": config_path,
    }
