/* 集级详情抽屉：这本书到底哪几集出事了。
   为什么单独一个模块：`jobs.js` 已经管着顶栏统计、四格指标、队列卡片、
   识别入队四件事，再塞一个抽屉就真读不动了。这里只依赖 core 的
   `el()` / `api()` / `mountModal()`，不 import 任务页——它需要刷新卡片
   时走 `initTracks({ refresh })` 注入的回调。

   数据是**快照**：抽屉打开时拉一次，切换口径、点「刷新」、单集操作后各
   拉一次。不跟着两秒轮询重画——列表会一边看一边跳，正想点的那一行被
   换成新节点，点下去落空。 */

"use strict";

import { el, api, toast, mountModal } from "./core.js";

let reload = () => {};

export function initTracks({ refresh }) {
  reload = refresh || reload;
}

const FILTERS = [
  { key: "failed", text: "失败", states: "failed" },
  { key: "pending", text: "待下载", states: "pending" },
  { key: "all", text: "全部", states: "all" },
];

const mb = (n) => (n ? (n / 1048576).toFixed(1) + " MB" : "");

export function openTracks(albumId, title = "") {
  // 同一时刻只留一个抽屉：两个叠着会让 Esc 只关掉上面那个，看着像没反应
  document.querySelectorAll(".drawer-mask").forEach((n) => n.remove());

  let filter = "failed";
  let busy = false;

  const mask = el("div", "mask drawer-mask");
  const drawer = el("aside", "drawer");
  drawer.setAttribute("role", "dialog");
  drawer.setAttribute("aria-modal", "true");

  const head = el("header", "drawer-head");
  const titles = el("div", "drawer-titles");
  const h3 = el("h3", "", title || albumId);
  const sub = el("p", "drawer-sub", "载入中…");
  titles.append(h3, sub);
  const closeBtn = el("button", "btn icon-only drawer-x", "×");
  closeBtn.title = "关闭";
  closeBtn.setAttribute("aria-label", "关闭");
  closeBtn.onclick = () => mask.remove();
  head.append(titles, closeBtn);

  const tabs = el("div", "job-filter drawer-tabs");
  const tabBtns = new Map();
  FILTERS.forEach((f) => {
    const b = el("button", "seg", f.text);
    b.type = "button";
    b.onclick = () => {
      if (filter === f.key) return;
      filter = f.key;
      syncTabs();
      load();
    };
    tabBtns.set(f.key, b);
    tabs.appendChild(b);
  });

  const list = el("div", "drawer-list");
  const foot = el("footer", "drawer-foot");
  const hint = el("span", "drawer-hint", "");
  const refreshBtn = el("button", "btn sm", "刷新");
  refreshBtn.onclick = () => load();
  const doneBtn = el("button", "btn sm", "关闭");
  doneBtn.onclick = () => mask.remove();
  foot.append(hint, el("span", "spacer"), refreshBtn, doneBtn);

  drawer.append(head, tabs, list, foot);
  mask.appendChild(drawer);
  mask.onclick = (ev) => { if (ev.target === mask) mask.remove(); };

  function syncTabs() {
    tabBtns.forEach((b, key) => {
      const on = key === filter;
      b.classList.toggle("on", on);
      b.setAttribute("aria-selected", String(on));
    });
  }

  function paint(data) {
    const counts = data.counts || {};
    const total = Object.values(counts).reduce((a, b) => a + b, 0);
    const failed = counts.failed || 0;
    const pending = counts.pending || 0;
    sub.textContent = [
      `${counts.done || 0} / ${total} 集已下载`,
      failed ? `${failed} 集失败` : "",
      pending ? `${pending} 集待下载` : "",
    ].filter(Boolean).join(" · ");

    tabBtns.get("failed").textContent = failed ? `失败 ${failed}` : "失败";
    tabBtns.get("pending").textContent = pending ? `待下载 ${pending}` : "待下载";
    tabBtns.get("all").textContent = total ? `全部 ${total}` : "全部";

    list.innerHTML = "";
    const rows = data.tracks || [];
    if (!rows.length) {
      list.appendChild(el("div", "drawer-empty",
        filter === "failed" ? "没有失败的集" : "这个口径下一集都没有"));
      hint.textContent = "";
      return;
    }

    const frag = document.createDocumentFragment();
    rows.forEach((t) => frag.appendChild(trackRow(t)));
    list.appendChild(frag);

    // 200 条一页：失败集通常个位数，只有「全部」才可能截断
    hint.textContent = data.matched > rows.length
      ? `共 ${data.matched} 集，这里列出前 ${rows.length} 集`
      : `共 ${rows.length} 集`;
  }

  function trackRow(t) {
    const row = el("div", "trow");
    if (t.exhausted) row.classList.add("bad");

    const idx = el("span", "trow-idx", String(t.idx));
    const main = el("div", "trow-main");
    const line = el("div", "trow-title", t.title || "（无标题）");
    const note = el("div", "trow-note");
    // 备注里最要紧的是「为什么」：断流带字节数、鉴权被拒、风控、累计失败
    if (t.note) {
      note.textContent = t.note;
      note.title = t.note;
    } else if (t.state === "done") {
      note.textContent = [t.qtype, mb(t.file_size)].filter(Boolean).join(" · ");
    }
    main.append(line, note);

    const meta = el("div", "trow-meta");
    const label = el("span", "chip " + t.state, t.label);
    meta.appendChild(label);
    // 「3/3」比「已放弃」更有信息量：用户能看出再来一次就会到上限
    if (t.state === "failed") {
      const tries = el("span", "trow-tries", `${t.tries}/${t.max_tries}`);
      if (t.exhausted) {
        tries.title = "已撞满重试上限，下一轮会直接跳过——点「重试」清零";
      }
      meta.appendChild(tries);
    }

    const acts = el("div", "trow-act");
    if (t.state !== "done" && t.state !== "forbidden") {
      const retry = el("button", "btn sm", "重试");
      retry.title = "清掉这一集的重试次数，放回待下载";
      retry.onclick = () => act(t, false);
      const reset = el("button", "btn sm danger", "删断点重下");
      // 对端不认 Range 时，留着那个 .part 每轮只能换回同一个前缀：
      // 删掉它反而是唯一能让这集下完的办法
      reset.title = "删掉这一集残留的 .part，从 0 开始重新下载";
      reset.onclick = () => act(t, true);
      acts.append(retry, reset);
    }

    row.append(idx, main, meta, acts);
    return row;
  }

  async function act(t, clearPart) {
    if (busy) return;
    busy = true;
    try {
      const r = await api(
        `/api/tracks/${encodeURIComponent(t.track_id)}/retry`,
        { method: "POST", body: { clear_part: !!clearPart } });
      toast(r.message || "已提交");
      load();
      reload({ force: true });     // 卡片上的「N 集失败」跟着变
    } catch (e) {
      toast(e.message, "err");
    } finally {
      busy = false;
    }
  }

  async function load() {
    list.classList.add("loading");
    if (!list.children.length) list.appendChild(el("div", "drawer-empty", "载入中…"));
    try {
      const data = await api(
        `/api/jobs/${encodeURIComponent(albumId)}/tracks?state=${filter}`);
      paint(data);
    } catch (e) {
      list.innerHTML = "";
      list.appendChild(el("div", "drawer-empty err", e.message));
      hint.textContent = "";
    } finally {
      list.classList.remove("loading");
    }
  }

  syncTabs();
  mountModal(mask, drawer, (title || albumId) + " 的集");
  load();
}
