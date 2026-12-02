"""Wire transports, controllers and the MQTT bridge together and run the loop."""

from __future__ import annotations

import asyncio
import logging

from .config import Config, LockConfig, locks_from_json
from .controller import LockController
from .mqtt.bridge import Bridge
from .transport.ble import BleTransport
from .transport.bridge import BridgeTransport

log = logging.getLogger("alfred2mqtt.serve")


def _resolve_locks(cfg: Config) -> list[LockConfig]:
    if cfg.locks:
        return cfg.locks
    return locks_from_json(cfg.alfred.devices_file)


async def _run(cfg: Config) -> None:
    locks = _resolve_locks(cfg)
    if not locks:
        log.warning("no locks configured; provide devices.json (see README) or a "
                    "`locks:` block. Serving availability only.")
    lock_map = {lc.lock_id: lc for lc in locks}
    loop = asyncio.get_running_loop()

    ble = BleTransport(cfg.ble, lock_map)
    wifi = BridgeTransport(cfg.wifi_bridge, lock_map)
    by_name = {"ble": ble, "bridge": wifi}
    ordered = [by_name[n] for n in cfg.transport_order if n in by_name]

    bridge = Bridge(cfg, loop)

    def on_change(lock_id: str, status) -> None:
        bridge.on_status(lock_id, status)

    for lc in locks:
        ctrl = LockController(lc, ordered, on_change)
        bridge.add_controller(ctrl)

    # route transport callbacks (which carry an empty lock_id for single-lock
    # connections) to the right controller and on to MQTT
    class _Listener:
        def on_status(self, lock_id, status, transport):
            cid = lock_id or (locks[0].lock_id if len(locks) == 1 else "")
            c = bridge.controllers.get(cid)
            if c:
                c.ingest_status(status, transport)

        def on_event(self, lock_id, event, transport):
            cid = lock_id or (locks[0].lock_id if len(locks) == 1 else "")
            c = bridge.controllers.get(cid)
            if c:
                c.ingest_event(event)
                bridge.on_event(cid, event)

        def on_availability(self, lock_id, transport, available):
            bridge.on_availability(lock_id, available)

    listener = _Listener()
    ble.listener = listener
    wifi.listener = listener

    bridge.connect()
    for t in ordered:
        await t.start()

    async def poll() -> None:
        # Read state + battery shortly after start, then every poll_interval.
        # A lock that is asleep simply fails this round (logged at debug).
        await asyncio.sleep(5)
        while True:
            for c in list(bridge.controllers.values()):
                try:
                    await c.refresh()
                except Exception as e:  # noqa: BLE001 — keep polling
                    log.debug("%s: poll failed: %s", c.lock_id, e)
            await asyncio.sleep(max(60, cfg.ble.poll_interval))

    poller = asyncio.create_task(poll())
    try:
        while True:
            for c in bridge.controllers.values():
                c.tick()
            await asyncio.sleep(5)
    except (KeyboardInterrupt, asyncio.CancelledError):
        pass
    finally:
        poller.cancel()
        for t in ordered:
            await t.stop()
        bridge.stop()


def run(config_path: str) -> None:
    cfg = Config.load(config_path)
    logging.getLogger().setLevel(cfg.log_level.upper())
    asyncio.run(_run(cfg))
