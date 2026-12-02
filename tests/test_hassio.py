"""Home Assistant add-on options -> environment."""

import json

from alfred2mqtt import hassio

ENV = ("ALFRED_EMAIL", "ALFRED_PASSWORD", "DEVICES_REFRESH", "ALFRED_APP_SECRETS",
       "MQTT_HOST", "MQTT_PORT", "MQTT_USER", "MQTT_PASS", "LOG_LEVEL", "DEVICES_FILE",
       "BLE_ADAPTER", "ESPHOME_HOST", "ESPHOME_PORT", "ESPHOME_NOISE_PSK",
       "BLE_POLL_INTERVAL", "BLE_ONE_TOUCH_WINDOW", "BLE_STAY_CONNECTED")


def _clean(monkeypatch):
    """apply_addon_options writes os.environ directly; have monkeypatch undo it."""
    for k in ENV:
        monkeypatch.setenv(k, "x")
        monkeypatch.delenv(k)


def test_addon_maps_account_options(tmp_path, monkeypatch):
    opts = tmp_path / "options.json"
    opts.write_text(json.dumps({
        "alfred_email": "house@example.com", "alfred_password": "pw",
        "device_refresh": "always", "mqtt_host": "broker", "log_level": "info"}))
    monkeypatch.setattr(hassio, "OPTIONS_PATH", str(opts))
    monkeypatch.setattr(hassio, "_APP_SECRETS_CANDIDATES", (str(tmp_path / "alfred_app.json"),))
    (tmp_path / "alfred_app.json").write_text("{}")
    _clean(monkeypatch)
    assert hassio.apply_addon_options() is True
    import os
    assert os.environ["ALFRED_EMAIL"] == "house@example.com"
    assert os.environ["ALFRED_PASSWORD"] == "pw"
    assert os.environ["DEVICES_REFRESH"] == "always"
    assert os.environ["ALFRED_APP_SECRETS"] == str(tmp_path / "alfred_app.json")
    assert os.environ["DEVICES_FILE"] == "/config/devices.json"


def test_blank_account_options_set_nothing(tmp_path, monkeypatch):
    opts = tmp_path / "options.json"
    opts.write_text(json.dumps({"alfred_email": "", "alfred_password": "", "mqtt_host": "b"}))
    monkeypatch.setattr(hassio, "OPTIONS_PATH", str(opts))
    monkeypatch.setattr(hassio, "_APP_SECRETS_CANDIDATES", ())
    _clean(monkeypatch)
    hassio.apply_addon_options()
    import os
    assert "ALFRED_EMAIL" not in os.environ and "ALFRED_PASSWORD" not in os.environ
