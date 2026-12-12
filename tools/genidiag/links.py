"""Two ways onto the bus, one interface.

RS485Link   a plain USB-RS485 cable: this program is the GENIbus master
            (9600 8N1, half duplex; the cable switches direction itself).
FlowHubLink the FlowHub F103 board: its firmware is the master, driven
            through the JSON console on its USB port (115200).

Both offer: discover(), get(), info(), get_string(), close(), stats.
get/info raise GeniError("nack", ack=...) when the unit rejects an item.
"""
import json
import threading
import time
from dataclasses import dataclass

import serial

from . import protocol as P

MASTER_ADDR = 1


@dataclass
class Unit:
    addr: int
    family: int = None
    type: int = None
    group: int = None
    df_buf_len: int = None
    bus_mode: int = None


class Stats:
    KINDS = ("ok", "nack", "timeout", "crc", "truncated", "other")

    def __init__(self):
        self.lock = threading.Lock()
        self.reset()

    def reset(self):
        self.mute_timeouts = False   # during scans, silence is the normal answer
        self.requests = 0
        self.counts = dict.fromkeys(self.KINDS, 0)
        self.last_error = None

    def note(self, kind, detail=None):
        if kind == "timeout" and self.mute_timeouts:
            return
        with self.lock:
            self.requests += 1
            k = kind if kind in self.counts else "other"
            self.counts[k] += 1
            if kind not in ("ok", "nack"):
                self.last_error = (time.time(), kind, detail)

    def snapshot(self):
        with self.lock:
            return {"requests": self.requests, **self.counts,
                    "last_error": self.last_error}


def _open(port, baud, timeout=0.05):
    try:
        return serial.Serial(port, baud, bytesize=8, parity="N", stopbits=1,
                             timeout=timeout, write_timeout=1)
    except serial.SerialException as e:
        raise P.GeniError("port", str(e))


# ----------------------------------------------------------------- RS-485

