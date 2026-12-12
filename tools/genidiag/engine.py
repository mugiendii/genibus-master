"""Bus session: one worker thread owns the link; the UI gets events.

Jobs (connect, scan, select a unit, explore, read one item) run in order on
the worker, between polls, so only one request is ever on the bus.
Everything is read-only: GET, INFO and string reads. No commands or settings
are sent by this program.
"""
import collections
import csv
import datetime
import glob
import json
import os
import queue
import threading
import time
from dataclasses import dataclass, field

from . import detect
from . import protocol as P
from .links import FlowHubLink, RS485Link, Unit

HERE = os.path.dirname(os.path.abspath(__file__))
PROFILE_DIR = os.path.join(HERE, "..", "profiles")
LOG_DIR = os.path.join(HERE, "..", "..", "logs")

DOWN_AFTER = 2          # failed polls in a row -> unit counts as not answering
HISTORY = 150           # samples kept per value (sparklines)
INFO_CLASSES = (P.CLS_MEASURED, P.CLS_COMMAND, P.CLS_CONFIG, P.CLS_REFERENCE)

GROUPS = [  # (group, units) in display order
    ("Voltage", {"V"}), ("Current", {"A"}), ("Power", {"W"}),
    ("Frequency & speed", {"Hz", "rpm", "rad/s"}),
    ("Hydraulics", {"bar", "kPa", "psi", "m", "ft", "m3/h", "l/h", "l/s", "m3/s",
                    "gpm", "l/min", "ml/h"}),
    ("Temperature", {"degC", "degF", "K"}),
    ("Energy", {"Ws", "Wh", "kWh", "kWh/m3", "Wh/m3"}),
    ("Percent", {"%"}),
    ("Time & counters", {"h", "min", "s"}),
    ("Insulation", {"ohm", "F"}),
]


def group_of(unit):
    for g, units in GROUPS:
        if unit in units:
            return g
    return "Other"


# ------------------------------------------------------------- profiles

def load_profiles():
    out = []
    for f in sorted(glob.glob(os.path.join(PROFILE_DIR, "*.json"))):
        try:
            with open(f) as fh:
                p = json.load(fh)
            p["_file"] = os.path.basename(f)
            out.append(p)
        except (OSError, ValueError):
            pass
    return out


def match_profile(profiles, family, typ):
    for p in profiles:
        if p.get("family") is not None and p.get("family") == family and \
                p.get("type") in (typ, None):
            return p
    return None


def decode(dec, raw):
    """Profile decoder -> (short text, {field: text})."""
    if "values" in dec:
        t = dec["values"].get(str(raw), f"code {raw}")
        return t, {"value": t}
    fields = {}
    for f in dec.get("fields", []):
        v = (raw >> f.get("shift", 0)) & f.get("mask", 1)
        fields[f["name"]] = str(f.get("values", {}).get(str(v), v))
    return ", ".join(f"{k} {v}" for k, v in fields.items()), fields


# ---------------------------------------------------------------- model

@dataclass
class Item:
    name: str
    label: str
    cls: int
    id: int
    size: int = 1
    decoder: dict = None
    group: str = None
    watch: bool = False
    info: object = None          # protocol.Info, or None
    unknown: bool = False        # the unit rejected this ID
    raw: bytes = None
    value: object = None         # float, int, P.NA, or None (no reply)
    unit: str = None
    text: str = None             # decoded text
    fields: dict = None          # decoded bit fields
    history: collections.deque = field(default_factory=lambda: collections.deque(maxlen=HISTORY))

    def key(self):
        return (self.cls, self.id)


@dataclass
class UnitState:
    unit: Unit
    profile: dict = None
    source: str = ""             # "library", "explored", "none"
    items: list = field(default_factory=list)
    online: bool = None
    fails: int = 0
    last_ok: float = 0.0
    title: str = ""


def items_from_profile(p):
    decs = p.get("decoders", {})
    out = []
    for d in p.get("items", []):
        out.append(Item(d["name"], d.get("label", d["name"]), d["cls"], d["id"],
                        d.get("size", 1), decs.get(d.get("decode")) if d.get("decode") else None,
                        d.get("group"), bool(d.get("watch") or
                                             (d.get("decode") and decs.get(d["decode"], {}).get("watch")))))
    return out


