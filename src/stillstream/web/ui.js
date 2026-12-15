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

import { $, store } from "./ui/core.js";
import { refresh, startPolling } from "./ui/board.js";
import { initJobs } from "./ui/jobs.js";
import { initTracks } from "./ui/tracks.js";
import { initSettings, loadSettings } from "./ui/settings.js";
import { initLogs } from "./ui/logs.js";

initJobs({ refresh });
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
