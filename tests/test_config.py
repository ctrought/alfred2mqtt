"""Config loading: env over file, nested sections, locks list."""

import os

from alfred2mqtt.config import Config, locks_from_json


def test_env_overrides_file(tmp_path, monkeypatch):
    cfg_file = tmp_path / "config.yaml"
    cfg_file.write_text(
        "mqtt:\n  host: fromfile\n  port: 1883\n"
        "alfred:\n  email: a@b.c\n  no_such_key: 1\n"
        "ble:\n  adapter: bleak\n")
    monkeypatch.setenv("MQTT_HOST", "fromenv")
    monkeypatch.setenv("ESPHOME_HOST", "proxy.local")
    cfg = Config.load(str(cfg_file))
    assert cfg.mqtt.host == "fromenv"      # env wins
    assert cfg.mqtt.port == 1883           # file kept
    assert cfg.alfred.email == "a@b.c"
    assert not hasattr(cfg.alfred, "no_such_key")  # unknown keys are ignored
    assert cfg.alfred.refresh == "if_missing"
    assert cfg.ble.adapter == "bleak"
    assert cfg.ble.esphome_host == "proxy.local"


def test_locks_from_config(tmp_path):
    cfg_file = tmp_path / "config.yaml"
    cfg_file.write_text(
        "locks:\n  - lock_id: lk1\n    name: Front\n    mac: AA:BB\n    key: 0a0b\n")
    cfg = Config.load(str(cfg_file))
    assert len(cfg.locks) == 1
    assert cfg.locks[0].lock_id == "lk1"
    assert cfg.locks[0].key == "0a0b"


def test_default_transport_order():
    cfg = Config()
    assert cfg.transport_order == ["bridge", "ble"]


def test_locks_from_json(tmp_path):
    p = tmp_path / "devices.json"
    p.write_text('[{"lock_id":"lk1","name":"Front","mac":"AA:BB","key":"0a0b"}]')
    locks = locks_from_json(str(p))
    assert locks[0].lock_id == "lk1"
    assert locks[0].mac == "AA:BB"


def test_stay_connected_env(monkeypatch, tmp_path):
    monkeypatch.setenv("BLE_STAY_CONNECTED", "true")
    assert Config.load(str(tmp_path / "none.yaml")).ble.stay_connected is True
    monkeypatch.setenv("BLE_STAY_CONNECTED", "0")
    assert Config.load(str(tmp_path / "none.yaml")).ble.stay_connected is False
    monkeypatch.delenv("BLE_STAY_CONNECTED")
    assert Config.load(str(tmp_path / "none.yaml")).ble.stay_connected is False


def test_alfred_env(monkeypatch):
    monkeypatch.setenv("ALFRED_EMAIL", "me@example.com")
    monkeypatch.setenv("ALFRED_PASSWORD", "pw")
    monkeypatch.setenv("DEVICES_REFRESH", "always")
    monkeypatch.setenv("ALFRED_APP_SECRETS", "/x/alfred_app.json")
    monkeypatch.setenv("ALFRED_SDC_URL", "https://sdc.example/api")
    a = Config.load("").alfred
    assert (a.email, a.password, a.refresh) == ("me@example.com", "pw", "always")
    assert a.app_secrets == "/x/alfred_app.json"
    assert a.sdc_url == "https://sdc.example/api"
