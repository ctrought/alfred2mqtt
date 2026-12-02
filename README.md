# alfred2mqtt

Local control of Alfred smart locks (DB1, made by Kaadas) from Home Assistant
over MQTT. The daemon talks to the lock over Bluetooth through an ESPHome
Bluetooth proxy (or a local adapter) — no Alfred cloud and no Wi-Fi bridge are
involved in day-to-day control.

The Alfred cloud is only used once, to read the lock's keys from your account.

Modeled on [enbrighten2mqtt](https://github.com/ctrought/enbrighten2mqtt) and
[govee2mqtt](https://github.com/wez/govee2mqtt).

> [!NOTE]
> **Status:** lock, unlock, state and battery are verified on a real DB1 over an
> ESP32 ESPHome Bluetooth proxy, from Home Assistant. The settings switches and
> the activity events are implemented and unit-tested; confirmation on more
> hardware is welcome.

The lock ends every Bluetooth session after about 35 s, so commands reconnect
first (a few seconds). Changes made at the door — keypad, thumb-turn — show up
within about 10 s: the lock's advertisement changes after every event and
alfred2mqtt then reads the new state (ESPHome proxy). State and battery are also
polled every `poll_interval`. Events seen this way carry the time and, where the
lock reports one, the user slot, but not whether it was the keypad or the
thumb-turn.

## Contents

- [Quick start](#quick-start)
- [How it works](#how-it-works)
- [Requirements](#requirements)
- [Getting your lock keys](#getting-your-lock-keys)
- [Install](#install)
- [Configuration](#configuration)
- [Home Assistant entities](#home-assistant-entities)
- [MQTT topics](#mqtt-topics)
- [Command line](#command-line)
- [Limitations](#limitations)
- [Troubleshooting](#troubleshooting)
- [Development](#development)
- [Security](#security)

## Quick start

You need an MQTT broker connected to Home Assistant, an ESP32 Bluetooth proxy
near the door (see [Requirements](#requirements)), and an Alfred account that
has the lock: your own, or a second account you share the lock to (see
[Getting your lock keys](#getting-your-lock-keys)).

```bash
docker run -d --name alfred2mqtt --restart unless-stopped --network host \
  -e ALFRED_EMAIL=you@example.com -e ALFRED_PASSWORD='your-password' \
  -e MQTT_HOST=your-broker-host \
  -e ESPHOME_HOST=alfred-ble-proxy.local -e ESPHOME_NOISE_PSK='proxy-api-key' \
  -e TZ=America/New_York \
  -v /srv/alfred2mqtt:/data \
  ghcr.io/ctrought/alfred2mqtt:latest
```

The lock then appears in Home Assistant through MQTT discovery, under
**Settings → Devices & services → MQTT**. Podman, Compose and the Home Assistant
app are covered in [Install](#install).

## How it works

```text
Home Assistant <--MQTT--> alfred2mqtt <--Bluetooth--> ESPHome proxy <--> lock
                               |
                               +--HTTPS, only while there is no key cache--> Alfred cloud
```

The daemon speaks the lock's Bluetooth protocol (an AES-encrypted 20-byte frame
on the Kaadas `FFE0` service), publishes Home Assistant MQTT discovery, and maps
HA lock commands to the lock.

Talking to the lock needs its keys. On first start alfred2mqtt signs in to your
Alfred account, reads the keys and caches them in `devices.json`. From then on
it never contacts the cloud: control keeps working if the internet or Alfred is
down, and the Wi-Fi bridge isn't used at all.

## Requirements

- Home Assistant with the **MQTT** integration and a broker (e.g. Mosquitto).
- A Bluetooth path to the lock, one of:
  - an **ESP32 running ESPHome** with `bluetooth_proxy` (active connections) and
    an API encryption key, within range of the lock. **Use a proxy dedicated to
    the lock:** an ESPHome proxy serves Bluetooth to one API client at a time, so
    one already used by Home Assistant's ESPHome integration can't be shared; or
  - a Linux host near the door with a Bluetooth adapter (`adapter: bleak`).

  For the ESP32, scan most of the time so the lock's advertisements (how
  alfred2mqtt hears about keypad and thumb-turn use) are caught quickly. On a
  Wi-Fi ESP32 keep the window at or below 600 ms, or Bluetooth starves Wi-Fi on
  the shared radio (an Ethernet proxy can use `1100ms`/`1100ms`):

  ```yaml
  esp32_ble_tracker:
    scan_parameters:
      active: true
      interval: 320ms
      window: 300ms
  bluetooth_proxy:
    active: true
  ```
- An Alfred account that has the lock: your own, or a second account the lock
  is shared to. alfred2mqtt signs in with it once to read the lock's keys (next
  section).

## Getting your lock keys

Each lock has a key pair and a system ID that the Alfred app holds after you add
the lock to your account. alfred2mqtt fetches them from the Alfred cloud **on
first start** and caches them in `devices.json` (mode 600). Control is always
local; the cloud is only used to read the keys.

Give it the account with `ALFRED_EMAIL` / `ALFRED_PASSWORD` (or the matching
`config.yaml` keys or app options), as in [Quick start](#quick-start).

Your own account works: signing in from alfred2mqtt doesn't sign you out of
the Alfred app on your phone. A second account is optional. To use one, create
it in the Alfred app, share your lock to it (**Share → Bluetooth key**), accept
the share on that account, and put *that* account in alfred2mqtt. That keeps
your own password off the server.

> [!IMPORTANT]
> **The share's role doesn't limit alfred2mqtt.** Guest, Family and Admin shares
> all get the same lock keys as the owner, and the lock can't tell who is
> connecting. The Alfred app enforces roles, schedules and disabled shares on
> the phone; the lock never sees them. Whichever account you use, alfred2mqtt
> can do everything the owner can over Bluetooth, and deleting the share doesn't
> take that away (see [Security](#security)).

When it signs in is controlled by `alfred.refresh` (`DEVICES_REFRESH`, add-on
option `device_refresh`):

| Value | Behaviour |
|---|---|
| `if_missing` (default) | sign in only when there is no cached `devices.json` |
| `always` | sign in at every start and refresh the cache |
| `never` | never sign in; use `devices.json` or `locks:` as written |

If the cloud is unreachable, a cached `devices.json` is used. With no cache,
alfred2mqtt keeps running and retries with a growing delay (5 min up to 6 h); a
rejected login (wrong password) is not retried. Sharing the lock never changes
its keys, but removing it from the app and adding it again (pairing it again)
can: delete `devices.json` (or set `refresh: always` once) and restart to fetch
them again.

To check that the cache still matches the account without changing anything:

```bash
docker exec -it alfred2mqtt alfred2mqtt login --check   # signs in once; prints SAME/DIFF per field only
# Podman: podman exec -it alfred2mqtt alfred2mqtt login --check
```

For a lock shared to the account it also prints the share's role, whether it is
enabled, its state and its schedule. Add `--email other@example.com` to check a
different account: it prompts for that account's password and never reuses
`ALFRED_PASSWORD`, which belongs to `ALFRED_EMAIL`.

### Without storing your password

The password is only needed while there is no `devices.json`. If you'd rather
not keep it in the container's settings, fetch the keys once by hand; the
password is prompted for and never stored:

```bash
docker run --rm -it -v /srv/alfred2mqtt:/data ghcr.io/ctrought/alfred2mqtt:latest login
# Podman + quadlet volume: podman run --rm -it -v alfred2mqtt-data:/data ghcr.io/ctrought/alfred2mqtt:latest login
```

That writes `/srv/alfred2mqtt/devices.json`. Then run the container without
`ALFRED_EMAIL`/`ALFRED_PASSWORD`; it uses the cached keys and never contacts the
cloud. (From a source checkout the same command is `alfred2mqtt login`.)

### Without the Alfred cloud

To avoid the cloud entirely, provide the keys yourself, either as a
`devices.json` or as a `locks:` list in `config.yaml`:

```json
[
  {
    "lock_id": "any-id",
    "name": "Front Door",
    "mac": "AA:BB:CC:DD:EE:FF",
    "model": "DB1",
    "key": "<password1, 24 hex chars>",
    "password2": "<password2, 8 hex chars>",
    "system_id": "<system id, 16 hex chars>"
  }
]
```

The keys can be extracted from the Alfred Home Android app with
[Frida](https://frida.re) on a rooted device or emulator, with the app signed in:

```bash
pip install 'frida==16.7.19'          # plus the matching frida-server on the device
python3 tools/extract_keys_frida.py --device emulator-5554 --out devices.json
```

Treat `devices.json` like a house key: keep it `chmod 600` and never share it.

## Install

All options run the same image. Host networking is required to reach the
Bluetooth proxy and broker on the LAN. The `/data` volume keeps `devices.json`
(the key cache) and an optional `config.yaml`.

### Docker

Use [Quick start](#quick-start), or Compose with
[`docker-compose.example.yml`](docker-compose.example.yml):

```bash
mkdir -p data
cp docker-compose.example.yml docker-compose.yml   # set the account, broker and proxy
docker compose up -d
```

Settings can also go in `data/config.yaml` (copy
[`config.example.yaml`](config.example.yaml); `chmod 600` it, since it can hold
the password).

### Podman (quadlet)

A systemd-managed container for Fedora, RHEL, Debian and other Podman hosts.
This is how the project is deployed day to day.

```bash
sudo install -d -m 700 /etc/alfred2mqtt
sudo install -m 600 quadlet/alfred2mqtt.env.example /etc/alfred2mqtt/alfred2mqtt.env
sudoedit /etc/alfred2mqtt/alfred2mqtt.env            # account, broker, proxy
sudo cp quadlet/alfred2mqtt.container /etc/containers/systemd/
sudo systemctl daemon-reload
sudo systemctl start alfred2mqtt
journalctl -u alfred2mqtt -f                         # "fetched 1 lock(s)"
```

See [`quadlet/alfred2mqtt.container`](quadlet/alfred2mqtt.container) for rootless
use and automatic updates.

### Home Assistant app (add-on)

For Home Assistant OS or Supervised. It runs the same image.

1. **Settings → Apps → App store → ⋮ → Repositories**, add
   `https://github.com/ctrought/alfred2mqtt`, then install **Alfred2MQTT**.
2. In the app's configuration set `alfred_email` and `alfred_password` (the
   account that has the lock, see above), `esphome_host` and `esphome_noise_psk`. The
   MQTT broker is picked up from Home Assistant automatically. Start the app; it
   caches the keys in `devices.json` in the app's config folder
   (`/addon_configs/<id>_alfred2mqtt/`).

### From source

```bash
pip install -e .
cp config.example.yaml config.yaml      # set the broker, the proxy and the account
alfred2mqtt serve
```

The source build needs `secrets/alfred_app.json` to fetch keys (see
[App constants](#app-constants)); without it, provide `devices.json` yourself.

## Configuration

Set options with environment variables, `config.yaml`, or the app's options.
Environment variables take priority. [`config.example.yaml`](config.example.yaml)
lists every key.

| Environment variable | `config.yaml` | App option | Purpose |
|---|---|---|---|
| `ALFRED_EMAIL` / `ALFRED_PASSWORD` | `alfred.email` / `password` | `alfred_email` / `alfred_password` | The Alfred account (your own, or one the lock is shared to) used once to fetch the keys |
| `DEVICES_REFRESH` | `alfred.refresh` | `device_refresh` | When to sign in: `if_missing` (default), `always` or `never` |
| `DEVICES_FILE` | `alfred.devices_file` | – | Path to the `devices.json` key cache |
| `MQTT_HOST` … `MQTT_PASS` | `mqtt.host` / `port` / `username` / `password` | `mqtt_*` | Your broker. Blank in the app means Home Assistant's broker |
| `BLE_ADAPTER` | `ble.adapter` | `ble_adapter` | `esphome` (proxy) or `bleak` (local adapter) |
| `ESPHOME_HOST` | `ble.esphome_host` | `esphome_host` | The proxy's hostname or IP |
| `ESPHOME_NOISE_PSK` | `ble.esphome_noise_psk` | `esphome_noise_psk` | The proxy's API encryption key |
| `BLE_POLL_INTERVAL` | `ble.poll_interval` | `poll_interval` | Seconds between state/battery reads (default 3600). Changes at the door arrive live regardless, so this mainly refreshes battery and settings changed in the Alfred app; `21600` (6 h) saves battery |
| `BLE_ONE_TOUCH_WINDOW` | `ble.one_touch_window` | `one_touch_window` | Seconds One Touch Unlock stays armed (default 180) |
| `BLE_STAY_CONNECTED` | `ble.stay_connected` | `stay_connected` | `true` holds the Bluetooth session open permanently: instant door updates and Activity events that say keypad/thumb-turn, but the lock's radio stays busy and its batteries drain faster (off by default; one lock per proxy) |
| `TZ` | – | – | Your timezone (container env); the lock's clock runs on local time |
| `LOG_LEVEL` | `log_level` | `log_level` | `INFO`, `DEBUG` and so on |
| – | `locks[].unlock_code` | – | Optional code Home Assistant must send to unlock |

### App constants

`secrets/alfred_app.json` holds one constant from the Alfred app: the key it uses
to unwrap lock keys sent by the cloud. It's the same for every user and isn't
your login. The published image includes it, so you don't need to do anything.

If you build the image yourself, create it from the Android app with
`tools/extract_app_constants.py` (Frida, rooted device or emulator). The Home
Assistant app also accepts one in its config folder.

## Home Assistant entities

| Entity | Component | Notes |
|---|---|---|
| Lock | `lock` | LOCKED / UNLOCKED / LOCKING / UNLOCKING / JAMMED; optional unlock code |
| Battery | `sensor` (battery) | percent |
| Activity | `event` | locked / unlocked / jammed / alarm, with method and user slot |
| Away mode | `switch` | config; if the lock supports it |
| Auto re-lock | `switch` | config; if the lock supports it |
| Bluetooth energy saving | `switch` | config |
| Volume | `select` | config; Mute / Softly / Loud |
| Arm One Touch Unlock | `button` | the next keypad touch unlocks (see below) |
| One Touch armed | `binary_sensor` | on while armed |
| Door | `binary_sensor` (door) | only if the lock has a door sensor fitted |
| Connectivity | `binary_sensor` | diagnostic |
| Transport, Signal | `sensor` | diagnostic |
| Refresh | `button` | reads state and battery now |

Entities that depend on the lock model appear after the first successful read.
Notifications and invitations are Alfred cloud features and have no entity; PIN
code management is not supported yet.

**One Touch Unlock.** In the Alfred app this unlocks the door with one touch of
the keypad when your phone arrives home. Here it is a button: pressing *Arm One
Touch Unlock* makes the next keypad touch unlock the door, for up to
`ble.one_touch_window` seconds (default 180; alfred2mqtt holds the Bluetooth
session open and keeps the lock armed for that long). Press it from an automation
when your phone enters your home zone. While armed, anyone touching the keypad can
open the door, exactly as with the app.

The lock's clock is kept in sync (local time, so set `TZ` for the container); it
timestamps the activity events.

A lock/unlock that the lock doesn't confirm within 20 s shows as **JAMMED**
(most often: the lock was asleep).

## MQTT topics

Topics live under `alfred2mqtt/<lock_id>/` (`base_topic` is configurable):

| Topic | Direction | Payload |
|---|---|---|
| `…/state` | published | `LOCKED`, `UNLOCKED`, `LOCKING`, `UNLOCKING` or `JAMMED` |
| `…/attributes` | published | JSON: battery, door, settings, RSSI, transport |
| `…/event` | published | JSON activity event: `event_type`, `method`, `user` (slot), `at` (Unix time) |
| `…/availability` | published | `online` / `offline` (with `alfred2mqtt/bridge/availability`) |
| `…/set` | command | `LOCK`, or `UNLOCK [code]` |
| `…/set/one_touch` | command | anything: arms One Touch Unlock |
| `…/set/refresh` | command | anything: reads state and battery now |
| `…/set/<option>` | command | `ON`/`OFF` for `away_mode`, `auto_lock`, `power_save`, `inside_lock`; `mute`/`softly`/`loud` for `volume` |

## Command line

`serve` fetches the keys by itself when it needs to. The other commands are for
setup and troubleshooting.

| Command | What it does |
|---|---|
| `alfred2mqtt serve` | Runs the MQTT bridge. This is what the container does |
| `alfred2mqtt login` | Fetches lock keys from your Alfred account into `devices.json` |
| `alfred2mqtt login --check [--email ADDR]` | Compares the account's keys with `devices.json` by fingerprint and shows the share's role; writes nothing |
| `alfred2mqtt list` | Shows the locks in `devices.json`, keys masked |
| `alfred2mqtt probe [--lock ID]` | Connects once and prints state and battery |
| `alfred2mqtt lock` / `unlock [--lock ID]` | Operates a lock directly |

In a container, prefix them with `docker exec -it alfred2mqtt` (or `podman exec`).

## Limitations

- **One proxy per lock client.** An ESPHome Bluetooth proxy serves one API client,
  so the proxy can't also be used by Home Assistant's ESPHome integration.
- **Door events arrive within about 10 s**, not instantly, unless
  `stay_connected` is on (which costs battery).
- **PIN codes, schedules and fingerprints aren't managed.** Use the Alfred app.
- **Share roles and schedules don't apply.** The lock's Bluetooth login has no
  notion of a user, so alfred2mqtt has full control even through a Guest,
  scheduled or disabled share (see [Security](#security)).
- **The Wi-Fi bridge (WB1) isn't used.** Its link to the cloud can't be made local.
- **Only the DB1 is tested.** Other Alfred/Kaadas Bluetooth locks with the same
  protocol may work.
- **App updates could break the key fetch.** It follows the Alfred app's current
  sign-in (1.9.25082001). Control with cached keys doesn't depend on it.

## Troubleshooting

| Problem | What to do |
|---|---|
| `could not fetch lock keys: /v1/signin: …` | Check `ALFRED_EMAIL`/`ALFRED_PASSWORD`. Rejected logins aren't retried; fix them and restart |
| Lock stops responding after removing and re-adding it in the app | Pairing again changed the keys. Delete `devices.json` (or set `DEVICES_REFRESH=always` once) and restart |
| `the account has no Bluetooth door locks` | If you use a second account, accept the share in the Alfred app on that account first |
| `the Alfred app restricts this share …, but the lock can't enforce that` | Informational: the share is disabled, expired or on a schedule in the app, but alfred2mqtt still has full control (see [Security](#security)) |
| Lock shows unavailable or JAMMED | The lock was asleep or out of range of the proxy. Check the proxy's distance and that nothing else uses it |
| More detail needed | Set `LOG_LEVEL=DEBUG`. Passwords and keys are never logged, even then |

## Development

```bash
make test     # unit tests (offline, no hardware or account)
make ci       # tests, lint and a local image build
```

The Makefile uses Podman by default. Add `ENGINE=docker` to use Docker. It reads
the image owner from your git remote, or you can set `OWNER=you`. Image builds
include `secrets/alfred_app.json` when present and warn when it isn't.

To release:

1. Bump `version` in `pyproject.toml` and `ha-addon/config.yaml`.
2. Run `make login` and `make release` to test and push a multi-arch image tagged
   `X.Y.Z` and `latest`.
3. Run `make tag` to create the git tag `vX.Y.Z`, then push it.

| Path | Contents |
|---|---|
| `alfred2mqtt/protocol/` | The lock's Bluetooth frame, AES and commands |
| `alfred2mqtt/transport/` | ESPHome proxy and local-adapter Bluetooth transports |
| `alfred2mqtt/cloud/` | Alfred sign-in and key fetch |
| `alfred2mqtt/controller.py` | Per-lock state, optimistic updates, One Touch |
| `alfred2mqtt/mqtt/bridge.py` | MQTT and Home Assistant discovery |
| `quadlet/`, `docker-compose.example.yml`, `ha-addon/` | Deployment examples and the Home Assistant app manifest |
| `tools/` | Frida key and app-constant extractors |
| `tests/` | Unit tests (`pytest`) |

[PROTOCOL.md](PROTOCOL.md) documents the lock's Bluetooth protocol and the cloud
key fetch.

## Security

- Anyone who can read `devices.json` can open your door. It's written with mode
  600; keep it that way and back it up like a key. `secrets/`, `devices.json`,
  `alfred_agent.json` and `config.yaml` are all gitignored.
- Prefer environment variables, an env file (mode 600) or app options for the
  Alfred password. `config.yaml` works, but it's a plain text file. The password
  can be removed after the first fetch, or never stored at all
  (see [Without storing your password](#without-storing-your-password)).
- The Alfred cloud is contacted only to sign in and read the keys. The password
  is sent encrypted as the Alfred app sends it, and tokens are never stored. No
  password, token or key is logged or published to MQTT.
- **Shares don't limit alfred2mqtt, and deleting one doesn't revoke it.** Every
  share role (Guest, Family, Admin) gets the same key pair and system ID as the
  owner, and the lock's Bluetooth login carries no user or role. Roles,
  schedules and "disabled" are enforced only by the Alfred app. Disabling or
  deleting the share later doesn't change the keys already in `devices.json`;
  they keep opening the lock. The keys change only when the lock is paired
  again (removed from the Alfred app and added back; not yet tested here), so
  do that if a copy of `devices.json` may have leaked.
- The bridge connects to the broker without TLS. Use broker authentication, and
  treat your broker as able to unlock your door. Consider `unlock_code`.

## AI disclosure

Built with substantial AI assistance (Claude Code). The author directed the work
and tested it on their own DB1 lock. Other models are untested.

## Legal

Not affiliated with, authorized or endorsed by Alfred International or Kaadas.
"Alfred" and "Kaadas" are trademarks of their respective owners. This is an
independent interoperability project for locks you own, in the spirit of
right-to-repair. Licensed under Apache-2.0.
