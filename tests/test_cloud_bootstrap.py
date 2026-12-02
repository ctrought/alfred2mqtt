"""Startup policy, devices.json merge/caching, and that no secret is ever logged."""

import json
import logging
import os
import stat

import pytest

from alfred2mqtt.cloud import bootstrap as bs
from alfred2mqtt.cloud.client import (AlfredAuthError, AlfredCloud, AlfredCloudError,
                                      LockRecord)
from alfred2mqtt.config import AlfredConfig
from conftest import (ACCESS, CRYPTO_KEY, DEVICE_ID, EMAIL, KEY_A, KEY_B, LOCK_ID,
                      PASSWORD, SIGN, SYSTEM_ID, FakeSession)


def rec(**kw):
    base = dict(lock_id=LOCK_ID, device_id=DEVICE_ID, name="Front Door",
                mac="AA:BB:CC:DD:EE:FF", model="DB1", key=KEY_A.hex(),
                password2=KEY_B.hex(), system_id=SYSTEM_ID.hex(), bridge_id="B1")
    base.update(kw)
    return LockRecord(**base)


@pytest.fixture
def acct(tmp_path):
    secrets = tmp_path / "alfred_app.json"
    secrets.write_text(json.dumps({"crypto_key": CRYPTO_KEY.hex()}))
    return AlfredConfig(email=EMAIL, password=PASSWORD,
                        devices_file=str(tmp_path / "devices.json"),
                        app_secrets=str(secrets))


def fake_cloud(acct, session=None):
    return AlfredCloud(CRYPTO_KEY, "agent", session=session or FakeSession())


# -- policy ----------------------------------------------------------------

@pytest.mark.parametrize("refresh,cache,expect", [
    ("if_missing", False, True), ("if_missing", True, False),
    ("always", False, True), ("always", True, True),
    ("never", False, False), ("never", True, False)])
def test_want_login_matrix(refresh, cache, expect):
    assert bs.want_login(refresh, cache) is expect


def test_unknown_refresh_mode_falls_back(caplog):
    assert bs.refresh_mode("sometimes") == "if_missing"
    assert bs.refresh_mode(None) == "if_missing"
    assert bs.refresh_mode(" ALWAYS ") == "always"


def _spy(monkeypatch, result=None, exc=None):
    calls = []

    def fake(cfg, cloud=None):
        calls.append(1)
        if exc:
            raise exc
        return result or []
    monkeypatch.setattr(bs, "login_and_cache", fake)
    return calls


def test_bootstrap_logs_in_when_no_cache(acct, monkeypatch):
    calls = _spy(monkeypatch)
    p = bs.bootstrap(acct)
    assert calls and p.tried and p.error is None


def test_bootstrap_skips_with_cache_when_if_missing(acct, monkeypatch):
    open(acct.devices_file, "w").write(json.dumps([{"lock_id": "x"}]))
    calls = _spy(monkeypatch)
    assert not bs.bootstrap(acct).tried and not calls


def test_bootstrap_always_refreshes_even_with_cache(acct, monkeypatch):
    open(acct.devices_file, "w").write(json.dumps([{"lock_id": "x"}]))
    acct.refresh = "always"
    calls = _spy(monkeypatch)
    assert bs.bootstrap(acct).tried and calls


def test_bootstrap_never_does_not_login(acct, monkeypatch):
    acct.refresh = "never"
    calls = _spy(monkeypatch)
    assert not bs.bootstrap(acct).tried and not calls


def test_bootstrap_without_credentials_or_constants_does_not_login(acct, monkeypatch, caplog):
    calls = _spy(monkeypatch)
    acct.password = None
    assert not bs.bootstrap(acct).tried
    acct.password = PASSWORD
    acct.app_secrets = "/nonexistent/alfred_app.json"
    with caplog.at_level(logging.WARNING):
        assert not bs.bootstrap(acct).tried
    assert not calls and "app constants file" in caplog.text


def test_bootstrap_failure_with_cache_keeps_cache_and_does_not_raise(acct, monkeypatch):
    open(acct.devices_file, "w").write(json.dumps([{"lock_id": "x"}]))
    acct.refresh = "always"
    _spy(monkeypatch, exc=AlfredCloudError("down"))
    p = bs.bootstrap(acct)
    assert p.error is not None and p.should_retry
    assert json.load(open(acct.devices_file)) == [{"lock_id": "x"}]


def test_auth_failure_is_not_worth_retrying(acct, monkeypatch):
    _spy(monkeypatch, exc=AlfredAuthError("rejected"))
    assert not bs.bootstrap(acct).should_retry


