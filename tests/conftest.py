"""Shared fakes: a synthetic Alfred cloud (own keys, no real credentials)."""

import base64
import json
import sys
from pathlib import Path

import pytest
from nacl.public import Box, PrivateKey

sys.path.insert(0, str(Path(__file__).parent))

from alfred2mqtt.cloud.crypto import (blowfish_ecb_encrypt,  # noqa: E402
                                      sign_headers)

# Everything below is made up for the tests.
CRYPTO_KEY = bytes.fromhex("00112233445566778899")
EMAIL = "Tester@Example.com"
PASSWORD = "correct horse battery staple"
ACCESS = "ACCESS-TOKEN-SYNTH"
SIGN = "SIGN-TOKEN-SYNTH"
KEY_A = bytes(range(0x10, 0x1C))            # 12 B
KEY_B = bytes([0xA1, 0xA2, 0xA3, 0xA4])     # 4 B
SYSTEM_ID = bytes(range(0x30, 0x38))        # 8 B
LOCK_ID = "0123456789abcdef01234567"
DEVICE_ID = "ZD0000000001"
BRIDGE_ID = "ABCDEF0123456789"
MAC = "AA:BB:CC:DD:EE:FF"


def wrap(raw: bytes) -> str:
    """What the cloud sends: base64(Blowfish(hex + a terminator byte))."""
    return base64.b64encode(
        blowfish_ecb_encrypt(CRYPTO_KEY, raw.hex().encode() + b"\x00")).decode()


def lock_bean(lock_id=LOCK_ID, device_id=DEVICE_ID, name="Front Door", shared=False,
              mac=MAC, key_a=KEY_A, key_b=KEY_B, system_id=SYSTEM_ID):
    ext = {"name": name, "password1": wrap(key_a), "password2": wrap(key_b),
           "systemId": system_id.hex().upper()}
    if shared:
        ext["shareinfo"] = {"devalias": "Shared Door"}
    return {"_id": lock_id, "deviceid": device_id, "mac": mac, "mode": "DB1",
            "type": 2, "extend": ext}


class FakeResponse:
    def __init__(self, payload, status=200):
        self._payload, self.status_code = payload, status

    def json(self):
        if isinstance(self._payload, Exception):
            raise self._payload
        return self._payload


def ok(result=None):
    return FakeResponse({"status": "ok", "code": "0", "message": "", "result": result})


def fail(code=1001, message="nope"):
    return FakeResponse({"status": "error", "code": str(code), "message": message})


class FakeSession:
    """Plays the Alfred cloud. `calls` records (path, envelope, headers)."""

    def __init__(self, devices=None, general=None, details=None, bad_password=False):
        self.headers = {}
        self.calls = []
        self.server_sk = PrivateKey.generate()
        self.client_sk = PrivateKey.generate()
        self.bad_password = bad_password
        self.devices = devices if devices is not None else [
            {"deviceId": DEVICE_ID, "deviceType": 2, "aliasName": "Alias",
             "mac": MAC, "conType": 0},
            {"deviceId": "CAM1", "deviceType": 1, "conType": 0},
        ]
        self.general = general if general is not None else [
            {"deviceId": DEVICE_ID, "master": BRIDGE_ID}]
        self.details = details if details is not None else {DEVICE_ID: lock_bean()}
        self.opened = None
        self.fail_network = False

    def post(self, url, data=None, headers=None, timeout=None):
        import requests
        if self.fail_network:
            raise requests.ConnectionError("boom http://secret-host")
        env = json.loads(data)
        path = url.split("/api", 1)[1]
        self.calls.append((path, env, dict(headers or {}), data, url))
        if path == "/v1/app-startup":
            return ok({"appConfig": {"uacUrl": "https://uac.test/api",
                                     "lockUrl": "https://lock.test/api"}})
        if path == "/v1/challenge":
            return ok({"clientPubKey": base64.b64encode(bytes(self.client_sk.public_key)).decode(),
                       "clientSecretKey": base64.b64encode(bytes(self.client_sk)).decode(),
                       "serverPubKey": base64.b64encode(bytes(self.server_sk.public_key)).decode()})
        if path == "/v1/signin":
            d = env["data"]
            box = Box(self.server_sk, self.client_sk.public_key)
            try:
                self.opened = box.decrypt(base64.b64decode(d["password"]),
                                          base64.b64decode(d["nonce"])).decode()
            except Exception:  # noqa: BLE001
                return fail(1002, "bad box")
            if self.bad_password or self.opened != PASSWORD:
                return fail(1003, "invalid credentials")
            return ok({"accessToken": ACCESS, "refreshToken": "R", "signToken": SIGN,
                       "uid": "u1"})
        # everything else must be signed correctly
        sig = headers.get("X-UAC-Signature", "")
        ts = sig.split(";")[1] if sig.count(";") == 2 else "0"
        want = sign_headers(url, data, ACCESS, SIGN, now_ms=int(ts))
        if headers.get("Authorization") != f"Bearer {ACCESS}" or sig != want["X-UAC-Signature"]:
            return fail(401, "bad signature")
        if path == "/v2/device-list":
            return ok({"conDevices": self.devices, "devGenerals": self.general,
                       "regions": []})
        if path == "/v3/dev/detail":
            want_ids = [x["deviceid"] for x in env["data"]["devs"]]
            return ok([self.details[i] for i in want_ids if i in self.details])
        return fail(404, "unknown")


@pytest.fixture
def session():
    return FakeSession()
