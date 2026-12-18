# -*- coding: utf-8 -*-
"""取地址通道测试：付费集先走客户端下载接口，网页域只作兜底。

背景（2026-12 实测）：同一个账号，浏览器全站 `ret=1001 系统繁忙`，官方 PC
客户端和手机 App 都能播。风控是按**通道**算的，不是按账号算的——所以付费集
取地址的顺序决定了「网页一被限，整轮还跑不跑得动」。
"""
from __future__ import annotations

import base64

import pytest
from Crypto.Cipher import AES
from Crypto.Util.Padding import pad

from stillstream import platform
from stillstream.adapters.source_pc import PcSource
from stillstream.config import Config
from stillstream.errors import ApiError, AuthError, RiskControlError


class FakeHttp:
    """按 URL 片段路由的假 HTTP，记录每个请求。"""

    def __init__(self, routes: dict):
        self.routes = routes
        self.calls: list[tuple[str, dict, dict]] = []

    def get_json(self, url, params=None, headers=None):
        self.calls.append((url, params or {}, headers or {}))
        for frag, resp in self.routes.items():
            if frag in url:
                if isinstance(resp, Exception):
                    raise resp
                return resp
        raise AssertionError(f"未预期的请求：{url}")

    def urls(self) -> list[str]:
        return [u for u, _p, _h in self.calls]


class FakeSigner:
    def __init__(self):
        self.n = 0

    def open(self):
        return self

    def close(self):
        pass

    def sign(self):
        self.n += 1
        return "1734000000000&0123456789abcdef"


def _source(tmp_path, routes) -> PcSource:
    cfg = Config(data_dir=tmp_path, cookie="1&_token=abc; 1&_device=win32&u&4.0.14")
    return PcSource(cfg, http=FakeHttp(routes), signer=FakeSigner()).open()


def _paid_quality(**extra):
    """付费集的 track/quality：有档位元信息、没有明文地址。"""
    return {"ret": 0, "data": {"title": "第888章", "trackQualities": [
        {"type": "M4A_128", "fileSize": 6000}], **extra}}


def _free_quality():
    return {"ret": 0, "data": {"title": "第1章", "trackQualities": [
        {"type": "MP3_64", "fileSize": 3000}], "playPathDto": {
        "playPath64": "http://cdn/free.mp3", "mp364Size": 3000}}}


def test_probe_skips_one_bad_url_without_losing_the_level(tmp_path, monkeypatch):
    """回归：probe 标定某档位时一条密文坏掉，不该把同档其余地址全丢了。"""
    from stillstream.errors import DecodeError

    # 付费集：track/quality 没有免费明文地址，逼 probe 去 baseInfo 标定
    routes = {
        "/track/quality/": _paid_quality(),
        "/baseInfo/": {"ret": 0, "data": {"trackInfo": {"playUrlList": [
            {"type": "M4A_128", "url": "BAD_CIPHER", "fileSize": 6000},
            {"type": "128KMP3", "url": "GOOD_CIPHER", "fileSize": 4000},
        ]}}},
    }
    src = _source(tmp_path, routes)
    monkeypatch.setattr(src._win_decoder, "decode", lambda enc: (
        (_ for _ in ()).throw(DecodeError("坏密文"))
        if enc == "BAD_CIPHER" else "http://cdn/good.mp3"))
    monkeypatch.setattr("stillstream.adapters.source_pc.time.sleep",
                        lambda _s: None)

    result = src.probe("888", levels=(0,))
    urls = result.paid[0]
    assert len(urls) == 1 and urls[0].url == "http://cdn/good.mp3"
    assert 0 not in result.errors, "一条坏 URL 不该让整个档位记为失败"


