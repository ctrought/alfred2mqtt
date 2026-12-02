"""MQTT bridge: Home Assistant <-> Alfred lock(s).

Modeled on enbrighten2mqtt: paho-mqtt on its own thread, one discovery config
topic per entity, two-level availability (bridge + lock) with
`availability_mode: all`, discovery republished when HA comes back online. The
control core is asyncio (bleak / aioesphomeapi are async), so paho callbacks
hand work to the loop with run_coroutine_threadsafe.

Entities per lock (MQTT discovery):
  - lock:          LOCKED/UNLOCKED/LOCKING/UNLOCKING/JAMMED
  - sensor:        Battery (%), Transport (bridge/ble), Signal (RSSI)
  - binary_sensor: Connectivity
  - event:         Activity (lock/unlock/jam/alarm, with method + user)
  - button:        Refresh
Model-specific (created once base info says the lock supports them):
  - binary_sensor: Door (door sensor fitted)
  - switch:        Away mode, Auto re-lock, Inside lock, Bluetooth energy saving
  - select:        Volume (Mute / Softly / Loud)
"""

from __future__ import annotations

import asyncio
import json
import logging
from importlib import metadata

import paho.mqtt.client as mqtt

from ..config import Config, LockConfig
from ..controller import LockController
from ..model import Command, LockEvent, LockStatus
from ..protocol import commands

log = logging.getLogger("alfred2mqtt.bridge")


def _version() -> str | None:
    try:
        return metadata.version("alfred2mqtt")
    except metadata.PackageNotFoundError:
        return None


