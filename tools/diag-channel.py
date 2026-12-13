# -*- coding: utf-8 -*-
"""一次性诊断：付费集取地址的三条通道，各自返回什么。

起因：0.2.4 把付费集改走 mobile 域的 download/v2，但实测仍是 1001，
而章节清单（同在 mobile 域、只是不要签名）却是通的。差在哪里需要看原始
响应——`_client_download` 内部会把失败吞掉再退兜底，日志里什么都看不到。

用法（宿主机上，容器名默认 still-stream）：

    docker cp tools/diag-channel.py still-stream:/tmp/diag.py
    docker exec still-stream python /tmp/diag.py [专辑ID]

只读：不写任务库、不改状态，只发三四个请求。
"""
from __future__ import annotations

import sys
import time

from stillstream import platform
from stillstream.adapters.source_pc import PcSource, fake_xm_sign
from stillstream.config import load_config
from stillstream.net import HttpClient
from stillstream.store import Store

ALBUM = sys.argv[1] if len(sys.argv) > 1 else "63601691"

# Electron 默认 UA 的形状：<name>/<version> Chrome/<v> Electron/<v>）。
# 客户端的 name/version 来自它自己的 package.json（ximalaya 4.0.15，
# 与 Cookie 里 `1&_device=win32&<uuid>&4.0.15` 自报的版本对得上）。
CLIENT_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
             "(KHTML, like Gecko) ximalaya/4.0.15 Chrome/126.0.6478.234 "
             "Electron/31.7.7 Safari/537.36")

cfg = load_config(None)
tls = cfg.impersonate or "requests（无 TLS 指纹）"
print(f"配置 {cfg.source_path}   level={cfg.level}   传输={tls}")

with Store(cfg.data_dir / "tasks.db") as st:
    rows = st.pending(ALBUM, limit=1)
if not rows:
    sys.exit(f"专辑 {ALBUM} 没有待下章节（先在控制台同步一次）")
row = rows[0]
print(f"待下第一集 {row.track_id}  {row.title}  (idx={row.idx})")

http = HttpClient(cfg.impersonate, cfg.timeout, cfg.api_timeout)


def _hit_download(src, track_id: str, *, device: str, signed: bool) -> str:
    """打一次 download/v2，返回一行人话结论。"""
    url = platform.CLIENT_DOWNLOAD_URL.format(track_id=track_id,
                                              ts=int(time.time() * 1000))
    params = {"trackId": track_id, "device": device,
              "trackQualityLevel": str(cfg.level)}
    headers = src._headers(platform.SOUND_URL.format(track_id=track_id),
                           platform.MOBILE_BASE, with_sign=False)
    # signed=True 用真签名器（baseInfo 那套），False 用网页 play/v1 的假签名
    headers["xm-sign"] = (src._signer.sign() if signed
                          else fake_xm_sign())
    try:
        body = http.get_json(url, params, headers)
    except Exception as e:                                # noqa: BLE001
        return f"异常 {type(e).__name__}: {str(e)[:120]}"
    data = body.get("data") or {}
    raw = str(data.get("downloadAacUrl") or "")
    return (f"ret={body.get('ret')} msg={body.get('msg')!r} "
            f"isAuthorized={data.get('isAuthorized')} "
            f"size={data.get('downloadAacSize')} "
            f"url={'有' if raw else '空'}")


