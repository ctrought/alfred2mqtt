"""Per-lock controller: keeps last-known status and picks a transport.

One LockController per lock. It tries transports in the configured order
(bridge first, Bluetooth fallback by default) for commands, keeps the merged
last-known LockStatus, and drives the LOCKING/UNLOCKING -> settled/JAMMED
lifecycle. Transports report asynchronously through the controller's callbacks.
"""

from __future__ import annotations

import asyncio
import logging
import time

from .config import LockConfig
from .model import Command, LockEvent, LockState, LockStatus
from .transport.base import Transport, TransportError

log = logging.getLogger("alfred2mqtt.controller")

# How long to wait for a LOCKING/UNLOCKING to settle before calling it jammed.
OPERATE_TIMEOUT = 20.0


class LockController:
    def __init__(self, cfg: LockConfig, transports: list[Transport],
                 on_change) -> None:
        self.cfg = cfg
        self.transports = transports        # in priority order
        self.on_change = on_change          # callback(lock_id, status)
        self.status = LockStatus(state=LockState.UNKNOWN)
        self._pending: Command | None = None
        self._pending_since = 0.0
        self._lock = asyncio.Lock()

    @property
    def lock_id(self) -> str:
        return self.cfg.lock_id

    def best_transport(self) -> Transport | None:
        for t in self.transports:
            if t.available(self.lock_id):
                return t
        return None

    @property
    def transport_name(self) -> str:
        t = self.best_transport()
        return t.name if t else "none"

    # -- inbound from transports -------------------------------------------

    def ingest_status(self, status: LockStatus, transport: str) -> None:
        merged = status.merged_into(self.status)
        if self._pending:
            if merged.state == self._pending.target:
                self._pending = None        # the lock got there
            elif merged.state is not None:
                # A reading taken while the motor is still moving reports the
                # old state; keep showing LOCKING/UNLOCKING until the target is
                # reached or tick() times it out as JAMMED.
                merged.state = self._pending.pending
        self.status = merged
        self.on_change(self.lock_id, self.status)

    def ingest_event(self, event: LockEvent) -> None:
        implied = event.implied_state()
        if implied is not None:
            if self._pending and implied == self._pending.target:
                self._pending = None
            self.status = LockStatus(state=implied).merged_into(self.status)
        self.on_change(self.lock_id, self.status)

    def tick(self) -> None:
        """Called periodically: time out a stuck operate as JAMMED."""
        if self._pending and time.time() - self._pending_since > OPERATE_TIMEOUT:
            log.warning("%s: %s did not settle; marking JAMMED",
                        self.lock_id, self._pending.name)
            self._pending = None
            self.status = LockStatus(state=LockState.JAMMED).merged_into(self.status)
            self.on_change(self.lock_id, self.status)

    # -- outbound ----------------------------------------------------------

    async def operate(self, command: Command) -> None:
        async with self._lock:
            before = self.status.state
            self._pending = command
            self._pending_since = time.time()
            # optimistic transient state for responsive HA UI
            self.status = LockStatus(state=command.pending).merged_into(self.status)
            self.on_change(self.lock_id, self.status)
            last_err: Exception | None = None
            for t in self.transports:
                if not t.available(self.lock_id):
                    continue
                try:
                    # Don't let tick() call it JAMMED while we're still
                    # connecting / waiting for the lock to wake.
                    self._pending_since = float("inf")
                    reported = await t.send(self.lock_id, command)
                    # Time the settle from when the lock got the command, not
                    # from the request: reaching it may first wait for it to wake.
                    self._pending_since = time.time()
                    if reported is not None:
                        self.ingest_status(reported, t.name)
                    return
                except Exception as e:  # noqa: BLE001 — any failure: try the next one
                    last_err = e
                    log.warning("%s: %s failed on %s: %s",
                                self.lock_id, command.name, t.name, e)
            # Nothing reached the lock: drop the optimistic LOCKING/UNLOCKING
            # and show the last known state again.
            self._pending = None
            self.status = LockStatus(
                state=before or LockState.UNKNOWN).merged_into(self.status)
            self.on_change(self.lock_id, self.status)
            if last_err:
                raise last_err
            raise TransportError("no transport available")

    async def arm_one_touch(self) -> None:
        """Arm One Touch Unlock; the lock reports the unlock when touched."""
        async with self._lock:
            t = self.best_transport()
            if not t:
                raise TransportError("no transport available")
            await t.arm_one_touch(self.lock_id)

    async def set_option(self, option: str, value) -> None:
        """Change a lock setting (away mode, auto-lock, volume, ...)."""
        async with self._lock:
            t = self.best_transport()
            if not t:
                raise TransportError("no transport available")
            status = await t.set_option(self.lock_id, option, value)
            self.ingest_status(status, t.name)

    async def refresh(self) -> None:
        t = self.best_transport()
        if not t:
            return
        try:
            status = await t.refresh(self.lock_id)
            self.ingest_status(status, t.name)
        except TransportError as e:
            log.debug("%s: refresh failed on %s: %s", self.lock_id, t.name, e)