class Bridge:
    def __init__(self, cfg: Config, loop: asyncio.AbstractEventLoop) -> None:
        self.cfg = cfg
        self.loop = loop
        self.controllers: dict[str, LockController] = {}
        # lock_id -> model-specific entity keys currently published
        self._optional_published: dict[str, frozenset] = {}
        self.client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2,
                                  client_id="alfred2mqtt")
        if cfg.mqtt.username:
            self.client.username_pw_set(cfg.mqtt.username, cfg.mqtt.password)
        self.client.on_connect = self._on_connect
        self.client.on_message = self._on_message
        base = cfg.mqtt.base_topic
        self.client.will_set(f"{base}/bridge/availability", "offline", retain=True)

    # -- topics ------------------------------------------------------------

    def _t(self, lock_id: str, leaf: str) -> str:
        return f"{self.cfg.mqtt.base_topic}/{lock_id}/{leaf}"

    # -- lifecycle ---------------------------------------------------------

    def add_controller(self, ctrl: LockController) -> None:
        self.controllers[ctrl.lock_id] = ctrl

    def connect(self) -> None:
        self.client.connect(self.cfg.mqtt.host, self.cfg.mqtt.port, 60)
        self.client.loop_start()

    def stop(self) -> None:
        """Publish offline, then disconnect. A clean disconnect suppresses the
        will, so the offline message must be sent before the network loop stops."""
        base = self.cfg.mqtt.base_topic
        try:
            info = self.client.publish(f"{base}/bridge/availability", "offline", retain=True)
            info.wait_for_publish(timeout=2)
        except Exception as e:  # noqa: BLE001 — not connected, queue full, ...
            log.debug("could not publish offline: %s", e)
        finally:
            self.client.disconnect()
            self.client.loop_stop()

    # -- MQTT callbacks ----------------------------------------------------

    def _on_connect(self, client, userdata, flags, reason_code, properties=None):
        log.info("connected to MQTT (%s)", reason_code)
        client.publish(f"{self.cfg.mqtt.base_topic}/bridge/availability",
                       "online", retain=True)
        client.subscribe(f"{self.cfg.mqtt.discovery_prefix}/status")
        for ctrl in self.controllers.values():
            self._publish_discovery(ctrl.cfg)
            client.subscribe(self._t(ctrl.lock_id, "set/#"))
            client.subscribe(self._t(ctrl.lock_id, "set"))
            # Lock-level availability: online while some transport can reach
            # it. Without this the lock entities (availability_mode: all) stay
            # unavailable in HA. A sleeping lock is still "available" — it is
            # woken on demand, and the controller times a stuck operate out.
            self.on_availability(ctrl.lock_id, ctrl.best_transport() is not None)
            self._publish_status(ctrl.lock_id, ctrl.status)

    def _on_message(self, client, userdata, msg):
        try:
            self._route(msg.topic, msg.payload.decode())
        except Exception as e:  # noqa: BLE001
            log.warning("bad command on %s: %s", msg.topic, e)

    def _route(self, topic: str, payload: str) -> None:
        if topic == f"{self.cfg.mqtt.discovery_prefix}/status":
            if payload == "online":
                for ctrl in self.controllers.values():
                    self._publish_discovery(ctrl.cfg)
                    self._publish_status(ctrl.lock_id, ctrl.status)
            return
        lock_id, _, leaf = topic[len(self.cfg.mqtt.base_topic) + 1:].partition("/")
        ctrl = self.controllers.get(lock_id)
        if not ctrl:
            return
        if leaf == "set":
            self._dispatch(ctrl, self._command_from(ctrl, payload))
        elif leaf == "set/refresh":
            asyncio.run_coroutine_threadsafe(ctrl.refresh(), self.loop)
        elif leaf == "set/one_touch":
            fut = asyncio.run_coroutine_threadsafe(ctrl.arm_one_touch(), self.loop)
            fut.add_done_callback(lambda f: f.exception() and log.warning(
                "%s: arming One Touch failed: %s", ctrl.lock_id, f.exception()))
        elif leaf.startswith("set/") and leaf[4:] in commands.OPTIONS:
            self._dispatch_option(ctrl, leaf[4:], payload)

    def _dispatch_option(self, ctrl: LockController, option: str, payload: str) -> None:
        p = payload.strip()
        if option == "volume":
            value = p.lower()
            if value not in commands.VOLUME_LEVELS:
                log.warning("%s: bad volume %r", ctrl.lock_id, payload)
                return
        elif p.upper() in ("ON", "OFF"):
            value = p.upper() == "ON"
        else:
            log.warning("%s: bad %s value %r", ctrl.lock_id, option, payload)
            return
        fut = asyncio.run_coroutine_threadsafe(ctrl.set_option(option, value), self.loop)

        def _done(f):
            if exc := f.exception():
                log.warning("%s: setting %s failed: %s", ctrl.lock_id, option, exc)
        fut.add_done_callback(_done)

    def _command_from(self, ctrl: LockController, payload: str) -> Command | None:
        parts = payload.split()
        verb = parts[0].upper() if parts else ""
        if verb == "LOCK":
            return Command.LOCK
        if verb == "UNLOCK":
            code_req = ctrl.cfg.unlock_code
            # If an unlock code is configured, HA sends `UNLOCK <code>`.
            if code_req and (len(parts) < 2 or parts[1] != code_req):
                log.warning("%s: unlock rejected (bad/missing code)", ctrl.lock_id)
                return None
            return Command.UNLOCK
        log.debug("%s: unhandled command %r", ctrl.lock_id, payload)
        return None

    def _dispatch(self, ctrl: LockController, command: Command | None) -> None:
        if command is None:
            return
        fut = asyncio.run_coroutine_threadsafe(ctrl.operate(command), self.loop)

        def _done(f):
            exc = f.exception()
            if exc:
                log.warning("%s: %s failed: %s", ctrl.lock_id, command.name, exc)
        fut.add_done_callback(_done)

    # -- publishing (called from the asyncio loop) -------------------------

    def on_status(self, lock_id: str, status: LockStatus) -> None:
        """Controller callback. Safe to call from the loop thread."""
        self._publish_status(lock_id, status)

    def on_event(self, lock_id: str, event: LockEvent) -> None:
        self.client.publish(self._t(lock_id, "event"),
                            json.dumps(event.as_dict()))

    def on_availability(self, lock_id: str, available: bool) -> None:
        self.client.publish(self._t(lock_id, "availability"),
                            "online" if available else "offline", retain=True)

    def _publish_status(self, lock_id: str, status: LockStatus) -> None:
        ctrl = self.controllers.get(lock_id)
        if status.state is not None:
            self.client.publish(self._t(lock_id, "state"), status.state.value,
                                retain=True)
        attrs = dict(status.extra)
        if status.battery is not None:
            attrs["battery"] = status.battery
        if status.rssi is not None:
            attrs["rssi"] = status.rssi
        if ctrl:
            attrs["transport"] = ctrl.transport_name
        self.client.publish(self._t(lock_id, "attributes"), json.dumps(attrs),
                            retain=True)
        if ctrl and "features" in status.extra:
            features = set(status.extra["features"])
            if status.rssi is not None:
                features.add("rssi")
            self._sync_optional(ctrl.cfg, features)

    # -- HA discovery ------------------------------------------------------

    def _device_block(self, d: LockConfig) -> dict:
        block = {
            "identifiers": [f"alfred_{d.lock_id}"],
            "manufacturer": "Alfred",
            "model": d.model or "Smart Lock",
            "name": d.name or "Alfred Lock",
        }
        if v := _version():
            block["sw_version"] = v
        return block

    def _discovery_payloads(self, d: LockConfig) -> dict[str, tuple[str, dict]]:
        base = self.cfg.mqtt.base_topic
        bridge_avail = {"topic": f"{base}/bridge/availability"}
        lock_avail = {"topic": self._t(d.lock_id, "availability")}
        attrs = self._t(d.lock_id, "attributes")
        dev = self._device_block(d)

        def with_avail(conf: dict, *, lock_level=True) -> dict:
            av = [bridge_avail] + ([lock_avail] if lock_level else [])
            return {**conf, "device": dev, "availability": av,
                    "availability_mode": "all"}

        out: dict[str, tuple[str, dict]] = {}
        lock_conf = {
            "name": None, "unique_id": f"alfred_{d.lock_id}",
            "state_topic": self._t(d.lock_id, "state"),
            "command_topic": self._t(d.lock_id, "set"),
            "payload_lock": "LOCK", "payload_unlock": "UNLOCK",
            "state_locked": "LOCKED", "state_unlocked": "UNLOCKED",
            "state_locking": "LOCKING", "state_unlocking": "UNLOCKING",
            "state_jammed": "JAMMED",
            "json_attributes_topic": attrs,
        }
        if d.unlock_code:
            lock_conf["code_format"] = r"\d+"
        out["lock"] = ("lock", with_avail(lock_conf))

        out["battery"] = ("sensor", with_avail({
            "name": "Battery", "unique_id": f"alfred_{d.lock_id}_battery",
            "device_class": "battery", "unit_of_measurement": "%",
            "entity_category": "diagnostic",
            "state_topic": attrs, "value_template": "{{ value_json.battery }}"}))

        out["transport"] = ("sensor", with_avail({
            "name": "Transport", "unique_id": f"alfred_{d.lock_id}_transport",
            "entity_category": "diagnostic", "icon": "mdi:transit-connection-variant",
            "state_topic": attrs, "value_template": "{{ value_json.transport }}"}))

        out["activity"] = ("event", with_avail({
            "name": "Activity", "unique_id": f"alfred_{d.lock_id}_activity",
            "state_topic": self._t(d.lock_id, "event"),
            "event_types": ["locked", "unlocked", "jammed", "alarm"]}))

        out["one_touch"] = ("button", with_avail({
            "name": "Arm One Touch Unlock", "unique_id": f"alfred_{d.lock_id}_one_touch",
            "icon": "mdi:gesture-tap",
            "command_topic": self._t(d.lock_id, "set/one_touch")}))

        out["one_touch_armed"] = ("binary_sensor", with_avail({
            "name": "One Touch armed", "unique_id": f"alfred_{d.lock_id}_one_touch_armed",
            "icon": "mdi:gesture-tap-hold",
            "state_topic": attrs, "payload_on": "ON", "payload_off": "OFF",
            "value_template": "{{ 'ON' if value_json.one_touch_armed | default(false) "
                              "else 'OFF' }}"}))

        out["refresh"] = ("button", with_avail({
            "name": "Refresh", "unique_id": f"alfred_{d.lock_id}_refresh",
            "entity_category": "diagnostic", "icon": "mdi:refresh",
            "command_topic": self._t(d.lock_id, "set/refresh")}))

        out["connectivity"] = ("binary_sensor", with_avail({
            "name": "Connectivity", "unique_id": f"alfred_{d.lock_id}_connectivity",
            "device_class": "connectivity", "entity_category": "diagnostic",
            "state_topic": self._t(d.lock_id, "availability"),
            "payload_on": "online", "payload_off": "offline"}, lock_level=False))
        return out

    def _optional_payloads(self, d: LockConfig) -> dict[str, tuple[str, dict, str | None]]:
        """Entities that exist only on some models: key -> (component, conf,
        required feature or None). Published once base info reports what the
        lock supports (commands.decode_base_info -> extra["features"])."""
        base = self.cfg.mqtt.base_topic
        attrs = self._t(d.lock_id, "attributes")
        common = {
            "device": self._device_block(d),
            "availability": [{"topic": f"{base}/bridge/availability"},
                             {"topic": self._t(d.lock_id, "availability")}],
            "availability_mode": "all",
            "state_topic": attrs,
        }

        def switch(key, name, icon, feature):
            return ("switch", {
                **common, "name": name, "unique_id": f"alfred_{d.lock_id}_{key}",
                "entity_category": "config", "icon": icon,
                "command_topic": self._t(d.lock_id, f"set/{key}"),
                "payload_on": "ON", "payload_off": "OFF",
                "value_template": f"{{{{ 'ON' if value_json.{key} else 'OFF' }}}}",
            }, feature)

        return {
            # Only once an RSSI is known: a proxy that connects by address may
            # never see the lock advertise, so Signal would stay unknown.
            "signal": ("sensor", {
                **common, "name": "Signal", "unique_id": f"alfred_{d.lock_id}_signal",
                "device_class": "signal_strength", "unit_of_measurement": "dBm",
                "entity_category": "diagnostic",
                "value_template": "{{ value_json.rssi }}",
            }, "rssi"),
            "door": ("binary_sensor", {
                **common, "name": "Door", "unique_id": f"alfred_{d.lock_id}_door",
                "device_class": "door", "payload_on": "ON", "payload_off": "OFF",
                "value_template": "{% if value_json.door_open is defined %}"
                                  "{{ 'ON' if value_json.door_open else 'OFF' }}"
                                  "{% else %}None{% endif %}",
            }, "door_sensor"),
            "away_mode": switch("away_mode", "Away mode", "mdi:home-export-outline",
                                "away_mode"),
            "auto_lock": switch("auto_lock", "Auto re-lock", "mdi:lock-clock",
                                "auto_lock"),
            "inside_lock": switch("inside_lock", "Inside lock", "mdi:lock-alert",
                                  "inside_lock"),
            "power_save": switch("power_save", "Bluetooth energy saving",
                                 "mdi:battery-heart-variant", None),
            "volume": ("select", {
                **common, "name": "Volume", "unique_id": f"alfred_{d.lock_id}_volume",
                "entity_category": "config", "icon": "mdi:volume-high",
                "command_topic": self._t(d.lock_id, "set/volume"),
                "options": [v.capitalize() for v in commands.VOLUME_LEVELS],
                "value_template": "{{ value_json.volume | capitalize }}",
            }, None),
        }

    def _sync_optional(self, d: LockConfig, features: set[str]) -> None:
        """Create the entities this lock supports and remove the rest."""
        wanted = frozenset(k for k, (_c, _conf, need) in self._optional_payloads(d).items()
                           if need is None or need in features)
        if self._optional_published.get(d.lock_id) == wanted:
            return
        prefix = self.cfg.mqtt.discovery_prefix
        for key, (component, conf, _need) in self._optional_payloads(d).items():
            topic = f"{prefix}/{component}/{conf['unique_id']}/config"
            # An empty retained config removes an entity HA already created.
            self.client.publish(topic, json.dumps(conf) if key in wanted else "",
                                retain=True)
        self._optional_published[d.lock_id] = wanted

    def _publish_discovery(self, d: LockConfig) -> None:
        prefix = self.cfg.mqtt.discovery_prefix
        for component, conf in self._discovery_payloads(d).values():
            self.client.publish(f"{prefix}/{component}/{conf['unique_id']}/config",
                                json.dumps(conf), retain=True)
        # Re-send the model-specific ones with the next status (HA restarted).
        self._optional_published.pop(d.lock_id, None)
