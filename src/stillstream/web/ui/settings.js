/* 设置页：表单读写、保存、消息推送测试与模板、配置导入导出、Cookie 校验、
   左侧分区导航。保存成功要顺手刷新一次任务页（音质/节奏变了，ETA 和配额
   跟着变），所以同样靠注入的 `reload()`，不 import 轮询模块。 */

"use strict";

import { $, el, store, api, toast, downloadText, mountModal } from "./core.js";

let reload = () => {};
let defaults = null;              // 后端给的出厂值（/api/settings 的 defaults）
let restartBase = { host: "", port: "" };
let settingsLoaded = false;       // 表单是否已完成过一次有效填充
let loadPromise = null;           // 正在进行的读取请求：保存时先等它
let loadError = "";

/* 必填项留空时落盘的默认值，和后端 view.DEFAULT_SETTINGS / config.Config 对齐。
   优先使用 /api/settings 返回的 defaults；这里只兜底接口缺字段的情况。 */
const FALLBACK_DEFAULTS = {
  quality: { prefer: "high", level: 3 },
  rate: { per_hour: 300, sync_minutes: 60, gap_min: 9, gap_max: 16 },
  risk: { cooldown_min: 60, cooldown_max: 75, max_streak: 3, trip_cooldown_min: 240 },
  paths: { min_free_gb: 2 },
  net: { api_timeout: 0, timeout: 30 },
  web: { host: "127.0.0.1", port: 8765, auto_start: true, idle_seconds: 300 },
  notify: {
    timeout: 8,
    body: '{"title": "{t}", "content": "{log}", "level": "{level}"}',
  },
};

/* 出厂的某一段：接口给了就用接口的，缺字段再用内置兜底。默认值接口偶尔
   少一段时，恢复默认也不能整块抛错。 */
function defaultSection(name) {
  return { ...(FALLBACK_DEFAULTS[name] || {}), ...((defaults && defaults[name]) || {}) };
}

/* 配置读取失败时的统一口径：等不到数据就明说是读取失败，别说成「还没加载」。 */
function loadFailedMessage() {
  return "设置读取失败：" + (loadError || "请刷新页面后重试");
}

/* 必填数值项：留空按默认值回填，填了就必须落在区间里。 */
const NUM_FIELDS = [
  { sel: "#f-level", section: "quality", key: "level", def: 3, min: 0, max: 3, label: "付费集档位", int: true },
  { sel: "#f-per-hour", section: "rate", key: "per_hour", def: 300, min: 1, max: 1500, label: "每小时最多下载", int: true },
  { sel: "#f-sync", section: "rate", key: "sync_minutes", def: 60, min: 0, max: 1440, label: "章节列表刷新间隔", int: true },
  { sel: "#f-gap-min", section: "rate", key: "gap_min", def: 9, min: 0, max: 300, label: "曲间间隔下限" },
  { sel: "#f-gap-max", section: "rate", key: "gap_max", def: 16, min: 0, max: 600, label: "曲间间隔上限" },
  { sel: "#f-cool-min", section: "risk", key: "cooldown_min", def: 60, min: 1, max: 600, label: "风控冷却下限" },
  { sel: "#f-cool-max", section: "risk", key: "cooldown_max", def: 75, min: 1, max: 600, label: "风控冷却上限" },
  { sel: "#f-streak", section: "risk", key: "max_streak", def: 3, min: 1, max: 20, label: "连续命中次数", int: true },
  { sel: "#f-trip", section: "risk", key: "trip_cooldown_min", def: 240, min: 30, max: 1440, label: "熔断后暂停时间", int: true },
  { sel: "#f-min-free", section: "paths", key: "min_free_gb", def: 2, min: 0, max: 1000, label: "剩余空间下限" },
  { sel: "#f-api-timeout", section: "net", key: "api_timeout", def: 0, min: 0, max: 120, label: "取地址接口超时" },
  { sel: "#f-net-timeout", section: "net", key: "timeout", def: 30, min: 5, max: 300, label: "音频流超时" },
  { sel: "#f-idle", section: "web", key: "idle_seconds", def: 300, min: 30, max: 86400, label: "检查间隔", int: true },
  { sel: "#f-port", section: "web", key: "port", def: 8765, min: 1024, max: 65535, label: "端口", int: true },
  { sel: "#f-notify-timeout", section: "notify", key: "timeout", def: 8, min: 1, max: 30, label: "推送超时" },
];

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

