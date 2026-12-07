/* still-stream 控制台脚本。
   只用原生 DOM，不引框架：整个前端就十来个页面元素，加一层构建链
   反而让「改一行要重新打包」成为新的出错点。
   轮询只打 /api/board 一个接口，带 rev 做条件返回。 */

"use strict";

/* ---------------- 基础设施 ---------------- */
const $ = (sel) => document.querySelector(sel);
const el = (tag, cls, text) => {
  const n = document.createElement(tag);
  if (cls) n.className = cls;
  if (text !== undefined) n.textContent = text;
  return n;
};

const store = {
  token: "",
  state: null,
  jobs: [],
  logsSince: 0,
  rev: null,
  tab: "jobs",
  timer: null,
  settingsDirty: false,
};

/* token：URL 带一次就存起来并清掉地址栏，避免分享链接时泄露 */
(function initToken() {
  const url = new URL(location.href);
  const fromUrl = url.searchParams.get("token");
  if (fromUrl) {
    localStorage.setItem("stillstream-token", fromUrl);
    url.searchParams.delete("token");
    history.replaceState(null, "", url.pathname + url.hash);
  }
  // 旧键 xmd-token 也认一次：改了项目名不该让人重新输一遍口令
  store.token = localStorage.getItem("stillstream-token")
    || localStorage.getItem("xmd-token") || "";
  if (store.token) localStorage.setItem("stillstream-token", store.token);
})();

async function api(path, { method = "GET", body = null } = {}) {
  const headers = {};
  if (store.token) headers["X-Stillstream-Token"] = store.token;
  if (body) headers["Content-Type"] = "application/json";
  const res = await fetch(path, {
    method,
    headers,
    body: body ? JSON.stringify(body) : null,
  });
  let data = null;
  try { data = await res.json(); } catch (_) { /* 空响应 */ }
  if (res.status === 401) {
    toast("需要访问口令：请在地址后加 ?token=你的口令", "err");
    throw new Error("unauthorized");
  }
  if (!res.ok && data && data.error) throw new Error(data.error);
  if (!res.ok && !data) throw new Error("HTTP " + res.status);
  return data || {};
}

function toast(message, kind = "") {
  const box = $("#toast");
  const t = el("div", "toast " + kind, message);
  box.appendChild(t);
  setTimeout(() => {
    t.style.opacity = "0";
    t.style.transition = "opacity .25s";
    setTimeout(() => t.remove(), 260);
  }, kind === "err" ? 4200 : 2400);
}

/* 顶栏是 sticky 的，窄屏还会换行成两排；设置页的分区条要正好贴在它下沿，
   所以量一个真实高度写进 --topbar-h，别用写死的 56/76 去猜。 */
(function syncTopbarHeight() {
  const bar = document.querySelector(".topbar");
  const apply = () => document.documentElement.style
    .setProperty("--topbar-h", bar.offsetHeight + "px");
  apply();
  addEventListener("resize", apply);
  if ("ResizeObserver" in window) new ResizeObserver(apply).observe(bar);
})();

