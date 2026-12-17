/* 设置页：表单读写、保存、消息推送测试与模板、配置导入导出、Cookie 校验、
   左侧分区导航。保存成功要顺手刷新一次任务页（音质/节奏变了，ETA 和配额
   跟着变），所以同样靠注入的 `reload()`，不 import 轮询模块。 */

"use strict";

import { $, el, store, api, toast, downloadText, mountModal } from "./core.js";

let reload = () => {};
let defaults = null;              // 后端给的出厂值（/api/settings 的 defaults）
let restartBase = { host: "", port: "" };

/* 模板在配置里存成一行（方便逐行改 config.toml），界面上摊开给人看。
   两个方向都要能转：存进配置前压成一行，读出来时缩进 2 格。 */
const prettyJson = (raw) => {
  try { return JSON.stringify(JSON.parse(raw), null, 2); } catch (_) { return raw || ""; }
};
const compactJson = (raw) => {
  try { return JSON.stringify(JSON.parse(raw)); } catch (_) { return (raw || "").trim(); }
};

/* 用户给的那套 payload：换成别的服务照这个形状改字段就行 */
const NOTIFY_SAMPLE = {
  channel: "32941977",
  secret: "换成你的密钥",
  type: "text",
  sender_id: "qian_dao",
  sender_name: "签到",
  sender_avatar: "https://lsky.iamplus.cn//i/2026/10/26/6adf4a7b9d362.png",
  title: "{t}",
  level: "{level}",
  content: "{log}",
};

/* 常见推送服务的地址形状与消息体。选完记得把占位 key / hook 换成自己的。 */
const NOTIFY_PRESETS = {
  bark: {
    url: "https://api.day.app/你的BarkKey",
    body: { title: "{t}", body: "{log}", group: "静流" },
    hint: "Bark：把地址里的「你的BarkKey」换成 App 里显示的 key；iOS 锁屏也能收到",
  },
  ntfy: {
    url: "https://ntfy.sh/你的主题名",
    body: { title: "{t}", message: "{log}", tags: ["books"], priority: 3 },
    hint: "ntfy：把地址末尾换成自己订阅的主题名（建议用别人猜不到的长名字）",
  },
  wecom: {
    url: "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=你的key",
    body: { msgtype: "text", text: { content: "{t}\n{log}" } },
    hint: "企业微信群机器人：群设置 → 群机器人 → 添加，复制 Webhook 地址替换 key",
  },
  feishu: {
    url: "https://open.feishu.cn/open-apis/bot/v2/hook/你的hook",
    body: { msg_type: "text", content: { text: "{t}\n{log}" } },
    hint: "飞书群机器人：群设置 → 群机器人 → 添加自定义机器人，复制 Webhook 地址",
  },
  generic: {
    url: "",
    body: { title: "{t}", content: "{log}", level: "{level}" },
    hint: "通用 JSON：任何接受 POST JSON 的地址都行，按对方文档改字段名",
  },
};

function paintCookieVerify(v) {
  const hint = $("#cookieVerifyState");
  if (!hint) return;
  if (!v) {
    hint.textContent = "";
    hint.className = "hint";
    return;
  }
  hint.textContent = (v.valid === false ? "✗ " : "✓ ") + (v.message || "");
  hint.className = "hint " + (v.valid === false ? "bad" : "good");
}

function updateWindowHint() {
  const input = $("#f-window");
  const hint = $("#windowHint");
  if (!input || !hint) return;
  const raw = input.value.trim();
  hint.textContent = raw
    ? `只在 ${raw} 内下载；窗口外线程待命，任务页会显示下次继续时间`
    : "留空 = 全天可下载；跨零点写 23:00-07:00 这样即可";
}

/* 下载时段格式校验：和后端 schedule.parse_window 保持同一口径。 */
const WINDOW_RE = /^(\d{1,2})[:：](\d{2})\s*[-–—~～至]\s*(\d{1,2})[:：](\d{2})$/;
function windowOk(raw) {
  const s = String(raw || "").trim();
  if (!s) return true;
  const m = WINDOW_RE.exec(s);
  if (!m) return false;
  const [h1, m1, h2, m2] = m.slice(1).map(Number);
  if (h1 > 23 || h2 > 23 || m1 > 59 || m2 > 59) return false;
  return !(h1 === h2 && m1 === m2);
}

