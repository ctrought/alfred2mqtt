# alfred2mqtt

Local control of Alfred smart locks (DB1, made by Kaadas) from Home Assistant
over MQTT. The daemon talks to the lock over Bluetooth through an ESPHome
Bluetooth proxy (or a local adapter) — no Alfred cloud and no Wi-Fi bridge are
involved in day-to-day control.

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

## How it works

```
Home Assistant ──MQTT (discovery)── alfred2mqtt ── ESPHome Bluetooth proxy ── lock
```

The daemon speaks the lock's Bluetooth protocol (an AES-encrypted 20-byte frame
on the Kaadas `FFE0` service), publishes Home Assistant MQTT discovery, and maps
HA lock commands to the lock.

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
- A second ("household") Alfred account that your lock is shared to. alfred2mqtt
  signs in with it to read the lock's keys (next section).

## Getting your lock keys

Each lock has a key pair and a system ID that the Alfred app holds after you add
the lock to your account. alfred2mqtt fetches them from the Alfred cloud **on
first start** and caches them in `devices.json` (mode 600). Control is always
local; the cloud is only used to read the keys.

Set the account and start the container:

```bash
docker run -d --name alfred2mqtt --network host \
  -e ALFRED_EMAIL=household@example.com -e ALFRED_PASSWORD='your-password' \
  -e MQTT_HOST=your-broker-host -e ESPHOME_HOST=your-proxy \
  -v /srv/alfred2mqtt:/data ghcr.io/ctrought/alfred2mqtt:latest
```

> [!IMPORTANT]
> **Use a separate household account, not your own.** An Alfred account can be
> signed in on one device at a time, so signing in from alfred2mqtt signs the
> phone out. Create a second account in the Alfred app, share your lock to it
> (**Share → Bluetooth key**), accept the share, and put *that* account in
> alfred2mqtt. A shared account gets the same lock keys.

When it signs in is controlled by `alfred.refresh` (`DEVICES_REFRESH`, add-on
option `device_refresh`):

| Value | Behaviour |
|---|---|
| `if_missing` (default) | sign in only when there is no cached `devices.json` |
| `always` | sign in at every start and refresh the cache |
| `never` | never sign in; use `devices.json` or `locks:` as written |

If the cloud is unreachable, a cached `devices.json` is used. With no cache,
alfred2mqtt keeps running and retries with a growing delay (5 min up to 6 h); a
rejected login (wrong password) is not retried. Re-sharing or re-adding the lock
in the app can change its keys: delete `devices.json` (or set `refresh: always`
once) and restart to fetch them again.

To check that the cache still matches the account without changing anything:

```bash
docker exec -it alfred2mqtt alfred2mqtt login --check   # signs in once; prints SAME/DIFF per field only
```

### Without storing your password

The password is only needed while there is no `devices.json`. If you'd rather
not keep it in the container's settings, fetch the keys once by hand; the
password is prompted for and never stored:

```bash
docker run --rm -it -v /srv/alfred2mqtt:/data ghcr.io/ctrought/alfred2mqtt:latest login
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

### Docker / Home Assistant Container

```bash
mkdir -p data
cp config.example.yaml data/config.yaml     # set the MQTT broker, the proxy, the Alfred account
chmod 600 data/config.yaml
docker compose -f docker-compose.example.yml up -d
```

Or with plain Docker:

```bash
docker run -d --name alfred2mqtt --restart unless-stopped --network host \
  -v "$PWD/data:/data" ghcr.io/ctrought/alfred2mqtt:latest
```

### Home Assistant OS / Supervised (app, formerly add-on)

1. **Settings → Apps → App store → ⋮ → Repositories**, add
   `https://github.com/ctrought/alfred2mqtt`, then install **Alfred2MQTT**.
2. In the app's configuration set `alfred_email` and `alfred_password` (the
   household account, see above), `esphome_host` and `esphome_noise_psk`. The
   MQTT broker is picked up from Home Assistant automatically. Start the app; it
   caches the keys in `devices.json` in the app's config folder
   (`/addon_configs/<id>_alfred2mqtt/`).

The lock appears under **Settings → Devices & services → MQTT**.

## Configuration

Copy [`config.example.yaml`](config.example.yaml) to `config.yaml`. Every key
has an environment-variable equivalent (shown in the file; env wins), and the
add-on options map to the same variables. The essentials:

| Setting | Env var | What |
|---|---|---|
| `mqtt.host` / `port` / `username` / `password` | `MQTT_HOST` … `MQTT_PASS` | your broker |
| `ble.adapter` | `BLE_ADAPTER` | `esphome` (proxy) or `bleak` (local adapter) |
| `ble.esphome_host` | `ESPHOME_HOST` | the proxy's hostname or IP |
| `ble.esphome_noise_psk` | `ESPHOME_NOISE_PSK` | the proxy's API encryption key |
| `ble.poll_interval` | `BLE_POLL_INTERVAL` | seconds between state/battery reads (default 3600). Changes at the door arrive live regardless, so this mainly refreshes battery and settings changed in the Alfred app; `21600` (6 h) saves battery |
| `ble.one_touch_window` | `BLE_ONE_TOUCH_WINDOW` | seconds One Touch Unlock stays armed (default 180) |
| `ble.stay_connected` | `BLE_STAY_CONNECTED` | `true` holds the Bluetooth session open permanently: instant door updates and Activity events that say keypad/thumb-turn, but the lock's radio stays busy and its batteries drain faster (off by default; one lock per proxy) |
| `TZ` (container env) | `TZ` | your timezone; the lock's clock runs on local time |
| `alfred.email` / `password` | `ALFRED_EMAIL` / `ALFRED_PASSWORD` | the household Alfred account used to fetch the keys |
| `alfred.refresh` | `DEVICES_REFRESH` | `if_missing` (default), `always` or `never`: when to sign in |
| `alfred.devices_file` | `DEVICES_FILE` | path to the `devices.json` key cache |
| `locks[].unlock_code` | — | optional code HA must send to unlock |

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

## Command line

```
alfred2mqtt serve                      # run the MQTT bridge (the container default)
alfred2mqtt login [--check]            # fetch lock keys from your Alfred account
alfred2mqtt list                       # show locks in devices.json (keys masked)
alfred2mqtt probe [--lock ID]          # connect once and print state + battery
alfred2mqtt lock|unlock [--lock ID]    # operate a lock directly
```

## Development

```bash
make test     # unit tests (offline, no hardware)
make lint     # byte-compile check
make build    # container image for the local arch
make push     # multi-arch image to the registry
```

[PROTOCOL.md](PROTOCOL.md) documents the lock's Bluetooth protocol for
contributors.

## Security

Lock keys and passwords live only in your own `devices.json` and `config.yaml`
(both gitignored). The Alfred cloud is contacted only to sign in and read the
lock keys (at first start, or each start with `refresh: always`); the account
password is sent to Alfred encrypted exactly as the Alfred app does, and tokens
are never stored. No password, token or key is logged or published to MQTT.
Anyone who can read your `devices.json` can open your door, so keep it mode 600.

## AI disclosure

Built with Claude Code.

## Legal

Not affiliated with, authorized or endorsed by Alfred International or Kaadas.
"Alfred" and "Kaadas" are trademarks of their respective owners. This is an
independent interoperability project for locks you own, in the spirit of
right-to-repair. Licensed under Apache-2.0.
