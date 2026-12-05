"""J2208-family fitness band raw BLE client.

Protocol recovered from com.elink.fittrackhealth.pro v9.22.3, package
com.example.watch_flutter_plugin.humeBandJ2208 (unobfuscated Kotlin).

GATT profile
    service       0000fff0-0000-1000-8000-00805f9b34fb
    write   fff6  0000fff6-0000-1000-8000-00805f9b34fb
    notify  fff7  0000fff7-0000-1000-8000-00805f9b34fb

Framing
    Fixed 16-byte commands. byte[0] = opcode, bytes[1..14] = args,
    byte[15] = (sum of bytes 0..14) & 0xFF. No encryption, no auth handshake.

Notifications are variable length; multi-sample payloads pack uint16
little-endian values from offset 3.

Only one BLE central can hold the band at a time - close the phone app (or
turn the phone's Bluetooth off) before running this.
"""

from __future__ import annotations

import argparse
import asyncio
import csv
import json
import struct
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

from bleak import BleakClient, BleakScanner

SERVICE = "0000fff0-0000-1000-8000-00805f9b34fb"
CHAR_WRITE = "0000fff6-0000-1000-8000-00805f9b34fb"
CHAR_NOTIFY = "0000fff7-0000-1000-8000-00805f9b34fb"

# DeviceConst opcodes (signed Java bytes converted to unsigned).
OP_SET_TIME = 0x01
OP_GET_BATTERY = 0x13
OP_GET_MAC = 0x22
OP_GET_VERSION = 0x27
OP_MEASUREMENT_WITH_TYPE = 0x28  # StartDeviceMeasurementWithHrv
OP_PPG = 0x39  # getPPG notification
OP_OPEN_PPG = 0x3A  # realtime PPG/PPI sample block
OP_PPG_SENSOR = 0x3B  # GetPpgPPGSensor on/off
OP_GET_TIME = 0x41
OP_OPEN_ECG = 0x99
OP_CLOSE_ECG = 0x98
OP_OPEN_RR_INTERVAL = 0x9B  # also carries realtime PPI notifications
OP_ECG_DATA = 0xAA
OP_PPG_DATA = 0xAB

OPCODE_NAMES = {
    OP_GET_BATTERY: "battery",
    OP_GET_MAC: "mac",
    OP_GET_VERSION: "version",
    OP_MEASUREMENT_WITH_TYPE: "measurement",
    OP_PPG: "ppg_block",
    OP_OPEN_PPG: "ppg_realtime",
    OP_PPG_SENSOR: "ppg_sensor",
    OP_GET_TIME: "time",
    OP_OPEN_ECG: "ecg",
    OP_CLOSE_ECG: "ecg_closed",
    OP_OPEN_RR_INTERVAL: "rr_interval",
    OP_ECG_DATA: "ecg_raw",
    OP_PPG_DATA: "ppg_raw",
    0x12: "factory_reset",
    0x16: "workout_event",
    0x18: "workout_data",
    0x19: "workout",
    0x23: "set_alarm",
    0x25: "set_sedentary",
    0x26: "sedentary",
    0x4B: "step_goal",
    0x57: "alarms",
    0x87: "set_bp_calibration",
    0x88: "bp_calibration",
    0x5C: "sport_history",
}

# Sport types for the 0x19 workout frames (byte 2), from the vendor app's list in capture order.
SPORTS = {
    0x00: "Running",
    0x01: "Cycling",
    0x02: "Badminton",
    0x03: "Football",
    0x04: "Tennis",
    0x05: "Yoga",
    0x06: "Relaxation",
    0x07: "Dancing",
    0x08: "Basketball",
    0x09: "Walking",
    0x0a: "Weightlifting",
    0x0b: "Cricket",
    0x0c: "Hiking",
    0x0d: "Workout",
    0x0e: "Table Tennis",
    0x0f: "Jump Rope",
    0x10: "Sit-ups",
    0x11: "Volleyball",
    0x18: "Handball",
    0x19: "Baseball",
    0x1a: "Field Hockey",
    0x1b: "Fencing",
    0x1d: "Boxing",
    0x1e: "Mixed Martial Arts",
    0x1f: "Wrestling",
    0x20: "Javelin Throw",
    0x22: "Pole Vault",
    0x23: "High Jump",
    0x24: "Rowing",
    0x25: "Sailing",
    0x26: "Rowing (kayak/canoe icon)",
    0x27: "Balance Beam",
    0x28: "Artistic Gymnastics",
    0x29: "Long Jump",
    0x2a: "Shot Put",
    0x2b: "Hammer Throw",
    0x2c: "Trampoline",
    0x2d: "Rings",
    0x2e: "Pommel Horse",
    0x2f: "Horizontal Bar",
    0x30: "Triathlon",
    0x31: "Bowling",
    0x32: "Skiing",
    0x33: "Ice Skating",
    0x34: "Treadmill",
    0x35: "Spinning",
}


# Opcodes `send` refuses unless --allow-destructive is given.
DESTRUCTIVE_OPCODES = {
    0x12: "12 00 factory reset (wipes steps, sleep, HR, HRV, temperature, SpO2 and totals history); 12 01 powers the band off",
}

DAY_NAMES = ["Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"]  # bit 0 = Sunday
ALARM_TYPES = {1: "default", 2: "take medicine", 3: "drink water", 4: "smart alarm (JC Wear)"}


def days_label(mask: int) -> str:
    """Day-of-week bitmask used by alarms and the sedentary alert (bit 0 = Sunday)."""
    mask &= 0x7F
    if mask == 0x7F:
        return "every day"
    if mask == 0x3E:
        return "Mon-Fri"
    return " ".join(n for i, n in enumerate(DAY_NAMES) if mask & (1 << i)) or "never"


