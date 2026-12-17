/* 日志页：追加、级别筛选、关键词搜索、复制/下载、清屏、自动滚动锁定。

   游标（store.logsSince）是这里最要紧的东西：轮询可能带着同一个 since
   并发回来两次，重复的行靠序号丢掉；清屏则必须把游标推到「已见过的最大
   序号」，否则服务端缓存里那 800 条会在下一次轮询时原样复活。

   自动滚动默认开着；用户往上滚看历史时自动关掉（勾选框同步取消），
   新日志只累计不跳动，底部出现「回到底部」按钮，点一下恢复贴底。 */

"use strict";

import { $, el, store, api, toast, copyText, downloadText } from "./core.js";

const MAX_LINES = 800;     // 再多就没人看了，还会拖慢浏览器的布局

let level = "all";         // all | alert（warn / error / stop）
let keyword = "";
let unseen = 0;            // 自动滚动关闭期间累计的新日志条数

/* 级别判定：只认明确标记——摘要行里「失败 0 集」不该被当成错误标红；
   [warn] 是提醒不是错误，用琥珀色，别和真报错混一起。 */
function classify(text) {
  if (/\[error\]|Traceback/.test(text)) return "err";
  if (/\[warn\]|\[stop\]|\[pause\]|风控，冷却|推送失败/.test(text)) return "stop";
  if (/^本轮|^完成 /.test(text)) return "ok";
  return "";
}

