/* 任务页：顶栏状态 + 四格统计 + 「正在下载」+ 队列卡片 + 新增专辑。
   需要重取数据时调用注入进来的 `reload()`，不直接 import 轮询模块——
   否则就成环形依赖了。 */

"use strict";

import { $, el, store, api, toast, setStatus, fmtHours, fmtWhen,
         fmtClock, fmtBytes, iconButton, downloadText, mountModal } from "./core.js";
import { openTracks } from "./tracks.js";

let reload = () => {};

export function renderState(s) {
  store.state = s;
  const w = s.worker || {};
  const q = s.queue || {};
  const quota = w.quota || {};
  const cur = w.current || {};
  // phase 由后端给：downloading / cooling（风控冷却）/ quota（小时配额满）/
  // tripped（熔断闸门落着）。只看 track_title 的话，冷却期间那 60~75 分钟
  // 界面一直挂着绿色「下载中」，实际一个请求都没发。
  const phase = cur.phase || "downloading";
  // 熔断中：线程还活着，但一个请求都不发，等闸门到期。状态标签要说实话，
  // 否则界面写「运行中」、日志写「停手 4 小时」，用户只会更困惑。
  const tripped = !!quota.tripped || phase === "tripped";
  const offhours = phase === "offhours";
  const sched = s.schedule || {};

  if (!w.running) {
    setStatus("", "空闲");
    $("#btnAllStart").disabled = false;
    $("#btnAllPause").disabled = true;
    $("#btnAllStop").disabled = true;
  } else if (w.paused) {
    setStatus("paused", "已暂停");
    $("#btnAllStart").disabled = false;
    $("#btnAllPause").disabled = true;
    $("#btnAllStop").disabled = false;
  } else if (tripped) {
    setStatus("risk", "风控停手");
    $("#btnAllStart").disabled = false;
    $("#btnAllPause").disabled = true;
    $("#btnAllStop").disabled = false;
  } else if (offhours) {
    // 下载时段外：线程活着但不发请求，手动点「全部开始」会立刻再检查一次时段
    setStatus("cooling", "非下载时段");
    $("#btnAllStart").disabled = false;
    $("#btnAllPause").disabled = true;
    $("#btnAllStop").disabled = false;
  } else if (phase === "cooling" || phase === "quota") {
    setStatus("cooling", phase === "quota" ? "配额等待" : "冷却中");
    $("#btnAllStart").disabled = true;
    $("#btnAllPause").disabled = false;
    $("#btnAllStop").disabled = false;
  } else if (cur.track_title) {
    setStatus("running", "下载中");
    $("#btnAllStart").disabled = true;
    $("#btnAllPause").disabled = false;
    $("#btnAllStop").disabled = false;
  } else {
    setStatus("running", "运行中");
    $("#btnAllStart").disabled = true;
    $("#btnAllPause").disabled = false;
    $("#btnAllStop").disabled = false;
  }

  // 侧栏底部的版本号：排障时第一句就是「你装的是哪版」
  const ver = $("#appVersion");
  if (ver) ver.textContent = s.version ? "v" + s.version : "v–";

  paintNotices(s);

  $("#sJobs").textContent = q.jobs ?? "–";
  $("#sDone").textContent = q.done ?? "–";
  $("#sLeft").textContent = q.pending ?? "–";
  // 「本小时」只数最近一小时窗口里放行的集。原先读的是 `served`——那是进程
  // 启动以来的累计值，挂着跑两天就成了一万多集，界面上「4823 / 300」既不可能
  // 也没法用（条永远是满的）。
  const used = quota.window_used ?? 0;
  const cap = quota.per_hour ?? ((s.settings_brief && s.settings_brief.per_hour) || 300);
  $("#sQuota").textContent = used;
  $("#sQuotaCap").textContent = " / " + cap;

  const donePct = q.total ? Math.min(100, (q.done / q.total) * 100) : 0;
  const leftPct = q.total ? Math.min(100, (q.pending / q.total) * 100) : 0;
  const jobsPct = q.jobs ? Math.min(100, ((q.jobs_done || 0) / q.jobs) * 100) : 0;
  $("#sDoneBar").style.width = donePct + "%";
  $("#sLeftBar").style.width = leftPct + "%";
  $("#sJobsBar").style.width = jobsPct + "%";
  $("#sQuotaBar").style.width = Math.min(100, (used / Math.max(1, cap)) * 100) + "%";

  // 总进度环：2πr，r=34 → 213.63
  $("#sPct").textContent = String(Math.round(donePct));
  $("#heroRing").style.strokeDashoffset = String(213.63 * (1 - donePct / 100));
  // 副标题只补环上没画的：环给百分比，这里给绝对集数；「几本完成」右侧
  // 「任务」那格已经说了，重复一遍只是占地方。
  $("#sDoneOf").textContent = q.total
    ? `${q.done || 0} / ${q.total} 集`
    : "队列还是空的";
  const hintParts = [];
  if (tripped) {
    // 剩余时间是秒，fmtHours 吃小时
    hintParts.push(`风控停手，约 ${fmtHours((quota.trip_left_sec || 0) / 3600)}后可重试`);
  }
  if (offhours) {
    const nxt = sched.next_change ? "，约 " + fmtClock(sched.next_change) + " 继续" : "";
    hintParts.push(`非下载时段（允许 ${sched.window || "—"}）${nxt}`);
  }
  // cap 是「每小时配额」，但真实的集速是配额和曲间抖动里较小的那个；
  // 报 ETA 的用后者，解释原因时才提配额，免得两个数字互相打架。
  const rate = q.rate || cap;
  if (q.pending) {
    let eta = `剩余约 ${fmtHours(q.eta_hours)}（按 ${rate} 集/小时）`;
    const size = fmtBytes(q.left_bytes || 0);
    if (size) eta += ` · 约 ${size}`;
    hintParts.push(eta);
  }
  const budget = w.budget;
  if (budget && budget.limit) {
    hintParts.push(budget.left > 0
      ? `本次上限 ${budget.limit} 集，还剩 ${budget.left} 集`
      : `本次上限 ${budget.limit} 集已用完`);
  }
  $("#queueHint").textContent = hintParts.join(" · ");

  // 顶栏的迷你播报：原来那张「正在下载」大卡占掉半屏，信息量其实就这一行
  const tick = $("#ticker");
  const waitingPhase = tripped || phase === "cooling" || phase === "quota" || offhours;
  if (w.running && (cur.track_title || waitingPhase)) {
    const c = cur;
    const kicker = $("#nowKicker");
    tick.hidden = false;
    let meta = c.total ? `第 ${c.index} 集 · ${c.pos}/${c.total}` : `第 ${c.index} 集`;
    let titleText = c.album_title || c.album_id || "正在下载";
    if (tripped) {
      if (kicker) kicker.textContent = "风控停手";
      meta = `约 ${fmtHours((quota.trip_left_sec || 0) / 3600)}后可重试`;
    } else if (offhours) {
      if (kicker) kicker.textContent = "非下载时段";
      titleText = "非下载时段，线程待命";
      meta = `允许时段 ${sched.window || "—"}`
        + (sched.next_change ? ` · 约 ${fmtClock(sched.next_change)} 继续` : "");
    } else if (phase === "cooling") {
      if (kicker) kicker.textContent = "冷却中";
      titleText = c.album_title || c.album_id || "等待冷却";
      meta = `冷却中 · 还有 ${fmtHours((quota.cooldown_left_sec || 0) / 3600)}`;
    } else if (phase === "quota") {
      if (kicker) kicker.textContent = "配额等待";
      titleText = c.album_title || c.album_id || "等待配额";
      const wait = quota.quota_wait_sec || 0;
      meta = wait > 0
        ? `本小时配额已用完 · 约 ${fmtHours(wait / 3600)}后继续`
        : "本小时配额已用完 · 等待释放";
    } else if (kicker) {
      kicker.textContent = "正在下载";
    }
    $("#tickerTitle").textContent = titleText;
    $("#tickerTitle").title = waitingPhase
      ? titleText
      : `${c.album_title || ""} · 第 ${c.index} 集 ${c.track_title || ""}`;
    $("#tickerMeta").textContent = meta;
    $("#tickerBar").style.width = (!waitingPhase && c.total)
      ? Math.min(100, (c.pos / c.total) * 100) + "%"
      : "0%";
    paintNowCover(c.cover || "");
  } else {
    tick.hidden = true;
  }
}

