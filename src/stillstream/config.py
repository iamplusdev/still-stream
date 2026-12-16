# -*- coding: utf-8 -*-
"""配置加载：CLI 参数 > 环境变量 > config.toml > 内置默认。"""
from __future__ import annotations

import os
import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .disk import FREE_FLOOR_GB
from .notify import DEFAULT_BODY as DEFAULT_NOTIFY_BODY

# 改名（xmd-archive → still-stream，2026-12-07）时换了配置目录。
# 老目录存在、新目录还没有，就继续用老的：升级不该把任务库和已下的音频
# 变成一座「空的、看起来什么都没做」的新库。等用户自己搬过去再切换。
_NEW_DATA_DIR = Path.home() / ".still-stream"
_OLD_DATA_DIR = Path.home() / ".xmd-archive"


def _pick_data_dir(new_dir: Path, old_dir: Path) -> Path:
    return old_dir if (old_dir.is_dir() and not new_dir.exists()) else new_dir


DEFAULT_DATA_DIR = _pick_data_dir(_NEW_DATA_DIR, _OLD_DATA_DIR)
CONFIG_NAME = "config.toml"


def env_get(name: str, default: str | None = None) -> str | None:
    """读 STILLSTREAM_<name>，没有就回落到改名前的 XMD_<name>。

    两套环境变量同时存在时新名优先。留着旧名，是为了让已经在跑的
    Docker 部署、以及用户自己写的脚本不因为改个名字就静默失效。
    """
    value = os.environ.get(f"STILLSTREAM_{name}")
    if value is None:
        value = os.environ.get(f"XMD_{name}")
    return default if value is None else value


def _expand_path(raw) -> Path:
    return Path(os.path.expanduser(str(raw)))


def _default_config_paths() -> list[Path]:
    paths = []
    env = env_get("CONFIG")
    if env:
        paths.append(_expand_path(env))
    paths.append(Path.cwd() / CONFIG_NAME)
    paths.append(DEFAULT_DATA_DIR / CONFIG_NAME)
    return paths


