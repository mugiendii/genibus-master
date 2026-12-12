"""Find the adapter and the units on it, with no settings from the user.

For each USB serial port:
  1. FlowHub board? Send `units` at 115200 and look for its JSON console.
  2. Otherwise treat it as a USB-RS485 cable: send GENIbus Connection
     Requests at 9600 8N1 (GENIbus has no other speed) and see who answers.
A port that is busy (another program holds it) is reported, not skipped silently.
"""
import json
import re
import time
from dataclasses import dataclass, field

import serial
import serial.tools.list_ports

from . import protocol as P
from .links import FlowHubLink, RS485Link


@dataclass
class Found:
    port: str
    kind: str            # "flowhub", "rs485", "busy", "silent"
    note: str = ""
    units: list = field(default_factory=list)
    label: str = ""


def candidate_ports():
    """USB serial ports, most likely first. Built-in /dev/ttyS* are skipped."""
    out = []
    for p in serial.tools.list_ports.comports():
        dev = p.device
        usb = p.vid is not None or re.search(r"ttyUSB|ttyACM|usbserial|usbmodem|COM\d+", dev)
        if not usb:
            continue
        label = " ".join(x for x in (p.manufacturer, p.product or p.description) if x and x != "n/a")
        out.append((dev, label or dev))
    out.sort(key=lambda d: d[0])
    return out


def _is_flowhub(port, wait=1.6):
    try:
        s = serial.Serial(port, FlowHubLink.BAUD, timeout=0.05)
    except serial.SerialException as e:
        raise P.GeniError("port", str(e))
    try:
        time.sleep(0.05)
        s.reset_input_buffer()
        s.write(b"\r\nunits\r\n")
        end, rx = time.monotonic() + wait, b""
        while time.monotonic() < end:
            rx += s.read(256)
            for line in rx.split(b"\n"):
                line = line.strip()
                if not line.startswith(b"{"):
                    continue
                try:
                    obj = json.loads(line)
                except ValueError:
                    continue
                if isinstance(obj, dict) and obj.keys() & {"units", "unit", "boot", "target", "err"}:
                    return True
        return False
    finally:
        s.close()


def probe(port, label="", log=print, try_flowhub=True):
    """Identify what is on one port. Returns Found (link not kept open)."""
    try:
        if try_flowhub and _is_flowhub(port):
            log(f"{port}: FlowHub board console found")
            link = FlowHubLink(port)
            try:
                units = link.discover()
            finally:
                link.close()
            return Found(port, "flowhub", link.description, units, label)
    except P.GeniError as e:
        if e.kind == "port":
            log(f"{port}: busy or no permission ({e})")
            return Found(port, "busy", str(e), label=label)
        raise
    log(f"{port}: not a FlowHub; sending GENIbus Connection Requests at 9600 8N1")
    try:
        link = RS485Link(port)
    except P.GeniError as e:
        return Found(port, "busy", str(e), label=label)
    try:
        units = link.discover(silent_rounds=2, max_requests=12)
        st = link.stats.snapshot()
    finally:
        link.close()
    if units:
        return Found(port, "rs485", "USB-RS485 cable", units, label)
    garbled = st["crc"] + st["truncated"] + st["other"]
    if garbled:
        note = (f"{garbled} damaged replies: something is answering but the data is "
                "corrupted. Check A/B are not swapped and the GND/Y reference is connected.")
    else:
        note = ("no unit answered. Check the unit is powered, A/B wiring, "
                "and that the cable is an RS-485 (not RS-232/TTL) adapter.")
    return Found(port, "silent", note, label=label)


def autodetect(log=print, ports=None):
    """Probe every candidate port. Returns a list of Found, best first."""
    ports = ports or candidate_ports()
    if not ports:
        log("no USB serial ports found: plug in the USB-RS485 cable or the FlowHub board")
        return []
    results = []
    for dev, label in ports:
        log(f"checking {dev} ({label})")
        try:
            results.append(probe(dev, label, log))
        except Exception as e:  # one bad port must not stop the others
            log(f"{dev}: {e}")
            results.append(Found(dev, "busy", str(e), label=label))
    rank = {"flowhub": 0, "rs485": 0, "silent": 1, "busy": 2}
    results.sort(key=lambda f: (rank[f.kind], -len(f.units)))
    return results