/* 登录态失效 / 磁盘低于下限：两条提示条都由这里切换。样式沿用 .resume，
   只是图标动作不同；按钮的跳转在 initJobs 里绑定一次。 */
function paintNotices(s) {
  const auth = (s.auth && s.auth.error) || ((s.worker || {}).auth_error) || "";
  const authBar = $("#authBar");
  if (authBar) {
    authBar.hidden = !auth;
    if (auth) {
      $("#authTitle").textContent = "登录态失效，下载已停手";
      $("#authSub").textContent =
        auth + " · 请到设置 → 账号与网络更新 Cookie（或重新导入 xima.db）";
    }
  }
  const disk = s.disk || {};
  const diskBar = $("#diskBar");
  if (diskBar) {
    const low = disk.known !== false && disk.ok === false;
    diskBar.hidden = !low;
    if (low) {
      const floor = Number((s.settings_brief || {}).min_free_gb) || 0;
      const free = Number(disk.free_gb) || 0;
      const need = Math.max(0, floor - free);
      $("#diskTitle").textContent = "磁盘空间不足，已暂停下载";
      $("#diskSub").textContent =
        `工作目录所在分区剩余 ${free.toFixed(1)} GB，低于下限 ${floor} GB；`
        + `再腾出约 ${need.toFixed(1)} GB 即可继续（或调低剩余空间下限）`;
    }
  }
}

/* 「正在下载」那条左边的方块：有封面就铺一张图，没有就还是波形图标。
   按 URL 缓存，别每次轮询都重建 `<img>`——每两秒重设一次 src 会让封面
   一直闪，甚至重新发一遍请求。 */
const NOW_ICON = `<svg viewBox="0 0 24 24" width="20" height="20" fill="none"
  stroke="currentColor" stroke-width="1.9" stroke-linecap="round">
  <path d="M4 12v0M7.5 8.5v7M11 5.5v13M14.5 8v8M18 10.5v3M21 12v0"/></svg>`;

function paintNowCover(url) {
  const box = $("#nowArt");
  if (!box) return;
  // 加载失败过的 URL 记下来：否则每两秒轮询都会重新建一张 <img> 再 403，
  // 而封面块会先变空白再被清掉，反复闪。
  const dead = !url || store.nowCoverFailed.has(url);
  const key = dead ? "" : url;
  if (store.nowCover === key) return;
  store.nowCover = key;
  box.textContent = "";
  box.classList.toggle("has-img", !dead);
  if (dead) {
    box.innerHTML = NOW_ICON;
    return;
  }
  const img = el("img");
  img.alt = "";
  // 喜马拉雅图床会看 Referer，带本站地址过去会被判盗链、静默 403
  img.referrerPolicy = "no-referrer";
  img.onerror = () => {
    // 旧封面被新封面替换后，它的 error 事件可能才迟到：这时 box 里已经
    // 是下一张图了，直接清空会把好图擦成兜底图标。
    if (img.parentNode !== box) return;
    store.nowCoverFailed.add(url);
    if (store.nowCover === url) store.nowCover = "";
    box.textContent = "";
    box.classList.remove("has-img");
    box.innerHTML = NOW_ICON;          // 还原波形兜底，别留一块空白
  };
  img.src = url;
  box.appendChild(img);
}

/* ---------------- 任务列表：按 album_id 复用节点 ----------------
   以前每两秒 `box.innerHTML=""` 重建整块列表：正想点「暂停」的按钮会在
   按下前一瞬间被换成新节点，点击落空；焦点也会丢。现在每个任务只建一次
   节点，之后只改文字/宽度/状态标签，状态没变连按钮都不动。 */
const jobNodes = new Map();      // album_id → { card, refs, state }

/* 封面块：有封面就用封面，没有就画一个按 album_id 定色的首字块。
   色相只给一个 --hue，具体明度由 CSS 按深浅色模式决定——在 JS 里写死
   浅色值的话，深色模式下会变成一排刺眼的亮方块。
   `referrerPolicy="no-referrer"` 是刻意的：喜马拉雅的图床会看 Referer，
   带本站地址过去容易被判成盗链，图片静默 403。 */
const HUES = [204, 262, 152, 32, 348, 232];

function coverTile(job) {
  const box = el("div", "job-cover");
  const seed = [...String(job.album_id || job.title || "0")]
    .reduce((sum, ch) => sum + ch.charCodeAt(0), 0);
  box.style.setProperty("--hue", String(HUES[seed % HUES.length]));
  box.appendChild(el("span", "init", (job.title || "?").trim().charAt(0) || "?"));

  const url = job.cover || "";
  if (url) {
    const img = el("img");
    img.alt = "";
    img.loading = "lazy";
    img.referrerPolicy = "no-referrer";
    img.onload = () => box.classList.add("has-img");
    img.onerror = () => img.remove();
    img.src = url;
    box.insertBefore(img, box.firstChild);
  }
  return box;
}

const ICON_UP = `<svg viewBox="0 0 16 16" width="13" height="13" aria-hidden="true"><path d="M8 3.5 12 8H4z" fill="currentColor"/><path d="M4 11.5h8" stroke="currentColor" stroke-width="1.6" stroke-linecap="round"/></svg>`;
const ICON_TRASH = `<svg viewBox="0 0 16 16" width="13" height="13" aria-hidden="true" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round"><path d="M3 4.5h10M6.5 4.5V3h3v1.5M4.5 4.5l.6 8.2h5.8l.6-8.2"/></svg>`;
const ICON_GRIP = `<svg viewBox="0 0 10 16" width="10" height="16" aria-hidden="true"><g fill="currentColor"><circle cx="3" cy="4" r="1.2"/><circle cx="7" cy="4" r="1.2"/><circle cx="3" cy="8" r="1.2"/><circle cx="7" cy="8" r="1.2"/><circle cx="3" cy="12" r="1.2"/><circle cx="7" cy="12" r="1.2"/></g></svg>`;
const ICON_MORE = `<svg viewBox="0 0 16 16" width="14" height="14" aria-hidden="true"><g fill="currentColor"><circle cx="3.5" cy="8" r="1.3"/><circle cx="8" cy="8" r="1.3"/><circle cx="12.5" cy="8" r="1.3"/></g></svg>`;

