"""Offline tests for the BLE transport's frame handling.

The radio (ESPHome proxy / bleak) is not exercised here — only the notify
decoding, which is pure given a keyring. The auth-reply case guards the subtle
bug that the 0x08 reply must be decrypted with password1||password2, not the
(not-yet-known) session key.
"""

from alfred2mqtt.config import BleConfig, LockConfig
from alfred2mqtt.model import EventKind, LockState
from alfred2mqtt.protocol import commands, crypto, frames
from alfred2mqtt.transport.ble import BleTransport

P1 = b"\x01" * 12
P2 = b"\x02" * 4


def _transport_with_keyring(password2=P2):
    lc = LockConfig(lock_id="lock1", mac="AA:BB:CC:DD:EE:FF")
    t = BleTransport(BleConfig(adapter="none"), {"lock1": lc})
    t._keyring = crypto.KeyRing(P1, password2)
    return t


def _encrypted_frame(opcode: int, plain16: bytes, key: bytes) -> bytes:
    wire = crypto.encrypt_payload(plain16, key)
    return frames.build(opcode, plain16, wire_payload=wire)


def test_auth_reply_sets_session_token():
    t = _transport_with_keyring()
    plain = bytes([0x00, 0xAA, 0xBB, 0xCC, 0xDD]) + b"\x00" * 11
    frame = _encrypted_frame(crypto.NOTIFY_AUTH, plain, (P1 + P2)[:16])

    t._on_notify(frame)

    assert t._keyring.session_token == b"\xaa\xbb\xcc\xdd"
    assert t._auth_evt.is_set()


def test_auth_reply_ignored_without_password2():
    # Unregistered/no-key case: a 0x08 can't be decrypted, and we must not crash
    # or fabricate a token.
    t = _transport_with_keyring(password2=None)
    t._on_notify(_encrypted_frame(crypto.NOTIFY_AUTH, b"\x00" * 16, (P1 + P2)[:16]))
    assert t._keyring.session_token is None
    assert not t._auth_evt.is_set()


def _base_info_payload(functions: int, state_word: int, battery: int) -> bytes:
    """Build a 16-byte 0x12 base-info payload (see commands.decode_base_info)."""
    return (functions.to_bytes(4, "little") + state_word.to_bytes(4, "little")
            + bytes([3]) + b"en" + bytes([battery & 0x7F]) + b"\x00" * 4)


def test_base_info_reply_decodes_state_and_battery():
    t = _transport_with_keyring()
    t._keyring.set_session_from_auth_reply(bytes([0, 9, 9, 9, 9]))  # some token
    # functions with the door-magnet bit set; state word 0 -> deadbolt LOCKED
    plain = _base_info_payload(commands.FUNC_DOOR_MAGNET, 0x00, 85)
    key = t._keyring.key_for(crypto.OP_BASE_INFO)
    t._on_notify(_encrypted_frame(crypto.OP_BASE_INFO, plain, key))

    assert t._baseinfo_evt.is_set()
    assert t._last_status.state == LockState.LOCKED
    assert t._last_status.battery == 85
    assert t._last_status.extra["door_open"] is False


def _session_transport():
    t = _transport_with_keyring()
    t._keyring.set_session_from_auth_reply(bytes([0, 9, 9, 9, 9]))
    seen = {"status": [], "event": []}

    class L:
        def on_status(self, lock_id, status, transport):
            seen["status"].append(status)

        def on_event(self, lock_id, event, transport):
            seen["event"].append(event)

    t.listener = L()
    return t, seen


def _report(t, opcode, plain, tsn=7):
    key = t._keyring.key_for(opcode)
    wire = crypto.encrypt_payload(plain, key)
    return frames.build(opcode, plain, wire_payload=wire, seq=tsn)


def test_operation_report_emits_unlock_event_and_rereads():
    t, seen = _session_transport()
    # [1 = operation, source 8 = app, 2 = unlocked, user 103 = app, time]
    plain = bytes([1, 8, 2, 103]) + (500).to_bytes(4, "little") + b"\x00" * 8
    t._on_notify(_report(t, crypto.NOTIFY_OPERATION, plain))

    assert t._reread_evt.is_set()          # base info re-read for battery etc.
    assert seen["status"] == []
    [ev] = seen["event"]
    assert ev.kind == EventKind.UNLOCKED and ev.method == "app" and ev.user is None
    assert ev.at == commands.lock_time_to_unix(500)