def decode_sedentary(data: bytes) -> dict | None:
    """0x26 read / 0x25 write: [start HH MM BCD][end HH MM BCD][days][cycle min][min steps][enable]."""
    if len(data) < 9 or data[0] not in (0x25, 0x26) or data[1] == 0xFF:
        return None
    return {
        "window": f"{unbcd(data[1]):02d}:{unbcd(data[2]):02d}-{unbcd(data[3]):02d}:{unbcd(data[4]):02d}",
        "days": days_label(data[5]),
        "cycle_min": data[6],
        "min_steps": data[7],
        "enabled": bool(data[8]),
    }


def decode_alarms(data: bytes) -> list[dict] | None:
    """0x57 read: one 41-byte page per alarm; a bare `57 ff` means no alarm is stored."""
    if len(data) < 2 or data[0] != 0x57:
        return None
    if data[1] == 0xFF:
        return []
    out = []
    for i in range(0, len(data) - 9, 41):
        page = data[i:i + 41]
        if len(page) < 10 or page[0] != 0x57:
            break
        out.append({
            "slot": page[4],
            "enabled": bool(page[5]),
            "type": ALARM_TYPES.get(page[6], f"type {page[6]}"),
            "time": f"{unbcd(page[7]):02d}:{unbcd(page[8]):02d}",
            "days": days_label(page[9]),
            "extra": page[10],            # 30 on a smart alarm, else 0
        })
    return out


def decode_workout_data(data: bytes) -> dict | None:
    """0x18 reply to a 0x17 poll (20 bytes). Layout from one 4-minute walk; units unconfirmed."""
    if len(data) < 20 or data[0] != 0x18 or data[1] == 0xFF:
        return None
    return {
        "hr": data[1],                      # 0 until the optical sensor locks (~18 s)
        "steps": int.from_bytes(data[2:6], "little"),
        "float_a": round(struct.unpack("<f", data[6:10])[0], 4),    # climbs 1.0, 2.0, 3.0 ...; kcal?
        "elapsed_s": int.from_bytes(data[10:14], "little"),
        "float_b": round(struct.unpack("<f", data[14:18])[0], 5),   # distance (km)?
    }


def decode_sport_records(data: bytes) -> list[dict] | None:
    """0x5C reply: 3 header bytes, then 22-byte workout records, then `5c ff`.

    Record: [date yy mm dd BCD][time HH MM SS BCD][sport][max HR][duration s u16]
            [steps u32][calories float32][4 bytes, 0 in the one record seen].
    """
    if len(data) < 5 or data[0] != 0x5C:
        return None
    out = []
    off = 3
    while off + 22 <= len(data) - 2:
        r = data[off:off + 22]
        y, mo, d, hh, mi, ss = (unbcd(b) for b in r[:6])
        out.append({
            "start": f"20{y:02d}-{mo:02d}-{d:02d} {hh:02d}:{mi:02d}:{ss:02d}",
            "sport": SPORTS.get(r[6], f"0x{r[6]:02x}"),
            "max_hr": r[7],
            "duration_s": u16le(r, 8),
            "steps": u32le(r, 10),
            "calories": round(struct.unpack("<f", r[14:18])[0], 3),
            "tail": r[18:22].hex(),
        })
        off += 22
    return out


def decode_bp_calibration(data: bytes) -> dict | None:
    """0x88 reply / 0x87 write: [dia-10][dia+10][sys-10][sys+10]; shown as the centre reading."""
    if len(data) < 5 or data[0] not in (0x87, 0x88):
        return None
    dlo, dhi, slo, shi = data[1:5]
    if dhi - dlo != 20 or shi - slo != 20:
        return None
    return {"systolic": slo + 10, "diastolic": dlo + 10}


def decode_step_goal(data: bytes) -> dict | None:
    """0x4B read: [steps u32][exercise u16][distance u16][calories u16][sleep u16]."""
    if len(data) < 13 or data[0] != 0x4B or data[1] == 0xFF:
        return None
    return {
        "steps": u32le(data, 1),
        "exercise": u16le(data, 5),
        "distance": u16le(data, 7),
        "calories": u16le(data, 9),
        "sleep": u16le(data, 11),
    }


# History download: opcode, record stride, and how to read fields from +9.
# All record types share a BCD datetime at offset +3..+8 within the record.
# Strides come from the per-type parsers in ResolveUtil.java.
HISTORY = {
    # Daily totals: date-only, no time, so the BCD date sits at +2..+4.
    "total":     {"op": 0x51, "stride": 26, "fields": "totals", "date_only": True},
    "steps":     {"op": 0x52, "stride": 25, "fields": "steps"},
    "sleep":     {"op": 0x53, "stride": 34, "fields": "sleep"},
    # 0x55 is the populated HR history on V2 firmware (one sample / 10 min).
    # 0x54 "dynamic HR" answers 54 ff - empty - on this unit.
    "hr":        {"op": 0x55, "stride": 10, "fields": "u8"},
    "hr_dynamic": {"op": 0x54, "stride": 24, "fields": "hr15"},
    "hrv":       {"op": 0x56, "stride": 15, "fields": "hrv"},
    "sport":     {"op": 0x5C, "stride": 25, "fields": None},
    "spo2":      {"op": 0x60, "stride": 10, "fields": "u8"},
    "temp":      {"op": 0x62, "stride": 11, "fields": "u16x0.1"},
    "temp_axil": {"op": 0x65, "stride": 11, "fields": "u16x0.1"},
    "spo2_auto": {"op": 0x66, "stride": 10, "fields": "u8"},
    # Pulse-to-pulse (RR) intervals in ms. Variable record length: see parse_ppi.
    "ppi":       {"op": 0x63, "stride": 0, "fields": "ppi"},
}

MODE_START = 0
MODE_CONTINUE = 2
CONTINUE_EVERY = 50  # HumeBandAdapter re-requests after 50 packets


def bcd(value: int) -> int:
    """ResolveUtil.getTimeValue: parses the decimal digits as hex, i.e. BCD."""
    return int(str(value), 16)


def unbcd(byte: int) -> int:
    return ((byte >> 4) & 0x0F) * 10 + (byte & 0x0F)


