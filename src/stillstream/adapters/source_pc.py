# -*- coding: utf-8 -*-
"""PC 桌面端音源：曲目列表 + 权限校验 + 音质/播放地址。

链路（与官方 PC 客户端一致）：
  1. 曲目列表  pc.ximalaya.com/simple-revision-for-pc/play/v1/show
  2. 音质地址  mobile.ximalaya.com/mobile-playpage/playpage/track/quality/{id}/{ts}
     - 免费集：playPathDto 直接给明文地址（最高一般是 MP3_128）
     - 付费/VIP 集：playPathDto 只有 size，地址要走签名链路
  3. 付费首选  mobile.ximalaya.com/mobile/download/v2/track/{id}/ts-{ms}
     官方客户端自己的下载接口，一次请求给地址（device=win32 + xm-sign）
  4. 付费兜底  .../track/v3/baseInfo?device=win&trackQualityLevel=N  → WinEcbDecoder
     以及权限校验 pc.ximalaya.com/simple-revision-for-pc/play/v1/audio

关键点：
- play/v1/* 的 xm-sign 只需「毫秒时间戳&16位hex」，无需真实设备指纹；
  只有付费链路（download/v2、baseInfo）才需要 PySignProvider 上报。
- **风控按通道算，不按账号算**：2026-12 实测同账号「浏览器全站 1001、官方
  PC 客户端和 App 正常」。所以付费集先走 download/v2（mobile 域，与 App 同
  策略），baseInfo（网页域）只作兜底——顺序颠倒的话网页一被限就整轮不动。
- 音质选择必须按 type(「编码_码率」) 排序，不能取服务端返回的第一个。

接口口径移植自 Ximalaya-Downloader-Next（AGPL-3.0）adapters/source_pc.py；
download/v2 口径读自官方客户端 4.0.15 的 app.asar。
"""
from __future__ import annotations

import secrets
import time
from dataclasses import dataclass, field

from .. import platform
from ..domain.models import Album, AlbumTrack, PlayUrl, Quality, Track, type_score
from ..errors import ApiError, AuthError, ConfigError, DecodeError, \
    NetworkError, RiskControlError, SignError, XmdError
from ..net import HttpClient
from .catalog import _dig
from .cookies import is_logged_in, load_cookies_from_config, to_header
from .decoder import WinEcbDecoder
from .sign_py import PySignProvider

_MAX_PAGES = 2000
_PAGE_SLEEP = 0.3
_AUTH_RETS = {927}

# 取地址请求（track/quality、download/v2、play/v1/audio、baseInfo）的重试。
#
# 这些接口是**只读幂等**的：重发一次不会多买一份、不会改状态，代价只有几百
# 毫秒。而一次 30 秒超时就把这一集判成失败，换来的是一轮空等 + 一集记成
# 「失败」——2026-12 实测第 25 集起连续六集因为一次通道抽风被判死。
#
# 只补一次，且只在超时/断连时补：两次都不回来说明通道真没响应，再来第三次
# 只是把 30 秒变 90 秒（超时本身是 30 秒的低速超时，不是整集总时长）。
# 连撞几集的收工交给 runner 的 `MAX_NET_STREAK`。
_ADDR_RETRIES = 1
_ADDR_BACKOFF = 1.5

# download/v2 的 trackQualityLevel 口径：官方客户端里是 [24,64,128,256].indexOf()
# 的下标，跟 baseInfo 的 level 同一套（0 最低、3 最高）。
_LEVEL_BITRATE = {0: 24, 1: 64, 2: 128, 3: 256}

# playPathDto 字段 → 音质类型 / 大小字段。
# 不映射 downloadPath / downloadAacPath：它们是「下载专用」地址，会 302 到
# IP:port 直连，走代理时易 502；playPathAacV224 已提供同码率 M4A_24。
# 不映射 originPlayPath：码率未知，会被选质误判为最低档。
PLAY_PATH_FIELDS = (
    ("playPathAacV164", "M4A_64", "aacV164Size"),
    ("playPath64", "MP3_64", "mp364Size"),
    ("playPathHq", "MP3_128", "hqSize"),
    ("playPathAacV224", "M4A_24", "aacV224Size"),
    ("playPath32", "MP3_32", "mp332Size"),
)


