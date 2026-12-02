#!/usr/bin/env python3
"""Dump the Alfred app's shared Blowfish key into secrets/alfred_app.json.

The cloud returns each lock's password1/password2 wrapped with a Blowfish key
that is baked into the app (JNIUtils.getCryptoKey). It is the same for every
user, so it ships with the image (like enbrighten2mqtt's oem.json) and users
never run this. You only need it to refresh the file after an app update.

Needs a rooted device/emulator running the Alfred app with Frida 16.x
(`pip install 'frida==16.7.19'`, matching frida-server). It makes no network
call; turn networking off first if you want to be sure. Only the key length and
a round-trip check are printed.

  python3 tools/extract_app_constants.py --device emulator-5554 \
      --out secrets/alfred_app.json
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--device", default=None, help="adb serial (default: USB)")
    ap.add_argument("--package", default="com.alfred.home")
    ap.add_argument("--out", default="secrets/alfred_app.json")
    args = ap.parse_args()

    import frida
    dev = frida.get_device(args.device) if args.device else frida.get_usb_device()
    pid = next((p.pid for p in dev.enumerate_processes()
                if p.name == args.package or args.package in (p.name or "")), None)
    if pid is None and args.device:  # Frida lists Android apps by label; ask adb
        import subprocess
        out = subprocess.run(["adb", "-s", args.device, "shell", "pidof", args.package],
                             capture_output=True, text=True).stdout.split()
        pid = int(out[0]) if out else None
    if pid is None:
        sys.exit(f"{args.package} is not running; start the app first")
    session = dev.attach(pid)
    script = session.create_script((HERE / "frida_app_constants.js").read_text())
    script.load()
    consts = script.exports_sync.dump()
    key = bytes.fromhex(consts["crypto_key"])

    # Round-trip: the app encrypts a probe, we decrypt it with the recovered key.
    probe = "alfred2mqtt-probe-0123456789"
    wrapped = base64.b64decode(script.exports_sync.probe(probe))
    from alfred2mqtt.cloud.crypto import blowfish_ecb_decrypt
    ok = blowfish_ecb_decrypt(key, wrapped).decode() == probe
    print(f"crypto_key: {len(key)} bytes; round-trip with app's own cipher: "
          f"{'OK' if ok else 'FAILED'}")
    if not ok:
        return 1

    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(out, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump({"crypto_key": consts["crypto_key"]}, f)
    out.chmod(0o600)
    print(f"wrote {out} (mode 600)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
