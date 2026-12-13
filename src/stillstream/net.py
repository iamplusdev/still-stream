# -*- coding: utf-8 -*-
"""HTTP 传输层：优先 curl_cffi（真实 TLS 指纹），不可用时退回 requests。

为什么要 curl_cffi：PC 通道的 play/v1/* 虽然只校验一个可伪造的 xm-sign，
但网关仍会看 TLS/JA3。requests 的默认指纹在长批量下更容易被限流。

**两套超时**：JSON 接口（取地址）默认 12 秒，音频流用 `[net] timeout`（30 秒）。
两者都是 curl 的「低速超时」（连续 N 秒不足 1 字节/秒），但合理的量级差一个
数量级——接口正常 TTFB <1 秒，音频流却真的会慢慢传。
"""
from __future__ import annotations

import os
import re
import time
from typing import Any

import requests

from . import platform
from .errors import ApiError, NetworkError

try:                                  # 可选依赖
    from curl_cffi import requests as cffi_requests
    from curl_cffi.curl import CurlError
    from curl_cffi.requests.exceptions import RequestException as CffiError
    _HAS_CFFI = True
    _CFFI_ERRORS: tuple = (CurlError, CffiError)
except ImportError:                   # pragma: no cover - 取决于环境
    cffi_requests = None
    CurlError = ()
    CffiError = ()
    _HAS_CFFI = False
    _CFFI_ERRORS = ()

# 传输层能抛出来的东西。curl_cffi 的异常**不继承** requests 的异常体系，
# 所以两套都得列上；漏掉任何一个，那类网络错误就会以裸异常的形式冒到最外层，
# 上层按 `XmdError` 分流的重试/降级逻辑全部失效（见 download() 里的说明）。
TRANSPORT_ERRORS: tuple = (requests.RequestException,) + _CFFI_ERRORS

# curl 的 CURLE_OPERATION_TIMEDOUT。curl_cffi 把 timeout 实现成「低速超时」，
# 所以卡住时报的是 (28) Operation too slow 而不是常见的 read timeout。
_CURL_TIMEOUT = 28

# 取地址的 JSON 接口用多长的超时（秒）。
#
# `[net] timeout` 是给音频流的：大文件慢慢传不会触发，真卡住才等 30 秒。
# 拿它去等一个 JSON 接口是纯亏——正常 TTFB <1 秒，真挂了也是这个数，
# 于是「通道断了」这件事被拖到 30 秒才暴露：2026-12 那次连续 6 集超时，
# 日志里就是六行一模一样的「30 秒无数据」，白等三分钟才看出不对。
#
# 12 秒仍然宽松（一次慢响应不至于误杀），但又不会让故障隐身。
DEFAULT_API_TIMEOUT = 12.0

# 同一个文件在一轮里最多续传几次（总请求数 = 1 + 这个数）。
#
# 有的 CDN 边缘节点按连接体积掐断（实测 2026-12：正好 8 MiB），10 MB 的集
# 要两条连接、30 MB 的要四条，一集 76 MB 的有声书要十条。24 次 × 8 MiB ≈
# 192 MiB 足够覆盖；而它对「对端不认 Range」那种情况不起作用——那种靠
# download() 里的「连续两次没进展就收手」来兜。真正的护栏是后者，
# 这个数只是防「对端每次只给 1 字节」那种空转。
_MAX_RESUMES = 24

# 续传前的退避（秒，线性递增，封顶 5 秒）。断流多半是瞬时拥塞，
# 立刻重连往往落回同一个已经过载的节点。
_RESUME_BACKOFF = 0.8


def env_proxies() -> dict[str, str]:
    """环境变量里配的代理。

    为什么要单独拎出来：requests 与 curl_cffi 默认 `trust_env=True`，代理是
    **静默**生效的——配置里看不到、日志里也没写，但整条链路都从它过。而常见
    的 HTTP 缓存代理会做两件正好毁掉下载的事：把 `Range` 请求头吃掉（回整份
    200），以及按固定体积（实测 8 MiB）截断响应。线上那句「续传两次都没多出
    字节，对端可能不认断点」十有八九就是它。
    """
    out: dict[str, str] = {}
    for key in ("http_proxy", "https_proxy", "all_proxy"):
        for name in (key, key.upper()):
            value = os.environ.get(name)
            if value:
                # 统一按小写键收：Windows 的环境变量不分大小写，`HTTPS_PROXY`
                # 设进去、`https_proxy` 也能读出来，按读到的名字记会和平台相关。
                out[key] = value
                break
    return out


