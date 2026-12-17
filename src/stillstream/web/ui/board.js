/* 轮询：一个接口拿全。
   原先两秒打两次（/api/state + /api/jobs），各自读一遍配置、开一个 SQLite
   连接、把同一份 jobs() 算两遍；日志页还要再来一次。现在并成 /api/board，
   并带上 rev —— 数据没变时服务端只回一个空壳，前端连 DOM 都不用碰。 */

"use strict";

import { api, store, setStatus } from "./core.js";
import { renderState, renderJobs } from "./jobs.js";
import { appendLogs } from "./logs.js";

export async function refresh({ force = false } = {}) {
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
    if (e.message === "unauthorized") {
      // 口令不对再轮询也是 401：停掉轮询，把常驻状态改成「需要访问口令」，
      // 等用户带 ?token= 重新打开页面。
      stopPolling();
      setStatus("risk", "需要访问口令");
      return;
    }
    // 只有 fetch 自己 reject 才是真断连；服务端回了 500 / 业务错误时连接
    // 明明是通的，报「连接断开」会让人白查网络和容器。
    const offline = e instanceof TypeError
      || /Failed to fetch|NetworkError|Load failed|fetch failed/i.test(e.message || "");
    if (offline) {
      setStatus("", "连接断开");
    } else {
      setStatus("risk", "服务异常", e.message || "");
    }
  }
}

export function startPolling() {
  if (store.timer || store.authBlocked) return;
  store.timer = setInterval(() => refresh(), 2000);
}

export function stopPolling() {
  if (!store.timer) return;
  clearInterval(store.timer);
  store.timer = null;
}

/* 后台标签页不该继续打接口：切走的页面每两秒一次请求纯属白烧，
   手机上更是实打实费电。回前台先强制取一次——离开的这段时间里
   队列可能已经跑完几集、状态全变了，靠 rev 还能对上但不如直接要全量。 */
document.addEventListener("visibilitychange", () => {
  if (document.hidden) {
    stopPolling();
  } else {
    refresh({ force: true });
    startPolling();
  }
});
