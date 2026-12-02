"""The Alfred/Kaadas 20-byte application frame.

Both transports (direct Bluetooth and the Wi-Fi Bridge via the cloud) carry this
exact frame, so this module is the one source of truth for the on-wire bytes.
See PROTOCOL.md for the field map and how it was recovered.

    offset 0: flags  bit0=payload encrypted, bit1=frame longer than 20 bytes
    offset 1: TSN  transaction sequence number (see TsnCounter)
    offset 2: checksum = sum(plaintext payload bytes) & 0xFF
    offset 3: opcode
    offset 4: 16-byte payload (AES-128 when encrypted, else plaintext)

The payload is always 16 bytes; commands zero-pad. The checksum is over the
*plaintext* payload even when the wire bytes are encrypted.

**TSN (offset 1) — REQUIRED for encrypted commands.** The app's
`AlfredLockTaskQueue` assigns a non-zero, per-command incrementing sequence
number here before every write (it wraps 1..255, skipping 0); the lock echoes
it in the reply, and it **silently drops encrypted command frames whose TSN is
0** (plaintext heartbeats are exempt — which long masked this). Live-confirmed
2026-12-01: auth `0x01` with TSN=0 got no reply; the identical frame with a
non-zero TSN returned the `0x08` session-key report. So a real session must use
a `TsnCounter`, not a fixed 0.
"""

from __future__ import annotations

import threading
from dataclasses import dataclass

PAYLOAD_LEN = 16
FRAME_LEN = 20

FLAG_ENCRYPTED = 0x01
FLAG_LONG = 0x02


class TsnCounter:
    """Per-connection transaction-sequence allocator, mirroring the app.

    Yields 1..255 then wraps, always skipping 0 (the lock treats 0 as 'no TSN'
    and ignores encrypted commands carrying it). Thread-safe so the BLE transport
    and heartbeat task can share one.
    """

    def __init__(self) -> None:
        self._v = 0
        self._lock = threading.Lock()

    def next(self) -> int:
        with self._lock:
            self._v = (self._v + 1) & 0xFF
            if self._v == 0:
                self._v = 1
            return self._v


def ack_frame(tsn: int) -> bytes:
    """The app's ack for a lock report (``B0.b.h(tsn, 0)``): 20 zero bytes with
    the report's TSN at offset 1 and opcode 0x00. Without it the lock resends
    each report (we saw every one three times, ~0.5 s apart)."""
    frame = bytearray(FRAME_LEN)
    frame[1] = tsn & 0xFF
    return bytes(frame)


def checksum(payload: bytes) -> int:
    """Frame checksum: low byte of the sum of the plaintext payload bytes."""
    return sum(payload) & 0xFF


def _pad16(payload: bytes) -> bytes:
    if len(payload) > PAYLOAD_LEN:
        raise ValueError(f"payload too long: {len(payload)} > {PAYLOAD_LEN}")
    return payload + b"\x00" * (PAYLOAD_LEN - len(payload))


def build(opcode: int, payload: bytes, *, wire_payload: bytes | None = None,
          seq: int = 0) -> bytes:
    """Assemble a 20-byte frame.

    `payload` is the 16-byte plaintext (used for the checksum). `wire_payload`,
    if given, is the encrypted 16 bytes that actually go on the wire; pass it
    with the encrypted bytes and this sets the encrypted flag. When omitted the
    plaintext is sent and the frame is marked unencrypted.

    `seq` is the TSN written at offset 1. It MUST be non-zero for encrypted
    commands or the lock ignores them (see module docstring); use a TsnCounter.
    It does not affect the checksum (offset 2 covers the payload only).
    """
    plain = _pad16(payload)
    flags = 0
    body = plain
    if wire_payload is not None:
        if len(wire_payload) != PAYLOAD_LEN:
            raise ValueError("encrypted payload must be 16 bytes")
        flags |= FLAG_ENCRYPTED
        body = wire_payload
    frame = bytearray(FRAME_LEN)
    frame[0] = flags
    frame[1] = seq & 0xFF
    frame[2] = checksum(plain)      # checksum is always over plaintext
    frame[3] = opcode & 0xFF
    frame[4:4 + PAYLOAD_LEN] = body
    return bytes(frame)


@dataclass
class Frame:
    opcode: int
    payload: bytes          # the 16 wire bytes (still encrypted if `encrypted`)
    encrypted: bool
    flags: int
    checksum: int
    tsn: int = 0            # offset-1 transaction sequence number (echoed by the lock)

    @property
    def long(self) -> bool:
        return bool(self.flags & FLAG_LONG)


def parse(frame: bytes) -> Frame:
    """Parse a received 20-byte frame. Does not decrypt the payload."""
    if len(frame) < FRAME_LEN:
        raise ValueError(f"short frame: {len(frame)} bytes")
    flags = frame[0]
    return Frame(
        opcode=frame[3],
        payload=bytes(frame[4:4 + PAYLOAD_LEN]),
        encrypted=bool(flags & FLAG_ENCRYPTED),
        flags=flags,
        checksum=frame[2],
        tsn=frame[1],
    )


def checksum_ok(frame: Frame, plaintext_payload: bytes) -> bool:
    """Validate a parsed frame's checksum against its decrypted payload."""
    return frame.checksum == checksum(_pad16(plaintext_payload))
