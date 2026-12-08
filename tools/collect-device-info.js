/* 在浏览器控制台采集一份真实的 device_info（数盟 du_web_sdk 设备指纹）。
 *
 * 用法：
 *   1. 用日常 Chrome 打开 https://www.ximalaya.com/ （任意页面都行，首页最省事）
 *   2. F12 → Console，粘贴本文件全部内容，回车
 *   3. 浏览器会下载 device-info.json，同时把摘要打在控制台
 *
 * 注意：
 *   - 采集只在本地发生，不上传任何地方；文件里是你的浏览器环境信息，别外传。
 *   - 用哪个浏览器采，就用哪个浏览器日常听；不用隐身窗口，别开无痕。
 *   - 页面刚打开时 SDK 还没采完，脚本会自己等（最多 25 秒）。
 */
(async () => {
  const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
  const deadline = Date.now() + 25000;
  let sdk = null;
  let collector = null;

  while (Date.now() < deadline) {
    sdk = window.du_web_sdk;
    collector = sdk && (sdk._deviceInfoCollector
      || (sdk._checkextensions && sdk._checkextensions._deviceInfoCollector));
    // 关键字段齐了才算采完（ew1/HW5/GJ2 是设备身份三件套）
    if (collector && collector.ew1 && collector.HW5 && collector.GJ2) break;
    await sleep(400);
  }

  if (!collector) {
    console.error(
      "[采集失败] 页面上没有 window.du_web_sdk。\n" +
      "  - 确认地址是 www.ximalaya.com（不是 m.ximalaya.com）\n" +
      "  - 刷新页面后重试；仍不行就换一个专辑页（/album/xxx）再试");
    if (sdk) console.log("du_web_sdk 的键：", Object.keys(sdk).slice(0, 40));
    return null;
  }

  // 只留数据：collector 上还挂着一堆采集方法，stringify 会自然丢掉函数
  const data = JSON.parse(JSON.stringify(collector));

  const need = ["HW5", "GJ2", "ew1", "HK3", "fc9", "adi", "acd"];
  const missing = need.filter((k) => !data[k]);
  const ua = (data.ew1 && data.ew1.yV2) || "";
  const flags = {
    自动化: data._checkAutodriver,
    模拟器: data.checkSimulation,
    私密模式: data.detectPrivateMode,
  };

  console.log(
    `%c[采集成功] ${Object.keys(data).length} 个字段`,
    "color:#0a0;font-weight:700",
    { HW5: data.HW5, GJ2: data.GJ2, UA: ua, ...flags });
  if (missing.length) {
    console.warn("[注意] 缺字段：", missing, "——换页面刷新重试，或换个浏览器");
  }
  if (/Headless/i.test(ua)) {
    console.error("[注意] UA 里带 Headless，这是无头浏览器，别用这个");
  }

  try {
    const blob = new Blob([JSON.stringify(data, null, 2)], { type: "application/json" });
    const a = document.createElement("a");
    a.href = URL.createObjectURL(blob);
    a.download = "device-info.json";
    document.body.appendChild(a);
    a.click();
    a.remove();
    setTimeout(() => URL.revokeObjectURL(a.href), 4000);
    console.log("已下载 device-info.json，放进容器的 /config/data/ 下即可。");
  } catch (e) {
    console.warn("自动下载被拦了，复制下面这段自己存成 device-info.json：");
    console.log(JSON.stringify(data));
  }
  return data;
})();
