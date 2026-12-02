"""Pure crypto/encoding helpers for the Alfred cloud API (no I/O).

Everything here mirrors the app (com.alfred.home v1.9.25082001):

* seal_password  - E.a.Y / B0.b.t: NaCl crypto_box of the sign-in password.
* sign_headers   - core/net/api/z.java: the HMAC request signature.
* unwrap_secret  - B0.b.r + ExtKdsLock.getPassword1/2: Blowfish-unwrap the cloud's
                   base64 password1/password2 into the byte[] the BLE protocol uses.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import os
import re
import time
from urllib.parse import urlsplit

from cryptography.hazmat.primitives.ciphers import Cipher, modes
from cryptography.hazmat.primitives import padding
from nacl.public import Box, PrivateKey, PublicKey

try:  # cryptography >= 43 moved the legacy ciphers
    from cryptography.hazmat.decrepit.ciphers.algorithms import Blowfish
except ImportError:  # pragma: no cover
    from cryptography.hazmat.primitives.ciphers.algorithms import Blowfish  # type: ignore

_HEX = re.compile(r"^[0-9a-fA-F]+$")


def mask_email(email: str) -> str:
    """c***@example.com - for logs."""
    user, _, host = (email or "").partition("@")
    return f"{user[:1]}***@{host}" if host else "***"


def normalise_username(email: str) -> str:
    """E.a.h0: the app lowercases and trims the account name."""
    return (email or "").strip().lower()


# -- sign-in password box ----------------------------------------------------

def seal_password(password: str, client_secret_b64: str, server_pub_b64: str,
                  nonce: bytes | None = None) -> tuple[str, str]:
    """Return (password_b64, nonce_b64) for /v1/signin.

    password_b64 = base64(MAC(16) || ciphertext): the app takes its TweetNaCl
    crypto_box output (16 zero bytes + MAC + ct) and strips the leading zeros
    (E.a.r), which is exactly NaCl's detached-prefix-free form PyNaCl returns.

    E.a.r strips *every* leading zero byte, so it would also eat a MAC that
    happens to start with 0x00 (1 in 256) and the server could not open it. We
    avoid that by drawing a new nonce until MAC[0] != 0.
    """
    box = Box(PrivateKey(base64.b64decode(client_secret_b64)),
              PublicKey(base64.b64decode(server_pub_b64)))
    msg = password.encode("utf-8")
    while True:
        n = nonce if nonce is not None else os.urandom(24)
        ct = box.encrypt(msg, n).ciphertext   # MAC(16) || ciphertext
        if ct[0] != 0 or nonce is not None:
            return base64.b64encode(ct).decode(), base64.b64encode(n).decode()


# -- request signature -------------------------------------------------------

def _sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _b64url_nopad(raw: bytes) -> str:
    return base64.b64encode(raw).decode().replace("+", "-").replace("/", "_").rstrip("=")


def sign_headers(url: str, body: bytes, access_token: str, sign_token: str,
                 now_ms: int | None = None) -> dict[str, str]:
    """Authorization + X-UAC-Signature for a signed POST (z.java).

    `body` must be the exact bytes that are sent. The signed path is the URL's
    encoded path including the /api prefix.
    """
    ts = str(now_ms if now_ms is not None else int(time.time() * 1000))
    path = urlsplit(url).path
    canon = f"POST\n{path}\n{_sha256_hex(body)}\n"
    string_to_sign = f"HMAC-SHA256\n{ts}\n{_sha256_hex(canon.encode())}"
    sig = _b64url_nopad(hmac.new(sign_token.encode(), string_to_sign.encode(),
                                 hashlib.sha256).digest())
    return {"Authorization": f"Bearer {access_token}",
            "X-UAC-Signature": f"UAC1-HMAC-SHA256;{ts};{sig}"}


# -- unwrapping the lock secrets --------------------------------------------

def blowfish_ecb_decrypt(key: bytes, data: bytes) -> bytes:
    """Blowfish/ECB/PKCS5Padding decrypt (what the app's B0.b.r does)."""
    dec = Cipher(Blowfish(key), modes.ECB()).decryptor()
    padded = dec.update(data) + dec.finalize()
    unp = padding.PKCS7(64).unpadder()
    return unp.update(padded) + unp.finalize()


def blowfish_ecb_encrypt(key: bytes, data: bytes) -> bytes:
    """Inverse of blowfish_ecb_decrypt (used by tests and the Frida probe)."""
    pad = padding.PKCS7(64).padder()
    enc = Cipher(Blowfish(key), modes.ECB()).encryptor()
    return enc.update(pad.update(data) + pad.finalize()) + enc.finalize()


def unwrap_secret(value: str, crypto_key: bytes, want_len: int) -> bytes:
    """password1/password2 from the cloud -> the raw `want_len`-byte BLE key.

    The cloud sends base64(Blowfish(hex string + 1 terminator byte)); the app
    decrypts it and hex-decodes (ExtKdsLock.getPassword1 = k.l(B0.b.r(...)), and
    k.l reads length/2 pairs, so the odd trailing byte is ignored). Verified
    against the real lock: the trailing byte is a non-printable terminator.

    B0.b.r returns its input unchanged when decryption fails, so a value that is
    already plain hex of the right length is accepted too. Anything else raises
    ValueError so we never write a wrong-length key.
    """
    value = (value or "").strip()
    if not value:
        raise ValueError("empty secret")
    hexstr: str | None = None
    try:
        pt = blowfish_ecb_decrypt(crypto_key, base64.b64decode(value, validate=True))
        n = want_len * 2
        if len(pt) == n + 1 and pt[n] < 0x20:   # hex + terminator byte
            pt = pt[:n]
        hexstr = pt.decode("ascii")
    except Exception:  # noqa: BLE001 - fall through to the plain-hex form
        hexstr = None
    if hexstr is None or not _HEX.match(hexstr):
        if _HEX.match(value):
            hexstr = value
        else:
            raise ValueError("secret is neither Blowfish-wrapped nor plain hex")
    raw = bytes.fromhex(hexstr)
    if len(raw) != want_len:
        raise ValueError(f"secret decodes to {len(raw)} bytes, expected {want_len}")
    return raw


def hex_id(value: str, want_len: int) -> str:
    """systemId: a plain hex string (k.l, no Blowfish). Validate and lowercase."""
    v = (value or "").strip()
    if not _HEX.match(v) or len(v) != want_len * 2:
        raise ValueError(f"id is not {want_len} bytes of hex")
    return v.lower()
