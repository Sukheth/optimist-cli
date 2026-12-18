# optimist-cli

Unofficial command-line controller for **Optimist** (Octolife Climate Solutions) split ACs
in India, tested on the model whose BLE name is `OLAC_<wifi mac>`. No vendor app, no
vendor cloud dependency required when you are at home (BLE), plus a cloud path (AWS IoT
shadow update) that works from anywhere.

```
ac status
ac on / ac off
ac temp 24
ac mode cool | dry | fan
ac fan 2
ac lamp on
ac swing 6
ac --net temp 24      # force cloud path
```

Two paths are implemented:

| Path | Transport | Works when | Notes |
|---|---|---|---|
| Local | BLE — Espressif BluFi custom data (GATT `0xffff` / `0xff01` / `0xff02`) | within BLE range (~10 m) | fast, no internet needed |
| Cloud | AWS IoT MQTT shadow update (`$aws/things/<udid>/shadow/update`) | anywhere with internet | round trip is a few seconds |

`optimist-cli` uses BLE by default. For non-status commands it falls back to the cloud path
if the AC is not reachable over BLE. `status` requires BLE (`{"type": 5}` refresh).

> Not affiliated with Octolife. For your own device. Reverse-engineered for
> interoperability from the vendor Android app (`in.octolife.optimist`, which bundles the
> IOTFY Cradle SDK + Espressif BluFi client); see [`docs/PROTOCOL.md`](docs/PROTOCOL.md).

## Install

Requires Python 3.10+ and a working Bluetooth stack (BlueZ on Linux, CoreBluetooth on
macOS, WinRT on Windows — whatever [bleak](https://github.com/hbldh/bleak) supports).

```sh
git clone https://github.com/Sukheth/optimist-cli.git
cd optimist-cli
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
```

## Configure

Copy `config.example.json` to `~/.config/optimist-cli/config.json` (or point
`OPTIMIST_CLI_CONFIG` at your own file):

```json
{
  "udid": "90e5b1f13168",
  "ble_address": "90:E5:B1:F1:31:6A",
  "uat": "<your device's uat>",
  "aws": {
    "access_key": "AKIA...",
    "secret_key": "...",
    "broker_endpoint": "xxxxxxxxxxxx-ats.iot.ap-south-1.amazonaws.com",
    "region": "ap-south-1"
  }
}
```

- `udid` — the device id as shown by the vendor API / BLE advertising address
  (`OLAC_<UDID>`), 12 hex chars = the Wi-Fi MAC of the ESP32 module.
- `ble_address` — optional; if omitted it is derived as Wi-Fi MAC + 2 (same radio).
- `uat` — the per-device user access token used by the BLE and UDP control commands.
  It is returned by the vendor cloud as `user_config.uat` (`GET /things?home_id=<id>`).
  See [`docs/PROTOCOL.md`](docs/PROTOCOL.md#getting-uat) for how to get it (phone + OTP
  against the vendor API, exactly like the app logs in).
- `aws` — temporary-looking but apparently long-lived AWS IoT credentials handed out by
  the vendor's `GET /config` endpoint. Needed only for the `--net` cloud path.

## Usage

Run `optimist-cli.py` with the venv python, or add a small wrapper:

```sh
cat > ~/.local/bin/ac <<'EOF'
#!/bin/sh
exec /path/to/optimist-cli/.venv/bin/python /path/to/optimist-cli/optimist-cli.py "$@"
EOF
chmod +x ~/.local/bin/ac
```

```
usage: optimist-cli [--net|--ble] <command>
  status                          push the AC's full state over BLE
  on | off                        power
  temp N                          setpoint °C (16..30 typically)
  mode off|cool|dry|fan           or numeric 0..3
  fan N                           0..4
  lamp on|off                     display light
  swing N                         louver position 0..5, 6 = swing
  sleep 0|1
  eco 0|1
  turbo 0|1
  raw '{"stemp":25,"fspd":1}'     send arbitrary desired-state fields
  --net   force the cloud path
  --ble   force the BLE path
```

Each command prints the state the AC pushed back after applying it, e.g.

```
$ ac temp 24
ok pow=0 mode=1 fspd=2 stemp=24 lamp=1 vswing=6 sleep=0 eco=0 turbo=0 lcmd=stemp src=anble
```

`lcmd` is the last field the unit acted on and `src` tells where it came from
(`anble` = our BLE command, `anmq` = our cloud shadow update, `idu` = indoor-unit
originated state report).

## What is verified on hardware

- BLE: `on`, `off`, `temp`, `mode`, `fan`, `lamp`, `swing` (6), `sleep`/`eco`/`turbo` fields
- BLE state refresh (`status`)
- Cloud shadow update (`--net temp 25` and `--net temp 24` confirmed via BLE state push)
- Field ids match the vendor `model_config` for the AC: `pow`, `mode` (0 off, 1 cool,
  2 dry, 3 fan), `fspd` (0..4), `stemp` (int °C), `lamp`, `vswing`.

## License

MIT — see [LICENSE](LICENSE).
