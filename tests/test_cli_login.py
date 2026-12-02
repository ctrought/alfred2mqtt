"""`alfred2mqtt login` against the synthetic cloud: writes / checks devices.json."""

import json

import pytest

from alfred2mqtt import __main__ as cli
from alfred2mqtt.cloud import client as client_mod
from conftest import (CRYPTO_KEY, EMAIL, KEY_A, KEY_B, LOCK_ID, PASSWORD, SYSTEM_ID,
                      FakeSession)


@pytest.fixture
def env(tmp_path, monkeypatch):
    secrets = tmp_path / "alfred_app.json"
    secrets.write_text(json.dumps({"crypto_key": CRYPTO_KEY.hex()}))
    monkeypatch.setenv("ALFRED_APP_SECRETS", str(secrets))
    monkeypatch.setenv("ALFRED_PASSWORD", PASSWORD)
    real = client_mod.AlfredCloud.__init__

    def init(self, crypto_key, agent_token=None, sdc_url=client_mod.DEFAULT_SDC_URL,
             session=None):
        real(self, crypto_key, agent_token, sdc_url, session=FakeSession())
    monkeypatch.setattr(client_mod.AlfredCloud, "__init__", init)
    return tmp_path


def test_login_writes_devices(env, capsys):
    out = env / "devices.json"
    cli.main(["login", "--config", "", "--email", EMAIL, "--out", str(out)])
    [d] = json.loads(out.read_text())
    assert (d["key"], d["password2"], d["system_id"]) == (KEY_A.hex(), KEY_B.hex(), SYSTEM_ID.hex())
    printed = capsys.readouterr().out
    assert KEY_A.hex() not in printed and PASSWORD not in printed and "keyA=12B" in printed


def test_login_check_compares_without_writing_or_printing_keys(env, capsys):
    out = env / "devices.json"
    out.write_text(json.dumps([{"lock_id": LOCK_ID, "key": KEY_A.hex(), "password2": "00000000",
                                "system_id": SYSTEM_ID.hex(), "mac": "aa:bb:cc:dd:ee:ff",
                                "model": "DB1"}]))
    before = out.read_text()
    cli.main(["login", "--config", "", "--email", EMAIL, "--out", str(out), "--check"])
    printed = capsys.readouterr().out
    assert "key=SAME" in printed and "password2=DIFF" in printed and "mac=SAME" in printed
    assert out.read_text() == before
    assert KEY_A.hex() not in printed and KEY_B.hex() not in printed
