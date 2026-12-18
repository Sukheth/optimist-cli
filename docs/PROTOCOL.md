# Optimist (Octolife) AC protocol

Reverse-engineered for interoperability from the vendor app
(`in.octolife.optimist` 1.2.14, which bundles the IOTFY Cradle SDK and Espressif's
BluFi Android client) and verified against a real unit. Structure of the vendor app:

- App code: `com.octolife.smart.*`
- Vendor IoT SDK: `com.iotfy.cradle.*` (`data/ble/tasks/*`, `data/mqtt/AwsBrokerManager`,
  `data/api/...`)
- BLE transport: `com.iotfy.espandroidsdk.espressif.BlufiClientImpl` (Espressif BluFi)

Nothing here is a claim about other models or firmware versions.

## 1. BLE transport — Espressif BluFi

GATT (all 16-bit UUIDs, base `0000xxxx-0000-1000-8000-00805f9b34fb`):

| | UUID | |
|---|---|---|
| Service | `0xFFFF` | |
| Write (commands) | `0xFF01` | write with response |
| Notify (events) | `0xFF02` | subscribe, notifications enabled |

Frame format on both characteristics:

```
[type] [frame_ctrl] [seq] [len] [payload ...]     (len = payload length, u8)
```

- `type = (subtype << 2) | pkg_type`. `pkg_type` 1 = data, 0 = control.
  - `0x4d` — data / subtype 19 = **custom data** (JSON payloads; both directions)
  - `0x49` — data / subtype 18 = **error** (device replies `49 04 <seq> 01 <code>` to
    bad writes; `code 00` = frame accepted/OK, non-zero = malformed)
- `frame_ctrl` bits: `0x01` encrypted, `0x02` checksum, `0x04` direction
  (device→app = set, app→device = clear), `0x08` require ack, `0x10` has fragment.
- Device state pushes: first chunk `fc=0x14` (direction + fragment), final chunk
  `fc=0x04`. **No encryption or DH negotiation is used for control/notify** on this
  firmware; plaintext custom data works.
- Fragment rule: a fragmented chunk's payload begins with a 2-byte **remaining total
  length** (u16 little-endian); strip those 2 bytes, concatenate chunk payloads in
  order, the result is UTF-8 JSON.
- `seq` is a per-connection counter starting at 0 (we send incrementing 0,1,2...).
- MTU 23 is fine: BlueZ does ATT long writes, so a ~130-byte BluFi frame can be written
  in one `write_gatt_char(..., response=True)` call.

### JSON messages (custom data)

| Direction | Payload | Meaning |
|---|---|---|
| app→AC | `{"type":7,"uat":U}` | hello / present token (app sends it after connecting) |
| app→AC | `{"type":1,"uat":U,"state":{"desired":{...fields..., "src":"anble", "ts":<epoch ms>}}}` | control |
| app→AC | `{"type":5,"uat":U}` | request status refresh |
| AC→app | state JSON (below) | status report / push after every change |

State report JSON fields:

```
rssi, pow, mode, fspd, stemp, lamp, vswing, sleep, turbo, fault, eco, mute,
service_check, auto_clean, on_timer, off_timer, lcmd, src, ts,
mCoreVer, udid, fv, flv, type
```

- `pow` 0/1, `mode` 0 off / 1 cool / 2 dry / 3 fan, `fspd` 0..4, `stemp` integer °C,
  `lamp` 0/1, `vswing` 0..6 (6 = swing), `sleep`/`eco`/`turbo` 0/1.
- `lcmd` = last field the unit acted on; `src` = source of the state:
  `anble` (BLE command), `anmq` (cloud command), `idu` (indoor unit itself), `anlan`
  (LAN UDP path in the SDK, not working on this unit).
- Every desired object **must** carry `src` and a fresh `ts` (epoch ms) or it is
  silently dropped.
- Wrong/unknown `uat` → device replies `{"type":-1}` (the app then disconnects).

### `uat`

Per-device user access token; the app stores it as `Thing.accessToken` and sends it as
`uat` in every BLE/UDP/shadow message. It is available from the vendor cloud as
`user_config.uat` in the thing record.

## 2. Cloud REST API (IOTFY Cradle on AWS API Gateway)