/* ---------------- 主题 ---------------- */
(function initTheme() {
  const saved = localStorage.getItem("stillstream-theme")
    || localStorage.getItem("xmd-theme");
  if (saved) document.documentElement.dataset.theme = saved;

  // 图标用内联 SVG，避免 ◐ 这类字形在不同系统上糊成一个黑点
  const SUN = '<svg viewBox="0 0 24 24" width="17" height="17" fill="none" stroke="currentColor" ' +
    'stroke-width="1.7" stroke-linecap="round"><circle cx="12" cy="12" r="4.1"/>' +
    '<path d="M12 2.8v2M12 19.2v2M2.8 12h2M19.2 12h2M5.5 5.5l1.4 1.4M17.1 17.1l1.4 1.4' +
    'M18.5 5.5l-1.4 1.4M6.9 17.1l-1.4 1.4"/></svg>';
  const MOON = '<svg viewBox="0 0 24 24" width="17" height="17" fill="none" stroke="currentColor" ' +
    'stroke-width="1.7" stroke-linejoin="round"><path d="M20.2 14.4A8.4 8.4 0 0 1 9.6 3.8a8.4 8.4 0 1 0 10.6 10.6Z"/></svg>';

  const isDark = () => {
    const cur = document.documentElement.dataset.theme;
    return cur === "dark" || (cur === "auto" && matchMedia("(prefers-color-scheme: dark)").matches);
  };
  const syncIcon = () => {
    const btn = $("#btnTheme");
    const dark = isDark();
    btn.innerHTML = dark ? SUN : MOON;
    btn.title = dark ? "切换到浅色" : "切换到深色";
    btn.setAttribute("aria-label", btn.title);
  };
  syncIcon();
  matchMedia("(prefers-color-scheme: dark)").addEventListener("change", () => {
    if (document.documentElement.dataset.theme === "auto") syncIcon();
  });
  $("#btnTheme").onclick = () => {
    document.documentElement.dataset.theme = isDark() ? "light" : "dark";
    localStorage.setItem("stillstream-theme", document.documentElement.dataset.theme);
    syncIcon();
  };
})();

/* ---------------- 状态渲染 ---------------- */
const fmtHours = (h) => {
  if (h === null || h === undefined) return "–";
  if (h < 1) return Math.max(1, Math.round(h * 60)) + " 分钟";
  if (h < 24) return (Math.round(h * 10) / 10) + " 小时";
  return (Math.round(h / 2.4) / 10) + " 天";
};

/* 完成时间只报「月-日 时:分」：任务卡上没人关心年份，写全了反而挤。
   秒级时间戳（store 里存的 time.time()）不是毫秒，别忘乘 1000。 */
const fmtWhen = (ts) => {
  const d = new Date((ts || 0) * 1000);
  if (!ts || isNaN(d.getTime())) return "–";
  const p = (n) => String(n).padStart(2, "0");
  return `${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}`;
};

function setStatus(kind, text) {
  const pill = $("#status");
  pill.className = "status" + (kind ? " " + kind : "");
  $("#statusText").textContent = text;
}

function renderState(s) {
  store.state = s;
  const w = s.worker || {};
  const q = s.queue || {};

  if (!w.running) {
    setStatus("", "空闲");
    $("#btnStart").disabled = false;
    $("#btnPause").disabled = true;
    $("#btnStop").disabled = true;
  } else if (w.paused) {
    setStatus("paused", "已暂停");
    $("#btnStart").disabled = true;
    $("#btnPause").disabled = true;
    $("#btnStop").disabled = false;
  } else if (w.current && w.current.track_title) {
    setStatus("running", "下载中");
    $("#btnStart").disabled = true;
    $("#btnPause").disabled = false;
    $("#btnStop").disabled = false;
  } else {
    setStatus("running", "运行中");
    $("#btnStart").disabled = true;
    $("#btnPause").disabled = false;
    $("#btnStop").disabled = false;
  }

  $("#sJobs").textContent = q.jobs ?? "–";
  $("#sDone").innerHTML = (q.done ?? "–") + "<small>集</small>";
  $("#sLeft").innerHTML = (q.pending ?? "–") + "<small>集</small>";
  const quota = w.quota || {};
  const used = quota.served ?? 0;
  const cap = quota.per_hour ?? ((s.settings_brief && s.settings_brief.per_hour) || 300);
  $("#sQuota").innerHTML = used + "<small>/ " + cap + " 集</small>";

  const donePct = q.total ? Math.min(100, (q.done / q.total) * 100) : 0;
  const leftPct = q.total ? Math.min(100, (q.pending / q.total) * 100) : 0;
  const jobsPct = q.jobs ? Math.min(100, ((q.jobs_done || 0) / q.jobs) * 100) : 0;
  $("#sDoneBar").style.width = donePct + "%";
  $("#sLeftBar").style.width = leftPct + "%";
  $("#sJobsBar").style.width = jobsPct + "%";
  $("#sQuotaBar").style.width = Math.min(100, (used / Math.max(1, cap)) * 100) + "%";
  const hintParts = [];
  // cap 是「每小时配额」，但真实的集速是配额和曲间抖动里较小的那个；
  // 报 ETA 的用后者，解释原因时才提配额，免得两个数字互相打架。
  const rate = q.rate || cap;
  if (q.pending) hintParts.push(`剩余约 ${fmtHours(q.eta_hours)}（按 ${rate} 集/小时）`);
  const budget = w.budget;
  if (budget && budget.limit) {
    hintParts.push(budget.left > 0
      ? `本次上限 ${budget.limit} 集，还剩 ${budget.left} 集`
      : `本次上限 ${budget.limit} 集已用完`);
  }
  $("#queueHint").textContent = hintParts.join(" · ");

  // 正在下载
  const now = $("#now");
  if (w.running && w.current && w.current.track_title) {
    const c = w.current;
    now.classList.add("on");
    $("#nowTitle").textContent = c.album_title || c.album_id || "正在下载";
    $("#nowSub").textContent = c.album_id ? "#" + c.album_id : "";
    const pct = c.total ? Math.min(100, (c.pos / c.total) * 100) : 0;
    $("#nowBar").style.width = pct + "%";
    $("#nowTrack").textContent = `第 ${c.index} 集 · ${c.track_title}`;
    $("#nowCount").textContent = c.total ? `本次 ${c.pos} / ${c.total} 集` : "";
  } else {
    now.classList.remove("on");
  }
}