def record_datetime(rec: bytes, date_only: bool = False, minutes_only: bool = False) -> str | None:
    """BCD timestamp inside a history record.

    Normal records carry yy.mm.dd HH:MM:SS at +3..+8. Daily-total records
    (0x51) are date-only and sit at +2..+4. Sleep blocks (0x53) carry only
    yy.mm.dd HH:MM at +3..+7; byte +8 is not a second (minutes_only=True).
    """
    if date_only:
        if len(rec) < 5:
            return None
        yy, mm, dd = (unbcd(b) for b in rec[2:5])
        hh = mi = ss = 0
    else:
        if len(rec) < 9:
            return None
        yy, mm, dd, hh, mi, ss = (unbcd(b) for b in rec[3:9])
        if minutes_only:
            ss = 0
    if not (1 <= mm <= 12 and 1 <= dd <= 31 and hh < 24 and mi < 60 and ss < 60):
        return None
    if date_only:
        return f"20{yy:02d}-{mm:02d}-{dd:02d}"
    if minutes_only:
        return f"20{yy:02d}-{mm:02d}-{dd:02d}T{hh:02d}:{mi:02d}"
    return f"20{yy:02d}-{mm:02d}-{dd:02d}T{hh:02d}:{mi:02d}:{ss:02d}"


def frame(opcode: int, *args: int) -> bytes:
    """Build a 16-byte command packet with the trailing sum checksum."""
    pkt = bytearray(16)
    pkt[0] = opcode & 0xFF
    for i, value in enumerate(args, start=1):
        pkt[i] = value & 0xFF
    pkt[15] = sum(pkt[:15]) & 0xFF
    return bytes(pkt)


def u16le(data: bytes, offset: int) -> int:
    """Mirror of ResolveUtil.getValue(b,0) + getValue(b,1)."""
    return data[offset] | (data[offset + 1] << 8)


