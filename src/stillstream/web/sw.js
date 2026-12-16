/* 静流控制台 Service Worker：把前端静态壳缓存下来，断网/弱网时页面还能
   打开（数据接口仍然要在线）。/api/* 永远直连，不缓存任何任务数据。

   只在安全上下文（https 或 localhost）注册：NAS 局域网的 http:// 地址
   浏览器本身不允许注册 SW，这属于正常现象，不影响页面功能。 */
const CACHE = "stillstream-shell-v1";
const SHELL = [
  "/",
  "/ui.css",
  "/ui.js",
  "/ui/core.js",
  "/ui/jobs.js",
  "/ui/tracks.js",
  "/ui/settings.js",
  "/ui/logs.js",
  "/ui/board.js",
  "/ui/search.js",
  "/favicon.ico",
  "/icon.svg",
  "/icon-256.png",
  "/manifest.webmanifest",
];

self.addEventListener("install", (event) => {
  event.waitUntil(
    caches.open(CACHE)
      .then((cache) => cache.addAll(SHELL))
      .then(() => self.skipWaiting())
      .catch(() => self.skipWaiting()),
  );
});

self.addEventListener("activate", (event) => {
  event.waitUntil(
    caches.keys()
      .then((keys) => Promise.all(
        keys.filter((k) => k !== CACHE).map((k) => caches.delete(k)),
      ))
      .then(() => self.clients.claim()),
  );
});

self.addEventListener("fetch", (event) => {
  const req = event.request;
  if (req.method !== "GET") return;
  const url = new URL(req.url);
  if (url.origin !== self.location.origin) return;
  if (url.pathname.startsWith("/api/")) return;   // 数据接口永远走网络

  // 网络优先，失败再回退缓存：静态文件改了之后下次加载立刻生效，
  // 不会出现「网页是新的、脚本还是上一版的」。
  event.respondWith(
    fetch(req)
      .then((res) => {
        if (res && res.ok) {
          const copy = res.clone();
          caches.open(CACHE).then((cache) => cache.put(req, copy)).catch(() => {});
        }
        return res;
      })
      .catch(() => caches.match(req).then((hit) => hit || caches.match("/"))),
  );
});
