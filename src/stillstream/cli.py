# -*- coding: utf-8 -*-
"""命令行入口。

M1 命令：
  probe     列出某集的全部可用音质档位（含 trackQualityLevel 标定）
  fetch     下载单集，按降级链试地址并用 fileSize 反验档位
  album     列出专辑章节 + 元信息
  doctor    自检：配置 / Cookie / 指纹 / TLS

M2 命令：
  run       下载：带专辑只下这一张；不带则按队列顺序跑完
  add       把专辑加入下载队列（可一次加多个）
  jobs      任务列表 + 进度
  pause     暂停任务（当前集下完生效）
  resume    恢复暂停/失败的任
  rm        删除任务，可选连文件一起删

M3 命令：
  archive   把已下载的文件搬进媒体库、改正后缀、写标签、嵌封面
  renumber  按当前命名规则重排编号（只改名，不重下）

其他：
  cookie    从本机 PC 客户端读登录 Cookie 并复制到剪贴板（给 NAS 控制台粘贴）
"""
from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
import unicodedata
from pathlib import Path

from . import __version__, platform
from .adapters.catalog import fetch_album_meta
from .adapters.cookies import is_logged_in, load_cookies_from_config
from .adapters.sign_py import (PySignProvider, report_transport_name,
                               user_agent_from_device_info)
from .adapters.source_pc import PcSource, ProbeResult
from .archive import probe_audio
from .config import load_config
from .disk import check as disk_check
from .domain.models import (AlbumMeta, Quality, parse_album_id, parse_track_id,
                            type_score)
from .errors import XmdError
from .library import archive_album, meta_from_store, ready_to_archive
from .maintenance import renumber_album
from .naming import (album_folder, book_name, clean_title, index_width,
                     safe_name)
from .net import HttpClient, env_proxies
from .notify import Notifier, warn_if_silent
from .ratelimit import RateLimiter
from .pipeline import heal_jobs, run_targets
from .runner import RunReport, TrackBudget
from .store import Store


# ---------- 显示辅助 ----------
def human_size(n: int | float) -> str:
    if not n:
        return "-"
    size = float(n)
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024 or unit == "GB":
            return f"{size:.1f} {unit}" if unit != "B" else f"{int(size)} B"
        size /= 1024
    return f"{size:.1f} GB"


def show_url(url: str, full: bool) -> str:
    """默认只露 host，避免把带 token 的地址刷进日志。"""
    if full:
        return url
    head = url.split("?")[0]
    return head if len(head) <= 72 else head[:69] + "..."


def _print_urls(urls, full: bool) -> None:
    for u in urls:
        print(f"    {u.type:<9} {human_size(u.file_size):>9}  {show_url(u.url, full)}")


def _best(urls):
    return urls[0] if urls else None


# ---------- 子命令 ----------
def cmd_probe(args) -> int:
    cfg = load_config(args.config)
    if args.cookie:
        cfg.cookie = args.cookie
    quality = Quality.parse(args.quality or cfg.quality)
    track_id = parse_track_id(args.target)
    levels = tuple(int(x) for x in args.levels.split(",") if x.strip().isdigit())

    http = HttpClient(cfg.impersonate, cfg.timeout, cfg.api_timeout)
    with PcSource(cfg, http=http) as src:
        result = src.probe(track_id, levels=levels, with_paid=not args.no_paid)

    if args.json:
        print(json.dumps(_probe_to_dict(result, full_url=args.show_url),
                         ensure_ascii=False, indent=2))
        return 0

    print(f"曲目   {result.track_id}   {result.title}")
    print(f"传输   {http.tls_fingerprint}")
    print()

    if result.free_urls:
        print(f"免费明文档位（track/quality，共 {len(result.free_urls)} 个）")
        _print_urls(result.free_urls, args.show_url)
        chosen = quality.negotiate([u.type for u in result.free_urls])
        best = next((u for u in result.free_urls if u.type == chosen), None)
        if best:
            print(f"\n  {quality.value} 档选中：{best.type} "
                  f"（{best.bitrate}k / {human_size(best.file_size)}）")
        return 0

    print("track/quality 未返回明文地址 —— 这是付费 / VIP 集，")
    print("播放地址走 baseInfo 加密链路，下面按 trackQualityLevel 逐档标定：\n")

    if not result.paid and not result.errors:
        print("  没有可用档位。可能无权限（未购 / 非 VIP / 地区限制）。")
        return 1

    for lv in sorted(set(list(result.paid.keys()) + list(result.errors.keys()))):
        if lv in result.errors:
            print(f"  level={lv}  失败  {result.errors[lv]}")
            continue
        urls = result.paid[lv]
        best = _best(urls)
        print(f"  level={lv}  {len(urls)} 档   最高 {best.type} "
              f"（{best.bitrate}k / {human_size(best.file_size)}）")
        _print_urls(urls, args.show_url)
        print()

    ranked = {lv: urls for lv, urls in result.paid.items() if urls}
    if not ranked:
        return 0

    best_by_level = {lv: urls[0] for lv, urls in ranked.items()}
    global_best = max(best_by_level.values(), key=lambda p: type_score(p.type))

    print("标定结论")
    print("  各档最高：" + " / ".join(
        f"level={lv}:{u.type}({u.bitrate}k)"
        for lv, u in sorted(best_by_level.items())))

    # level 是否真的改变返回集合：若四个 level 完全一致，就别让人白改配置。
    signatures = {tuple(p.type for p in urls) for urls in ranked.values()}
    winners = [lv for lv, u in sorted(best_by_level.items())
               if type_score(u.type) == type_score(global_best.type)]

    if len(signatures) == 1:
        print(f"  {len(ranked)} 个 level 返回的档位集合完全相同 —— "
              "trackQualityLevel 对音质无影响，不必改配置。")
    else:
        print(f"  最高档 {global_best.type} 需要 level >= {min(winners)}")
        print(f"  写入 config.toml： [quality] level = {min(winners)}")

    print(f"  该集音质上限：{global_best.type}"
          f"（{global_best.bitrate}k，{human_size(global_best.file_size)}）"
          f"  编码 {global_best.codec}，落地 {global_best.ext}")
    if global_best.bitrate <= 64:
        print("  注意：上限只有 64k。若官方客户端能听到更高，说明该档需要"
              "另一条接口或更高账号权限，请把本段输出发回评估。")
    return 0


