"""Tests for tools/genidiag: python3 -m unittest discover -s tools/tests -v"""
import os
import queue
import sys
import time
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

from genidiag import detect, engine, sim  # noqa: E402
from genidiag import protocol as P  # noqa: E402
from genidiag.links import FlowHubLink, RS485Link  # noqa: E402

# Spec vectors, identical to test/host/test_genibus.c
V1 = bytes([0x27, 0x0E, 0xFE, 0x01, 0x00, 0x02, 0x02, 0x03, 0x04, 0x02, 0x2E, 0x2F,
            0x02, 0x02, 0x94, 0x95, 0xA2, 0xAA])
V2 = bytes([0x24, 0x0E, 0x01, 0x20, 0x00, 0x02, 0x46, 0x0E, 0x04, 0x02, 0x20, 0xF7,
            0x02, 0x02, 0x03, 0x01, 0x00, 0x04])
V3 = bytes([0x27, 0x07, 0x20, 0x01, 0x02, 0xC3, 0x02, 0x10, 0x1A, 0x90, 0x1C])
V4 = bytes([0x24, 0x10, 0x01, 0x20, 0x02, 0x0C, 0x82, 0x3E, 0x00, 0x39, 0x82, 0x15,
            0x00, 0x64, 0x82, 0x09, 0x00, 0xFA, 0x91, 0x0A])
V5 = bytes([0x27, 0x0F, 0x20, 0x01, 0x02, 0x04, 0x02, 0x10, 0x1A, 0x1B, 0x04, 0x02,
            0x04, 0x05, 0x03, 0x81, 0x06, 0x80, 0x2A])
V6 = bytes([0x24, 0x0E, 0x01, 0x20, 0x02, 0x04, 0x7A, 0x42, 0x39, 0x80, 0x04, 0x02,
            0xB5, 0xC8, 0x03, 0x00, 0xF2, 0xD7])


class Protocol(unittest.TestCase):
    def test_build_spec_requests(self):
        self.assertEqual(P.build(0x27, 0xFE, 1, [P.Apdu(0, 0, bytes([2, 3])),
                                                 P.Apdu(4, 0, bytes([46, 47])),
                                                 P.Apdu(2, 0, bytes([148, 149]))]), V1)
        self.assertEqual(P.build(0x27, 0x20, 1, [P.Apdu(2, 3, bytes([2, 16, 26]))]), V3)
        self.assertEqual(P.build(0x27, 0x20, 1, [P.Apdu(2, 0, bytes([2, 16, 26, 27])),
                                                 P.Apdu(4, 0, bytes([4, 5])),
                                                 P.Apdu(3, 2, bytes([6]))]), V5)

    def test_parse_and_scale_spec_replies(self):
        f = P.parse(V2)
        self.assertEqual((f.sd, f.da, f.sa), (0x24, 1, 0x20))
        self.assertEqual(f.apdus[2].data, bytes([3, 1]))
        infos, pos = [], 0
        d = P.parse(V4).apdus[0].data
        for _ in range(3):
            inf, used = P.info_decode(d, pos)
            infos.append(inf)
            pos += used
        r = P.parse(V6).apdus[0].data
        self.assertAlmostEqual(P.scale(infos[0], r[0:1])[0], 13.689, places=3)
        self.assertAlmostEqual(P.scale(infos[1], r[1:2])[0], 25.984, places=3)
        self.assertAlmostEqual(P.scale(infos[2], r[2:4])[0], 5659.45, places=2)
        self.assertEqual([i.unit_name for i in infos], ["A", "degC", "W"])

    def test_bad_frames(self):
        bad = bytearray(V2)
        bad[-1] ^= 1
        with self.assertRaises(P.GeniError) as e:
            P.parse(bytes(bad))
        self.assertEqual(e.exception.kind, "crc")
        with self.assertRaises(P.GeniError):
            P.parse(V2[:-1])

    def test_scaling_examples(self):
        ex = [((0x82, 21, 10, 90), [163], 67.76),
              ((0x82, 44, 0, 120), [16, 214], 7954.0),
              ((0x83, 21, 0, 0), [87], 87.0),
              ((0x83, 179, 3, 245), [18, 12], 3.607),
              ((0x83, 36, 0, 0), [7, 108, 32], 972864.0),
              ((0x83, 69, 0, 0), [23, 216, 42, 214], 40004271.0)]
        for info, raw, want in ex:
            inf, _ = P.info_decode(bytes(info))
            got = P.scale(inf, bytes(raw))[0]
            self.assertAlmostEqual(got / want, 1.0, places=3, msg=str(info))
        inf, _ = P.info_decode(bytes([0x82, 21, 10, 90]))
        self.assertIs(P.scale(inf, b"\xff")[0], P.NA)
        inf, _ = P.info_decode(bytes([0xA2, 21, 10, 90]))   # VI=1: 255 is a value
        self.assertIsNot(P.scale(inf, b"\xff")[0], P.NA)


