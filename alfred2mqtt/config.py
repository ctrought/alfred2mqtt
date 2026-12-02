"""Configuration loading for alfred2mqtt.

Values come from a YAML file and/or environment variables (env overrides file),
so the same image works as a standalone container (env) and as a Home Assistant
app (hassio.py maps app options to env). Lock keys are fetched from the Alfred
cloud at startup (cloud/bootstrap.py) and cached in devices.json; an explicit
`locks:` list or a pre-written devices.json (e.g. from
tools/extract_keys_frida.py) skips the cloud entirely.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field, fields
from pathlib import Path

import yaml


@dataclass
class MqttConfig:
    host: str = "localhost"
    port: int = 1883
    username: str | None = None
    password: str | None = None
    base_topic: str = "alfred2mqtt"
    discovery_prefix: str = "homeassistant"


@dataclass
class AlfredConfig:
    """Alfred account (for the key fetch) + where the keys are cached."""
    email: str | None = None
    password: str | None = None
    devices_file: str = "devices.json"      # cache of fetched lock keys
    refresh: str = "if_missing"             # if_missing | always | never
    app_secrets: str = "secrets/alfred_app.json"   # app-wide constants (not your login)
    sdc_url: str = "https://sdc-us.alfred-iot.com/api"


@dataclass
class BleConfig:
    """Direct Bluetooth transport.

    adapter=esphome drives an ESPHome Bluetooth-proxy node directly (no HA);
    adapter=bleak uses a local Bluetooth adapter (e.g. on a Pi by the door).
    """
    enabled: bool = True
    adapter: str = "esphome"           # esphome | bleak | none
    esphome_host: str | None = None
    esphome_port: int = 6053
    esphome_password: str | None = None     # legacy API password
    esphome_noise_psk: str | None = None    # API encryption key (preferred)
    bleak_adapter: str | None = None        # e.g. "hci0"; None = default
    ble_address_type: int = 0          # 0 = public (lock MAC is a real OUI), 1 = random
    poll_interval: int = 3600          # seconds between state/battery polls
    idle_disconnect: int = 10          # drop the link after this many idle secs
    heartbeat_interval: int = 5        # 0xAA keep-alive cadence while connected
    wake_timeout: int = 30             # how long to wait for the lock to wake
    one_touch_window: int = 180        # seconds One Touch Unlock stays armed
    # Hold the lock's session open permanently (encrypted read every 25 s):
    # live keypad/thumb-turn events with their method, at a battery cost.
    stay_connected: bool = False


@dataclass
class BridgeConfig:
    """The Alfred Wi-Fi Bridge, taken local (see PROTOCOL.md)."""
    enabled: bool = False
    listen_host: str = "0.0.0.0"
    listen_port: int = 0               # 0 until recon fixes the protocol/port


@dataclass
class LockConfig:
    lock_id: str
    name: str = ""
    mac: str = ""                      # Bluetooth address
    model: str = ""
    key: str = ""                      # password1 (12-byte key A, hex)
    password2: str = ""                # password2 (4-byte key B, hex)
    system_id: str = ""                # systemId (8 bytes, hex) for BLE auth
    bridge_id: str = ""                # which bridge relays it, if any
    device_id: str = ""               # the lock's printed serial (ZD...)
    unlock_code: str = ""              # if set, HA must send this to unlock


@dataclass
class Config:
    mqtt: MqttConfig = field(default_factory=MqttConfig)
    alfred: AlfredConfig = field(default_factory=AlfredConfig)
    ble: BleConfig = field(default_factory=BleConfig)
    wifi_bridge: BridgeConfig = field(default_factory=BridgeConfig)
    locks: list[LockConfig] = field(default_factory=list)
    log_level: str = "INFO"
    # Which transport to try first for a command; the other is the fallback.
    transport_order: list[str] = field(default_factory=lambda: ["bridge", "ble"])

    @classmethod
    def load(cls, path: str = "config.yaml") -> "Config":
        raw: dict = {}
        if path and Path(path).exists():
            raw = yaml.safe_load(Path(path).read_text()) or {}
        mqtt = _build(MqttConfig, raw.get("mqtt"), _env_mqtt())
        alfred = _build(AlfredConfig, raw.get("alfred"), _env_alfred())
        ble = _build(BleConfig, raw.get("ble"), _env_ble())
        wifi_bridge = _build(BridgeConfig, raw.get("wifi_bridge"), {})
        cfg = cls(
            mqtt=mqtt, alfred=alfred, ble=ble, wifi_bridge=wifi_bridge,
            log_level=os.environ.get("LOG_LEVEL", raw.get("log_level", "INFO")),
            transport_order=raw.get("transport_order") or ["bridge", "ble"],
        )
        for d in (raw.get("locks") or []):
            cfg.locks.append(LockConfig(**d))
        return cfg


def _build(cls, section: dict | None, env: dict):
    """Make a config section, ignoring keys this version doesn't know.

    Lets an older config.yaml (e.g. with the removed alfred.email) still load.
    """
    known = {f.name for f in fields(cls)}
    merged = {**(section or {}), **env}
    return cls(**{k: v for k, v in merged.items() if k in known})


def locks_from_json(path: str) -> list[LockConfig]:
    """Load LockConfig entries from a devices.json (see README)."""
    if not Path(path).exists():
        return []
    return [
        LockConfig(
            lock_id=d["lock_id"], name=d.get("name", ""), mac=d.get("mac", ""),
            model=d.get("model", ""), key=d.get("key", ""),
            password2=d.get("password2", ""), system_id=d.get("system_id", ""),
            bridge_id=d.get("bridge_id", ""), device_id=d.get("device_id", ""),
            unlock_code=d.get("unlock_code", ""))
        for d in json.loads(Path(path).read_text())
    ]


def _env_mqtt() -> dict:
    out: dict = {}
    for key, env in (("host", "MQTT_HOST"), ("username", "MQTT_USER"),
                     ("password", "MQTT_PASS"), ("base_topic", "MQTT_BASE_TOPIC"),
                     ("discovery_prefix", "MQTT_DISCOVERY_PREFIX")):
        if os.environ.get(env):
            out[key] = os.environ[env]
    if os.environ.get("MQTT_PORT"):
        out["port"] = int(os.environ["MQTT_PORT"])
    return out


def _env_alfred() -> dict:
    out: dict = {}
    for key, env in (("email", "ALFRED_EMAIL"), ("password", "ALFRED_PASSWORD"),
                     ("devices_file", "DEVICES_FILE"), ("refresh", "DEVICES_REFRESH"),
                     ("app_secrets", "ALFRED_APP_SECRETS"), ("sdc_url", "ALFRED_SDC_URL")):
        if os.environ.get(env):
            out[key] = os.environ[env]
    return out


def _env_ble() -> dict:
    out: dict = {}
    for key, env in (("adapter", "BLE_ADAPTER"), ("esphome_host", "ESPHOME_HOST"),
                     ("esphome_password", "ESPHOME_PASSWORD"),
                     ("esphome_noise_psk", "ESPHOME_NOISE_PSK"),
                     ("bleak_adapter", "BLEAK_ADAPTER")):
        if os.environ.get(env):
            out[key] = os.environ[env]
    if os.environ.get("ESPHOME_PORT"):
        out["esphome_port"] = int(os.environ["ESPHOME_PORT"])
    if os.environ.get("BLE_POLL_INTERVAL"):
        out["poll_interval"] = int(os.environ["BLE_POLL_INTERVAL"])
    if os.environ.get("BLE_STAY_CONNECTED"):
        out["stay_connected"] = os.environ["BLE_STAY_CONNECTED"].strip().lower() in (
            "1", "true", "yes", "on")
    if os.environ.get("BLE_ONE_TOUCH_WINDOW"):
        out["one_touch_window"] = int(os.environ["BLE_ONE_TOUCH_WINDOW"])
    if os.environ.get("BLE_HEARTBEAT_INTERVAL"):
        out["heartbeat_interval"] = int(os.environ["BLE_HEARTBEAT_INTERVAL"])
    return out
