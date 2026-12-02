# Alfred DB1 Bluetooth protocol

Developer reference for `alfred2mqtt/protocol/` and `alfred2mqtt/transport/ble.py`.
Recovered by reading the Alfred Home Android app (`com.alfred.home`, decompiled
with jadx) and checked against a real DB1; class names below point into that
decompiled source. This is independent interoperability work and is not from
Alfred or Kaadas.

**Verification status**

| Piece | Status |
|---|---|
| Connect, notify, frame, checksum, TSN, AES keys | verified on hardware |
| Authenticate (`0x01` → `0x08` session token) | verified on hardware |
| Lock / unlock (`0x02`) | verified on hardware |
| Base info (`0x12`: state, battery, capabilities) | verified on hardware |
| Report acks (no resends) | from the app; resends observed live without them |
| Operation (`0x05`) and alarm (`0x07`) reports | from the app; source codes beyond "app" still to map live |
| Settings (`0x06`) | from the app; volume/away/auto-lock to confirm on hardware |

## GATT

The DB1 is Kaadas OEM hardware and uses the Kaadas serial profile:

| | UUID |
|---|---|
| Service | `0000ffe0-0000-1000-8000-00805f9b34fb` |
| Notify (lock → us) | `0000ffe4-…` (enable via its `0x2902` CCCD, value `01 00`) |
| Write (us → lock) | `0000ffe9-…` (in service `ffe5`; write with response) |

The lock talks to any central (no bonding, no per-central registration), and
answers without anyone touching it. It **ends a session ~36–40 s after the last
encrypted command or lock event** (measured). Plaintext heartbeats do **not**
reset that timer — a heartbeat-only session closed after 36 s — but an
encrypted command every ~25 s held a session open for minutes (a base-info read,
or the One Touch arm while armed — a read would cancel the arming). The
lock reports nothing it missed on the next connection, so between sessions use
the advertisement (below) to know when to reconnect.

### ESPHome Bluetooth proxy requirements

Driving the lock through an ESPHome proxy with `aioesphomeapi` needs all of:

1. Hold `subscribe_bluetooth_le_raw_advertisements` **and**
   `subscribe_bluetooth_connections_free` open for the life of the link, so the
   proxy is scanning; otherwise `bluetooth_device_connect` times out.
2. Pass the proxy's own `bluetooth_proxy_feature_flags` to
   `bluetooth_device_connect` (`has_cache=False`, `address_type` 0 = public).
3. Call `bluetooth_gatt_start_notify` (so the proxy forwards notifications to
   your client) **and** write the `ffe4` CCCD (`01 00`) explicitly (so the lock
   sends them): `start_notify` alone reports success but leaves the CCCD off.
   Writes to `ffe9` work without response.
4. An ESPHome proxy serves Bluetooth to **one API client at a time**, so it can't
   be shared with Home Assistant's ESPHome integration.

### Advertisement — live-update trigger (measured, not from the app)

Between sessions the lock advertises (name `Alfred`) with manufacturer data for
company `0x06F3`; 18 bytes follow the company id:

| Bytes | Field |
|---|---|
| `[0]` | event counter — changed ~6 s after each lock/unlock at the door (seen `0x2b → 0x2d → 0x2f`) |
| `[1]` | varies, not decoded |
| `[2:18]` | AES-128-ECB with `password1 ‖ password2`; plaintext `20 25`, then the last event's time (LE u32 lock time), 2 undecoded bytes, then the user slot (`0x67` app, `0xFF` none) |

A second manufacturer block carries the lock's serial number. alfred2mqtt keeps
one long-lived proxy connection subscribed to advertisements and, when the
counter changes, connects and reads base info — near-real-time keypad and
thumb-turn updates without holding a session.

## Application frame

Every command and reply is one 20-byte frame (`B0.b.j`):

```
offset  size  field
0       1     flags     bit0 0x01 = payload encrypted; bit1 0x02 = multi-part (>20 B)
1       1     TSN       transaction sequence number (see below)
2       1     checksum  sum of the 16 PLAINTEXT payload bytes & 0xFF
3       1     opcode
4       16    payload   AES-128-ECB when encrypted, else plaintext; zero-padded
```

The checksum is always over the plaintext payload, and the TSN does not affect it.

**TSN — required.** The app's `AlfredLockTaskQueue` writes a per-command
sequence number at offset 1, counting 1..255 and skipping 0. The lock echoes it
in the reply and **silently drops encrypted frames whose TSN is 0**. Plaintext
heartbeats are exempt, so they may use 0. Use a fresh counter per connection
(`frames.TsnCounter`).

## Encryption and keys

Payloads are a single AES-128-ECB block (`libalfredjni.so`:
`aes128_ecb_encrypt`). Each lock has three secrets, held by the app once the lock
is on the account (extracted with `tools/extract_keys_frida.py`):