export async function loadSettings() {
  try {
    const s = await api("/api/settings");
    defaults = s.defaults || null;
    $("#f-quality").value = s.quality.prefer;
    $("#f-level").value = s.quality.level;
    $("#f-per-hour").value = s.rate.per_hour;
    $("#f-sync").value = s.rate.sync_minutes;
    $("#f-gap-min").value = s.rate.gap_min;
    $("#f-gap-max").value = s.rate.gap_max;
    $("#f-cool-min").value = s.risk.cooldown_min;
    $("#f-cool-max").value = s.risk.cooldown_max;
    $("#f-streak").value = s.risk.max_streak;
    $("#f-trip").value = s.risk.trip_cooldown_min ?? 240;
    $("#f-library").value = s.paths.library_dir || "";
    $("#f-staging").value = s.paths.staging_dir || "";
    $("#f-data").value = s.paths.data_dir || "";
    $("#f-min-free").value = s.paths.min_free_gb ?? 2;
    /* 余量直接显示出来：只写「至少留 2 GB」而不给现在剩多少，用户没法判断
       该不该调。测不出时说「测不出」，别显示 0——0 会让人以为盘已经空了。 */
    const d = s.paths.disk || {};
    $("#diskState").textContent = d.known === false
      ? "暂时量不出工作目录所在分区（路径可能还没建）"
      : `工作目录所在分区现在剩 ${(d.free_gb ?? 0).toFixed(1)} GB / ${(d.total_gb ?? 0).toFixed(1)} GB（已用 ${d.used_pct ?? 0}%）；低于下限就停手，不扣任何一集的次数`;
    $("#f-autostart").checked = !!s.web.auto_start;
    $("#f-idle").value = s.web.idle_seconds;
    const sch = s.schedule || {};
    $("#f-window").value = sch.window || "";
    updateWindowHint();
    $("#f-host").value = s.web.host || "127.0.0.1";
    $("#f-port").value = s.web.port;
    $("#f-token").value = "";
    $("#f-token").placeholder = s.web.has_token ? s.web.token_masked : "留空则不校验";
    $("#tokenState").textContent = s.web.has_token ? "已设置口令（留空表示不改）" : "当前无口令";
    $("#f-cookie").value = "";
    $("#f-cookie").placeholder = s.cookie.has_cookie
      ? "已保存：" + s.cookie.masked + "（留空表示不改）"
      : "粘贴 Cookie 整串（VIP 集需要）";
    $("#cookieState").textContent = s.cookie.has_cookie ? "已配置" : "未配置，VIP 集可能拿不到地址";
    paintCookieVerify(s.cookie.verify || null);
    // 一键读本机客户端库只对跑在 Windows 本机的控制台有意义：容器/NAS 上
    // 没有那个文件，按钮藏掉；「导入 PC 客户端数据库…」走上传，始终显示。
    const localCookieBtn = $("#btnCookieFromClient");
    if (localCookieBtn) {
      localCookieBtn.hidden = !(s.client_cookie && s.client_cookie.available);
    }

    /* 两档超时：表单里存的是显式值（取地址 0 = 自动）。生效值另给一行，
       否则填 0 的人看不出到底在等几秒。 */
    const net = s.net || {};
    $("#f-api-timeout").value = net.api_timeout ?? 0;
    $("#f-net-timeout").value = net.timeout ?? 30;
    $("#apiTimeoutState").textContent = net.api_timeout
      ? `接口最多等 ${net.api_timeout} 秒`
      : `自动：现在是 ${net.api_timeout_effective ?? 12} 秒 = min(音频流 ${net.timeout ?? 30} 秒, ${net.api_timeout_auto ?? 12})`;

    const n = s.notify || {};
    $("#f-notify-on").checked = !!n.enabled;
    $("#f-notify-url").value = n.url || "";
    $("#f-notify-timeout").value = n.timeout ?? 8;
    $("#f-notify-body").value = prettyJson(n.body);
    $("#f-on-done").checked = n.on_done !== false;
    $("#f-on-failed").checked = n.on_failed !== false;
    $("#f-on-risk").checked = n.on_risk !== false;
    $("#f-on-paused").checked = !!n.on_paused;
    $("#f-on-start").checked = !!n.on_start;
    const presetSel = $("#f-notify-preset");
    if (presetSel) presetSel.value = "";

    // 概览条：当前生效的那几个值。只用已经拿到的数据，不再多打一次接口。
    const QUALITY_LABEL = {
      high: "高 · M4A_128 优先", standard: "标准", low: "省流量",
    };
    $("#sumQuality").textContent =
      QUALITY_LABEL[s.quality.prefer] || s.quality.prefer || "–";
    $("#sumCap").textContent = `${s.rate.per_hour} 集/小时`;
    $("#sumGap").textContent = (s.rate.gap_min || s.rate.gap_max)
      ? `${s.rate.gap_min}–${s.rate.gap_max} 秒`
      : "不额外等";
    const floor = s.paths.min_free_gb ?? 2;
    $("#sumFloor").textContent = floor ? `${floor} GB` : "不检查";

    restartBase = { host: $("#f-host").value, port: String($("#f-port").value) };
    syncRestartTags();
    setDirty(false);

    $("#cfgPath").textContent = s.config_path || "config.toml";
  } catch (e) { toast(e.message, "err"); }
}

