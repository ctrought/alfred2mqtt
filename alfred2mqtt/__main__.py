"""alfred2mqtt CLI.

Commands:
  list                  Show saved locks (keys masked).
  probe --lock <id>     Connect and print state + battery.
  lock / unlock         Operate a lock from the command line.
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

    ps = sub.add_parser("serve")
    ps.add_argument("--config", default="config.yaml")
    ps.set_defaults(func=cmd_serve)

    args = p.parse_args(argv)
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    args.func(args)


if __name__ == "__main__":
    main()
