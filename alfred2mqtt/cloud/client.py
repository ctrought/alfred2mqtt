"""Alfred cloud client: sign in and read each lock's BLE keys.

Used once at setup (see cloud/bootstrap.py); all control after that is local.
Protocol recovered from the Alfred Home app v1.9.25082001:

  1. POST {sdc}/v1/app-startup           -> service hosts (unsigned)
  2. POST {uac}/v1/challenge             -> per-login NaCl keys (unsigned)
  3. POST {uac}/v1/signin                -> access/refresh/sign tokens (unsigned)
  4. POST {uac}/v2/device-list           -> the account's devices      (signed)
  5. POST {lock}/v3/dev/detail           -> per-lock `extend` block    (signed)

Every body is {"meta": {...}, "data": ...}; every reply is
{"status": "ok", "code", "message", "result"}. Secrets are never logged.
"""

from __future__ import annotations

import json
import logging
import time
import uuid
from dataclasses import dataclass, field
from typing import Any

import requests

from .crypto import (hex_id, normalise_username, seal_password, sign_headers,
                     unwrap_secret)

log = logging.getLogger("alfred2mqtt.cloud")

DEFAULT_SDC_URL = "https://sdc-us.alfred-iot.com/api"
# SdcConfig.java defaults, used if /v1/app-startup does not name a host.
DEFAULT_UAC = "https://uac.alfred-iot.com/api"
DEFAULT_LOCK = "https://lock.alfred-iot.com/api"

APP_VERSION = "1.9.25082001"
APP_VENDOR = "ALF"
USER_AGENT = "alfred2mqtt"

DEVICE_TYPE_DOOR_LOCK = 2     # DeviceType.DOOR_LOCK (the DB1 Bluetooth lock)
CON_TYPE_GUEST = 1            # DeviceAssocType.GUEST (a lock shared to this account)

TIMEOUT = 20


class AlfredCloudError(Exception):
    """The cloud (or the network) refused or garbled a request."""

    def __init__(self, message: str, code: int | None = None) -> None:
        super().__init__(message)
        self.code = code


class AlfredAuthError(AlfredCloudError):
    """Sign-in was rejected (bad credentials, locked account, ...). Don't retry."""


# SharedKey.Level / SharedKey.State / Schedule.type in the app (model/SharedKey.java,
# model/Schedule.java). These live only in the cloud: the lock never sees them.
SHARE_LEVELS = ("guest", "family", "admin")
SHARE_STATES = ("waiting", "expired", "received", "deleted")


@dataclass
class ShareInfo:
    """What the cloud says about a lock shared to this account (`extend.shareinfo`)."""

    level: str = ""          # guest / family / admin ("" if absent, "level N" if unknown)
    enabled: bool | None = None
    state: str = ""          # waiting / expired / received / deleted
    schedule: str = ""       # always / weekly ... / from ... to ...

    @classmethod
    def from_json(cls, info: Any) -> "ShareInfo":
        if not isinstance(info, dict):
            return cls()
        return cls(level=_enum_name(info.get("level"), SHARE_LEVELS, "level"),
                   enabled=None if info.get("enable") is None else _int(info.get("enable")) == 1,
                   state=_enum_name(info.get("state"), SHARE_STATES, "state"),
                   schedule=_schedule(info))

    @property
    def restricted(self) -> bool:
        """Disabled, not active, or limited to a schedule (all enforced by the app only)."""
        return (self.enabled is False or self.state not in ("", "received")
                or self.schedule not in ("", "always"))

    def describe(self) -> str:
        enabled = {True: "yes", False: "no", None: "?"}[self.enabled]
        return (f"level={self.level or '?'} enabled={enabled} state={self.state or '?'} "
                f"schedule={self.schedule or '?'}")


@dataclass
class LockRecord:
    lock_id: str
    device_id: str = ""
    name: str = ""
    mac: str = ""
    model: str = ""
    key: str = ""            # password1, 12 B as hex
    password2: str = ""      # 4 B as hex
    system_id: str = ""      # 8 B as hex
    bridge_id: str = ""
    shared: bool = False
    share: ShareInfo | None = field(default=None, compare=False)

    def to_entry(self) -> dict:
        return {"lock_id": self.lock_id, "name": self.name, "mac": self.mac,
                "model": self.model, "key": self.key, "password2": self.password2,
                "system_id": self.system_id, "bridge_id": self.bridge_id,
                "device_id": self.device_id}


