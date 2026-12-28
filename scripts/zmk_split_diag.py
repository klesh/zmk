#!/usr/bin/env python3
"""
zmk_split_diag.py - work out which half of a ZMK split keyboard is faulty.

It does three things:

  1. Maps every ZMK controller on the USB bus to a role using the USB
     descriptors (a HID interface => central, CDC only => peripheral) and to a
     physical half using the product string / serial.
  2. Records the USB CDC logs of every half that exposes one.
  3. Classifies what it saw and names the half that is misbehaving.

Why this works
--------------
The central is the only half that talks about the split link, so its log is the
evidence:

  * silence                       -> link is up and idle, nothing to report
  * "Connected:" ... "(reason 8)" -> the peripheral stopped answering and the
                                     link died at the supervision timeout
                                     ("reason 0x08" = supervision timeout)
  * "Security failed ... err 9"   -> red herring: Zephyr reports
                                     BT_SECURITY_ERR_UNSPECIFIED (=9) when a
                                     link drops *during* pairing, so it is a
                                     symptom of that same timeout, not a bad key
  * no "Found the split service"  -> the peripheral is not advertising the
                                     split service at all (powered off, still
                                     in the bootloader, or running
                                     settings_reset instead of the keyboard fw)
  * "pairing failed (peer ...)"   -> real bond mismatch, software not hardware

Verdicts / exit codes
   0   healthy (split link established, no retry storm)
  10   peripheral half at fault (the one without USB HID, usually the left)
  11   central half at fault (the one with USB HID, usually the right)
  12   bond/security mismatch - not a hardware fault; reset settings on both
  13   inconclusive (not enough log)
  20   no usable ZMK controller found on the USB bus

Examples
    scripts/zmk_split_diag.py                    # 30 s live capture + verdict
    scripts/zmk_split_diag.py -d 90 -v           # longer, echo the raw lines
    scripts/zmk_split_diag.py --save diag.log    # keep the capture for replay
    scripts/zmk_split_diag.py --replay diag.log  # analyse a saved capture
    scripts/zmk_split_diag.py --json             # machine readable
"""

from __future__ import annotations

import argparse
import glob
import json
import os
import re
import sys
import threading
import time
from collections import defaultdict

try:
    import serial
except ImportError:  # --replay and --list still work without it
    serial = None

VID_ZMK = "1d50"        # ZMK / OpenMoko USB vendor id
VID_BOOTLOADER = "239a"  # Adafruit/nice!nano UF2 bootloader

ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")
ADDR_RE = re.compile(r"([0-9A-Fa-f]{2}(?::[0-9A-Fa-f]{2}){5})")
# [hh:mm:ss.mmm,xxx] - ZMK kernel uptime
UPTIME_RE = re.compile(r"\[(\d+):(\d+):(\d+)\.(\d+),\d+\]")
# 19:53:49.024 - host wall clock, used by scripts/monitor_usb.py watchers
HOSTTS_RE = re.compile(r"^(\d+):(\d+):(\d+)\.(\d+)\s")
PORT_RE = re.compile(r"(tty(?:ACM|USB|AMA)\d+|usbmodem[0-9A-Za-z]+|COM\d+)")
REASON_DEC_RE = re.compile(r"reason[^)\d]*(\d+)\s*\)")
REASON_HEX_RE = re.compile(r"reason[^)x]*0x([0-9A-Fa-f]+)")

# ---------------------------------------------------------------- log markers
M_SEC_FAIL = "Security failed:"
M_SEC_OK = "Security changed:"
M_FOUND = "Found the split service"
M_CONN = "split_central_connected"
M_DISCONN = "split_central_disconnected"
M_SUBSCRIBED = "[SUBSCRIBED]"
M_NOTIFY = "[NOTIFICATION]"
M_RFNOISE = "failed to establish. RF noise?"
M_SMP_FAIL = "pairing failed (peer reason"
M_SMP_TIMEOUT = "SMP Timeout"
M_SCAN = "split_central_device_found"
M_PERIPH_DISCONN = "Disconnected from"
M_ADV_FAIL = "Failed to start advertising"
M_BT_INIT_FAIL = "Bluetooth init failed"

