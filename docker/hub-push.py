#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""把仓库 README 同步到 Docker Hub 的仓库页面（描述 + 完整 README）。

Docker Hub 的仓库页有两块文字：一行短描述（搜索结果和列表页显示的那句）和
一页完整 README。手动复制粘贴的问题是**会忘**——镜像更新了、README 还是三个月前
的版本，装的人照着旧文档操作。所以放到发版流程里，跟 `docker push` 一起走。

只依赖标准库：发版脚本跑在裸机、容器、WSL 里都可能，不为一次 HTTP PATCH 装 requests。

用法：
    python3 docker/hub-push.py                       # 用默认仓库与 README
    python3 docker/hub-push.py --dry-run             # 只渲染，不发请求
    python3 docker/hub-push.py --repo me/foo --readme README.md

鉴权复用 `docker login` 写下的凭据（~/.docker/config.json 里的 base64 auth），
所以正常情况下不需要额外配 token。支持 DOCKER_HUB_USER / DOCKER_HUB_TOKEN
环境变量覆盖（CI 里用）。
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import re
import sys
import urllib.error
import urllib.request
from pathlib import Path

try:
    import pwd
except ImportError:                      # Windows 上没有，退回 ~
    pwd = None

HUB_V2 = "https://hub.docker.com/v2"
HUB_API = f"{HUB_V2}/repositories"
GH = "iamplusdev/still-stream"
BRANCH = "main"
SHORT_MAX = 100          # Hub 的短描述上限，单位是**字节**不是字符：
                         # 一个中文 3 字节，50 来个字就超了（实测 400）。
FULL_MAX = 25000         # 完整页上限，同样是**字节**。
                         # 这条踩过：README 19641 个字符、34179 字节，看着"才两万"，
                         # Hub 直接 400 回 `Exceeded max number of bytes 25000 - actual 34179`。
                         # 中文一个字三字节，字符数骗人。
TAIL = (
    "\n\n---\n\n"
    "> 这一页到上面为止。**完整 README**（常见问题、全部命令、设计说明、目录结构）"
    f"见 [GitHub](https://github.com/{GH}#readme)"
    " 与 [官网](https://iamplusdev.github.io/still-stream/)。\n"
)


def _real_home() -> Path:
    """取真实家目录。

    从 Windows 侧 `wsl -e ...` 调过来时 `$HOME` 可能被改写指向 Windows 用户目录，
    `~/.docker/config.json` 就找不到了。passwd 里的那一条才是真的。
    """
    if pwd is not None:
        try:
            return Path(pwd.getpwuid(os.getuid()).pw_dir)
        except (KeyError, AttributeError):
            pass
    return Path(os.path.expanduser("~"))


def _credentials() -> tuple[str, str]:
    """从环境变量或 docker 凭据文件里解出 (用户名, 令牌)。

    两组环境变量名都认：`DOCKER_HUB_USER` / `DOCKER_HUB_TOKEN` 是本脚本原来的写法，
    `DOCKERHUB_USERNAME` / `DOCKERHUB_TOKEN` 是 GitHub Actions 里 secrets 的写法
    （与 docker-publish.yml 共用同一对 secret，不必为仓库页单独再存一份）。
    """
    user = (os.environ.get("DOCKER_HUB_USER")
            or os.environ.get("DOCKERHUB_USERNAME") or "").strip()
    token = (os.environ.get("DOCKER_HUB_TOKEN")
             or os.environ.get("DOCKERHUB_TOKEN") or "").strip()
    if user and token:
        return user, token

    cfg_dir = Path(os.environ.get("DOCKER_CONFIG") or (_real_home() / ".docker"))
    cfg_path = cfg_dir / "config.json"
    if not cfg_path.exists():
        raise SystemExit(f"[错误] 找不到 {cfg_path}，先执行 docker login")
    cfg = json.loads(cfg_path.read_text(encoding="utf-8"))

    auths = cfg.get("auths") or {}
    for key, entry in auths.items():
        if "docker.io" not in key and "index.docker.io" not in key:
            continue
        raw = (entry or {}).get("auth")
        if raw:
            name, _, secret = base64.b64decode(raw).decode("utf-8").partition(":")
            if name and secret:
                return name, secret
    if cfg.get("credsStore") or cfg.get("credHelpers"):
        raise SystemExit(
            "[错误] 凭据存在 credential helper 里，本脚本读不到。"
            "改用 DOCKER_HUB_USER / DOCKER_HUB_TOKEN 环境变量传。"
        )
    raise SystemExit(f"[错误] {cfg_path} 里没有 docker.io 的凭据，先执行 docker login")


