"""What every way of reaching a lock must provide.

A transport owns its link (a Bluetooth connection, or the bridge's session)
and reports back through a TransportListener. The controller decides which
transport to use for each command; transports never call each other.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Protocol

from ..model import Command, LockEvent, LockStatus


class TransportError(Exception):
    """The transport could not carry out the request (retry elsewhere)."""


class TransportListener(Protocol):
    def on_status(self, lock_id: str, status: LockStatus, transport: str) -> None: ...

    def on_event(self, lock_id: str, event: LockEvent, transport: str) -> None: ...

    def on_availability(self, lock_id: str, transport: str, available: bool) -> None: ...


class Transport(ABC):
    name: str = "?"
    # True when the lock's changes arrive on their own (the bridge pushes
    # events); False when they must be polled (Bluetooth, between adverts).
    pushes: bool = False

    def __init__(self) -> None:
        self.listener: TransportListener | None = None

    async def start(self) -> None:
        """Open long-lived resources (sockets, scanners). Default: none."""

    async def stop(self) -> None:
        """Release everything start() opened. Default: none."""

    @abstractmethod
    def available(self, lock_id: str) -> bool:
        """Whether a command sent now has a reasonable chance of arriving."""

    @abstractmethod
    async def send(self, lock_id: str, command: Command) -> LockStatus | None:
        """Carry out the command; return the lock's reported status if any.

        Raise TransportError when it didn't happen, so the controller can try
        the next transport.
        """

    @abstractmethod
    async def refresh(self, lock_id: str) -> LockStatus:
        """Ask the lock for its current status."""

    async def arm_one_touch(self, lock_id: str) -> None:
        """Arm One Touch Unlock (unlock on the next keypad touch)."""
        raise TransportError(f"{self.name} cannot arm One Touch Unlock")

    async def set_option(self, lock_id: str, option: str, value) -> LockStatus:
        """Change a lock setting (see commands.OPTIONS); return the new status."""
        raise TransportError(f"{self.name} cannot change settings")