/* ---------------- 任务列表：按 album_id 复用节点 ----------------
   以前每两秒 `box.innerHTML=""` 重建整块列表：正想点「暂停」的按钮会在
   按下前一瞬间被换成新节点，点击落空；焦点也会丢。现在每个任务只建一次
   节点，之后只改文字/宽度/状态标签，状态没变连按钮都不动。 */
const jobNodes = new Map();      // album_id → { card, refs, state }

function actionButtons(job) {
  const wrap = el("div", "job-side");
  if (job.interrupted) {
    // 「下载中」但线程其实停了（进程被杀 / 容器重启）：给的是「继续」，
    // 不是「暂停」——对着一个没在跑的任务点暂停只会让人更糊涂。
    const b = el("button", "btn sm", "继续");
    b.onclick = () => jobAction(job.album_id, "resume");
    wrap.appendChild(b);
  } else if (job.state === "paused") {
    const b = el("button", "btn sm", "继续");
    b.onclick = () => jobAction(job.album_id, "resume");
    wrap.appendChild(b);
  } else if (job.state === "failed") {
    // 失败任务必须先把 failed 的章节重排回 pending，只改任务状态是跑不动的
    const b = el("button", "btn sm", "重试");
    b.onclick = () => jobAction(job.album_id, "retry");
    wrap.appendChild(b);
  } else if (job.state === "pending" || job.state === "running") {
    const b = el("button", "btn sm", "暂停");
    b.onclick = () => jobAction(job.album_id, "pause");
    wrap.appendChild(b);
  }
  const del = el("button", "btn sm danger", "删除");
  del.onclick = () => confirmRemove(job);
  wrap.appendChild(del);
  return wrap;
}

function buildJob(job) {
  const card = el("div", "card job");
  const left = el("div");
  const head = el("div", "job-head");
  const title = el("span", "job-title", job.title || "（未命名）");
  head.appendChild(title);
  head.appendChild(el("span", "job-id", "#" + job.album_id));
  left.appendChild(head);

  const note = el("div", "job-note");
  left.appendChild(note);

  const prog = el("div", "job-progress");
  const row = el("div", "row");
  const countText = el("span");
  const etaText = el("span");
  row.appendChild(countText);
  row.appendChild(etaText);
  prog.appendChild(row);
  const bar = el("div", "bar");
  const fill = el("i");
  bar.appendChild(fill);
  prog.appendChild(bar);

  // 右侧一格装「状态标签 + 操作」，别分两列，窄屏才不会挤成一团
  const side = el("div", "job-side");
  card.appendChild(left);
  card.appendChild(side);
  // 进度条直接挂在卡片上（不在左列里）：`.job` 是 1fr/auto 两列，右侧
  // 按钮组宽度一变左列就跟着变，条子的右端会在每张卡之间错开几个像素。
  // 让它跨两列，四张卡的条就永远等长。
  card.appendChild(prog);

  return { card, refs: { title, note, countText, etaText, bar, fill, side }, state: "" };
}

