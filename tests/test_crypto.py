"""Crypto round-trip and per-opcode key-selection tests (C0264b logic)."""

import os

from alfred2mqtt.protocol import crypto


def test_aes_block_roundtrip():
    key = os.urandom(16)
    block = os.urandom(16)
    assert crypto.decrypt_payload(crypto.encrypt_payload(block, key), key) == block


def test_key_for_heartbeat_is_plaintext():
    kr = crypto.KeyRing(b"\x01" * 12)
    assert kr.key_for(crypto.OP_HEARTBEAT) is None


def test_key_for_auth_uses_password1_and_2():
    kr = crypto.KeyRing(b"\x01" * 12, b"\x02" * 4)
    key = kr.key_for(crypto.OP_AUTH)
    assert key == b"\x01" * 12 + b"\x02" * 4
    assert len(key) == 16


def test_key_for_bind_uses_password1_only():
    kr = crypto.KeyRing(b"\x01" * 12, b"\x02" * 4)
    key = kr.key_for(crypto.OP_BIND)
    assert key == b"\x01" * 12 + b"\x00" * 4


def test_other_opcodes_need_session_token():
    kr = crypto.KeyRing(b"\x01" * 12, b"\x02" * 4)
    assert kr.key_for(crypto.OP_SETTINGS) is None      # no session yet
    kr.set_session_from_auth_reply(b"\x00\xaa\xbb\xcc\xdd\x00")
    assert kr.session_token == b"\xaa\xbb\xcc\xdd"
    assert kr.key_for(crypto.OP_SETTINGS) == b"\x01" * 12 + b"\xaa\xbb\xcc\xdd"


def test_auth_reply_key_is_password1_and_2():
    # The 0x08 auth reply decrypts with p1||p2 (C0264b.a()), independent of any
    # session token — the reply is what mints the token.
    kr = crypto.KeyRing(b"\x01" * 12, b"\x02" * 4)
    assert kr.auth_reply_key() == b"\x01" * 12 + b"\x02" * 4
    assert len(kr.auth_reply_key()) == 16


def test_auth_reply_key_none_without_password2():
    assert crypto.KeyRing(b"\x01" * 12).auth_reply_key() is None


def test_bind_reply_key_is_password1_padded():
    # The 0x08 bind reply decrypts with password1 padded to 16 (password2 is
    # the thing the reply carries, so it cannot be in the key yet).
    kr = crypto.KeyRing(b"\x01" * 12)
    assert kr.bind_reply_key() == b"\x01" * 12 + b"\x00" * 4
