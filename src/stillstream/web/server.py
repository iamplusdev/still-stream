# -*- coding: utf-8 -*-
"""内置 HTTP 服务：给浏览器提供单页 UI 和 JSON 接口。

用 `ThreadingHTTPServer` 而不是 asyncio：一个下载线程已经够慢，接口 QPS
个位数，多开几个线程处理轮询比维护事件循环简单。

安全上的默认值：
- 只监听 127.0.0.1（Windows 单机自用），要局域网访问必须显式 `--host 0.0.0.0`
- 一旦配了 `[web] token`，所有 `/api/*` 都要带 `X-Stillstream-Token` 头或 `?token=`
"""
from __future__ import annotations

import hmac
import json
import sys
import threading
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from .api import Api
from .worker import Worker

UI_FILE = Path(__file__).with_name("ui.html")
WEB_DIR = Path(__file__).parent
MODULE_DIR = WEB_DIR / "ui"        # 前端 ES module：core / jobs / settings / logs / board

# 静态资源：URL 路径 → (文件名, Content-Type)。
# 入口 ui.js 与 ui.css 在这里写死；`ui/` 下的模块启动时扫一遍——新增一个
# 模块不用回来改这张表，忘了登记的话页面会静默 404、只剩一个空壳。
JS_TYPE = "application/javascript; charset=utf-8"
ASSETS = {
    "/ui.css": ("ui.css", "text/css; charset=utf-8"),
    "/ui.js": ("ui.js", "application/javascript; charset=utf-8"),
    # 标签页图标：由 tools/make-favicon.py 按控制台侧栏 logo 生成（16/32/48/64/256
    # 五个尺寸打进同一个 ICO）。以前这里回 204 空响应，浏览器标签页是默认白纸图标。
    "/favicon.ico": ("favicon.ico", "image/x-icon"),
    # PWA：主屏图标 + manifest + Service Worker（静态壳离线缓存，接口不缓存）
    "/icon.svg": ("icon.svg", "image/svg+xml"),
    "/icon-256.png": ("icon-256.png", "image/png"),
    "/apple-touch-icon.png": ("apple-touch-icon.png", "image/png"),
    "/manifest.webmanifest": ("manifest.webmanifest",
                              "application/manifest+json; charset=utf-8"),
    "/sw.js": ("sw.js", JS_TYPE),
}


