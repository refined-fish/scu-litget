"""Minimal SM2 public-key encryption (GB/T 32918.4) with SM3, as required by SCU IDaaS password login.

The SCU login page encrypts the password client-side with SM2 (ciphertext layout C1||C2||C3, C1 as an
uncompressed point with 0x04 prefix, Base64 encoded) before sending it over TLS. Existing Python
packages were unsuitable (e.g. `gmssl` draws the ephemeral key from `random` and mangles public keys
via `str.lstrip("04")`), so this small, test-covered implementation is used instead.
SM3 uses OpenSSL via hashlib when available and falls back to a pure-Python implementation.
"""

from __future__ import annotations

import base64
import hashlib
import secrets

# sm2p256v1 curve parameters
P = int("FFFFFFFEFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFF00000000FFFFFFFFFFFFFFFF", 16)
A = int("FFFFFFFEFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFF00000000FFFFFFFFFFFFFFFC", 16)
B = int("28E9FA9E9D9F5E344D5A9E4BCF6509A7F39789F515AB8F92DDBCBD414D940E93", 16)
N = int("FFFFFFFEFFFFFFFFFFFFFFFFFFFFFFFF7203DF6B21C6052B53BBF40939D54123", 16)
G = (
    int("32C4AE2C1F1981195F9904466A39C9948FE30BBFF2660BE1715A4589334C74C7", 16),
    int("BC3736A2F4F6779C59BDCEE36B692153D0A9877CC62A474002DF32E52139F0A0", 16),
)

Point = tuple[int, int] | None

# --------------------------------------------------------------------------- SM3

_MASK = 0xFFFFFFFF
_IV = (0x7380166F, 0x4914B2B9, 0x172442D7, 0xDA8A0600, 0xA96F30BC, 0x163138AA, 0xE38DEE4D, 0xB0FB0E4E)


def _rotl(x: int, n: int) -> int:
    n %= 32
    return ((x << n) | (x >> (32 - n))) & _MASK


def _p0(x: int) -> int:
    return x ^ _rotl(x, 9) ^ _rotl(x, 17)


def _p1(x: int) -> int:
    return x ^ _rotl(x, 15) ^ _rotl(x, 23)


def _sm3_pure(data: bytes) -> bytes:
    bit_len = len(data) * 8
    pad = (56 - (len(data) + 1) % 64) % 64
    msg = data + b"\x80" + b"\x00" * pad + bit_len.to_bytes(8, "big")
    v = list(_IV)
    for off in range(0, len(msg), 64):
        block = msg[off : off + 64]
        w = [int.from_bytes(block[i * 4 : i * 4 + 4], "big") for i in range(16)]
        for j in range(16, 68):
            w.append(_p1(w[j - 16] ^ w[j - 9] ^ _rotl(w[j - 3], 15)) ^ _rotl(w[j - 13], 7) ^ w[j - 6])
        w1 = [w[j] ^ w[j + 4] for j in range(64)]
        a, b, c, d, e, f, g, h = v
        for j in range(64):
            t = 0x79CC4519 if j < 16 else 0x7A879D8A
            a12 = _rotl(a, 12)
            ss1 = _rotl((a12 + e + _rotl(t, j)) & _MASK, 7)
            ss2 = ss1 ^ a12
            if j < 16:
                ff, gg = a ^ b ^ c, e ^ f ^ g
            else:
                ff, gg = (a & b) | (a & c) | (b & c), (e & f) | (~e & g)
            tt1 = (ff + d + ss2 + w1[j]) & _MASK
            tt2 = (gg + h + ss1 + w[j]) & _MASK
            d, c, b, a = c, _rotl(b, 9), a, tt1
            h, g, f, e = g, _rotl(f, 19), e, _p0(tt2)
        v = [x ^ y for x, y in zip(v, (a, b, c, d, e, f, g, h), strict=True)]
    return b"".join(x.to_bytes(4, "big") for x in v)


def sm3(data: bytes) -> bytes:
    try:
        return hashlib.new("sm3", data).digest()
    except (ValueError, TypeError):
        return _sm3_pure(data)


