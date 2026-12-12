import base64
import hashlib
import os
import re
import secrets
import struct
import time
import urllib.parse
import xml.etree.ElementTree as ET
from typing import Dict, List, Optional, Tuple

try:
    from cryptography.hazmat.primitives import hashes as _crypto_hashes, serialization as _crypto_ser
    from cryptography.hazmat.primitives.asymmetric import padding as _asym_padding
    from cryptography.hazmat.primitives.ciphers import Cipher as _Cipher, algorithms as _Algorithms, modes as _Modes
    _CRYPTO_BACKEND = "cryptography"
except Exception:
    _CRYPTO_BACKEND = "pycryptodome"
    from Crypto.Cipher import AES as _PyAES, PKCS1_OAEP as _PyOAEP
    from Crypto.Hash import SHA1 as _PySHA1
    from Crypto.PublicKey import RSA as _PyRSA
    from Crypto.Signature import pss as _PyPSS

DEFAULT_PLAYREADY_DEVICE_B64 = (
    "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"
    "Q060QpP6xas="
)

DEFAULT_WIDEVINE_DEVICE_B64 = (
    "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"
    "xSHGCkhcXnjNC0OeV5gBdJQl7uqN90lkF3JxnlvYF3mhux7pZR5jii4KaNG6+vZXEq21irNMnoSx"
    "wIlzvpMov7xOvQWVm00K+xDkO20ncTC1ClXpmAAHyDXmMeTrzvCLo7tc3USbaImlIWAX92saZojz"
    "J3n9gc+cjBKGqz2AgcsFCigSZ5vpLtz/wEk5PxIGKJ6OWjEy4D5HZG0p2MYyhM84fUh3TOfuexK1"
    "ceWrOfPxCbxSPRi9w0BEaDmixt/K4mIalUFTBJsWxtE6ww38UmFLktWoMM8+QLnhxe6jmuVpuchd"
    "LtnMPnkAs6XjGrQFCq4CCAESEGnj6Ji7LD+4o7MoHYT4jBQYjtW+kQUijgIwggEKAoIBAQDY9um1"
    "ifBRIOmkPtDZTqH+CZUBbb0eK0Cn3NHFf8MFUDzPEz+emK/OTub/hNxCJCao//pP5L8tRNUPFDrr"
    "vCBMo7Rn+iUb+mA/2yXiJ6ivqcN9Cu9i5qOU1ygon9SWZRsujFFB8nxVreY5Lzeq0283zn1Cg1st"
    "cX4tOHT7utPzFG/ReDFQt0O/GLlzVwB0d1sn3SKMO4XLjhZdncrtF9jljpg7xjMIlnWJUqxDo7TQ"
    "kTytJmUl0kcM7bndBLerAdJFGaXc6oSY4eNy/IGDluLCQR3KZEQsy/mLeV1ggQ44MFr7XOM+rd+4"
    "/314q/deQbjHqjWFuVr8iIaKbq+R63ShAgMBAAEo8CISgAMii2Mw6z+Qs1bvvxGStie9tpcgoO2u"
    "At5Zvv0CDXvrFlwnSbo+qR71Ru2IlZWVSbN5XYSIDwcwBzHjY8rNr3fgsXtSJty425djNQtF5+J2"
    "jrAhf3Q2m7EI5aohZGpD2E0cr+dVj9o8x0uJR2NWR8FVoVQSXZpad3M/4QzBLNto/tz+UKyZwa7S"
    "c/eTQc2+ZcDS3ZEO3lGRsH864Kf/cEGvJRBBqcpJXKfG+ItqEW1AAPptjuggzmZEzRq5xTGf6or+"
    "bXrKjCpBS9G1SOyvCNF1k5z6lG8KsXhgQxL6ADHMoulxvUIihyPY5MpimdXfUdEQ5HA2EqNiNVNI"
    "O4qP007jW51yAeThOry4J22xs8RdkIClOGAauLIl0lLA4flMzW+VfQl5xYxP0E5tuhn0h+844Dsl"
    "U8ZF7U1dU2QprIApffXD9wgAACk26Rggy8e96z8i86/+YYyZQkc9hIdCAERrgEYCEbByzONrdRDs"
    "1MrS/ch1moV5pJv63BIKvQHGvLkaFgoMY29tcGFueV9uYW1lEgZHb29nbGUaIQoKbW9kZWxfbmFt"
    "ZRITQU9TUCBvbiBJQSBFbXVsYXRvchoYChFhcmNoaXRlY3R1cmVfbmFtZRIDeDg2Gh4KC2Rldmlj"
    "ZV9uYW1lEg9nZW5lcmljX3g4Nl9hcm0aIgoMcHJvZHVjdF9uYW1lEhJzZGtfZ3Bob25lX3g4Nl9h"
    "cm0aZAoKYnVpbGRfaW5mbxJWZ29vZ2xlL3Nka19ncGhvbmVfeDg2X2FybS9nZW5lcmljX3g4Nl9h"
    "cm06OS9QU1IxLjE4MDcyMC4xMjIvNjczNjc0Mjp1c2VyZGVidWcvZGV2LWtleXMaHgoUd2lkZXZp"
    "bmVfY2RtX3ZlcnNpb24SBjE0LjAuMBokCh9vZW1fY3J5cHRvX3NlY3VyaXR5X3BhdGNoX2xldmVs"
    "EgEwMg4QASAAKA0wAEAASABQAA=="
)

PLAYREADY_CLIENT_VERSION = "10.0.16384.10011"
WMRM_SERVER_X = int("c8b6af16ee941aadaa5389b4af2c10e356be42af175ef3face93254e7b0b3d9b", 16)
WMRM_SERVER_Y = int("982b27b5cb2341326e56aa857dbfd5c634ce2cf9ea74fca8f2af5957efeea562", 16)
WIDEVINE_SYSTEM_ID = bytes([
    0xED, 0xEF, 0x8B, 0xA9, 0x79, 0xD6, 0x4A, 0xCE,
    0xA3, 0xC8, 0x27, 0xDC, 0xD5, 0x1D, 0x21, 0xED,
])
PIFF_SENC_UUID = bytes([
    0xA2, 0x39, 0x4F, 0x52, 0x5A, 0x9B, 0x4F, 0x14,
    0xA2, 0x44, 0x6C, 0x42, 0x7C, 0x64, 0x8D, 0xF4,
])

_P256_P = 0xFFFFFFFF00000001000000000000000000000000FFFFFFFFFFFFFFFFFFFFFFFF
_P256_A = _P256_P - 3
_P256_B = 0x5AC635D8AA3A93E7B3EBBD55769886BC651D06B0CC53B0F63BCE3C3E27D2604B
_P256_N = 0xFFFFFFFF00000000FFFFFFFFFFFFFFFFBCE6FAADA7179E84F3B9CAC2FC632551
_P256_GX = 0x6B17D1F2E12C4247F8BCE6E563A440F277037D812DEB33A0F4A13945D898C296
_P256_GY = 0x4FE342E2FE1A7F9B8EE7EB4A7C0F9E162BCE33576B315ECECBB6406837BF51F5


