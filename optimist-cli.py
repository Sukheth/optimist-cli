#!/usr/bin/env python3
"""optimist-cli - control an Optimist (Octolife) split AC from the terminal.

Two transports:
  local  BLE  - Espressif BluFi custom-data frames (needs to be near the AC)
  cloud  MQTT - AWS IoT shadow update (works from anywhere with internet)

Config: ~/.config/optimist-cli/config.json  (see config.example.json)

Usage:
  optimist-cli status
  optimist-cli on | off
  optimist-cli temp 24
  optimist-cli mode cool | dry | fan
  optimist-cli fan 2
  optimist-cli lamp on | off
  optimist-cli swing 6
  optimist-cli sleep 1 | eco 1 | turbo 1
  optimist-cli raw '{"stemp": 25, "fspd": 1}'
  optimist-cli --net temp 24      # force cloud path
  optimist-cli --ble temp 24      # force BLE path

Plain commands use BLE and fall back to cloud if the AC is not in range
(status needs BLE).
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
import time
import uuid
from pathlib import Path

CONFIG_PATH = Path(os.environ.get("OPTIMIST_CLI_CONFIG", "~/.config/optimist-cli/config.json")).expanduser()

FF01 = "0000ff01-0000-1000-8000-00805f9b34fb"
FF02 = "0000ff02-0000-1000-8000-00805f9b34fb"

MODES = {"off": 0, "cool": 1, "dry": 2, "fan": 3}
STATE_KEYS = ("pow", "mode", "fspd", "stemp", "lamp", "vswing", "sleep", "eco", "turbo", "lcmd", "src")


# --------------------------------------------------------------------------- config
def load_config() -> dict:
    p = CONFIG_PATH
    if not p.exists():
        sys.exit(f"config not found: {p}\nCopy config.example.json there and fill it in.")
    cfg = json.loads(p.read_text())
    for k in ("udid", "uat"):
        if not cfg.get(k):
            sys.exit(f"config field '{k}' is required")
    return cfg


def ble_address(cfg: dict) -> str:
    if cfg.get("ble_address"):
        return cfg["ble_address"].upper()
    # On this hardware the BLE address is the Wi-Fi MAC (first half of udid) + 2.
    udid = cfg["udid"].lower()
    if len(udid) != 12:
        sys.exit("set ble_address in config (udid is not a 12-hex MAC)")
    mac = bytes.fromhex(udid)
    return ":".join(f"{b:02X}" for b in mac[:-1] + bytes([(mac[-1] + 2) & 0xFF]))


# --------------------------------------------------------------------------- BLE (BluFi)
def _frame(payload: bytes, seq: int = 0) -> bytes:
    # BluFi: [type][frame_ctrl][seq][len] + payload; 0x4d = custom data
    return bytes([0x4D, 0x00, seq & 0xFF, len(payload) & 0xFF]) + payload


def _encode_state_push(chunks: list[bytes]) -> bytes:
    return b"".join(chunks)


async def ble_command(cfg: dict, fields: dict | None) -> int:
    """fields=None -> status refresh; otherwise send a desired-state object."""
    from bleak import BleakClient, BleakScanner

    addr = ble_address(cfg)
    devs = await BleakScanner.discover(timeout=12)
    dev = next((d for d in devs if d.address.upper() == addr), None)
    if dev is None:
        return 1

    state: dict = {}
    async with BleakClient(dev, timeout=30) as client:
        buf = bytearray()

        def on_notify(_sender, data: bytearray) -> None:
            b = bytes(data)
            if len(b) < 4 or b[0] != 0x4D:  # not a BluFi custom-data frame
                return
            payload = b[4:4 + b[3]]
            if b[1] & 0x10:                  # fragment: 2-byte remaining-length prefix
                buf.clear()
                buf.extend(payload[2:])
            else:
                buf.extend(payload)
                try:
                    state.update(json.loads(bytes(buf).decode("utf-8", "replace")))
                except Exception:
                    pass
                buf.clear()

        await client.start_notify(FF02, on_notify)

        if fields is None:
            msg = {"type": 5, "uat": cfg["uat"]}
        else:
            msg = {"type": 1, "uat": cfg["uat"],
                   "state": {"desired": dict(fields, src="anble", ts=int(time.time() * 1000))}}
        payload = json.dumps(msg, separators=(",", ":")).encode()
        await client.write_gatt_char(FF01, _frame(payload), response=True)
        await asyncio.sleep(3)

    return _report(state)


# --------------------------------------------------------------------------- cloud (AWS IoT shadow)
def cloud_command(cfg: dict, fields: dict | None) -> int:
    if fields is None:
        print("status needs the local BLE path")
        return 2
    aws = cfg.get("aws") or {}
    for k in ("access_key", "secret_key", "broker_endpoint"):
        if not aws.get(k):
            sys.exit("config.aws is required for --net (access_key, secret_key, broker_endpoint)")

    from awscrt.auth import AwsCredentialsProvider
    from awscrt.mqtt import QoS
    from awsiot import mqtt_connection_builder

    creds = AwsCredentialsProvider.new_static(
        access_key_id=aws["access_key"], secret_access_key=aws["secret_key"])
    conn = mqtt_connection_builder.websockets_with_default_aws_signing(
        endpoint=aws["broker_endpoint"], region=aws.get("region", "ap-south-1"),
        credentials_provider=creds, client_id="optimist-cli-" + str(uuid.uuid4()),
        clean_session=True, keep_alive_secs=30)
    conn.connect().result(timeout=15)
    cmd = dict(fields, src="anmq", ts=int(time.time() * 1000))
    body = json.dumps({"state": {"desired": cmd}}, separators=(",", ":"))
    fut, _ = conn.publish(
        topic=f"$aws/things/{cfg['udid']}/shadow/update",
        payload=body, qos=QoS.AT_LEAST_ONCE)
    fut.result(timeout=15)
    conn.disconnect().result(timeout=15)
    print("sent via cloud:", json.dumps(cmd))
    return 0


# --------------------------------------------------------------------------- CLI
def _report(state: dict) -> int:
    if state:
        shown = {k: state[k] for k in STATE_KEYS if k in state}
        print("ok", " ".join(f"{k}={v}" for k, v in shown.items()))
    else:
        print("no state pushed back")
    return 0


def parse_fields(args: list[str]) -> tuple[dict | None, str | None]:
    if not args or args[0] == "status":
        return None, None
    cmd, rest = args[0], args[1:]
    try:
        if cmd == "on":
            return {"pow": 1}, None
        if cmd == "off":
            return {"pow": 0}, None
        if cmd == "temp":
            return {"stemp": int(rest[0])}, None
        if cmd == "mode":
            v = rest[0].lower()
            return {"mode": MODES[v] if v in MODES else int(v)}, None
        if cmd == "fan":
            return {"fspd": int(rest[0])}, None
        if cmd == "lamp":
            return {"lamp": 1 if rest[0].lower() == "on" else 0}, None
        if cmd == "swing":
            return {"vswing": int(rest[0])}, None
        if cmd in ("sleep", "eco", "turbo"):
            return {cmd: int(rest[0])}, None
        if cmd == "raw":
            obj = json.loads(rest[0])
            if not isinstance(obj, dict):
                raise ValueError
            return obj, None
    except (IndexError, ValueError, json.JSONDecodeError):
        return None, "usage"
    return None, "usage"


USAGE = """usage: optimist-cli [--net|--ble] <command>
  status | on | off | temp N | mode off|cool|dry|fan | fan 0-4
  lamp on|off | swing N | sleep 0|1 | eco 0|1 | turbo 0|1 | raw '{json}'"""


def main() -> int:
    args = sys.argv[1:]
    force = None
    if args and args[0] in ("--net", "--ble"):
        force = args[0][2:]
        args = args[1:]
    if args and args[0] in ("-h", "--help", "help"):
        print(__doc__)
        return 0

    fields, err = parse_fields(args)
    if err:
        print(USAGE)
        return 2

    cfg = load_config()
    if force == "net":
        return cloud_command(cfg, fields)
    rc = asyncio.run(ble_command(cfg, fields))
    if rc == 1 and force is None and fields is not None:
        print("AC not reachable over BLE, falling back to cloud...", file=sys.stderr)
        return cloud_command(cfg, fields)
    return rc


if __name__ == "__main__":
    sys.exit(main())
