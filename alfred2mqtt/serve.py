"""Wire transports, controllers and the MQTT bridge together and run the loop."""

from __future__ import annotations

import asyncio
import logging
import signal
import sys

from .cloud.bootstrap import Provision, bootstrap, can_login, login_and_cache
from .cloud.client import AlfredAuthError
from .config import Config, LockConfig, locks_from_json
from .controller import LockController
from .mqtt.bridge import Bridge
from .transport.ble import BleTransport
from .transport.bridge import BridgeTransport

log = logging.getLogger("alfred2mqtt.serve")

# Background key-fetch retry (only when there is no cached devices.json).
RETRY_FIRST = 300          # seconds
RETRY_MAX = 6 * 3600
# Podman/Docker send SIGTERM and SIGKILL after 10 s; finish well before that.
SHUTDOWN_TIMEOUT = 5       # seconds for the transports to disconnect
STOP_SIGNALS = (signal.SIGTERM, signal.SIGINT)


def _exit_on_signal(signum, frame) -> None:   # noqa: ARG001
    """Outside the event loop (the startup key fetch): exit at once.

    In a container alfred2mqtt is PID 1, and the kernel drops signals PID 1 has
    no handler for, so without this SIGTERM is ignored until the SIGKILL."""
    log.info("received %s; exiting", signal.Signals(signum).name)
    sys.exit(0)


def _install_sync_handlers() -> None:
    for sig in STOP_SIGNALS:
        signal.signal(sig, _exit_on_signal)


def _install_loop_handlers(loop: asyncio.AbstractEventLoop, stop: asyncio.Event) -> None:
    """Inside the event loop: ask the main loop to shut down cleanly."""
    def on_signal(sig: signal.Signals) -> None:
        if not stop.is_set():
            log.info("received %s; shutting down", sig.name)
        stop.set()
    for sig in STOP_SIGNALS:
        try:
            loop.add_signal_handler(sig, on_signal, sig)
        except (NotImplementedError, RuntimeError, ValueError):
            pass    # not the main thread (tests) or no signal support


def _resolve_locks(cfg: Config) -> list[LockConfig]:
    if cfg.locks:
        return cfg.locks
    return locks_from_json(cfg.alfred.devices_file)


async def _provision_retry(cfg: Config, restart: asyncio.Event) -> None:
    """No cached keys and the cloud was unreachable: keep trying, gently.

    A rejected login is never retried (bad password / locked account) - that
    needs a config change, and hammering sign-in risks locking the account.
    """
    delay = RETRY_FIRST
    loop = asyncio.get_running_loop()
    while True:
        await asyncio.sleep(delay)
        try:
            await loop.run_in_executor(None, login_and_cache, cfg.alfred)
        except AlfredAuthError as e:
            log.error("Alfred sign-in rejected (%s); not retrying. Fix the account "
                      "settings and restart.", e)
            return
        except Exception as e:  # noqa: BLE001
            delay = min(delay * 2, RETRY_MAX)
            log.warning("lock key fetch failed again (%s); retrying in %d min",
                        e, delay // 60)
            continue
        log.info("lock keys fetched; restarting the bridge to load them")
        restart.set()
        return


async def _run(cfg: Config, prov: Provision | None = None) -> bool:
    """Run the bridge until SIGTERM/SIGINT. Returns True when it should be
    started again (keys arrived)."""
    locks = _resolve_locks(cfg)
    restart = asyncio.Event()
    stop = asyncio.Event()
    _install_loop_handlers(asyncio.get_running_loop(), stop)
    retry_task = None
    if not locks:
        log.warning("no locks configured; provide devices.json (see README) or a "
                    "`locks:` block. Serving availability only.")
        if prov is not None and prov.should_retry and can_login(cfg.alfred)[0]:
            retry_task = asyncio.create_task(_provision_retry(cfg, restart))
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
        while not (restart.is_set() or stop.is_set()):
            for c in bridge.controllers.values():
                c.tick()
            try:
                await asyncio.wait_for(stop.wait(), 5)
            except TimeoutError:
                pass
    except (KeyboardInterrupt, asyncio.CancelledError):
        stop.set()
    finally:
        poller.cancel()
        if retry_task:
            retry_task.cancel()
        await _stop_transports(ordered)
        bridge.stop()
    return restart.is_set() and not stop.is_set()


async def _stop_transports(transports) -> None:
    """Disconnect every transport, but never take longer than SHUTDOWN_TIMEOUT."""
    async def one(t):
        try:
            await t.stop()
        except Exception as e:  # noqa: BLE001 — shutting down anyway
            log.debug("stopping %s: %s", type(t).__name__, e)
    try:
        await asyncio.wait_for(asyncio.gather(*(one(t) for t in transports)),
                               SHUTDOWN_TIMEOUT)
    except TimeoutError:
        log.warning("transports did not stop within %d s; exiting anyway",
                    SHUTDOWN_TIMEOUT)


def run(config_path: str) -> None:
    cfg = Config.load(config_path)
    logging.getLogger().setLevel(cfg.log_level.upper())
    _install_sync_handlers()
    # Resolve the lock keys before anything starts: sign in to the Alfred cloud
    # if policy says so (no cache yet, or refresh=always). An explicit `locks:`
    # list never touches the cloud.
    prov = Provision() if cfg.locks else bootstrap(cfg.alfred)
    while asyncio.run(_run(cfg, prov)):
        _install_sync_handlers()    # asyncio put back the defaults when it closed
        prov = Provision()          # the keys are cached now; don't sign in again
    log.info("stopped")
