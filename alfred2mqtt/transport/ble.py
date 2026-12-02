"""Direct-Bluetooth transport for Kaadas (DB1) locks.

GATT: write frames to characteristic ffe9, receive notifications on ffe4
(Kaadas FFE0 serial profile). The actual radio is a pluggable backend so the
same session logic runs over a local adapter (bleak) or an ESPHome Bluetooth
proxy (aioesphomeapi). Backends are imported lazily so neither is a hard import
for the tests or the MQTT core.

Session (see PROTOCOL.md): connect -> subscribe notify -> authenticate (opcode
0x01 using password1||password2, reply on notify 0x08 yields the 4-byte session
token) -> read base info (opcode 0x12) for authoritative state + battery ->
operate (opcode 0x02). Every encrypted frame carries a non-zero TSN at offset 1
(frames.TsnCounter) or the lock silently drops it. The lock pushes transient
state (0x05) and activity records (0x07); the 0x05 push is treated only as a
change trigger that prompts a fresh 0x12 base-info read.

The lock drops the BLE link ~28 s after it wakes and only processes encrypted
commands while awake, so connect -> auth -> base-info -> operate run as one batch
and a keep-alive task holds the link with heartbeats (0xAA) while connected. A
lock that is asleep with nobody at the door may not respond to an HA-initiated
operate until it is woken (e.g. a keypad touch) — see PROTOCOL.md.
"""

from __future__ import annotations

import asyncio
import logging
import time

from ..config import BleConfig, LockConfig
from ..model import Command, EventKind, LockEvent, LockState, LockStatus
from ..protocol import commands, crypto, frames
from .base import Transport, TransportError

log = logging.getLogger("alfred2mqtt.ble")

WRITE_UUID = "0000ffe9-0000-1000-8000-00805f9b34fb"
NOTIFY_UUID = "0000ffe4-0000-1000-8000-00805f9b34fb"
CCCD_UUID = "00002902-0000-1000-8000-00805f9b34fb"
CCCD_ENABLE_NOTIFY = b"\x01\x00"

_BASE_SUFFIX = "-0000-1000-8000-00805f9b34fb"

# The lock ends a session ~36-40 s after the last *encrypted* command or lock
# event (heartbeats don't count; measured), so a held session needs an
# encrypted command this often. While One Touch is armed that command must be
# the arm itself: any other command (a base-info read) cancels the arming —
# measured live, touches after a keep-alive read did nothing.
ARMED_KEEPALIVE = 25.0

# Seconds after an operate to re-read base info if no operation report came
# (the motor takes ~3-4 s; the report normally arrives right after it).
OPERATE_FALLBACK_REREAD = 8.0


def _norm_uuid(u) -> str:
    """Normalize a GATT UUID to its 16-bit short form when it's a base UUID.

    The ESPHome proxy may report characteristics as full 128-bit UUIDs or the
    16-bit short form; normalize both ends before comparing.
    """
    u = str(u).lower()
    if len(u) == 36 and u.endswith(_BASE_SUFFIX) and u[:4] == "0000":
        return u[4:8]
    return u


def _uuid_eq(a, b) -> bool:
    return _norm_uuid(a) == _norm_uuid(b)


class GattBackend:
    """Minimal async GATT client the session needs. Implemented per radio.

    ``on_lost`` (set by the session) is called the moment the lock ends the
    link, so One Touch can re-arm without waiting for the next keep-alive tick.
    """

    on_lost = None

    async def connect(self, mac: str) -> None: ...
    async def disconnect(self) -> None: ...
    async def start_notify(self, uuid: str, cb) -> None: ...
    async def write(self, uuid: str, data: bytes) -> None: ...
    def is_connected(self) -> bool: ...
    def rssi(self) -> int | None: return None


class BleakBackend(GattBackend):
    def __init__(self, adapter: str | None = None) -> None:
        self._adapter = adapter
        self._client = None

    async def connect(self, mac: str) -> None:
        from bleak import BleakClient
        kw = {"adapter": self._adapter} if self._adapter else {}
        self._client = BleakClient(
            mac, disconnected_callback=lambda _c: self.on_lost and self.on_lost(), **kw)
        await self._client.connect()

    async def disconnect(self) -> None:
        if self._client:
            await self._client.disconnect()
            self._client = None

    async def start_notify(self, uuid, cb) -> None:
        await self._client.start_notify(uuid, lambda _c, data: cb(bytes(data)))

    async def write(self, uuid, data) -> None:
        await self._client.write_gatt_char(uuid, data, response=True)

    def is_connected(self) -> bool:
        return bool(self._client and self._client.is_connected)


