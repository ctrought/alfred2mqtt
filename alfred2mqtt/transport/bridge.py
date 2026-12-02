"""Wi-Fi Bridge (WB1) transport.

The WB1 has no LAN control API; the app sends the same 20-byte application frame
to Alfred's cloud (`/v1/transparent-cmd`) and polls `/v1/transparent-cmd-res`
for the result. This transport reuses that mechanism through cloud/alfred.py.

Two modes (see PROTOCOL.md "Bridge recon"):
  - cloud: use Alfred's cloud to relay frames to the bridge (works today, but
    not local). Useful for validating the frame format against real hardware.
  - local: once recon shows the bridge can be pointed at our own endpoint, this
    is where the local relay client goes. `listen_port == 0` means not set up
    yet, and the transport reports unavailable.

Kept minimal until Gate B (recon) decides whether a local bridge path exists.
"""

from __future__ import annotations

import logging

from ..config import BridgeConfig, LockConfig
from ..model import Command, LockStatus
from .base import Transport, TransportError

log = logging.getLogger("alfred2mqtt.bridge_transport")


class BridgeTransport(Transport):
    name = "bridge"
    pushes = True

    def __init__(self, cfg: BridgeConfig, locks: dict[str, LockConfig],
                 cloud=None) -> None:
        super().__init__()
        self.cfg = cfg
        self.locks = locks
        self.cloud = cloud          # cloud.alfred.AlfredCloud, when in cloud mode

    def available(self, lock_id: str) -> bool:
        if not self.cfg.enabled:
            return False
        lc = self.locks.get(lock_id)
        if not lc or not lc.bridge_id:
            return False
        # A local relay needs a configured listen_port; cloud mode needs a
        # signed-in cloud session. Neither is wired until recon (Gate B).
        return self.cfg.listen_port != 0 and self.cloud is not None

    async def send(self, lock_id: str, command: Command) -> LockStatus | None:
        raise TransportError("bridge transport not enabled yet (see PROTOCOL.md)")

    async def refresh(self, lock_id: str) -> LockStatus:
        raise TransportError("bridge transport not enabled yet (see PROTOCOL.md)")