function updateJob(node, job) {
  const { refs } = node;
  refs.title.textContent = job.title || "（未命名）";
  const note = job.note || "";
  refs.note.textContent = note;
  refs.note.style.display = note ? "" : "none";

  refs.countText.textContent = job.track_count
    ? `${job.done_count} / ${job.track_count} 集`
    : "未同步章节";
  // 下完的任务「预计剩余」已经没有意义，那块位置改成说清什么时候下完的
  if (job.state === "done" && job.finished_at) {
    refs.etaText.textContent = "完成于 " + fmtWhen(job.finished_at);
  } else {
    refs.etaText.textContent = job.eta_hours ? "约 " + fmtHours(job.eta_hours) : "";
  }
  refs.fill.style.width = (job.percent || 0) + "%";
  refs.bar.className = "bar" + (job.state === "done" ? " ok" : "");

  // 状态没变就别重建右侧：按钮只在「暂停/继续/重试」之间切。
  // 键里带上 interrupted——同样是 running，「真在下」和「已中断」要换按钮。
  const chipKey = (job.interrupted ? "interrupted:" : "") + job.state;
  if (node.state !== chipKey) {
    node.state = chipKey;
    refs.side.innerHTML = "";
    const side = actionButtons(job);
    while (side.firstChild) refs.side.appendChild(side.firstChild);
    const chip = el("span", "chip " + (job.interrupted ? "interrupted" : job.state),
                    job.label);
    refs.side.prepend(chip);
  } else {
    const chip = refs.side.firstChild;
    if (chip) {
      chip.className = "chip " + (job.interrupted ? "interrupted" : job.state);
      chip.textContent = job.label;
    }
  }
}