def cmd_fetch(args) -> int:
    """单集落地：按降级链试地址，并用 fileSize 反验档位。"""
    cfg = load_config(args.config)
    if args.cookie:
        cfg.cookie = args.cookie
    quality = Quality.parse(args.quality or cfg.quality)
    track_id = parse_track_id(args.target)

    http = HttpClient(cfg.impersonate, cfg.timeout, cfg.api_timeout)
    with PcSource(cfg, http=http) as src:
        track = src.track(track_id, quality=quality)

    chain = track.candidates(quality)
    if not chain:
        print("[error] 该集没有任何可下载地址（无权限或接口已变）。",
              file=sys.stderr)
        return 1

    base = Path(args.output) if args.output else Path(track_id)
    stem = base.with_suffix("") if base.suffix else base

    print(f"曲目   {track.track_id}   {track.title}")
    print(f"档位   {len(chain)} 个可选（按降级顺序）")
    print(f"传输   {http.tls_fingerprint}")
    print()

    got = None
    for idx, cand in enumerate(chain, 1):
        dest = Path(str(stem) + cand.ext)
        print(f"[{idx}/{len(chain)}] {cand.type:<8} {cand.bitrate:>4}k  "
              f"接口报 {human_size(cand.file_size):>9}  → {dest.name}")
        if args.dry_run:
            print(f"      {show_url(cand.url, args.show_url)}")
            continue
        try:
            size, served = http.download(
                cand.url, dest,
                headers={"Referer": platform.SOUND_URL.format(track_id=track_id)})
        except XmdError as e:
            print(f"      失败：{e}")
            continue
        got = (cand, dest, size)
        break

    if args.dry_run or got is None:
        return 0 if args.dry_run else 1

    cand, dest, size = got
    real = probe_audio(dest)
    print(f"\n落地   {dest}")
    print(f"大小   {human_size(size)}   编码 {cand.codec}   标称 {cand.bitrate}k")
    if real.playable:
        print(f"实测   {real.bitrate}k / {real.kind}"
              f" / {real.duration / 60:.1f} 分钟")
        if cand.bitrate and real.bitrate < cand.bitrate * 0.85:
            print(f"       注意：实际码率比档位标称低 "
                  f"{(1 - real.bitrate / cand.bitrate) * 100:.0f}%——"
                  f"`{cand.type}` 只是档位名，源文件本身就是这个码率。")
    if cand.file_size:
        ratio = size / cand.file_size
        if abs(ratio - 1) <= 0.02:
            print(f"校验   与接口 fileSize 相差 {abs(ratio - 1) * 100:.2f}% —— 档位正确")
        elif served and size >= served:
            # 服务端自己的 Content-Length 与落地字节一致：文件是完整的，
            # 偏的是接口报的 fileSize（客户端通道申请 256k、账号只给 192k 时
            # 常见，比例恒定）。这种情况不该判成「拿错档」。
            print(f"校验   接口报 {human_size(cand.file_size)}、实际 "
                  f"{human_size(size)}（{(ratio - 1) * 100:+.1f}%）—— 文件完整"
                  f"（服务端长度对得上），是接口报的尺寸偏了")
        else:
            print(f"校验   与接口 fileSize 相差 {(ratio - 1) * 100:+.1f}%"
                  f"（接口 {human_size(cand.file_size)}）—— 可能拿错档或被 CDN 替换")
    return 0


def _db_path(cfg, raw: str | None) -> Path:
    return Path(raw) if raw else cfg.data_dir / "tasks.db"


def _library_path(cfg, raw: str | None) -> Path | None:
    if raw:
        return Path(raw)
    return cfg.library_dir


def _staging_path(cfg, raw: str | None) -> Path:
    if raw:
        return Path(raw)
    return cfg.staging_dir or cfg.data_dir / "staging"


def _parse_gap(raw: str | None, cfg) -> tuple[float, float]:
    text = raw if raw is not None else f"{cfg.gap_min},{cfg.gap_max}"
    parts = [x for x in str(text).replace("，", ",").split(",") if x.strip()]
    if len(parts) != 2:
        raise ValueError("需要两段")
    lo, hi = float(parts[0]), float(parts[1])
    if lo < 0 or hi < lo:
        raise ValueError("区间非法")
    return lo, hi


def _build_limiter(cfg, args, gap: tuple[float, float]) -> RateLimiter:
    per_hour = getattr(args, "per_hour", None)
    return RateLimiter(
        per_hour=per_hour if per_hour is not None else cfg.per_hour,
        gap=gap,
        cooldown_min=(cfg.cooldown_min, cfg.cooldown_max),
        max_risk_streak=cfg.max_risk_streak,
        trip_cooldown_min=cfg.trip_cooldown_min)


def _label(report: RunReport) -> str:
    """列表里显示的书名：竖线后的运营说明不占屏幕宽度。"""
    return safe_name(report.title, drop_after_pipe=True, maxlen=26,
                     default=report.album_id)


def _print_summary(summaries, limiter: RateLimiter, http) -> None:
    """summaries = [(RunReport, counts), ...]。"""
    if not summaries:
        return
    print()
    if len(summaries) > 1:
        for r, counts in summaries:
            total = sum(counts.values())
            left = counts["pending"] + counts["failed"]
            print(f"  {_label(r):<26} "
                  f"{counts['done']:>4}/{total:<4} 集   "
                  f"本次 +{r.done:<4} 待下 {left}")
        print("-" * 66)

    done = sum(r.done for r, _ in summaries)
    skipped = sum(r.skipped for r, _ in summaries)
    failed = sum(r.failed for r, _ in summaries)
    forbidden = sum(r.forbidden for r, _ in summaries)
    elapsed = sum(r.elapsed for r, _ in summaries)

    print(f"完成   {done} 集   跳过 {skipped} 集   失败 {failed} 集   "
          f"无权限 {forbidden} 集")
    print(f"耗时   {_fmt_dur(elapsed)}")
    stats = limiter.stats()
    print(f"配额   {stats['served']} 集 / {stats['per_hour']} 集上限"
          f"   HTTP {http.request_count} 次")

    for r, counts in summaries:
        total = sum(counts.values())
        label = _label(r)
        print(f"库存   {label}  已完成 {counts['done']} / 共 "
              f"{total} 集   待下 {counts['pending'] + counts['failed']} 集")
        if r.folder:
            print(f"目录   {r.folder}")

    failures = [(tid, why) for r, _ in summaries for tid, why in r.failures]
    if failures:
        print("\n失败清单（重跑会自动重试，或用 --requeue 强制重排）：")
        for tid, why in failures[:10]:
            print(f"  {tid}  {why[:70]}")
        if len(failures) > 10:
            print(f"  ... 其余 {len(failures) - 10} 条")


def cmd_run(args) -> int:
    """带专辑 ID 就只下这一张，不带就按队列顺序把 pending 任务跑完。"""
    cfg = load_config(args.config)
    if args.cookie:
        cfg.cookie = args.cookie

    try:
        gap = _parse_gap(args.gap, cfg)
    except ValueError:
        print("[error] --gap 需要两段，例如 9,16（秒）", file=sys.stderr)
        return 1

    store = Store(_db_path(cfg, args.db))
    limiter = _build_limiter(cfg, args, gap)
    http = HttpClient(cfg.impersonate, cfg.timeout, cfg.api_timeout)
    staging = Path(args.staging) if args.staging else None
    library = _library_path(cfg, args.library)
    if library:
        library.mkdir(parents=True, exist_ok=True)
    quality = Quality.parse(args.quality or cfg.quality)

    target = getattr(args, "target", None)
    reports: list[RunReport] = []
    stopped = ""
    summaries: list = []
    # 命令行也走推送：Docker 里用 `command: ["loop"]` 纯后台跑时，
    # 用户唯一的反馈渠道就是手机上的消息。
    notify = Notifier.from_config(cfg, log=print)
    if notify is None:
        warn_if_silent(cfg, print)

    try:
        if target:
            album_id = parse_album_id(target)
            if args.requeue:
                n = store.requeue(album_id)
                print(f"已把 {n} 条失败章节重新排入队列\n")
        else:
            album_id = None
            if not args.dry_run:
                healed = heal_jobs(store)
                if healed.stale:
                    print(f"[warn] {healed.stale} 个任务卡在「下载中」，已放回队列")
                if healed.recovered:
                    print(f"[warn] 修复 {healed.recovered} 集："
                          "风控误伤的重试次数已归零")

        # 单专辑 / 队列走的还是同一个编排函数，区别只在 album_id 传不传
        with PcSource(cfg, http=http) as src:
            outcome = run_targets(
                cfg, store=store, source=src, limiter=limiter, http=http,
                album_id=album_id, budget=TrackBudget(args.limit),
                quality=quality, staging=staging, library=library,
                dry_run=args.dry_run, sync=not args.no_sync, notify=notify)
        reports = outcome.reports
        stopped = outcome.stopped

        summaries = [(r, store.counts(r.album_id)) for r in reports]
    finally:
        store.close()

    _print_summary(summaries, limiter, http)
    if stopped:
        print(f"\n[stop] {stopped}")
        return 130
    bad = sum(r.failed + r.forbidden for r, _ in summaries)
    return 0 if bad == 0 else 1