/* 「有未保存的修改」原来只写在保存条的一行小字里：视线在表单里的时候
   根本注意不到，一刷新就白改了。整条变个色才看得见。 */
function setDirty(on) {
  store.settingsDirty = !!on;
  const bar = document.querySelector(".save-bar");
  if (bar) bar.classList.toggle("dirty", !!on);
}

/* 监听地址 / 端口 / 口令改动后必须重启服务才生效：在字段标题旁亮个小标签，
   免得改完点了保存以为已经换端口了。 */
function syncRestartTags() {
  const hostTag = $("#restartHost");
  if (hostTag) {
    hostTag.hidden = ($("#f-host").value.trim() || "127.0.0.1") === restartBase.host;
  }
  const portTag = $("#restartPort");
  if (portTag) {
    portTag.hidden = String($("#f-port").value).trim() === restartBase.port;
  }
  const tokenTag = $("#restartToken");
  if (tokenTag) tokenTag.hidden = !$("#f-token").value.trim();
}

function fieldErrors() {
  const errs = [];
  const num = (sel) => Number($(sel).value);
  const port = num("#f-port");
  if (!Number.isInteger(port) || port < 1024 || port > 65535) {
    errs.push("端口应在 1024–65535 之间");
  }
  if (num("#f-gap-min") > num("#f-gap-max")) {
    errs.push("曲间间隔下限不能大于上限");
  }
  if (num("#f-cool-min") > num("#f-cool-max")) {
    errs.push("风控冷却下限不能大于上限");
  }
  if (!windowOk($("#f-window").value)) {
    errs.push("下载时段格式应为 HH:MM-HH:MM，例如 23:00-07:00（留空 = 全天）");
  }
  const nurl = $("#f-notify-url").value.trim();
  if ($("#f-notify-on").checked && !/^https?:\/\/\S+/i.test(nurl)) {
    errs.push("启用推送时，推送地址要以 http:// 或 https:// 开头");
  }
  return errs;
}