def load_assets() -> dict[str, tuple[bytes, str]]:
    """把前端文件和所有模块读进内存（进程级缓存，改完要重启服务）。"""
    out = {path: ((WEB_DIR / name).read_bytes(), ctype)
           for path, (name, ctype) in ASSETS.items()}
    if MODULE_DIR.is_dir():
        for f in sorted(MODULE_DIR.glob("*.js")):
            out[f"/ui/{f.name}"] = (f.read_bytes(), JS_TYPE)
    return out


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    api: Api | None = None
    token: str = ""
    ui_bytes: bytes = b""
    assets: dict[str, tuple[bytes, str]] = {}

    # ---- 基础工具 ----
    def _send(self, status: int, payload, *, content_type: str,
              extra: dict | None = None) -> None:
        if isinstance(payload, (dict, list)):
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        elif isinstance(payload, str):
            body = payload.encode("utf-8")
        else:
            body = payload or b""
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for key, value in (extra or {}).items():
            self.send_header(key, value)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _json(self, status: int, payload) -> None:
        self._send(status, payload, content_type="application/json; charset=utf-8")

    def _body(self, limit: int = 2 * 1024 * 1024) -> dict:
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            self.close_connection = True
            return {}
        if length <= 0:
            return {}
        if length > limit:
            # 不读掉 body 就返回的话，HTTP/1.1 keep-alive 下残留字节会被
            # 下一条请求当成请求行解析。必须排空「客户端声明的全部字节」，
            # 不能只读到 limit：只排一部分就关连接时，接收缓冲区里剩下的
            # 字节会让 Linux 内核发 TCP RST，客户端还在发剩余 body 时就收到
            # Broken pipe（Windows 多半是正常 FIN，所以只在 Linux/WSL 暴露）。
            # 分块丢弃、不占大内存；硬上限防恶意超大 Content-Length 把线程
            # 卡在 read 上，超了就放弃排空直接断开（这种攻击场景接受 RST）。
            drain = min(length, 64 * 1024 * 1024)
            while drain > 0:
                chunk = self.rfile.read(min(drain, 64 * 1024))
                if not chunk:       # 客户端提前断开，读不到声明的字节数
                    break
                drain -= len(chunk)
            self.close_connection = True
            return {}
        raw = self.rfile.read(length)
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return {}
        return data if isinstance(data, dict) else {}

    def _parts(self) -> tuple[str, dict]:
        split = urlsplit(self.path)
        query = {k: v[0] for k, v in parse_qs(split.query).items()}
        return split.path, query

    def _authorized(self, query: dict) -> bool:
        if not self.token:
            return True
        # 旧头名 X-Xmd-Token 继续认：改名之前存进书签/脚本里的调用不该突然 401。
        got = (self.headers.get("X-Stillstream-Token")
               or self.headers.get("X-Xmd-Token")
               or query.get("token") or "")
        # 恒定时间比较：`==` 的耗时随匹配前缀长度变化，理论上可被逐字节
        # 时序侧信道猜出口令。compare_digest 无此问题，开销可忽略。
        return hmac.compare_digest(got, self.token)

    # ---- 路由 ----
    def do_GET(self) -> None:      # noqa: N802 - BaseHTTPRequestHandler 约定
        path, query = self._parts()
        if path in ("/", "/index.html", "/ui"):
            self._send(200, self.ui_bytes, content_type="text/html; charset=utf-8")
            return
        asset = self.assets.get(path)
        if asset is not None:
            body, content_type = asset
            extra = {"Service-Worker-Allowed": "/"} if path == "/sw.js" else None
            self._send(200, body, content_type=content_type, extra=extra)
            return
        if path.startswith("/api/"):
            if not self._authorized(query):
                self._json(401, {"error": "需要访问口令（X-Stillstream-Token）"})
                return
            if path == "/api/health":
                self._json(200, {"ok": True})
                return
            try:
                status, payload = self.api.get(path, query)
            except Exception as e:      # noqa: BLE001 - 读接口也要回 500 而不是断连
                # 之前只有写接口兜异常：库被锁 / 配置写坏时前端只看到
                # 「Failed to fetch」，连原因都没有。详情只记到控制台日志，
                # 不回给客户端——str(e) 可能带 sqlite 错误、绝对路径、配置细节。
                self.api.worker.log(
                    f"[error] {path} 读取失败：{type(e).__name__}: {e}")
                status, payload = 500, {"error": "服务器内部错误，请查看控制台日志"}
            self._json(status, payload)
            return
        self._json(404, {"error": "not found"})

    def do_POST(self) -> None:     # noqa: N802
        path, query = self._parts()
        if not path.startswith("/api/"):
            self._json(404, {"error": "not found"})
            return
        if not self._authorized(query):
            self._json(401, {"error": "需要访问口令（X-Stillstream-Token）"})
            return
        try:
            # 导入 PC 客户端 xima.db 走 JSON + base64，几十 KB 起、上限放到
            # 能装下 8 MB 的库（base64 膨胀约 1.34 倍，留点余量）。
            limit = (24 * 1024 * 1024
                     if path.rstrip("/") == "/api/cookie/from-db"
                     else 2 * 1024 * 1024)
            status, payload = self.api.post(path, query, self._body(limit))
        except Exception as e:      # noqa: BLE001 - 接口异常要回 500 而不是断连
            self.api.worker.log(
                f"[error] {path} 处理失败：{type(e).__name__}: {e}")
            status, payload = 500, {"error": "服务器内部错误，请查看控制台日志"}
        self._json(status, payload)

    def do_DELETE(self) -> None:   # noqa: N802
        path, query = self._parts()
        if not self._authorized(query):
            self._json(401, {"error": "需要访问口令（X-Stillstream-Token）"})
            return
        try:
            status, payload = self.api.delete(path, query)
        except Exception as e:      # noqa: BLE001
            self.api.worker.log(
                f"[error] {path} 处理失败：{type(e).__name__}: {e}")
            status, payload = 500, {"error": "服务器内部错误，请查看控制台日志"}
        self._json(status, payload)

    def do_PUT(self) -> None:      # noqa: N802
        path, query = self._parts()
        if not path.startswith("/api/"):
            self._json(404, {"error": "not found"})
            return
        if not self._authorized(query):
            self._json(401, {"error": "需要访问口令（X-Stillstream-Token）"})
            return
        body = self._body()
        if path.rstrip("/") == "/api/settings":
            try:
                status, payload = self.api.save_settings(body)
            except Exception as e:  # noqa: BLE001
                self.api.worker.log(
                    f"[error] {path} 保存设置失败：{type(e).__name__}: {e}")
                status, payload = 500, {"error": "服务器内部错误，请查看控制台日志"}
            self._json(status, payload)
            return
        status, payload = self.api.post(path, query, body)
        self._json(status, payload)

    # 访问日志只留错误：轮询 2 秒一次，全打出来会把 docker logs 冲爆
    def log_message(self, fmt: str, *args) -> None:      # noqa: A003
        if args and str(args[1]).startswith(("4", "5")):
            sys.stderr.write(f"[web] {self.address_string()} {fmt % args}\n")