class RS485Link:
    kind = "rs485"
    BAUD = 9600
    REPLY_TIMEOUT = 0.15   # slave answers within 50 ms; USB adds up to ~20 ms each way
    SILENCE = 0.004        # bus idle before we transmit

    def __init__(self, port, ser=None):
        self.port = port
        self.ser = ser or _open(port, self.BAUD)
        self.stats = Stats()
        self.trace = None   # callable(direction, bytes) for the raw log
        self._last_io = 0.0

    @property
    def description(self):
        return f"USB-RS485 cable on {self.port}, 9600 8N1, this PC is the master"

    def close(self):
        try:
            self.ser.close()
        except Exception:
            pass

    # -- one Data Request, one reply ---------------------------------------
    def _transact(self, tx, timeout):
        s = self.ser
        wait = self.SILENCE - (time.monotonic() - self._last_io)
        if wait > 0:
            time.sleep(wait)
        s.reset_input_buffer()
        if self.trace:
            self.trace("tx", tx)
        s.write(tx)
        s.flush()
        sent_at = time.monotonic()
        deadline = sent_at + len(tx) * 10 / self.BAUD + timeout
        buf = bytearray()
        need = None
        echo_check = True
        while time.monotonic() < deadline:
            chunk = s.read(s.in_waiting or 1)
            if not chunk:
                continue
            buf += chunk
            if echo_check:
                # Some cables hear their own transmission: drop that echo.
                # Wait while what arrived could still be the start of it.
                if len(buf) < len(tx) and buf == tx[:len(buf)]:
                    continue
                if buf[:len(tx)] == tx:
                    del buf[:len(tx)]
                echo_check = False
            # skip line noise (a false start bit when DE drops) before SD
            while buf and buf[0] != P.SD_REPLY:
                del buf[0]
            if len(buf) >= 2:
                need = buf[1] + 4
                if len(buf) >= need:
                    break
                # a reply in progress: allow it to finish
                deadline = max(deadline, time.monotonic() + 0.05)
        self._last_io = time.monotonic()
        if self.trace and buf:
            self.trace("rx", bytes(buf))
        if not buf:
            raise P.GeniError("timeout")
        if need is None or len(buf) < need:
            raise P.GeniError("truncated", buf.hex(" "))
        return bytes(buf[:need])

    def transfer(self, da, apdus, timeout=None):
        """Send a request with APDUs, return the reply Frame. Counts stats."""
        tx = P.build(P.SD_REQUEST, da, MASTER_ADDR, apdus)
        try:
            rx = self._transact(tx, timeout or self.REPLY_TIMEOUT)
            f = P.parse(rx)
            if f.sd != P.SD_REPLY:
                raise P.GeniError("bad_sd")
            if f.da != MASTER_ADDR or (da != P.ADDR_CONNREQ and f.sa != da):
                raise P.GeniError("bad_addr")
            if len(f.apdus) != len(apdus) or any(
                    r.cls != q.cls for r, q in zip(f.apdus, apdus)):
                raise P.GeniError("bad_apdu")
        except P.GeniError as e:
            self.stats.note(e.kind, str(e))
            raise
        nack = next((a.op for a in f.apdus if a.op != P.ACK_OK), 0)
        self.stats.note("nack" if nack else "ok")
        return f

    # -- operations ---------------------------------------------------------
    def get(self, addr, cls, first, n, timeout=None):
        f = self.transfer(addr, [P.Apdu(cls, P.OS_GET, bytes(range(first, first + n)))],
                          timeout)
        a = f.apdus[0]
        if a.op != P.ACK_OK:
            raise P.GeniError("nack", P.ACK_TEXT.get(a.op, ""), ack=a.op)
        if len(a.data) != n:
            raise P.GeniError("bad_apdu", f"asked {n} bytes, got {len(a.data)}")
        return a.data

    def info(self, addr, cls, ids):
        """INFO for each ID: list of Info, or an int ack for rejected IDs."""
        out = []
        for k in range(0, len(ids), P.INFO_IDS_MAX):
            part = ids[k:k + P.INFO_IDS_MAX]
            f = self.transfer(addr, [P.Apdu(cls, P.OS_INFO, bytes(part))])
            a = f.apdus[0]
            if a.op == P.ACK_OK:
                pos, got = 0, []
                for _ in part:
                    inf, used = P.info_decode(a.data, pos)
                    got.append(inf)
                    pos += used
                out += got
            elif len(part) > 1:
                for i in part:   # find which one is unknown
                    out += self.info(addr, cls, [i])
            else:
                out.append(a.op)
        return out

    def get_string(self, addr, sid):
        f = self.transfer(addr, [P.Apdu(P.CLS_STRING, P.OS_GET, bytes([sid]))])
        a = f.apdus[0]
        if a.op != P.ACK_OK:
            raise P.GeniError("nack", ack=a.op)
        s = a.data.split(b"\0", 1)[0]
        return "".join(chr(c) if 32 <= c < 127 else "?" for c in s)

    def discover(self, on_unit=None, silent_rounds=3, max_requests=60):
        """Connection Requests until `silent_rounds` in a row get no answer.

        Every unit that answers is then addressed once directly, which keeps
        it quiet for 20 s so the next request reaches the others."""
        found = {}
        silent = 0
        muted, self.stats.mute_timeouts = self.stats.mute_timeouts, True
        try:
            return self._discover(found, silent, on_unit, silent_rounds, max_requests)
        finally:
            self.stats.mute_timeouts = muted

    def _discover(self, found, silent, on_unit, silent_rounds, max_requests):
        for _ in range(max_requests):
            if silent >= silent_rounds:
                break
            try:
                f = self.transfer(P.ADDR_CONNREQ, [
                    P.Apdu(P.CLS_PROTOCOL, P.OS_GET, bytes([2, 3])),
                    P.Apdu(P.CLS_CONFIG, P.OS_GET, bytes([46, 47])),
                    P.Apdu(P.CLS_MEASURED, P.OS_GET, bytes([148, 149]))])
            except P.GeniError as e:
                if e.kind == "timeout":
                    silent += 1
                continue                 # CRC etc.: two units collided, ask again
            silent = 0
            u = Unit(f.sa)
            r0, r4, r2 = f.apdus
            if r0.op == 0 and len(r0.data) >= 2:
                u.df_buf_len, u.bus_mode = r0.data[0], r0.data[1]
            if r4.op == 0 and len(r4.data) >= 2:
                u.group = r4.data[1]
            if r2.op == 0 and len(r2.data) >= 2:
                u.family, u.type = r2.data[0], r2.data[1]
            if not P.ADDR_MIN <= u.addr <= P.ADDR_MAX and u.addr != 0:
                continue
            found[u.addr] = u
            if on_unit:
                on_unit(u)
            try:
                self.get(u.addr, P.CLS_MEASURED, 148, 1)
            except P.GeniError:
                pass
        return list(found.values())

    def identify(self, addr, timeout=None):
        d = self.get(addr, P.CLS_MEASURED, 148, 2, timeout)
        return Unit(addr, d[0], d[1])


# ---------------------------------------------------------------- FlowHub

