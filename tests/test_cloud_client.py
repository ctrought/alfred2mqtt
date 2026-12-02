"""AlfredCloud against the synthetic cloud in conftest (no network, no real account)."""

import json

import pytest

from alfred2mqtt.cloud.client import (AlfredAuthError, AlfredCloud, AlfredCloudError,
                                      DEFAULT_LOCK, DEFAULT_UAC, LockRecord)
from conftest import (BRIDGE_ID, CRYPTO_KEY, DEVICE_ID, EMAIL, KEY_A, KEY_B, LOCK_ID,
                      MAC, PASSWORD, SYSTEM_ID, FakeResponse, FakeSession, lock_bean, ok, wrap)


def cloud(session, **kw):
    return AlfredCloud(CRYPTO_KEY, agent_token="agent-uuid", session=session, **kw)


def signed_in(session):
    c = cloud(session)
    c.startup()
    c.login(EMAIL, PASSWORD)
    return c


def test_full_flow_returns_unwrapped_keys(session):
    c = signed_in(session)
    [rec] = c.fetch_locks()
    assert rec == LockRecord(
        lock_id=LOCK_ID, device_id=DEVICE_ID, name="Front Door", mac=MAC, model="DB1",
        key=KEY_A.hex(), password2=KEY_B.hex(), system_id=SYSTEM_ID.hex(),
        bridge_id=BRIDGE_ID, shared=False)


def test_startup_moves_to_the_advertised_hosts(session):
    c = signed_in(session)
    c.fetch_locks()
    paths = {p: u for p, _, _, _, u in session.calls}
    assert paths["/v1/challenge"].startswith("https://uac.test")
    assert paths["/v2/device-list"].startswith("https://uac.test")
    assert paths["/v3/dev/detail"].startswith("https://lock.test")


def test_startup_failure_keeps_default_hosts():
    s = FakeSession()
    s.fail_network = True
    c = cloud(s)
    c.startup()                          # warns, does not raise
    assert (c.uac, c.lock) == (DEFAULT_UAC, DEFAULT_LOCK)


def test_auth_endpoints_are_unsigned_others_are_signed(session):
    signed_in(session).fetch_locks()
    for path, _env, headers, _body, _url in session.calls:
        has = "X-UAC-Signature" in headers
        assert has == (path in ("/v2/device-list", "/v3/dev/detail")), path


def test_envelope_meta_and_signin_body(session):
    signed_in(session)
    by = {p: e for p, e, *_ in session.calls}
    meta = by["/v1/signin"]["meta"]
    assert meta["x-agent-token"] == "agent-uuid" and meta["appVendorCode"] == "ALF"
    assert meta["devtype"] == "Android" and "account" not in meta   # not known before login
    d = by["/v1/signin"]["data"]
    assert d["username"] == EMAIL.lower()                       # normalised
    assert (d["grantType"], d["scope"], d["osName"]) == ("password", "all", "android")
    assert by["/v1/challenge"]["data"]["action"] == "signin"
    assert session.opened == PASSWORD                            # the box opens to the password


def test_account_in_meta_after_login(session):
    c = signed_in(session)
    c.device_list()
    assert session.calls[-1][1]["meta"]["account"] == EMAIL.lower()


def test_signature_covers_the_exact_bytes_sent(session):
    c = signed_in(session)
    c.device_list()
    path, env, headers, body, url = session.calls[-1]
    assert json.loads(body) == env           # we signed what we sent (FakeSession verified it)


def test_bad_password_is_an_auth_error():
    s = FakeSession()
    c = cloud(s)
    with pytest.raises(AlfredAuthError) as e:
        c.login(EMAIL, "wrong")
    assert e.value.code == 1003 and "wrong" not in str(e.value)


def test_network_error_is_cloud_error_not_auth_and_hides_details():
    s = FakeSession()
    s.fail_network = True
    with pytest.raises(AlfredCloudError) as e:
        cloud(s).login(EMAIL, PASSWORD)
    assert not isinstance(e.value, AlfredAuthError)
    assert "secret-host" not in str(e.value)


def test_signed_call_before_login_is_refused(session):
    with pytest.raises(AlfredCloudError):
        cloud(session).device_list()


def test_server_rejecting_signature_surfaces_as_cloud_error(session):
    c = signed_in(session)
    c._sign = "WRONG"
    with pytest.raises(AlfredCloudError) as e:
        c.device_list()
    assert e.value.code == 401


def test_non_locks_are_skipped_and_shared_lock_uses_share_flag_and_alias():
    s = FakeSession(
        devices=[{"deviceId": "SH1", "deviceType": 2, "conType": 1, "aliasName": "x"}],
        general=[], details={"SH1": lock_bean(device_id="SH1", shared=True)})
    c = signed_in(s)
    [rec] = c.fetch_locks()
    assert rec.shared and rec.name == "Shared Door" and rec.bridge_id == ""
    assert [x["isshare"] for x in s.calls[-1][1]["data"]["devs"]] == [1]