function fieldDefault(section, key, fallback) {
  const raw = defaults && defaults[section] ? defaults[section][key] : undefined;
  return raw === undefined || raw === null || raw === "" ? fallback : raw;
}

/* 读必填数值项：留空时按默认值回填输入框，避免空串被 + 成 0 后又被后端
   clamp 成下限（每小时 1 集、间隔 0 秒），也不会再误报「设置还没加载完」。 */
function readNum(field) {
  const input = $(field.sel);
  if (!input) return NaN;
  const raw = input.value.trim();
  if (raw === "") {
    const dv = fieldDefault(field.section, field.key, field.def);
    input.value = dv;
    return Number(dv);
  }
  return Number(raw);
}

async function loadSettingsInner() {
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
    // 只有明确 known === true 才报数字；缺字段时不能按 0 显示成「盘空了」
    $("#diskState").textContent = d.known !== true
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
    settingsLoaded = true;
    loadError = "";
    return true;
  } catch (e) {
    loadError = (e && e.message) || "读取设置失败";
    toast(loadError, "err");
    return false;
  }
}

export function loadSettings() {
  if (loadPromise) return loadPromise;
  loadPromise = loadSettingsInner().finally(() => { loadPromise = null; });
  return loadPromise;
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

function clearInvalid() {
  document.querySelectorAll('#tab-settings [aria-invalid="true"]')
    .forEach((node) => node.removeAttribute("aria-invalid"));
}

function markInvalid(sel) {
  const target = $(sel);
  if (!target) return;
  target.setAttribute("aria-invalid", "true");
  target.focus();
  if (typeof target.select === "function") {
    try { target.select(); } catch (_) { /* 某些 input 类型不支持 select */ }
  }
}

function fieldErrors() {
  clearInvalid();
  const errs = [];
  const bad = [];
  const add = (msg, sel) => { errs.push(msg); bad.push(sel); };

  // 数值必填项：留空由 readNum 回填默认值；填了但越界才报错
  const num = {};
  for (const f of NUM_FIELDS) {
    const v = readNum(f);
    num[f.sel] = v;
    if (!Number.isFinite(v) || v < f.min || v > f.max
        || (f.int && !Number.isInteger(v))) {
      add(f.int
        ? `${f.label}应为 ${f.min}–${f.max} 的整数`
        : `${f.label}应在 ${f.min}–${f.max} 之间`, f.sel);
    }
  }
  if (num["#f-gap-min"] > num["#f-gap-max"]) {
    add("曲间间隔下限不能大于上限", "#f-gap-min");
  }
  if (num["#f-cool-min"] > num["#f-cool-max"]) {
    add("风控冷却下限不能大于上限", "#f-cool-min");
  }
  if (!windowOk($("#f-window").value)) {
    add("下载时段格式应为 HH:MM-HH:MM，例如 23:00-07:00（留空 = 全天）", "#f-window");
  }
  const nurl = $("#f-notify-url").value.trim();
  if ($("#f-notify-on").checked && !/^https?:\/\/\S+/i.test(nurl)) {
    add("启用推送时，推送地址必填且要以 http:// 或 https:// 开头", "#f-notify-url");
  }
  // 下拉 / 主机 / 消息模板同样是必填：留空时按默认值回填
  const qualityEl = $("#f-quality");
  if (!qualityEl.value) {
    qualityEl.value = String(fieldDefault("quality", "prefer", FALLBACK_DEFAULTS.quality.prefer));
  }
  const hostEl = $("#f-host");
  if (!hostEl.value.trim()) {
    hostEl.value = String(fieldDefault("web", "host", FALLBACK_DEFAULTS.web.host));
  }
  const bodyEl = $("#f-notify-body");
  const rawBody = bodyEl.value.trim();
  if (!rawBody) {
    bodyEl.value = prettyJson(String(fieldDefault(
      "notify", "body", FALLBACK_DEFAULTS.notify.body)));
  } else if (rawBody.startsWith("{") || rawBody.startsWith("[")) {
    try { JSON.parse(rawBody); } catch (_) {
      add("消息模板不是合法 JSON", "#f-notify-body");
    }
  }
  if (bad.length) {
    bad.slice(0, 3).forEach((sel) => {
      const node = $(sel);
      if (node) node.setAttribute("aria-invalid", "true");
    });
    markInvalid(bad[0]);
  }
  return errs;
}

async function saveSettings() {
  // 正在读取时先等它完成；确实读取失败才提示，而不是把空字段误报成
  // 「设置还没加载完」。留空的必填项在 fieldErrors 里回填默认值。
  if (loadPromise) await loadPromise;
  if (!settingsLoaded) {
    return toast(loadFailedMessage(), "err");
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
  const q = defaultSection("quality");
  const r = defaultSection("rate");
  const k = defaultSection("risk");
  const p = defaultSection("paths");
  const net = defaultSection("net");
  const w = defaultSection("web");
  const n = defaultSection("notify");
  const sch = (defaults && defaults.schedule) || {};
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
  $("#f-autostart").checked = !!w.auto_start;
  $("#f-idle").value = w.idle_seconds ?? 300;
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
async function resetDefaults() {
  // 刚切到设置页就点「恢复默认值」时配置可能还在路上：等这次读取落定，
  // 别把「还在加载」误报成默认值缺失；读取确实失败才报失败。
  if (loadPromise) await loadPromise;
  if (!settingsLoaded) return toast(loadFailedMessage(), "err");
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
  // 刚切到设置页就点「发送测试」：表单空着不代表没配过地址，先等读取落定，
  // 免得上后端拿空表单撞出「先填推送地址再测试」的假错误。
  const urlEl = $("#f-notify-url");
  if (loadPromise && !urlEl.value.trim()) await loadPromise;
  if (!settingsLoaded && !urlEl.value.trim()) {
    const msg = loadFailedMessage();
    hint.textContent = "✗ " + msg;
    return toast(msg, "err");
  }
  // 超时留空同样按默认值回填，避免 +"" = 0 被后端夹成 1 秒。
  const timeoutField = NUM_FIELDS.find((f) => f.sel === "#f-notify-timeout");
  const timeout = timeoutField ? readNum(timeoutField) : 8;
  btn.disabled = true;
  hint.textContent = "发送中…（最多等超时那么久）";
  try {
    const r = await api("/api/notify/test", {
      method: "POST",
      body: {
        url: urlEl.value.trim(),
        body: compactJson($("#f-notify-body").value),
        timeout,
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
    if (ev.target && ev.target.removeAttribute) {
      ev.target.removeAttribute("aria-invalid");
    }
    $("#saveHint").textContent = "有未保存的修改";
    const id = ev.target && ev.target.id;
    if (id === "f-window") updateWindowHint();
    if (id === "f-host" || id === "f-port" || id === "f-token") {
      syncRestartTags();
    }
  });
  // 下拉（select）的 change 不会冒成 input 的情况兜一下
  $("#tab-settings").addEventListener("change", (ev) => {
    setDirty(true);
    if (ev.target && ev.target.removeAttribute) {
      ev.target.removeAttribute("aria-invalid");
    }
    syncRestartTags();
  });

  initSetNav();
}
