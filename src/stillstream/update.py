# -*- coding: utf-8 -*-
"""新版本检查：每天问一次 GitHub 最新 release，侧栏版本号旁提示升级。

只做「查」，不做自动更新——NAS / 容器里的升级由用户自己 pull 镜像或
换二进制。网络失败一律降级成「没有更新」，绝不打扰正常使用。
"""
from __future__ import annotations

import json
import re
import urllib.error
import urllib.request

from . import __version__

REPO = "iamplusdev/still-stream"
RELEASES_API = f"https://api.github.com/repos/{REPO}/releases/latest"
TAGS_API = f"https://api.github.com/repos/{REPO}/tags?per_page=20"
RELEASES_PAGE = f"https://github.com/{REPO}/releases/latest"


def version_tuple(value: str) -> tuple[int, ...]:
    """把 ``v0.2.14`` 这类标签拆成可比较的整数元组。"""
    nums = re.findall(r"\d+", str(value or "").lstrip("vV"))
    return tuple(int(n) for n in nums[:4]) or (0,)


def is_newer(latest: str, current: str) -> bool:
    return version_tuple(latest) > version_tuple(current)


def _get_json(url: str, timeout: float) -> object:
    req = urllib.request.Request(url, headers={
        "Accept": "application/vnd.github+json",
        "User-Agent": f"stillstream/{__version__}",
    })
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8", "replace"))


def fetch_latest(timeout: float = 6.0) -> dict:
    """取最新版本号。先看 releases/latest；仓库没发 release 时退回 tags。"""
    errors: list[str] = []
    for url, kind in ((RELEASES_API, "release"), (TAGS_API, "tags")):
        try:
            body = _get_json(url, timeout)
        except urllib.error.HTTPError as e:
            errors.append(f"HTTP {e.code}")
            continue
        except (urllib.error.URLError, OSError, ValueError) as e:
            errors.append(getattr(e, "reason", e) and str(getattr(e, "reason", e)) or str(e))
            continue
        if kind == "release" and isinstance(body, dict):
            tag = str(body.get("tag_name") or "").strip()
            if tag:
                return {
                    "latest": tag.lstrip("vV"),
                    "tag": tag,
                    "url": str(body.get("html_url") or RELEASES_PAGE),
                    "published_at": str(body.get("published_at") or ""),
                    "notes": str(body.get("body") or "")[:400],
                }
        if kind == "tags" and isinstance(body, list):
            tags = [str(t.get("name") or "") for t in body if isinstance(t, dict)]
            tags = [t.lstrip("vV") for t in tags if re.search(r"\d+\.\d+", t)]
            if tags:
                best = max(tags, key=version_tuple)
                return {
                    "latest": best,
                    "tag": "v" + best,
                    "url": RELEASES_PAGE,
                    "published_at": "",
                    "notes": "",
                }
    raise RuntimeError("；".join(errors) or "GitHub 没有返回版本信息")
