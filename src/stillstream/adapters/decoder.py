# -*- coding: utf-8 -*-
"""播放地址解密适配器。

两种 device 对应两套算法：
- www2 / mweb2（网页端）：URL-safe Base64 → S-Box 置换 → 双轮 XOR
- win（PC 桌面端）：AES-ECB + PKCS7，密钥见 platform.WIN_PLAY_URL_AES_KEY

移植自 Ximalaya-Downloader-Next（AGPL-3.0）src/xdl/adapters/decoder.py。
"""
from __future__ import annotations

import base64

from Crypto.Cipher import AES
from Crypto.Util.Padding import unpad

from .. import platform
from ..errors import DecodeError


def _urlsafe_b64decode(text: str) -> bytes:
    cleaned = text.replace("_", "/").replace("-", "+")
    cleaned += "=" * (-len(cleaned) % 4)   # 补齐 padding
    try:
        return base64.b64decode(cleaned)
    except Exception as e:   # noqa: BLE001 - 任何解码失败都归为密文损坏
        raise DecodeError(f"Base64 解码失败: {e}") from e


class Www2Decoder:
    """网页端（www2/mweb2）地址解密。"""

    def __init__(self, perm_table: list[int] | None = None,
                 xor_key: list[int] | None = None):
        self._perm = perm_table or platform.PERMUTATION_TABLE_O
        self._xor = xor_key or platform.XOR_KEY_A

    def decode(self, encrypted_url: str) -> str:
        if not encrypted_url:
            return ""
        if encrypted_url.startswith("http"):
            return encrypted_url

        decoded = _urlsafe_b64decode(encrypted_url)
        if len(decoded) < 16:
            raise DecodeError("密文长度不足（缺少 IV）")

        body = bytearray(decoded[:-16])
        iv = decoded[-16:]

        for i in range(len(body)):
            body[i] = self._perm[body[i]]

        for i in range(0, len(body), 16):
            for j in range(min(16, len(body) - i)):
                body[i + j] ^= iv[j]

        for i in range(0, len(body), 32):
            for j in range(min(32, len(body) - i)):
                body[i + j] ^= self._xor[j]

        return body.decode("utf-8", errors="replace")


class WinEcbDecoder:
    """PC 桌面端（device=win）地址解密：AES-ECB / PKCS7，URL-safe Base64。"""

    def __init__(self, key_hex: str | None = None):
        self._key = bytes.fromhex(key_hex or platform.WIN_PLAY_URL_AES_KEY)

    def decode(self, encrypted_url: str) -> str:
        if not encrypted_url:
            return ""
        if encrypted_url.startswith("http"):
            return encrypted_url

        decoded = _urlsafe_b64decode(encrypted_url)
        try:
            plain = unpad(AES.new(self._key, AES.MODE_ECB).decrypt(decoded),
                          AES.block_size)
        except (ValueError, TypeError) as e:
            raise DecodeError(f"AES-ECB 解密失败: {e}") from e
        return plain.decode("utf-8", errors="replace")