def cmd_archive(args) -> int:
    """把已落地的文件归档进媒体库：搬移 → 改正后缀 → 写标签 → 嵌封面。

    下载流程会在整张专辑下完后自动做这件事（`runner._settle_album`），
    这个命令留给两种场景：想先看后几集、不等下完就把已有章节收进库的，
    以及从旧版本升上来、文件还堆在暂存区没搬的用户。
    """
    cfg = load_config(args.config)
    album_id = parse_album_id(args.target)
    library = Path(args.library) if args.library else cfg.library_dir
    if not library:
        print("[error] 需要 --library，或在 config.toml 的 [paths] library_dir "
              "指定媒体库目录", file=sys.stderr)
        return 1

    db = Path(args.db) if args.db else cfg.data_dir / "tasks.db"
    store = Store(db)
    try:
        if not store.album(album_id):
            print(f"[error] 任务库里没有专辑 {album_id}，先跑 stillstream run 再归档",
                  file=sys.stderr)
            return 1

        ready, why = ready_to_archive(store, album_id)
        http = HttpClient(cfg.impersonate, cfg.timeout, cfg.api_timeout)
        meta = meta_from_store(store, album_id)
        print(f"专辑   {meta.title}   [{album_id}]")
        print(f"目录   {Path(library) / album_folder(meta)}")
        if not ready:
            print(f"[warn] {why}——这次会把已有的章节先收进库，缺的下完再补。")
        print()

        result = archive_album(store, album_id, library=Path(library), http=http,
                               refresh_meta=True, retag=args.retag,
                               dry_run=args.dry_run, log=print)
    finally:
        store.close()

    print()
    print(f"归档   {result.moved + result.in_place} 集入位    "
          f"{result.skipped} 集跳过    {result.missing} 集源缺失    "
          f"{result.failed} 集失败")
    print(f"目录   {result.dest_root}")
    for name, info in result.samples:
        minutes = info.duration / 60 if info.duration else 0
        print(f"  {name[:52]:<52} {minutes:5.1f} 分钟  "
              f"{info.bitrate:>3}k  {info.kind}")
    for line in result.errors:
        print(f"  [warn] {line}")
    if args.dry_run:
        print("\n（--dry-run：未搬移、未写标签）")
    else:
        print("\n下一步：在 Ting Reader 后台点一次『完整扫描』。")
    return 0 if result.ok else 1


# ---------- 任务队列 ----------
JOB_LABEL = {"pending": "排队", "running": "下载中", "paused": "已暂停",
             "done": "已完成", "failed": "待重试"}


def cmd_add(args) -> int:
    """把一个或多个专辑加入下载队列（顺序即添加顺序）。"""
    cfg = load_config(args.config)
    if args.cookie:
        cfg.cookie = args.cookie
    store = Store(_db_path(cfg, args.db))
    http = HttpClient(cfg.impersonate, cfg.timeout, cfg.api_timeout)
    added: list[tuple[str, str]] = []
    existed: list[tuple[str, str]] = []
    rejected: list[str] = []

    try:
        for target in args.targets:
            album_id = parse_album_id(target)
            title = folder = ""
            if not args.no_fetch:
                try:
                    meta = fetch_album_meta(http, album_id)
                    title = book_name(meta)
                    folder = album_folder(meta)
                except Exception as e:      # noqa: BLE001 - 加队列不该因元信息失败
                    print(f"[warn] {album_id} 元信息获取失败：{e}")
                # 接口对已下架专辑回 ret=404（PC）/"数据不存在"（移动端），
                # 字段全空。这种专辑进队列只会占位、跑起来必然失败，直接挡掉。
                if not title and not getattr(args, "force", False):
                    rejected.append(album_id)
                    continue
            is_new = store.add_job(album_id, title=title, folder=folder)
            (added if is_new else existed).append((album_id, title))
        rows = store.jobs()
        positions = {r["album_id"]: i for i, r in enumerate(rows, 1)}
    finally:
        store.close()

    for album_id in rejected:
        print(f"[skip] {album_id} 查不到专辑信息（可能已下架/删除），未入队。"
              f"确认要加就补 --force")

    for album_id, title in added:
        print(f"已加入    {album_id:<12} {title or '-'}   "
              f"队列第 {positions.get(album_id, '?')} 位")
    for album_id, title in existed:
        print(f"已在队列  {album_id:<12} {title or '-'}   "
              f"队列第 {positions.get(album_id, '?')} 位")

    print(f"\n队列共 {len(rows)} 个任务。`stillstream run` 按顺序开始，"
          f"`stillstream jobs` 看进度。")
    return 0


def cmd_jobs(args) -> int:
    """任务列表 + 进度。"""
    cfg = load_config(args.config)
    store = Store(_db_path(cfg, args.db))
    try:
        rows = store.jobs()
    finally:
        store.close()

    if args.json:
        print(json.dumps(rows, ensure_ascii=False, indent=2))
        return 0
    if not rows:
        print("队列为空。用 `stillstream add <albumId>` 添加任务。")
        return 0

    print(f"{'#':>3}  {'专辑ID':<12} {'状态':<6} {'进度':>10}  书名")
    for i, r in enumerate(rows, 1):
        total = r["track_count"] or 0
        done = r["done_count"] or 0
        progress = f"{done}/{total}" if total else "未同步"
        label = JOB_LABEL.get(r["state"], r["state"])
        print(f"{i:>3}  {r['album_id']:<12} {label:<6} {progress:>10}  "
              f"{safe_name(r['title'], drop_after_pipe=True, maxlen=34, default='-')}")
        if r["note"]:
            print(f"     └ {r['note'][:64]}")
    return 0


TRACK_LABEL = {"pending": "排队", "done": "完成", "failed": "失败",
               "forbidden": "无权限", "skipped": "跳过"}