COLOR = {
    "ok": "\033[32m",
    "warn": "\033[33m",
    "bad": "\033[31m",
    "info": "\033[36m",
    "reset": "\033[0m",
}


# ------------------------------------------------------------------ utilities
def paint(text: str, kind: str, enabled: bool) -> str:
    if not enabled:
        return text
    return f"{COLOR.get(kind, '')}{text}{COLOR['reset']}"


def _read(path: str, default: str = "") -> str:
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            return fh.read().strip()
    except OSError:
        return default


# --------------------------------------------------------------- USB discovery
def usb_devices() -> list[dict]:
    """Every ZMK-looking USB device, with interfaces and attached tty ports."""
    found = []
    for sysdir in sorted(glob.glob("/sys/bus/usb/devices/*")):
        vid = _read(os.path.join(sysdir, "idVendor"))
        if vid not in (VID_ZMK, VID_BOOTLOADER):
            continue
        name = os.path.basename(sysdir)
        ifaces = []
        for ifdir in sorted(glob.glob(os.path.join(sysdir, f"{name}:*"))):
            ifaces.append(
                {
                    "name": os.path.basename(ifdir).split(":")[-1],
                    "class": _read(os.path.join(ifdir, "bInterfaceClass")),
                    "driver": os.path.basename(
                        os.path.realpath(os.path.join(ifdir, "driver"))
                    ),
                }
            )
        ttys = []
        for path in sorted(glob.glob(os.path.join(sysdir, f"{name}:*/tty/ttyACM*"))):
            m = re.search(r":\d+\.(\d+)/tty/ttyACM\d+$", path)
            ttys.append(
                {
                    "path": "/dev/" + os.path.basename(path),
                    "iface": int(m.group(1)) if m else 0,
                }
            )
        # ZMK puts the log console on the lowest CDC interface; any further
        # CDC port is the ZMK Studio data channel and carries no log text.
        console_iface = min((t["iface"] for t in ttys), default=None)
        for t in ttys:
            t["console"] = t["iface"] == console_iface

        has_hid = any(i["class"] == "03" for i in ifaces)
        dev = {
            "sysfs": sysdir,
            "vid": vid,
            "pid": _read(os.path.join(sysdir, "idProduct")),
            "product": _read(os.path.join(sysdir, "product")),
            "manufacturer": _read(os.path.join(sysdir, "manufacturer")),
            "serial": _read(os.path.join(sysdir, "serial")),
            "num_interfaces": len(ifaces),
            "interfaces": ifaces,
            "ttys": ttys,
            "console_ttys": [t["path"] for t in ttys if t["console"]],
            "has_hid": has_hid,
        }
        if vid == VID_BOOTLOADER or not ifaces:
            dev["role"] = "bootloader" if vid == VID_BOOTLOADER else "peripheral"
        elif has_hid:
            dev["role"] = "central"
        elif any(i["class"] == "02" for i in ifaces):
            dev["role"] = "peripheral"
        else:
            dev["role"] = "unknown"
        dev["has_console"] = bool(dev["console_ttys"])
        found.append(dev)
    return found


def describe_device(dev: dict) -> str:
    product = dev["product"] or "<empty product string>"
    if dev["ttys"]:
        ttys = ", ".join(
            t["path"] + ("" if t["console"] else " (studio data)")
            for t in dev["ttys"]
        )
    else:
        ttys = "no tty (USB logging not compiled in)"
    return (
        f"{dev['role']:<10} serial={dev['serial'] or '?':<16} "
        f"product={product!r:<22} usb {dev['vid']}:{dev['pid']} "
        f"interfaces={dev['num_interfaces']} | {ttys}"
    )


# ------------------------------------------------------------------- capturing
class Capture:
    """Collects raw log lines per port, live or from a file."""

    def __init__(self, echo: bool = False):
        self.lines: dict[str, list[str]] = defaultdict(list)
        self.echo = echo
        self._lock = threading.Lock()

    def add(self, port: str, line: str) -> None:
        line = ANSI_RE.sub("", line).rstrip()
        if not line:
            return
        with self._lock:
            self.lines[port].append(line)
        if self.echo:
            print(f"  {port}: {line}")


