"""High-level command/response helpers over the frame + crypto layers.

Turns a Command or settings change into the opcode + 16-byte payload to send,
and decodes base info, state words and activity records into model types.
See PROTOCOL.md for the field maps.
"""

from __future__ import annotations

import calendar
import struct
import time
from dataclasses import dataclass

from . import crypto, frames
from ..model import Command, EventKind, LockEvent, LockState, LockStatus

# --- lock state bitfield (AlfredLockStates.setValue) -----------------------

BIT_OBLIQUE = 1        # &1 == 0 -> latch thrown
BIT_MAINLOCK = 2       # &2 == 0 -> deadbolt LOCKED
BIT_INSIDE = 4
BIT_DOOR = 1 << 4      # (v>>4)&1 -> door sensor
BIT_SAFE = 32
BIT_INIT_ADMIN = 64    # &64 == 0 -> admin codes set
BIT_AUTOLOCK = 128
BIT_AWAY = 256
BIT_POWERSAVE = 512    # &512 == 0 -> power save
BIT_CORRIDOR = 16384


def decode_state_word(v: int) -> LockStatus:
    """Decode the state integer (from 0x05 or base-info) into a LockStatus."""
    locked = (v & BIT_MAINLOCK) == 0
    extra = {
        "latch": (v & BIT_OBLIQUE) == 0,
        "inside_lock": (v & BIT_INSIDE) == 0,
        "door_open": bool((v >> 4) & 1),
        "safe_mode": bool(v & BIT_SAFE),
        "auto_lock": bool(v & BIT_AUTOLOCK),
        "away_mode": bool(v & BIT_AWAY),
        "power_save": (v & BIT_POWERSAVE) == 0,
        "corridor_mode": bool(v & BIT_CORRIDOR),
        "admin_codes_set": (v & BIT_INIT_ADMIN) == 0,
    }
    return LockStatus(state=LockState.LOCKED if locked else LockState.UNLOCKED,
                      extra=extra)


# --- base info (opcode 0x12) -----------------------------------------------

# AlfredLockFunctions bits (what this lock model supports).
FUNC_AWAY_MODE = 1 << 4
FUNC_AUTO_LOCK = 1 << 9
FUNC_DOOR_MAGNET = 1 << 10      # door open/closed sensor fitted
FUNC_INSIDE_LOCK = 1 << 14

# Voice-prompt volume levels (KdsLockVoiceActivity seek bar 0..2).
VOLUME_LEVELS = ("mute", "softly", "loud")


def base_info_request() -> tuple[int, bytes]:
    """Opcode 0x12 base-info query (the app's ``m.i0``): payload ``[0x01]``.

    The reply is pushed as a notify with the **same opcode 0x12** (not 0x18 —
    that is decimal 18 misread as hex); ``decode_base_info`` parses it.
    """
    return crypto.OP_BASE_INFO, bytes([0x01])


def decode_base_info(payload: bytes) -> LockStatus:
    """Decode a 16-byte 0x12 base-info reply into state + battery.

    Layout from ``KdsLock.setBaseInfo`` (payload = frame bytes 4..20):

        [0:4]   functions   AlfredLockFunctions bitfield (LE u32)
        [4:8]   state        AlfredLockStates bitfield (LE u32) -> decode_state_word
        [8]     voice        voice-prompt volume
        [9:11]  language     2 ASCII chars (e.g. "en")
        [11]    battery      low 7 bits = percent; the app floors 0 -> 1

    ``functions`` tells us whether a door-magnet sensor is fitted; without one
    the door bit is meaningless, so we drop ``door_open`` in that case.
    """
    b = (bytes(payload) + b"\x00" * frames.PAYLOAD_LEN)[:frames.PAYLOAD_LEN]
    functions = int.from_bytes(b[0:4], "little")
    state_word = int.from_bytes(b[4:8], "little")  # k.b(): little-endian u32
    status = decode_state_word(state_word)
    battery = b[11] & 0x7F
    status.battery = battery if battery > 0 else 1
    status.extra["voice"] = b[8]
    if b[8] < len(VOLUME_LEVELS):
        status.extra["volume"] = VOLUME_LEVELS[b[8]]
    lang = bytes(c for c in b[9:11] if 32 <= c <= 126).decode("ascii", "ignore")
    if lang:
        status.extra["language"] = lang
    # What this model supports, so the bridge only creates entities that apply.
    status.extra["features"] = sorted(
        name for name, bit in (("away_mode", FUNC_AWAY_MODE),
                               ("auto_lock", FUNC_AUTO_LOCK),
                               ("door_sensor", FUNC_DOOR_MAGNET),
                               ("inside_lock", FUNC_INSIDE_LOCK))
        if functions & bit)
    if not (functions & FUNC_DOOR_MAGNET):
        status.extra.pop("door_open", None)
    return status