const pad = (n) => String(n).padStart(2, "0");
const clock = (ts) => {
  const d = new Date(ts * 1000);
  return `${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`;
};
const stamp = (ts) => {
  const d = new Date(ts * 1000);
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} `
    + `${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`;
};

function matches(entry) {
  if (level === "alert" && !(entry.level === "err" || entry.level === "stop")) {
    return false;
  }
  const kw = keyword.trim().toLowerCase();
  if (kw && !entry.text.toLowerCase().includes(kw)) return false;
  return true;
}

function paintFilter() {
  const box = $("#logbox");
  if (!box) return;
  let visible = 0;
  let total = 0;
  for (const node of box.children) {
    if (!node._entry) continue;
    total += 1;
    const on = matches(node._entry);
    node.hidden = !on;
    if (on) visible += 1;
  }
  const hint = $("#logCount");
  if (hint) {
    const filtering = level !== "all" || keyword.trim();
    hint.textContent = !total ? ""
      : filtering ? `匹配 ${visible} / 共 ${total} 行` : `共 ${total} 行`;
  }
  syncLevelButtons();
}

function syncLevelButtons() {
  document.querySelectorAll("#logLevel .seg").forEach((b) => {
    const on = b.dataset.level === level;
    b.classList.toggle("on", on);
    b.setAttribute("aria-pressed", String(on));
  });
}

function atBottom(box) {
  return box.scrollHeight - box.scrollTop - box.clientHeight < 24;
}

function paintBottomBtn() {
  const box = $("#logbox");
  const btn = $("#btnLogBottom");
  if (!box || !btn) return;
  // 只要不在底部就给出路，不必等新日志到了才想起还有这个按钮
  const away = !atBottom(box);
  btn.hidden = !away && unseen <= 0;
  if (btn.hidden) return;
  btn.textContent = unseen > 0
    ? `↓ ${unseen} 条新日志 · 回到底部`
    : "↓ 回到底部";
}

export function appendLogs(lines) {
  const box = $("#logbox");
  if (!box) return;
  const hint = box.querySelector(".logempty");
  if (hint) hint.remove();
  const fresh = [];
  for (const line of lines) {
    if (line.seq <= store.logsSince) continue;
    store.logsSince = line.seq;
    const d = el("div");
    const ts = el("span", "ts", clock(line.ts));
    ts.title = stamp(line.ts);
    d.appendChild(ts);
    d.appendChild(document.createTextNode(line.text));
    const lv = classify(line.text);
    if (lv === "err") d.classList.add("err");
    else if (lv === "stop" || lv === "ok") d.classList.add(lv);
    d._entry = { ts: line.ts, text: line.text, level: lv };
    d.hidden = !matches(d._entry);
    box.appendChild(d);
    fresh.push(d);
  }
  while (box.childNodes.length > MAX_LINES) box.removeChild(box.firstChild);

  const auto = $("#autoScroll");
  const follow = !auto || auto.checked;
  if (follow) {
    box.scrollTop = box.scrollHeight;
    unseen = 0;
  } else {
    // 只数当前筛选真正看得见的行：筛「提醒+」时来一串普通日志，
    // 不该在按钮上喊「12 条新日志」结果点过去一条都没有。
    unseen += fresh.filter((node) => !node.hidden).length;
  }
  paintFilter();
  paintBottomBtn();
}

async function clearLogs() {
  const box = $("#logbox");
  box.innerHTML = '<div class="logempty">已清屏。新的日志会继续追加。</div>';
  box.scrollTop = 0;
  unseen = 0;
  paintBottomBtn();
  // 只清 DOM 不动游标的话，下一次轮询还带着旧 since，服务器缓存里那 800
  // 条会原样再发一遍，两秒后屏幕上又「复活」了。这里用「当前已看到的最大
  // seq」再问一次：回来的只可能是清屏之后产生的新日志，直接追加进空盒子，
  // 一条不丢也不会复活旧内容。
  try {
    const r = await api(`/api/logs?since=${store.logsSince}`);
    store.logsSince = Math.max(store.logsSince, r.last ?? 0);
    if (r.lines && r.lines.length) appendLogs(r.lines);
  } catch (_) { /* 推不动就维持原游标，下次再看 */ }
  paintFilter();
  paintBottomBtn();
}

/* 当前筛选后的日志文本（复制 / 下载共用），带完整时间戳便于贴到 issue 里。 */
function filteredText() {
  const box = $("#logbox");
  const out = [];
  for (const node of box.children) {
    if (!node._entry || node.hidden) continue;
    out.push(`[${stamp(node._entry.ts)}] ${node._entry.text}`);
  }
  return out.join("\n");
}

async function copyLogs() {
  const text = filteredText();
  if (!text) return toast("当前没有可复制的日志", "err");
  const ok = await copyText(text);
  toast(ok ? "日志已复制到剪贴板" : "复制失败，请手动选择日志文本", ok ? "ok" : "err");
}

function downloadLogs() {
  const text = filteredText();
  if (!text) return toast("当前没有可下载的日志", "err");
  const now = new Date();
  const name = "stillstream-log-"
    + `${now.getFullYear()}${pad(now.getMonth() + 1)}${pad(now.getDate())}-`
    + `${pad(now.getHours())}${pad(now.getMinutes())}${pad(now.getSeconds())}.txt`;
  downloadText(name, text + "\n");
  toast("日志已开始下载");
}

export function initLogs() {
  $("#btnClearLog").onclick = clearLogs;
  const box = $("#logbox");
  const auto = $("#autoScroll");
  const bottomBtn = $("#btnLogBottom");

  document.querySelectorAll("#logLevel .seg").forEach((b) => {
    b.onclick = () => {
      level = b.dataset.level === "alert" ? "alert" : "all";
      unseen = 0;
      paintFilter();
      paintBottomBtn();
    };
  });

  const search = $("#logSearch");
  if (search) {
    let timer = 0;
    search.addEventListener("input", () => {
      clearTimeout(timer);
      timer = setTimeout(() => {
        keyword = search.value || "";
        unseen = 0;
        paintFilter();
        paintBottomBtn();
      }, 120);
    });
  }

  // 用户往上滚看历史：自动滚动关掉，新日志先攒着不乱跳；滚回底部再恢复
  box.addEventListener("scroll", () => {
    if (atBottom(box)) {
      if (auto) auto.checked = true;
      unseen = 0;
    } else if (auto && auto.checked) {
      auto.checked = false;
    }
    paintBottomBtn();
  }, { passive: true });

  if (auto) auto.onchange = () => {
    if (auto.checked) {
      box.scrollTop = box.scrollHeight;
      unseen = 0;
    }
    paintBottomBtn();
  };

  if (bottomBtn) bottomBtn.onclick = () => {
    if (auto) auto.checked = true;
    box.scrollTop = box.scrollHeight;
    unseen = 0;
    paintBottomBtn();
  };

  const copyBtn = $("#btnCopyLog");
  if (copyBtn) copyBtn.onclick = copyLogs;
  const dlBtn = $("#btnDownloadLog");
  if (dlBtn) dlBtn.onclick = downloadLogs;

  paintFilter();
  paintBottomBtn();
}
