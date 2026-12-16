/* 搜索专辑：在「新增专辑」面板里按书名 / 作者搜，结果卡片直接复用识别卡
   （probeCard），可以单本或全部加入队列。后端接口不在公开文档里，失败时
   如实显示原因（不是假装「没搜到」）。 */

"use strict";

import { $, el, api, toast } from "./core.js";
import { probeCard, probeError, addOne } from "./jobs.js";

let busy = false;

async function runSearch() {
  const input = $("#searchKw");
  const kw = (input && input.value || "").trim();
  if (!kw) return toast("输入书名或作者关键词再搜索", "err");
  if (busy) return;
  busy = true;
  const btn = $("#btnSearch");
  const label = btn ? btn.textContent : "";
  if (btn) { btn.disabled = true; btn.textContent = "搜索中…"; }
  const box = $("#searchResults");
  box.innerHTML = "";
  try {
    const r = await api("/api/search?kw=" + encodeURIComponent(kw));
    const results = r.results || [];
    if (!results.length) {
      box.appendChild(el("div", "card probe err",
        `没有搜到「${kw}」相关的专辑。换个关键词试试（书名 / 作者 / 主播）。`));
      return;
    }
    for (const item of results) box.appendChild(probeCard(item));
    const todo = results.filter((x) => !x.in_queue);
    if (todo.length > 1) {
      const foot = el("div", "probe-foot");
      const all = el("button", "btn sm", `全部加入（${todo.length}）`);
      all.onclick = async () => {
        all.disabled = true;
        all.textContent = "加入中…";
        let ok = 0;
        for (const item of todo) if (await addOne(item)) ok += 1;
        all.textContent = `已加入 ${ok} 个`;
      };
      foot.appendChild(all);
      box.appendChild(foot);
    }
  } catch (e) {
    box.appendChild(probeError("搜索 " + kw, e.message));
    toast(e.message, "err");
  } finally {
    busy = false;
    if (btn) { btn.disabled = false; btn.textContent = label; }
  }
}

export function initSearch() {
  const btn = $("#btnSearch");
  if (btn) btn.onclick = runSearch;
  const input = $("#searchKw");
  if (input) input.addEventListener("keydown", (ev) => {
    if (ev.key === "Enter") {
      ev.preventDefault();
      runSearch();
    }
  });
}
