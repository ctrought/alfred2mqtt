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
- Your lock's keys in a `devices.json` (next section).

## Getting your lock keys

Each lock has a key pair and a system ID that the Alfred app holds after you add
the lock to your account. alfred2mqtt reads them from a `devices.json` file:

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

Automatic key fetch by signing in to your Alfred account is **not implemented
yet**. Today the keys are extracted from the Alfred Home Android app with
[Frida](https://frida.re) on a rooted device or emulator:

```bash
pip install 'frida==16.7.19'          # plus the matching frida-server on the device
python3 tools/extract_keys_frida.py --device emulator-5554 --out devices.json
```

Sign in to the Alfred app first. The script writes `devices.json` and prints only
a masked summary. Treat the file like a house key: `chmod 600`, never share it.

## Install

### Docker / Home Assistant Container

```bash
mkdir -p data
cp config.example.yaml data/config.yaml     # set the MQTT broker and the proxy
cp /path/to/devices.json data/
chmod 600 data/devices.json data/config.yaml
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
2. Copy `devices.json` into the app's config folder
   (`/addon_configs/<id>_alfred2mqtt/`, via the File editor or Samba app).
3. In the app's configuration set `esphome_host` and `esphome_noise_psk`. The
   MQTT broker is picked up from Home Assistant automatically. Start the app.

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
| `alfred.devices_file` | `DEVICES_FILE` | path to `devices.json` |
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
(both gitignored). Nothing is sent to the Alfred cloud.

## AI disclosure

Built with Claude Code.

## Legal

Not affiliated with, authorized or endorsed by Alfred International or Kaadas.
"Alfred" and "Kaadas" are trademarks of their respective owners. This is an
independent interoperability project for locks you own, in the spirit of
right-to-repair. Licensed under Apache-2.0.