def _kdf(z: bytes, klen: int) -> bytes:
    out = b""
    ct = 1
    while len(out) < klen:
        out += sm3(z + ct.to_bytes(4, "big"))
        ct += 1
    return out[:klen]


# --------------------------------------------------------------------------- curve arithmetic


def _on_curve(pt: Point) -> bool:
    if pt is None:
        return False
    x, y = pt
    return 0 <= x < P and 0 <= y < P and (y * y - (x * x * x + A * x + B)) % P == 0


def _add(p1: Point, p2: Point) -> Point:
    if p1 is None:
        return p2
    if p2 is None:
        return p1
    x1, y1 = p1
    x2, y2 = p2
    if x1 == x2:
        if (y1 + y2) % P == 0:
            return None
        lam = (3 * x1 * x1 + A) * pow(2 * y1, -1, P) % P
    else:
        lam = (y2 - y1) * pow(x2 - x1, -1, P) % P
    x3 = (lam * lam - x1 - x2) % P
    return x3, (lam * (x1 - x3) - y1) % P


def _mul(k: int, pt: Point) -> Point:
    result: Point = None
    addend = pt
    while k:
        if k & 1:
            result = _add(result, addend)
        addend = _add(addend, addend)
        k >>= 1
    return result


def _decode_public_key(public_key: bytes) -> tuple[int, int]:
    if len(public_key) == 65 and public_key[0] == 4:
        public_key = public_key[1:]
    if len(public_key) != 64:
        raise ValueError("SM2 public key must be a 64-byte (or 0x04-prefixed 65-byte) uncompressed point")
    pt = (int.from_bytes(public_key[:32], "big"), int.from_bytes(public_key[32:], "big"))
    if not _on_curve(pt):
        raise ValueError("SM2 public key is not on the sm2p256v1 curve")
    return pt


# --------------------------------------------------------------------------- public API


def encrypt(public_key: bytes, plaintext: bytes) -> bytes:
    """Return C1(0x04||x1||y1) || C2 || C3."""
    q = _decode_public_key(public_key)
    while True:
        k = secrets.randbelow(N - 1) + 1
        c1 = _mul(k, G)
        s = _mul(k, q)
        assert c1 is not None and s is not None
        x2 = s[0].to_bytes(32, "big")
        y2 = s[1].to_bytes(32, "big")
        t = _kdf(x2 + y2, len(plaintext))
        if any(t):
            break
    c2 = bytes(m ^ k_ for m, k_ in zip(plaintext, t, strict=True))
    c3 = sm3(x2 + plaintext + y2)
    return b"\x04" + c1[0].to_bytes(32, "big") + c1[1].to_bytes(32, "big") + c2 + c3


def decrypt(private_key: int, ciphertext: bytes) -> bytes:
    """Inverse of `encrypt` (used for self-tests)."""
    if ciphertext[:1] == b"\x04":
        ciphertext = ciphertext[1:]
    c1 = (int.from_bytes(ciphertext[:32], "big"), int.from_bytes(ciphertext[32:64], "big"))
    c2, c3 = ciphertext[64:-32], ciphertext[-32:]
    if not _on_curve(c1):
        raise ValueError("Invalid C1 point")
    s = _mul(private_key, c1)
    assert s is not None
    x2, y2 = s[0].to_bytes(32, "big"), s[1].to_bytes(32, "big")
    t = _kdf(x2 + y2, len(c2))
    msg = bytes(c ^ k_ for c, k_ in zip(c2, t, strict=True))
    if sm3(x2 + msg + y2) != c3:
        raise ValueError("SM2 C3 digest mismatch")
    return msg


def public_key_for(private_key: int) -> bytes:
    pt = _mul(private_key, G)
    assert pt is not None
    return b"\x04" + pt[0].to_bytes(32, "big") + pt[1].to_bytes(32, "big")


def encrypt_password_b64(public_key_b64: str, password: str) -> str:
    """Mirror of the IDaaS front-end `SM2.encryptUseB64(publicKey, password).b64`."""
    pub = base64.b64decode(public_key_b64)
    return base64.b64encode(encrypt(pub, password.encode("utf-8"))).decode("ascii")