def _proxy_hint() -> str:
    """出错时补一句「你这儿配了代理」，省得人在服务端和自己之间瞎猜。"""
    proxies = env_proxies()
    if not proxies:
        return ""
    name, value = next(iter(proxies.items()))
    return f"；环境里配了 {name}={value}，经代理时 Range 常被吃掉，先试着绕过它"


def _size(n: int) -> str:
    """字节数说成人话。日志里 `8388608` 没人愿意自己换算。"""
    if not n:
        return "0 B"
    if n < 1024:
        return f"{n} B"
    kb = n / 1024
    if kb < 1024:
        return f"{kb:.0f} KB" if kb >= 10 else f"{kb:.1f} KB"
    return f"{kb / 1024:.1f} MB"


def _incomplete(url: str, written: int, total: int,
                err: BaseException | None, stalls: int,
                no_resume: bool = False) -> str:
    """下载没下完时的报错文案：差多少、为什么、还能不能救。"""
    if total:
        got = (f"已收 {_size(written)} / {_size(total)}，"
               f"还差 {_size(max(total - written, 0))}")
    else:
        got = f"已收 {_size(written)}（对端没说总长）"
    if no_resume:
        # 最有价值的一句：带 Range 去问，对端回的是 200。这说明断点在它眼里
        # 根本不存在（对象存储不会这样，多半是中间的缓存代理把 Range 吃掉
        # 了），此时「再重试几次」和「删掉 .part 重下」都不会改变结局。
        why = ("对端不认断点（带 Range 去问，回的是 200 从头给），"
               "已清断点整份重下一次仍未完成")
    elif stalls >= 2:
        why = "续传两次都没多出字节，对端可能不认断点"
    elif err is not None:
        why = _describe(err)
        # 「差多少」上面已经按响应头算过了，别在同一条日志里说两遍
        if why.startswith("对端提前关闭了连接"):
            why = "对端提前关闭了连接"
    else:
        why = "对端提前收工"
    tail = ("；断点已留，换一条地址仍能续" + _proxy_hint() if no_resume
            else "；断点已保留，下一轮接着下" if written else "")
    return f"下载中断（{got}）：{why}{tail}"


def resolve_api_timeout(timeout: float, api_timeout: float | None) -> float:
    """取地址接口该等多久。

    显式值优先；`0`/空 = 自动，取 `min(音频流超时, 12)`——用户把 `timeout`
    调到 8 秒时，接口不该反而等得更久。设置页、`doctor`、`HttpClient` 三处
    共用这一个口径，免得页面上显示的「生效值」和真正打出去的超时不一致。
    """
    try:
        if api_timeout and float(api_timeout) > 0:
            return float(api_timeout)
        return min(float(timeout), DEFAULT_API_TIMEOUT)
    except (TypeError, ValueError):
        return DEFAULT_API_TIMEOUT


def _is_timeout(e: BaseException) -> bool:
    code = getattr(e, "code", None)
    try:
        if code is not None and int(code) == _CURL_TIMEOUT:
            return True
    except (TypeError, ValueError):
        pass
    return type(e).__name__ in ("Timeout", "ReadTimeout", "ConnectTimeout")


def _describe(e: BaseException) -> str:
    """把 curl / requests 的原话压成一句能看懂的话。

    原文长这样：`Failed to perform, curl: (28) Operation too slow. Less than
    1 bytes/sec transferred the last 30 seconds`——用户看到只会以为程序坏了。

    还有一类更糟的：requests 把底层原因塞进 `args` 元组，`str(e)` 出来是
    `("Connection broken: IncompleteRead(0 bytes read, 2127750 more expected)", ...)`
    ——一行里两个括号两份原文，日志里全是噪声。这里剥掉外层、把
    `IncompleteRead` 换成「还差多少」。
    """
    if _is_timeout(e):
        return "超时（对端长时间没有数据；[net] timeout 嫌短可调大）"
    text = str(e).strip()
    args = getattr(e, "args", ())
    if text.startswith("(") and args and isinstance(args[0], str):
        text = args[0]
    text = text.replace("Connection broken: ", "")
    m = re.search(r"IncompleteRead\((\d+) bytes read, (\d+) more expected\)",
                  text)
    if m:
        return f"对端提前关闭了连接（还差 {_size(int(m.group(2)))}）"
    if re.search(r"IncompleteRead\(", text):
        return "对端提前关闭了连接"
    return (text.splitlines()[0] if text else type(e).__name__)[:160]