def render(text: str) -> str:
    """把 README 里指向仓库的相对路径换成绝对 URL。

    Docker Hub 不解析相对链接：`![](docs/console.png)` 在 Hub 页面上是坏图，
    `[LICENSE](LICENSE)` 点不动。GitHub 上又必须是相对路径才能在网页里相对跳转。
    所以仓库里存相对路径，只在推送时做一次替换——保持一份 README。
    """
    base_raw = f"https://raw.githubusercontent.com/{GH}/{BRANCH}/"
    base_blob = f"https://github.com/{GH}/blob/{BRANCH}/"

    def fix(target: str, base: str) -> str | None:
        if re.match(r"^[a-z][a-z0-9+.-]*://", target) or target.startswith(("#", "/", "mailto:")):
            return None                      # 外链、锚点、绝对路径都不动
        return base + target

    def do_image(m: re.Match) -> str:
        target = fix(m.group(2), base_raw)
        return m.group(0) if target is None else f"![{m.group(1)}]({target})"

    # 图片先走（要换成 raw 直链），剩下的相对链接再统一换 blob 页。
    # 链接用「](target)」而不是整串匹配，是为了照顾 `[![徽章](图)](LICENSE)`
    # 这种方括号套方括号的写法——按 alt 去匹配的话内层 ] 会把正则截断。
    text = re.sub(r"!\[([^\]]*)\]\(([^)\s]+)\)", do_image, text)

    def do_tail(m: re.Match) -> str:
        target = fix(m.group(1), base_blob)
        return m.group(0) if target is None else f"]({target})"

    text = re.sub(r"\]\(([^)\s]+)\)", do_tail, text)
    return text.strip() + "\n"


def fit_full(text: str) -> str:
    """把完整页压进 Hub 的 25000 **字节**上限。

    为什么不直接按字节硬切：切在句子中间会把页面截成半句话，下一行还可能是表格
    或代码块的一行——Hub 上就成了坏排版。所以只在**块与块之间**落刀，而且是切在
    「下一块的开头」，上一块永远完整；也不切在「常见问题」的提问下面，否则页面上
    只剩一句没有答案的标题。断点取最后一个不超限的，尽量把 25000 字节用满
    （只按 `##` 断会白扔几千字节，一整个大章节说没就没）。
    """
    if len(text.encode("utf-8")) <= FULL_MAX:
        return text

    budget = FULL_MAX - len(TAIL.encode("utf-8"))
    lines = text.splitlines(keepends=True)
    offs, acc = [], 0
    for ln in lines:
        offs.append(acc)
        acc += len(ln.encode("utf-8"))

    def starts_block(s: str) -> bool:
        """这一行是「一块新内容的开头」：标题、独占一行的加粗小标题、表格首行。

        README 的小节标题常用 `**xxx？**` 这种写法（常见问题都是），所以不能只
        认 `#`——否则一刀切在问题下面，Hub 上就剩一句没有答案的提问。
        """
        t = s.strip()
        return bool(re.match(r"^#{1,6} ", t)
                    or re.fullmatch(r"\*\*.+\*\*", t)
                    or t.startswith("|"))

    def last_break(pred) -> int | None:
        hit = None
        for i, ln in enumerate(lines):
            if offs[i] > budget:
                break
            if pred(ln, i):
                hit = i
        return hit

    # 首选：切在「下一块」的开头，上一块就是完整的
    cut = last_break(lambda ln, i: bool(ln.strip()) and starts_block(ln))
    if cut is None:                 # 退一步：段落之间（空行），至少不断句
        cut = last_break(lambda ln, i: not ln.strip())
    if cut:                          # 断点处收尾，后半篇换尾注
        return "".join(lines[:cut]).rstrip() + TAIL
    return text.encode("utf-8")[:budget].decode("utf-8", "ignore").rstrip() + TAIL


def short_description(path: Path) -> str:
    """读第一行并压到 100 字节以内。

    按字节裁，不按字符：Hub 的校验算 UTF-8 字节数，中文一个字顶三个，
    按字符数截到 100 会直接 400（description: Exceeded max number of
    bytes 100 - actual 118）。省略号本身也占 3 字节，得先留出来。
    """
    line = path.read_text(encoding="utf-8").strip().splitlines()[0].strip()
    raw = line.encode("utf-8")
    if len(raw) <= SHORT_MAX:
        return line
    keep = raw[: SHORT_MAX - len("…".encode())].decode("utf-8", "ignore")
    return keep.rstrip() + "…"