/* 每张任务自己的按钮。语义刻意和网盘一致：
   - 能跑就显示「开始」（待下 / 已暂停 / 中途断了 / 失败重试前）
   - 正在跑显示「暂停队列」：单 worker 模式下一个任务在跑 = 整条队列在跑，
     按钮叫「暂停」会让人以为只停这一本；点下去会明确告知「本集结束后暂停整条队列」
   - 「删除」永远在最后，破坏性操作用红色并且要二次确认
   排序模式开启时，卡片上直接铺开 置顶/上移/下移/置底 四个按钮（触屏也能排），
   卡片右上角就不会再重复「置顶」和「更多」菜单。 */
function actionButtons(job) {
  const wrap = el("div", "job-side");
  const mk = (html, cls, fn, title) => {
    const isText = !/<svg/i.test(html);
    const b = isText
      ? el("button", "btn sm" + (cls ? " " + cls : ""), html)
      : iconButton(html, cls, title || "", fn);
    if (isText) {
      if (title) { b.title = title; b.setAttribute("aria-label", title); }
      b.onclick = fn;
    }
    if (isText) b.draggable = false;
    wrap.appendChild(b);
    return b;
  };
  if (!sortMode) {
    mk(ICON_UP, "icon-only", () => jobAction(job.album_id, "move", { to: "top" }),
       "置顶：下一本就先下它");
    // 触屏没有拖拽手柄：溢出菜单补齐上移 / 下移 / 置底，桌面端也能用。
    const moreWrap = el("span", "job-more");
    const moreBtn = iconButton(ICON_MORE, "icon-only", "更多排序操作");
    moreBtn.setAttribute("aria-haspopup", "menu");
    moreBtn.setAttribute("aria-expanded", "false");
    const menu = el("div", "job-menu");
    menu.hidden = true;
    menu.setAttribute("role", "menu");
    for (const [label, to] of [["上移", "up"], ["下移", "down"], ["置底", "bottom"]]) {
      const item = el("button", "", label);
      item.type = "button";
      item.setAttribute("role", "menuitem");
      item.onclick = (ev) => {
        ev.stopPropagation();
        menu.hidden = true;
        moreBtn.setAttribute("aria-expanded", "false");
        jobAction(job.album_id, "move", { to });
      };
      menu.appendChild(item);
    }
    moreBtn.onclick = (ev) => {
      ev.stopPropagation();
      const open = menu.hidden;
      document.querySelectorAll(".job-menu").forEach((m) => { m.hidden = true; });
      document.querySelectorAll("[aria-haspopup='menu']").forEach((b) => {
        b.setAttribute("aria-expanded", "false");
      });
      menu.hidden = !open;
      moreBtn.setAttribute("aria-expanded", String(open));
    };
    moreWrap.append(moreBtn, menu);
    wrap.appendChild(moreWrap);
  }
  if (job.state === "failed") {
    // 失败任务必须先把 failed 的章节重排回 pending，只改任务状态是跑不动的
    mk("重试", "", () => jobAction(job.album_id, "retry"));
  } else if (job.interrupted || job.state === "paused") {
    // 「下载中」但线程其实停了（进程被杀 / 容器重启）：给的是「开始」，
    // 不是「暂停」——对着一个没在跑的任务点暂停只会让人更糊涂。
    mk("开始", "primary", () => jobAction(job.album_id, "start"));
  } else if (job.state === "running") {
    mk("暂停队列", "", () => jobAction(job.album_id, "pause"),
       "下载线程只有一条：暂停这一张会在本集结束后暂停整条队列");
  } else if (job.state === "pending") {
    mk("开始", "", () => jobAction(job.album_id, "start"));
  }
  mk(ICON_TRASH, "danger icon-only", () => confirmRemove(job), "删除任务");
  return wrap;
}

/* 排序模式：卡片正文底部直接铺四个排序按钮，不依赖拖拽和溢出菜单。 */
function sortBar(job) {
  const bar = el("div", "job-sortbar");
  for (const [label, to, title] of [
    ["置顶", "top", "挪到队首，下一本就先下它"],
    ["上移", "up", "往前挪一位"],
    ["下移", "down", "往后挪一位"],
    ["置底", "bottom", "挪到队尾最后下"],
  ]) {
    const b = el("button", "btn sm ghost", label);
    b.type = "button";
    b.draggable = false;
    b.title = title;
    b.setAttribute("aria-label", `${title}（${job.title || job.album_id}）`);
    b.onclick = (ev) => {
      ev.stopPropagation();
      jobAction(job.album_id, "move", { to });
    };
    bar.appendChild(b);
  }
  return bar;
}


function buildJob(job) {
  const card = el("div", "card job");
  card.dataset.id = job.album_id;

  const grip = el("div", "job-grip");
  grip.innerHTML = ICON_GRIP;
  grip.title = "拖动可调整下载顺序";
  // 只有手柄能起拖：整卡 draggable 的话，想选一段文字、或按「暂停」时手抖
  // 几像素就会变成拖拽，按钮的 click 也就没了。
  // 上一版重做卡片时漏了这一句，于是 dragstart 永不触发——「拖动不生效」。
  grip.draggable = true;

  const cover = coverTile(job);

  const body = el("div", "job-body");
  const head = el("div", "job-head");
  const title = el("span", "job-title", job.title || "（未命名）");
  const chip = el("span", "chip " + (job.state || "pending"), job.label || "");
  head.append(title, chip);

  const credits = el("div", "job-credits");

  const meta = el("div", "job-meta");
  const id = el("span", "job-id", "#" + job.album_id);
  const countText = el("span");
  const etaText = el("span");
  const sizeText = el("span", "job-size");
  const pctText = el("span", "job-pct");
  // 失败入口：「98%」这种进度最会骗人，剩下那几集已经放弃了也看不出来。
  // 有失败集才出现，点开是集级抽屉（哪几集、什么原因、单独重试）。
  const failBtn = el("button", "fail-link");
  failBtn.type = "button";
  failBtn.hidden = true;
  failBtn.onclick = (ev) => {
    ev.stopPropagation();
    openTracks(card.dataset.id, title.textContent || "");
  };
  const note = el("span", "job-note");
  meta.append(id, countText, etaText, sizeText, pctText, failBtn, note);

  const bar = el("div", "bar");
  const fill = el("i");
  bar.appendChild(fill);

  body.append(head, credits, meta);
  if (sortMode) body.appendChild(sortBar(job));
  body.appendChild(bar);

  const side = el("div", "job-side");
  card.append(grip, cover, body, side);

  bindDrag(card, job);

  return { card, refs: { title, id, chip, credits, countText, etaText, sizeText,
                         pctText, failBtn, note, bar, fill, side, cover, grip },
           state: "" };
}