def _short(url: str) -> str:
    """URL 只留路径：查询串里有签名和 trackId，日志里没必要，也太长。"""
    return url.split("?", 1)[0]


def _query_keys(url: str) -> list[str]:
    """只取查询串的**参数名**。

    签名的值本身就是凭据（`auth_key=...`），不能进日志；但「有没有参数」
    「参数叫什么」正是判断 403 的关键：Tengine 说 `missing necessary arg`
    时，先要看地址里到底带没带。
    """
    qs = url.partition("?")[2]
    return [kv.split("=", 1)[0] for kv in qs.split("&") if kv]


def _content_total(resp: Any, existing: int, status: int) -> int:
    """服务端声明的**整个文件**有多少字节；判断不出来返回 0。

    206 的 `Content-Length` 只是这一段（`bytes 40000-102399/102400`），
    绝对总数在 `Content-Range` 的斜杠后面；没有 `Content-Range` 时才拿
    `Content-Length + 已有字节` 凑。分块传输两个头都没有，返回 0——这时
    调用方**没有**能力判断完整性，只能拿接口报的尺寸当参考。
    """
    headers = getattr(resp, "headers", None) or {}
    if status == 206:
        m = re.search(r"/\s*(\d+)\s*$",
                      str(headers.get("Content-Range") or ""))
        if m:
            return int(m.group(1))
    raw = str(headers.get("Content-Length") or "").strip()
    if raw.isdigit():
        return int(raw) + (existing if status == 206 else 0)
    return 0


def _download_error(url: str, resp: Any) -> NetworkError:
    """把 HTTP 4xx 的原因说清楚，而不是只留一句 `HTTP 403`。

    audiopay CDN 前面是 Tengine，鉴权失败时会把原因直接写进
    `X-TENGINE-ERROR` 响应头：

        auth failed - expired           地址过期，重取一次就好
        auth failed - missing ... arg   地址被截断 / 拼接错了
        auth failed - invalid ...       签名对不上（多半是 UA/指纹不一致）

    这四种以前在日志里都长得一样，只能靠猜。带上它，一行日志就能定位。
    """
    head = f"HTTP {resp.status_code} 下载失败：{_short(url)}"
    extra: list[str] = []
    keys = _query_keys(url)
    extra.append("参数 " + ",".join(keys[:4]) if keys else "地址不带鉴权参数")
    try:
        teng = resp.headers.get("X-TENGINE-ERROR") or ""
    except Exception:              # noqa: BLE001 - 假响应/流式响应没有 headers
        teng = ""
    if teng:
        extra.append(f"CDN: {teng}")
    return NetworkError(f"{head}（{'；'.join(extra)}）", status=resp.status_code)