def cmd_order(args) -> int:
    """调整队列顺序；不带 target 就只打印当前顺序。

    队列是**顺序执行**的（并发会同时吃掉几份配额，风控信号也混在一起），
    所以「谁先跑」就是下载顺序本身。想先听某本书，把它挪到队首即可。
    """
    cfg = load_config(args.config)
    store = Store(_db_path(cfg, args.db))
    try:
        if args.target:
            album_id = parse_album_id(args.target)
            if not store.job(album_id):
                print(f"[error] {album_id} 不在队列里", file=sys.stderr)
                return 1
            store.move_job(album_id, args.to_opt or args.where or "top")
        rows = store.jobs()
    finally:
        store.close()

    if not rows:
        print("队列为空。用 `stillstream add <albumId>` 添加任务。")
        return 0
    for i, r in enumerate(rows, 1):
        total = r["track_count"] or 0
        done = r["done_count"] or 0
        label = JOB_LABEL.get(r["state"], r["state"])
        print(f"{i:>3}. {r['album_id']:<12} {label:<6} "
              f"{done}/{total or '?'}  "
              f"{safe_name(r['title'], drop_after_pipe=True, maxlen=34, default='-')}")
    return 0


def _pad(text: str, width: int, *, right: bool = False) -> str:
    """按**显示宽度**补齐：中文占两列，`f"{s:<26}"` 按字符数补必然歪。

    表格里一列标题混着中英文时，这个差别肉眼可见——而这个命令的输出是给人
    一行行看「少了哪几集」的，歪了就得多花时间对齐。
    """
    w = sum(2 if unicodedata.east_asian_width(c) in "WF" else 1 for c in text)
    fill = " " * max(0, width - w)
    return fill + text if right else text + fill


def _gap_of(store, album_id: str) -> dict:
    """三方对账：章节清单（应有）× 每集状态（以为）× 磁盘文件（实际）。

    只信任何一个都会骗人：state=done 但文件被删/被移走，或者文件在而任务库
    没记。所以要同时看。
    """
    job = store.job(album_id) or {}
    tracks = store.all_tracks(album_id)
    missing: list = []          # 没落地：pending / failed / forbidden / skipped
    ghosts: list = []           # 记成 done，但盘上找不到
    for t in tracks:
        if t.state == "done":
            if not t.path or not Path(t.path).exists():
                ghosts.append(t)
        else:
            missing.append(t)
    return {"album_id": album_id,
            "title": job.get("title") or "",
            "state": job.get("state") or "",
            "total": len(tracks),
            "done": len(tracks) - len(missing) - len(ghosts),
            "missing": missing, "ghosts": ghosts}


def cmd_gaps(args) -> int:
    """列出「本该有、但盘上没有」的集，并给出下一步命令。

    为什么不只看 job 的 done/total：那个数字算的是**状态**，而用户关心的是
    **文件**。一个专辑可以 3063/3063 done，同时中间少了 47 个文件。
    """
    cfg = load_config(args.config)
    store = Store(_db_path(cfg, args.db))
    repaired: dict[str, int] = {}
    try:
        if args.target:
            ids = [parse_album_id(args.target)]
        else:
            ids = [r["album_id"] for r in store.jobs()]
        reports = [_gap_of(store, aid) for aid in ids]
        if args.repair:
            # 只把「状态 done 但文件不在」的集退回 pending。这类集重下不会
            # 覆盖任何东西（文件确实没了），所以是安全的；而 failed 的集
            # 交给 `resume --requeue`，那边会按用户的意愿成批放回。
            for r in reports:
                if r["ghosts"]:
                    n = store.reopen([t.track_id for t in r["ghosts"]])
                    repaired[r["album_id"]] = n
    finally:
        store.close()

    gaps = [r for r in reports if r["missing"] or r["ghosts"]]
    if args.json:
        print(json.dumps([{
            "album_id": r["album_id"], "title": r["title"],
            "total": r["total"], "done": r["done"],
            "missing": [{"idx": t.idx, "title": t.title, "state": t.state,
                         "note": t.note} for t in r["missing"]],
            "ghosts": [{"idx": t.idx, "title": t.title, "path": t.path}
                       for t in r["ghosts"]],
        } for r in gaps], ensure_ascii=False, indent=2))
        return 0

    if not reports:
        print("队列为空。用 `stillstream add <albumId>` 添加任务。")
        return 0
    if not gaps:
        print(f"[完好] {len(reports)} 个任务的章节都齐了（按任务库记录）。")
        return 0

    for r in gaps:
        total = r["total"] or "?"
        print(f"\n{r['album_id']}  "
              f"{safe_name(r['title'], drop_after_pipe=True, maxlen=34, default='-')}")
        by_state: dict[str, int] = {}
        for t in r["missing"]:
            by_state[t.state] = by_state.get(t.state, 0) + 1
        detail = " · ".join(f"{TRACK_LABEL.get(k, k)} {v}"
                            for k, v in sorted(by_state.items()))
        line = f"  {total} 集，已落地 {r['done']}，缺 {len(r['missing'])}"
        if detail:
            line += f"（{detail}）"
        print(line)

        shown = r["missing"] if args.all else r["missing"][:args.limit]
        if shown:
            print(f"  {_pad('编号', 5, right=True)}  {_pad('标题', 26)} "
                  f"{_pad('状态', 7)}原因")
            for t in shown:
                # 用 split("\n") 而不是 splitlines()：后者对空串返回 []，
                # 取 [0] 就 IndexError。而「排队中、还没跑过」的集 note 正是空的，
                # 也就是新加的任务一查必崩。
                note = (t.note or "").split("\n")[0][:44]
                label = TRACK_LABEL.get(t.state, t.state)
                print(f"  {t.idx:>5}  {_pad(safe_name(t.title, maxlen=26), 26)} "
                      f"{_pad(label, 7)}{note}")
            if len(r["missing"]) > len(shown):
                print(f"  …… 还有 {len(r['missing']) - len(shown)} 条，"
                      f"--all 看全部")

        if r["ghosts"]:
            print(f"  另有 {len(r['ghosts'])} 集标记为「完成」但盘上没有"
                  f"（被删/被移走/路径变了）：")
            shown_ghosts = r["ghosts"] if args.all else r["ghosts"][:5]
            for t in shown_ghosts:
                print(f"  {t.idx:>5}  {_pad(safe_name(t.title, maxlen=26), 26)} "
                      f"{t.path or '(无路径)'}")
            if len(r["ghosts"]) > len(shown_ghosts):
                print(f"        …… 还有 {len(r['ghosts']) - len(shown_ghosts)} 条"
                      f"（--all 看全部）")

        aid = r["album_id"]
        print("  下一步：")
        n_failed = by_state.get("failed", 0)
        if n_failed:
            print(f"    stillstream resume {aid} --requeue   "
                  f"# 把 {n_failed} 条失败集放回队列")
        if r["ghosts"]:
            if repaired.get(aid):
                print(f"   （{repaired[aid]} 条 ghost 已退回队列，"
                      f"直接 `run {aid}` 就会重下）")
            else:
                print(f"    stillstream gaps {aid} --repair      "
                      f"# 把 {len(r['ghosts'])} 条 ghost 退回队列")
        print(f"    stillstream run {aid}                # 接着下缺的")

    if repaired:
        n = sum(repaired.values())
        print(f"\n[已修复] {n} 条「状态 done 但文件不在」的记录已退回 pending，"
              f"下次 `run` 会重下它们。")

    print("\n提示：`resume --requeue` 会把失败集的 tries 清零；"
          "如果失败原因是 403/地址过期，重跑会自动取一条新地址。")
    return 0