def test_resent_report_is_handled_once():
    t, seen = _session_transport()
    plain = bytes([1, 8, 1, 103]) + (9).to_bytes(4, "little") + b"\x00" * 8
    frame = _report(t, crypto.NOTIFY_OPERATION, plain, tsn=3)
    for _ in range(3):                      # the lock resends unacked reports
        t._on_notify(frame)
    assert len(seen["event"]) == 1


def test_non_operation_report_only_rereads():
    t, seen = _session_transport()
    plain = (0x02).to_bytes(2, "little") + b"\x00" * 14
    t._on_notify(_report(t, crypto.NOTIFY_OPERATION, plain))
    assert t._reread_evt.is_set()
    assert seen["event"] == [] and seen["status"] == []


def test_alarm_report_emits_alarm_event():
    t, seen = _session_transport()
    plain = (10).to_bytes(4, "little") + (128).to_bytes(4, "little") + bytes([0]) + b"\x00" * 7
    t._on_notify(_report(t, crypto.NOTIFY_ALARM, plain))
    [ev] = seen["event"]
    assert ev.kind == EventKind.ALARM and ev.detail == "tamper"


def test_failed_connect_releases_the_link(monkeypatch):
    # A failed connect/auth must disconnect, or each retry leaks one of the
    # ESPHome proxy's few connection slots.
    import asyncio

    import pytest

    from alfred2mqtt.transport import ble
    from alfred2mqtt.transport.base import TransportError

    class Dead(ble.GattBackend):
        disconnects = 0

        async def connect(self, mac):
            raise TransportError("asleep")

        async def disconnect(self):
            Dead.disconnects += 1

    monkeypatch.setattr(ble, "make_backend", lambda cfg: Dead())
    t = _transport_with_keyring()
    lc = t.locks["lock1"]
    with pytest.raises(TransportError):
        asyncio.run(t._connect(lc))
    assert Dead.disconnects == 1
    assert t._backend is None


def test_asleep_lock_raises_after_wake_timeout(monkeypatch):
    # Connected but never answering a heartbeat = not awake: give up with a
    # clear error instead of sending an auth the lock would silently drop.
    import asyncio

    import pytest

    from alfred2mqtt.transport import ble
    from alfred2mqtt.transport.base import TransportError

    class Silent(ble.GattBackend):
        def __init__(self):
            self.written = []

        async def connect(self, mac):
            pass

        async def disconnect(self):
            pass

        async def start_notify(self, uuid, cb):
            pass

        async def write(self, uuid, data):
            self.written.append(frames.parse(data).opcode)

    radio = Silent()
    monkeypatch.setattr(ble, "make_backend", lambda cfg: radio)
    t = _transport_with_keyring()
    t.cfg.wake_timeout = 2
    lc = t.locks["lock1"]
    lc.password2, lc.system_id = P2.hex(), "00" * 8
    with pytest.raises(TransportError, match="wake"):
        asyncio.run(t._connect(lc))
    assert crypto.OP_AUTH not in radio.written      # never sent auth
    assert crypto.OP_HEARTBEAT in radio.written


def test_one_touch_arms_holds_and_disarms_on_unlock(monkeypatch):
    import asyncio

    from alfred2mqtt.transport import ble

    class Radio(ble.GattBackend):
        def __init__(self):
            self.frames = []

        def is_connected(self):
            return True

        async def write(self, uuid, data):
            self.frames.append(data)

    t, seen = _session_transport()
    t._backend = Radio()
    t.cfg.one_touch_window = 60
    monkeypatch.setattr(t, "_ensure", lambda lc: asyncio.sleep(0))
    asyncio.run(t.arm_one_touch("lock1"))

    sent = frames.parse(t._backend.frames[-1])
    assert sent.opcode == 0x02 and sent.encrypted and sent.tsn != 0
    assert commands.decode_payload(sent, t._keyring)[:3] == bytes([0x00, 0x04, 0x01])
    assert t._hold_until > 0
    assert seen["status"][-1].extra["one_touch_armed"] is True

    # the lock reports the touch-unlock -> disarm
    plain = bytes([1, 0, 2, 0]) + b"\x00" * 12
    t._on_notify(_report(t, crypto.NOTIFY_OPERATION, plain))
    assert t._hold_until == 0
    assert seen["status"][-1].extra["one_touch_armed"] is False


