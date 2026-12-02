"""MQTT discovery and routing tests, with no broker and no asyncio loop."""

import json

import pytest

from alfred2mqtt.config import Config, LockConfig, MqttConfig
from alfred2mqtt.controller import LockController
from alfred2mqtt.model import Command, LockState, LockStatus
from alfred2mqtt.mqtt import bridge as B

LOCK = LockConfig(lock_id="lk1", name="Front Door", mac="AA:BB", model="DB1")


class FakeClient:
    def __init__(self):
        self.published = {}
        self.subscribed = []

    def publish(self, topic, payload=None, retain=False):
        self.published[topic] = payload

    def subscribe(self, topic):
        self.subscribed.append(topic)


class FakeLoop:
    pass


@pytest.fixture
def bridge():
    cfg = Config(mqtt=MqttConfig(base_topic="home/locks"), locks=[LOCK])
    b = B.Bridge(cfg, FakeLoop())
    b.client = FakeClient()
    b.add_controller(LockController(LOCK, [], lambda *_: None))
    return b


def test_discovery_entities_and_unique_ids(bridge):
    payloads = bridge._discovery_payloads(LOCK)
    assert payloads["lock"][0] == "lock"
    assert payloads["battery"][0] == "sensor"
    assert payloads["activity"][0] == "event"
    uids = [conf["unique_id"] for _c, conf in payloads.values()]
    assert len(uids) == len(set(uids))
    assert all(u.startswith("alfred_lk1") for u in uids)


def test_lock_entity_topics_and_payloads(bridge):
    _c, conf = bridge._discovery_payloads(LOCK)["lock"]
    assert conf["command_topic"] == "home/locks/lk1/set"
    assert conf["state_topic"] == "home/locks/lk1/state"
    assert conf["payload_lock"] == "LOCK"
    assert conf["state_jammed"] == "JAMMED"
    # two-level availability
    assert conf["availability_mode"] == "all"
    assert {a["topic"] for a in conf["availability"]} == {
        "home/locks/bridge/availability", "home/locks/lk1/availability"}


def test_connectivity_depends_on_bridge_only(bridge):
    _c, conf = bridge._discovery_payloads(LOCK)["connectivity"]
    assert [a["topic"] for a in conf["availability"]] == [
        "home/locks/bridge/availability"]


def test_publish_discovery_writes_config_topics(bridge):
    bridge._publish_discovery(LOCK)
    topics = bridge.client.published.keys()
    assert "homeassistant/lock/alfred_lk1/config" in topics
    assert "homeassistant/event/alfred_lk1_activity/config" in topics


def test_publish_status_sets_state_and_attributes(bridge):
    bridge._publish_status("lk1", LockStatus(state=LockState.LOCKED, battery=80))
    assert bridge.client.published["home/locks/lk1/state"] == "LOCKED"
    attrs = json.loads(bridge.client.published["home/locks/lk1/attributes"])
    assert attrs["battery"] == 80


def test_unlock_code_adds_code_format(bridge):
    lc = LockConfig(lock_id="lk2", unlock_code="1234")
    _c, conf = bridge._discovery_payloads(lc)["lock"]
    assert "code_format" in conf


def test_command_parsing_rejects_bad_unlock_code():
    cfg = Config(mqtt=MqttConfig(base_topic="t"),
                 locks=[LockConfig(lock_id="lk2", unlock_code="1234")])
    b = B.Bridge(cfg, FakeLoop())
    b.client = FakeClient()
    ctrl = LockController(cfg.locks[0], [], lambda *_: None)
    assert b._command_from(ctrl, "UNLOCK 0000") is None
    assert b._command_from(ctrl, "UNLOCK 1234") == Command.UNLOCK
    assert b._command_from(ctrl, "LOCK") == Command.LOCK


def test_connect_publishes_lock_availability():
    # With availability_mode: all, lock entities stay unavailable in HA unless
    # the per-lock availability topic is published.
    from alfred2mqtt.transport.base import Transport

    class Up(Transport):
        name = "ble"

        def available(self, lock_id):
            return True

        async def send(self, lock_id, command):
            return None

        async def refresh(self, lock_id):
            return LockStatus()

    cfg = Config(mqtt=MqttConfig(base_topic="home/locks"), locks=[LOCK])
    b = B.Bridge(cfg, FakeLoop())
    b.client = FakeClient()
    b.add_controller(LockController(LOCK, [Up()], lambda *_: None))
    b._on_connect(b.client, None, None, 0)
    assert b.client.published["home/locks/lk1/availability"] == "online"
    assert b.client.published["home/locks/bridge/availability"] == "online"


def test_connect_marks_lock_offline_without_transport(bridge):
    bridge._on_connect(bridge.client, None, None, 0)
    assert bridge.client.published["home/locks/lk1/availability"] == "offline"


def test_model_specific_entities_follow_lock_features(bridge):
    # A lock without a door sensor: no Door entity (and any old one removed),
    # but its supported settings appear.
    status = LockStatus(state=LockState.LOCKED,
                        extra={"features": ["away_mode", "auto_lock"],
                               "away_mode": False, "volume": "softly"})
    bridge._publish_status("lk1", status)
    pub = bridge.client.published
    assert pub["homeassistant/binary_sensor/alfred_lk1_door/config"] == ""
    assert pub["homeassistant/switch/alfred_lk1_inside_lock/config"] == ""
    away = json.loads(pub["homeassistant/switch/alfred_lk1_away_mode/config"])
    assert away["command_topic"] == "home/locks/lk1/set/away_mode"
    vol = json.loads(pub["homeassistant/select/alfred_lk1_volume/config"])
    assert vol["options"] == ["Mute", "Softly", "Loud"]
    assert "homeassistant/switch/alfred_lk1_power_save/config" in pub


def test_model_specific_entities_published_once(bridge):
    status = LockStatus(extra={"features": ["door_sensor"]})
    bridge._publish_status("lk1", status)
    bridge.client.published.clear()
    bridge._publish_status("lk1", status)          # same features: no re-publish
    assert not any("/config" in t for t in bridge.client.published)


def test_stop_sends_offline_before_disconnecting(bridge):
    calls = []

    class Info:
        def wait_for_publish(self, timeout=None):
            calls.append(("wait", timeout))

    class Client:
        def publish(self, topic, payload=None, retain=False):
            calls.append(("publish", topic, payload, retain))
            return Info()

        def disconnect(self):
            calls.append(("disconnect",))

        def loop_stop(self):
            calls.append(("loop_stop",))
    bridge.client = Client()
    bridge.stop()
    assert [c[0] for c in calls] == ["publish", "wait", "disconnect", "loop_stop"]
    assert calls[0][2:] == ("offline", True) and calls[1][1]


def test_stop_still_disconnects_when_offline_cannot_be_sent(bridge):
    calls = []

    class Client:
        def publish(self, *a, **kw):
            raise RuntimeError("not connected")

        def disconnect(self):
            calls.append("disconnect")

        def loop_stop(self):
            calls.append("loop_stop")
    bridge.client = Client()
    bridge.stop()
    assert calls == ["disconnect", "loop_stop"]