class AlfredCloud:
    def __init__(self, crypto_key: bytes, agent_token: str | None = None,
                 sdc_url: str = DEFAULT_SDC_URL,
                 session: requests.Session | None = None) -> None:
        self.crypto_key = crypto_key
        self.agent_token = agent_token or str(uuid.uuid4())
        self.sdc_url = sdc_url.rstrip("/")
        self.session = session or requests.Session()
        self.session.headers["User-Agent"] = USER_AGENT
        self.uac = DEFAULT_UAC
        self.lock = DEFAULT_LOCK
        self._account: str | None = None
        self._access: str | None = None
        self._sign: str | None = None

    # -- transport ----------------------------------------------------------

    def _meta(self) -> dict:
        meta: dict[str, Any] = {
            "devtype": "Android", "version": APP_VERSION, "locale": "en_US",
            "localtz": int(-time.timezone * 1000 / 100000),
            "appVendorCode": APP_VENDOR, "x-agent-token": self.agent_token,
        }
        if self._account:
            meta["account"] = self._account
        return meta

    def _post(self, base: str, path: str, data: Any = None, *,
              signed: bool = False, auth: bool = False) -> Any:
        """POST and return `result`; raises AlfredCloudError (AlfredAuthError if auth)."""
        url = base + path
        envelope: dict[str, Any] = {"meta": self._meta()}
        if data is not None:
            envelope["data"] = data
        body = json.dumps(envelope, separators=(",", ":")).encode()
        headers = {"Content-Type": "application/json; charset=utf-8"}
        if signed:
            if not (self._access and self._sign):
                raise AlfredCloudError("not signed in")
            headers.update(sign_headers(url, body, self._access, self._sign))
        err = AlfredAuthError if auth else AlfredCloudError
        try:
            r = self.session.post(url, data=body, headers=headers, timeout=TIMEOUT)
        except requests.RequestException as e:
            # Don't echo str(e): it can carry the URL; the type is enough.
            raise AlfredCloudError(f"{path}: network error ({type(e).__name__})") from None
        try:
            payload = r.json()
        except ValueError:
            raise err(f"{path}: HTTP {r.status_code}, not JSON") from None
        if not isinstance(payload, dict) or str(payload.get("status", "")).lower() != "ok":
            code = _int(payload.get("code")) if isinstance(payload, dict) else None
            msg = str(payload.get("message", "")) if isinstance(payload, dict) else ""
            raise err(f"{path}: {msg or 'rejected'} (code {code}, HTTP {r.status_code})", code)
        return payload.get("result")

    # -- steps --------------------------------------------------------------

    def startup(self) -> None:
        """Ask the SDC for the service hosts; keep the defaults if it won't say."""
        try:
            res = self._post(self.sdc_url, "/v1/app-startup")
            cfg = (res or {}).get("appConfig") or {}
        except AlfredCloudError as e:
            log.warning("could not read service hosts (%s); using defaults", e)
            return
        self.uac = (cfg.get("uacUrl") or self.uac).rstrip("/")
        self.lock = (cfg.get("lockUrl") or self.lock).rstrip("/")
        log.debug("service hosts: uac=%s lock=%s", _host(self.uac), _host(self.lock))

    def login(self, email: str, password: str) -> None:
        username = normalise_username(email)
        ident = {"agentName": USER_AGENT, "agentToken": self.agent_token}
        ch = self._post(self.uac, "/v1/challenge",
                        {"username": username, "action": "signin", **ident}, auth=True)
        try:
            pw, nonce = seal_password(password, ch["clientSecretKey"], ch["serverPubKey"])
        except Exception as e:  # noqa: BLE001
            raise AlfredAuthError(f"challenge reply unusable ({type(e).__name__})") from None
        res = self._post(self.uac, "/v1/signin", {
            "username": username, "password": pw, "nonce": nonce, **ident,
            "osName": "android", "grantType": "password", "scope": "all"}, auth=True)
        try:
            self._access, self._sign = res["accessToken"], res["signToken"]
        except (KeyError, TypeError):
            raise AlfredAuthError("sign-in reply carried no tokens") from None
        self._account = username
        log.info("signed in to the Alfred cloud")

    def device_list(self) -> dict:
        res = self._post(self.uac, "/v2/device-list", signed=True)
        if not isinstance(res, dict):
            raise AlfredCloudError("/v2/device-list: unexpected reply")
        return res

    def lock_details(self, device_id: str, shared: bool) -> dict | None:
        res = self._post(self.lock, "/v3/dev/detail",
                         {"devs": [{"deviceid": device_id, "isshare": 1 if shared else 0}]},
                         signed=True)
        for bean in _as_list(res):
            if isinstance(bean, dict) and bean.get("deviceid") == device_id:
                return bean
        return None

    def fetch_locks(self) -> list[LockRecord]:
        """Everything: list the account's door locks and unwrap their keys."""
        listing = self.device_list()
        masters = {g.get("deviceId"): g.get("master")
                   for g in (listing.get("devGenerals") or []) if isinstance(g, dict)}
        out: list[LockRecord] = []
        for dev in listing.get("conDevices") or []:
            if not isinstance(dev, dict) or dev.get("deviceType") != DEVICE_TYPE_DOOR_LOCK:
                continue
            did = dev.get("deviceId") or ""
            shared = dev.get("conType") == CON_TYPE_GUEST
            try:
                bean = self.lock_details(did, shared)
                if bean is None:
                    log.warning("no details returned for lock %s", did[:4] + "…")
                    continue
                rec = _record(dev, bean, masters.get(did) or "", shared, self.crypto_key)
                out.append(rec)
                _log_share(rec)
            except ValueError as e:
                log.warning("lock %s skipped: %s", did[:4] + "…", e)
        return out


