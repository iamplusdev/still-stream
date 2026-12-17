/* 共享底座：DOM 小工具、全局状态、接口调用、提示、格式化、主题。
   这里不放任何页面区块的逻辑——任务、设置、日志各自在自己的模块里，
   它们只 import 本文件，互相之间不直接引用。 */

"use strict";

export const $ = (sel) => document.querySelector(sel);

export const el = (tag, cls, text) => {
  const n = document.createElement(tag);
  if (cls) n.className = cls;
  if (text !== undefined) n.textContent = text;
  return n;
};

/* 统一的图标按钮：图标走 innerHTML（el 的第三参是 textContent，之前把
   SVG 源码当文字显示就是栽在这里），顺手补齐 title / aria-label / 不参与拖拽。
   调用方只需要传图标、类名、说明和点击处理。 */
export const iconButton = (icon, cls, title, onclick) => {
  const b = el("button", "btn sm" + (cls ? " " + cls : ""));
  b.type = "button";
  b.innerHTML = icon;
  if (title) {
    b.title = title;
    b.setAttribute("aria-label", title);
  }
  b.draggable = false;          // 别让点按钮变成拖卡片
  if (onclick) b.onclick = onclick;
  return b;
};

export const store = {
  token: "",
  state: null,
  jobs: [],
  logsSince: 0,
  rev: null,
  tab: "jobs",
  timer: null,
  settingsDirty: false,
  // 正在拖的那张任务卡。轮询回来时看到它非空就跳过重排——否则拖到一半
  // 的卡片会被服务端的新顺序抽走，手一松就落到别处。
  dragging: null,
  // 401 后停轮询，只提示一次；否则每 2 秒弹一条 4 秒才消失的错误 toast。
  authBlocked: false,
  nowCover: "",
  nowCoverFailed: new Set(),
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

export async function api(path, { method = "GET", body = null } = {}) {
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
    if (!store.authBlocked) {
      store.authBlocked = true;
      toast("需要访问口令：请在地址后加 ?token=你的口令", "err");
    }
    const err = new Error("unauthorized");
    err.status = 401;
    throw err;
  }
  store.authBlocked = false;
  // 非 2xx 一律抛：409/502 这类响应可能只带 message 没有 error，以前会被
  // 当成成功返回，调用方 `toast(r.message)` 看起来像操作成功了。
  if (!res.ok) {
    throw new Error((data && (data.error || data.message)) || "HTTP " + res.status);
  }
  return data || {};
}

export function toast(message, kind = "") {
  const box = $("#toast");
  const t = el("div", "toast " + kind, message);
  box.appendChild(t);
  setTimeout(() => {
    t.style.opacity = "0";
    t.style.transition = "opacity .25s";
    setTimeout(() => t.remove(), 260);
  }, kind === "err" ? 4200 : 2400);
}

export function setStatus(kind, text, title = "") {
  const pill = $("#status");
  pill.className = "status" + (kind ? " " + kind : "");
  $("#statusText").textContent = text;
  pill.title = title;
}

export const fmtHours = (h) => {
  if (h === null || h === undefined) return "–";
  if (h < 1) return Math.max(1, Math.round(h * 60)) + " 分钟";
  if (h < 24) return (Math.round(h * 10) / 10) + " 小时";
  return (Math.round(h / 2.4) / 10) + " 天";
};

/* 完成时间只报「月-日 时:分」：任务卡上没人关心年份，写全了反而挤。
   秒级时间戳（store 里存的 time.time()）不是毫秒，别忘乘 1000。 */
export const fmtWhen = (ts) => {
  const d = new Date((ts || 0) * 1000);
  if (!ts || isNaN(d.getTime())) return "–";
  const p = (n) => String(n).padStart(2, "0");
  return `${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}`;
};

/* 只报时刻（HH:MM）：下载时段 / 冷却倒计时这类「今天几点几分继续」。 */
export const fmtClock = (ts) => {
  const d = new Date((ts || 0) * 1000);
  if (!ts || isNaN(d.getTime())) return "–";
  const p = (n) => String(n).padStart(2, "0");
  return `${p(d.getHours())}:${p(d.getMinutes())}`;
};