class ProxyLink:
    """One long-lived API connection to an ESPHome Bluetooth proxy.

    Shared by every lock session and by the advertisement watcher. An ESPHome
    proxy serves Bluetooth to one API client at a time, and two of its quirks
    (all proven live, see PROTOCOL.md) are about this connection:

    1. A raw-advertisement subscription *and* a connections-free subscription
       must be held open or ``bluetooth_device_connect`` just times out: the
       proxy has to be actively scanning. Holding them for the life of the link
       also delivers the lock's advertisements (event counter, RSSI).
    2. The proxy's own ``bluetooth_proxy_feature_flags`` must be passed to
       ``bluetooth_device_connect`` (aioesphomeapi checks them, not the device).
    """

    SCAN_SETTLE = 3.0        # let the proxy start scanning after (re)connecting

    def __init__(self, cfg: BleConfig) -> None:
        self.cfg = cfg
        self.api = None
        self.flags = 0
        self._alive = False
        self._unsub: list = []
        self._advert_cbs: dict[int, list] = {}
        self._rssi: dict[int, int] = {}
        self._lock = asyncio.Lock()

    async def ensure(self):
        """Connect (or reconnect) if needed and return the APIClient."""
        async with self._lock:
            if self.api is not None and self._alive:
                return self.api
            await self._close()
            from aioesphomeapi import APIClient
            api = APIClient(self.cfg.esphome_host, self.cfg.esphome_port,
                            self.cfg.esphome_password or "",
                            noise_psk=self.cfg.esphome_noise_psk or None)

            async def on_stop(expected: bool) -> None:
                self._alive = False
                if not expected:
                    log.info("esphome: proxy connection lost; will reconnect")

            await api.connect(on_stop=on_stop, login=True)
            self.flags = (await api.device_info()).bluetooth_proxy_feature_flags
            self.api, self._alive = api, True
            for sub in (
                lambda: api.subscribe_bluetooth_connections_free(
                    lambda free, limit, *a: None),
                lambda: api.subscribe_bluetooth_le_raw_advertisements(self._on_adverts),
            ):
                try:
                    self._unsub.append(sub())
                except Exception as e:  # noqa: BLE001
                    log.debug("esphome: scanner subscribe failed: %s", e)
            log.info("esphome: connected to Bluetooth proxy %s", self.cfg.esphome_host)
            await asyncio.sleep(self.SCAN_SETTLE)
            return api

    def add_advert_listener(self, addr: int, cb) -> None:
        self._advert_cbs.setdefault(addr, []).append(cb)

    def rssi(self, addr: int) -> int | None:
        return self._rssi.get(addr)

    def _on_adverts(self, resp) -> None:
        for adv in getattr(resp, "advertisements", None) or []:
            cbs = self._advert_cbs.get(adv.address)
            if cbs is None:
                continue
            self._rssi[adv.address] = adv.rssi
            for cb in cbs:
                try:
                    cb(bytes(adv.data))
                except Exception as e:  # noqa: BLE001
                    log.debug("esphome: advert handler failed: %s", e)

    async def _close(self) -> None:
        for u in self._unsub:
            try:
                u()
            except Exception:  # noqa: BLE001
                pass
        self._unsub.clear()
        if self.api is not None:
            try:
                await self.api.disconnect()
            except Exception as e:  # noqa: BLE001
                log.debug("esphome: disconnect: %s", e)
        self.api, self._alive = None, False

    async def close(self) -> None:
        async with self._lock:
            await self._close()