def cmd_pause(args) -> int:
    """暂停任务。正在下载的那本会在当前集结束后停下。"""
    cfg = load_config(args.config)
    store = Store(_db_path(cfg, args.db))
    changed = 0
    try:
        for target in args.targets:
            album_id = parse_album_id(target)
            job = store.job(album_id)
            if not job:
                print(f"[skip] {album_id} 不在队列里")
                continue
            if job["state"] in ("done", "paused"):
                print(f"[skip] {album_id} 当前是「{JOB_LABEL[job['state']]}」，"
                      f"无需暂停")
                continue
            store.set_job_state(album_id, "paused", note="用户暂停")
            print(f"已暂停   {album_id}   {safe_name(job['title'], drop_after_pipe=True, maxlen=30, default='')}".rstrip())
            changed += 1
    finally:
        store.close()

    if changed:
        print("\n正在跑的那本会在**当前这一集下载完后**停下——"
              "循环每集开头读一次任务状态，不会把半集文件留在盘上。")
    return 0


def cmd_resume(args) -> int:
    """把暂停/失败的任放回队列。"""
    cfg = load_config(args.config)
    store = Store(_db_path(cfg, args.db))
    changed = 0
    try:
        for target in args.targets:
            album_id = parse_album_id(target)
            job = store.job(album_id)
            if not job:
                print(f"[skip] {album_id} 不在队列里，先 `stillstream add`")
                continue
            if args.requeue:
                n = store.requeue(album_id)
                print(f"         重排 {n} 条失败章节")
            store.set_job_state(album_id, "pending", note="")
            print(f"已恢复   {album_id}   {safe_name(job['title'], drop_after_pipe=True, maxlen=30, default='')}".rstrip())
            changed += 1
    finally:
        store.close()

    if changed:
        print("\n`stillstream run` 会按队列顺序继续。")
    return 0


def _within_roots(path: Path, roots: list[Path]) -> bool:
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


def cmd_rm(args) -> int:
    """删除任务；带 --with-files 时连已落地文件一起删（必须 --yes 确认）。"""
    cfg = load_config(args.config)
    store = Store(_db_path(cfg, args.db))
    roots = [p for p in (_library_path(cfg, args.library),
                         _staging_path(cfg, None), cfg.data_dir) if p]

    try:
        for target in args.targets:
            album_id = parse_album_id(target)
            job = store.job(album_id)
            album = store.album(album_id)
            if not job and not album:
                print(f"[skip] {album_id} 不在任务库里")
                continue

            title = safe_name((job or album or {}).get("title"),
                              drop_after_pipe=True, maxlen=28, default="")
            recorded = store.recorded_paths(album_id)
            files = _existing_files(recorded)

            # 只删任务：库记录走掉，文件原样留着
            if not args.with_files:
                n_tracks, _ = store.delete_job(album_id)
                print(f"已删除   任务 {album_id}{_suffix(title)}"
                      f"（{n_tracks} 条章节记录）")
                if files:
                    print(f"         保留 {len(files)} 个已下载文件"
                          f"（加 --with-files 一并删除）")
                continue

            # 预览阶段**不动库**：任务记录删了就没法再确认删除文件，
            # 用户得重新 add 一遍才能补 --yes。
            if not args.yes:
                if not files:
                    print(f"将删除   任务 {album_id}   {title}")
                    print("         还没有已落地的文件；确认后加 --yes 执行")
                    continue
                outside = [p for p in files if not _within_roots(p, roots)]
                print(f"将删除   任务 {album_id}   {title}")
                print(f"         连带 {len(files)} 个文件：")
                for p in files[:20]:
                    print(f"           {p}")
                if len(files) > 20:
                    print(f"           ... 其余 {len(files) - 20} 个")
                if outside:
                    print(f"         [warn] 其中 {len(outside)} 个不在配置的"
                          f"库目录内，请自行确认")
                print("         未删除任何东西（任务也保留）。确认无误后加 --yes 重跑。")
                continue

            # 先删文件再删记录：文件删挂了还能留下记录重试。
            # 预览里警告过的库外路径，执行时同样要挡住——库记录可能被手改过，
            # 或文件被搬到了别处，不能因为带了 --yes 就删到配置目录外面去。
            removed = failed = skipped = 0
            for p in files:
                if not _within_roots(p, roots):
                    skipped += 1
                    print(f"         [skip] {p} 不在库目录内，未删除")
                    continue
                try:
                    p.unlink()
                    removed += 1
                    parent = p.parent
                    if parent.is_dir() and not any(parent.iterdir()):
                        parent.rmdir()
                except OSError as e:
                    failed += 1
                    print(f"         [warn] {p.name} 删除失败：{e}")

            n_tracks, _ = store.delete_job(album_id)
            print(f"已删除   任务 {album_id}{_suffix(title)}"
                  f"（{n_tracks} 条章节记录）")
            print(f"         删除 {removed} 个文件"
                  + (f"，{skipped} 个库外跳过" if skipped else "")
                  + (f"，{failed} 个失败（记录已删，文件需手动处理）" if failed else ""))
    finally:
        store.close()
    return 0


def _suffix(text: str) -> str:
    """有书名才补两格空白，没书名不留一串空尾。"""
    return f"   {text}" if text else ""


def _existing_files(recorded: list[str]) -> list[Path]:
    """去重并过滤掉已经不存在的文件（上次删一半、手工移走都会造成这种记录）。"""
    files: list[Path] = []
    seen: set[str] = set()
    for raw in recorded:
        p = Path(raw)
        if str(p) in seen or not p.is_file():
            continue
        seen.add(str(p))
        files.append(p)
    return files


def _album_dirs_from_store(store, album_id: str, roots: list[Path]) -> list[Path]:
    """从任务库里的 path 反推实际专辑目录。

    不能只按当前命名规则拼目录名：规则改过之后，老文件还在旧目录里
    （比如 `上门龙婿 ／ 演播 经致听书`）。按已记录路径反推才不会漏。
    """
    dirs: list[Path] = []
    for row in store.all_tracks(album_id):
        if not row.path:
            continue
        path = Path(row.path)
        for root in roots:
            try:
                rel = path.resolve().relative_to(root.resolve())
            except (ValueError, OSError):
                continue
            if len(rel.parts) >= 2:
                candidate = root / rel.parts[0]
                if candidate not in dirs:
                    dirs.append(candidate)
            break
    return dirs