function renderJobs(list) {
  store.jobs = list;
  const box = $("#jobs");
  $("#queueCount").textContent = list.length ? String(list.length) : "";

  if (!list.length) {
    jobNodes.clear();
    box.innerHTML = "";
    const empty = el("div", "card empty");
    empty.appendChild(el("b", "", "还没有任务"));
    empty.appendChild(document.createTextNode("先在上面识别一个专辑，点「加入队列」"));
    box.appendChild(empty);
    return;
  }

  const empty = box.querySelector(".empty");
  if (empty) empty.remove();

  const alive = new Set();
  list.forEach((job, index) => {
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
    if (!alive.has(id)) {          // 任务被删了
      node.card.remove();
      jobNodes.delete(id);
    }
  }
  while (box.children.length > list.length) box.removeChild(box.lastChild);
}

/* ---------------- 轮询：一个接口拿全 ----------------
   原先两秒打两次（/api/state + /api/jobs），各自读一遍配置、开一个 SQLite
   连接、把同一份 jobs() 算两遍；日志页还要再来一次。现在并成 /api/board，
   并带上 rev —— 数据没变时服务端只回一个空壳，前端连 DOM 都不用碰。 */
async function refresh({ force = false } = {}) {
  const qs = new URLSearchParams();
  if (!force && store.rev !== null) qs.set("rev", store.rev);
  if (store.tab === "logs") qs.set("since", store.logsSince);
  try {
    const r = await api("/api/board" + (qs.toString() ? "?" + qs : ""));
    if (r.unchanged) return;
    store.rev = r.rev;
    renderState(r.state || {});
    renderJobs(r.jobs || []);
    if (r.logs && r.logs.lines && r.logs.lines.length) appendLogs(r.logs.lines);
  } catch (e) {
    if (e.message !== "unauthorized") setStatus("", "连接断开");
  }
}

/* 弹窗统一从这里挂：加 role/aria、把焦点放到第一个按钮、Esc 关掉。
   两处确认框各写一遍挂载时，这些细节总会漏掉一处。 */
function mountModal(mask, modal, label) {
  modal.setAttribute("role", "dialog");
  modal.setAttribute("aria-modal", "true");
  modal.setAttribute("aria-label", label);
  $("#modalRoot").appendChild(mask);
  const first = modal.querySelector("button");
  if (first) first.focus();
}

document.addEventListener("keydown", (ev) => {
  if (ev.key !== "Escape") return;
  const masks = document.querySelectorAll(".mask");
  if (masks.length) masks[masks.length - 1].remove();   // 只关最上面那层
});

/* ---------------- 任务操作 ---------------- */
async function jobAction(id, action) {
  try {
    const r = await api(`/api/jobs/${id}/${action}`, { method: "POST" });
    toast(r.message || "已提交");
    refresh({ force: true });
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
      mask.remove(); toast("已删除任务"); refresh({ force: true });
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
        refresh({ force: true });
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

async function addOne(r) {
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
    refresh({ force: true });
    return true;
  } catch (e) {
    toast(e.message, "err");
    if (btn) btn.disabled = false;
    return false;
  }
}

function probeCard(r) {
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

function probeError(id, message) {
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
  const raw = $("#albumInput").value.trim();
  if (!raw) return toast("先粘一个专辑链接或 ID", "err");
  const ids = [...new Set(splitIds(raw))];
  const btn = $("#btnProbe");
  const box = $("#probes");
  btn.disabled = true;
  btn.textContent = "识别中…";
  box.innerHTML = "";
  const done = [];
  try {
    for (const id of ids) {
      try {
        const r = await api("/api/probe", { method: "POST", body: { album_id: id } });
        done.push(r);
        box.appendChild(probeCard(r));
      } catch (e) {
        box.appendChild(probeError(id, e.message));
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

$("#btnProbe").onclick = probeAlbums;
$("#albumInput").addEventListener("keydown", (e) => {
  if (e.key === "Enter") probeAlbums();
});

/* ---------------- 运行控制 ---------------- */
$("#btnStart").onclick = async () => {
  try {
    const limit = parseInt($("#runLimit").value, 10) || null;
    const r = await api("/api/run", { method: "POST", body: { limit } });
    toast(r.message || "已开始");
    setTimeout(refresh, 600);
  } catch (e) { toast(e.message, "err"); }
};
$("#btnPause").onclick = async () => {
  try {
    const r = await api("/api/pause", { method: "POST" });
    toast(r.message || "已暂停");
    setTimeout(refresh, 600);
  } catch (e) { toast(e.message, "err"); }
};
$("#btnStop").onclick = async () => {
  try {
    const r = await api("/api/stop", { method: "POST" });
    toast(r.message || "正在停止");
    setTimeout(refresh, 800);
  } catch (e) { toast(e.message, "err"); }
};

/* ---------------- 设置 ---------------- */
/* 模板在配置里存成一行（方便逐行改 config.toml），界面上摊开给人看。
   两个方向都要能转：存进配置前压成一行，读出来时缩进 2 格。 */
const prettyJson = (raw) => {
  try { return JSON.stringify(JSON.parse(raw), null, 2); } catch (_) { return raw || ""; }
};
const compactJson = (raw) => {
  try { return JSON.stringify(JSON.parse(raw)); } catch (_) { return (raw || "").trim(); }
};

/* 用户给的那套 payload：换成别的服务照这个形状改字段就行 */
const NOTIFY_SAMPLE = {
  channel: "32941977",
  secret: "换成你的密钥",
  type: "text",
  sender_id: "qian_dao",
  sender_name: "签到",
  sender_avatar: "https://lsky.iamplus.cn//i/2026/10/26/6adf4a7b9d362.png",
  title: "{t}",
  level: "{level}",
  content: "{log}",
};

async function loadSettings() {
  try {
    const s = await api("/api/settings");
    $("#f-quality").value = s.quality.prefer;
    $("#f-level").value = s.quality.level;
    $("#f-per-hour").value = s.rate.per_hour;
    $("#f-sync").value = s.rate.sync_minutes;
    $("#f-gap-min").value = s.rate.gap_min;
    $("#f-gap-max").value = s.rate.gap_max;
    $("#f-cool-min").value = s.risk.cooldown_min;
    $("#f-cool-max").value = s.risk.cooldown_max;
    $("#f-streak").value = s.risk.max_streak;
    $("#f-library").value = s.paths.library_dir || "";
    $("#f-staging").value = s.paths.staging_dir || "";
    $("#f-data").value = s.paths.data_dir || "";
    $("#f-autostart").checked = !!s.web.auto_start;
    $("#f-idle").value = s.web.idle_seconds;
    $("#f-host").value = s.web.host || "127.0.0.1";
    $("#f-port").value = s.web.port;
    $("#f-token").value = "";
    $("#f-token").placeholder = s.web.has_token ? s.web.token_masked : "留空则不校验";
    $("#tokenState").textContent = s.web.has_token ? "已设置口令（留空表示不改）" : "当前无口令";
    $("#f-cookie").value = "";
    $("#f-cookie").placeholder = s.cookie.has_cookie
      ? "已保存：" + s.cookie.masked + "（留空表示不改）"
      : "粘贴 Cookie 整串（VIP 集需要）";
    $("#cookieState").textContent = s.cookie.has_cookie ? "已配置" : "未配置，VIP 集可能拿不到地址";

    const n = s.notify || {};
    $("#f-notify-on").checked = !!n.enabled;
    $("#f-notify-url").value = n.url || "";
    $("#f-notify-timeout").value = n.timeout ?? 8;
    $("#f-notify-body").value = prettyJson(n.body);
    $("#f-on-done").checked = n.on_done !== false;
    $("#f-on-failed").checked = n.on_failed !== false;
    $("#f-on-risk").checked = n.on_risk !== false;
    $("#f-on-paused").checked = !!n.on_paused;
    $("#f-on-start").checked = !!n.on_start;

    $("#cfgPath").textContent = s.config_path || "config.toml";
  } catch (e) { toast(e.message, "err"); }
}

$("#btnSave").onclick = async () => {
  // 页面还没把配置填进表单时点保存，空 input 会被后端 clamp 成下限
  // （每小时的 1 集、间隔 0 秒）—— 宁可拒绝，也不要悄悄写坏配置。
  if (!$("#f-per-hour").value || !$("#f-quality").value) {
    return toast("设置还没加载完，稍等一下再点保存", "err");
  }
  const body = {
    quality: { prefer: $("#f-quality").value, level: +$("#f-level").value },
    rate: {
      per_hour: +$("#f-per-hour").value,
      sync_minutes: +$("#f-sync").value,
      gap_min: +$("#f-gap-min").value,
      gap_max: +$("#f-gap-max").value,
    },
    risk: {
      cooldown_min: +$("#f-cool-min").value,
      cooldown_max: +$("#f-cool-max").value,
      max_streak: +$("#f-streak").value,
    },
    paths: {
      library_dir: $("#f-library").value.trim(),
      staging_dir: $("#f-staging").value.trim(),
    },
    web: {
      // 空值回落到「仅本机」：后端也做同样的兜底，两边一致才不会存出空 host
      host: $("#f-host").value.trim() || "127.0.0.1",
      port: +$("#f-port").value,
      auto_start: $("#f-autostart").checked,
      idle_seconds: +$("#f-idle").value,
    },
    notify: {
      enabled: $("#f-notify-on").checked,
      url: $("#f-notify-url").value.trim(),
      timeout: +$("#f-notify-timeout").value,
      body: compactJson($("#f-notify-body").value),
      on_done: $("#f-on-done").checked,
      on_failed: $("#f-on-failed").checked,
      on_risk: $("#f-on-risk").checked,
      on_paused: $("#f-on-paused").checked,
      on_start: $("#f-on-start").checked,
    },
  };
  const token = $("#f-token").value.trim();
  if (token) body.web.token = token;
  const cookie = $("#f-cookie").value.trim();
  if (cookie) body.cookie = { value: cookie };

  const btn = $("#btnSave");
  btn.disabled = true;
  try {
    const r = await api("/api/settings", { method: "PUT", body });
    toast(r.message || "已保存", "ok");
    $("#saveHint").textContent = r.restart_needed ? "端口/监听地址已变，重启服务后生效" : "已保存";
    $("#f-cookie").value = "";
    $("#f-token").value = "";
    store.settingsDirty = false;
    await loadSettings();
    refresh();
  } catch (e) {
    toast(e.message, "err");
  } finally {
    btn.disabled = false;
  }
};

/* ---------------- 消息推送 ---------------- */
$("#btnNotifySample").onclick = () => {
  $("#f-notify-body").value = prettyJson(JSON.stringify(NOTIFY_SAMPLE));
  $("#notifyTestHint").textContent = "已填入示例，记得把 secret 换成自己的";
};

$("#btnNotifyTest").onclick = async () => {
  const btn = $("#btnNotifyTest");
  const hint = $("#notifyTestHint");
  btn.disabled = true;
  hint.textContent = "发送中…（最多等超时那么久）";
  try {
    const r = await api("/api/notify/test", {
      method: "POST",
      body: {
        url: $("#f-notify-url").value.trim(),
        body: compactJson($("#f-notify-body").value),
        timeout: +$("#f-notify-timeout").value,
      },
    });
    if (r.ok) {
      hint.textContent = "✓ 已发出：" + (r.detail || "HTTP 2xx").slice(0, 60);
      toast("测试消息已发出，去看看手机", "ok");
    } else {
      hint.textContent = "✗ " + (r.message || "发送失败");
      toast(r.message || "发送失败", "err");
    }
  } catch (e) {
    hint.textContent = "✗ " + e.message;
    toast(e.message, "err");
  } finally {
    btn.disabled = false;
  }
};

/* ---------------- 日志 ---------------- */
function appendLogs(lines) {
  const box = $("#logbox");
  const hint = box.querySelector(".logempty");
  if (hint) hint.remove();
  for (const line of lines) {
    // 两次轮询可能带着同一个 since 并发回来，重复的行按序号丢掉
    if (line.seq <= store.logsSince) continue;
    const d = el("div");
    const ts = new Date(line.ts * 1000).toLocaleTimeString("zh-CN", { hour12: false });
    d.appendChild(el("span", "ts", ts));
    d.appendChild(document.createTextNode(line.text));
    // 只认明确标记：摘要行里「失败 0 集」不该被当成错误标红；
    // [warn] 是提醒不是错误，用琥珀色，别和真报错混一起。
    if (/\[error\]|Traceback/.test(line.text)) d.classList.add("err");
    else if (/\[warn\]|\[stop\]|\[pause\]|风控，冷却|推送失败/.test(line.text)) d.classList.add("stop");
    else if (/^本轮|^完成 /.test(line.text)) d.classList.add("ok");
    box.appendChild(d);
    store.logsSince = line.seq;
  }
  while (box.childNodes.length > 800) box.removeChild(box.firstChild);
  if ($("#autoScroll").checked) box.scrollTop = box.scrollHeight;
}

async function pullLogs() {
  // 日志跟着主轮询走：切到日志页时强制取一次（rev 没变也要日志）
  await refresh({ force: true });
}

$("#btnClearLog").onclick = async () => {
  const box = $("#logbox");
  box.innerHTML = '<div class="logempty">已清屏。新的日志会继续追加。</div>';
  // 只清 DOM 不动游标的话，下一次 pullLogs 还带着旧 since，服务器缓存里
  // 那 600 条会原样再发一遍，两秒后屏幕上又「复活」了。这里用「当前已看到
  // 的最大 seq」再问一次：回来的只可能是清屏之后产生的新日志，直接追加
  // 进空盒子，一条不丢也不会复活旧内容。
  try {
    const r = await api(`/api/logs?since=${store.logsSince}`);
    store.logsSince = Math.max(store.logsSince, r.last ?? 0);
    if (r.lines && r.lines.length) appendLogs(r.lines);
  } catch (_) { /* 推不动就维持原游标，下次再看 */ }
};

/* ---------------- 设置页分区导航 ---------------- */
/* 设置项一多就是一条长滚动。左栏列分区、点一下跳过去、滚动时高亮当前块，
   比把十几张卡顺着堆下来好找得多。窄屏上左栏变成顶部横滑的胶囊条。 */
(function initSetNav() {
  const items = [...document.querySelectorAll(".set-nav-item")];
  const blocks = items.map((b) => document.getElementById("set-" + b.dataset.set));
  const mark = (btn) => items.forEach((i) => i.classList.toggle("on", i === btn));

  items.forEach((btn, i) => {
    btn.onclick = () => {
      mark(btn);
      history.replaceState(null, "", "#set-" + btn.dataset.set);
      blocks[i].scrollIntoView({ behavior: "smooth", block: "start" });
    };
  });

  mark(items[0]);
  if (!("IntersectionObserver" in window)) return;   // 老浏览器只保留点击跳转
  const ratio = new Map();
  const io = new IntersectionObserver((entries) => {
    for (const e of entries) ratio.set(e.target, e.intersectionRatio);
    let best = blocks[0], bestRatio = -1;
    for (const b of blocks) {
      const r = ratio.get(b) || 0;
      if (r > bestRatio) { bestRatio = r; best = b; }
    }
    mark(items[blocks.indexOf(best)]);
  }, { rootMargin: "-88px 0px -52% 0px", threshold: [0, 0.1, 0.35, 0.7, 1] });
  blocks.forEach((b) => io.observe(b));
})();

/* ---------------- Tab 切换 ---------------- */
/* 地址栏认 #jobs / #settings / #logs，也认 #set-notify 这种直接落到某个设置分区 */
function activateTab(hash) {
  hash = hash || "";
  const name = hash.startsWith("set-") ? "settings" : hash;
  const tab = document.querySelector(`.tab[data-tab="${name}"]`);
  if (!tab) return;
  store.tab = name;
  document.querySelectorAll(".tab").forEach((t) =>
    t.setAttribute("aria-selected", String(t === tab)));
  ["jobs", "settings", "logs"].forEach((n) => {
    $("#tab-" + n).hidden = n !== name;
  });
  if (name === "settings") {
    // 切走再切回来会重新拉配置：如果用户刚改了一半没保存，这里就会把
    // 输入覆盖掉、还不给任何提示。有未保存改动就保留现场，只更新提示。
    if (store.settingsDirty) {
      $("#saveHint").textContent = "有未保存的修改";
    } else {
      loadSettings();
    }
    const block = hash.startsWith("set-") && document.getElementById(hash);
    if (block) setTimeout(() => block.scrollIntoView({ block: "start" }), 60);
  }
  if (name === "logs") pullLogs();
}

/* 设置页任何一次输入都算「改为保存」；保存成功后清掉。
   不监听 change：勾选框、下拉也要算。 */
$("#tab-settings").addEventListener("input", () => {
  store.settingsDirty = true;
  $("#saveHint").textContent = "有未保存的修改";
});

document.querySelectorAll(".tab").forEach((tab) => {
  tab.onclick = () => {
    history.replaceState(null, "", "#" + tab.dataset.tab);
    activateTab(tab.dataset.tab);
  };
});

/* ---------------- 启动 ---------------- */
refresh({ force: true });
activateTab((location.hash || "#jobs").slice(1));

/* 后台标签页不该继续打接口：切走的页面每两秒一次请求纯属白烧，
   手机上更是实打实费电。回前台先强制取一次——离开的这段时间里
   队列可能已经跑完几集、状态全变了，靠 rev 还能对上但不如直接要全量。 */
function startPolling() {
  if (store.timer) return;
  store.timer = setInterval(() => refresh(), 2000);
}

function stopPolling() {
  if (!store.timer) return;
  clearInterval(store.timer);
  store.timer = null;
}

document.addEventListener("visibilitychange", () => {
  if (document.hidden) {
    stopPolling();
  } else {
    refresh({ force: true });
    startPolling();
  }
});

if (!document.hidden) startPolling();
