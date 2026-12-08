# -*- coding: utf-8 -*-
"""平台相关常量：接口地址、UA、解密置换表与 AES 密钥。

平台一变，原则上只改这个文件 + decoder。

来源与致谢：
- 接口口径、置换表、XOR key、PC 端 AES 密钥均来自
  https://github.com/aLIEz233/Ximalaya-Downloader-Next （AGPL-3.0）
  src/xdl/config/platform.py；
- 术语与错误码口径参考
  https://github.com/844704781/ximalaya_downloader （AGPL-3.0）。
本文件同样是 AGPL-3.0。
"""
from __future__ import annotations

BASE = "https://www.ximalaya.com"
HOME_URL = BASE + "/"
SOUND_URL = BASE + "/sound/{track_id}"
ALBUM_URL = BASE + "/album/{album_id}"

# 专辑曲目清单（旧版「非 v1」接口）：免签名、可匿名取、每页固定 30 条，
# 只给 id/标题/序号，不含播放地址。
TRACKS_LIST_URL = BASE + "/revision/album/getTracksList"
TRACKS_PAGE_SIZE = 30

# ---- PC 桌面端接口 ----
# show  曲目列表（num 为 1 基页码，hasMore 控制翻页）
# audio 播放权限（canPlay / isPaid）
PC_BASE = "https://pc.ximalaya.com"
PC_PLAY_SHOW_URL = PC_BASE + "/simple-revision-for-pc/play/v1/show"
PC_PLAY_AUDIO_URL = PC_BASE + "/simple-revision-for-pc/play/v1/audio"
PC_PLAY_PAGE_SIZE = 30

MOBILE_BASE = "https://mobile.ximalaya.com"
# 音质与播放地址（免费集返回明文 playPathDto；付费集只有 size）
TRACK_QUALITY_URL = (
    MOBILE_BASE + "/mobile-playpage/playpage/track/quality/{track_id}/{ts}"
)
# 付费集：加密 playUrlList（需 xm-sign）
BASE_INFO_URL = BASE + "/mobile-playpage/track/v3/baseInfo/{ts}"

# 官方 PC 客户端的「下载」接口：一次请求直接给地址（device=win32，需 xm-sign）。
# 单列出来的理由不是省请求，是**通道不同**：它挂在 mobile.ximalaya.com，和 App
# 同一个策略域；而 baseInfo / simple-revision-for-pc 在网页域，风控是分开算的。
# 口径取自官方客户端 4.0.15 的 asar（`mobile/download/v2/track/{id}/ts-{ms}`）。
CLIENT_DOWNLOAD_URL = (
    MOBILE_BASE + "/mobile/download/v2/track/{track_id}/ts-{ts}"
)

# 官方客户端/App 的「整张专辑批量下载」清单：分页 100 条，带回每集的
# downloadSize 与 downloadQualityLevel。挂在 mobile 域，所以章节同步也不必
# 去碰被风控的 pc.ximalaya.com。口径来自实测抓包（2026-09）。
CLIENT_ALBUM_URL = MOBILE_BASE + "/mobile/download/v1/album/batchDownload"

# PC 桌面端（device=win）playUrlList 密文解密：AES-ECB + PKCS7，
# 密文为 URL-safe Base64。密钥提取自官方客户端 4.0.14 asar 的 Gt 函数。
WIN_PLAY_URL_AES_KEY = "aaad3e4fd540b0f79dca95606e72bf93"

# xm-sign 上报服务（数划算 hdaa），付费 baseInfo 用
HDAA_HOST = "hdaa.shuzilm.cn"
HDAA_REPORT_URL = f"https://{HDAA_HOST}/report?v=1.2.0&e=1&c=1&r={{uuid}}"
HDAA_KEY = "m9ZtRrz:qujT8@da"
SDK_VERSION = "2.0.0"

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/150.0.0.0 Safari/537.36")

REFERER = BASE + "/"

# ---- www2/mweb2 音频 URL 解密所需的置换表与密钥 ----
PERMUTATION_TABLE_O = [
    183, 174, 108, 16, 131, 159, 250, 5, 239, 110, 193, 202, 153, 137, 251, 176,
    119, 150, 47, 204, 97, 237, 1, 71, 177, 42, 88, 218, 166, 82, 87, 94,
    14, 195, 69, 127, 215, 240, 225, 197, 238, 142, 123, 44, 219, 50, 190, 29,
    181, 186, 169, 98, 139, 185, 152, 13, 141, 76, 6, 157, 200, 132, 182, 49,
    20, 116, 136, 43, 155, 194, 101, 231, 162, 242, 151, 213, 53, 60, 26, 134,
    211, 56, 28, 223, 107, 161, 199, 15, 229, 61, 96, 41, 66, 158, 254, 21,
    165, 253, 103, 89, 3, 168, 40, 246, 81, 95, 58, 31, 172, 78, 99, 45,
    148, 187, 222, 124, 55, 203, 235, 64, 68, 149, 180, 35, 113, 207, 118, 111,
    91, 38, 247, 214, 7, 212, 209, 189, 241, 18, 115, 173, 25, 236, 121, 249,
    75, 57, 216, 10, 175, 112, 234, 164, 70, 206, 198, 255, 140, 230, 12, 32,
    83, 46, 245, 0, 62, 227, 72, 191, 156, 138, 248, 114, 220, 90, 84, 170,
    128, 19, 24, 122, 146, 80, 39, 37, 8, 34, 22, 11, 93, 130, 63, 154,
    244, 160, 144, 79, 23, 133, 92, 54, 102, 210, 65, 67, 27, 196, 201, 106,
    143, 52, 74, 100, 217, 179, 48, 233, 126, 117, 184, 226, 85, 171, 167, 86,
    2, 147, 17, 135, 228, 252, 105, 30, 192, 129, 178, 120, 36, 145, 51, 163,
    77, 205, 73, 4, 188, 125, 232, 33, 243, 109, 224, 104, 208, 221, 59, 9,
]

XOR_KEY_A = [
    204, 53, 135, 197, 39, 73, 58, 160, 79, 24, 12, 83, 180, 250, 101, 60,
    206, 30, 10, 227, 36, 95, 161, 16, 135, 150, 235, 116, 242, 116, 165, 171,
]

# 内置兜底设备指纹（Chrome/Windows），真实账号建议用自己浏览器采的替换
DEFAULT_DEVICE_INFO_FILE = "device_info_default.json"