def cmd_renumber(args) -> int:
    """按当前规则重排编号（只改名，不动音频内容）。"""
    cfg = load_config(args.config)
    album_id = parse_album_id(args.target)
    store = Store(_db_path(cfg, args.db))
    try:
        album = store.album(album_id)
        if not album:
            print(f"[error] 任务库里没有专辑 {album_id}，先跑 stillstream run 再重排",
                  file=sys.stderr)
            return 1

        meta = AlbumMeta(album_id=album_id, title=album.get("title") or "")
        meta.author = album.get("author") or ""
        meta.narrator = album.get("narrator") or ""
        folder = album_folder(meta)
        total = int(album.get("total") or 0) or sum(store.counts(album_id).values())

        roots = [p for p in (_library_path(cfg, args.library),
                             _staging_path(cfg, None)) if p and p.is_dir()]
        dirs = _album_dirs_from_store(store, album_id, roots)
        if not dirs:
            dirs = [r / folder for r in roots if (r / folder).is_dir()]
        if not dirs:
            print(f"[error] 找不到专辑目录（新名 {folder}）\n"
                  f"        已查找："
                  + ("、".join(str(r) for r in roots) or "无可用库目录"),
                  file=sys.stderr)
            return 1

        width = index_width(total)
        print(f"专辑   {meta.title}   [{album_id}]")
        print(f"总集数 {total}   → 编号位宽 {width} 位"
              f"（{str(1).zfill(width)} … {str(total).zfill(width)}）")
        if args.dry_run:
            print("（--dry-run：只看改名结果，不动文件）")
        print()

        total_moved = total_same = total_conflict = 0
        for album_dir in dirs:
            root = next((r for r in roots
                         if _within_roots(album_dir, [r])), album_dir.parent)
            target = root / folder
            budget = max(60, 240 - len(str(target)))

            print(f"目录   {album_dir}")
            if album_dir != target:
                print(f"       → {target.name}")
            report = renumber_album(store, album_dir, total=total,
                                    max_chars=budget, dest_root=target,
                                    album_title=meta.title,
                                    dry_run=args.dry_run)
            total_moved += report.done
            total_same += report.skipped
            total_conflict += len(report.collisions)
            print(f"       {report.done} 个改名   {report.skipped} 个已是新名   "
                  f"{len(report.collisions)} 个冲突")
        print()
        print(f"合计   改名 {total_moved}   无需改 {total_same}   "
              f"冲突 {total_conflict}")
        if total_conflict:
            print("冲突的文件标题重复，目标名已存在，未改名——请人工确认后再处理。")
        elif not args.dry_run and total_moved:
            print("任务库路径已同步，续传不会把改过名的文件当成缺集。")
    finally:
        store.close()
    return 0


def _fmt_dur(sec: float) -> str:
    sec = int(max(0, sec))
    h, rest = divmod(sec, 3600)
    m, s = divmod(rest, 60)
    return f"{h}h{m:02d}m{s:02d}s" if h else f"{m}m{s:02d}s"


def _probe_to_dict(result: ProbeResult, *, full_url: bool) -> dict:
    def dump(urls):
        return [{"type": u.type, "bitrate": u.bitrate, "codec": u.codec,
                 "size": u.file_size,
                 "url": u.url if full_url else show_url(u.url, False)}
                for u in urls]

    return {
        "track_id": result.track_id,
        "title": result.title,
        "free": dump(result.free_urls),
        "paid": {str(lv): dump(urls) for lv, urls in result.paid.items()},
        "errors": {str(lv): msg for lv, msg in result.errors.items()},
    }


def cmd_album(args) -> int:
    cfg = load_config(args.config)
    if args.cookie:
        cfg.cookie = args.cookie
    album_id = parse_album_id(args.target)
    http = HttpClient(cfg.impersonate, cfg.timeout, cfg.api_timeout)

    with PcSource(cfg, http=http) as src:
        album = src.album(album_id)
    meta = fetch_album_meta(http, album_id)
    if meta.title and meta.title != album.title:
        print(f"[note] 曲目列表标题={album.title!r}，元信息标题={meta.title!r}")

    if args.json:
        print(json.dumps({
            "album_id": album.album_id,
            "title": album.title,
            "total": album.total,
            "meta": {"author": meta.author, "narrator": meta.narrator,
                     "cover": meta.cover_url, "category": meta.category,
                     "intro": meta.intro[:200], "finished": meta.finished},
            "tracks": [{"index": t.index, "id": t.track_id, "title": t.title}
                       for t in album.tracks],
        }, ensure_ascii=False, indent=2))
        return 0

    print(f"专辑   {album.title}   [{album.album_id}]")
    print(f"作者   {meta.author or '-'}    演播   {meta.narrator or '-'}")
    print(f"封面   {meta.cover_url or '-'}")
    print(f"章节   {album.total} 集{'（已完结）' if meta.finished else ''}")
    print()
    for t in album.tracks[:args.limit]:
        print(f"  {t.index:>4}  {t.track_id:<12} {t.title}")
    if album.total > args.limit:
        print(f"  ... 其余 {album.total - args.limit} 集（--limit 调整）")
    return 0


def cmd_web(args) -> int:
    """启动内置控制台：下载、队列、设置、日志都在浏览器里。"""
    from .web import Worker, serve

    cfg = load_config(args.config)
    if getattr(args, "cookie", None):
        cfg.cookie = args.cookie

    autopilot = None
    if getattr(args, "no_autostart", False):
        autopilot = False
    worker = Worker(config_path=args.config or cfg.source_path,
                    default_autopilot=autopilot)
    try:
        serve(cfg, worker=worker, host=args.host, port=args.port,
              open_browser=args.open)
    except OSError as e:
        print(f"[error] 无法监听 {args.host or cfg.web_host}:"
              f"{args.port or cfg.web_port} —— {e}", file=sys.stderr)
        print("        端口被占用就换一个：stillstream web --port 8766", file=sys.stderr)
        return 1
    return 0


def _audit_device_info(path: Path) -> tuple[str, bool]:
    """给采集回来的指纹做体检：字段够不够、UA 是不是无头浏览器。

    最常见的两个坑都「看起来成功了」：粘贴被截断（JSON 合法但少一半字段），
    或者图省事用无头浏览器（UA 里带 Headless）。它们要跑起来才会暴露——
    每一集都被风控打回来。
    """
    try:
        info = json.loads(path.read_text(encoding="utf-8"))
    except OSError as e:
        return f"{path}（读不出来：{e.strerror or e}）", False
    except ValueError as e:
        return f"{path}（不是合法 JSON：{str(e)[:40]}）", False
    if not isinstance(info, dict):
        return f"{path}（内容不是 JSON 对象）", False
    missing = [k for k in ("HW5", "GJ2", "ew1", "HK3", "acd", "adi")
               if not info.get(k)]
    if missing:
        why = "（canvas / GPU 指纹没采到）" if {"acd", "adi"} & set(missing) else ""
        return f"{path}（缺 {'/'.join(missing)}{why}，建议重采）", False
    ua = user_agent_from_device_info(info) or ""
    if "Headless" in ua:
        return f"{path}（UA 是无头浏览器，请用日常 Chrome 重采）", False
    return f"{path}（{len(info)} 字段）", True