@dataclass
class Config:
    cookie: str = ""
    quality: str = "high"
    # 付费集 baseInfo 的 trackQualityLevel。
    # 3 = 请求最高档；服务端只返回「账号已授权」的档位，多要不等于多给。
    # 实测（M4A_128 专辑 / 仅 128KMP3 专辑）level=2 与 level=3 返回完全一致，
    # 故默认取 3：上限只会更高、不会更低。
    level: int = 3
    impersonate: str = "chrome146"
    # 音频流/大响应用的慢速超时（秒）：连续 N 秒不足 1 字节/秒才算卡住，
    # 不是整集总时长。大文件慢慢传不会触发。
    timeout: int = 30
    # 取地址接口（JSON）的超时（秒）。0 = 自动 = min(timeout, 12)。
    # 接口正常 TTFB <1 秒，用 30 秒等它只会让「通道断了」晚 25 倍被发现。
    api_timeout: float = 0.0
    device_info: str = ""
    # 限速口径是**集**，不是 HTTP 请求。一集大约打 3 个请求
    # （track/quality + baseInfo + 音频流），所以 300 集/h ≈ 900 请求/h。
    # 9~16s 抖动本身就是 288 集/h 的硬上限，配额是第二道闸。
    per_hour: int = 300
    gap_min: float = 9.0
    gap_max: float = 16.0
    # 同一专辑的章节列表最多多久刷新一次（分钟）。Docker 的 loop 每半小时跑
    # 一轮，每次重拉 2632 集的列表就是 89 个请求，一天白烧 4000+ 次请求。
    sync_minutes: int = 60
    # 风控冷却（分钟）与连续命中多少次就熔断本轮
    cooldown_min: float = 60.0
    cooldown_max: float = 75.0
    max_risk_streak: int = 3
    # 熔断后停多久（分钟）。每次再熔断翻倍，封顶一天。
    # 「冷却一小时就接着试」在账号已被打标时毫无意义——只会把标记刷得更重。
    trip_cooldown_min: float = 240.0
    data_dir: Path = field(default_factory=lambda: DEFAULT_DATA_DIR)
    library_dir: Path | None = None
    staging_dir: Path | None = None
    # 暂存区至少要留多少 GB 才开跑。0 = 不检查。
    # 盘满以前会走 OSError → 整轮中止 → 退回队列 → 半小时后再撞一次，
    # 既白烧配额又只留一句「本轮异常」。有这个下限就能在动手之前停下。
    min_free_gb: float = FREE_FLOOR_GB
    source_path: Path | None = None

    # ---- Web 界面 ----
    # 默认只监听本机：Windows 版自己用，不需要暴露到局域网。
    # NAS/容器里由 entrypoint 传 --host 0.0.0.0。
    web_host: str = "127.0.0.1"
    web_port: int = 8765
    # 局域网暴露时建议设一个口令，URL 里带 ?token=… 或请求头 X-Stillstream-Token
    web_token: str = ""
    # web 模式下队列空了自动开始新一轮（长期挂 NAS 的核心开关）
    auto_start: bool = True
    # 自动模式下两次检查队列的间隔（秒）
    idle_seconds: int = 300
    # 允许下载的时段（`[schedule] window = "23:00-07:00"`），留空 = 全天
    download_window: str = ""

    # ---- 消息推送（Webhook）----
    # 一条消息 = 一个 POST；body 是模板，发送前替换 {t}/{log}/... 占位符。
    # 推送是同步单次的：失败只记日志，绝不拖住下载。
    notify_enabled: bool = False
    notify_url: str = ""
    notify_body: str = DEFAULT_NOTIFY_BODY
    notify_timeout: float = 8.0
    notify_on_done: bool = True
    notify_on_failed: bool = True
    notify_on_risk: bool = True
    notify_on_paused: bool = False
    notify_on_start: bool = False

    # ---- 派生 ----
    def cookie_string(self) -> str:
        """返回可直接放进请求头的 Cookie 字符串。

        优先级：环境变量 STILLSTREAM_COOKIE > config.cookie > config 里 cookie.file。
        """
        env = (env_get("COOKIE") or "").strip()
        if env:
            return env
        if self.cookie.strip():
            return self.cookie.strip()
        return ""

    def resolved_cookie_file(self) -> Path | None:
        raw = (env_get("COOKIE_FILE") or "").strip()
        if raw:
            return _expand_path(raw)
        # cookie.file 在加载时已折算进 self.cookie，这里给 doctor 用
        return None

    def device_info_path(self) -> Path | None:
        env = (env_get("DEVICE_INFO") or "").strip()
        if env:
            return _expand_path(env)
        if self.device_info:
            return _expand_path(self.device_info)
        candidate = self.data_dir / "device-info.json"
        return candidate if candidate.exists() else None

    def ensure_data_dir(self) -> Path:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        return self.data_dir


def _read_toml(path: Path) -> dict:
    try:
        with open(path, "rb") as f:
            return tomllib.load(f)
    except (OSError, tomllib.TOMLDecodeError):
        return {}


