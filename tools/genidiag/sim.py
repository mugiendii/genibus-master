"""Simulated GENIbus units on a virtual serial port (Linux/macOS pty).

Used by the tests and by `geni_diag.py --demo`. Two units:
  address 231  MP 204 motor protector (family 7, type 1): rejects unknown IDs
  address  32  CUE pump drive (family 2, type 5): answers every ID, 255 = unused
The scaling (INFO) here is made up to look realistic; it is NOT taken from
Grundfos documents. Never use these numbers as a product profile.

RS485Bus     speaks GENIbus telegrams (what a USB-RS485 cable would see)
FlowHubBus   imitates the FlowHub firmware's JSON console on top of it
"""
import json
import math
import os
import random
import threading
import time
import tty

from . import protocol as P

EXT, STD, BITS, RAW = 0x83, 0x82, 0xA1, 0xA0
LOW = 0x90            # INFO of a low-order byte (BO = 1)


class SimUnit:
    def __init__(self, addr, family, typ, answers_all=False):
        self.addr, self.family, self.type = addr, family, typ
        self.answers_all = answers_all
        self.items = {}            # (cls, id) -> info bytes
        self.values = {}           # (cls, id, size) -> callable() -> int
        self.powered = True
        self.last_addressed = -1e9
        self.items[(0, 2)] = bytes([RAW]); self.values[(0, 2, 1)] = lambda: 70
        self.items[(0, 3)] = bytes([RAW]); self.values[(0, 3, 1)] = lambda: 0
        self.items[(4, 46)] = bytes([RAW]); self.values[(4, 46, 1)] = lambda: addr
        self.items[(4, 47)] = bytes([RAW]); self.values[(4, 47, 1)] = lambda: 0
        self.add(2, 148, 1, bytes([RAW]), lambda: family)
        self.add(2, 149, 1, bytes([RAW]), lambda: typ)

    def add(self, cls, id_, size, info, fn):
        self.items[(cls, id_)] = info
        for k in range(1, size):
            self.items[(cls, id_ + k)] = bytes([LOW])
        self.values[(cls, id_, size)] = fn

    def byte(self, cls, id_):
        for (c, i, n), fn in self.values.items():
            if c == cls and i <= id_ < i + n:
                v = max(0, int(fn()))
                return (v >> (8 * (n - 1 - (id_ - i)))) & 0xFF
        return 0xFF if self.answers_all else None

    def info(self, cls, id_):
        inf = self.items.get((cls, id_))
        if inf is None and self.answers_all:
            return bytes([0x80])
        return inf


def wave(base, amp, period=20.0, noise=0.0):
    t0 = random.random() * period
    return lambda: base + amp * math.sin((time.time() + t0) * 2 * math.pi / period) + \
        random.uniform(-noise, noise)


def make_mp204(addr=231):
    u = SimUnit(addr, 7, 1)
    for k, id_ in enumerate((29, 31, 33)):
        u.add(2, id_, 2, bytes([EXT, 3, 0, 0]), wave(4150 + 25 * k, 30, 30, 5))
    u.add(2, 35, 2, bytes([EXT, 3, 0, 0]), wave(4175, 25, 30, 3))
    for k, id_ in enumerate((37, 39, 41)):
        u.add(2, id_, 2, bytes([EXT, 1, 0, 0]), wave(52 + k, 3, 12, 1))
    u.add(2, 43, 2, bytes([EXT, 1, 0, 0]), wave(53, 3, 12, 1))
    u.add(2, 47, 1, bytes([EXT, 21, 0, 0]), wave(61, 2, 60))
    u.add(2, 48, 1, bytes([0x83 & ~0x20, 21, 0, 0]), lambda: 255)   # not fitted: n/a
    u.add(2, 49, 1, bytes([EXT, 12, 0, 0]), wave(18, 4, 15, 1))
    u.add(2, 58, 1, bytes([EXT, 16, 0, 0]), lambda: 50)
    u.add(2, 64, 1, bytes([EXT, 77, 0, 0]), wave(82, 2, 25))
    u.add(2, 65, 4, bytes([EXT, 7, 0, 0]), wave(2210, 140, 12, 20))
    start = time.time()
    u.add(2, 69, 4, bytes([EXT, 31, 0, 0]), lambda: 12345 + (time.time() - start) / 60)
    u.add(2, 77, 3, bytes([EXT, 35, 0, 0]), lambda: 5321)
    u.add(2, 80, 3, bytes([EXT, 35, 0, 0]), lambda: 9876)
    u.add(2, 86, 3, bytes([RAW]), lambda: 1234)
    u.add(2, 94, 1, bytes([EXT, 43, 0, 0]), lambda: 101)
    u.state = {"mode1": 0x30, "alarm": 0}
    u.add(2, 95, 1, bytes([BITS]), lambda: u.state["mode1"])
    u.add(2, 96, 1, bytes([BITS]), lambda: 0x05)
    u.add(2, 144, 1, bytes([RAW]), lambda: u.state["alarm"])
    for id_ in (145, 146, 147):
        u.add(2, id_, 1, bytes([BITS]), lambda: 0)
    return u