async function saveSettings() {
  // 页面还没把配置填进表单时点保存，空 input 会被后端 clamp 成下限
  // （每小时的 1 集、间隔 0 秒）—— 宁可拒绝，也不要悄悄写坏配置。
  if (!$("#f-per-hour").value || !$("#f-quality").value) {
    return toast("设置还没加载完，稍等一下再点保存", "err");
  }
  const errs = fieldErrors();
  if (errs.length) return toast(errs[0], "err");
  const body = {
    quality: { prefer: $("#f-quality").value, level: +$("#f-level").value },
    rate: {
      per_hour: +$("#f-per-hour").value,
      sync_minutes: +$("#f-sync").value,
      gap_min: +$("#f-gap-min").value,
      gap_max: +$("#f-gap-max").value,
    },
    risk: {
      cooldown_min: +$("#f-cool-min").value,
      cooldown_max: +$("#f-cool-max").value,
      max_streak: +$("#f-streak").value,
      trip_cooldown_min: +$("#f-trip").value,
    },
    paths: {
      library_dir: $("#f-library").value.trim(),
      staging_dir: $("#f-staging").value.trim(),
      // 空值 = 用默认 2 GB；填 0 才是「关掉这道闸」，所以不能用 || 兜底
      min_free_gb: $("#f-min-free").value.trim() === ""
        ? 2 : +$("#f-min-free").value,
    },
    net: {
      // 空值当作「自动」再交给后端 clamp；取地址 0 = 自动 = min(音频流, 12)
      api_timeout: $("#f-api-timeout").value.trim() === ""
        ? 0 : +$("#f-api-timeout").value,
      timeout: $("#f-net-timeout").value.trim() === ""
        ? 30 : +$("#f-net-timeout").value,
    },
    web: {
      // 空值回落到「仅本机」：后端也做同样的兜底，两边一致才不会存出空 host
      host: $("#f-host").value.trim() || "127.0.0.1",
      port: +$("#f-port").value,
      auto_start: $("#f-autostart").checked,
      idle_seconds: +$("#f-idle").value,
    },
    notify: {
      enabled: $("#f-notify-on").checked,
      url: $("#f-notify-url").value.trim(),
      timeout: +$("#f-notify-timeout").value,
      body: compactJson($("#f-notify-body").value),
      on_done: $("#f-on-done").checked,
      on_failed: $("#f-on-failed").checked,
      on_risk: $("#f-on-risk").checked,
      on_paused: $("#f-on-paused").checked,
      on_start: $("#f-on-start").checked,
    },
    schedule: {
      window: $("#f-window").value.trim(),
    },
  };
  const token = $("#f-token").value.trim();
  if (token) body.web.token = token;
  const cookie = $("#f-cookie").value.trim();
  if (cookie) body.cookie = { value: cookie };

  const btn = $("#btnSave");
  btn.disabled = true;
  try {
    const r = await api("/api/settings", { method: "PUT", body });
    toast(r.message || "已保存", "ok");
    $("#saveHint").textContent = r.restart_needed ? "端口/监听地址已变，重启服务后生效" : "已保存";
    $("#f-cookie").value = "";
    $("#f-token").value = "";
    setDirty(false);
    await loadSettings();
    // 改了每小时上限 / 曲间间隔，首页的 ETA 与集速要立刻重算；不能靠
    // 默认的 rev 条件请求，刚保存时指纹可能还没来得及反映新配置。
    reload({ force: true });
  } catch (e) {
    toast(e.message, "err");
  } finally {
    btn.disabled = false;
  }
}

/* 把出厂值填进表单——只做填表，不写盘。确认框在 resetDefaults() 里，
   这样取消时表单一动不动。目录（媒体库 / 工作目录）和后端绑定的
   目录路径不出厂默认，保持原样。 */
function fillDefaultValues() {
  const q = defaults.quality || {};
  const r = defaults.rate || {};
  const k = defaults.risk || {};
  const p = defaults.paths || {};
  const net = defaults.net || {};
  const w = defaults.web || {};
  const n = defaults.notify || {};
  const sch = defaults.schedule || {};
  $("#f-quality").value = q.prefer || "high";
  $("#f-level").value = q.level ?? 3;
  $("#f-per-hour").value = r.per_hour ?? 300;
  $("#f-sync").value = r.sync_minutes ?? 60;
  $("#f-gap-min").value = r.gap_min ?? 9;
  $("#f-gap-max").value = r.gap_max ?? 16;
  $("#f-cool-min").value = k.cooldown_min ?? 60;
  $("#f-cool-max").value = k.cooldown_max ?? 75;
  $("#f-streak").value = k.max_streak ?? 3;
  $("#f-trip").value = k.trip_cooldown_min ?? 240;
  $("#f-min-free").value = p.min_free_gb ?? 2;
  $("#f-api-timeout").value = net.api_timeout ?? 0;
  $("#f-net-timeout").value = net.timeout ?? 30;
  if ("auto_start" in w) $("#f-autostart").checked = !!w.auto_start;
  if ("idle_seconds" in w) $("#f-idle").value = w.idle_seconds;
  $("#f-window").value = sch.window || "";
  updateWindowHint();
  $("#f-notify-on").checked = !!n.enabled;
  $("#f-notify-url").value = n.url || "";
  $("#f-notify-timeout").value = n.timeout ?? 8;
  $("#f-notify-body").value = prettyJson(n.body);
  $("#f-on-done").checked = n.on_done !== false;
  $("#f-on-failed").checked = n.on_failed !== false;
  $("#f-on-risk").checked = n.on_risk !== false;
  $("#f-on-paused").checked = !!n.on_paused;
  $("#f-on-start").checked = !!n.on_start;
  syncRestartTags();
  setDirty(true);
}

