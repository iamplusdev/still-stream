# -*- coding: utf-8 -*-
"""Webhook 推送：把「下完了 / 有失败 / 被风控」发到手机或群里。

一条消息 = 一个 POST。模板写在 config.toml 的 `[notify] body` 里，
`{t}` / `{log}` / `{album}` 这些占位符在发送前替换——所以任何
「POST 一段 JSON」的服务都能接（自建机器人、Bark、Server酱、ntfy、飞书……），
不用在代码里认识每一家。

四个约定：
1. **同步、只发一次**。下载线程每集之间本来就有 9~16 秒间隔，推送花几百毫秒
   看不出来；失败只记一行日志、不重试——推送服务挂了不该拖住下载。
2. **不走系统代理**。NAS 上多半配了 Clash 之类，内网地址走代理会被拦或变慢。
3. **模板出错要能看见**。JSON 写坏了直接报错给设置页，而不是静默不发。
4. **不认识具体服务**。除了替换占位符，不对 payload 结构做任何假设。
"""
from __future__ import annotations

import json
import re
import threading
import time
import urllib.error
import urllib.request

from . import __version__

MAX_TITLE = 120
MAX_CONTENT = 800       # 多数手机推送超过这个长度会折叠，长了没意义
DEFAULT_TIMEOUT = 8.0
DEFAULT_BODY = '{"title": "{t}", "content": "{log}", "level": "{level}"}'

# event -> (默认标题前缀, 默认 level, 配置里对应的开关字段)
EVENTS: dict[str, tuple[str, str, str]] = {
    "album_done": ("专辑下载完成", "info", "notify_on_done"),
    "album_failed": ("专辑有失败集", "error", "notify_on_failed"),
    "risk": ("命中风控", "warning", "notify_on_risk"),
    "paused": ("下载暂停", "info", "notify_on_paused"),
    "start": ("开始下载", "info", "notify_on_start"),
    "test": ("测试推送", "info", ""),          # 测试不受开关限制
}

# 占位符只认小写字母下划线：正文里出现的 JSON 花括号（比如 {"a":1}）不受影响
_PLACEHOLDER = re.compile(r"\{([a-z_]{1,24})\}")

# 内网推送不走系统代理：Clash 一类的环境变量代理会把 192.168.x.x 也拦下来
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


class NotifyError(ValueError):
    """模板/地址本身有问题。这类错误要直接显示给用户，不该静默失败。"""


def _fill_string(text: str, ctx: dict[str, str]) -> str:
    return _PLACEHOLDER.sub(lambda m: ctx.get(m.group(1), m.group(0)), text)


def _fill(obj, ctx: dict[str, str]):
    """递归替换 JSON 里的字符串值；未知占位符原样保留。"""
    if isinstance(obj, str):
        return _fill_string(obj, ctx)
    if isinstance(obj, dict):
        return {k: _fill(v, ctx) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_fill(v, ctx) for v in obj]
    return obj


def _context(event: str, title: str, content: str, **fields) -> dict[str, str]:
    """占位符取值表。缺失的字段给空串，免得消息里露出 `{done}` 这种东西。"""
    _label, level, _flag = EVENTS.get(event, ("", "info", ""))
    ctx = {k: "" for k in ("album", "album_id", "done", "total", "left",
                           "failed", "forbidden", "percent", "cooldown",
                           "elapsed")}
    ctx.update({
        "t": title, "log": content,           # 模板里最短的两个
        "title": title, "content": content,   # 同名别名，写模板时更直观
        "event": event,
        "level": str(fields.pop("level", "") or level),
        "time": time.strftime("%Y-%m-%d %H:%M:%S"),
    })
    for key, value in fields.items():
        ctx[str(key)] = "" if value is None else str(value)
    return ctx


def render_body(template: str, ctx: dict[str, str]) -> tuple[bytes, str]:
    """把模板渲染成 (字节, Content-Type)。

    以 `{` / `[` 开头就按 JSON 处理：先解析再逐字段替换，这样正文里的引号、
    换行都由 json.dumps 负责转义，不会拼出半截坏 JSON。
    """
    raw = (template or "").strip() or DEFAULT_BODY
    if raw[:1] in "{[":
        try:
            obj = json.loads(raw)
        except json.JSONDecodeError as e:
            raise NotifyError(
                f"消息模板不是合法 JSON：{e.msg}（第 {e.lineno} 行第 {e.colno} 列）"
            ) from None
        payload = json.dumps(_fill(obj, ctx), ensure_ascii=False)
        return payload.encode("utf-8"), "application/json; charset=utf-8"
    return _fill_string(raw, ctx).encode("utf-8"), "text/plain; charset=utf-8"


def validate(template: str) -> None:
    """保存设置时先体检，别等真出事推送才发现模板写坏了。"""
    render_body(template, _context("test", "标题", "正文"))


_HINTED = False          # 每个进程只提示一次，自动调度每轮都喊会盖住真日志

# 同一事件、同一专辑在短时间内的重复推送合并掉：自动调度一轮结束时可能连续
# 触发「有失败集」和「命中风控」，或者一轮异常重试又发一遍，手机上一会儿收
# 到三条几乎一样的消息。按进程内存去重，重启就忘，不需要持久化。
DEDUPE_SECONDS = 90.0
_DEDUPE_LOCK = threading.Lock()
_DEDUPE: dict[tuple[str, str], float] = {}


def warn_if_silent(cfg, log=None) -> None:
    """推送没开时说一句。

    开了 `on_risk` 却没填地址/没启用，是最坑的组合：用户以为「出事会有人
    告诉我」，实际整晚一条消息都没有。这种沉默必须在日志里说出来。
    """
    global _HINTED
    if _HINTED or log is None:
        return
    if not getattr(cfg, "notify_on_risk", False):
        return
    if (getattr(cfg, "notify_enabled", False)
            and str(getattr(cfg, "notify_url", "") or "").strip()):
        return
    _HINTED = True
    log("[warn] 推送未启用（[notify] enabled / url 没配全），"
        "风控和完成事件都不会发到手机。设置页「消息推送」可开启。")