def capture_serial(cap: Capture, port: str, duration: float) -> None:
    try:
        with serial.Serial(port, 115200, timeout=0.1) as ser:
            deadline = time.time() + duration
            buf = ""
            while time.time() < deadline:
                try:
                    data = ser.read(4096)
                except serial.SerialException:
                    break
                if not data:
                    continue
                buf += data.decode("utf-8", "replace")
                while "\n" in buf:
                    line, buf = buf.split("\n", 1)
                    cap.add(port, line)
    except (OSError, serial.SerialException) as exc:
        cap.add(port, f"!! capture failed: {exc}")


def capture_live(ports: list[str], duration: float, echo: bool) -> Capture:
    cap = Capture(echo=echo)
    threads = [
        threading.Thread(target=capture_serial, args=(cap, p, duration), daemon=True)
        for p in ports
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join(duration + 5)
    return cap


def capture_replay(path: str, echo: bool = False) -> Capture:
    """Parse a previously saved capture (monitor_usb.py or a plain log)."""
    cap = Capture(echo=echo)
    fallback_port = "log"
    with open(path, "r", encoding="utf-8", errors="replace") as fh:
        for raw in fh:
            line = ANSI_RE.sub("", raw).rstrip()
            if not line:
                continue
            m = PORT_RE.search(line[:80])
            port = m.group(1) if m else fallback_port
            cap.add(port, line)
    return cap


# -------------------------------------------------------------------- analysis
def line_time(line: str, fallback: float) -> float:
    """Best-effort monotonic timestamp: device uptime, else host clock."""
    m = UPTIME_RE.search(line)
    if m:
        h, mi, s, ms = (int(g) for g in m.groups())
        return h * 3600 + mi * 60 + s + ms / 1000.0
    m = HOSTTS_RE.match(line)
    if m:
        h, mi, s, ms = (int(g) for g in m.groups())
        return h * 3600 + mi * 60 + s + ms / 1000.0
    return fallback


def reason_of(line: str) -> int | None:
    m = REASON_HEX_RE.search(line)
    if m:
        return int(m.group(1), 16)
    m = REASON_DEC_RE.search(line)
    if m:
        return int(m.group(1))
    return None


def analyse_port(port: str, lines: list[str]) -> dict:
    """Turn one port's log into events + counters."""
    info = {
        "port": port,
        "lines": len(lines),
        "role": "unknown",
        "found_service": 0,
        "connects": [],          # (t, addr)
        "central_disconnects": [],   # split_central_disconnected lines
        "device_disconnects": [],    # "Disconnected from ..." lines
        "sec_failures": 0,
        "sec_ok": 0,
        "subscribed": 0,
        "notifications": 0,
        "scan_reports": 0,
        "rf_noise": 0,
        "smp_failures": 0,
        "smp_timeouts": 0,
        "adv_failures": 0,
        "bt_init_failures": 0,
        "errors": [],
        "first_t": None,
        "last_t": None,
    }
    t = 0.0
    central_markers = 0
    peripheral_markers = 0

    for line in lines:
        t = line_time(line, t + 0.001)
        if info["first_t"] is None:
            info["first_t"] = t
        info["last_t"] = t
        if M_CONN in line or M_DISCONN in line or M_FOUND in line or M_SCAN in line:
            central_markers += 1
        if "<err>" in line or "<wrn>" in line:
            info["errors"].append(line)

        if M_FOUND in line:
            info["found_service"] += 1
        elif M_CONN in line:
            m = ADDR_RE.search(line)
            info["connects"].append((t, m.group(1) if m else "?"))
        elif M_DISCONN in line:
            m = ADDR_RE.search(line)
            info["central_disconnects"].append(
                (t, m.group(1) if m else "?", reason_of(line))
            )
        elif M_PERIPH_DISCONN in line:
            peripheral_markers += 1
            m = ADDR_RE.search(line)
            info["device_disconnects"].append(
                (t, m.group(1) if m else "?", reason_of(line))
            )
        elif M_SEC_FAIL in line:
            info["sec_failures"] += 1
        elif M_SEC_OK in line:
            info["sec_ok"] += 1
        elif M_SUBSCRIBED in line:
            info["subscribed"] += 1
        elif M_NOTIFY in line:
            info["notifications"] += 1
        elif M_SCAN in line:
            info["scan_reports"] += 1
        elif M_RFNOISE in line:
            info["rf_noise"] += 1
        elif M_SMP_FAIL in line:
            info["smp_failures"] += 1
        elif M_SMP_TIMEOUT in line:
            info["smp_timeouts"] += 1
        elif M_ADV_FAIL in line:
            info["adv_failures"] += 1
        elif M_BT_INIT_FAIL in line:
            info["bt_init_failures"] += 1

    if central_markers:
        info["role"] = "central"
    elif peripheral_markers or info["sec_failures"]:
        info["role"] = "peripheral"

    # The central logs every disconnect twice (split module + ble.c), so pick
    # one source per role: split_central_* for the central, "Disconnected
    # from ..." for everything else.
    info["disconnects"] = (
        info["central_disconnects"] if info["role"] == "central"
        else info["device_disconnects"] or info["central_disconnects"]
    )

    # Pair connects with disconnects in chronological order -> link lifetimes.
    events = [(t, 0, addr, None) for t, addr in info["connects"]]
    events += [(t, 1, addr, reason) for t, addr, reason in info["disconnects"]]
    events.sort(key=lambda e: (e[0], e[1]))

    links: list[dict] = []
    open_by_addr: dict[str, float] = {}
    for t_, kind, addr, reason in events:
        if kind == 0:
            open_by_addr[addr] = t_
            continue
        started = open_by_addr.pop(addr, None)
        link = {"start": started, "end": t_, "reason": reason, "addr": addr}
        if started is not None:
            link["duration"] = t_ - started
        links.append(link)

    info["links"] = links
    info["durations"] = [l["duration"] for l in links if "duration" in l]
    last_t = info["last_t"] or 0.0
    info["open_links"] = [
        {"addr": a, "age": last_t - t0} for a, t0 in open_by_addr.items()
    ]
    return info


# ------------------------------------------------------------------- diagnosis
def pick_port(ports: list[dict], role: str) -> dict | None:
    """The most talkative port for a role (a device may expose several ttys)."""
    candidates = [p for p in ports if p["role"] == role]
    if not candidates:
        return None
    return max(candidates, key=lambda p: p["lines"])


def diagnose(central: dict | None, peripheral: dict | None,
             gap: float = 20.0) -> dict:
    """Return {'code','verdict','culprit','reasons':[...],'advice':[...]}.

    A link that lives longer than ``gap`` seconds counts as healthy: ZMK's
    split supervision timeout is 4 s, so anything well past that proves both
    radios can hold a connection.
    """
    reasons: list[str] = []
    advice: list[str] = []

    if central is None and peripheral is None:
        return {
            "code": 20,
            "verdict": "no ZMK controller found on USB",
            "culprit": None,
            "reasons": ["no 1d50:*/239a:* USB device with a usable log"],
            "advice": [
                "plug in / power on at least the central (the half with USB HID)",
                "if a half shows 'no tty', it was built without "
                "'-S zmk-usb-logging' and cannot be diagnosed from its own log",
            ],
        }

    if central is None:
        reasons.append(
            "only the peripheral half is attached (or it has no USB log); "
            "the split link can only be judged from the central side"
        )
        if peripheral and peripheral["sec_failures"]:
            reasons.append(
                f"the peripheral logged {peripheral['sec_failures']} "
                "'Security failed' events"
            )
        return {
            "code": 13,
            "verdict": "inconclusive - central half not visible",
            "culprit": None,
            "reasons": reasons,
            "advice": ["attach the central (right) half over USB and re-run"],
        }

    c = central
    if c["bt_init_failures"]:
        reasons.append(
            f"the central logged 'Bluetooth init failed' {c['bt_init_failures']}x"
        )
        reasons.append("its own BLE stack never came up, so nothing else can work")
        return {
            "code": 11,
            "verdict": "central half at fault - BLE did not initialise",
            "culprit": "central",
            "reasons": reasons,
            "advice": [
                "reflash the central half; if it persists, that controller is bad",
                "check for a 'clock_control ... start-up failure' line at boot",
            ],
        }

    if c["smp_failures"]:
        reasons.append(
            f"peer rejected the pairing {c['smp_failures']}x "
            "('pairing failed (peer reason ...)')"
        )
        return {
            "code": 12,
            "verdict": "bond/security mismatch - software, not hardware",
            "culprit": None,
            "reasons": reasons,
            "advice": [
                "flash settings_reset to BOTH halves, then the normal firmware",
                "keep them both powered off until both are flashed",
            ],
        }

    # A completely quiet console already means the link is up: ZMK logs only
    # while it is searching for a peripheral or losing it.
    if not c["connects"] and not c["disconnects"] and c["scan_reports"] == 0 \
            and c["sec_failures"] == 0:
        reasons.append(
            "the central's console was quiet for the whole capture: no scanning, "
            "no retry loop, no security errors"
        )
        reasons.append(
            "that is what a healthy split link looks like - ZMK only logs while "
            "it is looking for the peripheral or losing it"
        )
        return {
            "code": 0,
            "verdict": "healthy - split link is up and quiet",
            "culprit": None,
            "reasons": reasons,
            "advice": [],
        }

    if c["found_service"] == 0 and not c["connects"]:
        if c["scan_reports"] > 0:
            reasons.append(
                f"the central is scanning and hears {c['scan_reports']} other "
                "BLE devices, but never the split advertisement"
            )
            reasons.append(
                "so the central's radio works and the peripheral is not "
                "advertising the split service"
            )
            advice = [
                "check the peripheral half is powered on and out of the "
                "UF2 bootloader",
                "make sure it runs the peripheral firmware, not settings_reset",
                "if it logs 'Failed to start advertising', its BLE did not init",
            ]
            return {
                "code": 10,
                "verdict": "peripheral half at fault - not advertising",
                "culprit": "peripheral",
                "reasons": reasons,
                "advice": advice,
            }
        reasons.append("the central logs neither scan reports nor a split service")
        reasons.append("no connection attempt was seen in the capture")
        return {
            "code": 13,
            "verdict": "inconclusive - no usable split activity",
            "culprit": None,
            "reasons": reasons,
            "advice": [
                "run again with -d 90 while both halves are powered on",
                "make sure the central half was built with -S zmk-usb-logging",
            ],
        }

    # the peripheral was advertising -> look at how the links ended
    durations = c["durations"]
    long_links = [d for d in durations if d >= gap]
    short_links = [d for d in durations if d < gap]
    timeouts = [l for l in c["links"] if l.get("reason") in (0x08, 8)]
    estab_fail = [l for l in c["links"] if l.get("reason") in (0x3E, 62)]

    if c["open_links"] and not short_links:
        reasons.append(
            "a split link is currently established (kept for "
            f"{c['open_links'][0]['age']:.0f} s and no disconnect seen)"
        )
        return {
            "code": 0,
            "verdict": "healthy - split link is up",
            "culprit": None,
            "reasons": reasons,
            "advice": [],
        }

    if timeouts and short_links:
        typical = sorted(short_links)[len(short_links) // 2]
        reasons.append(
            f"{len(timeouts)} of {len(c['links'])} links died with reason 0x08 "
            "(supervision timeout)"
        )
        reasons.append(
            f"median link lifetime {typical:.2f} s - the peripheral stops "
            "answering and both ends only notice when the supervision timer "
            "expires"
        )
        if c["sec_failures"]:
            reasons.append(
                f"{c['sec_failures']}x 'Security failed ... err 9' - that is "
                "BT_SECURITY_ERR_UNSPECIFIED, i.e. the link dropped mid-pairing, "
                "not a key mismatch"
            )
        if peripheral and peripheral["sec_failures"]:
            reasons.append(
                f"the peripheral side agrees: {peripheral['sec_failures']} "
                "'Security failed' + 'reason 0x08'"
            )
        if peripheral and peripheral["adv_failures"]:
            reasons.append("the peripheral also reports 'Failed to start advertising'")
        advice = [
            "suspect the peripheral controller: BLE clock (32.768 kHz source), "
            "antenna or power rail",
            "a board without a working LFXO needs "
            "CONFIG_CLOCK_CONTROL_NRF_K32SRC_RC=y / ..._XTAL=n",
            "cross-check from a phone/PC (nRF Connect): if a third-party link to "
            "the peripheral also dies, the peripheral is confirmed bad",
            "swap the peripheral board - if the failure follows it, it is the "
            "board; if it follows the central instead, the central is the bad one",
        ]
        return {
            "code": 10,
            "verdict": "peripheral half at fault - it drops off the air",
            "culprit": "peripheral",
            "reasons": reasons,
            "advice": advice,
        }

    if estab_fail and not long_links:
        reasons.append(
            f"{len(estab_fail)} connection attempts failed with reason 0x3E "
            "('failed to establish. RF noise?')"
        )
        reasons.append("the peripheral does not answer connection requests")
        return {
            "code": 10,
            "verdict": "peripheral half at fault - cannot even be connected",
            "culprit": "peripheral",
            "reasons": reasons,
            "advice": [
                "check power/antenna of the peripheral half",
                "make sure nothing else holds a connection to it",
            ],
        }

    if long_links:
        reasons.append(
            f"the link stayed up for up to {max(long_links):.0f} s, so both "
            "radios can hold a connection"
        )
        if c["notifications"]:
            reasons.append(
                f"{c['notifications']} position-state notifications arrived "
                "(keys work over the split link)"
            )
        return {
            "code": 0,
            "verdict": "healthy - split link is stable",
            "culprit": None,
            "reasons": reasons,
            "advice": [],
        }

    reasons.append("not enough split traffic was captured to judge")
    if c["smp_timeouts"]:
        reasons.append(
            f"pairing stalled {c['smp_timeouts']}x (SMP Timeout after 30 s)"
        )
    return {
        "code": 13,
        "verdict": "inconclusive",
        "culprit": None,
        "reasons": reasons,
        "advice": ["run with -d 90 while the keyboard is powered on"],
    }


# ---------------------------------------------------------------------- report
def print_report(devices, ports, verdict, colour, show_events):
    print()
    print(paint("== ZMK controllers on USB ==", "info", colour))
    if not devices:
        print("  (none)")
    for dev in devices:
        print("  " + describe_device(dev))

    print()
    print(paint("== split log evidence ==", "info", colour))
    if not ports:
        print("  (no console to read)")
    for p in ports:
        print(
            f"  {p['port']:<14} role={p['role']:<10} lines={p['lines']:<5} "
            f"split-service={p['found_service']:<3} links={len(p['links']):<3} "
            f"sec-fail={p['sec_failures']:<3} reason8="
            f"{sum(1 for l in p['links'] if l.get('reason') in (8, 0x08)):<3} "
            f"scan={p['scan_reports']:<4} notify={p['notifications']}"
        )
        if show_events:
            for l in p["links"]:
                dur = l.get("duration")
                dur_s = f"{dur:.2f}s" if dur is not None else "open"
                print(f"      link {l['addr']} {dur_s} reason={l.get('reason')}")

    print()
    kind = "ok" if verdict["code"] == 0 else ("bad" if verdict["code"] in (10, 11) else "warn")
    print(paint(f"== verdict: {verdict['verdict']} ==", kind, colour))
    for r in verdict["reasons"]:
        print(f"  - {r}")
    for a in verdict["advice"]:
        print(f"  > {a}")
    print()


def main() -> int:
    ap = argparse.ArgumentParser(
        description="Detect which half of a ZMK split keyboard is faulty.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="exit codes: 0 healthy, 10 peripheral at fault, "
               "11 central at fault, 12 bond mismatch, 13 inconclusive, "
               "20 no ZMK controller found",
    )
    ap.add_argument("-d", "--duration", type=float, default=30.0,
                    help="seconds to capture (default: 30)")
    ap.add_argument("--replay", metavar="FILE",
                    help="analyse a saved capture instead of live ports")
    ap.add_argument("--save", metavar="FILE", help="write the raw capture here")
    ap.add_argument("--json", action="store_true", help="machine readable output")
    ap.add_argument("-v", "--verbose", action="count", default=0,
                    help="-v echo raw log lines, -vv also list every link")
    ap.add_argument("--no-colour", action="store_true")
    ap.add_argument("--state", default=os.path.expanduser("~/.cache/zmk-split-diag.json"),
                    help="file remembering the last seen serial numbers")
    ap.add_argument("--no-state", action="store_true", help="do not read/write --state")
    args = ap.parse_args()

    colour = sys.stdout.isatty() and not args.no_colour

    devices: list[dict] = []
    ports: list[dict] = []
    central = peripheral = None

    if args.replay:
        cap = capture_replay(args.replay, echo=args.verbose >= 1)
        for port, lines in cap.lines.items():
            ports.append(analyse_port(port, lines))
    else:
        if serial is None:
            print("Error: 'pyserial' is required for live capture "
                  "(pip install pyserial). Use --replay to analyse a file.")
            return 20
        devices = usb_devices()
        if not devices:
            verdict = diagnose(None, None)
            if args.json:
                print(json.dumps({"devices": [], "verdict": verdict}, indent=2))
            else:
                print_report([], [], verdict, colour, False)
            return verdict["code"]

        live = [t for d in devices for t in d["console_ttys"]]
        for d in devices:
            if d["role"] == "bootloader":
                print(paint("note: a controller is sitting in the UF2 bootloader "
                            "(it will not act as a keyboard)", "warn", colour))
        if not live:
            verdict = {
                "code": 13,
                "verdict": "controllers found, but none exposes a log console",
                "culprit": None,
                "reasons": [
                    f"{len(devices)} ZMK USB device(s) attached",
                    "no USB CDC console on any of them, so their logs cannot "
                    "be read",
                ],
                "advice": [
                    "flash debug builds (-S zmk-usb-logging) to both halves and "
                    "re-run",
                    "a half built without the snippet still works, it just "
                    "cannot be diagnosed from its own log",
                ],
            }
            if args.json:
                print(json.dumps({"devices": devices, "verdict": verdict},
                                 indent=2, default=str))
            else:
                print_report(devices, [], verdict, colour, False)
            return verdict["code"]
        cap = capture_live(live, args.duration, echo=args.verbose >= 1)
        for port, lines in cap.lines.items():
            ports.append(analyse_port(port, lines))

        # attach USB metadata to the analysed ports
        by_tty = {t["path"]: d for d in devices for t in d["ttys"]}
        for p in ports:
            dev = by_tty.get(p["port"])
            if dev:
                p["usb"] = {k: dev[k] for k in
                            ("role", "product", "serial", "num_interfaces",
                             "has_hid")}
                if p["role"] == "unknown":
                    p["role"] = dev["role"]

    central = pick_port(ports, "central")
    peripheral = pick_port(ports, "peripheral")

    if args.save and not args.replay:
        with open(args.save, "w", encoding="utf-8") as fh:
            for port, lines in cap.lines.items():
                for line in lines:
                    fh.write(f"{port} {line}\n")

    verdict = diagnose(central, peripheral)

    # remember the controllers we saw, to spot a swapped board
    if not args.no_state and not args.replay and devices:
        state = {}
        if os.path.exists(args.state):
            try:
                with open(args.state, encoding="utf-8") as fh:
                    state = json.load(fh)
            except (OSError, ValueError):
                state = {}
        for dev in devices:
            if dev["role"] in ("central", "peripheral") and dev["serial"]:
                prev = state.get(dev["role"])
                if prev and prev != dev["serial"]:
                    verdict["reasons"].append(
                        f"the {dev['role']} controller is a different board than "
                        f"last time ({prev} -> {dev['serial']})"
                    )
                state[dev["role"]] = dev["serial"]
        try:
            os.makedirs(os.path.dirname(args.state), exist_ok=True)
            with open(args.state, "w", encoding="utf-8") as fh:
                json.dump(state, fh, indent=2)
        except OSError:
            pass

    if args.json:
        print(json.dumps(
            {
                "devices": [
                    {k: v for k, v in d.items() if k != "interfaces"}
                    for d in devices
                ],
                "ports": ports,
                "verdict": verdict,
            },
            indent=2, default=str,
        ))
    else:
        print_report(devices, ports, verdict, colour, args.verbose >= 2)

    return verdict["code"]


if __name__ == "__main__":
    sys.exit(main())
