"""Lock state, events and commands, independent of how we reach the lock.

Both transports (the Wi-Fi Bridge and direct Bluetooth) decode what the lock
says into these types, so the controller and the MQTT side never see a raw
frame. Protocol details live in protocol/ and PROTOCOL.md.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from enum import Enum


class LockState(str, Enum):
    LOCKED = "LOCKED"
    UNLOCKED = "UNLOCKED"
    LOCKING = "LOCKING"
    UNLOCKING = "UNLOCKING"
    JAMMED = "JAMMED"
    UNKNOWN = "UNKNOWN"


class Command(str, Enum):
    LOCK = "LOCK"
    UNLOCK = "UNLOCK"

    @property
    def target(self) -> LockState:
        return LockState.LOCKED if self is Command.LOCK else LockState.UNLOCKED

    @property
    def pending(self) -> LockState:
        return LockState.LOCKING if self is Command.LOCK else LockState.UNLOCKING


class EventKind(str, Enum):
    """Home Assistant event types for the Activity entity.

    Kept deliberately small: how it happened (keypad, app, thumb-turn, ...)
    and who did it go in the event's attributes, so an automation can trigger
    on "unlocked" and then filter on method or user.
    """
    LOCKED = "locked"
    UNLOCKED = "unlocked"
    JAMMED = "jammed"
    ALARM = "alarm"         # tamper, wrong-code lockout, low battery, ...


@dataclass
class LockEvent:
    kind: EventKind
    # keypad | app | manual | auto | one_touch | rfid | remote | unknown
    method: str = "unknown"
    user: int | None = None         # PIN / credential slot, when the lock says
    detail: str = ""                # alarm type, or anything else worth showing
    at: float = field(default_factory=time.time)

    def implied_state(self) -> LockState | None:
        return {EventKind.LOCKED: LockState.LOCKED,
                EventKind.UNLOCKED: LockState.UNLOCKED,
                EventKind.JAMMED: LockState.JAMMED}.get(self.kind)

    def as_dict(self) -> dict:
        out = {"event_type": self.kind.value, "method": self.method,
               "at": round(self.at, 3)}
        if self.user is not None:
            out["user"] = self.user
        if self.detail:
            out["detail"] = self.detail
        return out


@dataclass
class LockStatus:
    """A (possibly partial) snapshot. None means "not reported this time"."""
    state: LockState | None = None
    battery: int | None = None      # percent
    rssi: int | None = None         # dBm, Bluetooth only
    # Settings and anything else the protocol reports (auto_lock, volume, ...),
    # published as attributes and, where writable, as config entities.
    extra: dict = field(default_factory=dict)

    def merged_into(self, base: "LockStatus") -> "LockStatus":
        """Return base updated with every field this snapshot reports."""
        return LockStatus(
            state=self.state if self.state is not None else base.state,
            battery=self.battery if self.battery is not None else base.battery,
            rssi=self.rssi if self.rssi is not None else base.rssi,
            extra={**base.extra, **self.extra},
        )
