/* still-stream 控制台入口。
   只用原生 DOM + 原生 ES module，不引框架、也不上打包链：整个前端就
   十来个页面元素，「改一行要重新编译」只会变成新的出错点。

   模块分工（都在 ./ui/ 下，浏览器直接按路径取，无构建）：
     core.js      底座：DOM 小工具、全局状态、api()、提示、格式化、主题
     jobs.js      任务页：顶栏统计、队列卡片、识别入队、开始/暂停/停止
     tracks.js    集级抽屉：哪几集失败、单集重试、删断点重下
     settings.js  设置页：表单读写、保存、推送测试、分区导航
     logs.js      日志页：追加、清屏
     board.js     轮询：/api/board + rev 条件请求、前后台切换
   本文件只做装配与 Tab 切换——它 import 别人，别人不 import 它。 */

"use strict";

import { $, store, api } from "./ui/core.js";
import { refresh, startPolling } from "./ui/board.js";
import { initJobs } from "./ui/jobs.js";
import { initSearch } from "./ui/search.js";
import { initTracks } from "./ui/tracks.js";
import { initSettings, loadSettings } from "./ui/settings.js";
import { initLogs } from "./ui/logs.js";

initJobs({ refresh });
initSearch();
initTracks({ refresh });
initSettings({ refresh });
initLogs();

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
  if (name === "logs") refresh({ force: true });
}

const tabList = [...document.querySelectorAll(".tab")];
const selectTab = (tab) => {
  history.replaceState(null, "", "#" + tab.dataset.tab);
  activateTab(tab.dataset.tab);
};
tabList.forEach((tab) => {
  tab.onclick = () => selectTab(tab);
  // role=tablist 的标准键盘操作：左右方向键切页，Home / End 跳首尾
  tab.addEventListener("keydown", (ev) => {
    const i = tabList.indexOf(tab);
    let to = -1;
    if (ev.key === "ArrowRight" || ev.key === "ArrowDown") to = (i + 1) % tabList.length;
    else if (ev.key === "ArrowLeft" || ev.key === "ArrowUp") to = (i - 1 + tabList.length) % tabList.length;
    else if (ev.key === "Home") to = 0;
    else if (ev.key === "End") to = tabList.length - 1;
    if (to < 0) return;
    ev.preventDefault();
    tabList[to].focus();
    selectTab(tabList[to]);
  });
});

/* ---------------- 启动 ---------------- */
refresh({ force: true });
activateTab((location.hash || "#jobs").slice(1));
if (!document.hidden) startPolling();

// 页面内跳设置分区（任务页「去更新 Cookie」/「调整目录设置」走 location.hash）
window.addEventListener("hashchange", () => {
  activateTab((location.hash || "#jobs").slice(1));
});

/* ---------------- 新版本提醒 ---------------- */
/* 启动后问一次：有新版本才在侧栏版本号旁亮一个小徽章，点开打开发布页。
   离线、被墙、接口报错都安静——这只是提醒，不该打扰下载。 */
(async function checkUpdate() {
  try {
    const r = await api("/api/update");
    const badge = $("#verBadge");
    if (!badge || !r || !r.has_update || !r.latest) return;
    badge.hidden = false;
    badge.textContent = `新版本 v${r.latest}`;
    badge.title = `当前 v${r.current}，最新 v${r.latest}`
      + (r.notes ? `\n${String(r.notes).slice(0, 300)}` : "")
      + (r.url ? "\n点击打开发布页" : "");
    badge.onclick = () => {
      if (r.url) window.open(r.url, "_blank", "noopener");
    };
  } catch (_) { /* 静默 */ }
})();

/* ---------------- PWA：离线壳 ---------------- */
/* Service Worker 只在安全上下文可用（https 或本机）；NAS 上纯 http 局域网
   访问时浏览器不允许注册，这里直接跳过，不影响任何功能。 */
if ("serviceWorker" in navigator
    && (location.protocol === "https:" || location.hostname === "localhost"
        || location.hostname === "127.0.0.1")) {
  window.addEventListener("load", () => {
    navigator.serviceWorker.register("/sw.js").catch(() => {});
  });
}