class Links(unittest.TestCase):
    def setUp(self):
        self.units = [sim.make_mp204(), sim.make_cue()]

    def tearDown(self):
        for b in getattr(self, "buses", []):
            b.close()

    def _rs485(self, echo=False):
        bus = sim.RS485Bus(self.units, echo=echo)
        self.buses = getattr(self, "buses", []) + [bus]
        return RS485Link(bus.port)

    def _flowhub(self):
        bus = sim.FlowHubBus(self.units)
        self.buses = getattr(self, "buses", []) + [bus]
        time.sleep(0.1)
        return FlowHubLink(bus.port)

    def check_link(self, link):
        units = {u.addr: u for u in link.discover()}
        self.assertEqual(set(units), {32, 231})
        self.assertEqual((units[231].family, units[231].type), (7, 1))
        self.assertEqual((units[32].family, units[32].type), (2, 5))
        v = link.get(231, 2, 35, 2)
        inf = link.info(231, 2, [35])[0]
        val, unit = P.scale(inf, v)
        self.assertEqual(unit, "V")
        self.assertTrue(380 < val < 450, val)
        with self.assertRaises(P.GeniError) as e:
            link.get(231, 2, 200, 1)          # MP 204 rejects unknown IDs
        self.assertEqual((e.exception.kind, e.exception.ack), ("nack", 2))
        infos = link.info(231, 2, [35, 200, 37])
        self.assertEqual(infos[1], 2)
        self.assertEqual(infos[2].unit_name, "A")
        self.assertEqual(link.get(32, 2, 200, 1), b"\xff")   # CUE answers all
        with self.assertRaises(P.GeniError) as e:
            link.get(99, 2, 148, 2)
        self.assertEqual(e.exception.kind, "timeout")
        st = link.stats.snapshot()
        self.assertGreater(st["ok"], 5)
        link.close()

    def test_rs485(self):
        self.check_link(self._rs485())

    def test_rs485_cable_with_echo(self):
        self.check_link(self._rs485(echo=True))

    def test_flowhub(self):
        self.check_link(self._flowhub())

    def test_detect(self):
        a = sim.RS485Bus(self.units)
        b = sim.FlowHubBus([sim.make_mp204(200)])
        self.buses = [a, b]
        time.sleep(0.1)
        fa = detect.probe(a.port, log=lambda *_: None)
        fb = detect.probe(b.port, log=lambda *_: None)
        self.assertEqual(fa.kind, "rs485")
        self.assertEqual({u.addr for u in fa.units}, {32, 231})
        self.assertEqual(fb.kind, "flowhub")
        self.assertEqual([u.addr for u in fb.units], [200])
        silent = sim.RS485Bus([])
        self.buses.append(silent)
        self.assertEqual(detect.probe(silent.port, log=lambda *_: None).kind, "silent")


class SessionTest(unittest.TestCase):
    def setUp(self):
        self.q = queue.Queue()
        self.mp, self.cue = sim.make_mp204(), sim.make_cue()
        self.other = sim.SimUnit(100, 9, 9)
        self.other.add(2, 10, 2, bytes([0x83, 3, 0, 0]), lambda: 2300)
        self.other.add(2, 12, 1, bytes([0x82, 30, 0, 254]), lambda: 127)
        self.bus = sim.RS485Bus([self.mp, self.cue, self.other])
        self.s = engine.Session(lambda kind, **d: self.q.put((kind, d)))
        self.s.interval = 0.3

    def tearDown(self):
        self.s.shutdown()
        self.bus.close()

    def wait(self, kind, pred=lambda d: True, timeout=20):
        end = time.time() + timeout
        while time.time() < end:
            try:
                k, d = self.q.get(timeout=0.2)
            except queue.Empty:
                continue
            if k == kind and pred(d):
                return d
        self.fail(f"no {kind} event")

    def test_end_to_end(self):
        self.s.connect(self.bus.port)
        c = self.wait("connected")
        self.assertEqual(c["link"], "rs485")
        sel = self.wait("selected")
        self.assertEqual(sel["addr"], 32)            # lowest address first
        self.assertEqual(sel["source"], "library")   # cue202_draft.json

        self.s.select(231)
        sel = self.wait("selected", lambda d: d["addr"] == 231)
        self.assertEqual(sel["source"], "library")
        self.assertIn("MP 204", sel["title"])
        vals = self.wait("values", lambda d: d["addr"] == 231)
        by = {i["name"]: i for i in vals["items"]}
        self.assertEqual(by["v_line"]["unit"], "V")
        self.assertEqual(by["v_line"]["group"], "Voltage")
        self.assertTrue(380 < by["v_line"]["value"] < 450)
        self.assertIs(by["t_mo2"]["value"], P.NA)
        self.assertIn("Started", by["act_mode1"]["text"])
        self.assertEqual(by["act_mode1"]["group"], "Status")
        self.assertEqual(by["alarm_code"]["text"], "none")

        # alarm change is logged as an event
        self.mp.state["mode1"], self.mp.state["alarm"] = 0x09, 48
        ev = self.wait("event", lambda d: "OVERLOAD" in d["text"] or "TRIPPED" in d["text"])
        self.assertTrue(ev)

        # power failure, then recovery
        self.mp.powered = False
        ev = self.wait("event", lambda d: "stopped answering" in d["text"])
        self.assertIn("power", ev["text"])
        self.mp.powered = True
        self.wait("event", lambda d: "answering again" in d["text"])

        # unknown product: explored from its own INFO
        self.s.select(100)
        sel = self.wait("selected", lambda d: d["addr"] == 100, timeout=40)
        self.assertEqual(sel["source"], "explored")
        names = {i["id"]: i for i in sel["items"]}
        self.assertEqual(set(names), {10, 12})
        self.assertEqual(names[10]["size"], 2)       # low byte (BO=1) joined
        vals = self.wait("values", lambda d: d["addr"] == 100)
        v = {i["id"]: i for i in vals["items"]}
        self.assertAlmostEqual(v[10]["value"], 230.0)
        self.assertEqual(v[10]["unit"], "V")
        draft = self.s.draft_profile(100)
        self.assertEqual((draft["family"], draft["type"]), (9, 9))

        self.s.read_item(231, 2, 35, 2)
        r = self.wait("read_result")
        self.assertEqual(r["value"][1], "V")


if __name__ == "__main__":
    unittest.main()