# --- activity records (RecordType) -----------------------------------------

# event id -> (EventKind, method/detail). Thumb-turn/manual, auto, keypad etc.
RECORD_TYPES: dict[int, tuple[EventKind, str]] = {
    3: (EventKind.LOCKED, "latch"),
    4: (EventKind.UNLOCKED, "latch"),
    15: (EventKind.LOCKED, "manual"),       # thumb-turn
    16: (EventKind.LOCKED, "auto"),
    13: (EventKind.LOCKED, "code_deleted"),
    14: (EventKind.LOCKED, "code_added"),
    24: (EventKind.LOCKED, "key_changed"),
}
# 128+ are alarms
ALARM_TYPES: dict[int, str] = {
    129: "low_power", 130: "lockdown", 131: "tamper", 132: "away_mode_breach",
    133: "duress", 134: "mechanical_key", 135: "mechanical_failure",
    136: "input_failure",
}


# Lock timestamps count seconds from 2000-01-01 in LOCAL wall time: the app sets
# the clock to UTC + the phone's timezone offset (m.r0 callers, B0.b.L), and
# B0.b.Q adds this to read them back.
EPOCH_2000 = 946684800

# The app re-syncs the lock clock when it is off by more than this (seconds).
CLOCK_TOLERANCE = 60


def lock_time_to_unix(secs: int) -> float:
    """Lock clock value (local wall time since 2000) -> Unix timestamp."""
    wall = time.gmtime(secs + EPOCH_2000)          # the wall-clock fields
    return float(time.mktime(wall[:8] + (-1,)))    # read them as local time


def unix_to_lock_time(t: float) -> int:
    """Unix timestamp -> lock clock value (local wall time since 2000)."""
    return calendar.timegm(time.localtime(t)) - EPOCH_2000


def lock_clock(payload: bytes) -> int | None:
    """The lock's current clock from a base-info payload (bytes [12:16];
    the app reads it as B0.b.Q(16, frame))."""
    b = bytes(payload)
    if len(b) < 16:
        return None
    return struct.unpack_from("<I", b, 12)[0] or None


def clock_payload(t: float | None = None) -> tuple[int, bytes]:
    """Opcode-0x06 'set clock' (setting 0x03) for the given/current time."""
    secs = unix_to_lock_time(time.time() if t is None else t)
    return settings_payload(SETTING_TIME, struct.pack("<I", secs))


@dataclass
class Record:
    event_id: int
    at: float
    raw_type: int
    user: int | None = None


def parse_record(nine_bytes: bytes) -> Record:
    """Parse the 9-byte KdsLockRecord body (frame bytes 4..13 = payload[0:9]).

    Layout from ``KdsLockRecord(byte[])`` + ``B0.b.Q`` (static analysis; the
    exact field order is not yet confirmed against a live record frame):

        [0]    eventID
        [1]    type   (sub-type / method; 103 app, etc.)
        [2]    index  (PIN / credential slot, or a pseudo-user e.g. 104 = app)
        [5:9]  time   LE u32, seconds since 2000-01-01 (+ EPOCH_2000 for Unix)
    """
    b = bytes(nine_bytes) + b"\x00" * max(0, 9 - len(nine_bytes))
    event_id = b[0]
    raw_type = b[1]
    index = b[2]
    secs = struct.unpack_from("<I", b, 5)[0]
    at = lock_time_to_unix(secs) if secs else time.time()
    return Record(event_id=event_id, at=at, raw_type=raw_type,
                  user=index or None)


# --- operation (0x05) and alarm (0x07) reports ------------------------------

# Operation-report source byte -> method. 8/103/9 from the app (z.c); 2
# (thumb-turn) confirmed live. Unknown codes pass through as "source_<n>" so
# they can be mapped from live reports.
OPERATION_SOURCES = {2: "manual", 8: "app", 103: "app", 9: "settings"}
APP_USER = 103            # user slot the lock reports for an app command
ONE_TOUCH_USER = 104      # ... and for a One Touch unlock (live; app index 104)
MAX_USER_SLOT = 99        # higher values are markers, not PIN/credential slots


def method_and_user(method: str, user: int | None) -> tuple[str, int | None]:
    """Turn the lock's user byte into (method, user slot or None)."""
    if user == ONE_TOUCH_USER:
        return "one_touch", None
    if user == APP_USER:
        return "app", None
    if user is None or user > MAX_USER_SLOT:
        return method, None
    return method, user


@dataclass
class OperationReport:
    event: LockEvent | None     # None for a settings change (source 9)


