# -*- coding: utf-8 -*-
"""Cookie 处理：字符串解析、PC 客户端设备身份补全、请求头拼装。

PC 端接口（play/v1/*、baseInfo）要求请求里带客户端设备身份 Cookie；
缺任意一项时，付费曲目在 baseInfo 会被风控（ret=1001 系统繁忙）。
Web 端登录不会种这三项，故按官方 PC 客户端 4.0.14 的抓包格式补全。

口径移植自 Ximalaya-Downloader-Next（AGPL-3.0）adapters/sign/cookies.py。
"""
from __future__ import annotations

import uuid
from pathlib import Path

from ..errors import ConfigError

LOGIN_COOKIE_SUFFIX = "&_token"

# (name, value 模板, 说明)
_PC_DEVICE_COOKIES = (
    ("install_id", "{uuid}"),
    ("channel", "99&100001"),
    ("1&_device", "win32&{uuid}&4.0.14"),
)


def parse_cookie_string(text: str) -> list[dict]:
    """把 'a=1; b=2' 解析成 [{'name','value'}, ...]，忽略空段。"""
    items: list[dict] = []
    for part in (text or "").split(";"):
        part = part.strip()
        if not part or "=" not in part:
            continue
        name, _, value = part.partition("=")
        name = name.strip()
        if not name:
            continue
        items.append({"name": name, "value": value.strip()})
    return items


def _persistent_uuid(data_dir) -> str:
    """取一个**跨重启不变**的设备 uuid，存在 `<data_dir>/device-id`。

    这里踩过一次：早先每次启动都 `uuid4()` 生成新的，于是容器重启一次就
    变成另一台「新设备」，而登录票据还挂在上一个身份上——服务端看到的
    是「同一个 token 忽然换了机器」，风控眼里这就是异常。
    文件读不出来（权限/损坏）不算错误：生成一个再写回去，最坏情况是退回
    旧行为，不能因此让下载起不来。
    """
    if data_dir is None:
        return str(uuid.uuid4())
    path = Path(data_dir) / "device-id"
    try:
        cached = path.read_text(encoding="utf-8").strip()
    except OSError:
        cached = ""
    if len(cached) == 36 and cached.count("-") == 4:
        return cached
    fresh = str(uuid.uuid4())
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(fresh + "\n", encoding="utf-8")
        tmp.replace(path)
    except OSError:
        pass
    return fresh


def ensure_pc_device_cookies(cookies: list[dict], data_dir=None) -> list[dict]:
    """补全 install_id / channel / 1&_device；已有同名值则原样保留。

    `data_dir` 用于把补出来的设备号持久化（见 `_persistent_uuid`）。
    """
    existing = {c.get("name") for c in cookies}
    if all(name in existing for name, _fmt in _PC_DEVICE_COOKIES):
        return list(cookies)
    dev_uuid = _persistent_uuid(data_dir)
    extended = list(cookies)
    for name, fmt in _PC_DEVICE_COOKIES:
        if name in existing:
            continue
        extended.append({"name": name, "value": fmt.format(uuid=dev_uuid)})
    return extended


def to_header(cookies: list[dict]) -> str:
    return "; ".join(f"{c['name']}={c['value']}" for c in cookies)


def is_logged_in(cookies: list[dict]) -> bool:
    """是否含登录 token。Web 端登录后应存在形如 '1&_token' 的项。"""
    return any(str(c.get("name", "")).endswith(LOGIN_COOKIE_SUFFIX)
               for c in cookies)


def load_cookies_from_config(cfg) -> list[dict]:
    """从配置/环境读 Cookie 并补全 PC 设备身份。"""
    raw = cfg.cookie_string()
    if not raw:
        raise ConfigError(
            "缺少登录 Cookie。二选一：\n"
            "  1) 在 config.toml 的 [cookie] value 里粘贴完整 Cookie 字符串；\n"
            "  2) 设置环境变量 STILLSTREAM_COOKIE=\"...\"。\n"
            "获取方式：浏览器登录 ximalaya.com → F12 → Console → 输入 "
            "document.cookie 复制结果。"
        )
    cookies = parse_cookie_string(raw)
    if not cookies:
        raise ConfigError("Cookie 字符串解析后为空，请检查格式（应为 a=1; b=2）。")
    return ensure_pc_device_cookies(cookies, data_dir=getattr(cfg, "data_dir", None))