def test_paid_track_goes_through_client_download(tmp_path):
    """付费集第一次请求就打客户端下载接口，不碰网页域。"""
    src = _source(tmp_path, {
        "/playpage/track/quality/": _paid_quality(),
        "/mobile/download/v2/track/": {
            "ret": 0, "data": {"downloadAacUrl": "http://cdn/paid.m4a",
                               "downloadType": 1}},
        # 网页域的接口本不该被调用，放个必炸的桩
        "/simple-revision-for-pc/": AssertionError("不该走网页域"),
    })

    track = src.track("888", level=3)

    assert track.channel == "client"
    assert [p.url for p in track.play_urls] == ["http://cdn/paid.m4a"]
    assert track.play_urls[0].bitrate == 256      # 按 level=3 反推
    assert not any("/simple-revision-for-pc/" in u for u in src._http.urls())


def test_client_download_decrypts_encrypted_url(tmp_path):
    """downloadAacUrl 可能是 AES-ECB 密文，跟 baseInfo 同一个密钥。"""
    want = "http://cdn/paid-256.m4a?auth=1"
    key = bytes.fromhex(platform.WIN_PLAY_URL_AES_KEY)
    cipher = base64.urlsafe_b64encode(
        AES.new(key, AES.MODE_ECB).encrypt(pad(want.encode(), 16))).decode()

    src = _source(tmp_path, {
        "/playpage/track/quality/": _paid_quality(),
        "/mobile/download/v2/track/": {
            "ret": 0, "data": {"downloadAacUrl": cipher}},
    })

    track = src.track("888", level=3)
    assert track.play_urls[0].url == want


# 2026-12-08 真实响应（无关字段已删，密文与大小保持原样）。
# 用真样本钉住字段名：写成 `trackName` 不会报错，只会让每集标题变成一串
# 数字、尺寸校验静默失效——这种错只有对着真响应才看得出来。
_REAL_PAID = {
    "ret": 0, "msg": "0", "data": {
        "trackId": 965392640, "albumId": 118128838, "duration": 542,
        "title": "1984：从破产川菜馆开始 001集 重生1984【男频霸榜日常川渝美食文】",
        "downloadAacSize": 8773632, "downloadQualityLevel": 2,
        "downloadType": 0, "downloadEncryptVersion": 1,
        "isAuthorized": True, "isPaid": True, "hasBuy": True,
        "isFree": True, "userVip": True,
        "downloadAacUrl": (
            "pX7rCko1ZPLJXbyU3qjcDqAp042BK5yCrhhNlUZEBd6lHKILemhbvHD1YkhQ7F"
            "Dbbmt93iKIA1TzftK0ut1PU9hGI_u6JwMhfrQ7tya_aeFYTbFuv3J6fQDFwDfkctq"
            "UUGftxh3pbTUCBDZnZ2bMukz_rxr68oKXeFCkBS4MWa5msEGLnEZeqVvIVPJRULnt"
            "fb3FyfCzpSsRjBZgjMBBy0qYhoI7MuNr_gknlF8JysUgjrw3BrOMNu4ZwHguNMiGfT"
            "vuE5V9MDmPvxf1mrGKil8Weq9E2Qe3Itf-4kwXuHjjaMrBpFt1neUJ94LYA35E"),
    }}


def test_real_client_download_response(tmp_path):
    """真实响应：密文能解出付费 CDN 地址，标题取 `title`，大小取 downloadAacSize。"""
    src = _source(tmp_path, {
        "/playpage/track/quality/": _paid_quality(),
        "/mobile/download/v2/track/": _REAL_PAID,
    })

    track = src.track("965392640", level=2)

    url = track.play_urls[0].url
    assert url.startswith("https://audiopay.cos.tx.xmcdn.com/download/")
    assert ".m4a?sign=" in url and "buy_key=" in url
    assert track.play_urls[0].type == "M4A_128"      # level=2 反推
    assert track.play_urls[0].file_size == 8773632   # 用它自己的，不用清单估
    assert track.title.startswith("1984：从破产川菜馆开始")


