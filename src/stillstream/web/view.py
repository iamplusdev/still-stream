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

# 「库里写着 running、线程其实没在跑」时的标签。不改状态本身——自愈逻辑
# 还要靠 running 认孤儿任务——只改给人看的那个词。
INTERRUPTED_LABEL = "已中断"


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
    total = sum(r["track_count"] or 0 for r in rows)
    jobs_done = sum(1 for r in rows if r["state"] == "done")
    rate = eff_rate(cfg)
    return {
        "version": __version__,
        "worker": worker_status,
        "queue": {"jobs": len(rows), "done": done, "total": total,
                  "pending": pending, "jobs_done": jobs_done,
                  "rate": round(rate, 1),
                  "eta_hours": round(pending / rate, 1)},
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
        },
    }


def render_jobs(cfg, rows: list[dict], *, running: bool) -> list[dict]:
    """任务卡列表。`running` 是线程此刻在不在跑，用来识别假「下载中」。"""
    rate = eff_rate(cfg)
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
            "left": left,
            "percent": round(done * 100 / total, 1) if total else 0,
            "eta_hours": round(left / rate, 1) if total else None,
            "finished_at": r.get("finished_at"),
            "note": r["note"] or "",
            "order_no": r["order_no"],
        })
    return out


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
        "config_path": config_path,
    }