class HttpClient:
    def __init__(self, impersonate: str = "chrome146", timeout: int = 30,
                 api_timeout: float | None = None):
        self._impersonate = impersonate if _HAS_CFFI else ""
        # 音频流/大响应用的慢速超时。
        self._timeout = timeout
        # 取地址接口用的超时。0 / None = 自动：min(timeout, DEFAULT_API_TIMEOUT)
        # ——用户把 timeout 调到 10 秒时，接口不该反而等得更久。
        self._api_timeout = resolve_api_timeout(timeout, api_timeout)
        self._session = None
        self._degraded = not _HAS_CFFI or not self._impersonate
        # 实际打出去的 HTTP 次数（含音频流）。限额是按「集」算的，
        # 但一集要 2~3 个请求，所以报出真实数才能判断离风控线有多远。
        self.request_count = 0

    # ---- 内部 ----
    def _session_or_none(self):
        if not self._impersonate:
            return None
        if self._session is None:
            try:
                self._session = cffi_requests.Session(impersonate=self._impersonate)
            except Exception:                       # 版本不支持该指纹名
                try:
                    self._session = cffi_requests.Session(impersonate="chrome124")
                except Exception:
                    self._session = None
                    self._impersonate = ""
                    self._degraded = True
        return self._session

    def get(self, url: str, params: dict | None = None,
            headers: dict | None = None, *, stream: bool = False,
            timeout: float | None = None):
        """发一次 GET。`timeout` 不传就用音频流那档（30 秒）——取地址走
        `get_json`，它自己换成接口那档。
        """
        timeout = self._timeout if timeout is None else float(timeout)
        headers = dict(headers or {})
        self.request_count += 1
        session = self._session_or_none()
        if session is not None:
            try:
                return session.get(url, params=params or {}, headers=headers,
                                   timeout=timeout, stream=stream)
            except TRANSPORT_ERRORS as e:
                if _is_timeout(e):
                    # 超时不是 TLS 指纹的问题：同一条 URL 换 requests 只会再等
                    # 一个 timeout，还多打一次请求（多烧一份配额）。直接报上去，
                    # 让降级链去换下一个地址，或者让这一集算失败继续下一集。
                    raise NetworkError(
                        f"请求超时（{timeout:g} 秒无数据）：{_short(url)}"
                    ) from e
                print(f"[warn] curl_cffi 请求失败，改用 requests 兜底: {_describe(e)}")
                self._session = None
        headers.setdefault("User-Agent", platform.UA)
        try:
            return requests.get(url, params=params or {}, headers=headers,
                                timeout=timeout, stream=stream)
        except requests.RequestException as e:
            raise NetworkError(f"请求失败（{_short(url)}）：{_describe(e)}") from e

    def get_json(self, url: str, params: dict | None = None,
                 headers: dict | None = None) -> dict[str, Any]:
        # 接口用短超时：它是「有没有响应」的探测，不是大文件传输。
        resp = self.get(url, params, headers, timeout=self._api_timeout)
        if resp.status_code >= 400:
            raise ApiError(
                f"HTTP {resp.status_code}：{url} —— {resp.text[:200]!r}",
                ret=resp.status_code, retryable=resp.status_code >= 500,
            )
        try:
            return resp.json()
        except ValueError as e:
            raise ApiError(
                f"响应不是 JSON：{url} —— {resp.text[:200]!r}",
                ret=None, retryable=True,
            ) from e

    def download(self, url: str, dest, headers: dict | None = None,
                 chunk: int = 256 * 1024) -> tuple[int, int]:
        """流式下载到 dest，带 `.part` 断点续传与**同一轮内**的续传重试。

        返回 `(落地字节数, 服务端声明的文件总长)`；总长判不出来（分块传输）
        时为 0，表示**没法证明完整**。

        为什么要在同一轮里续传：有的 CDN 边缘节点按**连接体积**掐断——2026-12
        实测正好断在 8 MiB（8388608 字节）报 `Connection broken:
        IncompleteRead`，而文件是 10.03 MiB。那既不是这一集坏了，也不是通道
        挂了，只是这条连接被截断；带上 `Range` 换一条连接就能把剩下的拿完。
        以前续传只发生在「下一轮」，于是这一轮直接记失败、扣次数，三轮之后
        被「累计失败 3 次，跳过」永久挡在门外——用户看到的就是「重试也下不下来」。

        循环的护栏是「有没有前进」：连续两次一个字节都没多出来（对端不认
        Range、或者每次都从 0 重来），就不再空转，老老实实报错。

        对端不认 Range 时（带 Range 去问，回的是整份 200），那一趟下载本身
        就是「清断点整份重下」——`mode` 取 `wb`，`.part` 被截断重写。所以不要
        因为它「从 0 重来」就判它没进展再重试一次：只给这一趟机会，下完就成，
        下不完就是这个地址拿不全，再问也只会重给同一个前缀。以前这里会连续
        重来三趟（每趟白读 8 MiB），日志里那句「续传两次都没多出字节，对端
        可能不认断点」就是它。
        """
        from pathlib import Path

        dest = Path(dest)
        part = dest.with_name(dest.name + ".part")
        part.parent.mkdir(parents=True, exist_ok=True)

        total = 0            # 服务端声明的整个文件长度（跨尝试沿用）
        best = 0             # 历次尝试收到的最大字节数，用来判断有没有前进
        stalls = 0           # 连续几次续传一个字节都没多出来
        err: Exception | None = None
        written = 0          # 最近一次尝试结束时的落地字节数
        no_resume = False    # 对端不认断点：带 Range 去问，回的是整份 200

        for attempt in range(_MAX_RESUMES + 1):
            existing = part.stat().st_size if part.exists() else 0
            req_headers = dict(headers or {})
            if existing:
                req_headers["Range"] = f"bytes={existing}-"

            # 这一句抛 NetworkError 时直接往上走：连建连都没成功，
            # 换第二条连接只是再失败一次（死链要按次计数）。
            resp = self.get(url, headers=req_headers, stream=True)
            status = resp.status_code
            if status == 416 and existing:
                # 断点落在文件末尾之外：要么真下完了，要么**对端手里的文件
                # 比它自己声明的短**。后者绝不能当成功——半截文件入库比失败
                # 更难查（播放时才发现，而且再也不会被重下）。
                if total and existing < total:
                    raise NetworkError(
                        f"服务端只给到 {_size(existing)}、声明 {_size(total)}："
                        f"{_short(url)}", partial=existing)
                part.replace(dest)
                return existing, total or existing
            if status >= 400:
                raise _download_error(url, resp)
            if existing and status != 206:
                # 对端没接受 Range：回 200，从第 0 字节整份重给。断点在它眼里
                # 不存在，所以这一趟本身就是「清断点整份重下」——下面的 mode
                # 会取 wb，把 .part 截断重写。只给它这一次机会：下完就成，下
                # 不完就是这个地址拿不全，再问也只会重给同一个前缀。
                no_resume = True
                print(f"[续传] 对端不认断点（Range 回 {status}）："
                      f"这一趟就整份重下，不再带断点")

            seg_total = _content_total(resp, existing, status)
            if seg_total:
                total = seg_total
            # 服务端忽略 Range 时返回 200，此时必须从 0 重写，不能追加
            resume = bool(existing) and status == 206
            mode = "ab" if resume else "wb"
            written = existing if resume else 0
            err = None
            with open(part, mode) as fh:
                try:
                    for block in resp.iter_content(chunk_size=chunk):
                        if not block:
                            continue
                        fh.write(block)
                        written += len(block)
                except TRANSPORT_ERRORS as e:
                    err = e

            # 正常收尾也要核对：对端可能「无异常」地提前收工（少给一截）。
            # 少的那部分以前会当成「下完了」直接入库——残缺文件混进媒体库
            # 才最难查，所以这里同样走续传，而不是放过。
            # 反过来，最后一个分块收完、连接才断的，字节数已经够了：不能因为
            # 那句异常把一份完整的文件判死（重下反而是白烧配额）。
            if (written >= total > 0
                    or (err is None and not (total and written < total))):
                part.replace(dest)
                return written, total

            # 没下完：先看这一趟到底有没有往前走
            if written > best:
                best = written
                stalls = 0
            else:
                stalls += 1
            # 断点在这个地址上已经无效（对端回 200 从头给），刚才那一趟就是
            # 整份重下：到此为止，别再发请求。
            if no_resume:
                break
            if attempt >= _MAX_RESUMES or stalls >= 2:
                raise NetworkError(
                    _incomplete(url, written, total, err, stalls, no_resume),
                    partial=written, no_resume=no_resume) from err
            print(f"[续传] {_size(written)}/{_size(total) if total else '?'}，"
                  f"第 {attempt + 1} 次从断点接着下")
            time.sleep(min(_RESUME_BACKOFF * (attempt + 1), 5.0))

        # 走到这儿只有一种情况：没下完，并且再试也是同一个结果。
        raise NetworkError(
            _incomplete(url, max(best, written), total, err, stalls, no_resume),
            partial=max(best, written), no_resume=no_resume)

    @property
    def tls_fingerprint(self) -> str:
        return "requests(默认)" if self._degraded else f"curl_cffi({self._impersonate})"

    @property
    def api_timeout(self) -> float:
        """取地址接口那档超时（秒）。诊断输出用。"""
        return self._api_timeout