def _hub_login(user: str, secret: str) -> str:
    """用凭据换 Hub API 的 JWT。

    `docker login` 存下的是给 registry 用的 PAT，直接塞进 Basic 头打
    hub.docker.com/v2 会被判 401（2026-12 实测）。Hub 的 API 要先
    POST /v2/users/login/ 换 JWT，再用 `Authorization: JWT <token>`。
    PAT 本身可以当密码用，不需要账号明文密码。
    """
    body = json.dumps({"username": user, "password": secret}).encode("utf-8")
    req = urllib.request.Request(f"{HUB_V2}/users/login/", data=body,
                                 method="POST")
    req.add_header("Content-Type", "application/json")
    with urllib.request.urlopen(req, timeout=30) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    token = str(data.get("token") or "")
    if not token:
        raise RuntimeError("登录响应里没有 token")
    return token


def _patch(url: str, body: bytes, auth: str) -> tuple[int, str]:
    req = urllib.request.Request(url, data=body, method="PATCH")
    req.add_header("Content-Type", "application/json")
    req.add_header("Authorization", auth)
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            return resp.status, ""
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8", "replace")[:400]
    except urllib.error.URLError as exc:
        raise SystemExit(f"[失败] 连不上 Docker Hub：{exc.reason}")


def push(repo: str, desc: str, full: str) -> None:
    user, secret = _credentials()
    url = f"{HUB_API}/{repo}/"
    body = json.dumps({"description": desc,
                       "full_description": full}).encode("utf-8")

    attempts: list[str] = []
    try:
        jwt = _hub_login(user, secret)
        attempts += [f"JWT {jwt}", f"Bearer {jwt}"]
    except Exception as e:      # noqa: BLE001 - 换不到就退回老办法
        print(f"[warn] 换 Hub 令牌失败（{e}），改用 Basic 鉴权尝试")
    attempts.append("Basic " + base64.b64encode(
        f"{user}:{secret}".encode()).decode())

    code, detail = 0, ""
    for auth in attempts:
        code, detail = _patch(url, body, auth)
        if code in (200, 201, 202):
            return
        if code not in (401, 403):      # 4xx/5xx 跟鉴权无关，换头也没用
            break
    hint = ""
    if code in (401, 403):
        hint = ("（令牌失效或没有该仓库的写权限：重新 docker login，"
                "或用 DOCKER_HUB_USER / DOCKER_HUB_TOKEN 传一个 Read+Write+Delete 的 PAT）")
    raise SystemExit(f"[失败] Hub 返回 {code}{hint}：{detail}")


def main() -> int:
    here = Path(__file__).resolve().parent
    root = here.parent
    ap = argparse.ArgumentParser(description="同步 README 到 Docker Hub 仓库页")
    ap.add_argument("--repo", default=os.environ.get("DOCKER_REPO", GH))
    ap.add_argument("--readme", default=str(root / "README.md"))
    ap.add_argument("--short", default=str(here / "hub-short.txt"))
    ap.add_argument("--dry-run", action="store_true", help="只渲染并打印摘要")
    args = ap.parse_args()

    readme = Path(args.readme)
    if not readme.exists():
        raise SystemExit(f"[错误] 读不到 {readme}")
    desc = short_description(Path(args.short))
    full = render(readme.read_text(encoding="utf-8"))
    fitted = fit_full(full)

    print(f"==> Hub 仓库页 {args.repo}")
    print(f"    短描述  {desc}（{len(desc.encode('utf-8'))} 字节 / {len(desc)} 字）")
    print(f"    完整页  {len(full)} 字符 / {len(full.encode('utf-8'))} 字节 / "
          f"{full.count(chr(10)) + 1} 行（上限 {FULL_MAX} 字节）")
    if fitted != full:
        print(f"    ⚠ 超上限，已截到 {len(fitted.encode('utf-8'))} 字节，"
              f"尾部换成指向 GitHub 与官网的尾注（Hub 上看到的是节选）")

    if args.dry_run:
        bad = [ln for ln in full.splitlines()
               if re.search(r"\]\((?!https?://|#|mailto:)[^)]+\)", ln)]
        print(f"    相对链接剩 {len(bad)} 处"
              + ("：" if bad else "（都换成了绝对 URL）"))
        for ln in bad[:5]:
            print("      " + ln.strip()[:110])
        return 0

    push(args.repo, desc, fitted)
    print(f"    已更新 https://hub.docker.com/r/{args.repo}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