def make_cue(addr=32):
    u = SimUnit(addr, 2, 5, answers_all=True)
    u.add(2, 24, 2, bytes([EXT, 35, 0, 0]), lambda: 4410)
    u.add(2, 26, 1, bytes([STD, 1, 0, 100]), wave(150, 10, 18, 2))
    u.add(2, 27, 1, bytes([STD, 4, 0, 254]), wave(228, 2, 40, 1))
    u.add(2, 32, 1, bytes([STD, 16, 0, 100]), wave(122, 6, 25, 1))
    u.add(2, 33, 1, bytes([STD, 9, 0, 75]), wave(140, 15, 18, 3))
    u.add(2, 35, 2, bytes([EXT, 18, 0, 0]), wave(240, 15, 25, 2))
    u.add(2, 37, 1, bytes([STD, 28, 0, 160]), wave(98, 8, 22, 2))
    u.add(2, 38, 1, bytes([STD, 30, 0, 254]), wave(190, 10, 25, 2))
    u.add(2, 58, 1, bytes([EXT, 21, 0, 0]), wave(41, 1, 80))
    return u


# ------------------------------------------------------------------ buses

class _PtyBus:
    def __init__(self, units):
        self.units = {u.addr: u for u in units}
        self.master, slave = os.openpty()
        tty.setraw(slave)
        self.port = os.ttyname(slave)
        self._slave = slave
        self._stop = False
        self.requests = 0
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()

    def close(self):
        self._stop = True
        for fd in (self.master, self._slave):
            try:
                os.close(fd)
            except OSError:
                pass

    def _read(self, n=256):
        import select
        r, _, _ = select.select([self.master], [], [], 0.1)
        if not r:
            return b""
        try:
            return os.read(self.master, n)
        except OSError:
            return b""

    def _write(self, data):
        try:
            os.write(self.master, data)
        except OSError:
            pass

    # GENIbus slave behaviour shared by both buses
    def answer(self, req):
        """Reply telegram bytes for a request frame, or None (no answer)."""
        self.requests += 1
        if req.da == P.ADDR_CONNREQ:
            now = time.monotonic()
            ready = [u for u in self.units.values()
                     if u.powered and now - u.last_addressed > 20]
            if not ready:
                return None
            if len(ready) > 1 and random.random() < 0.3:
                return b"\x24\x0e\x01" + bytes(random.randrange(256) for _ in range(8))
            unit = random.choice(ready)
        else:
            unit = self.units.get(req.da)
            if unit is None or not unit.powered:
                return None
            unit.last_addressed = time.monotonic()
        out = []
        for a in req.apdus:
            out.append(self._apdu(unit, a))
        return P.build(P.SD_REPLY, req.sa, unit.addr, out)

    def _apdu(self, unit, a):
        if a.cls not in (0, 2, 3, 4, 5, 7):
            return P.Apdu(a.cls, P.ACK_CLASS_UNKNOWN)
        if a.op == P.OS_GET:
            if a.cls == 7:
                return P.Apdu(7, 0, b"SIM " + str(unit.addr).encode() + b"\0")
            vals = bytearray()
            for i in a.data:
                v = unit.byte(a.cls, i)
                if v is None:
                    return P.Apdu(a.cls, P.ACK_ID_UNKNOWN, bytes([i]))
                vals.append(v)
            return P.Apdu(a.cls, 0, bytes(vals))
        if a.op == P.OS_INFO:
            data = bytearray()
            for i in a.data:
                inf = unit.info(a.cls, i)
                if inf is None:
                    return P.Apdu(a.cls, P.ACK_ID_UNKNOWN, bytes([i]))
                data += inf
            return P.Apdu(a.cls, 0, bytes(data))
        return P.Apdu(a.cls, P.ACK_ILLEGAL)   # SET: this simulator is read-only


class RS485Bus(_PtyBus):
    """Telegrams in, telegrams out. echo=True imitates a cable that hears itself."""

    def __init__(self, units, echo=False):
        self.echo = echo
        super().__init__(units)

    def _run(self):
        buf = bytearray()
        while not self._stop:
            buf += self._read()
            while buf and buf[0] != P.SD_REQUEST:
                del buf[0]
            if len(buf) < 2 or len(buf) < buf[1] + 4:
                continue
            n = buf[1] + 4
            tx, buf = bytes(buf[:n]), buf[n:]
            if self.echo:
                self._write(tx)
            try:
                req = P.parse(tx)
            except P.GeniError:
                continue
            rep = self.answer(req)
            if rep:
                time.sleep(0.005)
                self._write(rep)


