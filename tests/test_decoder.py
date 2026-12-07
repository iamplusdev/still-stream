# -*- coding: utf-8 -*-
"""解密器的往返测试：用逆运算造密文，再让解码器还原。

注意：这只验证「算法与自身一致」，不能证明平台端一定接受。
真实验收靠 `still-stream probe` 跑真数据。
"""
from __future__ import annotations

import base64

import pytest
from Crypto.Cipher import AES
from Crypto.Util.Padding import pad

from stillstream import platform
from stillstream.adapters.decoder import WinEcbDecoder, Www2Decoder
from stillstream.errors import DecodeError


def test_win_ecb_roundtrip():
    url = "https://audiopay.cos.tx.xmcdn.com/download/1/2/3.m4a?sign=abc&token=def"
    key = bytes.fromhex(platform.WIN_PLAY_URL_AES_KEY)
    ct = AES.new(key, AES.MODE_ECB).encrypt(pad(url.encode(), 16))
    enc = base64.urlsafe_b64encode(ct).decode().rstrip("=")
    assert WinEcbDecoder().decode(enc) == url


def test_win_ecb_passthrough():
    url = "https://example.com/a.mp3"
    assert WinEcbDecoder().decode(url) == url


def _www2_encode(plaintext: str, iv: bytes) -> str:
    """按 decode 的逆序造密文：XOR key → XOR iv → 逆置换 → 拼 IV → urlsafe b64。"""
    perm = platform.PERMUTATION_TABLE_O
    xor = platform.XOR_KEY_A
    inv = [0] * 256
    for i, v in enumerate(perm):
        inv[v] = i

    body = bytearray(plaintext.encode())
    for i in range(0, len(body), 32):
        for j in range(min(32, len(body) - i)):
            body[i + j] ^= xor[j]
    for i in range(0, len(body), 16):
        for j in range(min(16, len(body) - i)):
            body[i + j] ^= iv[j]
    for i in range(len(body)):
        body[i] = inv[body[i]]
    return base64.urlsafe_b64encode(bytes(body) + iv).decode().rstrip("=")


def test_www2_roundtrip():
    url = "https://aod.cos.tx.xmcdn.com/group1/M00/11/22/abc.m4a"
    iv = bytes(range(16))
    assert Www2Decoder().decode(_www2_encode(url, iv)) == url


def test_www2_bad_ciphertext():
    with pytest.raises(DecodeError):
        Www2Decoder().decode("!!!not-base64!!!")