def cmd_doctor(args) -> int:
    cfg = load_config(args.config)
    ok = True

    def line(label: str, value: str, good: bool | None = None) -> None:
        nonlocal ok
        mark = "-" if good is None else ("OK  " if good else "FAIL")
        if good is False:
            ok = False
        print(f"[{mark}] {label:<12} {value}")

    print(f"stillstream {__version__}")
    print()
    line("配置文件", str(cfg.source_path) if cfg.source_path else "未找到（用默认值）")

    try:
        cookies = load_cookies_from_config(cfg)
        line("Cookie", f"{len(cookies)} 条", True)
        line("登录态", "含 1&_token" if is_logged_in(cookies) else "缺少 1&_token",
             is_logged_in(cookies))
        device_names = {"install_id", "channel", "1&_device"}
        line("PC 设备身份", f"{len(device_names & {c['name'] for c in cookies})}/3",
             device_names <= {c["name"] for c in cookies})
    except XmdError as e:
        line("Cookie", str(e).splitlines()[0], False)

    di = cfg.device_info_path()
    if di:
        detail, healthy = _audit_device_info(di)
        line("设备指纹", detail, healthy)
    else:
        line("设备指纹", "未提供，付费集将用内置模板（更易风控）", None)

    http = HttpClient(cfg.impersonate, cfg.timeout, cfg.api_timeout)
    line("传输指纹", http.tls_fingerprint)
    # 两档分开写：「取地址超时」和「下载超时」在日志里都只有一句「N 秒无数据」，
    # 出问题时先要能一眼看出这两档各是多少。
    line("超时", f"接口 {http.api_timeout:g} 秒 / 音频流 {cfg.timeout} 秒")
    # 代理是静默生效的（trust_env），配置里看不到，却能让断点续传彻底失效：
    # 缓存代理会把 Range 吃掉回整份 200，再按 8 MiB 截断。查「下到 8 MB 就断」
    # 之前，先看这一行。
    proxies = env_proxies()
    if proxies:
        name, value = next(iter(proxies.items()))
        line("代理", f"{name}={value}（Range/续传可能被吃掉）", None)
    else:
        line("代理", "未设置，直连", True)

    # 盘满以前只以「本轮异常：OSError」的形式出现，看到时往往已经白白中止
    # 过几轮。这里直接给余量：一眼对上「是不是没地方写了」，也能提前发现
    # NAS 快满（一集 5~12 MB，2 GB 只够两百来集）。
    staging = cfg.staging_dir or cfg.data_dir / "staging"
    st = disk_check(staging, cfg.min_free_gb)
    line("暂存区空间", st.line(), st.ok if st.known else None)
    if cfg.library_dir:
        lib = disk_check(cfg.library_dir, cfg.min_free_gb)
        line("媒体库空间", lib.line(), lib.ok if lib.known else None)

    if args.sign:
        # 只测一次很容易骗人：这条链路是「偶发被掐」，平时一次就能过，
        # 真跑起来一集一次，几百次里断几次就够整轮停手了。
        times = max(1, int(getattr(args, "sign_times", 1) or 1))
        done, last_len, first_err = 0, 0, ""
        signer = PySignProvider(str(di) if di else None)
        try:
            signer.open()
            for _ in range(times):
                last_len = len(signer.sign())
                done += 1
        except Exception as e:       # noqa: BLE001
            first_err = f"{type(e).__name__}: {e}"
        finally:
            signer.close()
        if done == times:
            line("签名链路", f"ok {times}/{times}，长度 {last_len}", True)
            line("签名通道", report_transport_name())
        else:
            line("签名链路", f"ok {done}/{times} 次后失败 {first_err}", False)

    print()
    if di:
        print(f"提示：设备指纹来自 {di.name}，换浏览器 / 换机器 / Chrome 大版本更新后建议重采一次。")
    else:
        print("提示：付费集要拿到真实签名，需要一份真实浏览器的设备指纹——"
              "用 tools/collect-device-info.js 采一份放进数据目录，"
              "详见 README「设备指纹：采一份自己的」。")
    return 0 if ok else 1


def _copy_to_clipboard(text: str) -> bool:
    """尽量把整串文本放进系统剪贴板；没有可用的工具或失败就返回 False。"""
    if sys.platform == "win32":
        cmds = [["clip"]]
    elif sys.platform == "darwin":
        cmds = [["pbcopy"]]
    else:
        cmds = [["wl-copy"], ["xclip", "-selection", "clipboard"],
                ["xsel", "--clipboard", "--input"]]
    for cmd in cmds:
        if shutil.which(cmd[0]) is None:
            continue
        try:
            done = subprocess.run(cmd, input=text, text=True, timeout=5,
                                  check=False)
        except (OSError, subprocess.SubprocessError):
            continue
        if done.returncode == 0:
            return True
    return False


def cmd_cookie(args) -> int:
    """从本机 PC 客户端读登录 Cookie 并复制到剪贴板。

    给「控制台跑在 NAS、浏览器在 PC 上」的场景用：PC 上执行一条命令，
    到 NAS 控制台的 设置 → 账号与网络 → Cookie 框粘贴保存即可，不用抓包，
    也不用上传文件。
    """
    from .adapters.client_cookie import (ClientCookieError, cookie_from_db,
                                        find_client_db)

    db = Path(args.db) if args.db else find_client_db()
    if db is None:
        raise XmdError(
            "这台电脑上没找到喜马拉雅 PC 客户端的数据"
            "（%APPDATA%\\Ximalaya SetUp\\db\\xima.db）。"
            "确认已安装并登录官方 PC 客户端；装在别处可以用 --db 指定库文件。")
    try:
        cookie = cookie_from_db(db)
    except ClientCookieError as e:
        raise XmdError(str(e)) from e

    print(f"已从 PC 客户端读取 Cookie：{len(cookie)} 字符")
    print()
    print(cookie)
    print()
    tip = "到 NAS 控制台的 设置 → 账号与网络 → Cookie 粘贴整串后点保存"
    if args.no_copy:
        print(f"请手动选中上面那一整行复制，{tip}。")
    elif _copy_to_clipboard(cookie):
        print(f"已复制到剪贴板，{tip}。")
    else:
        print(f"没能自动复制，请手动选中上面那一整行复制，{tip}。")
    return 0