function updateJob(node, job) {
  const { refs } = node;
  refs.title.textContent = job.title || "（未命名）";
  refs.id.textContent = "#" + job.album_id;

  // 「作者 · 演播」一行：同名专辑靠它认，比 #id 直观
  const who = [job.author, job.narrator].filter(Boolean);
  refs.credits.textContent = who.length === 2 && job.narrator
    ? `${job.author} · ${job.narrator} 演播`
    : who.join(" · ");

  const forbidden = job.forbidden_count || 0;
  const denom = Math.max(0, (job.track_count || 0) - forbidden);
  refs.countText.textContent = job.track_count
    ? `${job.done_count} / ${denom} 集`
      + (forbidden ? `（另有 ${forbidden} 集会员专享）` : "")
    : "未同步章节";
  // 下完的任务「预计剩余」已经没有意义，那块位置改成说清什么时候下完的
  if (job.state === "done" && job.finished_at) {
    refs.etaText.textContent = "完成于 " + fmtWhen(job.finished_at);
    refs.sizeText.textContent = job.done_bytes
      ? "共 " + fmtBytes(job.done_bytes) : "";
    refs.pctText.textContent = "100%";
  } else {
    refs.etaText.textContent = job.eta_hours ? "约 " + fmtHours(job.eta_hours) : "";
    // 剩余体积估算（按已下完集的平均大小）：让「还要等多久 / 多大」一起有数
    const leftBytes = job.left_bytes || 0;
    refs.sizeText.textContent = leftBytes ? "剩余约 " + fmtBytes(leftBytes) : "";
    refs.pctText.textContent = job.track_count
      ? Math.round(Math.max(0, Math.min(100, job.percent || 0))) + "%"
      : "";
  }
  // 失败入口：只在真有失败集时出现。文案只报数——原因分很多种
  // （断流 / 鉴权被拒 / 尺寸不符 / 撞满上限），一行写不下，交给抽屉。
  const failed = job.failed_count || 0;
  refs.failBtn.hidden = !failed;
  if (failed) {
    refs.failBtn.textContent = `${failed} 集失败`;
    refs.failBtn.title = "点开看是哪几集、为什么失败，可单集重试";
  }

  // 入口已经把「N 集失败」说了：note 里若还写着同一件事（老库的「3 集失败」，
  // 或者收尾写的「剩余 3 集待重试」），就别在同一行再说一遍。
  let noteText = job.note || "";
  if (failed && noteText) {
    if (noteText === `${failed} 集失败`
        || new RegExp(`^剩余\\s*${failed}\\s*集`).test(noteText)) {
      noteText = "";
    }
  }
  refs.note.textContent = noteText ? "· " + noteText : "";
  refs.note.title = noteText || "";
  refs.fill.style.width = (job.percent || 0) + "%";
  refs.bar.className = "bar" + (job.state === "done" ? " ok" : "");

  const chipCls = "chip " + (job.interrupted ? "interrupted" : job.state);
  refs.chip.className = chipCls;
  refs.chip.textContent = job.label || "";

  // 状态没变就别重建右侧：按钮只在「开始/暂停/重试」之间切。
  // 键里带上 interrupted——同样是 running，「真在下」和「已中断」要换按钮。
  // 排序模式也决定右侧有没有置顶/更多，一并纳入键里。
  const chipKey = (job.interrupted ? "interrupted:" : "") + job.state
    + (sortMode ? ":sort" : "");
  if (node.state !== chipKey) {
    node.state = chipKey;
    refs.side.innerHTML = "";
    const side = actionButtons(job);
    while (side.firstChild) refs.side.appendChild(side.firstChild);
  }
}

/* ---------------- 拖拽排序 ----------------
   队列是顺序执行的，所以「排第几」就是「第几本下」，拖拽是最直观的
   表达方式。桌面端拖，移动端用卡片上的「置顶」按钮兜底。
   提交的是**完整顺序**：服务端只存 order_no 一列，全量重写最不容易出现
   「到底插在谁前面」的歧义。 */
function bindDrag(card, job) {
  card.addEventListener("dragstart", (e) => {
    store.dragging = job.album_id;
    card.classList.add("dragging");
    e.dataTransfer.effectAllowed = "move";
    // Firefox 不设 data 就不会触发 drag
    e.dataTransfer.setData("text/plain", job.album_id);
    // 拖的是 10×16 的手柄，拖影只有几个点太小了：把整张卡当拖影，
    // 落点判断才跟眼睛看到的一致。
    try { e.dataTransfer.setDragImage(card, 28, 22); } catch { /* 老浏览器 */ }
  });

  card.addEventListener("dragend", () => {
    store.dragging = null;
    card.classList.remove("dragging");
    clearDropMarks();
  });

  card.addEventListener("dragover", (e) => {
    const id = store.dragging;
    if (!id || id === job.album_id) return;
    e.preventDefault();
    e.dataTransfer.dropEffect = "move";
    const r = card.getBoundingClientRect();
    const after = e.clientY > r.top + r.height / 2;
    card.classList.toggle("drop-after", after);
    card.classList.toggle("drop-before", !after);
  });

  card.addEventListener("dragleave", (e) => {
    // 移到卡片内部的子元素也会触发 dragleave（事件从子元素冒上来），
    // 不判一下就会一边拖一边闪，落点标记根本看不清。
    if (e.relatedTarget && card.contains(e.relatedTarget)) return;
    card.classList.remove("drop-before", "drop-after");
  });

  card.addEventListener("drop", async (e) => {
    e.preventDefault();
    const id = store.dragging;
    const after = card.classList.contains("drop-after");
    clearDropMarks();
    if (!id || id === job.album_id) return;

    const ids = store.jobs.map((j) => j.album_id);
    const from = ids.indexOf(id);
    if (from < 0) return;
    ids.splice(from, 1);
    const anchor = ids.indexOf(job.album_id);
    ids.splice(anchor + (after ? 1 : 0), 0, id);
    try {
      await api("/api/jobs/order", { method: "POST", body: { order: ids } });
      toast("顺序已更新");
      reload({ force: true });
    } catch (err) { toast(err.message, "err"); }
  });
}

function clearDropMarks() {
  document.querySelectorAll(".job.drop-before, .job.drop-after")
    .forEach((n) => n.classList.remove("drop-before", "drop-after"));
}

function emptyState() {
  const box = el("div", "card empty");
  box.innerHTML = `
    <div class="empty-art" aria-hidden="true">
      <svg viewBox="0 0 96 72" width="96" height="72" fill="none">
        <rect x="14" y="12" width="68" height="48" rx="8"
              stroke="currentColor" stroke-width="1.6" opacity=".35"/>
        <path d="M30 30h36M30 40h24M30 50h16" stroke="currentColor"
              stroke-width="1.8" stroke-linecap="round" opacity=".45"/>
        <circle cx="72" cy="52" r="13" fill="var(--bg-elev)"
                stroke="currentColor" stroke-width="1.6" opacity=".55"/>
        <path d="M72 47v10M67 52h10" stroke="currentColor" stroke-width="1.8"
              stroke-linecap="round" opacity=".8"/>
      </svg>
    </div>
    <b>队列还是空的</b>
    <p>粘贴专辑 ID 或链接，先识别集数与音质，再决定加不加进来。</p>`;
  const add = el("button", "btn primary sm", "＋ 新增专辑");
  add.onclick = () => {
    const toggle = $("#btnToggleAdd");
    if (toggle && toggle.getAttribute("aria-expanded") !== "true") toggle.click();
  };
  box.appendChild(add);
  return box;
}

/* ---------------- 筛选：进行中 / 已完成 / 全部 ----------------
   下完的书会越攒越多（一个号能攒几百本），全铺在首屏等于把「还要盯的那几张」
   挤到屏幕外面去。默认只看进行中，数量直接标在按钮上，不点进去也知道有几本。 */

const FILTER_KEY = "ss.jobFilter";
const SORT_KEY = "ss.sortMode";
const DONE_KEY = "ss.doneOpen";
const FILTERS = ["active", "done", "all"];
const isDone = (job) => job.state === "done";
const PAGE_SIZE = 10;            // 每页只渲染这么多张卡，长队列用底部分页翻，不靠一路滚动

function readBool(key) {
  try { return localStorage.getItem(key) === "1"; } catch { return false; }
}
function saveBool(key, on) {
  try { localStorage.setItem(key, on ? "1" : "0"); } catch { /* 隐私模式忽略 */ }
}

