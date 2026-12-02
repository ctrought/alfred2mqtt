"""Controller lifecycle and transport-failover tests."""

import asyncio

import pytest

from alfred2mqtt.config import LockConfig
from alfred2mqtt.controller import LockController
from alfred2mqtt.model import Command, LockState, LockStatus
from alfred2mqtt.transport.base import Transport, TransportError

LC = LockConfig(lock_id="lk1", name="Front")


class FakeTransport(Transport):
    def __init__(self, name, *, up=True, fail=False, reports=None):
        super().__init__()
        self.name = name
        self.up = up
        self.fail = fail
        self.reports = reports
        self.sent = []

    def available(self, lock_id):
        return self.up

    async def send(self, lock_id, command):
        self.sent.append(command)
        if self.fail:
            raise TransportError("down")
        return self.reports

    async def refresh(self, lock_id):
        return self.reports or LockStatus()


def changes():
    seen = []
    return seen, (lambda lock_id, status: seen.append(status.state))


def test_failover_to_second_transport():
    t1 = FakeTransport("bridge", up=True, fail=True)
    t2 = FakeTransport("ble", up=True, reports=LockStatus(state=LockState.UNLOCKED))
    seen, cb = changes()
    ctrl = LockController(LC, [t1, t2], cb)
    asyncio.run(ctrl.operate(Command.UNLOCK))
    assert t1.sent == [Command.UNLOCK]
    assert t2.sent == [Command.UNLOCK]
    assert ctrl.status.state == LockState.UNLOCKED


def test_operate_sets_optimistic_pending_state():
    t = FakeTransport("ble", up=True, reports=None)
    seen, cb = changes()
    ctrl = LockController(LC, [t], cb)
    asyncio.run(ctrl.operate(Command.LOCK))
    assert LockState.LOCKING in seen


def test_pending_times_out_as_jammed():
    t = FakeTransport("ble", up=True, reports=None)
    seen, cb = changes()
    ctrl = LockController(LC, [t], cb)
    asyncio.run(ctrl.operate(Command.LOCK))
    ctrl._pending_since -= 100       # pretend the operate was long ago
    ctrl.tick()
    assert ctrl.status.state == LockState.JAMMED


def test_event_clears_pending_and_sets_state():
    t = FakeTransport("ble", up=True)
    seen, cb = changes()
    ctrl = LockController(LC, [t], cb)
    from alfred2mqtt.model import EventKind, LockEvent
    asyncio.run(ctrl.operate(Command.UNLOCK))
    ctrl.ingest_event(LockEvent(kind=EventKind.UNLOCKED, method="app"))
    assert ctrl.status.state == LockState.UNLOCKED
    assert ctrl._pending is None


def test_no_transport_raises():
    t = FakeTransport("ble", up=False)
    seen, cb = changes()
    ctrl = LockController(LC, [t], cb)
    with pytest.raises(TransportError):
        asyncio.run(ctrl.operate(Command.LOCK))


def test_no_jammed_while_transport_is_still_connecting():
    # Reaching the lock can take longer than the settle timeout (connect +
    # waiting for it to wake); that must not be reported as JAMMED.
    class Slow(FakeTransport):
        async def send(self, lock_id, command):
            ctrl._pending_since -= 1000       # pretend connecting took ages
            ctrl.tick()                       # the serve loop ticks meanwhile
            return None

    seen, cb = changes()
    ctrl = LockController(LC, [Slow("ble")], cb)
    asyncio.run(ctrl.operate(Command.UNLOCK))
    assert LockState.JAMMED not in seen
    assert ctrl.status.state == LockState.UNLOCKING   # now waiting to settle


def test_failed_operate_restores_previous_state():
    t = FakeTransport("ble", up=True, fail=True)
    seen, cb = changes()
    ctrl = LockController(LC, [t], cb)
    ctrl.status = LockStatus(state=LockState.LOCKED)
    with pytest.raises(TransportError):
        asyncio.run(ctrl.operate(Command.UNLOCK))
    assert ctrl.status.state == LockState.LOCKED
    assert ctrl._pending is None


def test_stale_reading_during_operate_keeps_transient_state():
    # Seen live: a base-info read taken while the motor was still moving said
    # LOCKED and flipped HA from UNLOCKING back to LOCKED before UNLOCKED.
    t = FakeTransport("ble", up=True, reports=None)
    seen, cb = changes()
    ctrl = LockController(LC, [t], cb)
    ctrl.status = LockStatus(state=LockState.LOCKED)
    asyncio.run(ctrl.operate(Command.UNLOCK))
    ctrl.ingest_status(LockStatus(state=LockState.LOCKED, battery=37), "ble")
    assert ctrl.status.state == LockState.UNLOCKING
    assert ctrl.status.battery == 37                 # other fields still update
    ctrl.ingest_status(LockStatus(state=LockState.UNLOCKED), "ble")
    assert ctrl.status.state == LockState.UNLOCKED and ctrl._pending is None
    assert seen[-3:] == [LockState.UNLOCKING, LockState.UNLOCKING, LockState.UNLOCKED]