class EsphomeBackend(GattBackend):
    """One lock session over a shared ProxyLink.

    Notifications need BOTH ``bluetooth_gatt_start_notify`` (so the proxy
    forwards them to this API client) and an explicit write of the ffe4 CCCD
    ``01 00`` (so the lock sends them); start_notify alone leaves the CCCD at
    0000 here.
    """

    def __init__(self, cfg: BleConfig, link: ProxyLink) -> None:
        self._cfg = cfg
        self._link = link
        self._addr: int | None = None
        self._ble_connected = False
        self._services = None
        self._remove_notify = None
        self._notify_handle: int | None = None

    @property
    def _api(self):
        return self._link.api

    async def connect(self, mac: str) -> None:
        api = await self._link.ensure()
        self._addr = int(mac.replace(":", ""), 16)
        self._services = None
        done = asyncio.Event()

        def on_state(connected, mtu, error):
            was = self._ble_connected
            self._ble_connected = connected
            done.set()
            if was and not connected and self.on_lost:
                self.on_lost()        # the lock ended the session

        await api.bluetooth_device_connect(
            self._addr, on_state, timeout=25, disconnect_timeout=5,
            has_cache=False, feature_flags=self._link.flags,
            address_type=self._cfg.ble_address_type)
        try:
            await asyncio.wait_for(done.wait(), timeout=26)
        except asyncio.TimeoutError:
            pass
        if not self._ble_connected:
            raise TransportError(
                f"proxy could not connect to {mac} (asleep or out of range)")

    def rssi(self) -> int | None:
        return self._link.rssi(self._addr) if self._addr is not None else None

    async def disconnect(self) -> None:
        # The proxy connection stays up (it is shared); end only this session.
        if self._remove_notify:
            self._remove_notify()
            self._remove_notify = None
        api = self._api
        try:
            # Only if the link is still up: when the lock has already dropped
            # it, the proxy never answers and this would stall for 20 s.
            if api is not None and self._ble_connected and self._addr is not None:
                await asyncio.wait_for(
                    api.bluetooth_device_disconnect(self._addr), timeout=5)
        except Exception as e:  # noqa: BLE001
            log.debug("esphome: device disconnect: %s", e)
        self._ble_connected = False
        self._notify_handle = None

    async def start_notify(self, uuid, cb) -> None:
        from aioesphomeapi.api_pb2 import BluetoothGATTNotifyDataResponse
        char_handle, cccd_handle = await self._notify_handles(uuid)
        self._notify_handle = char_handle
        addr = self._addr

        def _dispatch(msg: BluetoothGATTNotifyDataResponse) -> None:
            if msg.address == addr and msg.handle == char_handle:
                cb(bytes(msg.data))

        # Removed again in disconnect(): on the shared connection a leftover
        # callback would deliver every later notification once per old session.
        self._remove_notify = self._api._get_connection().add_message_callback(
            _dispatch, (BluetoothGATTNotifyDataResponse,))
        try:
            await self._api.bluetooth_gatt_start_notify(
                self._addr, char_handle, lambda handle, data: None)
        except Exception as e:  # noqa: BLE001 — the CCCD write below still matters
            log.debug("esphome: start_notify failed: %s", e)
        await self._api.bluetooth_gatt_write_descriptor(
            self._addr, cccd_handle, CCCD_ENABLE_NOTIFY)

    async def write(self, uuid, data) -> None:
        # Write without response, as in the live-verified lock/unlock run.
        handle = await self._char_handle(uuid)
        await self._api.bluetooth_gatt_write(self._addr, handle, data, False)

    async def _services_cached(self):
        if self._services is None:
            self._services = await self._api.bluetooth_gatt_get_services(self._addr)
        return self._services

    async def _char_handle(self, uuid: str) -> int:
        services = await self._services_cached()
        for s in services.services:
            for c in s.characteristics:
                if _uuid_eq(c.uuid, uuid):
                    return c.handle
        raise TransportError(f"characteristic {uuid} not found")

    async def _notify_handles(self, uuid: str) -> tuple[int, int]:
        """Return (characteristic handle, its 0x2902 CCCD descriptor handle)."""
        services = await self._services_cached()
        for s in services.services:
            for c in s.characteristics:
                if not _uuid_eq(c.uuid, uuid):
                    continue
                for d in getattr(c, "descriptors", []):
                    if _uuid_eq(d.uuid, CCCD_UUID):
                        return c.handle, d.handle
                raise TransportError(f"no CCCD on {uuid}")
        raise TransportError(f"characteristic {uuid} not found")

    def is_connected(self) -> bool:
        return self._link.api is not None and self._ble_connected


def make_backend(cfg: BleConfig, link: ProxyLink | None = None) -> GattBackend:
    if cfg.adapter == "esphome":
        return EsphomeBackend(cfg, link or ProxyLink(cfg))
    if cfg.adapter == "bleak":
        return BleakBackend(cfg.bleak_adapter)
    raise TransportError(f"unknown BLE adapter {cfg.adapter!r}")