function readFilter() {
  try {
    const saved = localStorage.getItem(FILTER_KEY);
    if (FILTERS.includes(saved)) return saved;
  } catch { /* 隐私模式下 localStorage 会抛，按默认走 */ }
  return "active";              // 首次进来只看进行中
}

let filter = readFilter();
let search = "";                // 关键词：匹配书名 / 作者 / 演播 / 编号
let failOnly = false;           // 只看有失败集的任务
let sortMode = readBool(SORT_KEY);   // 排序模式：卡片上直接铺排序按钮
let doneOpen = readBool(DONE_KEY);   // 「全部」下已完成分组是否展开（默认折叠）
let page = 1;                        // 当前页码（从 1 开始）

function visibleJobs() {
  let list;
  if (filter === "done") list = store.jobs.filter(isDone);
  else if (filter === "active") list = store.jobs.filter((j) => !isDone(j));
  else list = store.jobs.filter((j) => !isDone(j) || doneOpen);
  if (failOnly) list = list.filter((j) => (j.failed_count || 0) > 0);
  const kw = search.trim().toLowerCase();
  if (kw) {
    const terms = kw.split(/\s+/).filter(Boolean);
    list = list.filter((j) => {
      const hay = `${j.title || ""} ${j.author || ""} ${j.narrator || ""} `
        + `${j.album_id || ""} ${j.folder || ""}`.toLowerCase();
      return terms.every((t) => hay.includes(t));
    });
  }
  return list;
}

function syncFilterButtons() {
  document.querySelectorAll("#jobFilter .seg").forEach((b) => {
    const on = b.dataset.filter === filter;
    b.classList.toggle("on", on);
    b.setAttribute("aria-pressed", String(on));
  });
}

/* 页码序列：首尾常驻，当前页左右各留一页；中间断开处用 null 表示省略号。
   三四十本时只有 4 页就全铺开，不搞无意义的省略号。 */
function pageNumbers(cur, total) {
  if (total <= 7) return Array.from({ length: total }, (_, i) => i + 1);
  const keep = new Set([1, total, cur, cur - 1, cur + 1]);
  if (cur <= 3) [2, 3, 4].forEach((n) => keep.add(n));
  if (cur >= total - 2) [total - 3, total - 2, total - 1].forEach((n) => keep.add(n));
  const nums = [...keep].filter((n) => n >= 1 && n <= total).sort((a, b) => a - b);
  const out = [];
  let prev = 0;
  for (const n of nums) {
    if (n - prev > 1) out.push(null);
    out.push(n);
    prev = n;
  }
  return out;
}

function scrollJobsTop() {
  const box = $("#jobs");
  const wrap = box && box.closest(".wrap");
  if (!box || !wrap) return;
  const top = box.getBoundingClientRect().top - wrap.getBoundingClientRect().top + wrap.scrollTop;
  const reduce = window.matchMedia
    && window.matchMedia("(prefers-reduced-motion: reduce)").matches;
  if (wrap.scrollTo) {
    wrap.scrollTo({ top: Math.max(0, top - 14), behavior: reduce ? "auto" : "smooth" });
  } else {
    wrap.scrollTop = Math.max(0, top - 14);
  }
}

function goPage(next) {
  const total = visibleJobs().length;
  const pages = Math.max(1, Math.ceil(total / PAGE_SIZE));
  const target = Math.min(pages, Math.max(1, next));
  if (target === page) return;
  page = target;
  paintJobs();
  scrollJobsTop();
}

function renderPager(total, start, count, pages) {
  const pager = $("#jobPager");
  if (!pager) return;
  if (pages <= 1) {
    pager.hidden = true;
    return;
  }
  pager.hidden = false;
  const info = $("#jobPageInfo");
  const label = `第 ${start + 1}–${start + count} 本，共 ${total} 本`;
  if (info && info.textContent !== label) info.textContent = label;
  const prev = $("#jobPrev");
  const next = $("#jobNext");
  if (prev) prev.disabled = page <= 1;
  if (next) next.disabled = page >= pages;
  const nums = $("#jobPages");
  if (!nums) return;
  const seq = pageNumbers(page, pages);
  // 页码序列 + 当前页做签名：下载中轮询每 2 秒重画一次列表，但分页没翻时
  // 序列和 current 都不变，此时别碰 DOM——否则按钮被销毁重建，键盘焦点掉回
  // body、鼠标点击可能落在「销毁→重建」的空档里（和空态/卡片复用同一个道理）。
  const sig = seq.map((n) => (n === null ? "…" : String(n))).join(",") + "@" + page;
  if (nums.dataset.sig === sig) return;
  nums.dataset.sig = sig;
  nums.textContent = "";
  for (const n of seq) {
    if (n === null) {
      nums.appendChild(el("span", "job-pager-ellipsis", "…"));
      continue;
    }
    const b = el("button", "job-page" + (n === page ? " on" : ""), String(n));
    b.type = "button";
    b.setAttribute("aria-label", `第 ${n} 页`);
    if (n === page) b.setAttribute("aria-current", "page");
    b.onclick = () => goPage(n);
    nums.appendChild(b);
  }
}

function syncToolbar() {
  const failBtn = $("#btnFailOnly");
  if (failBtn) {
    failBtn.classList.toggle("on", failOnly);
    failBtn.setAttribute("aria-pressed", String(failOnly));
  }
  const sortBtn = $("#btnSortMode");
  if (sortBtn) {
    sortBtn.classList.toggle("on", sortMode);
    sortBtn.setAttribute("aria-pressed", String(sortMode));
  }
  const input = $("#jobSearch");
  if (input && input.value !== search) input.value = search;
}

function setFilter(next) {
  if (!FILTERS.includes(next) || next === filter) return;
  filter = next;
  page = 1;
  try { localStorage.setItem(FILTER_KEY, next); } catch { /* 忽略 */ }
  syncFilterButtons();
  paintJobs(true);              // 换了口径，卡片缓存全作废
}

function clearLocalFilters() {
  search = "";
  failOnly = false;
  page = 1;
  syncToolbar();
  paintJobs(true);
}

function filteredEmpty(all) {
  const box = el("div", "card empty");
  if (all.length && (search.trim() || failOnly)) {
    box.appendChild(el("b", "", "没有匹配的任务"));
    const bits = [];
    if (search.trim()) bits.push(`关键词「${search.trim()}」`);
    if (failOnly) bits.push("只看有失败");
    box.appendChild(el("p", "", `${bits.join(" + ")} 在「${
      filter === "done" ? "已完成" : filter === "all" ? "全部" : "进行中"
    }」里没有匹配结果。`));
    const clear = el("button", "btn sm", "清除筛选");
    clear.onclick = clearLocalFilters;
    box.appendChild(clear);
    return box;
  }
  const active = filter === "active";
  if (filter === "all" && all.some(isDone) && !doneOpen) {
    // 「全部」下已完成默认折叠：全下完时这里不能只写「还没有已完成的任务」
    const n = all.filter(isDone).length;
    box.appendChild(el("b", "", `已完成 ${n} 本已折叠`));
    box.appendChild(el("p", "", "点下面的按钮展开已完成的书籍。"));
    const open = el("button", "btn sm", `展开已完成（${n} 本）`);
    open.onclick = () => { doneOpen = true; saveBool(DONE_KEY, true); paintJobs(true); };
    box.appendChild(open);
    return box;
  }
  box.appendChild(el("b", "", active ? "没有进行中的任务" : "还没有已完成的任务"));
  box.appendChild(el("p", "", active
    ? "队列里的书都下完了，剩下的在「已完成」里。"
    : "一本下完会自动归到这里，正在下的在「进行中」。"));
  const go = el("button", "btn sm", active ? "查看已完成" : "查看进行中");
  go.onclick = () => setFilter(active ? "done" : "active");
  box.appendChild(go);
  return box;
}

