"""Background key-fetch retry in serve._provision_retry."""

import asyncio
import os
import signal
import subprocess
import sys
import time

import pytest

from alfred2mqtt import serve
from alfred2mqtt.cloud.client import AlfredAuthError, AlfredCloudError
from alfred2mqtt.config import Config


def run(coro):
    return asyncio.run(asyncio.wait_for(coro, 5))


def test_retry_succeeds_then_requests_restart(monkeypatch):
    monkeypatch.setattr(serve, "RETRY_FIRST", 0)
    attempts = []

    def fake(cfg_alfred):
        attempts.append(1)
        if len(attempts) < 3:
            raise AlfredCloudError("down")

    monkeypatch.setattr(serve, "login_and_cache", fake)

    async def go():
        ev = asyncio.Event()
        await serve._provision_retry(Config(), ev)
        return ev.is_set()
    assert run(go()) is True and len(attempts) == 3


def test_retry_stops_on_rejected_login(monkeypatch):
    monkeypatch.setattr(serve, "RETRY_FIRST", 0)
    attempts = []

    def fake(cfg_alfred):
        attempts.append(1)
        raise AlfredAuthError("rejected")

    monkeypatch.setattr(serve, "login_and_cache", fake)

    async def go():
        ev = asyncio.Event()
        await serve._provision_retry(Config(), ev)
        return ev.is_set()
    assert run(go()) is False and len(attempts) == 1


def test_backoff_doubles_up_to_the_cap(monkeypatch):
    delays = []
    real_sleep = asyncio.sleep

    async def fake_sleep(d):
        delays.append(d)
        await real_sleep(0)
        if len(delays) > 6:
            raise asyncio.CancelledError

    monkeypatch.setattr(serve.asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(serve, "RETRY_FIRST", 1000)
    monkeypatch.setattr(serve, "RETRY_MAX", 5000)
    monkeypatch.setattr(serve, "login_and_cache",
                        lambda cfg: (_ for _ in ()).throw(AlfredCloudError("down")))

    async def go():
        with pytest.raises(asyncio.CancelledError):
            await serve._provision_retry(Config(), asyncio.Event())
    run(go())
    assert delays[:4] == [1000, 2000, 4000, 5000] and delays[-1] == 5000


# -- shutdown on SIGTERM (PID 1 in a container ignores unhandled signals) -----

class _FakeTransport:
    def __init__(self, *a, slow=False, **kw):
        self.listener = None
        self.stopped = False
        self.slow = slow

    async def start(self):
        pass

    async def stop(self):
        if self.slow:
            await asyncio.sleep(60)
        self.stopped = True


class _FakeBridge:
    instances = []

    def __init__(self, cfg, loop):
        self.controllers = {}
        self.stopped = False
        _FakeBridge.instances.append(self)

    def add_controller(self, ctrl):
        self.controllers[ctrl.lock_id] = ctrl

    def connect(self):
        pass

    def stop(self):
        self.stopped = True


@pytest.fixture
def fake_io(monkeypatch):
    made = []

    def transport(*a, **kw):
        t = _FakeTransport(*a, **kw)
        made.append(t)
        return t
    monkeypatch.setattr(serve, "BleTransport", transport)
    monkeypatch.setattr(serve, "BridgeTransport", transport)
    monkeypatch.setattr(serve, "Bridge", _FakeBridge)
    _FakeBridge.instances.clear()
    return made


@pytest.mark.parametrize("sig", [signal.SIGTERM, signal.SIGINT])
def test_sigterm_stops_the_loop_cleanly_and_quickly(fake_io, sig):
    async def go():
        asyncio.get_running_loop().call_later(0.2, os.kill, os.getpid(), sig)
        return await serve._run(Config())
    t0 = time.monotonic()
    again = asyncio.run(asyncio.wait_for(go(), 5))
    assert again is False                      # a stop is not a restart
    assert time.monotonic() - t0 < 2           # not the 5 s tick, let alone 10 s
    assert fake_io and all(t.stopped for t in fake_io)
    assert _FakeBridge.instances[0].stopped


def test_a_hung_transport_does_not_block_shutdown(fake_io, monkeypatch):
    monkeypatch.setattr(serve, "SHUTDOWN_TIMEOUT", 0.2)

    async def go():
        ts = [_FakeTransport(slow=True), _FakeTransport()]
        t0 = time.monotonic()
        await serve._stop_transports(ts)
        return time.monotonic() - t0, ts
    took, ts = asyncio.run(go())
    assert took < 1 and ts[1].stopped and not ts[0].stopped


def test_sigterm_outside_the_loop_exits():
    """The startup key fetch runs before the loop; SIGTERM must end it too."""
    code = ("import time\n"
            "from alfred2mqtt import serve\n"
            "serve._install_sync_handlers()\n"
            "print('ready', flush=True)\n"
            "time.sleep(30)\n")
    p = subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE, text=True)
    try:
        assert p.stdout.readline().strip() == "ready"
        p.send_signal(signal.SIGTERM)
        assert p.wait(timeout=5) == 0
    finally:
        p.kill()