Base URL: `https://y25yewrc0a.execute-api.ap-south-1.amazonaws.com/dev`
(this is compiled into the app's `BuildConfig.API_URL`).

Every request carries:

```
X-CRADLE-API-VERSION: v0
x-cradle-os-name: android
x-cradle-os-version: v14 (34)          # any Android-like value
x-cradle-app-version: 1.2.14
x-cradle-sdk-version: 20
x-cradle-api-key: abcd                 # hardcoded in the SDK
Content-Type: application/json
```

Missing the `x-cradle-*` headers for the OTP endpoints gives
`400 {"code":"AUTHORIZATION_FAILURE"}`.

### Getting `uat`

Login is phone + OTP (4 digits):

1. `POST /auth/requestOtp`
   ```json
   {"data":{"auth_id":"<10-digit phone>","country_code":"+91"},"reason":3}
   ```
   (`reason` 3 = login; the SDK's `loginWithOtpVia2` flow.)
2. `POST /auth/login`
   ```json
   {"auth_id":"<phone>","country_code":"+91","data":{"via":2,"value":"<OTP>"}}
   ```
   **`via` must be 2** — with `via:0` the server replies `OTP_EXPIRED` even for a fresh
   code. OTP SMS delivery can lag by a few minutes and codes expire; log in immediately.
   Response: `{"access_token": "...", "refresh_token": "...", "token_type": ...,
   "expires_in": ...}`.
3. With `Authorization: Bearer <access_token>`:
   - `GET /user/homes` → `{"homes":[{"id": "...", "name": "Home", ...}]}`
   - `GET /things?home_id=<home id>` → `{"things":[ ... ]}`
     Each thing has `id` (= udid, e.g. `90e5b1f13168`),
     `user_config` JSON string: `{"uat": "...", "name": "...", "ssid": "...", ...}`,
     `state` (latest state JSON), `stack` (wifi ap ssid/password), `model_config`
     (field values, modes, fans), `f_proto`/`mqtt` info.
   - `GET /config` → `{"connection": "<base64>"}` → base64-decodes to
     `{"access_key": "...", "secret_key": "...", "broker_endpoint": "xxxx-ats.iot.ap-south-1.amazonaws.com"}`
     (AWS IoT SigV4 credentials).

## 3. Cloud control — AWS IoT shadow update

The app's `AwsBrokerManager.publish` (non-BLE, non-Wi-Fi path) connects an AWS IoT MQTT
client with the credentials from `GET /config` and publishes:

- **Topic**: `$aws/things/<udid>/shadow/update`
- **Payload**: `{"state":{"desired":{ <field>: <value>, ..., "src":"anmq", "ts":<epoch ms> }}}`

MQTT over WebSocket (`wss`, port 443, region `ap-south-1`), SigV4 with the static
credentials, any client id (`app-<uuid>` in the app). Verified: sending
`{"stemp":24}` / `{"stemp":25}` via the shadow update changes the AC and the BLE state
push shows `lcmd` `stemp`, `src` `anmq`.

Python:

```python
from awscrt.auth import AwsCredentialsProvider
from awscrt.mqtt import QoS
from awsiot import mqtt_connection_builder

creds = AwsCredentialsProvider.new_static(access_key_id=AK, secret_access_key=SK)
conn = mqtt_connection_builder.websockets_with_default_aws_signing(
    endpoint=BROKER_ENDPOINT, region="ap-south-1", credentials_provider=creds,
    client_id="optimist-cli-<uuid>", clean_session=True, keep_alive_secs=30)
conn.connect().result(timeout=15)
fut, _ = conn.publish(topic=f"$aws/things/{udid}/shadow/update",
                      payload=json.dumps({"state": {"desired": {...,"src":"anmq","ts":ts}}}),
                      qos=QoS.AT_LEAST_ONCE)
fut.result(timeout=15)
```

## 4. LAN UDP path (`anlan`) — dead end on this unit

The SDK has a LAN mode: `UDPCommunicationManager` sends to `<device ip>:15951` a
base64 blob = `AES-CBC(PKCS7)` of `IV(16) || json` with key = first 16 bytes of the
AP password (`thing.stack.wifi.password`, NUL-padded), `25` datagrams, `100 ms` apart.
JSON: `{"type":1,"uat":U,"state":{"desired":{...,"src":"anlan"}},"udid":U}`.
Tested against the unit: no state change, no reply, and no device broadcasts seen on
15951 during a 45 s listen. Use BLE or the cloud shadow instead.

## 5. Reversing notes (how this was found)

- APK: vendor app 1.2.14 (`in.octolife.optimist`); APK is pure dex (no native libs).
  Decompile the single dex that carries `com.iotfy.cradle` with jadx:
  `jadx --no-res -d out classes4.dex`, and `jadx --single-class com.octolife.smart.BuildConfig`
  for `API_URL`.
- Grepped decompiled code for `lcmd`/`stemp`/`fspd` → `FeatureId`, `BLEKey`,
  `UpdateStateTask`, `RefreshStateCmdTask`, `ActiveBLEDevice`, `BluFiClientImpl` →
  the framing and JSON schemas above.
- Cloud REST endpoints/headers from `RetrofitModule`, `PreauthInterface`,
  `ThingInterface`, `UserInterface`, and `PreAuthRepo` (OTP login shape, `via=2`).
- AWS IoT flow from `AwsBrokerManager` (`publish` uses shadow update topic, `src=anmq`),
  creds from `/config`.
- Live validation: subscribe to `0xFF02`, send BluFi frames on `0xFF01`, watch the AC's
  own state push (`lcmd`, `src`) to confirm each command.
