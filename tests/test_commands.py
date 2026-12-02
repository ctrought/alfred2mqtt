"""State-word, record decoding, and encode/decode round-trip tests."""

from alfred2mqtt.model import Command, EventKind, LockState
from alfred2mqtt.protocol import commands, crypto, frames


def test_state_word_locked_vs_unlocked():
    # mainLock bit (2): 0 -> locked. Start from all-ones then clear bit 2.
    unlocked = commands.decode_state_word(0xFFFF)
    assert unlocked.state == LockState.UNLOCKED
    locked = commands.decode_state_word(0xFFFF & ~commands.BIT_MAINLOCK)
    assert locked.state == LockState.LOCKED


def test_state_word_flags():
    s = commands.decode_state_word(commands.BIT_AWAY | commands.BIT_AUTOLOCK)
    assert s.extra["away_mode"] is True
    assert s.extra["auto_lock"] is True


def test_record_alarm_maps_to_alarm_event():
    rec = commands.Record(event_id=131, at=0.0, raw_type=0)
    ev = commands.record_to_event(rec)
    assert ev.kind == EventKind.ALARM
    assert ev.detail == "tamper"


def test_record_manual_lock_is_manual_method():
    rec = commands.Record(event_id=15, at=0.0, raw_type=0)
    ev = commands.record_to_event(rec)
    assert ev.kind == EventKind.LOCKED
    assert ev.method == "manual"


def test_base_info_request_opcode_and_payload():
    op, payload = commands.base_info_request()
    assert op == crypto.OP_BASE_INFO == 0x12
    assert payload == bytes([0x01])


def test_decode_base_info_state_and_battery():
    # functions: door-magnet fitted; state word 2 (mainLock bit set) -> UNLOCKED
    payload = (commands.FUNC_DOOR_MAGNET.to_bytes(4, "little")
               + (0x02).to_bytes(4, "little")
               + bytes([5]) + b"en" + bytes([0xC2]) + b"\x00" * 4)  # battery 0xC2&0x7F=66
    s = commands.decode_base_info(payload)
    assert s.state == LockState.UNLOCKED
    assert s.battery == 66          # high bit masked off
    assert s.extra["door_open"] is False
    assert s.extra["language"] == "en"


def test_decode_base_info_floors_zero_battery_and_drops_door_without_magnet():
    # functions 0 -> no door magnet; raw battery 0 floors to 1 (as the app does)
    payload = ((0).to_bytes(4, "little") + (0).to_bytes(4, "little")
               + bytes([0]) + b"\x00\x00" + bytes([0]) + b"\x00" * 4)
    s = commands.decode_base_info(payload)
    assert s.state == LockState.LOCKED
    assert s.battery == 1
    assert "door_open" not in s.extra


def test_parse_record_user_and_timestamp():
    # [eventID=4, type=0, index/user=7, _, _, time LE u32 @5]
    secs = 100                      # seconds since 2000-01-01
    body = bytes([4, 0, 7, 0, 0]) + secs.to_bytes(4, "little")
    rec = commands.parse_record(body)
    assert rec.event_id == 4
    assert rec.user == 7
    assert rec.at == commands.lock_time_to_unix(100)
    ev = commands.record_to_event(rec)
    assert ev.kind == EventKind.UNLOCKED
    assert ev.user == 7


def test_parse_record_app_index_maps_to_app_method():
    body = bytes([4, 0, 104, 0, 0]) + (1).to_bytes(4, "little")
    ev = commands.record_to_event(commands.parse_record(body))
    assert ev.method == "app"
    assert ev.user is None


def test_encode_decode_roundtrip_with_session_key():
    kr = crypto.KeyRing(b"\x01" * 12, b"\x02" * 4)
    kr.set_session_from_auth_reply(b"\x00\xaa\xbb\xcc\xdd\x00")
    wire = commands.encode(crypto.OP_SETTINGS, b"\x06\x01\x00", kr)
    f = frames.parse(wire)
    assert f.encrypted
    plain = commands.decode_payload(f, kr)
    assert plain[:3] == b"\x06\x01\x00"


