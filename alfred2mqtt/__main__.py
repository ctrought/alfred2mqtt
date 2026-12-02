"""alfred2mqtt CLI.

Commands:
  list                  Show saved locks (keys masked).
  probe --lock <id>     Connect and print state + battery.
  lock / unlock         Operate a lock from the command line.
  login                 Sign in to the Alfred cloud and save lock keys to devices.json.
  serve                 Run the MQTT bridge.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import sys
from pathlib import Path


def cmd_list(args):
    p = Path(args.devices)
    if not p.exists():
        sys.exit(f"missing {args.devices}; see README: Getting your lock keys")
    for d in json.loads(p.read_text()):
        print(f"  {d.get('name') or d['lock_id']:24} {d['lock_id']}  "
              f"mac={d.get('mac','')}  model={d.get('model','')}  "
              f"key={'*' * len(d.get('key',''))}  bridge={d.get('bridge_id') or '-'}")


def _one_lock(args):
    from .config import Config, locks_from_json
    cfg = Config.load(args.config)
    locks = cfg.locks or locks_from_json(cfg.alfred.devices_file)
    for lc in locks:
        if lc.lock_id == args.lock or not args.lock:
            return cfg, lc
    sys.exit(f"lock {args.lock!r} not found")


def cmd_probe(args):
    from .transport.ble import BleTransport
    cfg, lc = _one_lock(args)

    async def go():
        t = BleTransport(cfg.ble, {lc.lock_id: lc})
        await t.start()
        status = await t.refresh(lc.lock_id)
        print(status)
        await asyncio.sleep(args.listen)
        await t.stop()
    asyncio.run(go())


def cmd_operate(args, command):
    from .transport.ble import BleTransport
    from .model import Command
    cfg, lc = _one_lock(args)

    async def go():
        t = BleTransport(cfg.ble, {lc.lock_id: lc})
        await t.start()
        await t.send(lc.lock_id, Command[command])
        await asyncio.sleep(3)
        await t.stop()
    asyncio.run(go())


def cmd_login(args):
    """Fetch lock keys from the Alfred cloud (the same thing `serve` does at startup)."""
    import getpass
    import os
    from .cloud import bootstrap as bs
    from .cloud.client import AlfredCloud, AlfredCloudError
    from .cloud.crypto import mask_email
    from .config import Config

    cfg = Config.load(args.config)
    a = cfg.alfred
    if args.out:
        a.devices_file = args.out
    configured = a.email
    email = args.email or a.email or input("Alfred account email: ")
    # The configured password (ALFRED_PASSWORD, also set inside the container)
    # belongs to the configured account: never send it for another one.
    same_account = not configured or email.strip().lower() == configured.strip().lower()
    password = ((os.environ.get("ALFRED_PASSWORD") or a.password) if same_account else "") \
        or getpass.getpass(f"Alfred password for {mask_email(email)}: ")
    a.email, a.password = email, password
    key = bs.load_crypto_key(a.app_secrets)
    if key is None:
        sys.exit(f"app constants not found ({a.app_secrets}); see README")
    cloud = AlfredCloud(key, bs.agent_token(a.devices_file, persist=not args.check),
                        a.sdc_url)
    try:
        records = bs.fetch(a, key, cloud=cloud)
    except AlfredCloudError as e:
        sys.exit(f"login failed: {e}")
    if not records:
        sys.exit("signed in, but the account has no Bluetooth door locks")

    if args.check:     # compare against the cache by fingerprint; write nothing
        _print_check(records, bs.read_devices(a.devices_file), a.devices_file)
        return

    merged = bs.merge_devices(bs.read_devices(a.devices_file), records)
    bs.save_devices(merged, a.devices_file)
    for r in records:
        print(f"  {r.name or r.lock_id:20} {r.lock_id[:6]}…  model={r.model}  mac={r.mac}  "
              f"keyA={len(r.key)//2}B  keyB={len(r.password2)//2}B  "
              f"systemId={len(r.system_id)//2}B{'  (shared)' if r.shared else ''}")
    print(f"saved {len(records)} lock(s) to {a.devices_file} (mode 600)")


CHECK_FIELDS = ("key", "password2", "system_id", "mac", "model")


def _print_check(records, cached_entries, devices_file):
    """`login --check`: SAME/DIFF per field against the cache, plus what the cloud
    says about the share. Prints fingerprint comparisons only, never a key."""
    from .cloud import bootstrap as bs

    def find(r):
        for f, v in (("lock_id", r.lock_id), ("device_id", r.device_id), ("mac", r.mac)):
            for d in cached_entries:
                if v and str(d.get(f, "")).lower() == v.lower():
                    return d
        return None

    for r in records:
        label = r.name or r.lock_id[:6]
        owner = "shared to this account" if r.shared else "owned by this account"
        share = f"  [{r.share.describe()}]" if r.share else ""
        print(f"  {label}: {owner}{share}")
        cached, mine = find(r), r.to_entry()
        if cached is None:
            print(f"    not in {devices_file}")
            continue
        res = {f: "SAME" if bs.digest(str(cached.get(f, ""))) == bs.digest(str(mine[f]))
               else "DIFF" for f in CHECK_FIELDS}
        print("    " + "  ".join(f"{f}={v}" for f, v in res.items()))


def cmd_serve(args):
    from .hassio import apply_addon_options
    from .serve import run
    apply_addon_options()
    run(args.config)


def main(argv=None):
    p = argparse.ArgumentParser(prog="alfred2mqtt")
    sub = p.add_subparsers(dest="cmd", required=True)

    pls = sub.add_parser("list")
    pls.add_argument("--devices", default="devices.json")
    pls.set_defaults(func=cmd_list)

    for name in ("probe", "lock", "unlock"):
        q = sub.add_parser(name)
        q.add_argument("--config", default="config.yaml")
        q.add_argument("--lock", default="")
        if name == "probe":
            q.add_argument("--listen", type=float, default=10.0)
            q.set_defaults(func=cmd_probe)
        else:
            q.set_defaults(func=lambda a, _n=name: cmd_operate(a, _n.upper()))

    pl = sub.add_parser("login")
    pl.add_argument("--config", default="config.yaml")
    pl.add_argument("--email", default="")
    pl.add_argument("--out", default="", help="devices file to write (default: config's)")
    pl.add_argument("--check", action="store_true",
                    help="compare with the existing devices file by fingerprint; write nothing")
    pl.set_defaults(func=cmd_login)

    ps = sub.add_parser("serve")
    ps.add_argument("--config", default="config.yaml")
    ps.set_defaults(func=cmd_serve)

    args = p.parse_args(argv)
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    args.func(args)


if __name__ == "__main__":
    main()