def _record(dev: dict, bean: dict, master: str, shared: bool, crypto_key: bytes) -> LockRecord:
    ext = bean.get("extend") or {}
    if not bean.get("_id"):
        raise ValueError("lock details carry no id")
    name = ext.get("name") or dev.get("aliasName") or ""
    if shared:
        name = (ext.get("shareinfo") or {}).get("devalias") or name
    return LockRecord(
        lock_id=str(bean.get("_id") or ""),
        device_id=str(dev.get("deviceId") or bean.get("deviceid") or ""),
        name=name,
        mac=str(bean.get("mac") or dev.get("mac") or ""),
        model=str(bean.get("mode") or ""),
        key=unwrap_secret(ext.get("password1"), crypto_key, 12).hex(),
        password2=unwrap_secret(ext.get("password2"), crypto_key, 4).hex(),
        system_id=hex_id(ext.get("systemId"), 8),
        bridge_id=master, shared=shared,
        share=ShareInfo.from_json(ext.get("shareinfo")) if shared else None)


def _log_share(rec: LockRecord) -> None:
    """Say plainly what a share means for the bridge: the lock checks only its
    lock-wide keys, so the share's role, schedule and on/off switch (enforced by
    the Alfred app alone) don't limit alfred2mqtt."""
    if rec.share is None:
        return
    lid = rec.lock_id[:4] + "…"
    log.info("lock %s is shared to this account (%s); every share gets the lock's "
             "full keys, so alfred2mqtt has full control whatever the role",
             lid, rec.share.describe())
    if rec.share.restricted:
        log.warning("lock %s: the Alfred app restricts this share (%s), but the lock "
                    "can't enforce that; alfred2mqtt keeps full control. See README: "
                    "Security", lid, rec.share.describe())


def _enum_name(v: Any, names: tuple[str, ...], what: str) -> str:
    i = _int(v)
    if i is None:
        return ""
    return names[i] if 0 <= i < len(names) else f"{what} {i}"


def _schedule(info: dict) -> str:
    """Schedule.getScheduleString(): type 2 = weekly time window, 3 = a period in
    unix seconds, anything else = always."""
    kind = _int(info.get("type"))
    start, end = str(info.get("start") or ""), str(info.get("end") or "")
    if kind == 2:
        days = info.get("week") if isinstance(info.get("week"), list) else []
        mask = "".join("1" if _int(d) == 1 else "0" for d in days)   # app's 7-day order
        return f"weekly days={mask or '?'} {start}-{end}"
    if kind == 3:
        try:
            fmt = "%Y-%m-%d %H:%M UTC"
            return (f"from {time.strftime(fmt, time.gmtime(int(start)))} "
                    f"to {time.strftime(fmt, time.gmtime(int(end)))}")
        except (TypeError, ValueError, OverflowError, OSError):
            return f"period {start}-{end}"
    return "always" if kind is not None else ""


def _as_list(res: Any) -> list:
    if isinstance(res, list):
        return res
    if isinstance(res, dict):
        for v in res.values():
            if isinstance(v, list):
                return v
    return []


def _int(v: Any) -> int | None:
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


def _host(url: str) -> str:
    return url.split("//", 1)[-1].split("/", 1)[0]