class BleTransport(Transport):
    name = "ble"
    pushes = False

    def __init__(self, cfg: BleConfig, locks: dict[str, LockConfig]) -> None:
        super().__init__()
        self.cfg = cfg
        self.locks = locks
        self._backend: GattBackend | None = None
        self._keyring: crypto.KeyRing | None = None
        self._auth_evt = asyncio.Event()
        self._awake_evt = asyncio.Event()      # set by any frame from the lock
        self._baseinfo_evt = asyncio.Event()   # set when a 0x12 reply is decoded
        self._reread_evt = asyncio.Event()     # a 0x05 push / operate asks for a re-read
        self._lost_evt = asyncio.Event()       # the lock ended the session
        self._last_status: LockStatus | None = None
        self._hb_task: asyncio.Task | None = None
        self._last_activity = 0.0
        self._last_rx: tuple | None = None     # last (opcode, tsn, payload) handled
        self._last_rx_at = 0.0
        self._lock_clock: int | None = None    # lock's clock from the last base info
        self._link: ProxyLink | None = None    # shared proxy connection (esphome)
        self._watch_task: asyncio.Task | None = None
        self._advert_task: asyncio.Task | None = None
        self._adv_counter: dict[str, int] = {}  # lock_id -> last advert event counter
        self._last_event_at = 0.0              # time of the last event we emitted
        self._session_lock = asyncio.Lock()
        self._hold_until = 0.0                 # One Touch armed until (monotonic)
        self._armed_at = 0.0
        self._armed_lock: str | None = None
        self._session_lock_id: str | None = None
        self._tsn = frames.TsnCounter()

    def available(self, lock_id: str) -> bool:
        return self.cfg.enabled and self.cfg.adapter != "none" and lock_id in self.locks

    def _keyring_for(self, lc: LockConfig) -> crypto.KeyRing:
        # password1 (12B key A) + password2 (4B key B), both hex from devices.json
        # (see tools/extract_keys_frida.py). key = p1||p2 for auth,
        # p1||session_token for operate (protocol/crypto.py).
        p1 = bytes.fromhex(lc.key) if lc.key else b""
        p2 = bytes.fromhex(lc.password2) if lc.password2 else None
        return crypto.KeyRing(p1, p2)

    async def _connect(self, lc: LockConfig) -> None:
        # Release any stale link first: the ESPHome proxy has only a few
        # connection slots (often shared with other BLE devices), so a leaked
        # connection per failed attempt would soon exhaust it. A new session
        # keeps One Touch armed (_rearm re-sends it).
        await self._teardown(disarm=False)
        try:
            await self._open(lc)
        except BaseException:
            await self._teardown(disarm=False)
            raise

    async def _teardown(self, *, disarm: bool = True) -> None:
        if disarm and self._hold_until:
            self._disarm()
        if self._hb_task:
            self._hb_task.cancel()
            self._hb_task = None
        if self._backend:
            try:
                await self._backend.disconnect()
            except Exception as e:  # noqa: BLE001
                log.debug("%s: disconnect failed: %s", self.name, e)
            self._backend = None

    def _get_link(self) -> ProxyLink:
        if self._link is None:
            self._link = ProxyLink(self.cfg)
        return self._link

    def _new_backend(self) -> GattBackend:
        if self.cfg.adapter == "esphome":
            return EsphomeBackend(self.cfg, self._get_link())
        return make_backend(self.cfg)

    async def _open(self, lc: LockConfig) -> None:
        self._session_lock_id = lc.lock_id
        self._backend = self._new_backend()
        self._lost_evt.clear()
        self._backend.on_lost = self._lost_evt.set
        self._keyring = self._keyring_for(lc)
        self._auth_evt.clear()
        self._tsn = frames.TsnCounter()  # fresh per-connection sequence
        await self._backend.connect(lc.mac)
        await self._backend.start_notify(NOTIFY_UUID, self._on_notify)
        # The link can come up while the lock isn't processing frames yet; it
        # then drops encrypted commands silently. Heartbeat until it answers
        # (a 0x00 ack) before authenticating, as the app does.
        await self._wait_awake()
        # Authenticate (opcode 0x01 with systemId, key p1||p2); the 0x08 reply
        # carries the 4-byte session token (_on_notify sets it). The TSN at frame
        # offset 1 MUST be non-zero or the lock ignores the command (see frames).
        if lc.password2 and lc.system_id:
            sysid = bytes.fromhex(lc.system_id)
            wire = commands.encode(crypto.OP_AUTH, sysid, self._keyring, seq=self._tsn.next())
            await self._backend.write(WRITE_UUID, wire)
            try:
                await asyncio.wait_for(self._auth_evt.wait(), timeout=8)
            except asyncio.TimeoutError:
                raise TransportError("BLE authentication timed out")
            # Authoritative state + battery from base info (0x12), then hold the
            # link with heartbeats so the rest of the batch lands in the window.
            await self._query_base_info(emit=True)
            await self._sync_clock()
            self._start_keepalive()

    async def _sync_clock(self) -> None:
        """Correct the lock's clock when it drifts, as the app does after a
        base-info read: activity timestamps come from it."""
        if self._lock_clock is None:
            return
        drift = commands.unix_to_lock_time(time.time()) - self._lock_clock
        if abs(drift) <= commands.CLOCK_TOLERANCE:
            return
        log.info("%s: lock clock is %+d s off; setting it", self.name, drift)
        opcode, payload = commands.clock_payload()
        wire = commands.encode(opcode, payload, self._keyring, seq=self._tsn.next())
        await self._backend.write(WRITE_UUID, wire)

    async def _wait_awake(self) -> None:
        """Heartbeat every 2 s until the lock answers anything, or give up."""
        self._awake_evt.clear()
        deadline = time.monotonic() + max(2, self.cfg.wake_timeout)
        while time.monotonic() < deadline:
            await self._heartbeat()
            try:
                await asyncio.wait_for(self._awake_evt.wait(), timeout=2)
                return
            except asyncio.TimeoutError:
                continue
        raise TransportError(
            "lock did not wake (it only answers while awake — touch the keypad)")

    def _on_notify(self, data: bytes) -> None:
        try:
            frame = frames.parse(data)
        except Exception as e:  # noqa: BLE001
            log.debug("%s: unparseable notify %s: %s", self.name, data.hex(), e)
            return
        self._awake_evt.set()   # any frame (incl. the 0x00 ack) means it's awake
        if frame.opcode == 0x00:
            return              # command/heartbeat ack, echoes the TSN
        log.debug("%s: notify opcode 0x%02x tsn %d", self.name, frame.opcode, frame.tsn)
        # Ack lock reports as the app does, or the lock resends each one; and
        # handle each report once even if a resend still slips through.
        if frame.opcode in crypto.ACKED_NOTIFIES:
            self._ack(frame.tsn)
        key = (frame.opcode, frame.tsn, frame.payload)
        now = time.monotonic()
        if key == self._last_rx and now - self._last_rx_at < 3:
            return
        self._last_rx, self._last_rx_at = key, now
        # The 0x08 auth reply is decrypted with password1||password2 (the app's
        # dedicated C0264b.a() path), NOT the session key — the session token is
        # exactly what this reply carries. All other notifies use the session
        # key once auth has completed (commands.decode_payload -> key_for).
        if frame.opcode == crypto.NOTIFY_AUTH:
            key = self._keyring.auth_reply_key()
            if key is None:
                return
            try:
                plain = (crypto.decrypt_payload(frame.payload, key)
                         if frame.encrypted else frame.payload)
                self._keyring.set_session_from_auth_reply(plain)
                self._auth_evt.set()
            except Exception as e:  # noqa: BLE001
                log.debug("%s: bad auth reply %s: %s", self.name, data.hex(), e)
            return
        try:
            plain = commands.decode_payload(frame, self._keyring)
        except Exception as e:  # noqa: BLE001
            log.debug("%s: undecodable notify %s: %s", self.name, data.hex(), e)
            return
        if frame.opcode == crypto.OP_BASE_INFO:
            # 0x12 reply: authoritative state + battery (see decode_base_info).
            try:
                self._last_status = commands.decode_base_info(plain)
            except Exception as e:  # noqa: BLE001
                log.debug("%s: bad base info %s: %s", self.name, data.hex(), e)
                return
            if self._backend:
                self._last_status.rssi = self._backend.rssi()
            self._lock_clock = commands.lock_clock(plain)
            self._baseinfo_evt.set()
            return
        if frame.opcode in (crypto.NOTIFY_OPERATION, crypto.NOTIFY_ALARM,
                            crypto.NOTIFY_RECORD):
            log.debug("%s: report 0x%02x payload %s", self.name, frame.opcode, plain.hex())
        event = None
        if frame.opcode == crypto.NOTIFY_OPERATION:
            # Locked/unlocked (and how). Also re-read base info for the full
            # state + battery; a settings change (source 9) only needs that.
            self._reread_evt.set()
            report = commands.decode_operation_report(plain)
            event = report.event if report else None
            if event and event.kind is EventKind.UNLOCKED and self._hold_until:
                log.info("%s: unlocked while One Touch was armed", self.name)
                self._disarm()
        elif frame.opcode == crypto.NOTIFY_RECORD:     # ML2 models
            self._reread_evt.set()
            event = commands.record_to_event(commands.parse_record(plain[:9]))
        elif frame.opcode == crypto.NOTIFY_ALARM:
            event = commands.decode_alarm_report(plain)
        if event:
            self._last_event_at = event.at
            if self.listener:
                self.listener.on_event("", event, self.name)

    def _ack(self, tsn: int) -> None:
        if not self._backend:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return                      # no loop (unit tests): nothing to send on
        backend = self._backend

        async def send() -> None:
            try:
                await backend.write(WRITE_UUID, frames.ack_frame(tsn))
            except Exception as e:  # noqa: BLE001
                log.debug("%s: ack failed: %s", self.name, e)
        loop.create_task(send())

    async def send(self, lock_id: str, command: Command) -> LockStatus | None:
        lc = self.locks.get(lock_id)
        if not lc:
            raise TransportError(f"unknown lock {lock_id}")
        try:
            opcode, payload = commands.operate_payload(command)
        except NotImplementedError as e:
            raise TransportError(str(e))
        await self._ensure(lc)
        wire = commands.encode(opcode, payload, self._keyring, seq=self._tsn.next())
        await self._backend.write(WRITE_UUID, wire)
        self._touch()
        # The motor takes a few seconds; the lock then sends an operation
        # report, which updates the state and triggers a base-info re-read.
        # Reading straight away would only see the old state, so just schedule
        # a fallback re-read in case that report never arrives.
        asyncio.get_running_loop().call_later(
            OPERATE_FALLBACK_REREAD, self._reread_evt.set)
        return None  # new state arrives via the report / re-read callbacks

    async def refresh(self, lock_id: str) -> LockStatus:
        lc = self.locks.get(lock_id)
        if not lc:
            raise TransportError(f"unknown lock {lock_id}")
        await self._ensure(lc)
        return await self._query_base_info()

    async def arm_one_touch(self, lock_id: str) -> None:
        """Arm One Touch Unlock: the lock unlocks on the next keypad touch.

        Sends the armed unlock (0x02 [0x00, 0x04, 0x01]) and holds the link
        with heartbeats for ``one_touch_window`` seconds or until the lock
        reports the unlock — the app keeps the link up the same way.
        """
        lc = self.locks.get(lock_id)
        if not lc:
            raise TransportError(f"unknown lock {lock_id}")
        await self._ensure(lc)
        await self._send_arm()
        self._armed_lock = lock_id
        self._armed_at = time.monotonic()
        self._hold_until = self._armed_at + max(10, self.cfg.one_touch_window)
        log.info("%s: One Touch Unlock armed for %d s", self.name,
                 max(10, self.cfg.one_touch_window))
        self._emit_armed(True)

    async def _send_arm(self) -> None:
        wire = commands.encode(commands.OP_OPERATE, commands.OPERATE_ONE_TOUCH_PAYLOAD,
                               self._keyring, seq=self._tsn.next())
        await self._backend.write(WRITE_UUID, wire)
        self._touch()

    async def _reconnect_held(self) -> None:
        """stay_connected: the session ended; open a new one (retrying)."""
        lc = self.locks.get(self._session_lock_id or "")
        if lc is None:
            return
        delay = 1.0
        while self.cfg.stay_connected:
            try:
                await self._ensure(lc)
                return
            except Exception as e:  # noqa: BLE001
                log.debug("%s: reconnect failed: %s", self.name, e)
                await asyncio.sleep(delay)
                delay = min(delay * 2, 60)

    async def _rearm(self) -> None:
        """The lock ended the armed session (~40 s): reconnect and re-arm for
        the rest of the window, as the app does."""
        lc = self.locks.get(self._armed_lock or "")
        try:
            if lc is None:
                raise TransportError("no armed lock")
            await self._ensure(lc)
            if self._hold_until and time.monotonic() < self._hold_until:
                await self._send_arm()
                log.debug("%s: One Touch re-armed", self.name)
        except Exception as e:  # noqa: BLE001
            log.warning("%s: could not re-arm One Touch: %s", self.name, e)
            self._disarm()

    def _disarm(self) -> None:
        self._hold_until = 0.0
        self._emit_armed(False)

    def _emit_armed(self, armed: bool) -> None:
        if self.listener:
            self.listener.on_status(
                "", LockStatus(extra={"one_touch_armed": armed}), self.name)

    async def set_option(self, lock_id: str, option: str, value) -> LockStatus:
        """Write one 0x06 setting, then re-read base info to confirm it."""
        lc = self.locks.get(lock_id)
        if not lc:
            raise TransportError(f"unknown lock {lock_id}")
        try:
            opcode, payload = commands.option_payload(option, value)
        except ValueError as e:
            raise TransportError(str(e))
        await self._ensure(lc)
        wire = commands.encode(opcode, payload, self._keyring, seq=self._tsn.next())
        await self._backend.write(WRITE_UUID, wire)
        self._touch()
        await asyncio.sleep(0.5)   # let the lock apply it before reading back
        return await self._query_base_info()

    async def _ensure(self, lc: LockConfig) -> None:
        # Serialised: a poll, an advert-triggered refresh and an HA command can
        # all arrive together, and must share one session, not race to open two.
        async with self._session_lock:
            if self._backend and self._backend.is_connected():
                self._start_keepalive()   # resume it if it idled out on a held link
                return
            await self._connect(lc)

    # -- base info + keep-alive --------------------------------------------

    def _touch(self) -> None:
        self._last_activity = time.monotonic()

    async def _query_base_info(self, *, emit: bool = False) -> LockStatus:
        """Send a 0x12 base-info query and await the decoded reply.

        Returns the last-known status (empty on timeout). With ``emit`` the
        fresh status is also pushed to the listener, for spontaneous re-reads.
        """
        if not self._backend:
            return self._last_status or LockStatus()
        self._touch()
        self._baseinfo_evt.clear()
        opcode, payload = commands.base_info_request()
        wire = commands.encode(opcode, payload, self._keyring, seq=self._tsn.next())
        await self._backend.write(WRITE_UUID, wire)
        try:
            await asyncio.wait_for(self._baseinfo_evt.wait(), timeout=8)
        except asyncio.TimeoutError:
            log.debug("%s: base-info query timed out", self.name)
            return self._last_status or LockStatus()
        status = self._last_status or LockStatus()
        if emit and self.listener and self._last_status is not None:
            self.listener.on_status("", status, self.name)
        return status

    def _start_keepalive(self) -> None:
        if self._hb_task is None or self._hb_task.done():
            self._hb_task = asyncio.create_task(self._keepalive())

    async def _keepalive(self) -> None:
        """Hold the link with heartbeats and service re-read requests.

        Sends a 0xAA heartbeat every ``heartbeat_interval`` seconds of quiet to
        hold the link inside the lock's ~28 s wake window, and re-reads base
        info whenever a 0x05 push or an operate sets ``_reread_evt``. Stops
        heartbeating after ``idle_disconnect`` idle seconds and lets the lock
        drop the link itself, so we don't pin the radio awake between polls.
        """
        hb = max(1, self.cfg.heartbeat_interval)
        idle = max(hb, self.cfg.idle_disconnect)
        self._touch()
        started = time.monotonic()
        try:
            while self._backend and self._backend.is_connected():
                woke = await self._wait_reread_or_lost(hb)
                if self._lost_evt.is_set():
                    break
                if not woke:
                    now = time.monotonic()
                    if self._hold_until and now > self._hold_until:
                        log.info("%s: One Touch window ended unused", self.name)
                        self._disarm()
                    # Stay connected while One Touch is armed (or always, with
                    # stay_connected); otherwise let the lock drop the link.
                    holding = bool(self._hold_until) or self.cfg.stay_connected
                    if not holding and now - self._last_activity > idle:
                        return
                    if holding and now - self._last_activity > ARMED_KEEPALIVE:
                        # an encrypted command resets the lock's session timer;
                        # while armed, re-arm (anything else would cancel it)
                        if self._hold_until:
                            await self._send_arm()
                        else:
                            await self._query_base_info()
                        continue
                    await self._heartbeat()
                    continue
                self._reread_evt.clear()
                await self._query_base_info(emit=True)
            log.info("%s: lock closed the link after %.0f s connected",
                     self.name, time.monotonic() - started)
            if self._hold_until:
                if time.monotonic() < self._hold_until - 5:
                    log.info("%s: lock ended the armed session; re-arming", self.name)
                    asyncio.create_task(self._rearm())
                    return
                self._disarm()
            if self.cfg.stay_connected:
                asyncio.create_task(self._reconnect_held())
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001
            log.debug("%s: keep-alive ended: %s", self.name, e)

    async def _wait_reread_or_lost(self, timeout: float) -> bool:
        """Wait for a re-read request or the end of the session; False on timeout."""
        waits = {asyncio.ensure_future(self._reread_evt.wait()),
                 asyncio.ensure_future(self._lost_evt.wait())}
        done, pending = await asyncio.wait(
            waits, timeout=timeout, return_when=asyncio.FIRST_COMPLETED)
        for w in pending:
            w.cancel()
        return bool(done)

    async def _heartbeat(self) -> None:
        try:
            wire = commands.encode(crypto.OP_HEARTBEAT, b"\xff", self._keyring)
            await self._backend.write(WRITE_UUID, wire)
        except Exception as e:  # noqa: BLE001
            log.debug("%s: heartbeat failed: %s", self.name, e)

    # -- live updates from advertisements -----------------------------------

    async def start(self) -> None:
        """Watch the locks' advertisements through the proxy (esphome only).

        The lock ends every session after ~35 s, so we can't stay connected to
        hear keypad or thumb-turn use. But its advertisement carries an event
        counter that changes within seconds of anything happening at the door;
        on a change we connect and read the state (see commands.parse_advert).
        """
        if not (self.cfg.enabled and self.cfg.adapter == "esphome" and self.locks):
            return
        link = self._get_link()
        for lock_id, lc in self.locks.items():
            if lc.mac:
                addr = int(lc.mac.replace(":", ""), 16)
                link.add_advert_listener(
                    addr, lambda data, _id=lock_id: self._on_advert(_id, data))
        self._watch_task = asyncio.create_task(self._watch_link())

    async def _watch_link(self) -> None:
        while True:
            try:
                await self._get_link().ensure()
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001
                log.warning("%s: Bluetooth proxy unreachable: %s", self.name, e)
            await asyncio.sleep(30)

    def _on_advert(self, lock_id: str, data: bytes) -> None:
        lc = self.locks.get(lock_id)
        if not lc:
            return
        info = commands.parse_advert(data, self._keyring_for(lc).auth_reply_key())
        if info is None:
            return
        prev = self._adv_counter.get(lock_id)
        self._adv_counter[lock_id] = info.counter
        if prev is None or prev == info.counter:
            return                    # first sighting, or nothing new
        if self._backend and self._backend.is_connected():
            return                    # in a session: the reports carry it
        if info.at and abs(info.at - self._last_event_at) < 5:
            return                    # our own command, already reported
        if self._advert_task and not self._advert_task.done():
            return
        log.debug("%s: advert counter %d -> %d; reading state", self.name,
                  prev, info.counter)
        self._advert_task = asyncio.create_task(self._advert_refresh(lock_id, info))

    async def _advert_refresh(self, lock_id: str, info) -> None:
        before = self._last_status.state if self._last_status else None
        try:
            status = await self.refresh(lock_id)
        except Exception as e:  # noqa: BLE001
            log.debug("%s: advert-triggered read failed: %s", self.name, e)
            return
        if not self.listener:
            return
        self.listener.on_status(lock_id, status, self.name)
        after = status.state
        if before and after in (LockState.LOCKED, LockState.UNLOCKED) and after != before:
            kind = EventKind.LOCKED if after is LockState.LOCKED else EventKind.UNLOCKED
            method, slot = commands.method_and_user("unknown", info.user)
            event = LockEvent(kind=kind, method=method, user=slot,
                              at=info.at or time.time())
            self._last_event_at = event.at
            self.listener.on_event(lock_id, event, self.name)

    async def stop(self) -> None:
        if self._watch_task:
            self._watch_task.cancel()
            self._watch_task = None
        await self._teardown()
        if self._link:
            await self._link.close()