/* 恢复默认值：出厂值会覆盖端口/口令等正在用的配置，误点代价大，
   所以先弹一次确认；确认后才填表并立即走保存逻辑写盘，不留给
   「填了没存」的中间态。取消则连表单都不碰。 */
function resetDefaults() {
  if (!defaults) return toast("默认值还没加载出来", "err");
  const mask = el("div", "mask");
  const modal = el("div", "card modal");
  modal.appendChild(el("h3", "", "恢复默认配置"));
  modal.appendChild(el("p", "",
    "将把当前设置覆盖为出厂默认值并立即保存。媒体库目录、工作目录、监听地址、端口和访问口令不在重置范围内，保持原样。"));
  modal.appendChild(el("p", "", "此操作会影响限速、风控、推送与下载时段等全部可调项。"));

  const foot = el("div", "foot");
  const cancel = el("button", "btn", "取消");
  cancel.onclick = () => mask.remove();
  const ok = el("button", "btn danger", "确认恢复并保存");
  ok.onclick = async () => {
    mask.remove();
    fillDefaultValues();
    await saveSettings();
  };
  foot.append(cancel, ok);
  modal.appendChild(foot);
  mask.appendChild(modal);
  mask.onclick = (ev) => { if (ev.target === mask) mask.remove(); };
  mountModal(mask, modal, "恢复默认配置");
}

async function exportConfig() {
  try {
    const r = await api("/api/settings/export");
    const stamp = new Date().toISOString().slice(0, 19).replace(/[:T]/g, "-");
    downloadText(`stillstream-config-${stamp}.json`,
      JSON.stringify(r, null, 2), "application/json");
    toast("配置已导出（不含 Cookie 与访问口令）", "ok");
  } catch (e) { toast(e.message, "err"); }
}

async function importConfig(file) {
  let data;
  try {
    data = JSON.parse(await file.text());
  } catch (_) {
    return toast("导入失败：文件不是合法的 JSON", "err");
  }
  try {
    const r = await api("/api/settings/import", { method: "POST", body: data });
    toast(r.message || "已导入配置", "ok");
    await loadSettings();
    reload({ force: true });
  } catch (e) { toast(e.message, "err"); }
}

async function testNotify() {
  const btn = $("#btnNotifyTest");
  const hint = $("#notifyTestHint");
  btn.disabled = true;
  hint.textContent = "发送中…（最多等超时那么久）";
  try {
    const r = await api("/api/notify/test", {
      method: "POST",
      body: {
        url: $("#f-notify-url").value.trim(),
        body: compactJson($("#f-notify-body").value),
        timeout: +$("#f-notify-timeout").value,
      },
    });
    if (r.ok) {
      hint.textContent = "✓ 已发出：" + (r.detail || "HTTP 2xx").slice(0, 60);
      // 测试用表单当前值，真实事件用已保存配置。测试成功不等于事件会推送，
      // 后端把两边的差异算成 warning，这里把它显示出来，别让人白等。
      if (r.warning) {
        hint.textContent += " · " + r.warning;
        toast(r.warning, "err");
      } else {
        toast("测试消息已发出，去看看手机", "ok");
      }
    } else {
      hint.textContent = "✗ " + (r.message || "发送失败");
      toast(r.message || "发送失败", "err");
    }
  } catch (e) {
    hint.textContent = "✗ " + e.message;
    toast(e.message, "err");
  } finally {
    btn.disabled = false;
  }
}

async function verifyCookie() {
  const btn = $("#btnCookieVerify");
  const hint = $("#cookieVerifyState");
  if (btn) btn.disabled = true;
  if (hint) {
    hint.textContent = "校验中…（会请求一次账号接口）";
    hint.className = "hint";
  }
  try {
    const r = await api("/api/cookie/verify", { method: "POST", body: {} });
    paintCookieVerify(r);
    toast(r.message || "校验完成", r.valid === false ? "err" : "ok");
    if (r.valid) reload({ force: true });
  } catch (e) {
    if (hint) {
      hint.textContent = "✗ " + e.message;
      hint.className = "hint bad";
    }
    toast(e.message, "err");
  } finally {
    if (btn) btn.disabled = false;
  }
}

