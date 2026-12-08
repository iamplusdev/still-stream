/* 任务页：顶栏状态 + 四格统计 + 「正在下载」+ 队列卡片 + 新增专辑。
   需要重取数据时调用注入进来的 `reload()`，不直接 import 轮询模块——
   否则就成环形依赖了。 */

"use strict";

import { $, el, store, api, toast, setStatus, fmtHours, fmtWhen,
         mountModal } from "./core.js";

let reload = () => {};

export function renderState(s) {
  store.state = s;
  const w = s.worker || {};
  const q = s.queue || {};
  const quota = w.quota || {};
  // 熔断中：线程还活着，但一个请求都不发，等闸门到期。状态标签要说实话，
  // 否则界面写「运行中」、日志写「停手 4 小时」，用户只会更困惑。
  const tripped = !!quota.tripped;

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
  } else if (tripped) {
    setStatus("risk", "风控停手");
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
  if (tripped) {
    // 剩余时间是秒，fmtHours 吃小时
    hintParts.push(`风控停手，约 ${fmtHours((quota.trip_left_sec || 0) / 3600)}后可重试`);
  }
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

export function renderJobs(list) {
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

/* ---------------- 任务操作 ---------------- */
async function jobAction(id, action) {
  try {
    const r = await api(`/api/jobs/${id}/${action}`, { method: "POST" });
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
    reload({ force: true });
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

/* ---------------- 运行控制 ---------------- */
function bindRunControls() {
  $("#btnStart").onclick = async () => {
    try {
      const limit = parseInt($("#runLimit").value, 10) || null;
      const r = await api("/api/run", { method: "POST", body: { limit } });
      toast(r.message || "已开始");
      setTimeout(() => reload(), 600);
    } catch (e) { toast(e.message, "err"); }
  };
  $("#btnPause").onclick = async () => {
    try {
      const r = await api("/api/pause", { method: "POST" });
      toast(r.message || "已暂停");
      setTimeout(() => reload(), 600);
    } catch (e) { toast(e.message, "err"); }
  };
  $("#btnStop").onclick = async () => {
    try {
      const r = await api("/api/stop", { method: "POST" });
      toast(r.message || "正在停止");
      setTimeout(() => reload(), 800);
    } catch (e) { toast(e.message, "err"); }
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
  bindRunControls();
}