def fake_xm_sign() -> str:
    """play/v1/* 只校验格式：毫秒时间戳&16位随机 hex。"""
    return f"{int(time.time() * 1000)}&{secrets.token_hex(8)}"


def _raise_for_ret(ret, msg, *, authenticated: bool | None) -> None:
    text = str(msg or "")
    is_busy = ret == 1001 or (ret == 3005 and "系统繁忙" in text)
    if is_busy and authenticated is False:
        raise ApiError(f"未登录或匿名访问被拒（ret={ret} msg={msg}）。"
                       "请检查 Cookie 是否含登录 token。", ret=ret)
    if is_busy:
        raise RiskControlError(f"触发风控（ret={ret} msg={msg}）。", ret=ret,
                               msg=text)
    if ret in _AUTH_RETS:
        raise AuthError(f"无权访问该音频（ret={ret} msg={msg}）。")
    raise ApiError(f"未能获取播放信息（ret={ret} msg={msg}）。",
                   ret=ret, retryable=True)


@dataclass
class ProbeResult:
    """probe 的结果：免费明文地址 + 各 trackQualityLevel 下的付费档位。"""

    track_id: str
    title: str = ""
    free_urls: list[PlayUrl] = field(default_factory=list)
    free_raw: dict = field(default_factory=dict)
    paid: dict[int, list[PlayUrl]] = field(default_factory=dict)
    errors: dict[int, str] = field(default_factory=dict)

    @property
    def is_paid_only(self) -> bool:
        return not self.free_urls and bool(self.paid)


