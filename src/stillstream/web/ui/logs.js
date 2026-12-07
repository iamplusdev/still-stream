/* 日志页：往盒子里追加、清屏。

   游标（store.logsSince）是这里最要紧的东西：轮询可能带着同一个 since
   并发回来两次，重复的行靠序号丢掉；清屏则必须把游标推到「已见过的最大
   序号」，否则服务端缓存里那 600 条会在下一次轮询时原样复活。 */

"use strict";

import { $, el, store, api } from "./core.js";

const MAX_LINES = 800;     // 再多就没人看了，还会拖慢浏览器的布局

export function appendLogs(lines) {
  const box = $("#logbox");
  const hint = box.querySelector(".logempty");
  if (hint) hint.remove();
  for (const line of lines) {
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
  while (box.childNodes.length > MAX_LINES) box.removeChild(box.firstChild);
  if ($("#autoScroll").checked) box.scrollTop = box.scrollHeight;
}

async function clearLogs() {
  const box = $("#logbox");
  box.innerHTML = '<div class="logempty">已清屏。新的日志会继续追加。</div>';
  // 只清 DOM 不动游标的话，下一次轮询还带着旧 since，服务器缓存里那 600
  // 条会原样再发一遍，两秒后屏幕上又「复活」了。这里用「当前已看到的最大
  // seq」再问一次：回来的只可能是清屏之后产生的新日志，直接追加进空盒子，
  // 一条不丢也不会复活旧内容。
  try {
    const r = await api(`/api/logs?since=${store.logsSince}`);
    store.logsSince = Math.max(store.logsSince, r.last ?? 0);
    if (r.lines && r.lines.length) appendLogs(r.lines);
  } catch (_) { /* 推不动就维持原游标，下次再看 */ }
}

export function initLogs() {
  $("#btnClearLog").onclick = clearLogs;
}
