"""Alfred cloud crypto helpers: password box, request signature, secret unwrap."""

import base64
import hashlib
import hmac

import pytest
from nacl.public import Box, PrivateKey

from alfred2mqtt.cloud import crypto
from alfred2mqtt.cloud.crypto import (blowfish_ecb_decrypt, blowfish_ecb_encrypt,
                                      hex_id, mask_email, normalise_username,
                                      seal_password, sign_headers, unwrap_secret)
from conftest import CRYPTO_KEY, KEY_A, KEY_B, wrap


def test_seal_password_opens_with_server_key():
    server, client = PrivateKey.generate(), PrivateKey.generate()
    pw, nonce = seal_password("s3cret ✓", base64.b64encode(bytes(client)).decode(),
                              base64.b64encode(bytes(server.public_key)).decode())
    box = Box(server, client.public_key)
    assert box.decrypt(base64.b64decode(pw), base64.b64decode(nonce)) == "s3cret ✓".encode()
    assert len(base64.b64decode(nonce)) == 24


def test_seal_password_redraws_nonce_when_mac_starts_with_zero(monkeypatch):
    """The app strips every leading zero byte, which would eat such a MAC."""
    server, client = PrivateKey.generate(), PrivateKey.generate()
    calls = []

    class FakeBox:
        def __init__(self, *a): pass

        def encrypt(self, msg, nonce):
            calls.append(nonce)
            ct = (b"\x00" if len(calls) == 1 else b"\x07") + b"x" * 20
            return type("E", (), {"ciphertext": ct})()

    monkeypatch.setattr(crypto, "Box", FakeBox)
    pw, _ = seal_password("pw", base64.b64encode(bytes(client)).decode(),
                          base64.b64encode(bytes(server.public_key)).decode())
    assert len(calls) == 2 and base64.b64decode(pw)[0] == 7


def test_seal_password_fixed_nonce_is_deterministic():
    server, client = PrivateKey.generate(), PrivateKey.generate()
    a = (base64.b64encode(bytes(client)).decode(), base64.b64encode(bytes(server.public_key)).decode())
    n = bytes(range(24))
    assert seal_password("pw", *a, nonce=n) == seal_password("pw", *a, nonce=n)


def test_sign_headers_known_answer():
    url, body, ts = "https://lock.example/api/v3/dev/detail", b'{"meta":{},"data":1}', 1700000000123
    got = sign_headers(url, body, "AT", "ST", now_ms=ts)
    canon = "POST\n/api/v3/dev/detail\n" + hashlib.sha256(body).hexdigest() + "\n"
    sts = f"HMAC-SHA256\n{ts}\n" + hashlib.sha256(canon.encode()).hexdigest()
    mac = hmac.new(b"ST", sts.encode(), hashlib.sha256).digest()
    sig = base64.urlsafe_b64encode(mac).decode().rstrip("=")
    assert got == {"Authorization": "Bearer AT",
                   "X-UAC-Signature": f"UAC1-HMAC-SHA256;{ts};{sig}"}
    assert "=" not in sig and "+" not in sig and "/" not in sig


def test_sign_headers_binds_body_and_path():
    base = sign_headers("https://h/api/a", b"x", "AT", "ST", now_ms=1)
    assert sign_headers("https://h/api/a", b"y", "AT", "ST", now_ms=1) != base
    assert sign_headers("https://h/api/b", b"x", "AT", "ST", now_ms=1) != base
    assert sign_headers("https://other/api/a", b"x", "AT", "ST", now_ms=1) == base


def test_blowfish_roundtrip():
    for n in (0, 1, 7, 8, 24, 25):
        data = bytes(range(n))
        assert blowfish_ecb_decrypt(CRYPTO_KEY, blowfish_ecb_encrypt(CRYPTO_KEY, data)) == data


def test_unwrap_secret_wrapped():
    assert unwrap_secret(wrap(KEY_A), CRYPTO_KEY, 12) == KEY_A
    assert unwrap_secret(wrap(KEY_B), CRYPTO_KEY, 4) == KEY_B


def test_unwrap_secret_without_terminator_byte():
    plain = base64.b64encode(blowfish_ecb_encrypt(CRYPTO_KEY, KEY_B.hex().encode())).decode()
    assert unwrap_secret(plain, CRYPTO_KEY, 4) == KEY_B


def test_unwrap_secret_plain_hex_fallback():
    assert unwrap_secret(KEY_A.hex(), CRYPTO_KEY, 12) == KEY_A


@pytest.mark.parametrize("bad", ["", "   ", "not base64 !!", "zz" * 12, "ab" * 5])
def test_unwrap_secret_rejects_garbage(bad):
    with pytest.raises(ValueError):
        unwrap_secret(bad, CRYPTO_KEY, 12)


def test_unwrap_secret_rejects_wrong_length():
    with pytest.raises(ValueError):
        unwrap_secret(wrap(KEY_A), CRYPTO_KEY, 4)


def test_unwrap_secret_wrong_key_does_not_return_junk():
    with pytest.raises(ValueError):
        unwrap_secret(wrap(KEY_A), bytes(10), 12)


def test_hex_id():
    assert hex_id("0A0B0C0D0E0F1011", 8) == "0a0b0c0d0e0f1011"
    for bad in ("", "0A", "ZZ0B0C0D0E0F1011"):
        with pytest.raises(ValueError):
            hex_id(bad, 8)


def test_username_and_mask():
    assert normalise_username("  Me@Example.COM ") == "me@example.com"
    assert mask_email("someone@example.com") == "s***@example.com"
    assert mask_email("nonsense") == "***"
