"""Home Assistant add-on glue (mirrors enbrighten2mqtt/hassio.py).

When run as an HA add-on, the Supervisor writes options to /data/options.json
and (with `services: mqtt`) exposes the broker. apply_addon_options() maps both
into the environment variables the config layer already reads, so one image is
both a standalone container and an add-on. Outside an add-on this is a no-op.
"""

from __future__ import annotations

import json
import logging
import os

log = logging.getLogger("alfred2mqtt.hassio")

OPTIONS_PATH = "/data/options.json"
_APP_SECRETS_CANDIDATES = ("/config/alfred_app.json", "/app/secrets/alfred_app.json")


def _setenv(key: str, value) -> None:
    if value not in (None, "") and not os.environ.get(key):
        os.environ[key] = str(value)


def _mqtt_from_supervisor() -> None:
    token = os.environ.get("SUPERVISOR_TOKEN")
    if not token or os.environ.get("MQTT_HOST"):
        return
    try:
        import requests
        r = requests.get("http://supervisor/services/mqtt",
                         headers={"Authorization": f"Bearer {token}"}, timeout=10)
        data = (r.json() or {}).get("data", {})
    except Exception as e:  # noqa: BLE001
        log.warning("could not read MQTT service from Supervisor: %s", e)
        return
    if data.get("host"):
        _setenv("MQTT_HOST", data.get("host"))
        _setenv("MQTT_PORT", data.get("port"))
        _setenv("MQTT_USER", data.get("username"))
        _setenv("MQTT_PASS", data.get("password"))
        log.info("using Home Assistant MQTT broker at %s:%s",
                 data.get("host"), data.get("port"))


def apply_addon_options() -> bool:
    if not os.path.exists(OPTIONS_PATH):
        return False
    try:
        opts = json.loads(open(OPTIONS_PATH).read())
    except Exception as e:  # noqa: BLE001
        log.warning("could not read %s: %s", OPTIONS_PATH, e)
        return False

    _setenv("ALFRED_EMAIL", opts.get("alfred_email"))
    _setenv("ALFRED_PASSWORD", opts.get("alfred_password"))
    _setenv("DEVICES_REFRESH", opts.get("device_refresh"))
    for path in _APP_SECRETS_CANDIDATES:
        if os.path.exists(path):
            _setenv("ALFRED_APP_SECRETS", path)
            break
    _setenv("BLE_ADAPTER", opts.get("ble_adapter"))
    _setenv("ESPHOME_HOST", opts.get("esphome_host"))
    _setenv("ESPHOME_PORT", opts.get("esphome_port"))
    _setenv("ESPHOME_NOISE_PSK", opts.get("esphome_noise_psk"))
    _setenv("BLE_POLL_INTERVAL", opts.get("poll_interval"))
    _setenv("BLE_ONE_TOUCH_WINDOW", opts.get("one_touch_window"))
    if opts.get("stay_connected") is not None:
        _setenv("BLE_STAY_CONNECTED", "true" if opts["stay_connected"] else "false")
    lvl = opts.get("log_level")
    _setenv("LOG_LEVEL", lvl.upper() if isinstance(lvl, str) else None)

    if opts.get("mqtt_host"):
        _setenv("MQTT_HOST", opts.get("mqtt_host"))
        _setenv("MQTT_PORT", opts.get("mqtt_port"))
        _setenv("MQTT_USER", opts.get("mqtt_user"))
        _setenv("MQTT_PASS", opts.get("mqtt_pass"))
    else:
        _mqtt_from_supervisor()

    # The add-on maps its config folder (addon_configs/<slug>) to /config, where
    # the fetched devices.json is cached (or users can drop their own there with
    # the File editor or Samba). Forced
    # (not _setenv): the image's own DEVICES_FILE default points at /data.
    os.environ["DEVICES_FILE"] = "/config/devices.json"
    log.info("loaded Home Assistant add-on options")
    return True