/* 队列停了、但还有待重试的集：这是「点了开始什么也没反应」最常见的现场。
   失败集撞满重试次数上限后，`heal_jobs` 也**故意**不替它清零（否则每点一次
   开始就把死链重锤三遍），于是队列安静地停在「没有待下载的任务」，界面上
   只留下一张写着「待重试」的卡。给它一条明确能点的出路。 */
function renderResume() {
  const bar = $("#resumeBar");
  if (!bar) return;
  const w = (store.state || {}).worker || {};
  const waiting = (store.jobs || []).filter(
    (j) => !isDone(j) && (j.state === "failed" || (j.failed_count || 0) > 0));
  // 线程在跑就不必提示：这会儿点「全部重试」等于把正在下的那本也重排一遍
  const show = !w.running && waiting.length > 0;
  bar.hidden = !show;
  if (!show) return;
  const tracks = waiting.reduce((n, j) => n + (j.failed_count || 0), 0);
  $("#resumeTitle").textContent =
    `队列已停，还有 ${waiting.length} 个任务待重试`;
  $("#resumeSub").textContent = tracks
    ? `共 ${tracks} 集失败；清零重试次数后接着往下下，已下载的集不会重下`
    : "把这些任务接回队列并继续下载";
}

export function renderJobs(list) {
  // 正在拖的时候别重排：轮询每两秒回来一次，会把拖到一半的卡片抽走
  if (store.dragging) return;
  store.jobs = list;
  paintJobs();
  renderResume();
}

function paintJobs(reset = false) {
  const box = $("#jobs");
  const all = store.jobs;
  const doneN = all.filter(isDone).length;

  $("#numActive").textContent = String(all.length - doneN);
  $("#numDone").textContent = String(doneN);
  $("#numAll").textContent = String(all.length);
  // 侧栏徽标跟着默认视图走：写着「3」点进去就该有 3 张在等你，
  // 而不是 12 张里自己数出哪 3 张没下完。
  const badge = $("#tabCount");
  badge.textContent = String(all.length - doneN || "");
  badge.classList.toggle("on", all.length > doneN);

  // 排序模式影响卡片结构（多了排序条、少了置顶/更多），切换时必须整块重建
  const sortKey = sortMode ? "sort" : "normal";
  if (box.dataset.sort !== sortKey) {
    box.dataset.sort = sortKey;
    reset = true;
  }
  if (reset) {
    jobNodes.clear();
    box.innerHTML = "";
  }

  const list = visibleJobs();
  const total = list.length;
  const pages = Math.max(1, Math.ceil(total / PAGE_SIZE));
  if (page > pages) page = pages;
  if (page < 1) page = 1;
  const start = (page - 1) * PAGE_SIZE;
  const items = list.slice(start, start + PAGE_SIZE);
  const doneToggle = $("#doneToggle");
  const pager = $("#jobPager");

  if (!total) {
    jobNodes.clear();
    // 每两秒重画一次空状态会让里面的按钮移位、点击落空，同一种就复用；
    // 关键词 / 只看失败变了，空态内容也跟着变，所以一并放进 kind。
    const kind = `${all.length ? filter : "none"}|${search.trim()}|${failOnly ? 1 : 0}|${doneOpen ? 1 : 0}`;
    const cur = box.querySelector(".empty");
    if (!cur || cur.dataset.kind !== kind) {
      box.innerHTML = "";
      const node = all.length ? filteredEmpty(all) : emptyState();
      node.dataset.kind = kind;
      box.appendChild(node);
    }
    if (doneToggle) doneToggle.hidden = true;
    if (pager) pager.hidden = true;
    return;
  }

  const empty = box.querySelector(".empty");
  if (empty) empty.remove();

  const alive = new Set();
  items.forEach((job, index) => {
    alive.add(job.album_id);
    let node = jobNodes.get(job.album_id);
    if (!node) {
      node = buildJob(job);
      jobNodes.set(job.album_id, node);
    }
    updateJob(node, job);
    // 顺序只在增删任务时变，按位置对齐即可，别整块重排
    if (box.children[index] !== node.card) {
      box.insertBefore(node.card, box.children[index] || null);
    }
  });

  for (const [id, node] of jobNodes) {
    if (!alive.has(id)) {          // 任务被删了，或刚被筛掉 / 不再属于当前页
      node.card.remove();
      jobNodes.delete(id);
    }
  }
  while (box.children.length > items.length) box.removeChild(box.lastChild);

  // 「全部」口径下把已完成的折起来，长队列里不用一直往下滚
  if (doneToggle) {
    const showDone = filter === "all" && doneN > 0;
    doneToggle.hidden = !showDone;
    if (showDone) {
      doneToggle.textContent = doneOpen
        ? `收起已完成（${doneN} 本）`
        : `展开已完成（${doneN} 本）`;
      doneToggle.setAttribute("aria-expanded", String(doneOpen));
    }
  }
  renderPager(total, start, items.length, pages);
}

/* ---------------- 任务操作 ---------------- */
async function jobAction(id, action, body) {
  try {
    const r = await api(`/api/jobs/${id}/${action}`, { method: "POST", body });
    toast(r.message || "已提交");
    reload({ force: true });
  } catch (e) { toast(e.message, "err"); }
}

function confirmRemove(job) {
  const mask = el("div", "mask");
  const modal = el("div", "card modal");
  modal.appendChild(el("h3", "", "删除任务"));
  modal.appendChild(el("p", "", `${job.title || job.album_id} · 已下载 ${job.done_count || 0} 集`));
  modal.appendChild(el("p", "", "「只删任务」保留已下载的音频文件；「连文件一起删」会先把文件列出来，再让你确认一次。"));

  const foot = el("div", "foot");
  const cancel = el("button", "btn", "取消");
  cancel.onclick = () => mask.remove();
  const onlyTask = el("button", "btn", "只删任务");
  onlyTask.onclick = async () => {
    try {
      await api(`/api/jobs/${job.album_id}?with_files=0`, { method: "DELETE" });
      mask.remove(); toast("已删除任务"); reload({ force: true });
    } catch (e) { toast(e.message, "err"); }
  };
  const withFiles = el("button", "btn danger", "连文件一起删");
  withFiles.onclick = () => previewRemove(job, mask);
  foot.append(cancel, onlyTask, withFiles);
  modal.appendChild(foot);
  mask.appendChild(modal);
  mask.onclick = (ev) => { if (ev.target === mask) mask.remove(); };
  mountModal(mask, modal, modal.querySelector("h3").textContent);
}

