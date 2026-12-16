# -*- coding: utf-8 -*-
"""从喜马拉雅 PC 客户端的本地库读登录 Cookie（免抓包）。

对比过抓包：官方 PC 客户端（Electron）登录后，会把会话 Cookie 明文落在
`%APPDATA%\\Ximalaya SetUp\\db\\xima.db` 的 `Cookie` 表里（name/value/path/
domain），里面就有 `1&_token`、`1_l_flag`、`1&remember_me`。以前每次要开
抓包软件、装证书、在请求头里找 Cookie；其实退出或开着客户端直接读这个库
就行。

两种入口共用同一套解析：
- 控制台跑在本机 Windows：`find_client_db()` 定位 + `cookie_from_db()` 直接读；
- 控制台跑在 Docker / NAS：本机没有客户端库，用户在 PC 浏览器里把
  `xima.db`（必要时连同 `-wal` / `-shm`）上传，`cookie_from_upload()` 只在
  临时目录落盘读取。

只读、只取 ximalaya.com 域的项；设备身份 Cookie（install_id / channel /
1&_device）仍由 `ensure_pc_device_cookies` 在加载配置时统一补全。
"""
from __future__ import annotations

import os
import shutil
import sqlite3
import tempfile
from pathlib import Path

LOGIN_COOKIE_SUFFIX = "&_token"

# 本机 xima.db 正常只有几十 KB；设上限是防止误选大文件把请求体撑爆。
MAX_UPLOAD_FILE_BYTES = 8 * 1024 * 1024
MAX_UPLOAD_TOTAL_BYTES = 16 * 1024 * 1024
_SIDECAR_SUFFIXES = ("-wal", "-shm")


class ClientCookieError(Exception):
    """读不到客户端库或库里没有登录态；message 直接给用户看。"""


def client_db_candidates() -> list[Path]:
    """可能的客户端库路径（Windows 常见位置；不存在的会被忽略）。"""
    out: list[Path] = []
    for var in ("APPDATA", "LOCALAPPDATA"):
        base = os.environ.get(var, "").strip()
        if not base:
            continue
        root = Path(base)
        for folder in ("Ximalaya SetUp", "ximalaya", "喜马拉雅"):
            out.append(root / folder / "db" / "xima.db")
    seen: set[str] = set()
    uniq: list[Path] = []
    for p in out:
        key = str(p).lower()
        if key not in seen:
            seen.add(key)
            uniq.append(p)
    return uniq


def find_client_db() -> Path | None:
    for path in client_db_candidates():
        if path.is_file():
            return path
    return None


def _extract_cookie(db: Path) -> str:
    """读一份已经在临时目录里的客户端库，拼成请求头用的 `name=value; ...`。"""
    try:
        con = sqlite3.connect(str(db), timeout=5)
        try:
            rows = con.execute(
                "SELECT name, value FROM Cookie "
                "WHERE value IS NOT NULL AND value != '' "
                "AND domain LIKE '%ximalaya.com'").fetchall()
        finally:
            con.close()
    except sqlite3.Error as e:
        raise ClientCookieError(
            f"客户端数据库结构不认识（{e}）：不像是喜马拉雅 PC 客户端的 xima.db"
        ) from e
    pairs = [(str(name).strip(), str(value).strip()) for name, value in rows
             if str(name).strip() and str(value).strip()]
    if not pairs:
        raise ClientCookieError(
            "客户端库里没有 Cookie：先在喜马拉雅 PC 客户端登录一次")
    if not any(name.endswith(LOGIN_COOKIE_SUFFIX) for name, _ in pairs):
        raise ClientCookieError(
            "客户端库里缺少 1&_token：请在 PC 客户端重新登录；"
            "还不行就先完全退出客户端（包括托盘）再导入，"
            "刚登录的票据可能还在 xima.db-wal 里")
    return "; ".join(f"{name}={value}" for name, value in pairs)


def cookie_from_db(db: str | Path) -> str:
    """读 xima.db 的 Cookie 表，拼成请求头用的 `name=value; ...`。

    客户端开着时库可能是 WAL 模式，直接读会被锁或读不到最新提交；
    把主文件连同 -wal / -shm 一起拷到临时目录再读，既不打扰客户端
    也不改原库。
    """
    src = Path(db)
    if not src.is_file():
        raise ClientCookieError(f"找不到客户端数据库：{src}")
    with tempfile.TemporaryDirectory(prefix="stillstream-cookie-") as td:
        tmp = Path(td) / "xima.db"
        try:
            shutil.copy2(src, tmp)
            for suffix in _SIDECAR_SUFFIXES:
                side = src.with_name(src.name + suffix)
                if side.is_file():
                    shutil.copy2(side, tmp.with_name(tmp.name + suffix))
        except OSError as e:
            raise ClientCookieError(
                f"读取客户端数据库失败（{e.strerror or e}）：{src}") from e
        return _extract_cookie(tmp)


def cookie_from_upload(files: list[tuple[str, bytes]]) -> str:
    """从浏览器上传的 xima.db（可连同 -wal / -shm）读 Cookie。

    NAS / 远程部署读不到 PC 的 APPDATA，由设置页把文件传上来；只认文件名
    本身（去掉路径），只在临时目录落盘，读完即删。
    """
    if not files:
        raise ClientCookieError("没有收到要导入的数据库文件")
    cleaned: dict[str, bytes] = {}
    total = 0
    for raw_name, data in files:
        name = os.path.basename(str(raw_name).replace("\\", "/")).strip()
        if not name or name in (".", ".."):
            raise ClientCookieError(f"文件名不合法：{raw_name}")
        if len(data) > MAX_UPLOAD_FILE_BYTES:
            raise ClientCookieError(
                f"{name} 太大（{len(data) / 1024 / 1024:.1f} MB），"
                "不像是客户端数据库")
        total += len(data)
        if total > MAX_UPLOAD_TOTAL_BYTES:
            raise ClientCookieError("上传的文件总计太大，不像是客户端数据库")
        cleaned[name] = bytes(data)
    mains = [n for n in cleaned if not n.endswith(_SIDECAR_SUFFIXES)]
    if not mains:
        raise ClientCookieError("上传的文件里没有 xima.db（只收到了 -wal / -shm）")
    main = "xima.db" if "xima.db" in mains else mains[0]
    with tempfile.TemporaryDirectory(prefix="stillstream-upload-") as td:
        target = Path(td) / "xima.db"
        try:
            target.write_bytes(cleaned[main])
            for suffix in _SIDECAR_SUFFIXES:
                side = cleaned.get(main + suffix)
                if side is not None:
                    (Path(td) / ("xima.db" + suffix)).write_bytes(side)
        except OSError as e:
            raise ClientCookieError(f"保存上传的数据库失败：{e.strerror or e}") from e
        return _extract_cookie(target)