class Notifier:
    """一个推送地址 + 一份模板 + 一组订阅的事件。"""

    def __init__(self, url: str, body: str = DEFAULT_BODY, *,
                 timeout: float = DEFAULT_TIMEOUT,
                 events=("album_done", "album_failed", "risk"),
                 log=None, dedupe: float = 0.0):
        self.url = str(url or "").strip()
        self.body = str(body or "").strip() or DEFAULT_BODY
        self.timeout = float(timeout or DEFAULT_TIMEOUT)
        self.events = set(events)
        self.log = log
        # 默认 0 = 不去重（直接构造 Notifier 的调用与测试保持原样）；
        # 配置驱动的推送默认合并 90 秒内的同类事件。
        self.dedupe = float(dedupe or 0.0)

    # ---- 构造 ----
    @classmethod
    def from_config(cls, cfg, log=None) -> "Notifier | None":
        """配置里没开或没填地址就返回 None——调用方一路 `if notify` 即可。"""
        if not getattr(cfg, "notify_enabled", False):
            return None
        url = str(getattr(cfg, "notify_url", "") or "").strip()
        if not url:
            return None
        events = [event for event, (_t, _l, flag) in EVENTS.items()
                  if flag and getattr(cfg, flag, False)]
        return cls(url, getattr(cfg, "notify_body", DEFAULT_BODY),
                   timeout=getattr(cfg, "notify_timeout", DEFAULT_TIMEOUT),
                   events=events, log=log, dedupe=DEDUPE_SECONDS)

    # ---- 发 ----
    def __call__(self, event: str, title: str, content: str, **fields) -> None:
        """让 Notifier 实例也像函数一样可调用。

        runner / pipeline 一路用 `_emit(notify, event, title, content, **fields)`
        传进来，里面是 `notify(...)`；少了这个方法每次真实事件都会抛
        TypeError，再被 `_emit` 的兜底 except 静默吞掉——设置页「发送测试」
        走的是 `.test()` 所以看着正常，但下载过程的推送一条也发不出去。
        """
        self.emit(event, title, content, **fields)

    def wanted(self, event: str) -> bool:
        return event in self.events

    def emit(self, event: str, title: str, content: str, **fields) -> None:
        """按订阅发一条；没订阅就什么都不做。**永不抛异常。**

        真实事件被跳过时必须留一行日志：测试按钮用表单当前值直发，永远不走
        这里。用户看到「测试成功却收不到完成/失败/风控」，没有这行日志就只能
        猜是没订阅、去重还是发送失败。`album_archived` 这类内部事件不在
        EVENTS 里，本来就不给用户推送，也不该为它刷日志。
        """
        if event not in self.events:
            if event in EVENTS and self.log:
                self.log(f"[notify] 跳过 {event}：已保存配置未订阅这类事件")
            return
        if self.dedupe > 0 and event != "test":
            key = (event, str(fields.get("album_id") or title))
            now = time.time()
            with _DEDUPE_LOCK:
                last = _DEDUPE.get(key, 0.0)
                if last and now - last < self.dedupe:
                    if self.log:
                        self.log(f"[notify] 同类消息 {int(self.dedupe)} 秒内已发过，"
                                 f"合并跳过：{title}")
                    return
                _DEDUPE[key] = now
                if len(_DEDUPE) > 256:
                    for k, t0 in list(_DEDUPE.items()):
                        if now - t0 >= self.dedupe:
                            _DEDUPE.pop(k, None)
        ok, detail = self.send(event, title, content, **fields)
        if self.log:
            head = f"[notify] {'已推送' if ok else '推送失败'}：{title}"
            self.log(head if ok else f"{head}（{detail}）")

    def send(self, event: str, title: str, content: str, **fields):
        """真的发一次。返回 (成功与否, 说明)。网络问题一律降级成 False。"""
        title = " ".join(str(title or "").split())[:MAX_TITLE] or event
        content = str(content or "")[:MAX_CONTENT]
        try:
            payload, ctype = render_body(self.body, _context(
                event, title, content, **fields))
        except NotifyError as e:
            return False, str(e)
        if not self.url:
            return False, "没有配置推送地址"
        req = urllib.request.Request(
            self.url, data=payload, method="POST",
            headers={"Content-Type": ctype,
                     "User-Agent": f"stillstream/{__version__}"})
        try:
            with _OPENER.open(req, timeout=self.timeout) as resp:
                status = resp.status
                snippet = resp.read(300).decode("utf-8", "replace").strip()
        except urllib.error.HTTPError as e:
            snippet = ""
            try:
                snippet = e.read(300).decode("utf-8", "replace").strip()
            except Exception:       # noqa: BLE001 - 读响应体失败不该盖住状态码
                pass
            return False, f"HTTP {e.code} {snippet}".strip()
        except (urllib.error.URLError, OSError, ValueError) as e:
            reason = getattr(e, "reason", e)
            return False, f"连不上（{reason}）"
        if 200 <= status < 300:
            return True, f"HTTP {status} {snippet}".strip()
        return False, f"HTTP {status} {snippet}".strip()

    def test(self, title: str = "", content: str = "") -> tuple[bool, str]:
        """设置页的「发送测试」：用当前表单里的地址/模板立刻发一条。"""
        return self.send(
            "test", title or "stillstream 测试推送",
            content or "这是一条测试消息：收到说明地址和模板都对。",
            album="测试专辑", done=1, total=1,
            cooldown="", elapsed="0s")
