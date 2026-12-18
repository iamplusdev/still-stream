# -*- coding: utf-8 -*-
"""专辑循环：M2 的主流程。

一集的完整生命周期：
  pending → 取播放地址 → 按降级链下载 → 校验尺寸 → done
                  ↓失败                        ↓无权限
               failed（可重试）              forbidden（不重试）

三个刻意的设计：
1. **先落盘再标记**。文件写成功才 mark done，避免库里说「下完了」而磁盘上没有。
2. **尺寸校验**。完整性以服务端 Content-Length 为准；接口报的 fileSize 只在
   判不出总长时才用于否决（>5% 偏差）。CDN 偶尔返回错误体或截断流，这种
   文件混进媒体库最难查；但接口报错了尺寸不该反过来把好文件丢掉。
3. **中途可以停**。每次 mark 都 commit，Ctrl-C 或熔断退出后重跑只补缺失。
4. **「网络不行」不等于「这一集不行」**。取地址超时不扣这一集的重试次数；
   连着 `MAX_NET_STREAK` 集一个字都收不到就停手——那不是某几集的问题，
   是通道，继续跑只会 30 秒一集地空转。

分层边界：这里只管「集」这一级（pending→done/failed/forbidden），**不写任务
级状态机**——`run_queue` 起一张专辑、跑完一张专辑，都只是回调
（`on_album` / `on_finish`），该把 `job.state` 写成什么由 `pipeline` 决定。
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field
from pathlib import Path

from . import disk as disk_guard
from .adapters.catalog import fetch_album_meta
from .domain.models import AlbumMeta, Quality
from .errors import (AuthError, CircuitOpenError, NetworkError,
                     RiskControlError, SignError, StagingError, XmdError)
from .library import (archive_album, prune_empty_album_dir, ready_to_archive,
                      scan_gaps)
from .naming import (GROUP_SIZE, album_folder, clean_title, group_dir,
                     index_width, track_path)
from .ratelimit import RateLimiter, fmt_span
from .store import Store

SIZE_TOLERANCE = 0.05          # 与接口 fileSize 的允许偏差
# 落地文件至少要有接口报的这么多比例。降一档码率（256k→128k）正好是 0.5，
# 再低就只能是试听片段或者根本是别的资源——那种「完整」不能算数。
SIZE_FLOOR = 0.5
MAX_TRIES = 3                  # 单集最多尝试次数（跨运行累计）
# 开跑前查一次余量，之后每这么多集再查一次。一集不过 10 MB 量级，
# 20 集最多吃掉 200 MB，与 GB 级的下限相比抖动很小；查一次是两个系统调用，
# 就算摊到每一集也还是可以忽略，取 20 只是想让日志里的停顿点少一点。
DISK_RECHECK_EVERY = 20

# 「这条地址被拒」的 HTTP 码。这类失败不该计入 MAX_TRIES：地址过期/签名被
# CDN 判不匹配，跟「这一集下不下来」是两件事。烧光次数会把集永久跳过，
# 而下一轮重取地址本来就能拿到一条新的。
ADDRESS_REJECTED = (401, 403, 410)

# 连续多少次传输层失败就当「通道坏了」，本轮收工。
#
# 为什么必须有这道闸：超时是每集 30 秒起步（外加 9~16 秒抖动），243 集全撞
# 一遍是两小时四十分钟的纯空转，一集都下不下来；而且每集都先过
# `limiter.acquire()`，等于把 300 集/h 的配额按 12.5 秒一个的节奏烧干净。
# 风控（ret=1001）早就有熔断，超时/断连没有——2026-12 实测：第 25 集起
# mobile 域「连上了但不回一个字」，六集连撞，日志里只有六行一样的超时。
#
# 阈值比风控的 max_streak(3) 宽：网络抖动是本地/链路问题，偶发一两次很常见，
# 一两次就停手会把「刚好抖了一下」也判死；而真断了的话 5 次也足够认出来。
MAX_NET_STREAK = 5

# 付费集走哪条通道取地址（免费集走 track/quality，是常态，不报）。
_CHANNEL_LABEL = {
    "client": "客户端下载接口（mobile 域）",
    "baseinfo": "baseInfo 兜底（网页域）",
}


def _risk_tag(e: Exception) -> str:
    """风控那一行的括注：把平台给的 ret 和原话带出来。

    「风控，冷却 63 分钟」这句话把三件完全不同的事糊成了一件：`ret=1001`
    可能是限流、也可能是账号没有这张专辑的权限、还可能是签名对不上——
    前者要等，后者等多久都没用。原话不写在日志里，只能去翻数据库备注。
    """
    ret = getattr(e, "ret", None)
    if not ret:
        return ""
    msg = str(getattr(e, "msg", "") or "").strip().replace("\n", " ")
    if len(msg) > 20:
        msg = msg[:20] + "…"
    return f"（ret={ret}{' ' + msg if msg else ''}）"


@dataclass
class RunReport:
    album_id: str
    title: str = ""
    folder: str = ""
    done: int = 0
    skipped: int = 0
    failed: int = 0
    forbidden: int = 0
    planned: int = 0
    stopped: str = ""
    tripped: bool = False          # 是不是「连续风控拉闸」停的（决定推什么）
    # 连续传输失败停的本轮。跟风控拉闸同样的结局（留在队列，下一轮接着来），
    # 但不能共用 tripped：那条会发「命中风控」的推送，而网络断掉说风控是误导。
    net_tripped: bool = False
    # 暂存区余量不够停的。和 net_tripped 一样：不是这张专辑的错，留在队列里
    # 等下一轮；区别是它连一次请求都没发出去，也就不能算「有集失败」。
    disk_tripped: bool = False
    elapsed: float = 0.0
    failures: list[tuple[str, str]] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.stopped


@dataclass
class Outcome:
    """跑完一张专辑之后应该落成什么状态（还没落库）。"""

    state: str
    note: str
    counts: dict
    left: int


def _fmt_dur(sec: float) -> str:
    sec = int(max(0, sec))
    h, rest = divmod(sec, 3600)
    m, s = divmod(rest, 60)
    return f"{h}h{m:02d}m{s:02d}s" if h else f"{m}m{s:02d}s"


def _emit(notify, event: str, title: str, content: str, **fields) -> None:
    """推送一个事件。推送失败绝不该影响下载，所以异常在这里吃掉。"""
    if not notify:
        return
    try:
        notify(event, title, content, **fields)
    except Exception:       # noqa: BLE001 - 通知是旁路，不能反过来打断主流程
        pass


@dataclass
class _CachedAlbum:
    """--no-sync 时用任务库里的章节清单顶上，省掉 80+ 次列表请求。"""
    album_id: str
    title: str
    total: int
    tracks: list = field(default_factory=list)


class TrackBudget:
    """「本次最多下 N 集」的全局余额：跨专辑、跨自动调度轮次共享。

    以前是把这个数传给**每一张**专辑，队列里 10 张就是 10×N；自动调度
    每 30 分钟开一轮又会重新给满额，用户填的「1」实际能下几十集。
    余额放在一个对象里递减，才算真的「本次上限」。
    """

    def __init__(self, limit: int | None = None):
        self.limit = int(limit) if limit and int(limit) > 0 else None
        self.used = 0

    @property
    def left(self) -> int | None:
        if self.limit is None:
            return None
        return max(0, self.limit - self.used)

    @property
    def exhausted(self) -> bool:
        return self.left == 0

    def consume(self, n: int) -> None:
        if n > 0:
            self.used += int(n)

    def brief(self) -> dict:
        return {"limit": self.limit, "used": self.used, "left": self.left}


def _staging_of(cfg, staging: Path | None = None) -> Path:
    return Path(staging) if staging else (cfg.staging_dir or
                                          cfg.data_dir / "staging")


def _disk_advice(cfg) -> str:
    """盘满时该看哪儿。只有真停下来的那一次打，别每轮重复。"""
    staging = _staging_of(cfg)
    if cfg.library_dir:
        first = (f"1) 媒体库 {cfg.library_dir} 里已入库的书挪去别的盘，"
                 f"或者加容量；")
    else:
        first = ("1) 已入库的书在媒体库目录里（[paths] library_dir），"
                 "挪去别的盘或者加容量；")
    return (
        f"      腾地方的三条路：\n"
        f"      {first}\n"
        f"      2) 暂存区 {staging} 里残留的 *.part 可以清掉——"
        f"网页任务卡里点「删断点重下」；\n"
        f"      3) 盘确实还宽裕就调低下限：paths.min_free_gb = …"
        f"（现在是 {cfg.min_free_gb:g} GB，0 = 不检查）。")


def _disk_stop(report: RunReport, d: "disk_guard.Disk", cfg, log,
               why: str = "") -> None:
    report.stopped = d.brief() or (f"磁盘写不进去：{why}" if why else "磁盘不足")
    report.disk_tripped = True
    log(f"\n[stop] {report.stopped}")
    log(_disk_advice(cfg))


def run_album(cfg, album_id: str, *,
              source,
              store: Store,
              limiter: RateLimiter,
              http,
              quality: Quality | None = None,
              staging: Path | None = None,
              library: Path | None = None,
              max_tracks: int | None = None,
              dry_run: bool = False,
              sync: bool = True,
              on_track=None,
              should_stop=None,
              notify=None,
              log=print,
              _revisit: int = 0,
              _quiet_start: bool = False) -> RunReport:
    """跑一张专辑。

    `_revisit` / `_quiet_start` 是内部参数，只给「对账发现缺件后重跑一轮」
    那条路径用：前者防止对账与下载无限互相踢皮球，后者避免为同一件事推
    两条「开始下载」。
    """
    started = time.time()
    quality = quality or Quality.parse(cfg.quality)
    report = RunReport(album_id=album_id)

    def _revisit_album() -> RunReport:
        """对账退回队列之后补跑一轮。

        `sync=False`：刚同步过章节列表，再拉一次几十个请求纯属浪费。
        `notify` 照常传：完成推送要发，但 `_quiet_start` 会压掉「开始下载」
        ——用户看到的是同一件事，不该收两条推送。
        """
        return run_album(
            cfg, album_id, source=source, store=store, limiter=limiter,
            http=http, quality=quality, staging=staging, library=library,
            max_tracks=None, dry_run=dry_run, sync=False,
            on_track=on_track, should_stop=should_stop, notify=notify,
            log=log, _revisit=_revisit + 1, _quiet_start=True)

    # 1-2) 章节列表 + 元信息。--no-sync 且库里有数据时全走缓存：
    #      2632 集的列表要 89 次请求，反复 --limit 试跑时这笔开销不该重复付。
    existing = store.album(album_id) or {}
    cached_total = int(existing.get("total") or 0)
    synced_at = float(existing.get("synced_at") or 0)

    # 章节列表别每轮都重拉：Docker 的 loop 每 30 分钟跑一次，2632 集的列表
    # 一次 89 个请求，白烧。间隔内直接用库里的清单，新集下轮再补也不迟。
    interval = int(getattr(cfg, "sync_minutes", 0) or 0) * 60
    throttled = False
    if sync and cached_total and interval and time.time() - synced_at < interval:
        sync = False
        throttled = True

    if sync or not cached_total:
        album = source.album(album_id)
        report.title = album.title

        # 元信息 best-effort：失败就用章节列表里的标题
        meta = AlbumMeta(album_id=album_id, title=album.title)
        try:
            fetched = fetch_album_meta(http, album_id)
            meta.author = fetched.author
            meta.narrator = fetched.narrator
            meta.cover_url = fetched.cover_url
            meta.category = fetched.category
            if fetched.title:
                report.title = fetched.title
                meta.title = fetched.title
        except Exception as e:        # noqa: BLE001 - 元信息不该阻断下载
            log(f"[warn] 专辑元信息获取失败（不影响下载）：{e}")

        store.upsert_album(album_id, title=meta.title, author=meta.author,
                           narrator=meta.narrator, cover_url=meta.cover_url,
                           total=album.total)
        added = store.sync_tracks(album_id, album.tracks)
        store.mark_synced(album_id)
        log(f"专辑   {report.title}   [{album_id}]")
    else:
        album = _CachedAlbum(album_id, existing.get("title") or "", cached_total)
        meta = AlbumMeta(album_id=album_id, title=existing.get("title") or "",
                         author=existing.get("author") or "",
                         narrator=existing.get("narrator") or "",
                         cover_url=existing.get("cover_url") or "")
        report.title = meta.title
        added = 0
        why = (f"距上次同步不足 {cfg.sync_minutes} 分钟" if throttled
               else "任务库缓存")
        log(f"专辑   {report.title}   [{album_id}]（{why}，跳过章节同步）")

    folder = album_folder(meta)
    report.folder = folder
    log(f"目录   {folder}")
    if sync or not cached_total:
        log(f"章节   {album.total} 集，本次新增 {added} 集待下")

    staging = _staging_of(cfg, staging)
    # 一律先落到暂存区。配了媒体库时，等这张专辑「该下的都下完了」再整体
    # 搬过去（`library.archive_album`）——边下边进库的话，Ting Reader 那类
    # 扫描器看到的就是一本残书：150 集里躺着 3 集，还混着没写完的 `.part`。
    album_dir = staging / folder
    # Windows MAX_PATH=260 是字符数；给专辑目录之外的固定开销留 20 字符余量
    path_budget = max(60, 240 - len(str(album_dir)))

    pending = store.pending(album_id, limit=max_tracks)
    report.planned = len(pending)
    if not pending:
        log("没有待下载章节（全部已完成）。")
        # 已经全下完的专辑也要走一遍收尾：上一次可能因为进程被杀、
        # 容器重启、或者干脆是升级前的老任务，文件还堆在暂存区没入库。
        if _settle_album(album_id, store=store, library=library, http=http,
                         album_dir=album_dir, report=report, dry_run=dry_run,
                         revisit=_revisit, notify=notify, log=log):
            retry = _revisit_album()
            report.done += retry.done
            report.skipped += retry.skipped
            report.failed += retry.failed
            report.forbidden += retry.forbidden
            report.planned += retry.planned
            report.stopped = retry.stopped
            report.failures.extend(retry.failures)
        report.elapsed = time.time() - started
        return report

    if dry_run:
        total_hint = album.total or len(pending)
        width = index_width(total_hint)
        for row in pending:
            sub = group_dir(row.idx, width=width) + "/" if total_hint > GROUP_SIZE else ""
            log(f"  {row.idx:>4}  {row.track_id:<12} {row.title}"
                f"   [dry-run] → {folder}/{sub}{row.idx:0{width}d} "
                f"{clean_title(row.title, meta.title)[:40]} …")
        report.elapsed = time.time() - started
        return report

    # 开工前先问一句「还有地方写吗」。盘满时一集都下不进来，硬跑的结果是
    # 每集都「失败」、次数还被扣光，最后只能人工 --requeue 一条条捞。
    # 放在 dry-run 之后：只想看看会下什么，不该被磁盘拦住。
    space = disk_guard.check(staging, cfg.min_free_gb)
    if not space.ok:
        _disk_stop(report, space, cfg, log)
        # 一集都没试，别让这次的「计划集数」把 --limit 的余额吃掉
        report.planned = 0
        report.elapsed = time.time() - started
        return report

    total = len(pending)
    if not _quiet_start:
        _emit(notify, "start", f"开始下载：{report.title or album_id}",
              f"本次处理 {total} 集" +
              (f"，专辑共 {album.total} 集" if album.total else "") + "。",
              album=report.title or album_id, album_id=album_id,
              total=album.total or total, left=total)
    risk_notified = False          # 这一张专辑只推第一条风控，别刷屏
    channel = ""                   # 上一集走的是哪个通道，变了才打日志
    net_streak = 0                 # 连续几集「一个字都没收到」；成功一次就归零

    def _net_trip(brief: str) -> bool:
        """记一次传输层失败，够数就返回 True（调用方 break）。

        跟 `limiter.penalize()` 分开：那边管的是「平台说你别来了」，这里管的是
        「一个字都没回来」。两者的处置相反——风控要等冷却，断网只要别再空转，
        下一轮自动调度自然会重试。所以这里不落闸门、不发风控推送。
        """
        nonlocal net_streak
        net_streak += 1
        if net_streak < MAX_NET_STREAK:
            return False
        report.stopped = (f"连续 {net_streak} 次网络失败，本轮停手"
                          f"（最后一次：{brief[:80]}）")
        report.net_tripped = True
        log(f"\n[stop] {report.stopped}")
        log("       一直等不到数据，多半是出口 IP 被静默限流、代理或容器出网断了。"
            "下一轮会自动重试；"
            "要定位，在同一网络里同时 curl 一个别的域做对照——只有喜马拉雅超时"
            "就是被限，全都超时就是链路。")
        return True

    for pos, row in enumerate(pending, 1):
        prefix = f"[{pos}/{total}] {row.idx:>4} {row.title[:28]}"

        # 长专辑要边下边看：2632 集能吃掉 20 GB，起步时还有 30 GB、跑到一半
        # 写不进去的情况完全真实。每 20 集复查一次，命中就在集边界收尾——
        # 这一集不算失败，剩下的仍在 pending，腾出空间下一轮接着下。
        if pos > 1 and (pos - 1) % DISK_RECHECK_EVERY == 0:
            space = disk_guard.check(staging, cfg.min_free_gb)
            if not space.ok:
                _disk_stop(report, space, cfg, log)
                break

        # Web 的「停止」要能打断一张几千集的专辑，不能等整张跑完
        if should_stop and should_stop():
            report.stopped = "外部停止"
            log("\n[stop] 收到停止指令，本集开始前退出。")
            break

        # Web 界面要显示「现在在下第几集」，命令行要打日志，两边共用这个回调
        if on_track:
            try:
                on_track(row, pos, total)
            except Exception:       # noqa: BLE001 - 显示失败不该打断下载
                pass

        # 外部暂停：另开一个终端跑 `stillstream pause` 会把任务状态改成 paused，
        # 这里每集开头读一次索引查询（成本可忽略），下一集边界生效。
        if store.job_state(album_id) == "paused":
            report.stopped = "用户暂停"
            log("\n[paused] 收到暂停指令，本集结束后停止。")
            break

        # 反复失败的先搁置，别拿配额去撞同一堵墙（--requeue 可重置）
        if row.tries >= MAX_TRIES:
            store.mark(row.track_id, "failed",
                       note=f"累计失败 {row.tries} 次，已暂停")
            report.failed += 1
            report.failures.append((row.track_id, f"累计失败 {row.tries} 次"))
            log(f"{prefix}  已失败 {row.tries} 次，跳过（--requeue 重排）")
            continue

        # 配额 + 抖动（放在取地址之前，接口请求也算配额）
        waited = limiter.acquire()
        if waited >= 300:
            log(f"      等待 {_fmt_dur(waited)}（跨小时窗口）")

        try:
            track = source.track(row.track_id, quality=quality)
        except CircuitOpenError as e:
            report.stopped = str(e)
            report.tripped = True
            log(f"\n[stop] {e}")
            _emit(notify, "risk", f"连续命中风控，本轮停止：{report.title or album_id}",
                  str(e), album=report.title, album_id=album_id, level="error")
            break
        except RiskControlError as e:
            # 风控是账号/IP 级的全局条件，跟这一集的链接好不好没关系：
            # **不能** bump_tries。烧掉单集的重试次数后，撞满 MAX_TRIES 的集
            # 会被「累计失败 3 次，跳过」永久挡在门外，可它们一次都没真下过。
            store.mark(row.track_id, "failed", note=f"风控：{e}")
            report.failed += 1
            report.failures.append((row.track_id, str(e)))
            try:
                cool = limiter.penalize(str(e))
            except CircuitOpenError as trip:
                # 拉闸了：这一集记一次失败就收工。让异常冒到外壳的话，
                # 任务状态会停在 running（只能等下次自愈接回），日志也只有
                # 一句「本轮异常」，看不出是风控。
                report.stopped = str(trip)
                report.tripped = True
                log(f"\n[stop] {trip}")
                _emit(notify, "risk",
                      f"连续命中风控，已停手：{report.title or album_id}",
                      str(trip), album=report.title, album_id=album_id,
                      level="error")
                break
            log(f"{prefix}  风控{_risk_tag(e)}，冷却 {fmt_span(cool / 60)}")
            # 一轮只推第一条：真被风控缠住时每集一条，手机能收到上百条，
            # 反而把「已经停手」那条关键消息埋掉了。
            if not risk_notified:
                risk_notified = True
                _emit(notify, "risk", f"命中风控：{report.title or album_id}",
                      f"第 {row.idx} 集被拦下，冷却 {fmt_span(cool / 60)} 后自动继续"
                      f"（连续 {limiter.risk_streak}/{limiter.max_risk_streak} 次会"
                      f"停手 {fmt_span(limiter.trip_cooldown_min)}）。",
                      album=report.title, album_id=album_id,
                      cooldown=fmt_span(cool / 60))
            continue
        except AuthError as e:
            store.mark(row.track_id, "forbidden", note=str(e))
            report.forbidden += 1
            log(f"{prefix}  无权限，跳过（不重试）")
            continue
        except SignError as e:
            # 签名器不可用（设备指纹缺失 / 上报接口变了 / 网络到不了 hdaa）
            # 是全局问题：后面的每一集都会一模一样地失败，继续跑只会把
            # 整张专辑刷成 failed 再白等几千次配额间隔。这一集记一次失败
            # 就停下本轮；完整的「怎么办」只进日志——写进任务备注会把
            # 列表里那一行撑成好几行。
            brief = str(e).splitlines()[0]
            store.mark(row.track_id, "failed", note=f"签名不可用：{brief}")
            report.failed += 1
            report.failures.append((row.track_id, brief))
            report.stopped = f"签名不可用：{brief}"
            log(f"\n[stop] 签名不可用：{e}")
            _emit(notify, "risk", f"签名接口不可用：{report.title or album_id}",
                  brief, album=report.title, album_id=album_id, level="error")
            break
        except NetworkError as e:
            # 传输层：30 秒没数据 / 连接被掐断。这时连**地址都没拿到**，谈不上
            # 「这一集下不动」——所以不扣 tries。扣了会连累整批集：三轮之后
            # tries 撞满 MAX_TRIES，它们被「累计失败 3 次，跳过」永久挡在门外，
            # 只能 --requeue 一条条捞回来（2026-12 实测：一次通道抽风，30 集
            # 里一半被扣到 2~3 次）。风控那条早就是这么改的，超时是同一个道理。
            brief = str(e).splitlines()[0]
            store.mark(row.track_id, "failed", note=f"网络：{brief}"[:200])
            report.failed += 1
            report.failures.append((row.track_id, brief))
            log(f"{prefix}  失败：{e}")
            if _net_trip(brief):
                break
            continue
        except XmdError as e:
            store.mark(row.track_id, "failed", note=str(e), bump_tries=True)
            report.failed += 1
            report.failures.append((row.track_id, str(e)))
            log(f"{prefix}  失败：{e}")
            continue

        # 「地址拿到了」不等于「通道是通的」：下载阶段仍可能一个字节都读不到。
        # net_streak 只在整集真正落地（或文件已在盘上）时归零。曾在这里归零，
        # 让「取地址通、下载断流」的每集都走 0→1→0→1，MAX_NET_STREAK 永远达不到，
        # 结果是一整张专辑空转、配额被烧光（2026-12 实测的 silent-throttle 场景）。
        chan = getattr(track, "channel", "")
        if chan in _CHANNEL_LABEL and chan != channel:
            channel = chan
            log(f"[通道] 取地址改走 {_CHANNEL_LABEL[chan]}")

        chain = track.candidates(quality)
        if not chain:
            store.mark(row.track_id, "failed", note="无可用地址", bump_tries=True)
            report.failed += 1
            log(f"{prefix}  无可用地址")
            continue

        title = clean_title(track.title or row.title, meta.title)
        total_hint = album.total or total

        # 已存在且非空：视为已完成（重启续传的主要命中点）。
        # 逐个档位试后缀，因为上次可能是降级成 MP3 落地的。
        existing = None
        for cand in chain:
            probe = _dest_for(album_dir, row.idx, title, cand.ext, total_hint,
                              max_chars=path_budget)
            if probe.exists() and probe.stat().st_size > 0:
                existing = (cand, probe)
                break
        if existing:
            cand, dest = existing
            # 不在这里写标签：文件还在暂存区，等整本入库时统一写一次。
            # mutagen 改标签要整文件重写，暂存区写完再搬等于白写一遍。
            store.mark(row.track_id, "done", path=str(dest), qtype=cand.type,
                       bitrate=cand.bitrate, file_size=dest.stat().st_size,
                       note="")
            report.skipped += 1
            log(f"{prefix}  已存在，跳过")
            limiter.mark_ok()
            net_streak = 0          # 文件已在盘上，通道无损
            continue

        try:
            saved, derr = _download_first(http, chain, album_dir=album_dir,
                                          index=row.idx, title=title,
                                          total=total_hint, max_chars=path_budget,
                                          log=log)
        except OSError as e:
            # 走到这儿只有一种可能：写文件时盘满了（`net.download` 不吞
            # OSError）。这不是这一集的问题，别记 failed、别扣次数，
            # 剩下的集留在 pending，腾出空间下一轮原样接着下。
            if not disk_guard.is_full(e):
                raise
            _disk_stop(report, disk_guard.check(staging, cfg.min_free_gb), cfg, log,
                       why=str(e).splitlines()[0][:120])
            break
        if saved is None:
            # 403/401/410 不是「这一集没有」，是**这一条地址**的鉴权被拒：
            # 地址过期、签名被 CDN 判不匹配。同一条重试没用（所以不烧次数），
            # 但下一轮取地址会拿一条新的，那时可能就好了。
            # 以前一律 bump_tries，三轮之后撞满 MAX_TRIES 被永久跳过——
            # 用户看到的正是「一个专辑中间少了几集」，而且再也补不回来。
            addr_rejected = getattr(derr, "status", None) in ADDRESS_REJECTED
            # 没回状态码的传输失败（超时 / 断流）：**已经收到一部分字节**的
            # 不算死链——`.part` 就是断点，下一轮 Range 从这儿接着下，每轮都在
            # 往前走。烧次数只会让它在三轮后被「累计失败 3 次，跳过」永久挡在
            # 门外，而它其实再补一两条连接就能下完（2026-12：CDN 每连接只给
            # 8 MiB，10 MB 的集就是这样「重试也下不下来」的）。
            # 一个字节都没收到的才按次计数：那多半是死链，无限重试纯烧配额。
            net_fail = (isinstance(derr, NetworkError)
                        and getattr(derr, "status", None) is None)
            cut_midway = net_fail and getattr(derr, "partial", 0) > 0
            # 接口报的尺寸与实际不符（且响应头又判不出总长）同样是「元数据
            # 不可信」，不是这一集下不下来：地址每轮都一样，重试还是同一个
            # 偏差。不扣次数，让它每轮重试一次而不是三轮后被永久跳过。
            size_bad = isinstance(derr, StagingError)
            # 对端不认断点：那不是「这一轮没赶上」，带 Range 去问它回的是 200
            # 从头给，同一个地址每轮都只会重下同一个前缀。断点留着（换地址后
            # 仍能续），但别再让人以为「下一轮接着下」就能成。
            no_resume = bool(getattr(derr, "no_resume", False))
            brief = str(derr).splitlines()[0] if derr else "所有档位均下载失败"
            note = ("地址鉴权被拒（下一轮重取地址）" if addr_rejected
                    else "对端不认断点（断点已留，换地址才可能好）"
                    if no_resume
                    else "断了但已有断点（下一轮续传）" if cut_midway
                    else "尺寸与接口不符（下一轮重试）" if size_bad
                    else "所有档位均下载失败")
            store.mark(row.track_id, "failed", note=note[:200],
                       bump_tries=not (addr_rejected or size_bad or cut_midway))
            report.failed += 1
            report.failures.append((row.track_id, brief))
            log(f"{prefix}  全部档位失败：{brief}")
            if net_fail and _net_trip(brief):
                break
            continue

        cand, dest, size = saved
        store.mark(row.track_id, "done", path=str(dest), qtype=cand.type,
                   bitrate=cand.bitrate, file_size=size, note="")
        # 只有整集真正落盘才算通道恢复。此前归零放在「取地址成功」处，导致
        # 下载断流时每集先归零再加一，连续失败闸门永远触发不了。
        net_streak = 0
        report.done += 1
        limiter.mark_ok()
        log(f"{prefix}  {cand.type:<8} {size / 1048576:.1f} MB"
            f"  → {dest.name}")

    # ---- 收尾：先补缺，再整本入库 ----
    # 顺序不能反。先入库再补缺，媒体库里会多出一本「看着完整」的残书，
    # 而且下一次对账还得从库里往外挑文件。
    if _settle_album(album_id, store=store, library=library, http=http,
                     album_dir=album_dir, report=report, dry_run=dry_run,
                     revisit=_revisit, notify=notify, log=log):
        retry = _revisit_album()
        report.done += retry.done
        report.skipped += retry.skipped
        report.failed += retry.failed
        report.forbidden += retry.forbidden
        report.planned += retry.planned
        report.stopped = retry.stopped
        report.failures.extend(retry.failures)

    report.elapsed = time.time() - started
    return report


def _settle_album(album_id: str, *, store, library, http, album_dir: Path,
                  report: RunReport, dry_run: bool, revisit: int,
                  notify=None, log=print) -> bool:
    """一张专辑跑完之后的三件事：对账补缺、（配了媒体库时）整本入库。

    对账**不依赖媒体库**：没配 `library_dir` 的用户同样会碰到「任务列表
    100%，盘上少几集」——文件被删、被挪走、换了盘符。这一步是修数据，
    不是归档的一部分，所以放在最前面单独做。

    返回 True 表示「已把缺件退回队列，调用方应该重跑一轮」。`revisit`
    保证只重跑一次：真下不动的集如果一直被退回来，对账和下载就会无限
    互相踢皮球。
    """
    if dry_run:
        return False
    if report.stopped:
        # 暂停/风控/用户停止：这本书还没下完，不入库。
        return False

    ready, why = ready_to_archive(store, album_id)
    if ready:
        ghosts = scan_gaps(store, album_id)
        if ghosts:
            if revisit >= 1:
                log(f"[warn] 重下之后仍有 {len(ghosts)} 集找不到文件，"
                    f"先入库其余章节")
            else:
                n = store.reopen([t.track_id for t in ghosts])
                log(f"对账   {n} 集记录为「完成」但文件不在，退回队列重下")
                return True
    else:
        if library:
            log(f"入库   暂不入库（{why}），文件留在暂存区")
        return False

    if not library:
        return False

    before = store.counts(album_id).get("done", 0)
    result = archive_album(store, album_id, library=library, http=http,
                           log=log)
    if result.moved or result.in_place:
        log(f"入库   {result.brief()}  → {result.dest_root}")
        for name, info in result.samples:
            minutes = info.duration / 60 if info.duration else 0
            log(f"       {name[:52]:<52} {minutes:5.1f} 分钟  "
                f"{info.bitrate:>3}k  {info.kind}")
        prune_empty_album_dir(album_dir)
        _emit(notify, "album_archived", f"《{report.title or album_id}》已入库",
              f"{before} 集已移入媒体库，可以在阅读器里打开这本书了。",
              album=report.title or album_id, album_id=album_id,
              total=before)
    if result.missing:
        log(f"[warn] 入库时有 {result.missing} 集源文件缺失："
            f"{result.errors[0] if result.errors else ''}")
    if result.failed:
        log(f"[warn] 入库有 {result.failed} 集失败："
            f"{result.errors[0] if result.errors else ''}")
    return False


def _dest_for(album_dir: Path, index: int, title: str, ext: str,
              total: int, *, max_chars: int = 240) -> Path:
    return album_dir / track_path(index, title, ext, total=total,
                                  max_chars=max_chars)


def _download_first(http, chain, *, album_dir: Path, index: int, title: str,
                    total: int, max_chars: int = 240, log=print):
    """按降级链试地址；返回 ((candidate, 落地路径, 字节数) | None, 最后一个错误)。

    完整性先看服务端给的 Content-Length：真少了字节，`download()` 已经按
    断流报错并留下 `.part`。只有「没法从响应头判断总长」时，才拿接口报的
    `fileSize` 当判据——偏差超过 5% 就删掉换下一个档位。
    后缀跟着实际档位走——降级到 MP3 就存 .mp3，不能沿用首选的 .m4a。

    失败时把**最后一个**异常一起返回：调用方要靠 `err.status` 区分
    「地址被 CDN 拒了」和「这一集真的没救了」，它们的重试策略相反。
    """
    last_err: Exception | None = None
    for cand in chain:
        dest = _dest_for(album_dir, index, title, cand.ext, total,
                         max_chars=max_chars)
        try:
            size, served = http.download(cand.url, dest)
        except XmdError as e:
            log(f"      {cand.type} 下载失败：{e}")
            last_err = e
            continue

        if cand.file_size and abs(size / cand.file_size - 1) > SIZE_TOLERANCE:
            # 谁说了算：**服务端自己的 Content-Length** 才是完整性的标准。
            # 接口报的 downloadSize 只是参考，而且经常是错的——2026-12 实测
            # 客户端通道（download/v2）报 12.5 MB、CDN 实际给 9.4 MB（-25%），
            # 每集都差同一个比例，是「申请 256k、账号只给 192k」而不是文件残缺。
            # 以前一律丢弃，于是这条通道上的集每轮重试都是同一个偏差，
            # 三轮撞满 MAX_TRIES 被永久跳过——「重试后无法下载」就是这么来的。
            if served and size >= served and size >= cand.file_size * SIZE_FLOOR:
                log(f"      {cand.type} 接口报 {cand.file_size / 1048576:.1f} MB、"
                    f"实际 {size / 1048576:.1f} MB"
                    f"（{size / cand.file_size - 1:+.0%}），文件完整，按实际入库")
            else:
                # 到这儿只剩两种：判不出总长（分块传输）而接口说差很多，
                # 或者连一半都不到——后者多半是试听片段 / 拿错档，不能收。
                if served and size >= served:
                    log(f"      {cand.type} 实际只有接口报的 "
                        f"{size / cand.file_size:.0%}（{size} vs {cand.file_size}），"
                        f"疑似试听片段，丢弃")
                else:
                    log(f"      {cand.type} 尺寸异常（{size} vs {cand.file_size}），丢弃")
                try:
                    dest.unlink()
                except OSError:
                    pass
                # 用 StagingError 而不是 NetworkError：它不是「通道不通」，
                # 别让连续几集这种情况触发网络熔断（_net_trip）。
                last_err = StagingError(
                    f"接口报 {cand.file_size} 字节、实际 {size} 字节")
                continue
        return (cand, dest, size), None
    return None, last_err


@dataclass
class QueueReport:
    albums: list[RunReport] = field(default_factory=list)
    stopped: str = ""

    @property
    def done(self) -> int:
        return sum(r.done for r in self.albums)

    @property
    def skipped(self) -> int:
        return sum(r.skipped for r in self.albums)

    @property
    def failed(self) -> int:
        return sum(r.failed for r in self.albums)

    @property
    def forbidden(self) -> int:
        return sum(r.forbidden for r in self.albums)

    @property
    def elapsed(self) -> float:
        return sum(r.elapsed for r in self.albums)


def resolve_outcome(store, album_id: str, report: RunReport) -> "Outcome":
    """算这张专辑跑完之后的结局，**不落库**。

    四种结局：
    - `done`    全下完了
    - `pending` 还有集没轮到（--limit 截断、列表又更新），下次继续，不算失败
    - `failed`  有失败集等着重试，不会在循环里自动空转，要 `stillstream resume`
    - `paused`  用户主动暂停

    落库归编排层（`pipeline.run_targets`）：执行层只该知道自己跑出了什么结果，
    不该决定「任务表里那一行该写成什么」。这样 Web 与 CLI 的结局口径也只有
    一处，不会各自写一遍又写得不一样。
    """
    counts = store.counts(album_id)
    left = counts["pending"] + counts["failed"]
    if report.stopped == "用户暂停":
        state, note = "paused", report.stopped
    elif report.tripped:
        # 风控拉闸不是这张专辑的错：放回队列，闸门到期后自然接着下。
        # 记成 failed 的话 `next_job()` 就不再捡它了，队列会安静地停在
        # 「没有待下载的任务」上，只能靠用户点一次开始。
        state, note = "pending", report.stopped
    elif report.net_tripped:
        # 通道断了同理，只是不用等闸门：下一轮自动调度（默认 5 分钟）就接着试。
        # 也不发推送——断网时每轮一条「有 N 集失败」只会刷屏，而它自己会恢复。
        state, note = "pending", report.stopped
    elif report.disk_tripped:
        # 盘满也不是这本书的错。记成 failed 的话 `next_job()` 就不再捡它，
        # 队列会安静地停在「没有待下载的任务」，用户还得手动点一次开始；
        # 这一件事得靠腾空间解决，不是靠重试，所以也不发推送。
        state, note = "pending", report.stopped
    elif report.stopped == "外部停止":
        # 「停止」不是失败：放回队列，下次点开始就接着下
        state, note = "pending", "用户停止"
    elif report.stopped:
        state, note = "failed", report.stopped
    elif left and not counts["failed"]:
        # 只是这次没轮完（--limit 截断 / 列表又更新了），下次接着下，别算成失败
        state, note = "pending", f"剩余 {left} 集未下"
    elif left:
        state, note = "failed", f"剩余 {left} 集待重试"
    else:
        state, note = "done", ""
    return Outcome(state=state, note=note, counts=counts, left=left)


def announce_outcome(outcome: "Outcome", report: RunReport, album_id: str,
                     notify=None) -> None:
    """按结局发推送（完成 / 失败 / 暂停）。

    挂在「结局已经落库」之后：通知里说的就是库里现在的样子，不会出现
    推送说完成、任务列表还写着下载中的错位。
    """
    counts = outcome.counts
    left = outcome.left
    album = report.title or album_id
    total = sum(counts.values())
    common = dict(album=report.title or album_id, album_id=album_id,
                  total=total, done=counts["done"], left=left,
                  failed=counts["failed"], forbidden=counts["forbidden"],
                  elapsed=_fmt_dur(report.elapsed))
    if outcome.state == "done":
        extra = (f"（其中 {counts['forbidden']} 集会员专享，跳过）"
                 if counts["forbidden"] else "")
        _emit(notify, "album_done", f"《{album}》下载完成",
              f"全部 {total} 集已入库，本次新增 {report.done} 集，"
              f"耗时 {_fmt_dur(report.elapsed)}{extra}。", **common)
    elif outcome.state == "failed":
        if report.tripped:
            # 拉闸那条风控推送已经说清「停多久、几点能再试」，
            # 再补一条「有 N 集失败」只是噪音。
            return
        why = f"首个失败：{report.failures[0][1][:80]}" if report.failures else ""
        _emit(notify, "album_failed", f"《{album}》有 {left} 集没下成功",
              f"本次失败 {report.failed} 集，共 {total} 集。"
              f"下次点「开始下载」会继续重试。{why}", **common)
    elif outcome.state == "paused":
        _emit(notify, "paused", f"《{album}》已暂停",
              f"剩 {left} 集没下，点「开始下载」接着下。", **common)


def run_queue(cfg, *, source, store: Store, limiter: RateLimiter, http,
              quality: Quality | None = None,
              staging: Path | None = None,
              library: Path | None = None,
              max_tracks: int | None = None,
              budget: TrackBudget | None = None,
              dry_run: bool = False,
              sync: bool = True,
              on_track=None,
              on_album=None,
              on_finish=None,
              should_stop=None,
              notify=None,
              log=print) -> QueueReport:
    """按入队顺序依次跑完所有 pending 任务。

    顺序执行而不是并发：并发会同时占用多份配额，还会让风控信号混在一起，
    分不清是哪本专辑触发的。

    `budget` 是本次运行的全局集数余额；给了它就以它为准，`max_tracks`
    退化成「单张专辑最多几集」的旧语义（仅命令行 --limit 单专辑路径用）。

    `on_album(album_id)` / `on_finish(report)` 是两个交接点：起一张专辑之前、
    一张专辑跑完之后。**任务级状态由调用方落库**（编排层在 `pipeline`），
    这样执行层不用知道「running / pending / failed」该在什么时候写。
    """
    queue = QueueReport()

    # 队列模式先看一次空间：一张专辑都不起，任务状态一个都不动。
    # 单专辑那一路自己会在开跑前查（`run_album` 的闸门），这里不用管。
    space = disk_guard.check(_staging_of(cfg, staging), cfg.min_free_gb)
    if not space.ok:
        queue.stopped = space.brief() or "磁盘不足"
        log(f"\n[stop] {queue.stopped}")
        log(_disk_advice(cfg))
        return queue

    # 一轮里每张专辑只跑一次。`--limit` 跑完会回到 pending（还有集没轮到），
    # 不带这个集合的话 `next_job()` 会立刻把它再捡起来，原地打转。
    # --dry-run 同样不改状态，靠它避免死循环。
    seen: set[str] = set()

    while True:
        if budget is not None and budget.exhausted:
            log(f"本次上限 {budget.limit} 集已用完，停下。")
            break

        job = store.next_job(exclude=seen)
        if not job:
            if not queue.albums:
                log("队列里没有待下载的任务。用 `stillstream add <albumId>` 添加。")
            break

        if should_stop and should_stop():
            queue.stopped = "外部停止"
            break

        album_id = job["album_id"]
        seen.add(album_id)
        if on_album:
            try:
                on_album(album_id)
            except Exception:       # noqa: BLE001 - 回调不该影响下载
                pass
        log(f"\n{'=' * 60}")

        album_limit = budget.left if budget is not None else max_tracks
        if album_limit == 0:        # 余额刚好用完，别为 0 集起一轮
            break

        report = run_album(
            cfg, album_id, source=source, store=store, limiter=limiter,
            http=http, quality=quality, staging=staging, library=library,
            max_tracks=album_limit, dry_run=dry_run, sync=sync,
            on_track=on_track, should_stop=should_stop, notify=notify, log=log)
        queue.albums.append(report)
        if budget is not None:
            # 按「实际排进本轮」的集数扣，不是按成功集数：跳过的、失败的
            # 也占用了配额和请求，算成没花掉就会超上限。
            budget.consume(report.planned)

        # 停止与正常结束都算一次结局：先把结果交出去（落库 + 推送），
        # 再决定要不要继续。
        if on_finish and not dry_run:
            try:
                on_finish(report)
            except Exception:       # noqa: BLE001
                pass

        if report.stopped:
            queue.stopped = report.stopped
            log(f"[stop] {report.stopped}")
            break

        if dry_run:
            continue

    return queue