def decode_operation_report(payload: bytes) -> OperationReport | None:
    """Decode a 0x05 operation report (z.c in the app). Payload layout:

        [0]    1 = lock operation (anything else: not for us)
        [1]    source (8/103 app, 9 settings change, others: keypad, manual, ...)
        [2]    event: 1 locked; 2, 16, 17 unlocked
        [3]    user slot (103 = app)
        [4:8]  time, LE u32 seconds since 2000-01-01

    This is the real-time lock/unlock feed; base info is re-read afterwards for
    the authoritative state and battery.
    """
    b = (bytes(payload) + b"\x00" * 16)[:16]
    if b[0] != 1:
        return None
    source, code, user = b[1], b[2], b[3]
    if source == 9:
        return OperationReport(event=None)
    if code == 1:
        kind = EventKind.LOCKED
    elif code in (2, 16, 17):
        kind = EventKind.UNLOCKED
    else:
        return None
    secs = struct.unpack_from("<I", b, 4)[0]
    method, slot = method_and_user(
        OPERATION_SOURCES.get(source, f"source_{source}"), user)
    return OperationReport(event=LockEvent(
        kind=kind, method=method, user=slot,
        at=lock_time_to_unix(secs) if secs else time.time()))


# --- advertisement (live-update trigger) -----------------------------------

ADVERT_COMPANY_ID = 0x06F3    # manufacturer-specific data the lock advertises


@dataclass
class AdvertInfo:
    counter: int                # changes with every event at the door
    at: float | None            # time of the last event (Unix), if decrypted
    user: int | None            # user slot of the last event; 103 = app


def parse_advert(data: bytes, auth_key: bytes | None) -> AdvertInfo | None:
    """Decode the lock's advertisement (measured live, not from the app):

        manufacturer data, company 0x06F3, 18 bytes after the company id:
          [0]     event counter — changes within seconds of a lock/unlock
          [1]     varies (not decoded)
          [2:18]  AES-128-ECB with password1 || password2:
                    [0:2]  20 25
                    [2:6]  time of the last event, LE u32 lock time
                    [6:8]  not decoded
                    [8]    user slot (103 app, 0xFF none/manual)

    The counter is the useful part: a change means "something happened, go
    read the state". Returns None if the advert isn't the lock's.
    """
    i, payload = 0, None
    while i + 1 < len(data):
        ln = data[i]
        if ln == 0:
            break
        ad_type, value = data[i + 1], data[i + 2:i + 1 + ln]
        if (ad_type == 0xFF and len(value) >= 20
                and int.from_bytes(value[:2], "little") == ADVERT_COMPANY_ID):
            payload = value
            break
        i += 1 + ln
    if payload is None:
        return None
    info = AdvertInfo(counter=payload[2], at=None, user=None)
    if auth_key:
        try:
            plain = crypto.decrypt_payload(bytes(payload[4:20]), auth_key)
        except ValueError:
            return info
        if plain[:2] == b"\x20\x25":
            secs = struct.unpack_from("<I", plain, 2)[0]
            if secs:
                info.at = lock_time_to_unix(secs)
            info.user = None if plain[8] == 0xFF else plain[8]
    return info


# KdsLockRecord.setAlarmCode bits, lowest priority first (the last match wins).
_ALARM_BITS = ((1, "low_power"), (8, "away_mode_breach"), (32, "duress"),
               (128, "tamper"))


def decode_alarm_report(payload: bytes) -> LockEvent:
    """Decode a 0x07 alarm report (z.d in the app). Payload layout:

        [0:4]  time, LE u32 seconds since 2000-01-01
        [4:8]  alarm code bits, LE u32 (1 low battery, 8 away-mode breach,
               32 duress, 128 tamper)
        [8]    alarm id; when > 128 it is the RecordType id itself
    """
    b = (bytes(payload) + b"\x00" * 16)[:16]
    secs = struct.unpack_from("<I", b, 0)[0]
    bits = struct.unpack_from("<I", b, 4)[0]
    alarm_id = b[8]
    if alarm_id > 128:
        detail = ALARM_TYPES.get(alarm_id, f"alarm_{alarm_id}")
    else:
        detail = next((name for bit, name in reversed(_ALARM_BITS) if bits & bit),
                      f"alarm_code_{bits}")
    return LockEvent(kind=EventKind.ALARM, method="lock", detail=detail,
                     at=lock_time_to_unix(secs) if secs else time.time())


def record_to_event(rec: Record) -> LockEvent:
    if rec.event_id >= 128:
        return LockEvent(kind=EventKind.ALARM, method="lock",
                         detail=ALARM_TYPES.get(rec.event_id, f"alarm_{rec.event_id}"),
                         user=rec.user, at=rec.at)
    kind, method = RECORD_TYPES.get(rec.event_id, (EventKind.UNLOCKED, "unknown"))
    # app actions carry sub-type 103 / index 104 (BaseKdsLockFragment,
    # AutoUnlockService); surface them as method "app" rather than a user slot.
    if rec.raw_type == 103 or rec.user == 104:
        method = "app"
        user = None
    else:
        user = rec.user
    return LockEvent(kind=kind, method=method, user=user, at=rec.at)