def load_config(explicit: str | None = None) -> Config:
    """按优先级找一个存在的 config.toml；都不存在则用默认值。"""
    candidates = ([_expand_path(explicit)] if explicit else []) + _default_config_paths()
    raw: dict = {}
    used: Path | None = None
    for path in candidates:
        if path.is_file():
            raw = _read_toml(path)
            used = path
            break

    cfg = Config(source_path=used)

    cookie = raw.get("cookie") or {}
    value = str(cookie.get("value") or "").strip()
    if not value and cookie.get("file"):
        file_path = _expand_path(cookie["file"])
        try:
            value = file_path.read_text(encoding="utf-8").strip()
        except OSError:
            value = ""
    cfg.cookie = value

    quality = raw.get("quality") or {}
    cfg.quality = str(quality.get("prefer") or cfg.quality)
    try:
        cfg.level = int(quality.get("level") if quality.get("level") is not None
                        else cfg.level)
    except (TypeError, ValueError):
        pass

    net = raw.get("net") or {}
    if "impersonate" in net:
        # 空串 / off 表示**关掉 curl_cffi，退回 requests**。
        # 这不是省事写法：CDN 回 403 而怀疑是 TLS 指纹或 HTTP/2 的问题时，
        # 去掉指纹跑一集是唯一能一刀切开「是地址问题还是指纹问题」的实验。
        # 以前用 `or` 回退，写空串等于没写，这个开关实际上是坏的。
        raw_imp = str(net.get("impersonate") or "").strip()
        cfg.impersonate = "" if raw_imp.lower() in ("", "off", "none", "requests") else raw_imp
    try:
        cfg.timeout = int(net.get("timeout") or cfg.timeout)
    except (TypeError, ValueError):
        pass
    try:
        cfg.api_timeout = float(net.get("api_timeout") or 0)
    except (TypeError, ValueError):
        pass

    sign = raw.get("sign") or {}
    cfg.device_info = str(sign.get("device_info") or "")

    rate = raw.get("rate") or {}
    try:
        cfg.per_hour = int(rate.get("per_hour") or cfg.per_hour)
    except (TypeError, ValueError):
        pass
    try:
        cfg.gap_min = float(rate.get("gap_min", cfg.gap_min))
        cfg.gap_max = float(rate.get("gap_max", cfg.gap_max))
    except (TypeError, ValueError):
        pass
    try:
        cfg.sync_minutes = int(rate.get("sync_minutes", cfg.sync_minutes))
    except (TypeError, ValueError):
        pass

    risk = raw.get("risk") or {}
    try:
        cfg.cooldown_min = float(risk.get("cooldown_min", cfg.cooldown_min))
        cfg.cooldown_max = float(risk.get("cooldown_max", cfg.cooldown_max))
    except (TypeError, ValueError):
        pass
    try:
        trip = risk.get("trip_cooldown_min")
        if trip is not None:
            cfg.trip_cooldown_min = float(trip)
    except (TypeError, ValueError):
        pass
    try:
        cfg.max_risk_streak = int(risk.get("max_streak") or cfg.max_risk_streak)
    except (TypeError, ValueError):
        pass

    paths = raw.get("paths") or {}
    if paths.get("data_dir"):
        cfg.data_dir = _expand_path(paths["data_dir"])
    if paths.get("library_dir"):
        cfg.library_dir = _expand_path(paths["library_dir"])
    if paths.get("staging_dir"):
        cfg.staging_dir = _expand_path(paths["staging_dir"])
    try:
        cfg.min_free_gb = float(paths.get("min_free_gb", cfg.min_free_gb))
    except (TypeError, ValueError):
        pass

    web = raw.get("web") or {}
    cfg.web_host = str(web.get("host") or cfg.web_host)
    try:
        cfg.web_port = int(web.get("port") or cfg.web_port)
    except (TypeError, ValueError):
        pass
    cfg.web_token = str(web.get("token") or "")
    if "auto_start" in web:
        cfg.auto_start = bool(web.get("auto_start"))
    try:
        cfg.idle_seconds = int(web.get("idle_seconds") or cfg.idle_seconds)
    except (TypeError, ValueError):
        pass
    # 容器里靠环境变量覆盖，避免为了改端口重建镜像
    env_host = (env_get("WEB_HOST") or "").strip()
    if env_host:
        cfg.web_host = env_host
    env_port = (env_get("WEB_PORT") or "").strip()
    if env_port.isdigit():
        cfg.web_port = int(env_port)
    env_token = (env_get("WEB_TOKEN") or "").strip()
    if env_token:
        cfg.web_token = env_token

    schedule = raw.get("schedule") or {}
    cfg.download_window = str(schedule.get("window") or "").strip()

    # 消息推送。环境变量只兜底地址与开关，模板还是从文件里改（太长，不适合塞 env）
    notify = raw.get("notify") or {}
    if "enabled" in notify:
        cfg.notify_enabled = bool(notify.get("enabled"))
    cfg.notify_url = str(notify.get("url") or "")
    if notify.get("body"):
        cfg.notify_body = str(notify.get("body"))
    try:
        cfg.notify_timeout = float(notify.get("timeout", cfg.notify_timeout))
    except (TypeError, ValueError):
        pass
    for flag in ("on_done", "on_failed", "on_risk", "on_paused", "on_start"):
        if flag in notify:
            setattr(cfg, f"notify_{flag}", bool(notify.get(flag)))
    env_hook = (env_get("NOTIFY_URL") or "").strip()
    if env_hook:
        cfg.notify_url = env_hook
        cfg.notify_enabled = True

    # 环境变量兜底，方便容器/多实例场景覆盖同一份 config.toml
    env_data = (env_get("DATA_DIR") or "").strip()
    if env_data:
        cfg.data_dir = _expand_path(env_data)
    env_library = (env_get("LIBRARY_DIR") or "").strip()
    if env_library:
        cfg.library_dir = _expand_path(env_library)
    env_staging = (env_get("STAGING_DIR") or "").strip()
    if env_staging:
        cfg.staging_dir = _expand_path(env_staging)
    env_floor = (env_get("MIN_FREE_GB") or "").strip()
    if env_floor:
        try:
            cfg.min_free_gb = float(env_floor)
        except ValueError:
            pass

    return cfg