| Secret | Size | Role |
|---|---|---|
| `password1` | 12 B | key A |
| `password2` | 4 B | key B |
| `systemId` | 8 B | sent in the auth request (also GATT `2a23`) |

The AES key depends on the opcode (`C0264b.c`):

| Opcode | Key |
|---|---|
| `0xAA` heartbeat | none — plaintext |
| `0x01` authenticate | `password1 ‖ password2` |
| `0x13` bind (app pairing; not used) | `password1` + 4 zero bytes |
| everything else | `password1 ‖ session_token` |

**Session:** connect → enable notify → heartbeat (`0xAA`, every 2 s) until the
lock answers with a `0x00` ack — the link can be up before the lock is awake, and
until then it drops encrypted frames silently → send auth `0x01` with the 8-byte
`systemId` → the `0x08` reply, decrypted with `password1 ‖ password2`, carries
the 4-byte `session_token` at plaintext bytes `[1:5]` → all further commands use
`password1 ‖ session_token`. The lock acks each command with an opcode-`0x00`
frame echoing the TSN.

**No users over Bluetooth.** The auth request is only the system id encrypted
with `password1 ‖ password2`; neither it nor the commands (operate
`[action, 0x04, 0x00]`, settings `[id, len, value]`) carry an account, user slot
or role. The three secrets are lock-wide, so whoever holds them is, to the lock,
the owner's phone. `password2` is issued by the lock itself when it is paired
(`ui/add/lock/P.java`, then `POST /v2/userdevs/bind`); pairing again is the only
way the keys change.

## Opcodes (offset 3)

| Opcode | Meaning | Payload |
|---|---|---|
| `0x01` | Authenticate | `systemId` (8 B) |
| `0x02` | **Lock / unlock** | `[action, 0x04, 0x00, …]` — action `0x00` unlock, `0x01` lock (`m.l0`) |
| `0x03` | Codes / schedules | `[sub, codeType, userID, len, code…]` |
| `0x06` | Settings | `[setting, len, value…]` |
| `0x12` | Get base info | `[0x01, …]`; reply notify `0x12` |
| `0x13` | Bind (add-device flow) | not needed by alfred2mqtt |
| `0x17` | Get parameter `0x83` | `[0x83, …]`; reply notify `0x17` |
| `0xAA` | Heartbeat | `[0xFF]`, plaintext; acked with opcode `0x00` |

### Settings — opcode `0x06`

Payload `[setting, len, value…]` (`m.p0`); the new values show up in the next
base-info read. Watch the inverted ones.

| Setting | Id | Value |
|---|---|---|
| Language | `0x01` | 2 ASCII chars |
| Volume | `0x02` | `0` mute, `1` softly, `2` loud |
| Clock | `0x03` | LE u32 **local** wall time, seconds since 2000 (`B0.b.L`) |
| Auto re-lock | `0x04` | **`0` on, `1` off** (timed values `2..5` on ML2 models) |
| Inside lock | `0x05` | `1` on, `0` off |
| Away mode | `0x06` | **`0` on, `1` off** |
| Bluetooth energy saving | `0x07` | `1` on, `0` off |

## Notifications (opcode of the pushed frame)

| Opcode | Meaning |
|---|---|
Names are the app's own log strings (`u.java`).

| Opcode | Meaning | Ack |
|---|---|---|
| `0x00` | command ack (echoes the TSN) | — |
| `0x05` | **operation report** — locked/unlocked, how, who (below) | yes |
| `0x07` | **alarm report** (below) | yes |
| `0x08` | encryption key report = auth reply (session token) | yes |
| `0x12` | base info response | yes |
| `0x17` | parameter info response | yes |
| `0x1A` | records report (ML2 models send this instead of `0x05`) | yes |
| `0x1B` | operation ex report (corridor mode) | yes |
| `0x04`, `0x19`, `0x3A` | inquire/get records, module version responses | no |

**Acks.** The app answers each acked report with `B0.b.h(tsn, 0)`: a 20-byte
frame of zeros except the report's TSN at offset 1 (opcode `0x00`, unencrypted).
Without it the lock resends the report — live, every report arrived three times
~0.5 s apart.

### Operation report — notify `0x05` (`z.c`)

| Payload | Field |
|---|---|
| `[0]` | `1` = lock operation (otherwise ignore) |
| `[1]` | source: `2` thumb-turn (live), `8`/`103` app, `9` settings changed (keypad etc. still to map) |
| `[2]` | event: `1` locked; `2`, `16`, `17` unlocked |
| `[3]` | user slot; `103` = app, `104` = One Touch (live), `0xFF` = none |
| `[4:8]` | time, LE u32 seconds since 2000-01-01 |