# --- outbound command payloads ---------------------------------------------

# Remote lock/unlock, recovered from the app (m.l0 -> X(0x02, ...), driven by
# BaseKdsLockFragment.o()): opcode 0x02, payload [action, 0x04, 0x00, ...] with
# action 0x00 = unlock (open) and 0x01 = lock (close). Encrypted with the
# session key (opcode 0x02 is neither heartbeat nor auth/bind). See PROTOCOL.md.
OPERATE_CONFIRMED = True
OP_OPERATE = 0x02
OPERATE_UNLOCK_PAYLOAD = bytes([0x00, 0x04, 0x00])
OPERATE_LOCK_PAYLOAD = bytes([0x01, 0x04, 0x00])
# One Touch Unlock (AutoUnlockService): unlock, armed — the lock unlocks on the
# next keypad touch while the link is held, then sends an operation report.
OPERATE_ONE_TOUCH_PAYLOAD = bytes([0x00, 0x04, 0x01])


def operate_payload(command: Command) -> tuple[int, bytes]:
    """Return (opcode, payload) to lock/unlock. `encode()` pads to 16 bytes."""
    if not OPERATE_CONFIRMED or OP_OPERATE is None:
        raise NotImplementedError(
            "lock/unlock opcode not confirmed; see PROTOCOL.md")
    payload = (OPERATE_LOCK_PAYLOAD if command is Command.LOCK
               else OPERATE_UNLOCK_PAYLOAD)
    return OP_OPERATE, payload


def settings_payload(setting: int, value: bytes) -> tuple[int, bytes]:
    """Opcode 0x06 settings frame: [setting, len, value...] (m.p0)."""
    body = bytes([setting, len(value)]) + value
    return crypto.OP_SETTINGS, body


# Opcode-0x06 setting ids and value encodings, from the app (m.o0/q0/r0,
# KdsLockAutoLockActivity, KdsLockVoiceActivity, KdsLockInsideLockActivity).
# Note the inverted ones: away mode and auto-lock send 0 for ON.
SETTING_LANGUAGE = 0x01
SETTING_VOLUME = 0x02
SETTING_TIME = 0x03
SETTING_AUTO_LOCK = 0x04
SETTING_INSIDE_LOCK = 0x05
SETTING_AWAY_MODE = 0x06
SETTING_POWER_SAVE = 0x07

# option name (as exposed over MQTT) -> (setting id, value encoder)
_OPTIONS = {
    "away_mode": (SETTING_AWAY_MODE, lambda on: bytes([0 if on else 1])),
    "auto_lock": (SETTING_AUTO_LOCK, lambda on: bytes([0 if on else 1])),
    "power_save": (SETTING_POWER_SAVE, lambda on: bytes([1 if on else 0])),
    "inside_lock": (SETTING_INSIDE_LOCK, lambda on: bytes([1 if on else 0])),
    "volume": (SETTING_VOLUME, lambda level: bytes([VOLUME_LEVELS.index(level)])),
}
OPTIONS = tuple(_OPTIONS)


def option_payload(option: str, value) -> tuple[int, bytes]:
    """Encode a settings change: bool for switches, a VOLUME_LEVELS name for
    volume. Raises ValueError for an unknown option or value."""
    if option not in _OPTIONS:
        raise ValueError(f"unknown option {option!r}")
    setting, encode = _OPTIONS[option]
    return settings_payload(setting, encode(value))


def auth_payload(system_id: bytes) -> tuple[int, bytes]:
    return crypto.OP_AUTH, system_id


def encode(opcode: int, payload: bytes, keyring: crypto.KeyRing, *, seq: int = 0) -> bytes:
    """Encrypt (per opcode) and build the 20-byte wire frame.

    `seq` is the TSN at offset 1. Encrypted commands MUST use a non-zero TSN or
    the lock ignores them (see frames.TsnCounter); the heartbeat may stay 0.
    """
    plain = payload + b"\x00" * (frames.PAYLOAD_LEN - len(payload))
    key = keyring.key_for(opcode)
    if key is None:
        return frames.build(opcode, plain, seq=seq)
    wire = crypto.encrypt_payload(plain, key)
    return frames.build(opcode, plain, wire_payload=wire, seq=seq)


def decode_payload(frame: frames.Frame, keyring: crypto.KeyRing) -> bytes:
    """Decrypt a received frame's payload if needed, using the opcode's key."""
    if not frame.encrypted:
        return frame.payload
    key = keyring.key_for(frame.opcode)
    if key is None:
        return frame.payload
    return crypto.decrypt_payload(frame.payload, key)