# ---------- 解析 ----------
def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="stillstream",
        description="喜马拉雅 PC 通道下载与 Ting Reader 归档")
    parser.add_argument("--config", help="指定 config.toml 路径")
    parser.add_argument("--cookie", help="临时覆盖 Cookie 字符串")
    parser.add_argument("--version", action="version", version=__version__)
    sub = parser.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("probe", help="列出某集全部可用音质档位")
    p.add_argument("target", help="trackId 或 /sound/<id> 链接")
    p.add_argument("--levels", default="0,1,2,3",
                   help="付费集标定用的 trackQualityLevel 列表，默认 0,1,2,3")
    p.add_argument("--quality", default=None, help="high / standard / low")
    p.add_argument("--no-paid", action="store_true",
                   help="不做付费链路标定（少打 4 次 baseInfo）")
    p.add_argument("--show-url", action="store_true", help="打印完整地址")
    p.add_argument("--json", action="store_true", help="输出 JSON")
    p.set_defaults(func=cmd_probe)

    f = sub.add_parser("fetch", help="下载单集（验证音质/链路）")
    f.add_argument("target", help="trackId 或 /sound/<id> 链接")
    f.add_argument("-o", "--output", help="输出路径；默认 <trackId><后缀>")
    f.add_argument("--quality", default=None, help="high / standard / low")
    f.add_argument("--dry-run", action="store_true", help="只列地址，不下载")
    f.add_argument("--show-url", action="store_true", help="打印完整地址")
    f.set_defaults(func=cmd_fetch)

    r = sub.add_parser("run", help="下载：给专辑下这一张，不给则跑完整个队列")
    r.add_argument("target", nargs="?", default=None,
                   help="albumId 或 /album/<id>；省略则按队列顺序跑")
    r.add_argument("--limit", type=int, default=None,
                   help="本次总共最多处理多少集（队列模式下跨专辑共享）")
    r.add_argument("--quality", default=None, help="high / standard / low")
    r.add_argument("--per-hour", type=int, default=None,
                   help="每小时最多下载多少集（默认读 [rate] per_hour，缺省 300）")
    r.add_argument("--gap", default=None,
                   help="曲间随机间隔秒，如 9,16（默认读 [rate]）")
    r.add_argument("--staging", default=None, help="落地目录（默认 data_dir/staging）")
    r.add_argument("--library", default=None,
                   help="媒体库目录；整本下完后整体入库并写标签（默认读 [paths]）")
    r.add_argument("--db", default=None, help="任务库路径（默认 data_dir/tasks.db）")
    r.add_argument("--requeue", action="store_true", help="把失败章节重新排队")
    r.add_argument("--no-sync", action="store_true",
                   help="用任务库缓存的章节清单，不重新拉列表（省几十次请求）")
    r.add_argument("--dry-run", action="store_true", help="只列计划，不下载")
    r.set_defaults(func=cmd_run)

    q = sub.add_parser("add", aliases=["queue"], help="把专辑加入下载队列")
    q.add_argument("targets", nargs="+", help="一个或多个 albumId")
    q.add_argument("--no-fetch", action="store_true",
                   help="不查元信息（只存 ID，列表里显示为空书名）")
    q.add_argument("--force", action="store_true",
                   help="查不到元信息（专辑已下架）也照样入队")
    q.add_argument("--db", default=None, help="任务库路径")
    q.set_defaults(func=cmd_add)

    j = sub.add_parser("jobs", help="查看任务队列与进度")
    j.add_argument("--db", default=None, help="任务库路径")
    j.add_argument("--json", action="store_true", help="输出 JSON")
    j.set_defaults(func=cmd_jobs)

    g = sub.add_parser("gaps",
                       help="缺集定位：任务库 × 磁盘对账，列出该有没有的集")
    g.add_argument("target", nargs="?", default=None,
                   help="albumId 或 /album/<id>；省略则查全部任务")
    g.add_argument("--db", default=None, help="任务库路径")
    g.add_argument("--limit", type=int, default=20,
                   help="每张专辑最多列多少条（默认 20，配合 --all 看全部）")
    g.add_argument("--all", action="store_true", help="列出全部缺口")
    g.add_argument("--json", action="store_true", help="输出 JSON（脚本对账用）")
    g.add_argument("--repair", action="store_true",
                   help="把「状态 done 但文件不在」的集退回队列（只改状态，不动文件）")
    g.set_defaults(func=cmd_gaps)

    od = sub.add_parser("order", help="调整队列顺序（下先下哪本）")
    od.add_argument("target", nargs="?", default=None,
                    help="albumId 或 /album/<id>；省略则只打印当前顺序")
    # 位置参数和 --to 都收：手打字时 `order 1912 top` 最顺，脚本里
    # `order 1912 --to bottom` 更清楚，两个写法指同一件事。
    od.add_argument("where", nargs="?", default=None,
                    choices=list(Store.JOB_ORDER),
                    help="挪到哪：队首/上一位/下一位/队尾（默认 top）")
    od.add_argument("--to", dest="to_opt", default=None,
                    choices=list(Store.JOB_ORDER), help="同位置参数")
    od.add_argument("--db", default=None, help="任务库路径")
    od.set_defaults(func=cmd_order)

    pa = sub.add_parser("pause", help="暂停任务（当前集下载完生效）")
    pa.add_argument("targets", nargs="+", help="一个或多个 albumId")
    pa.add_argument("--db", default=None, help="任务库路径")
    pa.set_defaults(func=cmd_pause)

    re = sub.add_parser("resume", help="恢复暂停/失败的任务")
    re.add_argument("targets", nargs="+", help="一个或多个 albumId")
    re.add_argument("--requeue", action="store_true",
                    help="同时把失败章节清零重试次数并重新排队")
    re.add_argument("--db", default=None, help="任务库路径")
    re.set_defaults(func=cmd_resume)

    rm = sub.add_parser("rm", help="删除任务（可选连文件一起删）")
    rm.add_argument("targets", nargs="+", help="一个或多个 albumId")
    rm.add_argument("--with-files", action="store_true",
                    help="同时删除已下载的音频文件")
    rm.add_argument("--yes", action="store_true",
                    help="确认删除文件（不加则只列清单，不删）")
    rm.add_argument("--library", default=None, help="媒体库目录（用于校验路径）")
    rm.add_argument("--db", default=None, help="任务库路径")
    rm.set_defaults(func=cmd_rm)

    rn = sub.add_parser("renumber", help="按当前规则重排编号（只改名不重下）")
    rn.add_argument("target", help="albumId 或 /album/<id> 链接")
    rn.add_argument("--library", default=None, help="媒体库目录")
    rn.add_argument("--db", default=None, help="任务库路径")
    rn.add_argument("--dry-run", action="store_true", help="只看改名结果，不动文件")
    rn.set_defaults(func=cmd_renumber)

    g = sub.add_parser("archive", help="归档进媒体库：改名 + 标签 + 封面")
    g.add_argument("target", help="albumId 或 /album/<id> 链接")
    g.add_argument("--library", default=None,
                   help="媒体库目录（默认读 [paths] library_dir）")
    g.add_argument("--db", default=None, help="任务库路径（默认 data_dir/tasks.db）")
    g.add_argument("--retag", action="store_true",
                   help="已在归档位置也重写一次标签")
    g.add_argument("--dry-run", action="store_true", help="只看改名结果，不动文件")
    g.set_defaults(func=cmd_archive)

    a = sub.add_parser("album", help="列出专辑章节与元信息")
    a.add_argument("target", help="albumId 或 /album/<id> 链接")
    a.add_argument("--limit", type=int, default=30, help="最多显示多少集")
    a.add_argument("--json", action="store_true", help="输出 JSON")
    a.set_defaults(func=cmd_album)

    d = sub.add_parser("doctor", help="自检配置与链路")
    d.add_argument("--sign", action="store_true", help="顺带测一次签名上报")
    d.add_argument("--sign-times", type=int, default=1, metavar="N",
                   help="签名上报连续测 N 次（默认 1）。偶发断连只测一次看不出来")
    d.set_defaults(func=cmd_doctor)

    w = sub.add_parser("web", help="启动浏览器控制台（默认 127.0.0.1:8765）")
    w.add_argument("--host", default=None,
                   help="监听地址；局域网/NAS 用 0.0.0.0（默认读 [web] host）")
    w.add_argument("--port", type=int, default=None,
                   help="端口（默认读 [web] port，缺省 8765）")
    w.add_argument("--open", action="store_true", help="启动后自动打开浏览器")
    w.add_argument("--no-autostart", action="store_true",
                   help="不自动开跑，只等按钮（默认读 [web] auto_start）")
    w.set_defaults(func=cmd_web)

    ck = sub.add_parser(
        "cookie",
        help="PC 上执行：读本机 PC 客户端 Cookie 并复制到剪贴板（给 NAS 控制台粘贴用）")
    ck.add_argument("--db", default=None,
                    help="指定客户端 xima.db 路径（默认自动找 %%APPDATA%% 下的）")
    ck.add_argument("--no-copy", action="store_true",
                    help="只打印，不写系统剪贴板（脚本/远程终端用）")
    ck.set_defaults(func=cmd_cookie)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return args.func(args)
    except XmdError as e:
        print(f"\n[error] {e}", file=sys.stderr)
        return 1
    except ValueError as e:
        print(f"\n[error] {e}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("\n[stopped]", file=sys.stderr)
        return 130