def _adv(counter, user=0xFF, secs=1000):
    key = (P1 + P2)[:16]
    plain = b"\x20\x25" + secs.to_bytes(4, "little") + bytes([3, 0, user]) + b"\x00" * 7
    mfr = bytes([0xF3, 0x06, counter, 0]) + crypto.encrypt_payload(plain, key)
    return bytes([len(mfr) + 1, 0xFF]) + mfr


def _advert_transport():
    lc = LockConfig(lock_id="lock1", mac="AA:BB:CC:DD:EE:FF",
                    key=P1.hex(), password2=P2.hex())
    t = BleTransport(BleConfig(adapter="none"), {"lock1": lc})
    t._keyring = crypto.KeyRing(P1, P2)
    started = []
    t._advert_refresh = lambda lock_id, info: started.append(info) or _noop()
    return t, started


async def _noop():
    return None


def test_advert_counter_change_triggers_a_read():
    import asyncio

    async def go():
        t, started = _advert_transport()
        t._on_advert("lock1", _adv(0x2B))     # first sighting: just remember
        t._on_advert("lock1", _adv(0x2B))     # unchanged
        assert started == []
        t._on_advert("lock1", _adv(0x2D))     # something happened at the door
        await asyncio.sleep(0)
        assert len(started) == 1 and started[0].counter == 0x2D
    asyncio.run(go())


def test_advert_for_our_own_command_is_ignored():
    import asyncio

    async def go():
        t, started = _advert_transport()
        t._on_advert("lock1", _adv(0x2B))
        t._last_event_at = commands.lock_time_to_unix(2000)   # we reported it
        t._on_advert("lock1", _adv(0x2D, user=103, secs=2000))
        await asyncio.sleep(0)
        assert started == []
    asyncio.run(go())


def test_advert_refresh_emits_event_on_state_change(monkeypatch):
    import asyncio

    from alfred2mqtt.model import LockStatus as LS

    t, seen = _session_transport()
    t._last_status = LS(state=LockState.LOCKED)

    async def fake_refresh(lock_id):
        t._last_status = LS(state=LockState.UNLOCKED, battery=37)
        return t._last_status

    monkeypatch.setattr(t, "refresh", fake_refresh)
    info = commands.AdvertInfo(counter=0x2D, at=1234.0, user=None)
    asyncio.run(t._advert_refresh("lock1", info))
    assert seen["status"][-1].state == LockState.UNLOCKED
    [ev] = seen["event"]
    assert ev.kind == EventKind.UNLOCKED and ev.method == "unknown" and ev.at == 1234.0


def _armed_transport_with_dead_link(seconds_left):
    import time as _t

    from alfred2mqtt.transport import ble

    class Gone(ble.GattBackend):
        def is_connected(self):
            return False

    t, seen = _session_transport()
    t._backend = Gone()
    t._armed_lock = "lock1"
    t._hold_until = _t.monotonic() + seconds_left
    return t, seen


def test_lock_ending_armed_session_rearms(monkeypatch):
    import asyncio

    t, seen = _armed_transport_with_dead_link(120)
    calls = []

    async def fake_rearm():
        calls.append(1)
    monkeypatch.setattr(t, "_rearm", fake_rearm)

    async def go():
        await t._keepalive()
        await asyncio.sleep(0)
    asyncio.run(go())
    assert calls == [1] and t._hold_until > 0      # still armed, re-arming


def test_armed_session_ending_at_window_end_disarms(monkeypatch):
    import asyncio

    t, seen = _armed_transport_with_dead_link(2)   # window almost over
    monkeypatch.setattr(t, "_rearm", lambda: (_ for _ in ()).throw(AssertionError))
    asyncio.run(t._keepalive())
    assert t._hold_until == 0
    assert seen["status"][-1].extra["one_touch_armed"] is False