# -- the real fetch + cache ------------------------------------------------

def test_login_and_cache_writes_private_file(acct):
    bs.login_and_cache(acct, cloud=fake_cloud(acct))
    p = acct.devices_file
    [d] = json.load(open(p))
    assert d["lock_id"] == LOCK_ID and d["key"] == KEY_A.hex() and d["password2"] == KEY_B.hex()
    assert stat.S_IMODE(os.stat(p).st_mode) == 0o600
    assert not [f for f in os.listdir(os.path.dirname(p)) if f.endswith(".tmp")]


def test_login_and_cache_needs_the_constants(acct):
    acct.app_secrets = "/nope.json"
    with pytest.raises(AlfredCloudError):
        bs.login_and_cache(acct, cloud=fake_cloud(acct))


def test_empty_account_never_wipes_the_cache(acct):
    open(acct.devices_file, "w").write(json.dumps([{"lock_id": "keep", "key": "aa"}]))
    s = FakeSession(devices=[])
    assert bs.login_and_cache(acct, cloud=fake_cloud(acct, s)) == []
    assert json.load(open(acct.devices_file)) == [{"lock_id": "keep", "key": "aa"}]


def test_empty_account_without_cache_is_an_error(acct):
    with pytest.raises(AlfredCloudError):
        bs.login_and_cache(acct, cloud=fake_cloud(acct, FakeSession(devices=[])))


def test_unchanged_result_does_not_rewrite(acct):
    bs.login_and_cache(acct, cloud=fake_cloud(acct))
    m1 = os.stat(acct.devices_file).st_mtime_ns
    bs.login_and_cache(acct, cloud=fake_cloud(acct))
    assert os.stat(acct.devices_file).st_mtime_ns == m1


# -- merge -----------------------------------------------------------------

def test_merge_keeps_user_fields_and_updates_cloud_fields():
    existing = [{"lock_id": LOCK_ID, "name": "My name", "unlock_code": "1234",
                 "key": "00" * 12, "mac": "old"}]
    [m] = bs.merge_devices(existing, [rec()])
    assert m["unlock_code"] == "1234" and m["name"] == "My name"
    assert m["key"] == KEY_A.hex() and m["mac"] == "AA:BB:CC:DD:EE:FF"
    assert existing[0]["mac"] == "old"            # input not mutated


def test_merge_adds_new_and_keeps_vanished_locks(caplog):
    existing = [{"lock_id": "gone", "key": "aa"}]
    with caplog.at_level(logging.WARNING):
        out = bs.merge_devices(existing, [rec()])
    assert [d["lock_id"] for d in out] == ["gone", LOCK_ID]
    assert "no longer in the account" in caplog.text


def test_merge_warns_when_key_changes_without_logging_it(caplog):
    with caplog.at_level(logging.WARNING):
        bs.merge_devices([{"lock_id": LOCK_ID, "key": "11" * 12}], [rec()])
    assert "differs" in caplog.text
    assert "11" * 12 not in caplog.text and KEY_A.hex() not in caplog.text


def test_agent_token_is_stable_and_private(tmp_path):
    f = str(tmp_path / "devices.json")
    a = bs.agent_token(f)
    assert bs.agent_token(f) == a
    assert stat.S_IMODE(os.stat(tmp_path / "alfred_agent.json").st_mode) == 0o600


def test_save_failure_is_an_error_not_a_silent_loss(acct, tmp_path):
    acct.devices_file = str(tmp_path / "missing_dir" / "devices.json")
    with pytest.raises(OSError):
        bs.login_and_cache(acct, cloud=fake_cloud(acct))


# -- secrets hygiene ---------------------------------------------------------

def test_no_secret_reaches_the_logs(acct, caplog, capsys):
    s = FakeSession()
    with caplog.at_level(logging.DEBUG):
        bs.login_and_cache(acct, cloud=fake_cloud(acct, s))
        # also a failing flow
        with pytest.raises(AlfredAuthError):
            fake_cloud(acct, FakeSession(bad_password=True)).login(EMAIL, PASSWORD)
    out = caplog.text + capsys.readouterr().out
    for secret in (PASSWORD, ACCESS, SIGN, KEY_A.hex(), KEY_B.hex(), SYSTEM_ID.hex(),
                   KEY_A.hex().upper(), CRYPTO_KEY.hex(), EMAIL, EMAIL.lower()):
        assert secret not in out, "leaked a secret into the logs"
    assert "T***@Example.com" in out        # the masked form is what gets logged