def samples_from(data: bytes, offset: int = 3) -> list[int]:
    """Unpack uint16 LE samples, as ResolveUtil.getDoublePPGData does."""
    body = data[offset:]
    return [u16le(body, i * 2) for i in range(len(body) // 2)]


def decode(data: bytes) -> dict:
    """Best-effort decode of a notification. Raw hex is always retained."""
    out = {
        "ts": datetime.now(timezone.utc).isoformat(),
        "hex": data.hex(),
        "len": len(data),
    }
    if not data:
        return out
    op = data[0]
    out["opcode"] = f"0x{op:02x}"
    out["kind"] = OPCODE_NAMES.get(op, "unknown")

    if op == OP_OPEN_RR_INTERVAL and len(data) >= 3:
        # BleSDK.DataParsingWithData: b2 == -101 -> realtimePPGData, PPI value
        out["ppi_ms"] = u16le(data, 1)
    elif op == OP_OPEN_PPG and len(data) > 3:
        # case 58 -> realtimePPIData, getDoublePPGData(bArr[3:])
        out["samples"] = samples_from(data, 3)
    elif op == OP_PPG and len(data) > 3:
        # case 57 -> ResolveUtil.getPPG
        out["channel"] = data[1]
        out["samples"] = samples_from(data, 3)
    elif op in (OP_ECG_DATA, OP_PPG_DATA):
        # Passed through to the listener untouched by the app.
        out["samples"] = samples_from(data, 3)
    elif op == OP_GET_BATTERY and len(data) >= 2:
        out["battery_pct"] = data[1]
    elif op == OP_MEASUREMENT_WITH_TYPE and len(data) >= 10:
        # BleSDK case 40: [1]=type, [2]=HR, [3]=SpO2, [4]=HRV, [5]=stress,
        # [6]=systolic, [7]=diastolic, [8..9]=temp*0.1 (uint16 LE)
        out["measure_type"] = {1: "hrv", 2: "heart", 3: "spo2", 4: "temp"}.get(
            data[1], f"0x{data[1]:02x}"
        )
        out["hr"] = data[2]
        out["spo2"] = data[3]
        out["hrv"] = data[4]
        out["stress"] = data[5]
        out["bp_sys"] = data[6]
        out["bp_dia"] = data[7]
        out["temp_c"] = round(u16le(data, 8) * 0.1, 1)
    elif op == OP_GET_VERSION and len(data) >= 3:
        out["version_bytes"] = list(data[1:11])
    elif op in (0x25, 0x26):
        sed = decode_sedentary(data)
        if sed:
            out["sedentary"] = sed
    elif op == 0x57:
        out["alarms"] = decode_alarms(data)
    elif op == 0x18:
        wk = decode_workout_data(data)
        if wk:
            out["workout"] = wk
    elif op == 0x5C and data[1] != 0xFF:
        rec = decode_sport_records(data)
        if rec:
            out["sport_records"] = rec
    elif op in (0x87, 0x88):
        bp = decode_bp_calibration(data)
        if bp:
            out["bp_calibration"] = bp
    elif op == 0x4B:
        goal = decode_step_goal(data)
        if goal:
            out["goals"] = goal
    if len(data) >= 2 and data[1] == 0xFF:
        # `57 ff` is the band's "no alarms stored", not a refusal.
        out["empty" if op == 0x57 else "rejected"] = True
    return out


async def cmd_scan(args) -> int:
    print(f"scanning {args.seconds}s ...")
    devices = await BleakScanner.discover(timeout=args.seconds, return_adv=True)
    rows = []
    for dev, adv in devices.values():
        uuids = [u.lower() for u in (adv.service_uuids or [])]
        match = SERVICE in uuids
        rows.append((adv.rssi, dev.address, adv.local_name or dev.name or "?", match, uuids))
    rows.sort(key=lambda r: (not r[3], -(r[0] or -999)))
    print(f"{'RSSI':>5}  {'ADDRESS':<18} {'NAME':<24} MATCH")
    for rssi, addr, name, match, uuids in rows:
        flag = "<-- fff0 service" if match else ""
        print(f"{rssi:>5}  {addr:<18} {name[:24]:<24} {flag}")
    if not any(r[3] for r in rows):
        print(
            "\nNo device advertised the fff0 service. Many bands only expose it "
            "after connecting - try 'probe' against the most likely address."
        )
    return 0


async def cmd_probe(args) -> int:
    """Connect and dump the full GATT tree."""
    async with BleakClient(args.address, timeout=args.timeout) as client:
        print(f"connected: {client.address}\n")
        for service in client.services:
            print(f"service {service.uuid}  ({service.description})")
            for ch in service.characteristics:
                props = ",".join(ch.properties)
                print(f"  char {ch.uuid}  [{props}]")
                for d in ch.descriptors:
                    print(f"    desc {d.uuid}")
    return 0


class Session:
    def __init__(self, client: BleakClient, jsonl: Path | None):
        self.client = client
        self.jsonl = jsonl.open("w", encoding="utf-8") if jsonl else None
        self.records: list[dict] = []
        self._write_char = None
        self.quiet = False
        self.on_packet = None

    async def setup(self):
        svc = self.client.services.get_service(SERVICE)
        if svc is None:
            raise RuntimeError(
                f"service {SERVICE} not found on this device - is it the right band?"
            )
        self._write_char = svc.get_characteristic(CHAR_WRITE)
        if self._write_char is None:
            raise RuntimeError(f"write characteristic {CHAR_WRITE} not found")
        await self.client.start_notify(CHAR_NOTIFY, self._on_notify)

    def _on_notify(self, _char, data: bytearray):
        raw = bytes(data)
        rec = decode(raw)
        self.records.append(rec)
        if self.jsonl:
            self.jsonl.write(json.dumps(rec) + "\n")
            self.jsonl.flush()
        if self.on_packet:
            self.on_packet(raw)
        if self.quiet:
            return
        skip = {"ts", "hex", "len", "opcode", "kind", "samples"}
        bits = [f"{k}={v}" for k, v in rec.items() if k not in skip]
        n = len(rec.get("samples", []))
        if n:
            bits.insert(0, f"samples={n}:{rec['samples'][:6]}")
        extra = ("  " + " ".join(bits)) if bits else ""
        print(f"  <- {rec['kind']:<14} {rec['hex']}{extra}")

    async def send(self, name: str, packet: bytes, wait: float = 0.4):
        if not self.quiet:
            print(f"  -> {name:<14} {packet.hex()}")
        # The app writes without response on fff6; fall back if unsupported.
        no_resp = "write-without-response" in self._write_char.properties
        await self.client.write_gatt_char(self._write_char, packet, response=not no_resp)
        await asyncio.sleep(wait)

    def close(self):
        if self.jsonl:
            self.jsonl.close()


async def cmd_info(args) -> int:
    async with BleakClient(args.address, timeout=args.timeout) as client:
        print(f"connected: {client.address}")
        s = Session(client, None)
        await s.setup()
        await s.send("get_version", frame(OP_GET_VERSION))
        await s.send("get_battery", frame(OP_GET_BATTERY))
        await s.send("get_mac", frame(OP_GET_MAC))
        await s.send("get_time", frame(OP_GET_TIME))
        await asyncio.sleep(1.5)
        await client.stop_notify(CHAR_NOTIFY)
        s.close()
    return 0


async def cmd_ppg(args) -> int:
    out_dir = Path(args.out).parent
    out_dir.mkdir(parents=True, exist_ok=True)
    jsonl = Path(args.out).with_suffix(".jsonl")

    async with BleakClient(args.address, timeout=args.timeout) as client:
        print(f"connected: {client.address}")
        s = Session(client, jsonl)
        await s.setup()

        print("\nenabling sensor:")
        # StartDeviceMeasurementWithHrv(start=1, openPPG=1, openPPI=1)
        await s.send("measure+ppg", frame(OP_MEASUREMENT_WITH_TYPE, 1, 1, 1, 1), wait=1.0)
        if args.ecg:
            await s.send("open_ecg_ppg", frame(OP_OPEN_ECG, 1), wait=1.0)

        # 0x3a is request/response, not a push stream: each poll returns one
        # block of ~76 uint16 samples, so poll continuously for the duration.
        print(f"\npolling 0x3a every {args.interval}s for {args.seconds}s")
        print("(wear the band on the wrist, snug, and keep still)\n")
        deadline = time.monotonic() + args.seconds
        polls = 0
        while time.monotonic() < deadline:
            await s.send(f"poll#{polls}", frame(OP_OPEN_PPG, 1), wait=args.interval)
            polls += 1

        print("\nstopping:")
        await s.send("measure_stop", frame(OP_MEASUREMENT_WITH_TYPE, 1, 0, 0, 0))
        if args.ecg:
            await s.send("close_ecg_ppg", frame(OP_CLOSE_ECG))
        await client.stop_notify(CHAR_NOTIFY)
        s.close()

    _write_csv(s.records, Path(args.out))
    return 0


def _write_csv(records: list[dict], path: Path):
    total = 0
    with path.open("w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["ts", "kind", "opcode", "index", "value"])
        for rec in records:
            for i, v in enumerate(rec.get("samples", [])):
                w.writerow([rec["ts"], rec["kind"], rec["opcode"], i, v])
                total += 1
            if "ppi_ms" in rec:
                w.writerow([rec["ts"], "ppi", rec["opcode"], 0, rec["ppi_ms"]])
                total += 1
    kinds = {}
    for rec in records:
        kinds[rec.get("kind", "?")] = kinds.get(rec.get("kind", "?"), 0) + 1
    print(f"\n{len(records)} notifications, {total} data points -> {path}")
    print(f"raw log -> {path.with_suffix('.jsonl')}")
    for k, n in sorted(kinds.items(), key=lambda x: -x[1]):
        print(f"  {k:<16} {n}")


def u32le(data: bytes, offset: int) -> int:
    return int.from_bytes(data[offset : offset + 4], "little")


def totals_stride(n: int) -> int:
    """ResolveUtil.getStepCount: daily-total records are 26 or 27 bytes,
    inferred from the packet length."""
    if n != 2:
        if n % 26 == 0:
            return 26
        if n % 27 == 0:
            return 27
        if (n - 2) % 26 == 0:
            return 26
    return 27


# Derived from sleep architecture, then cross-checked against the vendor app's
# sleep screen for a full night (stage totals agree within a few minutes).
# See PROTOCOL.md.
SLEEP_STAGES = {1: "deep", 2: "light", 3: "rem", 5: "awake"}


def parse_sleep_packet(data: bytes) -> list[dict] | None:
    """ResolveUtil.getSleepData single-block form (130 bytes after the
    terminator is stripped): [9] = count, then one stage byte per minute.
    Returns None if this packet is the stride-34 form instead.
    """
    if len(data) != 130 or len(data) < 10:
        return None
    count = data[9]
    stages = list(data[10 : 10 + count])
    mins = {name: 0 for name in ("deep", "light", "rem", "awake")}
    other = 0
    for v in stages:
        name = SLEEP_STAGES.get(v)
        if name:
            mins[name] += 1
        else:
            # Occasionally the first byte after the count is not a stage code
            # (seen: 0x09, 0x1e, 0x1f). Meaning unknown; kept out of the totals.
            other += 1
    return [{
        # Bytes +3..+7 are yy mm dd HH MM; +8 is not seconds.
        "device_time": record_datetime(data, minutes_only=True),
        "raw": data.hex(),
        "unit_minutes": 1,
        "header_byte8": data[8],
        "count": count,
        "non_stage_bytes": other,
        **{f"{k}_min": v for k, v in mins.items()},
        "stages": stages,
    }]


def parse_ppi(data: bytes) -> list[dict]:
    """0x63 pulse-interval records: [0]=0x63 [1..2]=record index, [3..8]=BCD
    time, [9],[10]=header (meaning unknown), then u16 LE intervals in ms from
    +11; 0 marks unused slots.

    Record length is not fixed: the SDK says 123 bytes (56 intervals) but a
    JCVitalPro/J2208A on firmware 0.6.6.8 sends 115 (52 intervals). Boundaries
    are therefore found from the headers: the next record starts at the next
    `63 <index+1> 00 <valid BCD time>`.
    """
    def is_header(p: int, idx: int) -> bool:
        return (p + 9 <= len(data) and data[p] == 0x63 and data[p + 1] == idx
                and data[p + 2] == 0 and record_datetime(data[p : p + 9]) is not None)

    out, start = [], 0
    while len(data) - start >= 11:
        index = data[start + 1]
        nxt = start + 11
        while nxt + 9 <= len(data) and not is_header(nxt, (index + 1) & 0xFF):
            nxt += 1
        end = nxt if nxt + 9 <= len(data) else min(len(data), start + 11 + 2 * 56)
        rec = data[start:end]
        iv = []
        for i in range(11, len(rec) - 1, 2):
            v = u16le(rec, i)
            if v == 0 or len(iv) >= 56:
                break
            iv.append(v)
        out.append({
            "device_time": record_datetime(rec), "raw": rec.hex(), "index": index,
            "header9": rec[9], "header10": rec[10], "n": len(iv),
            "intervals_ms": iv,
        })
        if end >= len(data):
            break
        start = end
    return out


def parse_records(
    data: bytes, stride: int, fields: str | None, date_only: bool = False
) -> list[dict]:
    """Split a history notification into records, mirroring ResolveUtil."""
    if stride <= 0:
        return []
    out = []
    for i in range(len(data) // stride):
        rec = data[i * stride : (i + 1) * stride]
        row: dict = {"device_time": record_datetime(rec, date_only), "raw": rec.hex()}
        if fields == "totals" and len(rec) >= 26:
            # ResolveUtil.getTotalStepData. Goal is u8 at stride 26, u16 at 27.
            row["steps"] = u32le(rec, 5)
            row["exercise"] = u32le(rec, 9)  # app calls this minutes; looks like seconds
            row["distance_km"] = round(u32le(rec, 13) / 100.0, 2)
            row["calories_kcal"] = round(u32le(rec, 17) / 100.0, 2)
            row["goal"] = rec[21] if stride == 26 else u16le(rec, 21)
            row["active_minutes"] = u32le(rec, stride - 4)
            out.append(row)
            continue
        if fields == "steps" and len(rec) >= 25:
            # ResolveUtil.getDetailData, stride 25.
            row["steps"] = u16le(rec, 9)
            row["calories_kcal"] = round(u16le(rec, 11) / 100.0, 2)
            row["distance_km"] = round(u16le(rec, 13) / 100.0, 2)
            row["step_series"] = list(rec[15:25])  # 10 sub-interval step counts
            out.append(row)
            continue
        if len(rec) < 10:
            out.append(row)
            continue
        if fields == "u8":
            row["value"] = rec[9]
        elif fields == "u16x0.1":
            if len(rec) >= 11:
                row["value"] = round(u16le(rec, 9) * 0.1, 1)
        elif fields == "hr15":
            # +9..+23: 15 consecutive heart-rate bytes. Sampling interval
            # is not stated anywhere in the app - do not assume 1/minute.
            row["hr_series"] = list(rec[9:24])
        elif fields == "hrv":
            if len(rec) >= 15:
                row["hrv"] = rec[9]
                row["vascular_aging"] = rec[10]
                row["hr"] = rec[11]
                row["stress"] = rec[12]
                row["bp_sys"] = rec[13]
                row["bp_dia"] = rec[14]
        out.append(row)
    return out


async def cmd_history(args) -> int:
    spec = HISTORY[args.type]
    op, stride, fields = spec["op"], spec["stride"], spec.get("fields")

    # An all-zero date means "everything you have"; a date restricts the range.
    if args.since is None:
        when, date_args = None, []
    else:
        when = datetime.fromisoformat(args.since)
        date_args = [bcd(when.year % 100), bcd(when.month), bcd(when.day)]
        if not spec.get("date_only"):
            date_args += [bcd(when.hour), bcd(when.minute), bcd(when.second)]

    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)

    async with BleakClient(args.address, timeout=args.timeout) as client:
        print(f"connected: {client.address}")
        s = Session(client, out_path.with_suffix(".jsonl"))
        s.quiet = True
        await s.setup()

        done = asyncio.Event()
        packets: list[bytes] = []
        state = {"count": 0, "last_rx": time.monotonic(), "continues": 0}

        def on_packet(data: bytes):
            if not data or data[0] != op:
                return
            state["last_rx"] = time.monotonic()
            # Terminator is the byte pair <opcode> FF. Usually a standalone
            # 2-byte packet, but 0x51 appends it to the final data packet, so
            # match the pair rather than the packet length.
            if data[-2:] == bytes([op, 0xFF]):
                done.set()
                if len(data) == 2:
                    return
                data = data[:-2]
            packets.append(data)
            state["count"] += 1
            if state["count"] % CONTINUE_EVERY == 0:
                asyncio.get_running_loop().create_task(ask_continue())

        async def ask_continue():
            state["continues"] += 1
            state["last_rx"] = time.monotonic()
            await s.send("continue", frame(op, MODE_CONTINUE), wait=0)

        s.on_packet = on_packet

        scope = "all stored data" if when is None else f"from {when:%Y-%m-%d %H:%M:%S}"
        print(f"requesting {args.type} (0x{op:02x}), {scope}")
        # [1]=mode, [2..3]=0, [4..9]=BCD date/time
        await s.send("start", frame(op, MODE_START, 0, 0, *date_args), wait=0)

        # The band streams a burst then waits to be prompted. The app prompts
        # every 50 packets; that alone stalls on smaller bursts, so also prompt
        # whenever the stream goes quiet for --idle seconds.
        deadline = time.monotonic() + args.seconds
        finished = False
        while time.monotonic() < deadline:
            try:
                await asyncio.wait_for(done.wait(), timeout=0.25)
                finished = True
                break
            except asyncio.TimeoutError:
                pass
            if time.monotonic() - state["last_rx"] > args.idle:
                await ask_continue()

        if finished:
            print(f"end-of-data terminator received "
                  f"({state['continues']} continue prompts)")
        else:
            print(f"TIMED OUT after {args.seconds}s with no terminator - "
                  f"data may be incomplete")

        await client.stop_notify(CHAR_NOTIFY)
        s.close()

    rows = []
    if fields == "ppi":
        # Records can straddle notifications, so parse the concatenated stream.
        rows.extend(parse_ppi(b"".join(packets)))
    for pkt in ([] if fields == "ppi" else packets):
        if fields == "sleep":
            block = parse_sleep_packet(pkt)
            if block is not None:
                rows.extend(block)
                continue
        st = totals_stride(len(pkt)) if fields == "totals" else stride
        rows.extend(parse_records(pkt, st, fields, spec.get("date_only", False)))
    dated = [r for r in rows if r.get("device_time")]

    keys, seen = [], set()
    for r in rows:
        for k in r:
            if k not in seen:
                seen.add(k)
                keys.append(k)
    with out_path.open("w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=keys)
        w.writeheader()
        for r in rows:
            w.writerow({k: (json.dumps(v) if isinstance(v, list) else v)
                        for k, v in r.items()})

    print(f"\n{len(packets)} packets -> {len(rows)} records "
          f"({len(dated)} with a valid timestamp)")
    if dated:
        print(f"  range: {min(r['device_time'] for r in dated)} .. "
              f"{max(r['device_time'] for r in dated)}")
    print(f"  csv  -> {out_path}")
    print(f"  raw  -> {out_path.with_suffix('.jsonl')}")
    if stride == 0 and fields != "ppi":
        print("  (no stride known for this type - inspect the raw hex)")
    return 0


MEASURE_TYPES = {"hrv": 1, "heart": 2, "spo2": 3, "temp": 4}

# Automatic background monitoring. This is what sets the interval at which the
# band logs to its own history, independently of any BLE connection.
OP_SET_AUTO = 0x2A
OP_GET_AUTO = 0x2B
AUTO_METRICS = {"hr": 1, "spo2": 2, "temp": 3, "hrv": 4}
AUTO_METRIC_NAMES = {v: k for k, v in AUTO_METRICS.items()}


def decode_auto(data: bytes) -> dict | None:
    """Parse a 0x2B automatic-monitoring settings reply.

    2b 02 0000 2359 ff 0a00 01
       |  |    |    |  |    metric
       |  |    |    |  interval, u16 LE minutes
       |  |    |    weekday bitmask
       |  |    window end, BCD HH MM
       |  window start, BCD HH MM
       enabled (2 = on, 0 = off)
    """
    if len(data) < 10 or data[0] != OP_GET_AUTO:
        return None
    return {
        "metric": AUTO_METRIC_NAMES.get(data[9], f"0x{data[9]:02x}"),
        "enabled": data[1] == 2,
        "window": f"{unbcd(data[2]):02d}:{unbcd(data[3]):02d}"
                  f"-{unbcd(data[4]):02d}:{unbcd(data[5]):02d}",
        "days_mask": f"0x{data[6]:02x}",
        "interval_min": u16le(data, 7),
    }


def frame_set_auto(metric: int, interval: int, enabled: bool = True) -> bytes:
    """BleSDK.SetAutomatic - full-day window, all days."""
    return frame(
        OP_SET_AUTO,
        2 if enabled else 0,
        0x00, 0x00,        # window start 00:00 (BCD)
        0x23, 0x59,        # window end 23:59 (BCD)
        0xFF,              # every day
        interval & 0xFF, (interval >> 8) & 0xFF,
        metric,
    )


async def cmd_auto(args) -> int:
    async with BleakClient(args.address, timeout=args.timeout) as client:
        print(f"connected: {client.address}")
        s = Session(client, None)
        s.quiet = True
        await s.setup()
        seen: dict[str, dict] = {}

        def on_packet(data: bytes):
            info = decode_auto(data)
            if info:
                seen[info["metric"]] = info

        s.on_packet = on_packet

        if args.set:
            metric = AUTO_METRICS[args.set]
            print(f"setting {args.set} interval to {args.interval} min")
            await s.send("set", frame_set_auto(metric, args.interval), wait=1.0)

        for name, code in AUTO_METRICS.items():
            await s.send(f"get {name}", frame(OP_GET_AUTO, code), wait=0.6)
        await asyncio.sleep(1.0)
        await client.stop_notify(CHAR_NOTIFY)
        s.close()

    print(f"\n{'metric':<8}{'enabled':<9}{'interval':<10}{'window':<14}days")
    for name in AUTO_METRICS:
        i = seen.get(name)
        if not i:
            print(f"{name:<8}(no reply)")
            continue
        print(f"{name:<8}{str(i['enabled']):<9}{str(i['interval_min'])+' min':<10}"
              f"{i['window']:<14}{i['days_mask']}")
    return 0


async def cmd_live(args) -> int:
    """Stream live measurements. StartDeviceMeasurementWithType(type, on).

    type 2 (heart) pushes a fresh reading about twice a second.
    """
    mtype = MEASURE_TYPES[args.type]
    out_path = Path(args.out) if args.out else None
    if out_path:
        out_path.parent.mkdir(parents=True, exist_ok=True)

    async with BleakClient(args.address, timeout=args.timeout) as client:
        print(f"connected: {client.address}")
        s = Session(client, out_path.with_suffix(".jsonl") if out_path else None)
        s.quiet = True
        await s.setup()

        rows: list[dict] = []

        def on_packet(data: bytes):
            if not data or data[0] != OP_MEASUREMENT_WITH_TYPE or len(data) < 10:
                return
            rec = decode(data)
            rows.append(rec)
            live = {k: rec[k] for k in ("hr", "spo2", "hrv", "stress",
                                        "bp_sys", "bp_dia", "temp_c")
                    if rec.get(k)}
            stamp = rec["ts"][11:19]
            print(f"  {stamp}  " + "  ".join(f"{k}={v}" for k, v in live.items()))

        s.on_packet = on_packet

        print(f"starting {args.type} measurement for {args.seconds}s\n")
        await s.send("start", frame(OP_MEASUREMENT_WITH_TYPE, mtype, 1), wait=0)
        await asyncio.sleep(args.seconds)
        await s.send("stop", frame(OP_MEASUREMENT_WITH_TYPE, mtype, 0), wait=0.5)
        await client.stop_notify(CHAR_NOTIFY)
        s.close()

    if out_path and rows:
        keys = ["ts", "hr", "spo2", "hrv", "stress", "bp_sys", "bp_dia", "temp_c"]
        with out_path.open("w", newline="", encoding="utf-8") as fh:
            w = csv.DictWriter(fh, fieldnames=keys, extrasaction="ignore")
            w.writeheader()
            w.writerows(rows)
        print(f"\n{len(rows)} readings -> {out_path}")
    else:
        print(f"\n{len(rows)} readings")
    return 0


async def cmd_send(args) -> int:
    """Send arbitrary 16-byte commands and log whatever comes back.

    Each --cmd is 'opcode[:arg1,arg2,...]' in hex or decimal, e.g.
        --cmd 0x99:1,0,64,0   --cmd 0x71   --cmd 0x39:1
    """

    def parse(spec: str) -> tuple[str, bytes]:
        head, _, tail = spec.partition(":")
        op = int(head, 0)
        vals = [int(v, 0) for v in tail.split(",") if v.strip()] if tail else []
        return spec, frame(op, *vals)

    cmds = [parse(spec) for spec in args.cmd]
    for label, pkt in cmds:
        why = DESTRUCTIVE_OPCODES.get(pkt[0])
        if why and not args.allow_destructive:
            print(f"refusing {label!r}: opcode 0x{pkt[0]:02x} is {why}.\n"
                  "Re-run with --allow-destructive if you really mean it.")
            return 2
    async with BleakClient(args.address, timeout=args.timeout) as client:
        print(f"connected: {client.address}")
        s = Session(client, Path(args.out) if args.out else None)
        await s.setup()
        for label, pkt in cmds:
            await s.send(label, pkt, wait=args.gap)
        print(f"\nlistening a further {args.seconds}s ...")
        await asyncio.sleep(args.seconds)
        await client.stop_notify(CHAR_NOTIFY)
        s.close()
        kinds = {}
        for rec in s.records:
            kinds[rec.get("kind", "?")] = kinds.get(rec.get("kind", "?"), 0) + 1
        print(f"\n{len(s.records)} notifications")
        for k, n in sorted(kinds.items(), key=lambda x: -x[1]):
            print(f"  {k:<16} {n}")
    return 0


async def cmd_workout(args) -> int:
    """Start a workout on the band, poll it, then stop it - no vendor app.

    Frames (inferred from a vendor-app capture): 19 01 <sport> start, 17 poll (~1/s,
    the band answers with a 20-byte 18 frame), 19 02 pause, 19 03 resume, 19 04 stop, 19 05 state
    (reply 19 00 <last sport> idle / 19 01 + BCD start time). Ctrl-C stops the workout cleanly.
    """
    if args.list_sports:
        for code, name in SPORTS.items():
            print(f"0x{code:02x}  {code:>3}  {name}")
        return 0
    if args.sport not in SPORTS:
        print(f"note: sport 0x{args.sport:02x} is not in the table (the band may still accept it)")
    out = Path(args.out) if args.out else Path("captures") / time.strftime("workout_%Y%m%d_%H%M%S.jsonl")
    out.parent.mkdir(parents=True, exist_ok=True)
    last = {"body": None}

    def show(raw: bytes):
        if raw[0] == 0x18 and len(raw) >= 20:
            body = raw[1:10] + raw[11:19]            # byte 10 is a seconds counter
            if body != last["body"]:
                last["body"] = body
                w = decode_workout_data(raw)
                print(f"  t={w['elapsed_s']:>4}s hr={w['hr']:>3} steps={w['steps']:>5} "
                      f"a={w['float_a']} b={w['float_b']}")
        else:
            print(f"  <- {decode(raw)['kind']:<14} {raw.hex()}")

    async with BleakClient(args.address, timeout=args.timeout) as client:
        print(f"connected: {client.address}\nlogging to {out}")
        s = Session(client, out)
        s.quiet = True
        s.on_packet = show
        await s.setup()
        try:
            await s.send("state", frame(0x19, 5), wait=1.0)
            print(f"starting workout; polling for {args.seconds:.0f}s (Ctrl-C ends it early)")
            await s.send("start", frame(0x19, 1, args.sport), wait=0.5)
            end = time.monotonic() + args.seconds
            while time.monotonic() < end:
                await s.send("poll", frame(0x17), wait=1.0)
        finally:
            print("stopping workout")
            try:
                await asyncio.shield(s.send("pause", frame(0x19, 2, args.sport), wait=1.0))
                await asyncio.shield(s.send("stop", frame(0x19, 4, args.sport), wait=2.0))
                await asyncio.shield(s.send("state", frame(0x19, 5), wait=1.5))
                await client.stop_notify(CHAR_NOTIFY)
            except Exception as exc:  # band may already be gone
                print(f"stop sequence incomplete: {exc!r} - end it with the band's own button")
            s.close()
            print(f"{len(s.records)} notifications saved to {out}")
    return 0


async def cmd_listen(args) -> int:
    """Passive: enable notify, send nothing. Shows unsolicited traffic."""
    jsonl = Path(args.out) if args.out else None
    async with BleakClient(args.address, timeout=args.timeout) as client:
        print(f"connected: {client.address}\nlistening {args.seconds}s (no commands sent)")
        s = Session(client, jsonl)
        await s.setup()
        await asyncio.sleep(args.seconds)
        await client.stop_notify(CHAR_NOTIFY)
        s.close()
        print(f"\n{len(s.records)} notifications")
    return 0


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = p.add_subparsers(dest="cmd", required=True)

    sc = sub.add_parser("scan", help="scan for BLE devices")
    sc.add_argument("--seconds", type=float, default=10.0)
    sc.set_defaults(func=cmd_scan)

    common = dict(type=str)
    for name, help_text, fn in [
        ("probe", "connect and dump the GATT tree", cmd_probe),
        ("info", "read version, battery, mac, time", cmd_info),
    ]:
        q = sub.add_parser(name, help=help_text)
        q.add_argument("address", **common)
        q.add_argument("--timeout", type=float, default=20.0)
        q.set_defaults(func=fn)

    pg = sub.add_parser("ppg", help="stream raw PPG / PPI samples")
    pg.add_argument("address", type=str)
    pg.add_argument("--seconds", type=float, default=30.0)
    pg.add_argument("--out", default="captures/ppg.csv")
    pg.add_argument("--timeout", type=float, default=20.0)
    pg.add_argument("--interval", type=float, default=0.5, help="seconds between 0x3a polls")
    pg.add_argument("--ecg", action="store_true", help="also open ECG/PPG mode (0x99)")
    pg.set_defaults(func=cmd_ppg)

    au = sub.add_parser("auto", help="read/set the band's own logging intervals")
    au.add_argument("address", type=str)
    au.add_argument("--set", choices=sorted(AUTO_METRICS), default=None)
    au.add_argument("--interval", type=int, default=5, help="minutes")
    au.add_argument("--timeout", type=float, default=20.0)
    au.set_defaults(func=cmd_auto)

    lv = sub.add_parser("live", help="stream live measurements (~0.7 Hz)")
    lv.add_argument("address", type=str)
    lv.add_argument("--type", choices=sorted(MEASURE_TYPES), default="heart")
    lv.add_argument("--seconds", type=float, default=30.0)
    lv.add_argument("--out", default=None)
    lv.add_argument("--timeout", type=float, default=20.0)
    lv.set_defaults(func=cmd_live)

    hs = sub.add_parser("history", help="download stored history off the band")
    hs.add_argument("address", type=str)
    hs.add_argument("--type", choices=sorted(HISTORY), default="hr")
    hs.add_argument("--since", default=None, help="ISO datetime, default now")
    hs.add_argument("--seconds", type=float, default=120.0, help="overall timeout")
    hs.add_argument("--idle", type=float, default=1.5,
                    help="seconds of silence before re-prompting the band")
    hs.add_argument("--out", default=None)
    hs.add_argument("--timeout", type=float, default=20.0)
    hs.set_defaults(func=cmd_history)

    sd = sub.add_parser("send", help="send arbitrary commands, e.g. --cmd 0x99:1,0,64,0")
    sd.add_argument("address", type=str)
    sd.add_argument("--cmd", action="append", default=[], required=True)
    sd.add_argument("--allow-destructive", action="store_true",
                    help="permit opcodes known to wipe data, e.g. 0x12 factory reset")
    sd.add_argument("--seconds", type=float, default=15.0)
    sd.add_argument("--gap", type=float, default=1.0)
    sd.add_argument("--out", default=None)
    sd.add_argument("--timeout", type=float, default=20.0)
    sd.set_defaults(func=cmd_send)

    wk = sub.add_parser("workout", help="start a workout, poll it, then stop it (no vendor app)")
    wk.add_argument("address", type=str)
    wk.add_argument("--seconds", type=float, default=600.0)
    wk.add_argument("--out", default=None)
    wk.add_argument("--sport", type=lambda v: int(v, 0), default=0,
                    help="sport type code (byte 2 of the 0x19 frames), e.g. 9 for walking; "
                         "run `workout --list-sports` for the table")
    wk.add_argument("--list-sports", action="store_true", help="print the sport code table and exit")
    wk.add_argument("--timeout", type=float, default=40.0)
    wk.set_defaults(func=cmd_workout)

    ls = sub.add_parser("listen", help="passively log notifications")
    ls.add_argument("address", type=str)
    ls.add_argument("--seconds", type=float, default=30.0)
    ls.add_argument("--out", default=None)
    ls.add_argument("--timeout", type=float, default=20.0)
    ls.set_defaults(func=cmd_listen)

    args = p.parse_args()
    if getattr(args, "func", None) is cmd_history and args.out is None:
        args.out = f"captures/history_{args.type}.csv"
    try:
        return asyncio.run(args.func(args))
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