One Touch Unlock reports `[0] = 1`, `[2] = 2`. A source-`9` report means a setting
changed on the lock; re-read base info.

### Alarm report — notify `0x07` (`z.d`)

| Payload | Field |
|---|---|
| `[0:4]` | time, LE u32 seconds since 2000-01-01 |
| `[4:8]` | alarm bits, LE u32: `1` low battery, `8` away-mode breach, `32` duress, `128` tamper (tamper wins) |
| `[8]` | alarm id; when > 128 it is the `RecordType` id (`129`…`136`, below) |

### One Touch Unlock (`AutoUnlockService`)

A phone feature built on a lock command: inside the app's geofence the phone
connects, authenticates and sends operate `0x02` with payload `[0x00, 0x04,
0x01]` (unlock, armed), then keeps the link up with heartbeats. The lock unlocks on
the next keypad touch and sends an operation report. alfred2mqtt exposes this as
the *Arm One Touch Unlock* button and holds the link for `one_touch_window`
seconds. Measured: the arming lasts only as long as the session, and **any other
command cancels it** — with a base-info read as the keep-alive, touches did
nothing. So while armed alfred2mqtt keeps the session open by re-sending the
arm every 25 s (verified: a touch 70 s after arming unlocked instantly), and
reconnects and re-arms if the lock drops the session anyway. A touch-unlock
reports source `8`, user `104`.

## Base info — opcode `0x12`

Request `0x12` with payload `[0x01]` (`m.i0`); the reply arrives on the same
opcode (`z.V(18, …, 18, …)`), encrypted with the session key, and is parsed by
`KdsLock.setBaseInfo`. Offsets are into the 16-byte payload:

| Bytes | Field | Decode |
|---|---|---|
| `[0:4]` | functions | `AlfredLockFunctions`, LE u32: `0x10` away mode, `0x200` auto-lock, `0x400` door sensor, `0x4000` inside lock |
| `[4:8]` | state | `AlfredLockStates`, LE u32 (table below) |
| `[8]` | voice | prompt volume |
| `[9:11]` | language | 2 ASCII chars |
| `[11]` | battery | `& 0x7F` = percent; the app shows 0 as 1 |
| `[12:16]` | clock | lock's current time, LE u32 (`B0.b.Q(16, frame)`) |

This is the source of truth for state and battery; every operation report is
followed by a fresh `0x12` read.

**Clock.** The lock keeps **local wall time** (the app writes UTC + the phone's
timezone offset), so every timestamp it reports — operation and alarm reports,
records — is local time since 2000-01-01. After a base-info read the app
compares the clock with local time and re-sets it (setting `0x03`) when it is
more than 60 s off; alfred2mqtt does the same once per connection.

### State bitfield — `AlfredLockStates.setValue`

| Test | Field |
|---|---|
| `v & 0x0002 == 0` | **deadbolt locked** → HA `LOCKED`, else `UNLOCKED` |
| `v & 0x0001 == 0` | latch thrown |
| `v & 0x0004 == 0` | inside (privacy) lock engaged |
| `(v >> 4) & 1` | door open (only meaningful with the door-sensor function bit) |
| `v & 0x0020` | safe mode |
| `v & 0x0040 == 0` | admin codes set |
| `v & 0x0080` | auto-lock |
| `v & 0x0100` | away mode |
| `v & 0x0200 == 0` | power save |
| `v & 0x4000` | corridor mode |

## Records — notify `0x1A` (ML2 models)

The 9-byte record body is payload `[0:9]` (`KdsLockRecord(byte[])`, `B0.b.Q`):

| Bytes | Field |
|---|---|
| `[0]` | event id (below) |
| `[1]` | type; `103` = app |
| `[2]` | user slot (PIN/credential index); `104` = app |
| `[5:9]` | time, LE u32 local-time seconds since 2000-01-01 |

Event ids (`RecordType`):

```
3  lock (latch)        4  unlock (latch)     5/6  door sensor
7/8  inside lock       9/10 away mode        11/12 safe mode
13 codes deleted       14 codes added        15 manual lock (thumb-turn)
16 auto-lock           17 reset              18 master code changed
19/20 power save       21 voice set          22 language set
23 doorbell button     24 key changed        27/28 master mode
29/30 corridor mode
128+ alarms: 129 low battery, 130 lockdown, 131 tamper, 132 away-mode breach,
     133 duress, 134 mechanical key, 135 mechanical failure, 136 input failure
```

## MQTT / Home Assistant mapping

`mqtt/bridge.py` publishes MQTT discovery under `homeassistant/` with state under
`alfred2mqtt/<lock_id>/`. Availability is two-level (bridge + lock,
`availability_mode: all`).

