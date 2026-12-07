# -*- coding: utf-8 -*-
"""Cookie 处理：字符串解析、PC 客户端设备身份补全、请求头拼装。

PC 端接口（play/v1/*、baseInfo）要求请求里带客户端设备身份 Cookie；
缺任意一项时，付费曲目在 baseInfo 会被风控（ret=1001 系统繁忙）。
Web 端登录不会种这三项，故按官方 PC 客户端 4.0.14 的抓包格式补全。

口径移植自 Ximalaya-Downloader-Next（AGPL-3.0）adapters/sign/cookies.py。
"""
from __future__ import annotations

import uuid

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


def ensure_pc_device_cookies(cookies: list[dict]) -> list[dict]:
    """补全 install_id / channel / 1&_device；已有同名值则原样保留。"""
    existing = {c.get("name") for c in cookies}
    if all(name in existing for name, _fmt in _PC_DEVICE_COOKIES):
        return list(cookies)
    dev_uuid = str(uuid.uuid4())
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
    return ensure_pc_device_cookies(cookies)