# ---------- 写回 config.toml ----------
#
# Web 设置页要能改配置。**不能整份重写**：用户配置里有大量说明性注释，
# 还有一大串 cookie——重写成 `key = value` 会把这些全抹掉，出问题也没法回滚。
# 所以只在原文里改那几行，注释和顺序都原地保留。

_SECTION_RE = re.compile(r"^\s*\[([^\[\]]+)\]\s*$")


def _render(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, float) and value.is_integer():
        return str(int(value))      # 9.0 写成 9，别把用户配置改得面目全非
    if isinstance(value, (int, float)):
        return str(value)
    text = str(value)
    if not any(c in text for c in "\n\r\t"):
        # JSON 模板这类「全是双引号」的值用字面量字符串（单引号）更可读：
        # body = '{"title": "{t}"}' 比一堆 \" 转义好看得多。
        if '"' in text and "'" not in text and "\\" not in text:
            return f"'{text}'"
    # 含换行/制表符时必须走基础字符串，否则换行会把 TOML 写成两行、直接报错
    escaped = (text.replace("\\", "\\\\").replace('"', '\\"')
               .replace("\n", "\\n").replace("\r", "\\r").replace("\t", "\\t"))
    return f'"{escaped}"'


def _patch_key(text: str, section: str, key: str, rendered: str) -> str:
    lines = text.splitlines()
    cur = ""
    start: int | None = None      # 目标 section 的起始行
    end: int | None = None        # 目标 section 的结束行（下一个 section 头）
    same = re.compile(rf"^\s*{re.escape(key)}\s*=")

    for i, line in enumerate(lines):
        m = _SECTION_RE.match(line)
        if m:
            cur = m.group(1).strip()
            if cur == section:
                start = i
            elif start is not None and end is None:
                end = i
            continue
        if cur == section and same.match(line):
            lines[i] = f"{key} = {rendered}"
            return "\n".join(lines) + "\n"

    if start is None:
        # section 不存在：整段追加到文件末尾
        block = [f"[{section}]", f"{key} = {rendered}"]
        if lines and not lines[-1].strip():
            lines.pop()
        # 空文件（第一次从网页保存设置就是这种情况）不能先补空行，
        # 否则写出来开头是一个孤零零的换行。
        return "\n".join(lines + ([""] if lines else []) + block) + "\n"

    pos = end if end is not None else len(lines)
    # 段尾到下一个段头之间的空行是「分隔符」，新键要插在它上面而不是下面：
    # 否则第一次从设置页补 `api_timeout`，会写出 `timeout = 25` / 空行 /
    # `api_timeout = 9` / `[rate]`，一段被劈成两截，下次手改时很容易看错。
    while pos > 0 and not lines[pos - 1].strip():
        pos -= 1
    lines.insert(pos, f"{key} = {rendered}")
    return "\n".join(lines) + "\n"


def patch_config(path: str | Path,
                 updates: dict[str, dict[str, Any]]) -> Path:
    """把 {section: {key: value}} 写进 config.toml，保留注释与顺序。"""
    target = Path(path)
    # 必须按字节读：Python 的 read_text 会把 CRLF 自动折成 LF，
    # 那样就分不清原文件到底是哪种换行了。
    raw = target.read_bytes() if target.is_file() else b""
    crlf = b"\r\n" in raw
    # Windows 上的 config.toml 多半是 CRLF：写回时保持原样，否则 git diff 会
    # 显示「整个文件都改了」，真正变的那个值反而被淹掉。
    text = raw.decode("utf-8").replace("\r\n", "\n")
    if text and not text.endswith("\n"):
        text += "\n"
    for section, values in updates.items():
        for key, value in values.items():
            text = _patch_key(text, section, key, _render(value))
    if crlf:
        text = text.replace("\n", "\r\n")
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(text.encode("utf-8"))
    return target


def config_write_path(explicit: str | None = None) -> Path:
    """决定「保存设置」应该写哪个文件。

    已有 config 就改它；一个都没有就在当前目录建一份新的（而不是偷偷写进
    ~/.still-stream，用户会找不到）。
    """
    if explicit:
        return _expand_path(explicit)
    env = (env_get("CONFIG") or "").strip()
    if env:
        return _expand_path(env)
    for path in (Path.cwd() / CONFIG_NAME, DEFAULT_DATA_DIR / CONFIG_NAME):
        if path.is_file():
            return path
    return Path.cwd() / CONFIG_NAME
