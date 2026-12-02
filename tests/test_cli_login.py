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
        real(self, crypto_key, agent_token, sdc_url, session=SESSION["make"]())
    monkeypatch.setattr(client_mod.AlfredCloud, "__init__", init)
    monkeypatch.setitem(SESSION, "make", FakeSession)
    return tmp_path


SESSION = {"make": FakeSession}     # what the patched AlfredCloud talks to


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


def test_login_check_prompts_for_another_accounts_password(env, monkeypatch, capsys):
    """ALFRED_PASSWORD belongs to ALFRED_EMAIL (both set inside the container):
    checking a different account must prompt, not reuse it."""
    monkeypatch.setenv("ALFRED_EMAIL", "owner@example.com")
    monkeypatch.setenv("ALFRED_PASSWORD", "owners-password")
    asked = []

    def fake_getpass(prompt):
        asked.append(prompt)
        return PASSWORD
    monkeypatch.setattr("getpass.getpass", fake_getpass)
    out = env / "devices.json"
    out.write_text(json.dumps([{"lock_id": LOCK_ID, "key": KEY_A.hex(),
                                "password2": KEY_B.hex(), "system_id": SYSTEM_ID.hex()}]))
    cli.main(["login", "--config", "", "--email", EMAIL, "--out", str(out), "--check"])
    assert len(asked) == 1 and EMAIL not in asked[0]          # masked in the prompt
    assert "key=SAME" in capsys.readouterr().out


def test_login_check_writes_no_agent_file(env, capsys):
    out = env / "devices.json"
    out.write_text("[]")
    cli.main(["login", "--config", "", "--email", EMAIL, "--out", str(out), "--check"])
    assert not (env / "alfred_agent.json").exists()
    assert out.read_text() == "[]"
    assert "not in" in capsys.readouterr().out


def test_login_check_prints_share_role_and_matches_by_mac(env, monkeypatch, capsys):
    from conftest import MAC, lock_bean
    bean = lock_bean(device_id="SH1", lock_id="e" * 24, shared=True)
    bean["extend"]["shareinfo"].update(
        {"level": 0, "enable": 0, "state": 2, "type": 2,
         "week": [0, 1, 1, 1, 1, 1, 0], "start": "09:00", "end": "17:00"})
    monkeypatch.setitem(SESSION, "make", lambda: FakeSession(
        devices=[{"deviceId": "SH1", "deviceType": 2, "conType": 1}],
        general=[], details={"SH1": bean}))
    out = env / "devices.json"
    out.write_text(json.dumps([{"lock_id": LOCK_ID, "mac": MAC, "key": KEY_A.hex(),
                                "password2": KEY_B.hex(), "system_id": SYSTEM_ID.hex(),
                                "model": "DB1"}]))
    cli.main(["login", "--config", "", "--email", EMAIL, "--out", str(out), "--check"])
    printed = capsys.readouterr().out
    assert "shared to this account" in printed
    assert "level=guest enabled=no state=received schedule=weekly days=0111110 09:00-17:00" \
        in printed
    assert "key=SAME  password2=SAME  system_id=SAME" in printed
    assert KEY_A.hex() not in printed