def test_lost_link_rearms_immediately(monkeypatch):
    # Live: the touch landed in a ~10 s unarmed gap because the drop was only
    # noticed at the next 5 s keep-alive tick. on_lost must wake it at once.
    import asyncio
    import time as _t

    from alfred2mqtt.transport import ble

    class Radio(ble.GattBackend):
        up = True

        def is_connected(self):
            return self.up

        async def write(self, uuid, data):
            pass

    t, seen = _session_transport()
    t.cfg.heartbeat_interval = 5
    t._backend = Radio()
    t._backend.on_lost = t._lost_evt.set
    t._armed_lock = "lock1"
    t._hold_until = _t.monotonic() + 120
    calls = []

    async def fake_rearm():
        calls.append(_t.monotonic())
    monkeypatch.setattr(t, "_rearm", fake_rearm)

    async def go():
        task = asyncio.create_task(t._keepalive())
        await asyncio.sleep(0.05)
        start = _t.monotonic()
        t._backend.up = False
        t._backend.on_lost()                  # the lock ends the session
        await asyncio.wait_for(task, timeout=2)
        await asyncio.sleep(0)
        return start
    start = asyncio.run(go())
    assert calls and calls[0] - start < 0.5


def _held_keepalive_round(monkeypatch, *, armed, stay=False):
    """Run one keep-alive round past ARMED_KEEPALIVE; return (arms, reads, beats)."""
    import asyncio
    import time as _t

    from alfred2mqtt.transport import ble

    class Radio(ble.GattBackend):
        def is_connected(self):
            return True

        async def write(self, uuid, data):
            pass

    t, seen = _session_transport()
    t.cfg.heartbeat_interval = 1
    t.cfg.stay_connected = stay
    t._backend = Radio()
    t._hold_until = _t.monotonic() + 60 if armed else 0.0
    monkeypatch.setattr(ble, "ARMED_KEEPALIVE", 0.0)
    arms, reads, beats = [], [], []

    def stop():
        t._hold_until = 0
        t.cfg.stay_connected = False
        t._backend.is_connected = lambda: False

    async def fake_arm():
        arms.append(1); stop()

    async def fake_query(**kw):
        reads.append(1); stop()

    async def fake_beat():
        beats.append(1)
    monkeypatch.setattr(t, "_send_arm", fake_arm)
    monkeypatch.setattr(t, "_query_base_info", fake_query)
    monkeypatch.setattr(t, "_heartbeat", fake_beat)
    asyncio.run(asyncio.wait_for(t._keepalive(), timeout=5))
    return arms, reads, beats


def test_armed_session_kept_open_by_re_arming(monkeypatch):
    # Measured live: heartbeats don't reset the lock's ~36 s session timer, and
    # a base-info read cancels the arming. While armed: re-send the arm.
    arms, reads, beats = _held_keepalive_round(monkeypatch, armed=True)
    assert arms == [1] and reads == [] and beats == []


def test_stay_connected_session_kept_open_with_reads(monkeypatch):
    arms, reads, beats = _held_keepalive_round(monkeypatch, armed=False, stay=True)
    assert reads == [1] and arms == []


def test_stay_connected_reconnects_after_the_lock_ends_the_session(monkeypatch):
    import asyncio

    from alfred2mqtt.transport import ble

    class Gone(ble.GattBackend):
        def is_connected(self):
            return False

    t, seen = _session_transport()
    t.cfg.stay_connected = True
    t._backend = Gone()
    t._session_lock_id = "lock1"
    calls = []

    async def fake():
        calls.append(1)
    monkeypatch.setattr(t, "_reconnect_held", fake)

    async def go():
        await t._keepalive()
        await asyncio.sleep(0)
    asyncio.run(go())
    assert calls == [1]


def test_without_stay_connected_no_reconnect(monkeypatch):
    import asyncio

    from alfred2mqtt.transport import ble

    class Gone(ble.GattBackend):
        def is_connected(self):
            return False

    t, seen = _session_transport()
    t._backend = Gone()
    monkeypatch.setattr(t, "_reconnect_held",
                        lambda: (_ for _ in ()).throw(AssertionError))
    asyncio.run(t._keepalive())