/* 体积格式化：字节数换成人看的单位，估不出来（0/空）就返回空串。 */
export const fmtBytes = (n) => {
  const v = Number(n) || 0;
  if (v <= 0) return "";
  const units = ["B", "KB", "MB", "GB", "TB"];
  let i = 0;
  let x = v;
  while (x >= 1024 && i < units.length - 1) { x /= 1024; i += 1; }
  return (i === 0 ? Math.round(x) : (x >= 100 ? x.toFixed(0) : x.toFixed(1))) + " " + units[i];
};

/* 复制到剪贴板：优先异步 Clipboard API，非安全上下文（局域网 http）退回
   隐藏 textarea + execCommand，保证 NAS 上的 http 页面也能复制日志。 */
export async function copyText(text) {
  const value = String(text ?? "");
  try {
    if (navigator.clipboard && window.isSecureContext) {
      await navigator.clipboard.writeText(value);
      return true;
    }
  } catch (_) { /* 落到下面的兜底 */ }
  try {
    const ta = document.createElement("textarea");
    ta.value = value;
    ta.setAttribute("readonly", "");
    ta.style.position = "fixed";
    ta.style.left = "-9999px";
    document.body.appendChild(ta);
    ta.select();
    const ok = document.execCommand("copy");
    ta.remove();
    return ok;
  } catch (_) {
    return false;
  }
}

/* 把文本存成文件（不经过服务器）：日志下载、配置/队列导出都用它。 */
export function downloadText(filename, text, mime = "text/plain;charset=utf-8") {
  const blob = new Blob([text], { type: mime });
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a");
  a.href = url;
  a.download = filename;
  document.body.appendChild(a);
  a.click();
  a.remove();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}

/* 弹窗打开期间锁住背景滚动：手机上弹窗/抽屉打开后手指一滑，底下页面
   跟着滚，关掉弹窗后位置全乱。每次 DOM 变化按现存 .mask 数量同步。 */
export function syncModalLock() {
  const any = !!document.querySelector(".mask");
  document.body.classList.toggle("modal-open", any);
}

/* 弹窗统一从这里挂：加 role/aria、把焦点放到第一个按钮、Esc 关掉。
   几处确认框各写一遍挂载时，这些细节总会漏掉一处。 */
export function mountModal(mask, modal, label) {
  modal.setAttribute("role", "dialog");
  modal.setAttribute("aria-modal", "true");
  modal.setAttribute("aria-label", label);
  const opener = document.activeElement;
  $("#modalRoot").appendChild(mask);
  syncModalLock();
  const first = modal.querySelector("button");
  if (first) first.focus();
  // 弹窗无论怎么关（按钮 / 点遮罩 / Esc / 被二层替换），焦点都要还给打开它
  // 的那个元素；否则键盘用户关掉确认框后会掉回 body 顶部。
  const obs = new MutationObserver(() => {
    if (mask.isConnected) return;
    obs.disconnect();
    syncModalLock();
    if (opener && opener !== document.body && document.contains(opener)
        && typeof opener.focus === "function") {
      opener.focus();
    }
  });
  obs.observe($("#modalRoot"), { childList: true });
}

document.addEventListener("keydown", (ev) => {
  const masks = document.querySelectorAll(".mask");
  if (!masks.length) return;
  const top = masks[masks.length - 1];
  if (ev.key === "Escape") {
    top.remove();                                  // 只关最上面那层
    syncModalLock();
    return;
  }
  if (ev.key !== "Tab") return;                    // 焦点圈在弹窗里，别跑到背景
  const items = [...top.querySelectorAll(
    'button, [href], input, select, textarea, [tabindex]:not([tabindex="-1"])')]
    .filter((n) => !n.disabled && !n.hidden && n.offsetParent !== null);
  if (!items.length) return;
  const first = items[0], last = items[items.length - 1];
  const inside = top.contains(document.activeElement);
  if (!inside) { ev.preventDefault(); first.focus(); return; }
  if (ev.shiftKey && document.activeElement === first) {
    ev.preventDefault(); last.focus();
  } else if (!ev.shiftKey && document.activeElement === last) {
    ev.preventDefault(); first.focus();
  }
});

/* 布局换成「侧栏 + 单一滚动容器」之后，不再需要把顶栏高度写进 CSS 变量：
   侧栏是 flex 子项、不参与滚动，设置页的分区条直接停在它自己的 sticky
   位置上。这里只留一个兜底——真有 .topbar 时仍报高度，供旧样式/外挂用。 */
(function syncTopbarHeight() {
  const bar = document.querySelector(".topbar");
  if (!bar) return;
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