def test_unauthorized_download_is_not_retried(tmp_path):
    """`isAuthorized=false` 是明确拒绝：重试改变不了权限，只会多撞风控。"""
    src = _source(tmp_path, {
        "/mobile/download/v2/track/": {
            "ret": 0, "data": {"isAuthorized": False, "downloadAacUrl": ""}},
    })

    with pytest.raises(ApiError) as exc:
        src._client_download("888", 3)
    assert exc.value.retryable is False


def test_free_track_never_touches_signature_chain(tmp_path):
    """免费集在 track/quality 就拿到明文，不该白花一次签名上报。"""
    src = _source(tmp_path, {"/playpage/track/quality/": _free_quality()})

    track = src.track("1")

    assert track.play_urls and track.channel == "quality"
    assert src._signer.n == 0
    assert len(src._http.calls) == 1


def test_client_download_forbidden_falls_back_to_authority_check(tmp_path):
    """客户端通道说不行时别急着报风控：先问网页域的权限接口。

    927/无权限和真风控要分开——把一张没买过的专辑判成风控，三集之后就是
    4 小时熔断，几千集全卡住。
    """
    src = _source(tmp_path, {
        "/playpage/track/quality/": _paid_quality(),
        "/mobile/download/v2/track/": {"ret": 927, "msg": "无权限"},
        "/simple-revision-for-pc/play/v1/audio": {
            "ret": 200, "data": {"canPlay": False}},
    })

    with pytest.raises(AuthError):
        src.track("888", level=3)


def test_client_download_risk_control_surfaces_from_fallback(tmp_path):
    """两条路都被限，报风控（由兜底那条给出，说明是账号/环境级）。"""
    src = _source(tmp_path, {
        "/playpage/track/quality/": _paid_quality(),
        "/mobile/download/v2/track/": {"ret": 1001, "msg": "系统繁忙"},
        "/simple-revision-for-pc/play/v1/audio": {"ret": 1001, "msg": "系统繁忙"},
    })

    with pytest.raises(RiskControlError) as exc:
        src.track("888", level=3)
    assert "ret=1001" in str(exc.value) or exc.value.ret == 1001


def test_album_list_comes_from_mobile_batch_download(tmp_path):
    """章节清单也走 mobile 域，顺带把每集的 downloadSize 收下来。

    清单接口在 pc.ximalaya.com 上，跟被风控的是同一个域：那边一被限，新增
    专辑直接「同步失败」，可下载/不可下载与内容无关。
    """
    src = _source(tmp_path, {
        "/mobile/download/v1/album/batchDownload": {
            "ret": 0, "data": {
                "album": {"title": "谍影风云"},
                "tracks": {
                    "list": [{"trackId": 888, "title": "第888章 存心算计",
                              "orderNo": 888, "downloadSize": 4446,
                              "downloadQualityLevel": 3}],
                    "maxPageId": 1, "totalCount": 4073,
                }}},
    })

    album = src.album("63601691")

    assert album.title == "谍影风云"
    assert album.total == 4073                  # 用 totalCount，不是本页条数
    assert [(t.track_id, t.index) for t in album.tracks] == [("888", 888)]
    assert src._sizes["888"] == (3, 4446)


def test_client_download_fills_size_from_album_list(tmp_path):
    """清单里有对应档位的大小，就填进 PlayUrl，让尺寸校验重新生效。"""
    src = _source(tmp_path, {
        "/mobile/download/v1/album/batchDownload": {
            "ret": 0, "data": {
                "album": {"title": "谍影风云"},
                "tracks": {"list": [{"trackId": 888, "title": "第888章",
                                     "orderNo": 1, "downloadSize": 4446,
                                     "downloadQualityLevel": 3}],
                           "maxPageId": 1, "totalCount": 1}}},
        "/playpage/track/quality/": _paid_quality(),
        "/mobile/download/v2/track/": {
            "ret": 0, "data": {"downloadAacUrl": "http://cdn/888.m4a"}},
    })
    src.album("63601691")

    track = src.track("888", level=3)
    assert track.play_urls[0].file_size == 4446