class FlowHubLink:
    kind = "flowhub"
    BAUD = 115200

    def __init__(self, port, ser=None):
        self.port = port
        self.ser = ser or _open(port, self.BAUD, timeout=0.05)
        self.stats = Stats()
        self.trace = None
        self.target = None
        self._rx = bytearray()
        self.firmware = None
        # The board polls its own MP 204 table in the background; stop that so
        # only this program decides what goes on the bus.
        # The first line can be lost while the port opens (or the board reboots
        # when DTR toggles), so the handshake is retried.
        for attempt in range(4):
            try:
                self._cmd("print off", "print", 1.0, count=False)
                break
            except P.GeniError:
                if attempt == 3:
                    self.ser.close()
                    raise
        self._cmd("poll off", "poll", 1.0, count=False)

    @property
    def description(self):
        return f"FlowHub board on {self.port}, its firmware is the master (USART3)"

    def close(self):
        try:
            self._send("poll on")
            self._send("target 0")
            time.sleep(0.05)
            self.ser.close()
        except Exception:
            pass

    # -- console ------------------------------------------------------------
    def _send(self, line):
        if self.trace:
            self.trace("tx", line)
        self.ser.write((line + "\r\n").encode())

    def _lines(self, deadline):
        while time.monotonic() < deadline:
            chunk = self.ser.read(256)
            if chunk:
                self._rx += chunk
            while b"\n" in self._rx:
                raw, _, rest = self._rx.partition(b"\n")
                self._rx = bytearray(rest)
                line = raw.decode(errors="replace").strip()
                if not line:
                    continue
                if self.trace:
                    self.trace("rx", line)
                try:
                    obj = json.loads(line)
                except ValueError:
                    continue
                if isinstance(obj, dict):
                    if "boot" in obj:
                        self.firmware = obj["boot"].get("fw")
                    yield obj

    def _cmd(self, line, key, timeout=2.0, accept=None, count=True):
        """Send a console line, return the first JSON reply with `key`."""
        self.ser.reset_input_buffer()
        self._rx.clear()
        self._send(line)
        for obj in self._lines(time.monotonic() + timeout):
            if obj.get("err") == "no_target":
                raise self._fail("other", "board has no target")
            if obj.get("err") == "bad_cmd":
                raise self._fail("other", f"board rejected '{line}' (old firmware?)")
            if key in obj and (accept is None or accept(obj[key])):
                return obj[key]
        raise self._fail("timeout", f"no '{key}' reply from the board", count=count)

    def _fail(self, kind, detail, ack=0, count=True):
        if count:
            self.stats.note(kind, detail)
        return P.GeniError(kind, detail, ack)

    def _check(self, rep):
        """Map a firmware error reply onto GeniError."""
        err = rep.get("err") if isinstance(rep, dict) else None
        if err in (None, "ok"):
            self.stats.note("ok")
            return rep
        if err == "nack":
            self.stats.note("nack")
            raise P.GeniError("nack", P.ACK_TEXT.get(rep.get("ack"), ""), rep.get("ack", 0))
        raise self._fail(err, "reported by the board")

    def _target(self, addr):
        if self.target != addr:
            self._cmd(f"target {addr}", "target", 1.0, count=False)
            self.target = addr

    # -- operations ---------------------------------------------------------
    def get(self, addr, cls, first, n, timeout=None):
        self._target(addr)
        rep = self._check(self._cmd(f"get {cls} {first} {n}", "get"))
        vals = rep.get("vals", [])
        if len(vals) != n:
            raise self._fail("bad_apdu", f"asked {n} bytes, got {len(vals)}")
        return bytes(vals)

    def info(self, addr, cls, ids):
        self._target(addr)
        out = []
        for i in ids:
            # the board also prints its own table's INFO (named) after `target`
            rep = self._cmd(f"info {cls} {i}", "info",
                            accept=lambda r: r.get("name", "-") == "-")
            try:
                rep = self._check(rep)
            except P.GeniError as e:
                if e.kind != "nack":
                    raise
                out.append(e.ack)
                continue
            head = int(str(rep["head"]), 16)
            inf = P.Info(head)
            if head & 3 >= P.SIF_STANDARD:
                inf.unit = rep.get("unit_idx", 0) | (0x80 if rep.get("zero_neg") else 0)
                if head & 3 == P.SIF_STANDARD:
                    inf.zero, inf.range = rep.get("zero", 0), rep.get("range", 0)
                else:
                    z = rep.get("zero", 0)
                    inf.zero, inf.range = z >> 8, z & 0xFF
            out.append(inf)
        return out

    def get_string(self, addr, sid):
        self._target(addr)
        rep = self._check(self._cmd(f"str {sid}", "str"))
        return rep.get("s", "")

    def discover(self, on_unit=None, silent_rounds=3, max_requests=60):
        self.ser.reset_input_buffer()
        self._rx.clear()
        self._send("scan")
        units = {}
        for obj in self._lines(time.monotonic() + 30):
            if "unit" in obj:
                u = obj["unit"]
                unit = Unit(u["addr"], u.get("family"), u.get("type"), u.get("group"),
                            u.get("df_buf_len"), u.get("bus_mode"))
                units[unit.addr] = unit
                self.stats.note("ok")
                if on_unit:
                    on_unit(unit)
            elif "scan" in obj:
                return list(units.values())
        raise self._fail("timeout", "scan did not finish")

    def identify(self, addr, timeout=None):
        d = self.get(addr, P.CLS_MEASURED, 148, 2)
        return Unit(addr, d[0], d[1])