def test_operate_opcode_and_payloads():
    # opcode 0x02, payload[0] 0x00=unlock 0x01=lock, payload[1]=0x04 (from m.l0)
    assert commands.OPERATE_CONFIRMED is True
    op, unlock = commands.operate_payload(Command.UNLOCK)
    assert op == 0x02
    assert unlock[:2] == bytes([0x00, 0x04])
    op, lock = commands.operate_payload(Command.LOCK)
    assert op == 0x02
    assert lock[:2] == bytes([0x01, 0x04])


def test_operate_frame_encodes_with_session_key():
    kr = crypto.KeyRing(b"\x01" * 12, b"\x02" * 4)
    kr.set_session_from_auth_reply(b"\x00\xaa\xbb\xcc\xdd\x00")
    op, payload = commands.operate_payload(Command.UNLOCK)
    wire = commands.encode(op, payload, kr)
    f = frames.parse(wire)
    assert f.opcode == 0x02 and f.encrypted
    assert commands.decode_payload(f, kr)[:2] == bytes([0x00, 0x04])


def test_option_payloads_match_the_app_encodings():
    # [setting, len, value]; away mode and auto-lock send 0 for ON (inverted)
    assert commands.option_payload("away_mode", True) == (0x06, bytes([0x06, 1, 0]))
    assert commands.option_payload("away_mode", False) == (0x06, bytes([0x06, 1, 1]))
    assert commands.option_payload("auto_lock", True) == (0x06, bytes([0x04, 1, 0]))
    assert commands.option_payload("auto_lock", False) == (0x06, bytes([0x04, 1, 1]))
    assert commands.option_payload("power_save", True) == (0x06, bytes([0x07, 1, 1]))
    assert commands.option_payload("volume", "softly") == (0x06, bytes([0x02, 1, 1]))
    assert commands.option_payload("volume", "loud") == (0x06, bytes([0x02, 1, 2]))


def test_option_payload_rejects_unknown():
    import pytest
    with pytest.raises(ValueError):
        commands.option_payload("one_touch_unlock", True)
    with pytest.raises(ValueError):
        commands.option_payload("volume", "deafening")


def test_decode_base_info_features_and_volume():
    functions = commands.FUNC_AWAY_MODE | commands.FUNC_AUTO_LOCK
    payload = (functions.to_bytes(4, "little") + (0).to_bytes(4, "little")
               + bytes([1]) + b"en" + bytes([50]) + b"\x00" * 4)
    s = commands.decode_base_info(payload)
    assert s.extra["features"] == ["auto_lock", "away_mode"]
    assert s.extra["volume"] == "softly"


def test_operation_report_locked_unlocked_and_settings():
    lock = commands.decode_operation_report(bytes([1, 0, 1, 3]) + b"\x00" * 12)
    assert lock.event.kind == EventKind.LOCKED
    assert lock.event.method == "source_0" and lock.event.user == 3
    for code in (2, 16, 17):
        r = commands.decode_operation_report(bytes([1, 8, code, 0]) + b"\x00" * 12)
        assert r.event.kind == EventKind.UNLOCKED and r.event.method == "app"
    settings = commands.decode_operation_report(bytes([1, 9, 2, 0]) + b"\x00" * 12)
    assert settings.event is None              # settings change: just re-read
    assert commands.decode_operation_report(bytes([2, 8, 2, 0]) + b"\x00" * 12) is None


def test_alarm_report_by_id_and_by_bits():
    by_id = commands.decode_alarm_report(b"\x00" * 8 + bytes([134]) + b"\x00" * 7)
    assert by_id.kind == EventKind.ALARM and by_id.detail == "mechanical_key"
    low = commands.decode_alarm_report(b"\x00" * 4 + (1).to_bytes(4, "little") + b"\x00" * 8)
    assert low.detail == "low_power"
    both = commands.decode_alarm_report(b"\x00" * 4 + (1 | 128).to_bytes(4, "little") + b"\x00" * 8)
    assert both.detail == "tamper"             # app priority: tamper wins