def _b64_encode(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def _b64_decode(text: str) -> bytes:
    cleaned = re.sub(r"\s+", "", str(text or ""))
    pad = len(cleaned) % 4
    if pad:
        cleaned += "=" * (4 - pad)
    return base64.b64decode(cleaned)


def _aes_ecb_encrypt(key: bytes, data: bytes) -> bytes:
    if _CRYPTO_BACKEND == "cryptography":
        enc = _Cipher(_Algorithms.AES(key), _Modes.ECB()).encryptor()
        return enc.update(data) + enc.finalize()
    return _PyAES.new(key, _PyAES.MODE_ECB).encrypt(data)


def _aes_cbc_encrypt(key: bytes, iv: bytes, data: bytes) -> bytes:
    if _CRYPTO_BACKEND == "cryptography":
        enc = _Cipher(_Algorithms.AES(key), _Modes.CBC(iv)).encryptor()
        return enc.update(data) + enc.finalize()
    return _PyAES.new(key, _PyAES.MODE_CBC, iv).encrypt(data)


def _aes_cbc_decrypt(key: bytes, iv: bytes, data: bytes) -> bytes:
    if _CRYPTO_BACKEND == "cryptography":
        dec = _Cipher(_Algorithms.AES(key), _Modes.CBC(iv)).decryptor()
        return dec.update(data) + dec.finalize()
    return _PyAES.new(key, _PyAES.MODE_CBC, iv).decrypt(data)


def _aes_ctr_decrypt(key: bytes, iv: bytes, data: bytes) -> bytes:
    if _CRYPTO_BACKEND == "cryptography":
        dec = _Cipher(_Algorithms.AES(key), _Modes.CTR(iv)).decryptor()
        return dec.update(data) + dec.finalize()
    return _PyAES.new(key, _PyAES.MODE_CTR, nonce=b"", initial_value=iv).decrypt(data)


def _cmac_double(block: bytes) -> bytes:
    out = bytearray(16)
    carry = 0
    for i in range(15, -1, -1):
        out[i] = ((block[i] << 1) & 0xFF) | carry
        carry = block[i] >> 7
    if block[0] & 0x80:
        out[15] ^= 0x87
    return bytes(out)


def _aes_cmac(key: bytes, message: bytes) -> bytes:
    l_blk = _aes_ecb_encrypt(key, bytes(16))
    k1 = _cmac_double(l_blk)
    k2 = _cmac_double(k1)
    n_len = len(message)
    complete = n_len > 0 and (n_len % 16 == 0)
    blocks = max(1, (n_len + 15) // 16)
    state = bytearray(16)
    for i in range(blocks):
        part = message[i * 16 : (i + 1) * 16]
        blk = bytearray(16)
        blk[: len(part)] = part
        if i == blocks - 1:
            if complete:
                for j in range(16):
                    blk[j] ^= k1[j]
            else:
                blk[len(part)] = 0x80
                for j in range(16):
                    blk[j] ^= k2[j]
        for j in range(16):
            state[j] ^= blk[j]
        state = bytearray(_aes_ecb_encrypt(key, bytes(state)))
    return bytes(state)


def _ec_is_on_curve(x: int, y: int) -> bool:
    return (y * y - (x * x * x + _P256_A * x + _P256_B)) % _P256_P == 0


def _ec_add(p1: Optional[Tuple[int, int]], p2: Optional[Tuple[int, int]]) -> Optional[Tuple[int, int]]:
    if p1 is None:
        return p2
    if p2 is None:
        return p1
    x1, y1 = p1
    x2, y2 = p2
    if x1 == x2:
        if (y1 + y2) % _P256_P == 0:
            return None
        lam = ((3 * x1 * x1 + _P256_A) * pow(2 * y1, -1, _P256_P)) % _P256_P
    else:
        lam = ((y2 - y1) * pow(x2 - x1, -1, _P256_P)) % _P256_P
    x3 = (lam * lam - x1 - x2) % _P256_P
    y3 = (lam * (x1 - x3) - y1) % _P256_P
    return (x3, y3)


def _ec_mul(k: int, pt: Tuple[int, int]) -> Optional[Tuple[int, int]]:
    res = None
    addend = pt
    while k > 0:
        if k & 1:
            res = _ec_add(res, addend)
        addend = _ec_add(addend, addend)
        k >>= 1
    return res


def _util_to_bytes(fixed: bytes) -> bytes:
    start = 0
    while start < len(fixed) and fixed[start] == 0:
        start += 1
    v = fixed[start:]
    if len(v) % 2 != 0:
        v = b"\x00" + v
    return v


class _PREccKey:
    def __init__(self, d: int, x: int, y: int):
        self.d = d
        self.x = x
        self.y = y

    @classmethod
    def from_private(cls, data: bytes) -> "_PREccKey":
        d = int.from_bytes(data[:32], "big")
        if d <= 0 or d >= _P256_N:
            raise ValueError("invalid P-256 scalar")
        pt = _ec_mul(d, (_P256_GX, _P256_GY))
        return cls(d, pt[0], pt[1])

    @classmethod
    def generate(cls) -> "_PREccKey":
        while True:
            d = int.from_bytes(secrets.token_bytes(32), "big")
            if 0 < d < _P256_N:
                pt = _ec_mul(d, (_P256_GX, _P256_GY))
                return cls(d, pt[0], pt[1])

    def public_bytes(self) -> bytes:
        return _util_to_bytes(self.x.to_bytes(32, "big")) + _util_to_bytes(self.y.to_bytes(32, "big"))

    def sign_prehash(self, digest: bytes) -> bytes:
        z = int.from_bytes(digest, "big")
        while True:
            k = int.from_bytes(secrets.token_bytes(32), "big")
            if not (0 < k < _P256_N):
                continue
            pt = _ec_mul(k, (_P256_GX, _P256_GY))
            r = pt[0] % _P256_N
            if r == 0:
                continue
            s = (pow(k, -1, _P256_N) * (z + r * self.d)) % _P256_N
            if s == 0:
                continue
            return r.to_bytes(32, "big") + s.to_bytes(32, "big")


def _ecc256_encrypt(pub_x: int, pub_y: int, pt_x: int, pt_y: int) -> bytes:
    while True:
        k = _PREccKey.generate()
        p1 = _ec_mul(k.d, (_P256_GX, _P256_GY))
        s = _ec_mul(k.d, (pub_x, pub_y))
        p2 = _ec_add((pt_x, pt_y), s)
        if p1 is None or p2 is None:
            continue
        x1 = _util_to_bytes(p1[0].to_bytes(32, "big"))
        y1 = _util_to_bytes(p1[1].to_bytes(32, "big"))
        x2 = _util_to_bytes(p2[0].to_bytes(32, "big"))
        y2 = _util_to_bytes(p2[1].to_bytes(32, "big"))
        if len(x1) == 32 and len(y1) == 32 and len(x2) == 32 and len(y2) == 32:
            return x1 + y1 + x2 + y2


def _ecc256_decrypt(key: _PREccKey, ciphertext: bytes) -> bytes:
    if len(ciphertext) < 128:
        raise ValueError("ECC ciphertext too short")
    p1x = int.from_bytes(ciphertext[0:32], "big")
    p1y = int.from_bytes(ciphertext[32:64], "big")
    p2x = int.from_bytes(ciphertext[64:96], "big")
    p2y = int.from_bytes(ciphertext[96:128], "big")
    if not _ec_is_on_curve(p1x, p1y) or not _ec_is_on_curve(p2x, p2y):
        raise ValueError("invalid ECC ciphertext point")
    sx, sy = _ec_mul(key.d, (p1x, p1y))
    neg_sy = (_P256_P - sy) % _P256_P
    dec_x, _ = _ec_add((p2x, p2y), (sx, neg_sy))
    return _util_to_bytes(dec_x.to_bytes(32, "big"))


def _decode_wrm_header(data: bytes) -> str:
    if len(data) >= 2 and data[0] == 0xFF and data[1] == 0xFE:
        data = data[2:]
    header = data.decode("utf-16-le")
    _wrm_header_version(header)
    return header


def _wrm_header_version(header: str) -> str:
    m = re.search(r'version\s*=\s*["\']([^"\']+)["\']', header)
    if not m:
        raise ValueError("WRMHEADER has no version")
    return m.group(1)


def _parse_playready_header(data: bytes) -> str:
    if len(data) < 6:
        raise ValueError("truncated PlayReady header")
    count = struct.unpack_from("<H", data, 4)[0]
    pos = 6
    first = ""
    for _ in range(count):
        if pos + 4 > len(data):
            raise ValueError("truncated PlayReady object header")
        kind, obj_len = struct.unpack_from("<HH", data, pos)
        pos += 4
        if pos + obj_len > len(data):
            raise ValueError("invalid PlayReady object length")
        if kind == 1:
            h = _decode_wrm_header(data[pos : pos + obj_len])
            if not first:
                first = h
        pos += obj_len
    if not first:
        raise ValueError("PlayReady header has no type 1 object")
    return first


def parse_playready_pssh(input_str: str) -> str:
    b64 = str(input_str or "").strip()
    if "base64," in b64:
        b64 = b64.split("base64,", 1)[1]
        b64 = urllib.parse.unquote(b64)
        b64 = b64.replace("-", "+").replace("_", "/")
        b64 = re.sub(r"[^A-Za-z0-9+/=]", "", b64)
    data = _b64_decode(b64)
    if not data:
        raise ValueError("empty PSSH")
    if len(data) >= 32 and data[4:8] == b"pssh":
        box_len = struct.unpack_from(">I", data, 0)[0]
        version = data[8]
        pos = 28
        if version == 1:
            cnt = struct.unpack_from(">I", data, pos)[0]
            pos += 4 + cnt * 16
        n = struct.unpack_from(">I", data, pos)[0]
        body = data[pos + 4 : pos + 4 + n]
        try:
            s = body.decode("utf-16-le")
            if s and all(32 <= ord(ch) <= 126 for ch in s):
                return _decode_wrm_header(body)
        except Exception:
            pass
        return _parse_playready_header(body)
    if len(data) >= 2 and struct.unpack_from("<H", data, 0)[0] > 3:
        return _parse_playready_header(data)
    if len(data) < 4:
        raise ValueError("truncated PlayReady object")
    kind, obj_len = struct.unpack_from("<HH", data, 0)
    if kind != 1 or 4 + obj_len > len(data):
        raise ValueError("invalid PlayReady object")
    return _decode_wrm_header(data[4 : 4 + obj_len])


def create_playready_object_uri(kid_hex: str) -> str:
    kid_bytes = bytes.fromhex(kid_hex)
    if len(kid_bytes) != 16:
        raise ValueError("invalid 16-byte KID hex")
    wrm = (
        '<WRMHEADER xmlns="http://schemas.microsoft.com/DRM/2007/03/PlayReadyHeader" version="4.0.0.0">'
        f"<DATA><KID>{_b64_encode(kid_bytes)}</KID></DATA></WRMHEADER>"
    )
    utf16le = wrm.encode("utf-16-le")
    pro_size = 10 + len(utf16le)
    pro = struct.pack("<IHHH", pro_size, 1, 1, len(utf16le)) + utf16le
    return "data:text/plain;base64," + _b64_encode(pro)


def _parse_xmr_objects(data: bytes, out: List[Tuple[int, bytes]]):
    pos = 0
    n = len(data)
    while pos < n:
        if n - pos < 8:
            raise ValueError("truncated XMR object header")
        flags, kind, obj_len = struct.unpack_from(">HHI", data, pos)
        pos += 8
        if obj_len < 8 or obj_len - 8 > n - pos:
            raise ValueError("invalid XMR object length")
        payload = data[pos : pos + obj_len - 8]
        out.append((kind, payload))
        if flags in (2, 3):
            _parse_xmr_objects(payload, out)
        pos += obj_len - 8


def _unwrap_symmetric_key(encrypted: bytes, key: bytes, aux: bytes) -> Tuple[bytes, bytes]:
    if len(encrypted) < 176:
        raise ValueError("symmetric scalable XMR content key is too short")
    magic_zero = bytes([
        0x7E, 0xE9, 0xED, 0x4A, 0xF7, 0x73, 0x22, 0x4F,
        0x00, 0xB8, 0xEA, 0x7E, 0xFB, 0x02, 0x7C, 0xBB,
    ])
    rgb = bytes(key[i] ^ magic_zero[i] for i in range(16))
    prime = _aes_ecb_encrypt(key, rgb)
    uplink = _aes_ecb_encrypt(prime, aux)
    secondary = _aes_ecb_encrypt(key, encrypted[128:144])
    step1 = _aes_ecb_encrypt(uplink, encrypted[144:])
    leaf = _aes_ecb_encrypt(secondary, step1)
    if len(leaf) < 32:
        raise ValueError("embedded symmetric XMR leaf license too short")
    return leaf[16:32], leaf[0:16]


def _decrypt_xmr_license(raw: bytes, encryption: _PREccKey) -> bytes:
    if len(raw) < 24 or raw[:4] != b"XMR\x00":
        raise ValueError("invalid XMR license header")
    objects: List[Tuple[int, bytes]] = []
    _parse_xmr_objects(raw[24:], objects)

    def _find_first(kind: int) -> Optional[bytes]:
        for k, d in objects:
            if k == kind:
                return d
        return None

    dev_data = _find_first(0x002A)
    if not dev_data or len(dev_data) < 4:
        raise ValueError("XMR object 0x002a not found")
    dev_len = struct.unpack_from(">H", dev_data, 2)[0]
    if dev_data[4 : 4 + dev_len] != encryption.public_bytes():
        raise ValueError("XMR public encryption key mismatch")

    content_data = _find_first(0x000A)
    if not content_data or len(content_data) < 22:
        raise ValueError("XMR object 0x000a not found")
    cipher_type, enc_len = struct.unpack_from(">HH", content_data, 18)
    encrypted = content_data[22 : 22 + enc_len]
    if cipher_type not in (3, 4, 6):
        raise ValueError(f"unsupported XMR cipher type {cipher_type}")
    decrypted = _ecc256_decrypt(encryption, encrypted)
    if len(decrypted) < 32:
        raise ValueError("decrypted XMR content key too short")
    integrity = decrypted[0:16]
    key = decrypted[16:32]

    aux_data = _find_first(0x0051)
    if aux_data is not None:
        even = bytes(decrypted[i] for i in range(0, len(decrypted), 2))
        odd = bytes(decrypted[i] for i in range(1, len(decrypted), 2))
        integrity = even[:16]
        key = odd[:16]
        if cipher_type == 6:
            aux_key = aux_data[6:22]
            key, integrity = _unwrap_symmetric_key(encrypted, key, aux_key)

    sig_data = _find_first(0x000B)
    if not sig_data or len(sig_data) < 4:
        raise ValueError("XMR object 0x000b not found")
    sig_len = struct.unpack_from(">H", sig_data, 2)[0]
    excluded = sig_len + 12
    mac = _aes_cmac(integrity, raw[: len(raw) - excluded])
    if mac != sig_data[4 : 4 + sig_len]:
        raise ValueError("XMR license integrity signature mismatch")
    return key


class PlayReadyCDM:
    def __init__(self, device_b64: str = DEFAULT_PLAYREADY_DEVICE_B64):
        data = _b64_decode(device_b64)
        if len(data) < 5 or data[:3] != b"PRD":
            raise ValueError("invalid PRD header")
        ver = data[3]
        if ver == 2:
            cert_len = struct.unpack_from(">I", data, 4)[0]
            keys_off = 8 + cert_len
            self.encryption = _PREccKey.from_private(data[keys_off : keys_off + 96])
            self.signing = _PREccKey.from_private(data[keys_off + 96 : keys_off + 192])
            self.certificate = data[8:keys_off]
        elif ver == 3:
            self.encryption = _PREccKey.from_private(data[100:196])
            self.signing = _PREccKey.from_private(data[196:292])
            cert_len = struct.unpack_from(">I", data, 292)[0]
            self.certificate = data[296 : 296 + cert_len]
        else:
            raise ValueError(f"unsupported PRD version {ver}")

    def build_challenge(self, wrm_header: str) -> str:
        ver = _wrm_header_version(wrm_header)
        protocol = 5 if ver == "4.3.0.0" else (4 if ver == "4.2.0.0" else 1)
        while True:
            xml_key = _PREccKey.generate()
            xb = xml_key.x.to_bytes(32, "big")
            if len(_util_to_bytes(xb)) == 32:
                break
        server_data = _ecc256_encrypt(WMRM_SERVER_X, WMRM_SERVER_Y, xml_key.x, xml_key.y)
        client_xml = (
            f"<Data><CertificateChains><CertificateChain> {_b64_encode(self.certificate)} </CertificateChain></CertificateChains>"
            '<Features><Feature Name="AESCBC"></Feature><REE><AESCBC></AESCBC></REE></Features></Data>'
        ).encode("utf-8")
        pad = 16 - (len(client_xml) % 16)
        client_xml += bytes([pad]) * pad
        iv, key = xb[:16], xb[16:32]
        client_data = iv + _aes_cbc_encrypt(key, iv, client_xml)
        nonce = secrets.token_bytes(16)
        now_unix = int(time.time())
        la = (
            '<LA xmlns="http://schemas.microsoft.com/DRM/2007/03/protocols" Id="SignedData" xml:space="preserve">'
            f"<Version>{protocol}</Version><ContentHeader>{wrm_header}</ContentHeader>"
            f"<CLIENTINFO><CLIENTVERSION>{PLAYREADY_CLIENT_VERSION}</CLIENTVERSION></CLIENTINFO>"
            f"<LicenseNonce>{_b64_encode(nonce)}</LicenseNonce><ClientTime>{now_unix}</ClientTime>"
            '<EncryptedData xmlns="http://www.w3.org/2001/04/xmlenc#" Type="http://www.w3.org/2001/04/xmlenc#Element">'
            '<EncryptionMethod Algorithm="http://www.w3.org/2001/04/xmlenc#aes128-cbc"></EncryptionMethod>'
            '<KeyInfo xmlns="http://www.w3.org/2000/09/xmldsig#">'
            '<EncryptedKey xmlns="http://www.w3.org/2001/04/xmlenc#">'
            '<EncryptionMethod Algorithm="http://schemas.microsoft.com/DRM/2007/03/protocols#ecc256"></EncryptionMethod>'
            '<KeyInfo xmlns="http://www.w3.org/2000/09/xmldsig#"><KeyName>WMRMServer</KeyName></KeyInfo>'
            f"<CipherData><CipherValue>{_b64_encode(server_data)}</CipherValue></CipherData>"
            "</EncryptedKey></KeyInfo>"
            f"<CipherData><CipherValue>{_b64_encode(client_data)}</CipherValue></CipherData>"
            "</EncryptedData></LA>"
        )
        la_digest = hashlib.sha256(la.encode("utf-8")).digest()
        signed_info = (
            '<SignedInfo xmlns="http://www.w3.org/2000/09/xmldsig#">'
            '<CanonicalizationMethod Algorithm="http://www.w3.org/TR/2001/REC-xml-c14n-20010315"></CanonicalizationMethod>'
            '<SignatureMethod Algorithm="http://schemas.microsoft.com/DRM/2007/03/protocols#ecdsa-sha256"></SignatureMethod>'
            '<Reference URI="#SignedData"><DigestMethod Algorithm="http://schemas.microsoft.com/DRM/2007/03/protocols#sha256"></DigestMethod>'
            f"<DigestValue>{_b64_encode(la_digest)}</DigestValue></Reference></SignedInfo>"
        )
        si_digest = hashlib.sha256(signed_info.encode("utf-8")).digest()
        sig_bytes = self.signing.sign_prehash(si_digest)
        challenge = (
            f'<Challenge xmlns="http://schemas.microsoft.com/DRM/2007/03/protocols/messages">{la}'
            f'<Signature xmlns="http://www.w3.org/2000/09/xmldsig#">{signed_info}'
            f"<SignatureValue>{_b64_encode(sig_bytes)}</SignatureValue>"
            f'<KeyInfo xmlns="http://www.w3.org/2000/09/xmldsig#"><KeyValue><ECCKeyValue><PublicKey>{_b64_encode(self.signing.public_bytes())}</PublicKey></ECCKeyValue></KeyValue></KeyInfo>'
            "</Signature></Challenge>"
        )
        return (
            '<?xml version="1.0" encoding="utf-8"?>'
            '<soap:Envelope xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance" xmlns:xsd="http://www.w3.org/2001/XMLSchema" xmlns:soap="http://schemas.xmlsoap.org/soap/envelope/">'
            f'<soap:Body><AcquireLicense xmlns="http://schemas.microsoft.com/DRM/2007/03/protocols"><challenge>{challenge}</challenge></AcquireLicense></soap:Body></soap:Envelope>'
        )

    def parse_license(self, license_xml: bytes) -> bytes:
        root = ET.fromstring(license_xml)
        payloads = []
        for parent in root.iter():
            p_tag = parent.tag.rsplit("}", 1)[-1]
            if p_tag == "Licenses":
                for child in parent:
                    c_tag = child.tag.rsplit("}", 1)[-1]
                    if c_tag == "License" and child.text and child.text.strip():
                        payloads.append(child.text.strip())
        if not payloads:
            raise ValueError("no License payload in PlayReady XML")
        return _decrypt_xmr_license(_b64_decode(payloads[0]), self.encryption)


def _pb_varint(v: int) -> bytes:
    out = bytearray()
    while v >= 0x80:
        out.append((v & 0x7F) | 0x80)
        v >>= 7
    out.append(v)
    return bytes(out)


def _pb_uint(field: int, v: int) -> bytes:
    return _pb_varint(field << 3) + _pb_varint(v)


def _pb_bytes(field: int, v: bytes) -> bytes:
    return _pb_varint((field << 3) | 2) + _pb_varint(len(v)) + v


def _pb_parse(data: bytes) -> List[Tuple[int, int, int, bytes]]:
    out = []
    pos = 0
    n = len(data)
    while pos < n:
        tag = 0
        shift = 0
        while True:
            b = data[pos]
            pos += 1
            tag |= (b & 0x7F) << shift
            if not (b & 0x80):
                break
            shift += 7
        fnum = tag >> 3
        wtype = tag & 7
        if wtype == 0:
            val = 0
            shift = 0
            while True:
                b = data[pos]
                pos += 1
                val |= (b & 0x7F) << shift
                if not (b & 0x80):
                    break
                shift += 7
            out.append((fnum, 0, val, b""))
        elif wtype == 1:
            pos += 8
            out.append((fnum, 1, 0, b""))
        elif wtype == 2:
            ln = 0
            shift = 0
            while True:
                b = data[pos]
                pos += 1
                ln |= (b & 0x7F) << shift
                if not (b & 0x80):
                    break
                shift += 7
            raw = data[pos : pos + ln]
            pos += ln
            out.append((fnum, 2, 0, raw))
        elif wtype == 5:
            pos += 4
            out.append((fnum, 5, 0, b""))
        else:
            raise ValueError(f"unsupported protobuf wire type {wtype}")
    return out


def _widevine_cenc_header(payload: bytes) -> bytes:
    if len(payload) >= 32 and payload[4:8] == b"pssh":
        if payload[12:28] != WIDEVINE_SYSTEM_ID:
            raise ValueError("not a Widevine pssh")
        pos = 28
        if payload[8] == 1:
            cnt = struct.unpack_from(">I", payload, pos)[0]
            pos += 4 + 16 * cnt
        n = struct.unpack_from(">I", payload, pos)[0]
        return payload[pos + 4 : pos + 4 + n]
    return (
        _pb_uint(1, 1)
        + _pb_bytes(2, payload)
        + _pb_bytes(3, b"")
        + _pb_bytes(4, b"")
        + _pb_bytes(6, b"")
    )


class WidevineCDM:
    def __init__(self, device_b64: str = DEFAULT_WIDEVINE_DEVICE_B64):
        data = _b64_decode(device_b64)
        if len(data) < 9 or data[:3] != b"WVD" or data[3] != 2:
            raise ValueError("invalid WVD v2 device")
        pos = 7
        key_len = struct.unpack_from(">H", data, pos)[0]
        key_der = data[pos + 2 : pos + 2 + key_len]
        pos += 2 + key_len
        cid_len = struct.unpack_from(">H", data, pos)[0]
        self.client_id = data[pos + 2 : pos + 2 + cid_len]
        if _CRYPTO_BACKEND == "cryptography":
            self.priv_key = _crypto_ser.load_der_private_key(key_der, password=None)
        else:
            self.priv_key = _PyRSA.import_key(key_der)

    def build_challenge(self, wv_uri: str, kid_hex: str = "") -> Tuple[bytes, bytes, str]:
        cenc_header = b""
        kid_bytes = b""
        if "base64," in wv_uri:
            raw_pssh = _b64_decode(wv_uri.split("base64,", 1)[1])
            if raw_pssh:
                cenc_header = _widevine_cenc_header(raw_pssh)
        if not cenc_header:
            if not kid_hex:
                m = re.search(r"skd://(?:.*/)?([A-Fa-f0-9]{32})", wv_uri, re.I)
                kid_hex = m.group(1).lower() if m else ""
            if not kid_hex:
                raise ValueError("missing Widevine PSSH or KID")
            kid_bytes = bytes.fromhex(kid_hex)
            cenc_header = _widevine_cenc_header(kid_bytes)
        req_uri = wv_uri
        if not req_uri.lower().startswith("data:") and len(kid_bytes) == 16:
            req_uri = "data:;base64," + _b64_encode(kid_bytes)

        hex_chars = "ABCDEF0123456789"
        rnd = secrets.token_bytes(16)
        req_id = ("".join(hex_chars[b & 15] for b in rnd) + "01" + "0" * 14).encode("ascii")
        cenc = _pb_bytes(1, cenc_header) + _pb_uint(2, 1) + _pb_bytes(3, req_id)
        content_id = _pb_bytes(1, cenc)
        nonce = int.from_bytes(secrets.token_bytes(4), "big") % 0xFFFFFFFF
        msg = (
            _pb_bytes(1, self.client_id)
            + _pb_bytes(2, content_id)
            + _pb_uint(3, 1)
            + _pb_uint(4, int(time.time()) & 0xFFFFFFFF)
            + _pb_uint(6, 21)
            + _pb_uint(7, nonce)
        )
        if _CRYPTO_BACKEND == "cryptography":
            sig = self.priv_key.sign(
                msg,
                _asym_padding.PSS(mgf=_asym_padding.MGF1(_crypto_hashes.SHA1()), salt_length=20),
                _crypto_hashes.SHA1(),
            )
        else:
            sig = _PyPSS.new(self.priv_key, salt_bytes=20).sign(_PySHA1.new(msg))
        signed = _pb_uint(1, 1) + _pb_bytes(2, msg) + _pb_bytes(3, sig)
        return signed, msg, req_uri

    def parse_license(self, license_bytes: bytes, req_msg: bytes) -> bytes:
        fields = _pb_parse(license_bytes)
        enc_sk = next((raw for f, w, _, raw in reversed(fields) if f == 4 and w == 2), None)
        if not enc_sk:
            raise ValueError("Widevine license missing session key")
        if _CRYPTO_BACKEND == "cryptography":
            session_key = self.priv_key.decrypt(
                enc_sk,
                _asym_padding.OAEP(
                    mgf=_asym_padding.MGF1(algorithm=_crypto_hashes.SHA1()),
                    algorithm=_crypto_hashes.SHA1(),
                    label=None,
                ),
            )
        else:
            session_key = _PyOAEP.new(self.priv_key, hashAlgo=_PySHA1).decrypt(enc_sk)
        enc_key = _aes_cmac(session_key, b"\x01ENCRYPTION\x00" + req_msg + struct.pack(">I", 128))
        msg_raw = next((raw for f, w, _, raw in reversed(fields) if f == 2 and w == 2), b"")
        for f, w, _, raw in _pb_parse(msg_raw):
            if f != 3 or w != 2:
                continue
            cf = _pb_parse(raw)
            kt = next((v for fn, wt, v, _ in reversed(cf) if fn == 4 and wt == 0), None)
            if kt != 2:
                continue
            iv = next((r for fn, wt, _, r in reversed(cf) if fn == 2 and wt == 2), b"")
            enc_ck = next((r for fn, wt, _, r in reversed(cf) if fn == 3 and wt == 2), b"")
            if len(iv) != 16 or not enc_ck or len(enc_ck) % 16 != 0:
                continue
            dec = _aes_cbc_decrypt(enc_key, iv, enc_ck)
            pad = dec[-1]
            if 1 <= pad <= 16 and dec[-pad:] == bytes([pad]) * pad:
                unpadded = dec[:-pad]
                if len(unpadded) == 16:
                    return unpadded
        raise ValueError("no content key in Widevine license")


_CONTAINER_HEAD_ZERO = {
    b"moov", b"trak", b"mdia", b"minf", b"stbl", b"dinf", b"edts",
    b"mvex", b"moof", b"traf", b"udta", b"sinf", b"schi",
}


class Atom:
    __slots__ = ("kind", "is_tree", "data", "children")

    def __init__(self, kind: bytes, is_tree: bool, data: bytearray, children: Optional[List["Atom"]] = None):
        self.kind = kind
        self.is_tree = is_tree
        self.data = data
        self.children = children if children is not None else []

    def clone(self) -> "Atom":
        return Atom(
            self.kind,
            self.is_tree,
            bytearray(self.data),
            [c.clone() for c in self.children] if self.is_tree else [],
        )

    def size(self) -> int:
        payload = len(self.data)
        if self.is_tree:
            for c in self.children:
                payload += c.size()
        return payload + 16 if payload + 8 > 0xFFFFFFFF else payload + 8

    def encode_into(self, out: bytearray):
        sz = self.size()
        if sz > 0xFFFFFFFF:
            out.extend(struct.pack(">I4sQ", 1, self.kind, sz))
        else:
            out.extend(struct.pack(">I4s", sz, self.kind))
        out.extend(self.data)
        if self.is_tree:
            for c in self.children:
                c.encode_into(out)

    def to_bytes(self) -> bytes:
        out = bytearray()
        self.encode_into(out)
        return bytes(out)

    def child(self, kind: bytes) -> Optional["Atom"]:
        for c in self.children:
            if c.kind == kind:
                return c
        return None

    def all(self, kind: bytes) -> List["Atom"]:
        return [c for c in self.children if c.kind == kind]

    def path(self, *kinds: bytes) -> Optional["Atom"]:
        cur: Optional[Atom] = self
        for k in kinds:
            if cur is None:
                return None
            cur = cur.child(k)
        return cur

    def version(self) -> int:
        return self.data[0] if self.data else 0


def _list_spans(data: bytes, start: int, end: int) -> List[Tuple[bytes, int, int, int]]:
    spans = []
    pos = start
    while pos < end:
        if end - pos < 8:
            break
        sz = struct.unpack_from(">I", data, pos)[0]
        kind = data[pos + 4 : pos + 8]
        hdr = 8
        if sz == 1:
            if end - pos < 16:
                break
            sz = struct.unpack_from(">Q", data, pos + 8)[0]
            hdr = 16
        elif sz == 0:
            sz = end - pos
        if sz < hdr or pos + sz > end:
            break
        spans.append((kind, pos, hdr, pos + sz))
        pos += sz
    return spans


def _container_head(kind: bytes, payload: bytes) -> Optional[int]:
    if kind in _CONTAINER_HEAD_ZERO:
        return 0
    if kind == b"stsd":
        return 8
    if kind == b"encv":
        return 78
    if kind == b"enca":
        if len(payload) >= 10:
            ver = struct.unpack_from(">H", payload, 8)[0]
            if ver == 1:
                return 44
            if ver == 2:
                return 64
        return 28
    if kind == b"meta":
        return 0 if payload.startswith(b"hdlr") else 4
    return None


def _atom_from_span(data: bytes, kind: bytes, start: int, hdr: int, end: int) -> Atom:
    payload = data[start + hdr : end]
    head = _container_head(kind, payload)
    if head is not None and head <= len(payload):
        children = [
            _atom_from_span(payload, ck, cs, ch, ce)
            for ck, cs, ch, ce in _list_spans(payload, head, len(payload))
        ]
        return Atom(kind, True, bytearray(payload[:head]), children)
    return Atom(kind, False, bytearray(payload))


def _parse_bmff(data: bytes) -> List[Atom]:
    return [_atom_from_span(data, k, s, h, e) for k, s, h, e in _list_spans(data, 0, len(data))]


def _tkhd_track_id(trak: Atom) -> int:
    tkhd = trak.child(b"tkhd")
    at = 20 if tkhd.version() == 1 else 12
    return struct.unpack_from(">I", tkhd.data, at)[0]


def _parse_tenc(atom: Atom) -> dict:
    d = atom.data
    ver = d[0]
    pattern = d[5]
    crypt_blocks = (pattern >> 4) if ver > 0 else 0
    skip_blocks = (pattern & 0x0F) if ver > 0 else 0
    protected = d[6]
    iv_size = d[7]
    const_iv = b""
    if protected == 1 and iv_size == 0 and len(d) > 24:
        n = d[24]
        const_iv = bytes(d[25 : 25 + n])
    return {
        "crypt_blocks": crypt_blocks,
        "skip_blocks": skip_blocks,
        "iv_size": iv_size,
        "constant_iv": const_iv,
    }


def _parse_trex(atom: Atom) -> dict:
    tid, desc, dur, sz, flags = struct.unpack_from(">IIIII", atom.data, 4)
    return {"track_id": tid, "description": desc, "duration": dur, "size": sz, "flags": flags}


def _parse_tfhd(atom: Atom) -> dict:
    d = atom.data
    flags = struct.unpack_from(">I", d, 0)[0] & 0x00FFFFFF
    tid = struct.unpack_from(">I", d, 4)[0]
    pos = 8
    out = {
        "track_id": tid,
        "flags": flags,
        "has_base_offset": False,
        "base_data_offset": 0,
        "has_description": False,
        "description": 0,
        "has_duration": False,
        "duration": 0,
        "has_size": False,
        "size": 0,
    }
    if flags & 0x01:
        out["has_base_offset"] = True
        out["base_data_offset"] = struct.unpack_from(">Q", d, pos)[0]
        pos += 8
    if flags & 0x02:
        out["has_description"] = True
        out["description"] = struct.unpack_from(">I", d, pos)[0]
        pos += 4
    if flags & 0x08:
        out["has_duration"] = True
        out["duration"] = struct.unpack_from(">I", d, pos)[0]
        pos += 4
    if flags & 0x10:
        out["has_size"] = True
        out["size"] = struct.unpack_from(">I", d, pos)[0]
        pos += 4
    return out


def _parse_trun(atom: Atom, tfhd: dict, trex: Optional[dict]) -> Tuple[Optional[int], List[int]]:
    d = atom.data
    flags = struct.unpack_from(">I", d, 0)[0] & 0x00FFFFFF
    count = struct.unpack_from(">I", d, 4)[0]
    pos = 8
    data_offset = None
    if flags & 0x01:
        data_offset = struct.unpack_from(">i", d, pos)[0]
        pos += 4
    if flags & 0x04:
        pos += 4
    has_dur = bool(flags & 0x100)
    has_size = bool(flags & 0x200)
    has_flags = bool(flags & 0x400)
    has_cto = bool(flags & 0x800)
    default_sz = tfhd["size"] if tfhd["has_size"] else (trex["size"] if trex else 0)
    sizes = []
    for _ in range(count):
        if has_dur:
            pos += 4
        if has_size:
            sz = struct.unpack_from(">I", d, pos)[0]
            pos += 4
        else:
            sz = default_sz
        if has_flags:
            pos += 4
        if has_cto:
            pos += 4
        sizes.append(sz)
    return data_offset, sizes


def _is_piff_senc(atom: Atom) -> bool:
    return atom.kind == b"uuid" and len(atom.data) >= 16 and bytes(atom.data[:16]) == PIFF_SENC_UUID


def _is_encryption_box(atom: Atom) -> bool:
    if atom.kind in (b"saiz", b"saio", b"senc") or _is_piff_senc(atom):
        return True
    if atom.kind in (b"sbgp", b"sgpd") and len(atom.data) >= 8:
        if bytes(atom.data[4:8]) in (b"seig", b"seam"):
            return True
    return False


def _seig_info(traf: Atom) -> Optional[dict]:
    sbgps = [a for a in traf.all(b"sbgp") if len(a.data) >= 16 and bytes(a.data[4:8]) == b"seig"]
    sgpds = [a for a in traf.all(b"sgpd") if len(a.data) >= 16 and bytes(a.data[4:8]) == b"seig"]
    if not sbgps or not sgpds:
        return None
    sb = sbgps[-1].data
    sg = sgpds[-1].data
    sb_ver = sb[0]
    sb_pos = 12 if sb_ver == 1 else 8
    if len(sb) < sb_pos + 12:
        return None
    cnt = struct.unpack_from(">I", sb, sb_pos)[0]
    if cnt != 1:
        return None
    idx = struct.unpack_from(">I", sb, sb_pos + 8)[0]
    if idx < 65537:
        return None
    target_entry = idx - 65537
    sg_ver = sg[0]
    sg_pos = 8
    default_len = 0
    if sg_ver == 1:
        default_len = struct.unpack_from(">I", sg, sg_pos)[0]
        sg_pos += 4
    if sg_ver >= 2:
        sg_pos += 4
    if sg_pos + 4 > len(sg):
        return None
    ecnt = struct.unpack_from(">I", sg, sg_pos)[0]
    sg_pos += 4
    if ecnt == 0 or target_entry >= ecnt:
        return None
    for ei in range(ecnt):
        entry_len = default_len
        if sg_ver == 1 and default_len == 0:
            if sg_pos + 4 > len(sg):
                return None
            entry_len = struct.unpack_from(">I", sg, sg_pos)[0]
            sg_pos += 4
        if sg_pos + 20 > len(sg):
            return None
        pattern = sg[sg_pos + 1]
        is_protected = sg[sg_pos + 2]
        iv_size = sg[sg_pos + 3]
        const_iv = b""
        consumed = 20
        if is_protected == 1 and iv_size == 0 and sg_pos + 21 <= len(sg):
            civ_len = sg[sg_pos + 20]
            if sg_pos + 21 + civ_len <= len(sg):
                const_iv = bytes(sg[sg_pos + 21 : sg_pos + 21 + civ_len])
                consumed = 21 + civ_len
        if ei == target_entry:
            return {
                "crypt_blocks": pattern >> 4,
                "skip_blocks": pattern & 0x0F,
                "is_protected": is_protected,
                "iv_size": iv_size,
                "constant_iv": const_iv,
            }
        sg_pos += entry_len if entry_len > 0 else consumed
    return None


def _parse_senc(payload: bytes, iv_hint: int) -> Tuple[List[bytes], List[List[Tuple[int, int]]]]:
    flags = struct.unpack_from(">I", payload, 0)[0] & 0x00FFFFFF
    count = struct.unpack_from(">I", payload, 4)[0]
    body = payload[8:]
    if not (flags & 0x02):
        iv_sz = iv_hint if iv_hint else (len(body) // count if count else 0)
        if iv_sz in (8, 16) and count * iv_sz <= len(body):
            return [bytes(body[i * iv_sz : (i + 1) * iv_sz]) for i in range(count)], []
        return [], []

    def _try_decode(sz: int):
        p = 0
        blen = len(body)
        ivs = []
        subs_all = []
        for _ in range(count):
            if sz > 0:
                if p + sz > blen:
                    return None
                ivs.append(bytes(body[p : p + sz]))
                p += sz
            if p + 2 > blen:
                return None
            n_sub = struct.unpack_from(">H", body, p)[0]
            p += 2
            if p + n_sub * 6 > blen:
                return None
            subs = []
            for _ in range(n_sub):
                cl, pr = struct.unpack_from(">HI", body, p)
                p += 6
                subs.append((cl, pr))
            subs_all.append(subs)
        if p != blen:
            return None
        return ivs, subs_all

    cands = [iv_hint] if iv_hint else [0, 8, 16]
    for c in cands:
        res = _try_decode(c)
        if res is not None:
            return res
    return [], []


def _cenc_ctr_inplace(key: bytes, sample: memoryview, iv16: bytes, subs: List[Tuple[int, int]]):
    if not subs:
        sample[:] = _aes_ctr_decrypt(key, iv16, bytes(sample))
        return
    slen = len(sample)
    ranges = []
    pos = 0
    for cl, pr in subs:
        pos += cl
        end = min(pos + pr, slen)
        if pos < end:
            ranges.append((pos, end))
        pos += pr
    if not ranges:
        return
    if len(ranges) == 1:
        s, e = ranges[0]
        sample[s:e] = _aes_ctr_decrypt(key, iv16, bytes(sample[s:e]))
        return
    packed = b"".join(sample[s:e] for s, e in ranges)
    dec = _aes_ctr_decrypt(key, iv16, packed)
    dec_mv = memoryview(dec)
    off = 0
    for s, e in ranges:
        ln = e - s
        sample[s:e] = dec_mv[off : off + ln]
        off += ln
    dec_mv.release()


def _cenc_cbcs_range_inplace(key: bytes, view: memoryview, iv16: bytes, crypt_bytes: int, skip_bytes: int):
    size = len(view)
    if size < 16:
        return
    if skip_bytes == 0:
        blk = size & ~0xF
        if blk > 0:
            view[:blk] = _aes_cbc_decrypt(key, iv16, bytes(view[:blk]))
        return
    if crypt_bytes == 0 or size < crypt_bytes:
        return
    stride = crypt_bytes + skip_bytes
    count = (size - crypt_bytes) // stride + 1
    if count == 1:
        view[:crypt_bytes] = _aes_cbc_decrypt(key, iv16, bytes(view[:crypt_bytes]))
        return
    limit = count * stride
    packed = b"".join(view[p : p + crypt_bytes] for p in range(0, limit, stride))
    dec = _aes_cbc_decrypt(key, iv16, packed)
    dec_mv = memoryview(dec)
    for i, p in enumerate(range(0, limit, stride)):
        q = i * crypt_bytes
        view[p : p + crypt_bytes] = dec_mv[q : q + crypt_bytes]
    dec_mv.release()


def _cenc_cbcs_inplace(key: bytes, sample: memoryview, iv16: bytes, subs: List[Tuple[int, int]], tenc: dict):
    crypt_bytes = int(tenc.get("crypt_blocks") or 0) * 16
    skip_bytes = int(tenc.get("skip_blocks") or 0) * 16
    if not subs:
        _cenc_cbcs_range_inplace(key, sample, iv16, crypt_bytes, skip_bytes)
        return
    pos = 0
    slen = len(sample)
    for cl, pr in subs:
        pos += cl
        if pr > 0 and pos + pr <= slen:
            _cenc_cbcs_range_inplace(key, sample[pos : pos + pr], iv16, crypt_bytes, skip_bytes)
        pos += pr


class MVStream:
    def __init__(self, raw_init: bytes, track_base: int, keep_handler: Optional[bytes] = None):
        self.init_atoms = _parse_bmff(raw_init)
        moov = next((a for a in self.init_atoms if a.kind == b"moov"), None)
        if moov is None or moov.child(b"mvex") is None:
            raise RuntimeError("missing fragmented MP4 init")

        self.tracks: Dict[int, dict] = {}
        self.ids: Dict[int, int] = {}
        self.origin: Dict[int, int] = {}
        self.track_handlers: Dict[int, str] = {}
        self.dropped_tracks: Dict[int, str] = {}

        all_traks = moov.all(b"trak")
        matched_tids = set()
        for trak in all_traks:
            tid = _tkhd_track_id(trak)
            hdlr = trak.path(b"mdia", b"hdlr")
            htype = bytes(hdlr.data[8:12]) if (hdlr and len(hdlr.data) >= 12) else b""
            hname = htype.decode("latin1", errors="ignore")
            self.track_handlers[tid] = hname
            if keep_handler and htype == keep_handler:
                matched_tids.add(tid)

        if keep_handler and matched_tids:
            self.keep_tids = matched_tids
            kept_moov_children = []
            for c in moov.children:
                if c.kind == b"trak":
                    tid = _tkhd_track_id(c)
                    if tid not in self.keep_tids:
                        self.dropped_tracks[tid] = self.track_handlers.get(tid, "")
                        continue
                if c.kind == b"pssh":
                    continue
                kept_moov_children.append(c)
            moov.children = kept_moov_children
        else:
            self.keep_tids = set(self.track_handlers.keys())
            moov.children = [c for c in moov.children if c.kind != b"pssh"]

        for i, trak in enumerate(moov.all(b"trak")):
            tid = _tkhd_track_id(trak)
            self.ids[tid] = track_base + i
            stsd = trak.path(b"mdia", b"minf", b"stbl", b"stsd")
            prot = None
            prot_by_sdi: Dict[int, Optional[dict]] = {}
            if stsd is not None:
                for sdi_idx, entry in enumerate(stsd.children, start=1):
                    if entry.kind not in (b"encv", b"enca"):
                        prot_by_sdi[sdi_idx] = None
                        continue
                    sinf_idx = next((idx for idx, c in enumerate(entry.children) if c.kind == b"sinf"), -1)
                    if sinf_idx < 0:
                        prot_by_sdi[sdi_idx] = None
                        continue
                    sinf = entry.children.pop(sinf_idx)
                    frma = sinf.child(b"frma")
                    schm = sinf.child(b"schm")
                    tenc_atom = sinf.path(b"schi", b"tenc")
                    if frma and len(frma.data) >= 4:
                        entry.kind = bytes(frma.data[:4])
                    entry_prot = None
                    if schm and len(schm.data) >= 8 and tenc_atom:
                        entry_prot = {
                            "scheme": bytes(schm.data[4:8]),
                            "tenc": _parse_tenc(tenc_atom),
                        }
                        if prot is None:
                            prot = entry_prot
                    prot_by_sdi[sdi_idx] = entry_prot
            self.tracks[tid] = {"protection": prot, "prot_by_sdi": prot_by_sdi, "trex": None}

        mvex = moov.child(b"mvex")
        if mvex:
            kept_mvex = []
            for c in mvex.children:
                if c.kind == b"trex":
                    tx = _parse_trex(c)
                    if tx["track_id"] not in self.keep_tids:
                        continue
                    if tx["track_id"] in self.tracks:
                        self.tracks[tx["track_id"]]["trex"] = tx
                kept_mvex.append(c)
            mvex.children = kept_mvex

        self.clear_init = self._encode_atoms(self.init_atoms)

    @staticmethod
    def _encode_atoms(atoms: List[Atom]) -> bytes:
        out = bytearray()
        for a in atoms:
            a.encode_into(out)
        return bytes(out)

    def _muxed_init_atoms(self) -> List[Atom]:
        cloned = [a.clone() for a in self.init_atoms]
        moov = next(a for a in cloned if a.kind == b"moov")
        for trak in moov.all(b"trak"):
            tid = _tkhd_track_id(trak)
            tkhd = trak.child(b"tkhd")
            at = 20 if tkhd.version() == 1 else 12
            struct.pack_into(">I", tkhd.data, at, self.ids[tid])
        mvex = moov.child(b"mvex")
        if mvex:
            for trex_atom in mvex.all(b"trex"):
                tx = _parse_trex(trex_atom)
                struct.pack_into(">I", trex_atom.data, 4, self.ids[tx["track_id"]])
        return cloned

    @staticmethod
    def _debug_check_nal(sample_bytes: bytes) -> str:
        n = len(sample_bytes)
        if n < 5:
            return f"short({n})"
        pos = 0
        nal_types = []
        bad = False
        while pos + 4 <= n and len(nal_types) < 8:
            ln = struct.unpack_from(">I", sample_bytes, pos)[0]
            pos += 4
            if ln == 0 or pos + ln > n:
                bad = True
                break
            hdr = sample_bytes[pos]
            if hdr & 0x80:
                bad = True
                break
            nal_types.append(hdr & 0x1F)
            pos += ln
        ok = (not bad) and (len(nal_types) > 0)
        return f"nal_ok={ok} types={nal_types} len={n} hex={sample_bytes[:12].hex()}"

    def fragment(self, raw: bytes, key: Optional[bytes], mux: bool, sequence: int, rebase_tfdt: bool = True, debug_label: str = "") -> Tuple[bytes, int]:
        spans = _list_spans(raw, 0, len(raw))
        out = bytearray()
        pending_moof: Optional[Atom] = None
        pending_start = 0
        moof_count = 0

        for kind, start, hdr, end in spans:
            if kind == b"moof":
                pending_moof = _atom_from_span(raw, kind, start, hdr, end)
                pending_start = start
            elif kind == b"mdat" and pending_moof is not None:
                moof = pending_moof
                moof_start = pending_start
                pending_moof = None
                payload_start = start + hdr
                mdat = bytearray(raw[payload_start:end])
                orig_moof_size = moof.size()

                if key:
                    self._decrypt_fragment(moof, moof_start, mdat, payload_start, key)

                stripped_tids = []
                kept_moof_children = []
                for c in moof.children:
                    if c.kind == b"traf":
                        tfhd_a = c.child(b"tfhd")
                        if tfhd_a and len(tfhd_a.data) >= 8:
                            tid = struct.unpack_from(">I", tfhd_a.data, 4)[0]
                            if tid not in self.keep_tids:
                                stripped_tids.append(tid)
                                continue
                    kept_moof_children.append(c)
                moof.children = kept_moof_children

                self._normalize(moof, mux, sequence + moof_count, rebase_tfdt=rebase_tfdt)
                new_moof_size = moof.size()
                delta = orig_moof_size - new_moof_size
                moof_out_offset = len(out)

                for traf in moof.all(b"traf"):
                    tfhd_atom = traf.child(b"tfhd")
                    has_bdo = bool(tfhd_atom and len(tfhd_atom.data) >= 16 and (struct.unpack_from(">I", tfhd_atom.data, 0)[0] & 0x01))
                    if has_bdo:
                        old_bdo = struct.unpack_from(">Q", tfhd_atom.data, 8)[0]
                        if old_bdo >= payload_start:
                            new_bdo = max(0, old_bdo + (moof_out_offset - moof_start) - delta)
                            struct.pack_into(">Q", tfhd_atom.data, 8, new_bdo)
                            adjust_trun = False
                        else:
                            new_bdo = max(0, old_bdo + (moof_out_offset - moof_start))
                            struct.pack_into(">Q", tfhd_atom.data, 8, new_bdo)
                            adjust_trun = True
                    else:
                        adjust_trun = True

                    if adjust_trun and delta != 0:
                        for trun in traf.all(b"trun"):
                            if len(trun.data) >= 12 and (struct.unpack_from(">I", trun.data, 0)[0] & 0x01):
                                off = struct.unpack_from(">i", trun.data, 8)[0]
                                struct.pack_into(">i", trun.data, 8, off - delta)

                if not stripped_tids:
                    self._single_trun_offset(moof, hdr)

                if debug_label:
                    trun_offs = [
                        struct.unpack_from(">i", trun.data, 8)[0]
                        for traf in moof.all(b"traf")
                        for trun in traf.all(b"trun")
                        if len(trun.data) >= 12 and (struct.unpack_from(">I", trun.data, 0)[0] & 0x01)
                    ]
                    mdat_rel = (trun_offs[0] - (new_moof_size + hdr)) if trun_offs else -1
                    head_hex = bytes(mdat[mdat_rel : mdat_rel + 12]).hex() if 0 <= mdat_rel < len(mdat) else "OOB"
                    print(
                        f"🔎 [MV OUT] {debug_label} moof={orig_moof_size}->{new_moof_size} "
                        f"stripped={stripped_tids} trunOff={trun_offs} mdatRel={mdat_rel} head={head_hex}"
                    )

                moof.encode_into(out)

                sz = hdr + len(mdat)
                if hdr == 16:
                    out.extend(struct.pack(">I4sQ", 1, b"mdat", sz))
                else:
                    out.extend(struct.pack(">I4s", sz, b"mdat"))
                out.extend(mdat)
                moof_count += 1

        if not out:
            raise RuntimeError("missing or incomplete media fragment")
        return bytes(out), moof_count

    def _decrypt_fragment(self, moof: Atom, moof_start: int, mdat: bytearray, payload_start: int, key: bytes):
        mv = memoryview(mdat)
        decrypted_any = False
        for traf in moof.all(b"traf"):
            tfhd_atom = traf.child(b"tfhd")
            if not tfhd_atom:
                continue
            tfhd = _parse_tfhd(tfhd_atom)
            ti = self.tracks.get(tfhd["track_id"])
            if not ti:
                continue
            sdi = tfhd["description"] if tfhd["has_description"] else ((ti["trex"]["description"] if ti["trex"] else 1) or 1)
            prot_map = ti.get("prot_by_sdi") or {}
            prot = prot_map[sdi] if sdi in prot_map else ti["protection"]
            if not prot:
                continue
            senc_atom = traf.child(b"senc")
            senc_payload = bytes(senc_atom.data) if senc_atom else None
            if senc_payload is None:
                for c in traf.children:
                    if _is_piff_senc(c):
                        senc_payload = bytes(c.data[16:])
                        break
            if senc_payload is None:
                continue

            seig = _seig_info(traf)
            if seig is not None and seig["is_protected"] == 0:
                continue
            eff_tenc = dict(prot["tenc"])
            if seig is not None:
                eff_tenc["iv_size"] = seig["iv_size"]
                if seig["constant_iv"]:
                    eff_tenc["constant_iv"] = seig["constant_iv"]
                if seig["crypt_blocks"] or seig["skip_blocks"]:
                    eff_tenc["crypt_blocks"] = seig["crypt_blocks"]
                    eff_tenc["skip_blocks"] = seig["skip_blocks"]
            hint = eff_tenc["iv_size"]
            senc_ivs, senc_subs = _parse_senc(senc_payload, hint)
            base = tfhd["base_data_offset"] if tfhd["has_base_offset"] else moof_start

            ranges = []
            cursor = 0
            for trun_atom in traf.all(b"trun"):
                data_offset, sizes = _parse_trun(trun_atom, tfhd, ti["trex"])
                if data_offset is not None:
                    at = (base + data_offset) - payload_start
                    if at < 0 or at >= len(mdat):
                        alt = (moof_start + data_offset) - payload_start
                        at = alt if 0 <= alt < len(mdat) else cursor
                else:
                    at = cursor
                for sz in sizes:
                    if at < 0 or at + sz > len(mdat):
                        break
                    ranges.append((at, at + sz))
                    at += sz
                cursor = at

            const_iv = eff_tenc["constant_iv"]
            iv_buf = (const_iv + bytes(16))[:16]
            per_sample = len(senc_ivs) == len(ranges)

            for i, (r_start, r_end) in enumerate(ranges):
                subs = senc_subs[i] if i < len(senc_subs) else []
                if per_sample:
                    v = senc_ivs[i]
                    iv_buf = (v + bytes(16))[:16] if len(v) < 16 else v[:16]
                if prot["scheme"] == b"cenc":
                    _cenc_ctr_inplace(key, mv[r_start:r_end], iv_buf, subs)
                else:
                    _cenc_cbcs_inplace(key, mv[r_start:r_end], iv_buf, subs, eff_tenc)
            decrypted_any = True

        mv.release()
        if not decrypted_any:
            return

        for traf in moof.all(b"traf"):
            traf.children = [c for c in traf.children if not _is_encryption_box(c)]

        moof.children = [c for c in moof.children if c.kind != b"pssh"]

    def _normalize(self, moof: Atom, mux: bool, sequence: int, rebase_tfdt: bool = True):
        if rebase_tfdt:
            for traf in moof.all(b"traf"):
                tfhd_atom = traf.child(b"tfhd")
                tfdt_atom = traf.child(b"tfdt")
                if not tfhd_atom or not tfdt_atom:
                    continue
                tid = struct.unpack_from(">I", tfhd_atom.data, 4)[0]
                ver = tfdt_atom.version()
                stamp = struct.unpack_from(">Q", tfdt_atom.data, 4)[0] if ver == 1 else struct.unpack_from(">I", tfdt_atom.data, 4)[0]
                if tid not in self.origin:
                    self.origin[tid] = stamp
                new_stamp = max(0, stamp - self.origin[tid])
                if ver == 1:
                    struct.pack_into(">Q", tfdt_atom.data, 4, new_stamp)
                else:
                    struct.pack_into(">I", tfdt_atom.data, 4, new_stamp & 0xFFFFFFFF)
        if mux:
            mfhd = moof.child(b"mfhd")
            if mfhd and len(mfhd.data) >= 8:
                struct.pack_into(">I", mfhd.data, 4, sequence)
            for traf in moof.all(b"traf"):
                tfhd_atom = traf.child(b"tfhd")
                if tfhd_atom and len(tfhd_atom.data) >= 8:
                    old_id = struct.unpack_from(">I", tfhd_atom.data, 4)[0]
                    if old_id in self.ids:
                        struct.pack_into(">I", tfhd_atom.data, 4, self.ids[old_id])

    @staticmethod
    def _single_trun_offset(moof: Atom, mdat_header: int):
        truns = [trun for traf in moof.all(b"traf") for trun in traf.all(b"trun")]
        if len(truns) != 1:
            return
        trun = truns[0]
        if len(trun.data) >= 12 and (struct.unpack_from(">I", trun.data, 0)[0] & 0x01):
            struct.pack_into(">i", trun.data, 8, moof.size() + mdat_header)


def mux_init(video: MVStream, audio: MVStream, duration: float) -> bytes:
    merged = video._muxed_init_atoms()
    other = audio._muxed_init_atoms()
    moov = next(a for a in merged if a.kind == b"moov")
    other_moov = next(a for a in other if a.kind == b"moov")

    for trak in other_moov.all(b"trak"):
        last_idx = max((i for i, c in enumerate(moov.children) if c.kind == b"trak"), default=-1)
        if last_idx >= 0:
            moov.children.insert(last_idx + 1, trak.clone())
        else:
            moov.children.append(trak.clone())

    mvex = moov.child(b"mvex")
    other_mvex = other_moov.child(b"mvex")
    if mvex and other_mvex:
        for trex in other_mvex.all(b"trex"):
            mvex.children.append(trex.clone())

    def _timescale(atom: Atom) -> int:
        return struct.unpack_from(">I", atom.data, 20 if atom.version() == 1 else 12)[0]

    def _set_ver_field(atom: Atom, v0: int, v1: int, val: int):
        if atom.version() == 1:
            struct.pack_into(">Q", atom.data, v1, val)
        else:
            struct.pack_into(">I", atom.data, v0, val & 0xFFFFFFFF)

    mvhd = moov.child(b"mvhd")
    movie_dur = int(duration * _timescale(mvhd))
    next_id = 1
    for trak in moov.all(b"trak"):
        tid = _tkhd_track_id(trak)
        tkhd = trak.child(b"tkhd")
        if tkhd:
            _set_ver_field(tkhd, 20, 28, movie_dur)
        mdhd = trak.path(b"mdia", b"mdhd")
        if mdhd:
            _set_ver_field(mdhd, 16, 24, int(duration * _timescale(mdhd)))
        if tid >= next_id:
            next_id = tid + 1
    _set_ver_field(mvhd, 16, 24, movie_dur)
    struct.pack_into(">I", mvhd.data, 108 if mvhd.version() == 1 else 96, next_id)
    return MVStream._encode_atoms(merged)


_HLS_ATTR_RE = re.compile(r'([A-Z0-9-]+)=(?:"([^"]*)"|([^,]*))(?:,|$)')


def parse_hls_attrs(value: str) -> Dict[str, str]:
    res = {}
    for m in _HLS_ATTR_RE.finditer(value):
        res[m.group(1)] = m.group(2) if m.group(2) is not None else m.group(3)
    return res


def parse_mv_media_playlist(text: str, playlist_url: str) -> dict:
    init_seg = None
    first_init = None
    cur_pr = ""
    cur_wv = ""
    cur_fp = ""
    first_pr = ""
    first_wv = ""
    first_fp = ""
    pending_dur = 0.0
    pending_range = None
    pending_discontinuity = False
    next_offset = 0
    timeline = 0.0
    segments = []

    def _byterange(val: str, default_off: int) -> Tuple[int, int]:
        parts = val.replace('"', "").strip().split("@")
        length = int(parts[0])
        start = int(parts[1]) if len(parts) > 1 else default_off
        return start, start + length - 1

    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        if line.startswith("#EXT-X-KEY:"):
            a = parse_hls_attrs(line[11:])
            if a.get("METHOD") == "NONE":
                cur_pr = ""
                cur_wv = ""
                cur_fp = ""
                continue
            kf = a.get("KEYFORMAT", "").lower()
            uri = a.get("URI", "")
            if kf == "com.microsoft.playready":
                cur_pr = uri
                if not first_pr and uri:
                    first_pr = uri
            elif kf == "urn:uuid:edef8ba9-79d6-4ace-a3c8-27dcd51d21ed":
                cur_wv = uri
                if not first_wv and uri:
                    first_wv = uri
            elif kf == "com.apple.streamingkeydelivery":
                cur_fp = uri
                if not first_fp and uri and "P000000" not in uri:
                    first_fp = uri
            else:
                ul = uri.lower()
                if ul.startswith("data:"):
                    if not cur_pr:
                        cur_pr = uri
                    if not first_pr:
                        first_pr = uri
                elif ul.startswith("skd://"):
                    if not cur_fp:
                        cur_fp = uri
                    if not first_fp and "P000000" not in uri:
                        first_fp = uri
        elif line.startswith("#EXT-X-MAP:"):
            a = parse_hls_attrs(line[11:])
            uri = a.get("URI", "")
            if not uri:
                raise RuntimeError("MV M3U8 missing #EXT-X-MAP URI")
            init_url = urllib.parse.urljoin(playlist_url, uri)
            br = a.get("BYTERANGE", "")
            if br:
                s, e = _byterange(br, 0)
                init_seg = {"url": init_url, "start": s, "end": e}
                next_offset = e + 1
            else:
                init_seg = {"url": init_url, "start": None, "end": None}
            if first_init is None:
                first_init = init_seg
        elif line == "#EXT-X-DISCONTINUITY":
            pending_discontinuity = True
        elif line.startswith("#EXTINF:"):
            try:
                pending_dur = float(line[8:].split(",", 1)[0].strip())
            except Exception:
                pending_dur = 0.0
        elif line.startswith("#EXT-X-BYTERANGE:"):
            s, e = _byterange(line[17:], next_offset)
            next_offset = e + 1
            pending_range = (s, e)
        elif not line.startswith("#"):
            seg_url = urllib.parse.urljoin(playlist_url, line)
            if pending_range is not None:
                s, e = pending_range
                pending_range = None
            else:
                s, e = None, None
            segments.append({
                "url": seg_url,
                "start": s,
                "end": e,
                "time": timeline,
                "duration": pending_dur,
                "discontinuity": pending_discontinuity,
                "prKey": cur_pr,
                "wvKey": cur_wv,
                "fpKey": cur_fp,
            })
            timeline += pending_dur
            pending_dur = 0.0
            pending_discontinuity = False

    final_init = first_init or init_seg
    if not final_init or not segments:
        raise RuntimeError("MV M3U8 missing init or segments")

    for seg in segments:
        if not seg["prKey"] and not seg["wvKey"] and not seg["fpKey"]:
            continue
        if seg["fpKey"] and "P000000" in seg["fpKey"].upper() and not seg["prKey"] and not seg["wvKey"]:
            continue
        if not seg["prKey"] and first_pr:
            seg["prKey"] = first_pr
        if not seg["wvKey"] and first_wv:
            seg["wvKey"] = first_wv
        if not seg["fpKey"] and first_fp:
            seg["fpKey"] = first_fp

    return {
        "init": final_init,
        "segments": segments,
        "duration": timeline,
        "prUri": first_pr,
        "wvUri": first_wv,
        "fpUri": first_fp,
    }


playready_cdm = PlayReadyCDM()
widevine_cdm = WidevineCDM()