async function previewRemove(job, oldMask) {
  try {
    const r = await api(`/api/jobs/${job.album_id}?with_files=1`, { method: "DELETE" });
    if (oldMask) oldMask.remove();
    const files = r.files || [];
    const outside = r.outside || [];
    const mask = el("div", "mask");
    const modal = el("div", "card modal");
    modal.appendChild(el("h3", "", "确认删除文件和任务"));
    modal.appendChild(el("p", "", `将删除 ${files.length} 个文件，并把任务从库里移除。此操作不可撤销。`));
    if (files.length) {
      const box = el("div", "files");
      files.slice(0, 60).forEach((f) => box.appendChild(el("div", "", f)));
      if (files.length > 60) box.appendChild(el("div", "", `… 其余 ${files.length - 60} 个`));
      modal.appendChild(box);
    } else {
      modal.appendChild(el("p", "", "没有找到已下载的文件，只会删任务记录。"));
    }
    if (outside.length) {
      // 后端按「媒体库 / 工作目录 / 数据目录」白名单过滤，库目录外的路径
      // 一律不删（换过目录或库被外部写过时，那些可能是别的文件）。
      modal.appendChild(el("p", "", `另有 ${outside.length} 个文件不在当前配置的库目录内，出于安全不会删除：`));
      const obox = el("div", "files");
      outside.slice(0, 20).forEach((f) => obox.appendChild(el("div", "", f)));
      if (outside.length > 20) obox.appendChild(el("div", "", `… 其余 ${outside.length - 20} 个`));
      modal.appendChild(obox);
    }
    const foot = el("div", "foot");
    const cancel = el("button", "btn", "取消");
    cancel.onclick = () => mask.remove();
    const ok = el("button", "btn danger", "确认删除");
    ok.onclick = async () => {
      try {
        const done = await api(`/api/jobs/${job.album_id}?with_files=1&yes=1`, { method: "DELETE" });
        mask.remove();
        toast(done.message || "已删除", "ok");
        reload({ force: true });
      } catch (e) { toast(e.message, "err"); }
    };
    foot.append(cancel, ok);
    modal.appendChild(foot);
    mask.appendChild(modal);
    mask.onclick = (ev) => { if (ev.target === mask) mask.remove(); };
    mountModal(mask, modal, modal.querySelector("h3").textContent);
  } catch (e) { toast(e.message, "err"); }
}

/* ---------------- 新增专辑：先识别，再入队 ---------------- */
/* 两步的意义：识别只读不写库，看清「多少集 / 多久下完」再决定；
   误粘一个 3000 集的专辑不会立刻污染队列。 */
const splitIds = (raw) =>
  raw.split(/[\s,，、]+/).map((s) => s.trim()).filter(Boolean);

export async function addOne(r) {
  const btn = r._btn;
  if (btn) btn.disabled = true;
  try {
    const res = await api("/api/add", { method: "POST", body: { album_id: r.album_id } });
    r.in_queue = true;
    r.state = "pending";
    r.label = "排队";
    if (btn) { btn.textContent = "已加入"; btn.className = "btn sm"; }
    if (r._chip) {           // 卡片上的状态标签也要跟着亮起来
      r._chip.hidden = false;
      r._chip.className = "chip pending";
      r._chip.textContent = "排队";
    }
    toast(`${res.title || r.title} · ${res.message}`, "ok");
    reload({ force: true });
    return true;
  } catch (e) {
    toast(e.message, "err");
    if (btn) btn.disabled = false;
    return false;
  }
}

export function probeCard(r) {
  const card = el("div", "card probe");
  const left = el("div");
  const head = el("div", "p-head");
  head.appendChild(el("span", "p-title", r.title || "（无标题）"));
  head.appendChild(el("span", "p-id", "#" + r.album_id));
  // 状态标签先建好再决定显不显示：加入队列后要把「排队」补上，
  // 而不是只把按钮文字改成「已加入」——那样卡片上完全看不出结果。
  const chip = el("span", "chip " + (r.state || "pending"), r.label || "已在队列");
  chip.hidden = !r.in_queue;
  r._chip = chip;
  head.appendChild(chip);
  left.appendChild(head);

  const meta = el("div", "p-meta");
  const who = [r.author, r.narrator].filter(Boolean).join(" · ");
  if (who) meta.appendChild(el("span", "", who));
  meta.appendChild(el("span", "", r.track_count ? "" : "集数待定"));
  const cnt = meta.lastChild;
  if (r.track_count) {
    cnt.appendChild(document.createTextNode("共 "));
    cnt.appendChild(el("b", "", String(r.track_count)));
    cnt.appendChild(document.createTextNode(" 集"));
  }

  if (r.total_seconds) {
    const s = el("span", "");
    s.appendChild(document.createTextNode("音频约 "));
    s.appendChild(el("b", "", fmtHours(r.total_seconds / 3600)));
    meta.appendChild(s);
  }
  if (r.eta_hours) {
    const s = el("span", "");
    s.appendChild(document.createTextNode("预计下载 "));
    s.appendChild(el("b", "", "约 " + fmtHours(r.eta_hours)));
    s.appendChild(document.createTextNode(`（${r.per_hour} 集/小时）`));
    meta.appendChild(s);
  }
  if (r.total_from_cache) meta.appendChild(el("span", "", "集数取自本地缓存"));
  // 已在队列的专辑：识别卡直接显示已经下到哪了，不用再往下翻任务列表
  if (r.in_queue && r.done_count) {
    const s = el("span", "");
    s.appendChild(document.createTextNode("已下 "));
    s.appendChild(el("b", "", String(r.done_count)));
    s.appendChild(document.createTextNode(
      r.track_count ? ` / ${r.track_count} 集` : " 集"));
    meta.appendChild(s);
  }
  left.appendChild(meta);
  // 识别卡也带封面：这一步就是「看清再入队」，封面是最快的确认方式
  card.appendChild(coverTile(r));
  card.appendChild(left);

  const side = el("div", "p-side");
  if (r.in_queue) {
    const b = el("button", "btn sm", "已在队列");
    b.disabled = true;
    side.appendChild(b);
  } else {
    const b = el("button", "btn sm primary", "加入队列");
    r._btn = b;
    b.onclick = () => addOne(r);
    side.appendChild(b);
  }
  card.appendChild(side);
  return card;
}

export function probeError(id, message) {
  const card = el("div", "card probe err");
  const left = el("div");
  const head = el("div", "p-head");
  head.appendChild(el("span", "p-title", id));
  left.appendChild(head);
  left.appendChild(el("div", "p-meta", message));
  card.appendChild(left);
  return card;
}

async function probeAlbums() {
  const btn = $("#btnProbe");
  // 按钮在飞行中被禁用，但 Enter 键绕过按钮直接调用本函数；
  // 不带这道门就会并发打第二串 /api/probe，并把已出的卡片清空。
  if (btn.disabled) return;
  const raw = $("#albumInput").value.trim();
  if (!raw) return toast("先粘一个专辑链接或 ID", "err");
  const ids = [...new Set(splitIds(raw))];
  const box = $("#probes");
  btn.disabled = true;
  btn.textContent = "识别中…";
  box.innerHTML = "";
  const done = [];
  try {
    // 服务端是 ThreadingHTTPServer，批量识别并发 4 条，别让 10 个专辑
    // 串行等 10 次网络往返；结果按输入顺序落卡片，不按返回先后乱跳。
    const results = new Array(ids.length);
    let next = 0;
    const lane = async () => {
      while (next < ids.length) {
        const i = next++;
        const id = ids[i];
        try {
          results[i] = { ok: true, value: await api("/api/probe",
            { method: "POST", body: { album_id: id } }) };
        } catch (e) {
          results[i] = { ok: false, id, error: e };
        }
      }
    };
    await Promise.all(Array.from({ length: Math.min(4, ids.length) }, lane));
    for (const r of results) {
      if (!r) continue;
      if (r.ok) {
        done.push(r.value);
        box.appendChild(probeCard(r.value));
      } else {
        box.appendChild(probeError(r.id, r.error.message));
      }
    }
  } finally {
    btn.disabled = false;
    btn.textContent = "识别专辑";
  }

  const todo = done.filter((r) => !r.in_queue);
  if (todo.length > 1) {
    const foot = el("div", "probe-foot");
    const all = el("button", "btn sm", `全部加入（${todo.length}）`);
    all.onclick = async () => {
      all.disabled = true;
      all.textContent = "加入中…";
      let ok = 0;
      for (const r of todo) if (await addOne(r)) ok++;
      all.textContent = `已加入 ${ok} 个`;
    };
    foot.appendChild(all);
    box.appendChild(foot);
  }
}