import time as _time

import pytest as _pytest


@_pytest.fixture
def eastern_tz(monkeypatch):
    monkeypatch.setenv("TZ", "America/New_York")
    _time.tzset()
    yield
    monkeypatch.undo()
    _time.tzset()


def test_lock_clock_is_local_wall_time(eastern_tz):
    # 2026-07-01 12:00:00 EDT (UTC-4) = 16:00:00 UTC; the lock holds 12:00:00.
    t = 1782921600            # 2026-07-01T16:00:00Z
    lock = commands.unix_to_lock_time(t)
    assert lock == t - 4 * 3600 - commands.EPOCH_2000
    assert commands.lock_time_to_unix(lock) == t
    # winter: EST (UTC-5)
    w = 1767283200            # 2026-01-01T16:00:00Z
    assert commands.unix_to_lock_time(w) == w - 5 * 3600 - commands.EPOCH_2000
    assert commands.lock_time_to_unix(commands.unix_to_lock_time(w)) == w


def test_clock_payload_and_base_info_clock(eastern_tz):
    op, payload = commands.clock_payload(1782921600)
    assert op == 0x06 and payload[:2] == bytes([0x03, 4])
    secs = int.from_bytes(payload[2:6], "little")
    assert secs == commands.unix_to_lock_time(1782921600)
    base = b"\x00" * 12 + secs.to_bytes(4, "little")
    assert commands.lock_clock(base) == secs
    assert commands.lock_clock(b"\x00" * 16) is None


def _advert(counter, plain16, key):
    from alfred2mqtt.protocol import crypto as _c
    enc = _c.encrypt_payload(plain16, key)
    mfr = bytes([0xF3, 0x06, counter, 0x55]) + enc
    return (bytes([2, 1, 6]) + bytes([len(mfr) + 1, 0xFF]) + mfr
            + bytes([7, 0x09]) + b"Alfred")


def test_parse_advert_counter_time_user(eastern_tz):
    key = b"\x01" * 12 + b"\x02" * 4
    secs = commands.unix_to_lock_time(1796181545)
    plain = b"\x20\x25" + secs.to_bytes(4, "little") + bytes([3, 7, 103]) + b"\x00" * 7
    info = commands.parse_advert(_advert(0x2B, plain, key), key)
    assert info.counter == 0x2B
    assert info.at == 1796181545
    assert info.user == 103


def test_parse_advert_manual_and_foreign():
    key = b"\x01" * 12 + b"\x02" * 4
    plain = b"\x20\x25" + (5).to_bytes(4, "little") + bytes([3, 0xFF, 0xFF]) + b"\x00" * 7
    info = commands.parse_advert(_advert(0x2D, plain, key), key)
    assert info.counter == 0x2D and info.user is None
    # wrong key: counter still usable, no time/user
    other = commands.parse_advert(_advert(0x2D, plain, key), b"\x09" * 16)
    assert other.counter == 0x2D and other.at is None
    # someone else's device (Apple iBeacon-ish manufacturer data)
    assert commands.parse_advert(bytes([2, 1, 6, 5, 0xFF, 0x4C, 0x00, 1, 2]), key) is None


def test_operation_report_methods_seen_live():
    # live: thumb-turn lock = source 2; One Touch unlock = source 8, user 104
    manual = commands.decode_operation_report(bytes([1, 2, 1, 0xFF]) + b"\x00" * 12)
    assert manual.event.method == "manual" and manual.event.user is None
    touch = commands.decode_operation_report(bytes([1, 8, 2, 104]) + b"\x00" * 12)
    assert touch.event.method == "one_touch" and touch.event.user is None
    keypad = commands.decode_operation_report(bytes([1, 0, 2, 3]) + b"\x00" * 12)
    assert keypad.event.user == 3                   # a real slot is kept
    assert commands.method_and_user("unknown", 100) == ("unknown", None)
