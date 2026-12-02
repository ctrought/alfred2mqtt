"""Payload encryption and per-opcode key derivation.

Mirrors the app's native `encryptPayload(data, key)` and `C0264b` key manager
(see PROTOCOL.md). The payload is a single 16-byte AES-128 block.

AES mode is **AES-128-ECB**, confirmed from `libalfredjni.so` (it exports
`aes128_ecb_encrypt`/`aes128_ecb_decrypt` and asserts "key must be 16 bytes for
AES-128", "data length must be multiple of 16"). MODE stays selectable only for
testing.
"""

from __future__ import annotations

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

KEY_LEN = 16
BLOCK = 16

# AES-128-ECB, confirmed from the native lib (see module docstring). "cbc"
# (zero IV) is kept only as a fallback knob for testing.
MODE = "ecb"

# Opcodes, from m.java / gateway/a.java. See PROTOCOL.md for the full table.
OP_AUTH = 0x01
OP_QUERY = 0x02
OP_CODES = 0x03
OP_SETTINGS = 0x06
OP_BASE_INFO = 0x12
OP_BIND = 0x13
OP_PARAM = 0x17
OP_HEARTBEAT = 0xAA

# Notify opcodes (names from the app's own log strings in u.java)
NOTIFY_OPERATION = 0x05     # "operation report": locked/unlocked + how + who
NOTIFY_ALARM = 0x07         # "alarm report": tamper, low battery, ...
NOTIFY_AUTH = 0x08          # "encryption key report": the session token
NOTIFY_RECORD = 0x1A        # "records report" (ML2 models, instead of 0x05)
NOTIFY_OPERATION_EX = 0x1B  # "operation ex report" (corridor mode)

# Lock-to-app frames the app acknowledges with frames.ack_frame (u.java). The
# replies to plain queries (0x04, 0x19, 0x3A) are not acked.
ACKED_NOTIFIES = frozenset({0x05, 0x07, 0x08, 0x0C, 0x0F, 0x11, 0x12, 0x17,
                            0x1A, 0x1B, 0x1C})


def _cipher(key: bytes):
    if len(key) != KEY_LEN:
        raise ValueError(f"key must be {KEY_LEN} bytes, got {len(key)}")
    if MODE == "cbc":
        return Cipher(algorithms.AES(key), modes.CBC(b"\x00" * BLOCK))
    return Cipher(algorithms.AES(key), modes.ECB())


def encrypt_payload(payload: bytes, key: bytes) -> bytes:
    """AES-encrypt one 16-byte payload block with a 16-byte key."""
    if len(payload) != BLOCK:
        raise ValueError(f"payload must be {BLOCK} bytes")
    enc = _cipher(key).encryptor()
    return enc.update(payload) + enc.finalize()


def decrypt_payload(payload: bytes, key: bytes) -> bytes:
    """AES-decrypt one 16-byte payload block with a 16-byte key."""
    if len(payload) != BLOCK:
        raise ValueError(f"payload must be {BLOCK} bytes")
    dec = _cipher(key).decryptor()
    return dec.update(payload) + dec.finalize()


def _pad_key(*parts: bytes) -> bytes:
    """Concatenate key parts and zero-pad/truncate to 16 bytes (C0264b)."""
    joined = b"".join(parts)
    if len(joined) > KEY_LEN:
        return joined[:KEY_LEN]
    return joined + b"\x00" * (KEY_LEN - len(joined))


class KeyRing:
    """Per-connection key material and the per-opcode key selection of C0264b.

    password1/password2 come from devices.json; session_token is the
    4 bytes recovered from the authentication reply each connection.
    """

    def __init__(self, password1: bytes, password2: bytes | None = None) -> None:
        self.password1 = password1
        self.password2 = password2
        self.session_token: bytes | None = None

    def set_session_from_auth_reply(self, plaintext_reply: bytes) -> None:
        """Extract the 4-byte session token: bytes [1..5) of the decrypted reply."""
        if len(plaintext_reply) < 5:
            raise ValueError("auth reply too short for session token")
        self.session_token = plaintext_reply[1:5]

    def auth_reply_key(self) -> bytes | None:
        """Key that decrypts the 0x08 reply to an **auth** (0x01) request.

        Mirrors the app's dedicated `C0264b.a()` path (not `c(opcode)`): the
        auth reply is decrypted with password1||password2, then the session
        token is bytes [1..5). Returns None until password2 is known.
        """
        if self.password2 is None:
            return None
        return _pad_key(self.password1, self.password2)

    def bind_reply_key(self) -> bytes:
        """Key that decrypts the 0x08 reply to a **bind** (0x13) request.

        The bind reply is decrypted with password1 padded to 16 (password2 is
        not yet known — it is what the reply carries, at bytes [1..5)).
        """
        return _pad_key(self.password1)

    def key_for(self, opcode: int) -> bytes | None:
        """The 16-byte AES key for an opcode, or None to send it in plaintext."""
        if opcode == OP_HEARTBEAT:
            return None
        if opcode == OP_AUTH:
            if self.password2 is None:
                return None
            return _pad_key(self.password1, self.password2)
        if opcode == OP_BIND:
            return _pad_key(self.password1)
        if self.session_token is None:
            return None
        return _pad_key(self.password1, self.session_token)