class FlowHubBus(_PtyBus):
    """The FlowHub console protocol (see src/main.c), backed by the same units."""

    def __init__(self, units):
        self.target = 0
        super().__init__(units)

    def _req(self, da, apdus):
        tx = P.build(P.SD_REQUEST, da, 1, apdus)
        rep = self.answer(P.parse(tx))
        return P.parse(rep) if rep else None

    def _out(self, obj):
        self._write((json.dumps(obj, separators=(",", ":")) + "\r\n").encode())

    def _run(self):
        self._out({"boot": {"fw": "genibus-f103-master", "master": 1, "target": 231,
                            "items": 25, "sysclk": 72000000}})
        buf = bytearray()
        while not self._stop:
            buf += self._read()
            while b"\n" in buf or b"\r" in buf:
                i = min(x for x in (buf.find(b"\n"), buf.find(b"\r")) if x >= 0)
                line, buf = bytes(buf[:i]).decode(errors="replace").strip(), buf[i + 1:]
                if line:
                    self._cli(line.split())

    def _cli(self, a):
        cmd = a[0]
        if cmd in ("poll", "print") and len(a) == 2:
            self._out({cmd: a[1] == "on"})
        elif cmd == "units":
            self._out({"units": 0, "target": self.target})
        elif cmd == "scan":
            found = 0
            silent = 0
            while silent < 3:
                f = self._req(P.ADDR_CONNREQ, [P.Apdu(0, 0, bytes([2, 3])),
                                               P.Apdu(4, 0, bytes([46, 47])),
                                               P.Apdu(2, 0, bytes([148, 149]))])
                if f is None:
                    silent += 1
                    continue
                d0, d4, d2 = (x.data for x in f.apdus)
                self._out({"unit": {"addr": f.sa, "group": d4[1], "family": d2[0],
                                    "type": d2[1], "df_buf_len": d0[0], "bus_mode": d0[1]}})
                self._req(f.sa, [P.Apdu(2, 0, bytes([148]))])
                found += 1
            self._out({"scan": {"found": found, "known": found}})
        elif cmd == "target" and len(a) == 2:
            self.target = int(a[1])
            if self.target:   # the real board reads its own table's INFO here
                self._out({"info": {"name": "v12", "class": 2, "id": 29, "head": "0x83",
                                    "sif": 3, "vi": 0, "bo": 0}})
            self._out({"target": self.target})
        elif cmd in ("get", "info", "str") and not self.target:
            self._out({"err": "no_target"})
        elif cmd == "get":
            cls, first, n = int(a[1]), int(a[2]), int(a[3]) if len(a) > 3 else 1
            f = self._req(self.target, [P.Apdu(cls, 0, bytes(range(first, first + n)))])
            if f is None:
                self._out({"get": {"err": "timeout"}})
            elif f.apdus[0].op:
                self._out({"get": {"err": "nack", "ack": f.apdus[0].op}})
            else:
                self._out({"get": {"addr": self.target, "class": cls, "id": first,
                                   "vals": list(f.apdus[0].data)}})
        elif cmd == "info":
            cls, id_ = int(a[1]), int(a[2])
            f = self._req(self.target, [P.Apdu(cls, 3, bytes([id_]))])
            if f is None:
                self._out({"info": {"err": "timeout"}})
            elif f.apdus[0].op:
                self._out({"info": {"err": "nack", "ack": f.apdus[0].op}})
            else:
                inf, _ = P.info_decode(f.apdus[0].data)
                o = {"name": "-", "class": cls, "id": id_, "head": f"0x{inf.head:02X}",
                     "sif": inf.sif, "vi": inf.vi, "bo": inf.bo}
                if inf.sif >= 2:
                    o.update(unit_idx=inf.unit_index, zero_neg=int(bool(inf.unit & 0x80)))
                    if inf.sif == 2:
                        o.update(zero=inf.zero, range=inf.range)
                    else:
                        o.update(zero=inf.zero * 256 + inf.range)
                    o["unit"] = inf.unit_name
                self._out({"info": o})
        elif cmd == "str":
            f = self._req(self.target, [P.Apdu(7, 0, bytes([int(a[1])]))])
            self._out({"str": {"id": int(a[1]), "s": f.apdus[0].data.split(b"\0")[0].decode()}}
                      if f else {"str": {"err": "timeout"}})
        else:
            self._out({"err": "bad_cmd", "hint": "help"})