def test_album_list_falls_back_to_pc_when_batch_blocked(tmp_path):
    """mobile 清单不通时还能退回 PC 网页域，不能因为换了通道就更脆。"""
    src = _source(tmp_path, {
        "/mobile/download/v1/album/batchDownload": {"ret": 1001, "msg": "系统繁忙"},
        "/simple-revision-for-pc/play/v1/show": {
            "ret": 200, "data": {
                "hasMore": False,
                "tracksAudioPlay": [{"trackId": 888, "trackName": "第888章",
                                     "albumName": "谍影风云", "index": 888}]}},
    })

    album = src.album("63601691")
    assert album.title == "谍影风云"
    assert album.tracks[0].track_id == "888"


def test_address_timeout_is_retried_once(tmp_path, monkeypatch):
    """取地址超时补一次：一次 30 秒超时不该把这一集判死。

    这些接口只读幂等，补一次的代价是 1.5 秒；不补的代价是一轮空等 + 一集
    记成失败（2026-12 实测第 25 集起连续六集就是这么被判死的）。
    """
    from stillstream.adapters import source_pc
    from stillstream.errors import NetworkError
    monkeypatch.setattr(source_pc, "_ADDR_BACKOFF", 0.0)

    class FlakyHttp(FakeHttp):
        def get_json(self, url, params=None, headers=None):
            self.calls.append((url, params or {}, headers or {}))
            raise NetworkError("请求超时（30 秒无数据）：x")

    class OnceFlaky(FlakyHttp):
        def __init__(self, routes):
            super().__init__(routes)
            self.left = 1

        def get_json(self, url, params=None, headers=None):
            if self.left:
                self.left -= 1
                return super().get_json(url, params, headers)
            return FakeHttp.get_json(self, url, params, headers)

    src = _source(tmp_path, {"/playpage/track/quality/": _free_quality()})
    src._http = OnceFlaky({"/playpage/track/quality/": _free_quality()})

    track = src.track("1")

    assert track.play_urls
    assert len(src._http.calls) == 2, "超时一次 + 补一次，然后拿到地址"
    assert all("/playpage/track/quality/" in u for u in src._http.urls())


def test_address_timeout_gives_up_after_one_retry(tmp_path, monkeypatch):
    """两次都不回来说明通道真没响应；再来第三次只是把 30 秒变 90 秒。"""
    from stillstream.adapters import source_pc
    from stillstream.errors import NetworkError
    monkeypatch.setattr(source_pc, "_ADDR_BACKOFF", 0.0)

    class DeadHttp(FakeHttp):
        def get_json(self, url, params=None, headers=None):
            self.calls.append((url, params or {}, headers or {}))
            raise NetworkError("请求超时（30 秒无数据）：x")

    src = _source(tmp_path, {})
    src._http = DeadHttp({})

    with pytest.raises(NetworkError):
        src.track("1")
    assert len(src._http.calls) == 2


def test_baseinfo_is_last_resort(tmp_path):
    """客户端接口失败、但有权限时，仍用 baseInfo 老路拿到地址。"""
    src = _source(tmp_path, {
        "/playpage/track/quality/": _paid_quality(),
        "/mobile/download/v2/track/": {"ret": -1, "msg": "接口不存在"},
        "/simple-revision-for-pc/play/v1/audio": {
            "ret": 200, "data": {"canPlay": True}},
        "/track/v3/baseInfo/": {"ret": 0, "data": {"trackInfo": {
            "title": "第888章", "playUrlList": []}}},
    })

    with pytest.raises(Exception) as exc:
        src.track("888", level=3)
    # baseInfo 没给地址 → 报「未返回可解密播放地址」，说明确实走到了最后一步
    assert "baseInfo" in str(exc.value) or "播放地址" in str(exc.value)
    assert any("/track/v3/baseInfo/" in u for u in src._http.urls())