def runs(items, maxlen=60, gap=2):
    """Group readable items into GET runs of consecutive IDs per class.
    Returns [(cls, first_id, n, [items])]."""
    out = []
    for cls in sorted({i.cls for i in items}):
        cur = None
        for it in sorted((i for i in items if i.cls == cls and not i.unknown),
                         key=lambda i: i.id):
            end = it.id + it.size
            if cur and it.id <= cur[1] + cur[2] + gap and end - cur[1] <= maxlen:
                cur[2] = max(cur[2], end - cur[1])
                cur[3].append(it)
            else:
                cur = [cls, it.id, it.size, [it]]
                out.append(cur)
    return [tuple(r) for r in out]


# -------------------------------------------------------------- session

class Session:
    def __init__(self, emit):
        """emit(kind, **data) is called on the worker thread."""
        self.emit = emit
        self.link = None
        self.units = {}              # addr -> UnitState
        self.selected = None
        self.interval = 2.0
        self.paused = False
        self.profiles = load_profiles()
        self.jobs = queue.Queue()
        self.cycle_ms = None
        self._next_poll = 0.0
        self._csv = None
        self._stop = threading.Event()
        self.thread = threading.Thread(target=self._run, daemon=True, name="geni-bus")
        self.thread.start()

    # -- public API (any thread) -----------------------------------------
    def submit(self, fn, *args):
        self.jobs.put((fn, args))

    def connect(self, port=None, kind=None):
        self.submit(self._connect, port, kind)

    def scan(self, deep=False):
        self.submit(self._scan, deep)

    def select(self, addr):
        self.submit(self._select, addr)

    def explore(self, addr):
        self.submit(self._explore, addr)

    def read_item(self, addr, cls, first, n):
        self.submit(self._read_item, addr, cls, first, n)

    def disconnect(self):
        self.submit(self._disconnect)

    def use_profile(self, addr, file):
        """file: a profile's _file name, or None to explore the unit instead."""
        self.submit(self._use_profile, addr, file)

    def reload_profiles(self):
        self.submit(self._reload_profiles)

    def shutdown(self):
        self.submit(self._disconnect)
        self.submit(self._stop.set)
        self.thread.join(timeout=3)

    def set_record(self, on):
        self.submit(self._set_record, on)

    # -- worker ------------------------------------------------------------
    def _run(self):
        while not self._stop.is_set():
            timeout = 0.1
            try:
                fn, args = self.jobs.get(timeout=timeout)
            except queue.Empty:
                fn = None
            if fn:
                try:
                    fn(*args)
                except P.GeniError as e:
                    self.emit("log", text=f"bus: {e}", level="warn")
                except Exception as e:      # never let the worker die
                    self.emit("log", text=f"error: {type(e).__name__}: {e}", level="error")
                continue
            if self.link and self.selected and not self.paused and \
                    time.monotonic() >= self._next_poll:
                self._next_poll = time.monotonic() + self.interval
                try:
                    self._poll(self.units[self.selected])
                except Exception as e:
                    self.emit("log", text=f"poll error: {type(e).__name__}: {e}", level="error")

    def _log(self, text, level="info"):
        self.emit("log", text=text, level=level)

    def _trace(self, direction, data):
        if isinstance(data, bytes):
            data = data.hex(" ")
        self.emit("trace", direction=direction, data=data)

    # -- connect / scan ------------------------------------------------------
    def _connect(self, port, kind):
        self._disconnect(quiet=True)
        self.emit("status", text="Looking for the adapter ...", busy=True)
        if port is None:
            found = detect.autodetect(log=self._log)
            ok = [f for f in found if f.kind in ("flowhub", "rs485")]
            if not ok:
                self.emit("detect_failed", found=found)
                self.emit("status", text="No GENIbus unit found", busy=False)
                return
            best = ok[0]
            port, kind, units = best.port, best.kind, best.units
        else:
            units = None
            if kind is None:
                f = detect.probe(port, log=self._log)
                if f.kind == "busy":
                    self.emit("detect_failed", found=[f])
                    self.emit("status", text="Port busy", busy=False)
                    return
                kind = "flowhub" if f.kind == "flowhub" else "rs485"
                units = f.units
        self.link = FlowHubLink(port) if kind == "flowhub" else RS485Link(port)
        self.link.trace = self._trace
        self._log(f"connected: {self.link.description}")
        self.emit("connected", link=kind, port=port, description=self.link.description,
                  firmware=getattr(self.link, "firmware", None))
        if units:
            self._add_units(units)
        else:
            self._scan(False)
        if self.units and not self.selected:
            self._select(sorted(self.units)[0])
        self.emit("status", text="", busy=False)

    def _add_units(self, units):
        for u in units:
            st = self.units.get(u.addr)
            if st is None:
                st = UnitState(u)
                self.units[u.addr] = st
            else:
                st.unit = u
            self._recognise(st)
        self.emit("units", units=self._unit_list())

    def _unit_list(self):
        return [(a, s.title, s.online, s.source) for a, s in sorted(self.units.items())]

    def _recognise(self, st):
        u = st.unit
        p = match_profile(self.profiles, u.family, u.type)
        known = P.KNOWN_PRODUCTS.get((u.family, u.type))
        if p:
            st.profile, st.source = p, "library"
            st.title = p.get("name", known or "")
        else:
            st.profile, st.source = None, "none"
            st.title = known or f"Unknown unit (family {u.family}, type {u.type})"

    def _scan(self, deep):
        if not self.link:
            return
        self.emit("status", text="Scanning the bus ...", busy=True)
        found = self.link.discover(on_unit=lambda u: self._log(
            f"found address {u.addr}: family {u.family}, type {u.type}"))
        self._add_units(found)
        if deep:
            self._sweep()
        self._log(f"scan done: {len(self.units)} unit(s)")
        self.emit("status", text="", busy=False)

    def _sweep(self):
        """Ask every address 32..231 directly: finds units that ignore
        Connection Requests (or answer one only after 20 s of silence)."""
        known = set(self.units)
        found = []
        self.link.stats.mute_timeouts = True
        try:
            self._sweep_addrs(known, found)
        finally:
            self.link.stats.mute_timeouts = False
        self._add_units(found)

    def _sweep_addrs(self, known, found):
        for addr in range(P.ADDR_MIN, P.ADDR_MAX + 1):
            if addr in known:
                continue
            self.emit("status", text=f"Deep scan: address {addr} of {P.ADDR_MAX} ...", busy=True,
                      progress=(addr - P.ADDR_MIN) / (P.ADDR_MAX - P.ADDR_MIN))
            try:
                found.append(self.link.identify(addr, timeout=0.08))
                self._log(f"deep scan: address {addr} answers")
            except P.GeniError as e:
                if e.kind == "nack":   # answers, but has no 148/149
                    found.append(Unit(addr))
            if not self.jobs.empty():   # user asked for something else
                self._log("deep scan stopped early")
                break

    # -- select a unit -------------------------------------------------------
    def _select(self, addr):
        st = self.units.get(addr)
        if not st or not self.link:
            return
        self.selected = addr
        if st.unit.family is None:
            try:
                st.unit = self.link.identify(addr)
                self._recognise(st)
            except P.GeniError:
                pass
        if st.source == "library":
            st.items = items_from_profile(st.profile)
            self._read_infos(st)
        elif not st.items:
            self._explore(addr, select=False)
        self.emit("selected", addr=addr, title=st.title, source=st.source,
                  unit=st.unit, profile=st.profile, items=self._items_snapshot(st))
        self._next_poll = 0
        if self._csv:
            self._set_record(True)

    def _reload_profiles(self):
        self.profiles = load_profiles()
        for st in self.units.values():
            if st.source != "chosen":
                self._recognise(st)
        self.emit("units", units=self._unit_list())

    def _use_profile(self, addr, file):
        st = self.units.get(addr)
        if not st:
            return
        self.selected = addr
        if file is None:
            st.items = []
            self._explore(addr)
            return
        p = next((p for p in self.profiles if p["_file"] == file), None)
        if p is None:
            return
        u = st.unit
        auto = p.get("family") == u.family and p.get("type") in (u.type, None)
        st.profile, st.source = p, "library" if auto else "chosen"
        st.title = p.get("name", file)
        st.items = items_from_profile(p)
        self._read_infos(st)
        self.emit("selected", addr=addr, title=st.title, source=st.source,
                  unit=st.unit, profile=p, items=self._items_snapshot(st))
        self.emit("units", units=self._unit_list())
        self._next_poll = 0

    def _read_infos(self, st):
        self.emit("status", text="Reading scaling from the unit ...", busy=True)
        for cls in INFO_CLASSES:
            its = [i for i in st.items if i.cls == cls]
            if not its:
                continue
            got = self.link.info(st.unit.addr, cls, [i.id for i in its])
            for it, inf in zip(its, got):
                if isinstance(inf, int):
                    it.info = None
                    it.unknown = inf == P.ACK_ID_UNKNOWN
                else:
                    it.info = inf
        self.emit("status", text="", busy=False)

    def _explore(self, addr, select=True):
        """Unit not in the library: read the scaling (INFO) of every class-2
        ID and show each one that has a physical unit. Names are not known:
        those come from the product's GENIbus functional profile."""
        st = self.units[addr]
        self.emit("status", text="Not in the library: reading what this unit reports ...",
                  busy=True)
        ids = list(range(1, 256))
        infos = {}
        for k in range(0, len(ids), P.INFO_IDS_MAX):
            part = ids[k:k + P.INFO_IDS_MAX]
            self.emit("status", text=f"Exploring IDs {part[0]}-{part[-1]} ...", busy=True,
                      progress=k / len(ids))
            for i, inf in zip(part, self.link.info(addr, P.CLS_MEASURED, part)):
                if not isinstance(inf, int):
                    infos[i] = inf
        items, i = [], 1
        while i < 256:
            inf = infos.get(i)
            if inf and inf.sif >= P.SIF_STANDARD and inf.unit_name and not inf.bo \
                    and i not in (148, 149):
                size = 1
                while size < 4 and (nxt := infos.get(i + size)) is not None and nxt.bo:
                    size += 1
                it = Item(f"id{i}", f"Class 2 / ID {i}", P.CLS_MEASURED, i, size)
                it.info = inf
                items.append(it)
                i += size
            else:
                i += 1
        st.items, st.source = items, "explored"
        self._log(f"address {addr}: {len(items)} values with units found by INFO sweep "
                  f"({len(infos)} IDs answered)")
        self.emit("status", text="", busy=False)
        if select:
            self.emit("selected", addr=addr, title=st.title, source=st.source,
                      unit=st.unit, profile=None, items=self._items_snapshot(st))
            self._next_poll = 0

    def draft_profile(self, addr):
        """A profile JSON (dict) from an explored unit, for tools/profiles."""
        st = self.units[addr]
        return {
            "name": f"{st.title} (DRAFT)",
            "family": st.unit.family, "type": st.unit.type,
            "source": "DRAFT from an INFO sweep by geni_diag.py on "
                      f"{datetime.date.today()}: names are NOT known. Replace the labels "
                      "from the product's GENIbus functional profile.",
            "notes": "DRAFT: verify every value against the unit's own display.",
            "items": [{"name": i.name, "label": f"{i.cls}/{i.id} ({i.unit or i.info.unit_name})",
                       "cls": i.cls, "id": i.id, "size": i.size} for i in st.items],
            "decoders": {}, "commands": [],
        }

    # -- polling ---------------------------------------------------------------
    def _poll(self, st):
        t0 = time.monotonic()
        limit = 60 if isinstance(self.link, RS485Link) else 62
        ok_any, err = False, None
        for cls, first, n, its in runs(st.items, limit):
            try:
                data = self.link.get(st.unit.addr, cls, first, n)
                for it in its:
                    self._store(it, data[it.id - first:it.id - first + it.size])
                ok_any = True
            except P.GeniError as e:
                if e.kind == "nack":
                    ok_any = True
                    self._poll_singly(st, its)
                else:
                    err = e
                    for it in its:
                        it.value = None
                    break
        now = time.time()
        if err is None or ok_any:
            if st.online is False:
                self._log(f"address {st.unit.addr} answering again", "good")
                self.emit("event", addr=st.unit.addr, text="answering again", level="good")
            st.online, st.fails, st.last_ok = True, 0, now
        else:
            st.fails += 1
            if st.fails >= DOWN_AFTER and st.online is not False:
                st.online = False
                last = datetime.datetime.fromtimestamp(st.last_ok).strftime("%H:%M:%S") \
                    if st.last_ok else "never"
                text = (f"stopped answering ({err.kind}); last good reply {last}. "
                        "Unit unpowered (power failure on a phase?), or cable fault.")
                self._log(f"address {st.unit.addr} {text}", "bad")
                self.emit("event", addr=st.unit.addr, text=text, level="bad")
        self.cycle_ms = (time.monotonic() - t0) * 1000
        self.emit("values", addr=st.unit.addr, items=self._items_snapshot(st), t=now,
                  online=st.online, cycle_ms=self.cycle_ms, stats=self.link.stats.snapshot())
        self.emit("units", units=self._unit_list())
        if self._csv and st.online:
            self._csv_row(st, now)

    def _poll_singly(self, st, its):
        for it in its:
            try:
                self._store(it, self.link.get(st.unit.addr, it.cls, it.id, it.size))
            except P.GeniError as e:
                if e.kind != "nack":
                    raise
                it.value = None
                if e.ack == P.ACK_ID_UNKNOWN:
                    it.unknown = True
                    self._log(f"address {st.unit.addr}: {it.label} ({it.cls}/{it.id}) "
                              "is unknown to this unit; no longer polled", "warn")

    def _store(self, it, raw):
        old_text = it.text
        it.raw = bytes(raw)
        v, unit = P.scale(it.info, it.raw)
        it.value, it.unit = v, unit
        it.text, it.fields = decode(it.decoder, it.raw[0]) if it.decoder else (None, None)
        if isinstance(v, (int, float)) and v is not P.NA:
            it.history.append((time.time(), float(v)))
        if it.watch and old_text is not None and it.text != old_text:
            self._log(f"{it.label}: {old_text} -> {it.text}", "event")
            self.emit("event", addr=self.selected, text=f"{it.label}: {it.text}", level="warn")
        elif it.watch and it.decoder is None and it.history and len(it.history) > 1 \
                and it.history[-1][1] != it.history[-2][1]:
            self._log(f"{it.label}: {it.history[-2][1]:g} -> {it.history[-1][1]:g}", "event")

    def _items_snapshot(self, st):
        snap = []
        for it in st.items:
            snap.append({
                "name": it.name, "label": it.label, "cls": it.cls, "id": it.id,
                "size": it.size, "unknown": it.unknown, "watch": it.watch,
                "raw": it.raw, "value": it.value, "unit": it.unit or (it.info.unit_name if it.info else None),
                "text": it.text, "fields": it.fields, "decoded": it.decoder is not None,
                "fieldnames": [f["name"] for f in (it.decoder or {}).get("fields", [])],
                "group": it.group or ("Status" if it.decoder else group_of(it.unit or (it.info.unit_name if it.info else None))),
                "info": it.info, "history": list(it.history)[-60:],
            })
        return snap

    # -- one-off read (Registers tab) -----------------------------------------
    def _read_item(self, addr, cls, first, n):
        res = {"addr": addr, "cls": cls, "id": first, "n": n}
        try:
            res["raw"] = self.link.get(addr, cls, first, n)
        except P.GeniError as e:
            res["error"] = str(e) if e.kind != "nack" else f"rejected: {P.ACK_TEXT.get(e.ack, e.ack)}"
        if cls in INFO_CLASSES and "raw" in res:
            try:
                inf = self.link.info(addr, cls, [first])[0]
                res["info"] = None if isinstance(inf, int) else inf
            except P.GeniError:
                pass
            if res.get("info"):
                res["value"] = P.scale(res["info"], res["raw"])
        self.emit("read_result", **res)

    # -- CSV -------------------------------------------------------------------
    def _set_record(self, on):
        if self._csv:
            self._csv[0].close()
            self._csv = None
        if not on or not self.selected:
            self.emit("recording", path=None)
            return
        st = self.units[self.selected]
        os.makedirs(LOG_DIR, exist_ok=True)
        stamp = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
        path = os.path.abspath(os.path.join(LOG_DIR, f"diag_addr{st.unit.addr}_{stamp}.csv"))
        fh = open(path, "w", newline="")
        w = csv.writer(fh)
        w.writerow(["time"] + [f"{i.label} [{i.unit or (i.info.unit_name if i.info else '')}]"
                               for i in st.items])
        self._csv = (fh, w)
        self._log(f"recording to {path}")
        self.emit("recording", path=path)

    def _csv_row(self, st, t):
        fh, w = self._csv
        row = [datetime.datetime.fromtimestamp(t).isoformat(timespec="seconds")]
        for i in st.items:
            v = i.value
            row.append(i.text if i.text else ("" if v is None or v is P.NA else round(v, 4)))
        w.writerow(row)
        fh.flush()

    # -- disconnect ------------------------------------------------------------
    def _disconnect(self, quiet=False):
        if self._csv:
            self._set_record(False)
        if self.link:
            self.link.close()
            self.link = None
            if not quiet:
                self._log("disconnected")
        self.units.clear()
        self.selected = None
        if not quiet:
            self.emit("disconnected")