with PcSource(cfg, http=http) as src:
    print(f"Cookie {len(src._cookie_header)} 字符")

    # 0) 先把 cookie 拆开看：名字、长度、非法字符。
    #    mobile 域说「未登录」而 PC 域说「有权限」，多半是这份 Cookie 在
    #    mobile 域眼里是坏的——最常见的原因是要么缺登录票据，要么值里带
    #    换行/空格把后面的项一起吃掉了。
    print("\n[0] Cookie 分解")
    names = []
    for part in src._cookie_header.split(";"):
        part = part.strip()
        if not part:
            continue
        name, _, value = part.partition("=")
        names.append(name)
        print(f"    {name:<16} {len(value):>3} 字符  {value[:42]}")
    for ch, label in (("\n", "换行"), ("\r", "回车"), ("\t", "制表符")):
        if ch in src._cookie_header:
            print(f"    [!] Cookie 里含{label}——HTTP 头会被截断，服务端读不到后面的项")
    missing = {"1&_token", "1&_device"} - set(names)
    if missing:
        print(f"    [!] 缺少 {' / '.join(sorted(missing))}——这一定登不上")

    # 1) download/v2 的四种组合：device 取值 × 签名口径。
    #    网页口径的签名（fake）配 device=win32 是当前实现；若只有别的组合通，
    #    说明服务端认的是「device 与签名来自同一个端」。
    print("\n[1] download/v2   mobile 域，四种组合")
    combos = [("win32", True, "当前实现（客户端 device + 真签名）"),
              ("win32", False, "客户端 device + 网页假签名"),
              ("win", True, "网页 device + 真签名"),
              ("android", True, "App device + 真签名")]
    for dev, signed, label in combos:
        tag = f"device={dev:<8} sign={'真' if signed else '假'}"
        print(f"    {tag}  {_hit_download(src, row.track_id, device=dev, signed=signed)}")
        print(f"    {' ' * len(tag)}  ← {label}")

    # 2) 网页域权限探针
    print("\n[2] play/v1/audio   PC 网页域 / 带 xm-sign")
    try:
        print(f"    canPlay={src._check_play_authority(row.track_id)}")
    except Exception as e:                                # noqa: BLE001
        print(f"    异常 {type(e).__name__}: {str(e)[:200]}")

    # 3) 章节清单：已知能通，作对照组
    print("\n[3] batchDownload   mobile 域 / device=android / 不带 xm-sign（对照）")
    try:
        body = http.get_json(
            platform.CLIENT_ALBUM_URL,
            {"albumId": ALBUM, "device": "android", "isAsc": "true",
             "pageId": "1", "pageSize": "1",
             "trackQualityLevel": str(cfg.level),
             "ts": str(int(time.time() * 1000))},
            src._headers(platform.SOUND_URL.format(track_id=ALBUM),
                         platform.MOBILE_BASE, with_sign=False))
        print(f"    ret={body.get('ret')}  msg={body.get('msg')}")
    except Exception as e:                                # noqa: BLE001
        print(f"    异常 {type(e).__name__}: {str(e)[:200]}")

    # 4) 精简 cookie：只留登录四件套。
    #    WAF 的会话 cookie（HWWAFSESID / HWWAFSESTIME）绑定 IP 与 UA，换热点后
    #    往往失效并连带把整条 Cookie 判成匿名；v1 那个值里还带空格，能在 HTTP
    #    头里把后半段（正好是 1&_token）切坏。两组都去掉再试一次。
    print("\n[4] 精简 cookie（只留 1&_device / 1&_token / 1_l_flag / 1&remember_me）")
    keep = {"1&_device", "1&_token", "1_l_flag", "1&remember_me"}
    kept = [p.strip() for p in src._cookie_header.split(";")
            if p.strip() and p.strip().split("=", 1)[0] in keep]
    slim = "; ".join(kept)
    print(f"    留下 {len(kept)} 项 / {len(slim)} 字符")
    for name in sorted(keep):
        print(f"    {'有' if any(k.startswith(name + '=') for k in kept) else '缺'}  {name}")
    original = src._cookie_header
    src._cookie_header = slim
    print(f"    download/v2 device=win32  "
          f"{_hit_download(src, row.track_id, device='win32', signed=True)}")
    try:
        body = http.get_json(
            platform.CLIENT_ALBUM_URL,
            {"albumId": ALBUM, "device": "android", "isAsc": "true",
             "pageId": "1", "pageSize": "1",
             "trackQualityLevel": str(cfg.level),
             "ts": str(int(time.time() * 1000))},
            src._headers(platform.SOUND_URL.format(track_id=ALBUM),
                         platform.MOBILE_BASE, with_sign=False))
        print(f"    batchDownload             ret={body.get('ret')} msg={body.get('msg')}")
    except Exception as e:                                # noqa: BLE001
        print(f"    batchDownload             异常 {type(e).__name__}: {str(e)[:120]}")
    src._cookie_header = original

    # 5) UA 对照：桌面包的 UA 是 Electron 口径，我们打出去的是 Chrome。
    #    mobile 域若校验「UA 与 device=win32 是否同源」，这里能看出来。
    print("\n[5] UA 对照（download/v2 / device=win32 / 真签名）")
    from stillstream import platform as _p
    for label, ua in (("浏览器 UA", _p.UA), ("客户端 UA", CLIENT_UA)):
        url = platform.CLIENT_DOWNLOAD_URL.format(
            track_id=row.track_id, ts=int(time.time() * 1000))
        params = {"trackId": row.track_id, "device": "win32",
                  "trackQualityLevel": str(cfg.level)}
        headers = src._headers(platform.SOUND_URL.format(track_id=row.track_id),
                               platform.MOBILE_BASE, with_sign=False)
        headers["User-Agent"] = ua
        headers["xm-sign"] = src._signer.sign()
        try:
            body = http.get_json(url, params, headers)
            data = body.get("data") or {}
            got = "有" if data.get("downloadAacUrl") else "空"
            print(f"    {label:<8} ret={body.get('ret')} msg={body.get('msg')!r} url={got}")
        except Exception as e:                            # noqa: BLE001
            print(f"    {label:<8} 异常 {type(e).__name__}: {str(e)[:100]}")

print(f"\n本次共发 {http.request_count} 个请求")