def test_lock_with_bad_key_is_skipped_others_kept():
    bad = lock_bean(device_id="BAD", lock_id="f" * 24)
    bad["extend"]["password1"] = "garbage!!"
    s = FakeSession(
        devices=[{"deviceId": "BAD", "deviceType": 2, "conType": 0},
                 {"deviceId": DEVICE_ID, "deviceType": 2, "conType": 0}],
        details={"BAD": bad, DEVICE_ID: lock_bean()})
    recs = signed_in(s).fetch_locks()
    assert [r.device_id for r in recs] == [DEVICE_ID]


def test_missing_details_skips_lock():
    s = FakeSession(details={})
    assert signed_in(s).fetch_locks() == []


def test_detail_reply_as_object_with_list_is_accepted():
    s = FakeSession()
    orig = s.post

    def post(url, data=None, headers=None, timeout=None):
        r = orig(url, data, headers, timeout)
        if url.endswith("/v3/dev/detail"):
            return ok({"list": r.json()["result"]})
        return r
    s.post = post
    assert len(signed_in(s).fetch_locks()) == 1


def test_non_json_reply_is_cloud_error():
    s = FakeSession()
    s.post = lambda *a, **k: FakeResponse(ValueError("x"), 502)
    with pytest.raises(AlfredCloudError):
        cloud(s)._post("https://h/api", "/p")


def test_share_info_is_parsed_but_not_saved():
    from alfred2mqtt.cloud.client import ShareInfo
    bean = lock_bean(device_id="SH1", shared=True)
    bean["extend"]["shareinfo"].update({"level": 2, "enable": 1, "state": 2, "type": 0})
    s = FakeSession(devices=[{"deviceId": "SH1", "deviceType": 2, "conType": 1}],
                    general=[], details={"SH1": bean})
    [rec] = signed_in(s).fetch_locks()
    assert rec.share == ShareInfo(level="admin", enabled=True, state="received",
                                  schedule="always")
    assert not rec.share.restricted
    assert "share" not in rec.to_entry()


@pytest.mark.parametrize("info, expect", [
    ({}, ("", None, "", "")),
    ({"level": 1, "enable": 0, "state": 1, "type": 3, "start": "0", "end": "86400"},
     ("family", False, "expired", "from 1970-01-01 00:00 UTC to 1970-01-02 00:00 UTC")),
    ({"level": 7, "state": 9}, ("level 7", None, "state 9", "")),
])
def test_share_info_from_json(info, expect):
    from alfred2mqtt.cloud.client import ShareInfo
    si = ShareInfo.from_json(info)
    assert (si.level, si.enabled, si.state, si.schedule) == expect
    assert si.restricted == (expect[1] is False or expect[2] not in ("", "received")
                             or expect[3] not in ("", "always"))


def test_owned_lock_has_no_share_info(session):
    [rec] = signed_in(session).fetch_locks()
    assert rec.share is None


def _shared_session(**info):
    bean = lock_bean(device_id="SH1", shared=True)
    bean["extend"]["shareinfo"].update(info)
    return FakeSession(devices=[{"deviceId": "SH1", "deviceType": 2, "conType": 1}],
                       general=[], details={"SH1": bean})


def test_share_is_logged_as_full_control(caplog):
    caplog.set_level("INFO", logger="alfred2mqtt.cloud")
    signed_in(_shared_session(level=0, enable=1, state=2, type=0)).fetch_locks()
    infos = [r for r in caplog.records if r.levelname == "INFO" and "shared" in r.message]
    assert infos and "level=guest" in infos[0].message and "full control" in infos[0].message
    assert not [r for r in caplog.records if r.levelname == "WARNING"]


@pytest.mark.parametrize("info", [
    {"level": 0, "enable": 0, "state": 2, "type": 0},          # disabled
    {"level": 0, "enable": 1, "state": 1, "type": 0},          # expired
    {"level": 0, "enable": 1, "state": 3, "type": 0},          # deleted
    {"level": 0, "enable": 1, "state": 2, "type": 2, "week": [1] * 7,
     "start": "09:00", "end": "17:00"},                         # scheduled
])
def test_restricted_share_warns_that_the_lock_cannot_enforce_it(caplog, info):
    caplog.set_level("INFO", logger="alfred2mqtt.cloud")
    [rec] = signed_in(_shared_session(**info)).fetch_locks()
    assert rec.key == KEY_A.hex()                               # still fetched and kept
    warns = [r.message for r in caplog.records if r.levelname == "WARNING"]
    assert len(warns) == 1 and "can't enforce" in warns[0]
    assert KEY_A.hex() not in caplog.text and KEY_B.hex() not in caplog.text


def test_owned_lock_logs_nothing_about_shares(session, caplog):
    caplog.set_level("INFO", logger="alfred2mqtt.cloud")
    signed_in(session).fetch_locks()
    assert "shared" not in caplog.text
