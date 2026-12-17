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
  let loadSeq = 0;             // 快速切筛选时，只认最后一次请求的结果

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
  const retryFailedBtn = el("button", "btn sm", "重试失败集");
  retryFailedBtn.title = "把这本书所有失败的集清零重试次数并放回队列，已完成的集不会重下";
  const reconcileBtn = el("button", "btn sm", "重新对账");
  reconcileBtn.title = "核对磁盘文件与线上章节目录：缺文件的退回待下载，线上新增的集补齐";
  const renumberBtn = el("button", "btn sm", "重排编号");
  renumberBtn.title = "按当前命名规则重排已落地文件的编号与目录（先预演，确认后再执行）";
  const doneBtn = el("button", "btn sm", "关闭");
  doneBtn.onclick = () => mask.remove();
  foot.append(hint, el("span", "spacer"), retryFailedBtn, reconcileBtn,
    renumberBtn, refreshBtn, doneBtn);

  async function jobPost(action, body = {}, btn = null) {
    if (busy) return null;
    busy = true;
    if (btn) btn.disabled = true;
    try {
      return await api(
        `/api/jobs/${encodeURIComponent(albumId)}/${action}`,
        { method: "POST", body });
    } catch (e) {
      toast(e.message, "err");
      return null;
    } finally {
      busy = false;
      if (btn) btn.disabled = false;
    }
  }

  retryFailedBtn.onclick = async () => {
    const r = await jobPost("retry-failed", {}, retryFailedBtn);
    if (!r) return;
    toast(r.message || "已提交", r.requeued ? "ok" : "");
    if (r.requeued) {
      load();
      reload({ force: true });
    }
  };

  reconcileBtn.onclick = async () => {
    const r = await jobPost("reconcile", {}, reconcileBtn);
    if (!r) return;
    toast(r.message || "对账完成", r.warning ? "err" : "ok");
    load();
    reload({ force: true });
  };

  renumberBtn.onclick = async () => {
    const preview = await jobPost("renumber", { dry_run: true }, renumberBtn);
    if (!preview) return;
    if (!preview.moved) {
      toast(preview.message || "已是新命名，无需重排",
        preview.conflicts ? "err" : "ok");
      return;
    }
    const confirmMask = el("div", "mask");
    const modal = el("div", "card modal");
    modal.appendChild(el("h3", "", "重排编号"));
    modal.appendChild(el("p", "", preview.message || ""));
    const dirs = preview.dirs || [];
    if (dirs.length) {
      modal.appendChild(el("p", "", `涉及目录：${dirs.slice(0, 3).join("、")}`
        + (dirs.length > 3 ? ` 等 ${dirs.length} 个` : "")));
    }
    modal.appendChild(el("p", "",
      "会按当前命名规则把已下载的文件改成连续编号（如 001-书名.mp3）。只改文件名，不动音频内容；冲突的文件会跳过。"));
    const mfoot = el("div", "foot");
    const cancel = el("button", "btn", "取消");
    cancel.onclick = () => confirmMask.remove();
    const ok = el("button", "btn primary", "确认执行");
    ok.onclick = async () => {
      ok.disabled = true;
      confirmMask.remove();
      const r = await jobPost("renumber", { dry_run: false }, renumberBtn);
      if (!r) return;
      toast(r.message || "已重排", r.conflicts ? "err" : "ok");
      load();
      reload({ force: true });
    };
    mfoot.append(cancel, ok);
    modal.appendChild(mfoot);
    confirmMask.appendChild(modal);
    confirmMask.onclick = (ev) => { if (ev.target === confirmMask) confirmMask.remove(); };
    mountModal(confirmMask, modal, "重排编号");
  };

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
    const seq = ++loadSeq;
    list.classList.add("loading");
    if (!list.children.length) list.appendChild(el("div", "drawer-empty", "载入中…"));
    try {
      const data = await api(
        `/api/jobs/${encodeURIComponent(albumId)}/tracks?state=${filter}`);
      if (seq !== loadSeq) return;        // 已经切到别的筛选，别拿旧结果覆盖
      paint(data);
    } catch (e) {
      if (seq !== loadSeq) return;
      // 失败时头部不能永远停在「载入中…」
      sub.textContent = "读取失败";
      list.innerHTML = "";
      list.appendChild(el("div", "drawer-empty err", e.message));
      hint.textContent = "";
    } finally {
      if (seq === loadSeq) list.classList.remove("loading");
    }
  }

  syncTabs();
  mountModal(mask, drawer, (title || albumId) + " 的集");
  load();
}