/* 在光标处插入占位符：直接 append 到末尾的话，想改 JSON 中间那处还得
   自己剪切粘贴。没有焦点时插到末尾。 */
function insertAtCursor(ta, text) {
  const start = ta.selectionStart ?? ta.value.length;
  const end = ta.selectionEnd ?? start;
  ta.value = ta.value.slice(0, start) + text + ta.value.slice(end);
  const pos = start + text.length;
  ta.focus();
  try { ta.setSelectionRange(pos, pos); } catch (_) { /* 忽略 */ }
  ta.dispatchEvent(new Event("input", { bubbles: true }));
}

/* 设置项一多就是一条长滚动。左栏列分区、点一下跳过去、滚动时高亮当前块，
   比把十几张卡顺着堆下来好找得多。窄屏上左栏变成顶部横滑的胶囊条。 */
function initSetNav() {
  const items = [...document.querySelectorAll(".set-nav-item")];
  const blocks = items.map((b) => document.getElementById("set-" + b.dataset.set));
  const mark = (btn) => items.forEach((i) => i.classList.toggle("on", i === btn));

  items.forEach((btn, i) => {
    btn.onclick = () => {
      mark(btn);
      history.replaceState(null, "", "#set-" + btn.dataset.set);
      blocks[i].scrollIntoView({ behavior: "smooth", block: "start" });
    };
  });

  mark(items[0]);
  if (!("IntersectionObserver" in window)) return;   // 老浏览器只保留点击跳转
  const ratio = new Map();
  const io = new IntersectionObserver((entries) => {
    for (const e of entries) ratio.set(e.target, e.intersectionRatio);
    let best = blocks[0], bestRatio = -1;
    for (const b of blocks) {
      const r = ratio.get(b) || 0;
      if (r > bestRatio) { bestRatio = r; best = b; }
    }
    mark(items[blocks.indexOf(best)]);
  }, { rootMargin: "-88px 0px -52% 0px", threshold: [0, 0.1, 0.35, 0.7, 1] });
  blocks.forEach((b) => io.observe(b));
}