def serve(cfg, *, worker: Worker | None = None,
          host: str | None = None, port: int | None = None,
          open_browser: bool = False) -> None:
    bind_host = host or cfg.web_host
    bind_port = int(port or cfg.web_port)
    token = (cfg.web_token or "").strip()

    worker = worker or Worker(config_path=cfg.source_path)
    api = Api(worker, config_path=cfg.source_path)

    Handler.api = api
    Handler.token = token
    Handler.ui_bytes = UI_FILE.read_bytes()
    Handler.assets = load_assets()

    httpd = ThreadingHTTPServer((bind_host, bind_port), Handler)
    httpd.daemon_threads = True

    shown = "127.0.0.1" if bind_host in ("0.0.0.0", "::") else bind_host
    url = f"http://{shown}:{bind_port}/"
    # 口令绝不拼进日志里的 URL：stdout 就是 docker logs，会被日志采集/容器
    # 平台持久化，任何能看日志的人都能直接拿到控制台口令。浏览器自动打开
    # 也不带——前端会从地址栏读 token 并清掉，但启动横幅不该顺手把明文铺开。

    def say(msg: str) -> None:
        print(msg, flush=True)      # 容器里 stdout 是管道，不 flush 会看不到启动日志

    say(f"stillstream {_version()} · 静流 Web 控制台")
    say(f"  监听   {bind_host}:{bind_port}")
    say(f"  打开   {url}")
    if token:
        say("  口令   已启用（不显示在日志中）；打开后请在地址栏加 ?token=你的口令")
    if bind_host in ("0.0.0.0", "::") and not token:
        say("  [warn] 已暴露到局域网但没设 [web] token，"
            "同网段任何人都能操作，建议在设置页加口令。")
    if cfg.auto_start:
        say(f"  自动   [web] auto_start 开着：队列有待下任务就自己跑"
            f"（上次若是主动暂停/停止则等你点按钮）")
    say("  Ctrl-C 退出")

    # 真正把 auto_start 落地。延迟半秒：让页面先能打开、日志先能看到，
    # 否则第一条下载日志会抢在启动横幅前面。
    def kickoff() -> None:
        time.sleep(0.8)
        ok, message = worker.autostart_if_needed()
        say(f"[web] 自动调度：{message}")
        if ok:
            worker.log(f"[auto] {message}")

    threading.Thread(target=kickoff, name="stillstream-kickoff", daemon=True).start()

    if open_browser:
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()

    try:
        httpd.serve_forever(poll_interval=0.4)
    except KeyboardInterrupt:
        print("\n[web] 收到 Ctrl-C，正在停止…", flush=True)
    finally:
        worker.stop()
        worker.wait_idle(3)
        httpd.shutdown()
        httpd.server_close()
        print("[web] 已退出", flush=True)


def _version() -> str:
    from .. import __version__
    return __version__
