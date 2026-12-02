"""Background key-fetch retry in serve._provision_retry."""

import asyncio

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