export function initSettings({ refresh }) {
  reload = refresh;
  $("#btnSave").onclick = saveSettings;
  $("#btnNotifySample").onclick = () => {
    $("#f-notify-body").value = prettyJson(JSON.stringify(NOTIFY_SAMPLE));
    $("#notifyTestHint").textContent = "已填入示例，记得把 secret 换成自己的";
  };
  $("#btnNotifyTest").onclick = testNotify;
  // PC 客户端数据库导入（免抓包）：两条路共用一个落点——
  // 1) 本机 Windows 部署：服务端直接读本机客户端库；
  // 2) NAS / 远程部署：浏览器把 PC 上的 xima.db（可带 -wal/-shm）上传给服务端。
  // 服务端解析后直接写配置，只回掩码，不把明文 Cookie 回传浏览器。读到后
  // 不用重新 loadSettings()——那会把用户正在改的其他字段冲掉，只更新
  // Cookie 这一格。
  const cookieHint = $("#cookieClientHint");
  const applyCookieImported = (r, fallback) => {
    const masked = (r.cookie && r.cookie.masked) || "";
    if (cookieHint) cookieHint.textContent = r.message || fallback;
    const field = $("#f-cookie");
    if (field) {
      field.value = "";
      field.placeholder = masked ? `已保存：${masked}（留空表示不改）` : "已导入并保存";
    }
    $("#cookieState").textContent = "已配置";
    paintCookieVerify(null);
    toast(r.message || fallback, "ok");
    reload({ force: true });
  };
  const cookieBtn = $("#btnCookieFromClient");
  if (cookieBtn) {
    cookieBtn.onclick = async () => {
      cookieBtn.disabled = true;
      if (cookieHint) cookieHint.textContent = "读取中…";
      try {
        const r = await api("/api/cookie/from-client", { method: "POST", body: {} });
        applyCookieImported(r, "已从本机 PC 客户端读取并保存 Cookie");
      } catch (e) {
        if (cookieHint) cookieHint.textContent = e.message;
        toast(e.message, "err");
      } finally {
        cookieBtn.disabled = false;
      }
    };
  }
  const uploadBtn = $("#btnCookieUpload");
  const dbFile = $("#f-cookie-db");
  if (uploadBtn && dbFile) {
    const readAsBase64 = (file) => new Promise((resolve, reject) => {
      const fr = new FileReader();
      fr.onload = () => {
        const text = String(fr.result || "");
        const comma = text.indexOf(",");
        resolve(comma >= 0 ? text.slice(comma + 1) : text);
      };
      fr.onerror = () => reject(new Error(`读取 ${file.name} 失败`));
      fr.readAsDataURL(file);
    });
    uploadBtn.onclick = () => { dbFile.value = ""; dbFile.click(); };
    dbFile.onchange = async () => {
      const picked = Array.from(dbFile.files || []);
      if (!picked.length) return;
      uploadBtn.disabled = true;
      if (cookieHint) {
        cookieHint.textContent = picked.length > 1
          ? `读取 ${picked.length} 个文件…` : "读取中…";
      }
      try {
        const files = [];
        for (const f of picked) {
          files.push({ name: f.name, data: await readAsBase64(f) });
        }
        const r = await api("/api/cookie/from-db", { method: "POST", body: { files } });
        applyCookieImported(r, "已从客户端数据库导入并保存 Cookie");
      } catch (e) {
        if (cookieHint) cookieHint.textContent = e.message;
        toast(e.message, "err");
      } finally {
        uploadBtn.disabled = false;
        dbFile.value = "";
      }
    };
  }
  // 校验 Cookie：用已保存的 Cookie 调一次账号接口，确认登录态与 VIP
  const verifyBtn = $("#btnCookieVerify");
  if (verifyBtn) verifyBtn.onclick = verifyCookie;

  // 口令框默认是 password：局域网里有人站在旁边时，口令不该明文摊在屏幕上
  const token = $("#f-token");
  const eye = $("#btnTokenEye");
  if (token && eye) {
    eye.onclick = () => {
      const show = token.type === "password";
      token.type = show ? "text" : "password";
      eye.setAttribute("aria-label", show ? "隐藏口令" : "显示口令");
      eye.title = show ? "隐藏口令" : "显示口令";
    };
  }

  // 消息推送：快速模板 + 占位符快捷插入
  const presetSel = $("#f-notify-preset");
  if (presetSel) {
    presetSel.onchange = () => {
      const p = NOTIFY_PRESETS[presetSel.value];
      if (!p) return;
      if (p.url) $("#f-notify-url").value = p.url;
      $("#f-notify-body").value = prettyJson(JSON.stringify(p.body));
      const hint = $("#notifyPresetHint");
      if (hint) hint.textContent = p.hint;
      setDirty(true);
      $("#saveHint").textContent = "有未保存的修改";
    };
  }
  document.querySelectorAll("#notifyVars .var-chip").forEach((chip) => {
    chip.onclick = () => {
      const ta = $("#f-notify-body");
      if (!ta) return;
      insertAtCursor(ta, chip.dataset.var || chip.textContent.trim());
    };
  });

  // 保存条：恢复默认值 / 导出 / 导入
  const resetBtn = $("#btnResetDefaults");
  if (resetBtn) resetBtn.onclick = resetDefaults;
  const exportBtn = $("#btnExportCfg");
  if (exportBtn) exportBtn.onclick = exportConfig;
  const importBtn = $("#btnImportCfg");
  const cfgFile = $("#f-config-file");
  if (importBtn && cfgFile) {
    importBtn.onclick = () => { cfgFile.value = ""; cfgFile.click(); };
    cfgFile.onchange = async () => {
      const f = (cfgFile.files || [])[0];
      if (!f) return;
      try {
        await importConfig(f);
      } finally {
        cfgFile.value = "";
      }
    };
  }

  /* 设置页任何一次输入都算「改为保存」；保存成功后清掉。
     不监听 change：勾选框、下拉也要算。 */
  $("#tab-settings").addEventListener("input", (ev) => {
    setDirty(true);
    $("#saveHint").textContent = "有未保存的修改";
    const id = ev.target && ev.target.id;
    if (id === "f-window") updateWindowHint();
    if (id === "f-host" || id === "f-port" || id === "f-token") {
      syncRestartTags();
    }
  });
  // 下拉（select）的 change 不会冒成 input 的情况兜一下
  $("#tab-settings").addEventListener("change", () => {
    setDirty(true);
    syncRestartTags();
  });

  initSetNav();
}
