#!/usr/bin/env python3
"""Extract per-lock keys from the Alfred app with Frida, into devices.json.

This is the no-cloud key-fetch path: run the Alfred Home app on a rooted device
or emulator (it only needs to reach the Alfred cloud to sync the device list, not
the lock over Bluetooth), sign in, then run this. It reads password1/password2/
systemId straight from app memory via tools/frida_dump_keys.js and writes a
devices.json alfred2mqtt can use. Secrets go memory -> file; only a masked
summary is printed.

Prereqs:
  - Frida 16.x client (`pip install 'frida==16.7.19'`) and the matching
    frida-server running on the device (Frida 17 removed the global Java bridge).
  - The Alfred app running and logged in.

Usage:
  python3 tools/extract_keys_frida.py --device emulator-5554 --out devices.json
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
JS = (HERE / "frida_dump_keys.js").read_text()


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--device", default=None, help="Frida device id (e.g. emulator-5554)")
    ap.add_argument("--package", default="com.alfred.home")
    ap.add_argument("--out", default="devices.json")
    args = ap.parse_args()

    import frida  # imported here so the rest of the repo needs no frida

    dev = frida.get_device(args.device) if args.device else frida.get_usb_device()
    # attach by pid (process name lookup is unreliable on Android)
    pid = next((p.pid for p in dev.enumerate_processes()
                if p.name == args.package or args.package in (p.name or "")), None)
    if pid is None:
        sys.exit(f"{args.package} is not running on {args.device or 'usb'}; "
                 "launch and sign in first")
    session = dev.attach(pid)
    script = session.create_script(JS)
    got: list = []
    script.on("message", lambda m, d: got.append(m["payload"])
              if m.get("type") == "send" else print("ERR", m, file=sys.stderr))
    script.load()
    script.exports_sync.grab()
    time.sleep(3)

    locks = got[0] if got else []
    entries = [lk for lk in locks if lk.get("lock_id") and not lk.get("error")]
    out = Path(args.out)
    out.write_text(json.dumps(entries, indent=2))
    try:
        out.chmod(0o600)
    except OSError:
        pass
    for e in entries:
        print(f"  {e.get('name') or e['lock_id']:16}  model={e.get('model')}  "
              f"mac={e.get('mac')}  keyA={len(e.get('key') or '')//2}B  "
              f"keyB={len(e.get('password2') or '')//2}B")
    print(f"wrote {len(entries)} lock(s) to {out}")


if __name__ == "__main__":
    main()