/* ---------------- 运行控制（全在顶栏，不用滚到队列头） ---------------- */
function bindRunControls() {
  $("#btnAllStart").onclick = async () => {
    // 空 / 0 = 不限；负数、小数、非数字以前会被 parseInt 悄悄截断或当成
    // 不限发下去（-5 会让本轮一开跑就「上限已用完」），先在本地拦下来。
    const rawLimit = $("#runLimit").value.trim();
    let limit = null;
    if (rawLimit !== "") {
      const n = Number(rawLimit);
      if (!Number.isInteger(n) || n < 0) {
        return toast("「本次最多」要填 0 或正整数，留空表示不限", "err");
      }
      limit = n > 0 ? n : null;
    }
    try {
      const r = await api("/api/run", { method: "POST", body: { limit } });
      toast(r.message || "已开始");
      setTimeout(() => reload(), 600);
    } catch (e) { toast(e.message, "err"); }
  };
  $("#btnAllPause").onclick = async () => {
    try {
      const r = await api("/api/pause", { method: "POST" });
      toast(r.message || "已暂停");
      setTimeout(() => reload(), 600);
    } catch (e) { toast(e.message, "err"); }
  };
  $("#btnAllStop").onclick = async () => {
    try {
      const r = await api("/api/stop", { method: "POST" });
      toast(r.message || "正在停止");
      setTimeout(() => reload(), 800);
    } catch (e) { toast(e.message, "err"); }
  };
  // 「新增专辑」默认收起：识别是低频动作，不该常驻占掉首屏
  const toggle = $("#btnToggleAdd");
  toggle.onclick = () => {
    const wrap = $("#addWrap");
    const open = wrap.hidden;
    wrap.hidden = !open;
    toggle.setAttribute("aria-expanded", String(open));
    toggle.textContent = open ? "收起" : "＋ 新增专辑";
    if (open) $("#albumInput").focus();
  };
  // 全部重试：清零失败集的重试次数并立刻开跑。和「全部开始」的区别只有
  // 一条——它会动 `tries`，所以必须是一次明确的人工动作。
  const retryAll = $("#btnRetryAll");
  if (retryAll) retryAll.onclick = async () => {
    retryAll.disabled = true;
    const label = retryAll.textContent;
    retryAll.textContent = "重试中…";
    try {
      const r = await api("/api/jobs/retry-all", { method: "POST", body: {} });
      toast(r.message || "已重试", "ok");
      reload({ force: true });
    } catch (e) { toast(e.message, "err"); }
    finally { retryAll.disabled = false; retryAll.textContent = label; }
  };
}

/* 入口调用一次：把「重取数据」的函数注入进来，再绑本页的事件。
   顺序上必须先注入再绑——按钮的处理函数里立刻就会用到它。 */
export function initJobs({ refresh }) {
  reload = refresh;
  $("#btnProbe").onclick = probeAlbums;
  $("#albumInput").addEventListener("keydown", (e) => {
    if (e.key === "Enter") probeAlbums();
  });
  document.querySelectorAll("#jobFilter .seg").forEach((b) => {
    b.onclick = () => setFilter(b.dataset.filter);
  });
  syncFilterButtons();          // 上次停在哪个口径，这次就还是它
  syncToolbar();
  bindQueueTools();
  bindRunControls();
  // 点页面任意处收起任务卡的排序菜单
  document.addEventListener("click", () => {
    document.querySelectorAll(".job-menu").forEach((m) => { m.hidden = true; });
    document.querySelectorAll("[aria-haspopup='menu']").forEach((b) => {
      b.setAttribute("aria-expanded", "false");
    });
  });
  // Esc 也收起排序菜单（焦点还在菜单按钮上时）
  document.addEventListener("keydown", (ev) => {
    if (ev.key !== "Escape") return;
    document.querySelectorAll(".job-menu").forEach((m) => { m.hidden = true; });
    document.querySelectorAll("[aria-haspopup='menu']").forEach((b) => {
      b.setAttribute("aria-expanded", "false");
    });
  });
}

/* 队列工具条：搜索 / 只看有失败 / 排序模式 / 已完成折叠 / 分页 /
   队列导入导出 / 两条提示条的跳转。绑定一次，状态都在模块级变量里。 */
function bindQueueTools() {
  const searchInput = $("#jobSearch");
  if (searchInput) {
    let timer = 0;
    searchInput.addEventListener("input", () => {
      clearTimeout(timer);
      timer = setTimeout(() => {
        search = searchInput.value || "";
        page = 1;
        paintJobs();
      }, 120);
    });
  }
  const failBtn = $("#btnFailOnly");
  if (failBtn) failBtn.onclick = () => {
    failOnly = !failOnly;
    page = 1;
    syncToolbar();
    paintJobs();
  };
  const sortBtn = $("#btnSortMode");
  if (sortBtn) sortBtn.onclick = () => {
    sortMode = !sortMode;
    saveBool(SORT_KEY, sortMode);
    page = 1;
    syncToolbar();
    paintJobs();                 // dataset.sort 变化会触发整块重建
  };
  const doneToggle = $("#doneToggle");
  if (doneToggle) doneToggle.onclick = () => {
    doneOpen = !doneOpen;
    saveBool(DONE_KEY, doneOpen);
    page = 1;
    paintJobs(true);
  };
  const jobPrev = $("#jobPrev");
  if (jobPrev) jobPrev.onclick = () => goPage(page - 1);
  const jobNext = $("#jobNext");
  if (jobNext) jobNext.onclick = () => goPage(page + 1);
  const fixCookie = $("#btnFixCookie");
  if (fixCookie) fixCookie.onclick = () => {
    location.hash = "#set-account";    // ui.js 监听 hashchange 切页并滚到分区
  };
  const goPaths = $("#btnGoPaths");
  if (goPaths) goPaths.onclick = () => {
    location.hash = "#set-paths";
  };
  const exportBtn = $("#btnQueueExport");
  if (exportBtn) exportBtn.onclick = async () => {
    try {
      const r = await api("/api/jobs/export");
      const stamp = new Date().toISOString().slice(0, 19).replace(/[:T]/g, "-");
      downloadText(`stillstream-queue-${stamp}.json`,
        JSON.stringify(r, null, 2), "application/json");
      toast(`已导出 ${(r.jobs || []).length} 个任务`);
    } catch (e) { toast(e.message, "err"); }
  };
  const uploadBtn = $("#btnQueueImport");
  const queueFile = $("#f-queue-file");
  if (uploadBtn && queueFile) {
    uploadBtn.onclick = () => { queueFile.value = ""; queueFile.click(); };
    queueFile.onchange = async () => {
      const f = (queueFile.files || [])[0];
      if (!f) return;
      try {
        const data = JSON.parse(await f.text());
        const r = await api("/api/jobs/import", { method: "POST", body: data });
        toast(r.message || "已导入", "ok");
        reload({ force: true });
      } catch (e) {
        toast("导入失败：" + e.message, "err");
      } finally {
        queueFile.value = "";
      }
    };
  }
}