class PcSource:
    """PC 桌面端音源。只走 PC 通道，web 通道不实现。"""

    def __init__(self, cfg, http: HttpClient | None = None,
                 signer: PySignProvider | None = None):
        self._cfg = cfg
        self._http = http or HttpClient(cfg.impersonate, cfg.timeout,
                                        cfg.api_timeout)
        self._signer = signer or PySignProvider(
            device_info_path=(str(cfg.device_info_path())
                              if cfg.device_info_path() else None))
        self._win_decoder = WinEcbDecoder()
        self._cookies: list[dict] | None = None
        self._cookie_header = ""
        self._authenticated: bool | None = None
        # 章节清单里带的 downloadSize：{track_id: (level, size)}。
        # download/v2 不回大小，靠它补齐尺寸校验——没有它就只能「下完算数」，
        # CDN 返回错误体或截断流时会悄悄混进媒体库。
        self._sizes: dict[str, tuple[int, int]] = {}

    # ---- 生命周期 ----
    def open(self) -> "PcSource":
        self._cookies = load_cookies_from_config(self._cfg)
        self._cookie_header = to_header(self._cookies)
        self._authenticated = is_logged_in(self._cookies)
        if not self._authenticated:
            print("[warn] Cookie 中没有登录 token（1&_token），"
                  "PC 端接口可能被拒或返回空数据。")
        # 提前把设备指纹读进来（只读本地 JSON，不联网）。
        # 签名器默认是懒加载的，缺文件要等到第一集付费集才炸，
        # 那时已经在跑队列了：报错埋在下载循环里，且会连累整轮。
        # 这里先开一次，配置/安装问题在第一集之前就暴露。
        self._signer.open()
        return self

    def close(self) -> None:
        try:
            self._signer.close()
        except Exception:            # noqa: BLE001
            pass

    def __enter__(self) -> "PcSource":
        return self.open()

    def __exit__(self, *exc) -> None:
        self.close()

    # ---- 请求头 ----
    def _headers(self, referer: str, origin: str, *, with_sign: bool) -> dict:
        headers = {
            "Accept": "*/*",
            "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
            "Referer": referer,
            "Origin": origin,
            "Cookie": self._cookie_header,
            "Sec-Fetch-Dest": "empty",
            "Sec-Fetch-Mode": "cors",
            "Sec-Fetch-Site": "same-origin",
        }
        if with_sign:
            headers["xm-sign"] = fake_xm_sign()
        return headers

    def _get_json(self, url: str, params: dict | None = None,
                  headers: dict | None = None) -> dict:
        """取地址用的 GET：超时就地补一次，业务错误照原样抛。

        **只重试传输层**。风控（ret=1001）、927 无权限这些是服务端给了明确
        答复，重发一遍只会再来一次同样的答复，还多撞一次风控。
        """
        attempt = 0
        while True:
            try:
                return self._http.get_json(url, params, headers)
            except NetworkError as e:
                if attempt >= _ADDR_RETRIES or not getattr(e, "retryable", False):
                    raise
                attempt += 1
                time.sleep(_ADDR_BACKOFF)

    # ---- 专辑曲目 ----
    def album(self, album_id: str) -> Album:
        """章节清单：先走 mobile 域的批量下载清单，再退 PC 网页域。

        顺序和取地址一样是「先避开被风控的域」：`pc.ximalaya.com` 被限时章节
        同步会整张失败，而任务列表里只会写一句「同步失败」，看不出是被风控。
        """
        if self._cookies is None:
            self.open()
        try:
            return self._album_batch(album_id)
        except XmdError:
            return self._album_pc(album_id)

    def _album_batch(self, album_id: str) -> Album:
        """官方客户端/App 的批量下载清单：分页 100 条，顺带带回每集大小。"""
        tracks: list[AlbumTrack] = []
        title: str | None = None
        total = 0
        page = 1
        while page <= _MAX_PAGES:
            params = {"albumId": str(album_id), "device": "android",
                      "isAsc": "true", "pageId": str(page), "pageSize": "100",
                      "trackQualityLevel": str(self._cfg.level),
                      "ts": str(int(time.time() * 1000))}
            body = self._http.get_json(
                platform.CLIENT_ALBUM_URL, params,
                self._headers(platform.SOUND_URL.format(track_id=album_id),
                              platform.MOBILE_BASE, with_sign=False),
            )
            ret = body.get("ret")
            data = body.get("data") or {}
            chunk = data.get("tracks") or {}
            batch = chunk.get("list") or []
            if ret not in (0, 200) or not batch:
                _raise_for_ret(ret if ret is not None else -1, body.get("msg"),
                               authenticated=self._authenticated)
            meta = data.get("album") or {}
            title = title or meta.get("title")
            total = int(chunk.get("totalCount") or total)
            level = self._cfg.level
            for t in batch:
                tid = str(t.get("trackId"))
                tracks.append(AlbumTrack(
                    track_id=tid,
                    title=t.get("title") or tid,
                    index=int(t.get("orderNo") or len(tracks) + 1),
                ))
                size = int(t.get("downloadSize") or 0)
                if size:
                    self._sizes[tid] = (int(t.get("downloadQualityLevel", level)),
                                        size)
            max_page = int(chunk.get("maxPageId") or 0)
            if not max_page or page >= max_page:
                break
            page += 1
            time.sleep(_PAGE_SLEEP)
        if not tracks:
            raise ApiError("专辑无可下载曲目或不存在。")
        return Album(album_id=album_id, title=title or album_id,
                     total=total or len(tracks), tracks=tracks)

    def _album_pc(self, album_id: str) -> Album:
        tracks: list[AlbumTrack] = []
        title: str | None = None
        page = 1
        while page <= _MAX_PAGES:
            params = {"id": album_id, "num": page, "sort": 0,
                      "size": platform.PC_PLAY_PAGE_SIZE, "ptype": 0}
            body = self._http.get_json(
                platform.PC_PLAY_SHOW_URL, params,
                self._headers(f"{platform.PC_BASE}/album/{album_id}",
                              platform.PC_BASE, with_sign=True),
            )
            ret = body.get("ret")
            data = body.get("data") or {}
            if ret != 200 or "tracksAudioPlay" not in data:
                _raise_for_ret(ret, body.get("msg"),
                               authenticated=self._authenticated)
            batch = data.get("tracksAudioPlay") or []
            if not batch:
                break
            for t in batch:
                tracks.append(AlbumTrack(
                    track_id=str(t.get("trackId")),
                    title=t.get("trackName") or str(t.get("trackId")),
                    index=int(t.get("index") or len(tracks) + 1),
                ))
                if title is None and t.get("albumName"):
                    title = str(t["albumName"])
            if not data.get("hasMore"):
                break
            page += 1
            time.sleep(_PAGE_SLEEP)
        if not tracks:
            raise ApiError("专辑无可下载曲目或不存在。")
        return Album(album_id=album_id, title=title or album_id,
                     total=len(tracks), tracks=tracks)

    # ---- 单曲 ----
    def track(self, track_id: str, quality: Quality | None = None,
              level: int | None = None) -> Track:
        """取单曲播放地址。

        顺序是有讲究的：mobile 域的 track/quality（免费集一次到手）→ 官方
        客户端的 download/v2（付费集首选，mobile 域）→ baseInfo（网页域兜底）。

        把 download/v2 排在 baseInfo 前面不是省一次请求：网页域和 mobile 域
        的风控分开算，网页被限时前者照样通（2026-12 实测：浏览器全站 1001，
        官方客户端能播能下）。顺序颠倒，网页一被限整轮就停。
        """
        if self._cookies is None:
            self.open()
        quality = quality or Quality.parse(self._cfg.quality)
        level = self._cfg.level if level is None else level

        track = self._track_quality(track_id)
        if track.play_urls:
            return track

        try:
            return self._client_download(track_id, level)
        except SignError:
            # 签名器坏了换哪条路都一样，就地报上去让整轮停下。
            raise
        except XmdError:
            # 客户端通道没成：可能是无权限，也可能是这条路也被限。
            # 不在这里猜——退回网页域，那条路能把「无权限」和「风控」分开
            # （927 → AuthError），猜错了会把整张未购专辑撞成熔断。
            pass

        if not self._check_play_authority(track_id):
            raise AuthError(
                f"该音频不可播放（trackId={track_id}）："
                "付费未购、地区限制或账号无权限。")
        return self.paid_track(track_id, level=level)

    def _client_download(self, track_id: str, level: int) -> Track:
        """官方 PC 客户端的下载接口：一次请求直接给地址，走 mobile 域。

        返回的 `downloadAacUrl` 可能是明文，也可能是 AES-ECB 密文（与 baseInfo
        同一个密钥），两种都要容忍——客户端自己也是先判断 `http` 开头再解密。
        """
        url = platform.CLIENT_DOWNLOAD_URL.format(
            track_id=track_id, ts=int(time.time() * 1000))
        params = {"trackId": str(track_id), "device": "win32",
                  "trackQualityLevel": str(level)}
        headers = self._headers(
            platform.SOUND_URL.format(track_id=track_id),
            platform.MOBILE_BASE, with_sign=False)
        headers["xm-sign"] = self._signer.sign()

        body = self._get_json(url, params, headers)
        ret = body.get("ret")
        data = body.get("data") or {}
        raw = str(data.get("downloadAacUrl") or "")
        if ret not in (0, 200) or not raw:
            if data.get("isAuthorized") is False:
                # 接口明说这集不可下载（未购 / 不在授权范围）。别重试——
                # 权限不会因为重试而出现，只会多撞几次风控。退回网页域，
                # 那边能把「未购」判成 927 而不是含糊的「系统繁忙」。
                raise ApiError(
                    f"下载接口未授权该音频（trackId={track_id}）。",
                    ret=ret, retryable=False)
            _raise_for_ret(ret if ret is not None else -1, body.get("msg"),
                           authenticated=self._authenticated)
        real = self._win_decoder.decode(raw)
        if not real.startswith("http"):
            raise ApiError(f"下载接口未返回可用地址（trackId={track_id}）。",
                           ret=ret, retryable=True)

        # 码率按请求的 level 反推，编码看地址后缀（客户端也是直接拿地址去下，
        # 不看 type）。尺寸优先用响应里的 downloadAacSize——它是这一档位的真实
        # 大小；没带才退到章节清单里按 (集, 档位) 存的 downloadSize。
        bitrate = _LEVEL_BITRATE.get(int(level), 128)
        path = real.split("?")[0].lower()
        codec = ("FLAC" if path.endswith(".flac") else
                 "WAV" if path.endswith(".wav") else
                 "MP3" if path.endswith(".mp3") else "M4A")
        size = int(data.get("downloadAacSize") or 0)
        if size <= 0:
            cached = self._sizes.get(str(track_id))
            if cached and cached[0] == int(level):
                size = cached[1]
        # 标题在 `title`，不是清单接口的 `trackName`（两者都留着兜底）。
        return Track(track_id=str(track_id),
                     title=str(data.get("title") or data.get("trackName")
                               or track_id),
                     play_urls=[PlayUrl(type=f"{codec}_{bitrate}", url=real,
                                        file_size=size)],
                     is_paid=True, channel="client")

    def _check_play_authority(self, track_id: str) -> bool:
        params = {"id": track_id, "ptype": 1}
        body = self._get_json(
            platform.PC_PLAY_AUDIO_URL, params,
            self._headers(platform.PC_BASE, platform.PC_BASE, with_sign=True),
        )
        ret = body.get("ret")
        data = body.get("data") or {}
        if ret != 200 or "canPlay" not in data:
            _raise_for_ret(ret, body.get("msg"),
                           authenticated=self._authenticated)
        return bool(data.get("canPlay"))

    def _track_quality(self, track_id: str) -> Track:
        url = platform.TRACK_QUALITY_URL.format(
            track_id=track_id, ts=int(time.time() * 1000))
        body = self._get_json(
            url, {},
            self._headers(platform.MOBILE_BASE, platform.MOBILE_BASE,
                          with_sign=False),
        )
        ret = body.get("ret")
        data = body.get("data") or {}
        if ret != 0 or "trackQualities" not in data:
            _raise_for_ret(ret, body.get("msg"),
                           authenticated=self._authenticated)

        pdt = _dig(data, "playPathDto") or {}
        urls = _play_urls_from_pdt(pdt)
        return Track(
            track_id=str(track_id),
            title=str(_dig(data, "title") or track_id),
            play_urls=urls,
            is_paid=bool(_dig(data, "isPaid")) if urls else False,
            channel="quality",
        )

    def paid_track(self, track_id: str, level: int | None = None) -> Track:
        """付费/VIP：baseInfo 加密 playUrlList → WinEcbDecoder。"""
        level = self._cfg.level if level is None else level
        body = self.base_info(track_id, level=level)
        ret = body.get("ret")
        data = body.get("data") or {}
        track_info = (data.get("trackInfo") if isinstance(data, dict) else None) \
            or _dig(body, "trackInfo") or {}
        play_url_list = track_info.get("playUrlList") or []
        if ret not in (0, 200):
            _raise_for_ret(ret, body.get("msg"),
                           authenticated=self._authenticated)

        urls: list[PlayUrl] = []
        for item in play_url_list:
            enc = item.get("url")
            if not enc:
                continue
            try:
                real = self._win_decoder.decode(enc)
            except DecodeError:
                continue
            if not real.startswith("http"):
                continue
            urls.append(PlayUrl(type=str(item.get("type") or ""),
                                url=real,
                                file_size=int(item.get("fileSize") or 0)))
        if not urls:
            raise ApiError(
                f"baseInfo 未返回可解密播放地址（trackId={track_id}）。"
                "可能无权限或加密方式已变化。", ret=ret)
        return Track(track_id=str(track_id),
                     title=str(track_info.get("title") or track_id),
                     play_urls=urls, is_paid=True, channel="baseinfo")

    def base_info(self, track_id: str, level: int = 3) -> dict:
        """原始 baseInfo 响应（probe 标定用，暴露完整 playUrlList）。"""
        if self._cookies is None:
            self.open()
        url = platform.BASE_INFO_URL.format(ts=int(time.time() * 1000))
        params = {"device": "win", "trackId": str(track_id),
                  "trackQualityLevel": str(level)}
        headers = self._headers(
            platform.SOUND_URL.format(track_id=track_id), platform.BASE,
            with_sign=False)
        headers["xm-sign"] = self._signer.sign()
        try:
            return self._get_json(url, params, headers)
        except NetworkError:
            raise
        except ApiError as e:
            if e.ret == 1001:
                raise RiskControlError("baseInfo 触发风控（ret=1001）",
                                       ret=1001, msg="baseInfo 接口") from e
            raise

    # ---- 标定 ----
    def probe(self, track_id: str, levels: tuple[int, ...] = (0, 1, 2, 3),
              with_paid: bool = True) -> ProbeResult:
        """列出该集所有可用档位。

        免费集只用 track/quality 一个请求；
        付费集对每个 level 各打一次 baseInfo（每次都要新签名，所以别乱加 level）。
        """
        if self._cookies is None:
            self.open()
        result = ProbeResult(track_id=str(track_id))

        body = self._track_quality_raw(track_id)
        ret = body.get("ret")
        data = body.get("data") or {}
        if ret != 0 or "trackQualities" not in data:
            _raise_for_ret(ret, body.get("msg"),
                           authenticated=self._authenticated)

        result.title = str(_dig(data, "title") or "")
        result.free_raw = _dig(data, "playPathDto") or {}
        result.free_urls = _play_urls_from_pdt(result.free_raw)
        if result.free_urls or not with_paid:
            return result

        for lv in levels:
            try:
                body = self.base_info(track_id, level=lv)
                ret = body.get("ret")
                if ret not in (0, 200):
                    result.errors[lv] = f"ret={ret} msg={body.get('msg')}"
                    continue
                items = _dig(body, "trackInfo") or {}
                url_list = items.get("playUrlList") or []
                urls = []
                for item in url_list:
                    enc = item.get("url")
                    if not enc:
                        continue
                    # 与 paid_track() 对齐：一条密文坏了只跳过这一条，别让
                    # 整个档位被外层 except 吃掉、被误判成「该档位不可用」。
                    try:
                        real = self._win_decoder.decode(enc)
                    except DecodeError:
                        continue
                    if not real.startswith("http"):
                        continue
                    urls.append(PlayUrl(type=str(item.get("type") or ""),
                                        url=real,
                                        file_size=int(item.get("fileSize") or 0)))
                result.paid[lv] = sorted(
                    urls, key=lambda p: type_score(p.type), reverse=True)
            except RiskControlError:
                raise
            except Exception as e:      # noqa: BLE001 - 标定要尽量跑完
                result.errors[lv] = f"{type(e).__name__}: {e}"
            time.sleep(1.5)
        return result

    def _track_quality_raw(self, track_id: str) -> dict:
        url = platform.TRACK_QUALITY_URL.format(
            track_id=track_id, ts=int(time.time() * 1000))
        return self._get_json(
            url, {},
            self._headers(platform.MOBILE_BASE, platform.MOBILE_BASE,
                          with_sign=False),
        )


def _play_urls_from_pdt(pdt: dict) -> list[PlayUrl]:
    urls: list[PlayUrl] = []
    if not isinstance(pdt, dict):
        return urls
    for field_name, qtype, size_field in PLAY_PATH_FIELDS:
        raw = pdt.get(field_name)
        if not raw:
            continue
        urls.append(PlayUrl(type=qtype, url=str(raw),
                            file_size=int(pdt.get(size_field) or 0)))
    return sorted(urls, key=lambda p: type_score(p.type), reverse=True)
