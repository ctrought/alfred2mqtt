"""Startup glue: decide whether to sign in, fetch the keys, cache devices.json.

Mirrors enbrighten2mqtt's bootstrap_devices. Nothing here logs a password,
token, or key; only names, ids' first characters, counts and lengths.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import uuid
from pathlib import Path

from .client import AlfredAuthError, AlfredCloud, AlfredCloudError, LockRecord
from .crypto import mask_email

log = logging.getLogger("alfred2mqtt.cloud")

REFRESH_MODES = ("if_missing", "always", "never")
# Cloud-owned fields; anything else in an existing entry (unlock_code, a name
# the user edited) is preserved.
CLOUD_FIELDS = ("key", "password2", "system_id", "mac", "model", "device_id", "bridge_id")

APP_SECRETS_CANDIDATES = ("/config/alfred_app.json", "/app/secrets/alfred_app.json")


# -- policy ------------------------------------------------------------------

def refresh_mode(value: str | None) -> str:
    v = (value or "if_missing").strip().lower()
    if v not in REFRESH_MODES:
        log.warning("unknown refresh mode %r; using if_missing", value)
        return "if_missing"
    return v


def want_login(refresh: str, have_cache: bool) -> bool:
    return refresh == "always" or (not have_cache and refresh != "never")


# -- app constants + agent identity -----------------------------------------

def load_crypto_key(path: str) -> bytes | None:
    """The app-wide Blowfish key (secrets/alfred_app.json), or None if absent."""
    for p in (path, *APP_SECRETS_CANDIDATES):
        if p and Path(p).is_file():
            try:
                return bytes.fromhex(json.loads(Path(p).read_text())["crypto_key"])
            except (OSError, ValueError, KeyError) as e:
                log.warning("could not read app constants %s: %s", p, type(e).__name__)
                return None
    return None


def agent_token(devices_file: str, persist: bool = True) -> str:
    """A stable per-install UUID, like the app's DEVICE_ID, so every sign-in
    comes from the same 'device'. With persist=False a missing one is not saved."""
    p = Path(devices_file).with_name("alfred_agent.json")
    try:
        tok = json.loads(p.read_text()).get("agent_token")
        if tok:
            return str(tok)
    except (OSError, ValueError, AttributeError):
        pass
    tok = str(uuid.uuid4())
    if not persist:
        return tok
    try:
        _write_private(p, json.dumps({"agent_token": tok}))
    except OSError as e:
        log.debug("could not persist agent id: %s", e)
    return tok


# -- devices.json ------------------------------------------------------------

def read_devices(path: str) -> list[dict]:
    try:
        data = json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return []
    return [d for d in data if isinstance(d, dict) and d.get("lock_id")] \
        if isinstance(data, list) else []


def merge_devices(existing: list[dict], fetched: list[LockRecord]) -> list[dict]:
    """Update cached entries from the cloud, keeping user fields.

    Locks the cloud no longer returns (e.g. a deleted share) are kept with a
    warning: their keys still work, because the lock knows nothing about cloud
    shares. Only re-pairing the lock changes them. Never drops anything.
    """
    out = [dict(d) for d in existing]
    index = {d["lock_id"]: d for d in out}
    for r in fetched:
        entry = r.to_entry()
        cur = index.get(r.lock_id)
        if cur is None:
            out.append(entry)
            index[r.lock_id] = entry
            continue
        for f in ("key", "password2", "system_id"):
            if cur.get(f) and cur[f] != entry[f]:
                log.warning("lock %s: the cloud's %s differs from the cached one; "
                            "updating", r.lock_id[:4] + "…", f)
        for f in CLOUD_FIELDS:
            if entry.get(f):
                cur[f] = entry[f]
        if not cur.get("name"):
            cur["name"] = entry["name"]
    seen = {r.lock_id for r in fetched}
    for d in existing:
        if d["lock_id"] not in seen:
            log.warning("lock %s is no longer in the account; keeping its cached keys "
                        "(removing a share doesn't change them: they open the lock "
                        "until it is re-paired)", d["lock_id"][:4] + "…")
    return out


def _write_private(path: Path, text: str) -> None:
    """Write `text` atomically with mode 600 (no window where it is world-readable)."""
    tmp = path.with_name(path.name + f".{os.getpid()}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    try:
        path.chmod(0o600)
    except OSError:
        pass


def save_devices(entries: list[dict], path: str) -> bool:
    """Write devices.json if it changed. Returns True when the file was written."""
    p = Path(path)
    text = json.dumps(entries, indent=2)
    try:
        if p.read_text() == text:
            return False
    except OSError:
        pass
    _write_private(p, text)
    return True


# -- the fetch ---------------------------------------------------------------

def fetch(cfg_alfred, crypto_key: bytes, password: str | None = None,
          cloud: AlfredCloud | None = None) -> list[LockRecord]:
    """Sign in and read the locks. Raises AlfredAuthError / AlfredCloudError."""
    cloud = cloud or AlfredCloud(crypto_key, agent_token(cfg_alfred.devices_file),
                                 cfg_alfred.sdc_url)
    log.info("signing in to the Alfred cloud as %s to fetch lock keys...",
             mask_email(cfg_alfred.email or ""))
    cloud.startup()
    cloud.login(cfg_alfred.email, password if password is not None else cfg_alfred.password)
    return cloud.fetch_locks()


def login_and_cache(cfg_alfred, cloud: AlfredCloud | None = None) -> list[LockRecord]:
    """fetch() + merge into devices.json. Returns what the cloud returned."""
    key = load_crypto_key(cfg_alfred.app_secrets)
    if key is None:
        raise AlfredCloudError(
            f"app constants file not found ({cfg_alfred.app_secrets}); "
            "see README: Getting your lock keys")
    records = fetch(cfg_alfred, key, cloud=cloud)
    existing = read_devices(cfg_alfred.devices_file)
    if not records:
        if existing:
            log.warning("the account returned no door locks; keeping the cached %s",
                        cfg_alfred.devices_file)
            return records
        raise AlfredCloudError("the account has no Bluetooth door locks")
    merged = merge_devices(existing, records)
    if save_devices(merged, cfg_alfred.devices_file):
        log.info("fetched %d lock(s) -> %s", len(records), cfg_alfred.devices_file)
    else:
        log.info("fetched %d lock(s); %s already up to date",
                 len(records), cfg_alfred.devices_file)
    return records


def can_login(cfg_alfred) -> tuple[bool, str]:
    """Whether credentials and constants are present; else why not (no values)."""
    if not (cfg_alfred.email and cfg_alfred.password):
        return False, "no ALFRED_EMAIL / ALFRED_PASSWORD configured"
    if load_crypto_key(cfg_alfred.app_secrets) is None:
        return False, f"app constants file {cfg_alfred.app_secrets} not found"
    return True, ""


class Provision:
    """Outcome of the startup key resolution."""

    def __init__(self, tried: bool = False, error: Exception | None = None) -> None:
        self.tried = tried
        self.error = error

    @property
    def should_retry(self) -> bool:
        """A failure worth retrying in the background (not a rejected login)."""
        return self.error is not None and not isinstance(self.error, AlfredAuthError)


def bootstrap(cfg_alfred) -> Provision:
    """Sign in and refresh devices.json when policy says so. Never raises.

    The caller then reads devices.json as before; with a cache, a failed login
    just falls back to it.
    """
    mode = refresh_mode(cfg_alfred.refresh)
    cfg_alfred.refresh = mode
    have_cache = bool(read_devices(cfg_alfred.devices_file))
    if not want_login(mode, have_cache):
        return Provision()
    ok, why = can_login(cfg_alfred)
    if not ok:
        if not have_cache:
            log.warning("no lock keys: %s. Provide devices.json, or set the account "
                        "(see README).", why)
        else:
            log.info("not refreshing keys: %s", why)
        return Provision()
    try:
        login_and_cache(cfg_alfred)
        return Provision(tried=True)
    except Exception as e:  # noqa: BLE001
        # Only code/message text (set by us); never request or response bodies.
        if have_cache:
            log.warning("could not refresh lock keys (%s); using cached %s",
                        e, cfg_alfred.devices_file)
        else:
            log.error("could not fetch lock keys: %s", e)
        return Provision(tried=True, error=e)


def digest(value: str) -> str:
    """Short fingerprint for `login --check` comparisons (never the value)."""
    return hashlib.sha256(value.lower().encode()).hexdigest()[:8]