| Entity | Component | Source |
|---|---|---|
| Lock | `lock` | commands → `0x02`; state ← base info `0x12` |
| Battery | `sensor` (battery, %) | base info byte `[11] & 0x7F` |
| Door | `binary_sensor` (door) | state bit 4, only with a door sensor fitted |
| Activity | `event` | operation reports `0x05` → `locked` / `unlocked` (+ `method`, `user`); alarm reports `0x07` → `alarm` (+ `detail`) |
| Away mode, Auto re-lock, Inside lock, Bluetooth energy saving | `switch` | read from the state bits; written with `0x06`; created per the functions bits |
| Volume | `select` | base info `[8]`; written with `0x06` setting `0x02` |
| Connectivity, Transport | diagnostics | per-lock availability, transport name |
| Signal | diagnostic | RSSI, created only once one is seen (a proxy connecting by address may never see the lock advertise) |
| Refresh | `button` | re-reads base info |

**Flow.** HA publishes `LOCK` / `UNLOCK [code]` to `alfred2mqtt/<lock_id>/set` →
`LockController` shows LOCKING/UNLOCKING → `BleTransport` connects, authenticates,
reads base info and sends `0x02` in one batch while a keep-alive heartbeats the
link → the lock's `0x05` operation report becomes an Activity event and sets the
state at once; the follow-up `0x12` read publishes the full state and attributes
(retained). An operate not confirmed within
20 s is reported as JAMMED. State and battery are also polled every
`ble.poll_interval` seconds.

## Cloud key fetch (setup only)

The per-lock keys come from the Alfred cloud; `alfred2mqtt/cloud/` implements the
app's calls (Alfred Home 1.9.25082001). All bodies are
`{"meta": {...}, "data": ...}`; replies are `{"status": "ok", "result": ...}`.

| Step | Call | Notes |
|---|---|---|
| Hosts | `POST sdc-us.alfred-iot.com/api/v1/app-startup` | `result.appConfig.uacUrl` / `lockUrl` |
| Challenge | `POST {uac}/v1/challenge` `{username, action: "signin", agentName, agentToken}` | returns `clientSecretKey`, `serverPubKey` (base64) |
| Sign in | `POST {uac}/v1/signin` | `password` = base64 of NaCl `crypto_box(password, nonce, serverPubKey, clientSecretKey)` (MAC‖ciphertext); returns `accessToken`, `signToken` |
| Devices | `POST {uac}/v2/device-list` (signed) | `conDevices[]` (type 2 = door lock, `conType` 1 = shared to you), `devGenerals[].master` = bridge id |
| Details | `POST {lock}/v3/dev/detail` `{devs:[{deviceid, isshare}]}` (signed) | array of beans with `_id`, `mac`, `mode`, `extend` |

Signed requests carry `Authorization: Bearer <accessToken>` and
`X-UAC-Signature: UAC1-HMAC-SHA256;<ms>;<sig>`, where `sig` is base64url (no
padding) of `HMAC-SHA256(signToken, "HMAC-SHA256\n<ms>\n" + sha256hex(canon))` and
`canon = "POST\n<path incl. /api>\n" + sha256hex(body) + "\n"`.

In `extend`, `password1`/`password2` are base64 of a Blowfish/ECB/PKCS5 encryption
(with an app-wide key) of the key as a hex string plus one terminator byte;
`systemId` is plain hex. After unwrapping they are the 12-byte key A, the 4-byte
key B and the 8-byte system id used above.

### Shared locks

A lock shared to the account has `conType` 1 in `device-list` and is fetched with
`isshare: 1`. Its `extend` has the same `password1`/`password2`/`systemId` as the
owner's (verified: Guest, Family and Admin shares all returned the owner's
values), plus `shareinfo` describing the share (`model/SharedKey.java`):

| Field | Meaning |
|---|---|
| `level` | 0 Guest, 1 Family, 2 Admin |
| `enable` | 1 enabled, 0 disabled by the owner |
| `state` | 0 waiting (not accepted), 1 expired, 2 received (active), 3 deleted |
| `type`, `week`, `start`, `end` | schedule: 2 weekly (`week` = 7 flags, `start`/`end` time of day), 3 period (`start`/`end` unix seconds), else always |
| `devalias` | the recipient's name for the lock |

There is no per-share key. Creating, accepting, editing, disabling and deleting
a share are cloud calls only (`/v1/dev/share`, `/v1/share/accept`,
`/v1/share/update`, `/v1/share/delete`); nothing is written to the lock. The app
enforces the role (`KdsLock.isLevelAdmin` / `isLevelMaster`) and a disabled or
deleted share (`isSharingButDisabled`, the main screen) on the phone, and shows
the schedule without checking it. The lock can enforce none of them, and keys a
client has already cached keep working after the share is changed or removed.
(PIN, card and fingerprint slots are different: they live on the lock with
their own schedules, set through `/v1/dev/keyschedule` and `/v1/dev/postkeys`.)
