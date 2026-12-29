"""Offline-only checks using fake messages and the in-memory python-can virtual bus."""

import io, contextlib, csv, tempfile, time, unittest
from pathlib import Path
from types import SimpleNamespace
import can_live_t16 as app
import scope16
import json
from urllib.request import build_opener, ProxyHandler, Request
from urllib.error import HTTPError
from urllib.parse import urlsplit

try:
    import can
except ImportError:
    can = None

PROFILE = app.DEFAULT


def read(path):
    with path.open(encoding="utf-8", newline="") as f:
        return list(csv.DictReader(f))


def frame(arbitration_id, data, **kw):
    return SimpleNamespace(arbitration_id=arbitration_id, data=data, **kw)


class Dummy:
    def __init__(self):
        self.sent = []

    def send(self, m):
        self.sent.append(m)


class Tests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.groups = app.load(PROFILE)
        self.a = app.options(["--plain", "--out", str(self.root / "ride"), "--csv", str(PROFILE)])

    def tearDown(self):
        self.temp.cleanup()

    def test_observations(self):
        def read_obs(h, d):
            return {k: x for k, x, _ in scope16.observed(h, bytes.fromhex(d))}

        self.assertEqual(read_obs(0x3BC, "0400000000800000"), {"MODE": "POWER", "GEAR": "D?"})
        self.assertEqual(read_obs(0x3BC, "0000000000030000"), {"MODE": "ECO", "GEAR": "B?"})
        self.assertEqual(read_obs(0x3BC, "0020000000000000"), {"MODE": "Normal", "GEAR": "P?"})
        self.assertEqual(read_obs(0x3BC, "0000000000000000")["GEAR"], None)
        for word, expected in [(6, 18.5), (14, 22.5), (15, 23), (29, 30), (57, "OFF"), (45, None)]:
            self.assertEqual(read_obs(0x382, f"{word:02x}3800")["SET"], expected)
        self.assertEqual(read_obs(0x382, "0938"), {})
        self.assertEqual(read_obs(0x1C4, "0684000000000057"), {"RAW": 1668})
        self.assertNotIn("67.67", app.decode_AA(bytes.fromhex("1a6f" * 4)))

    def test_freshness(self):
        d = {"IB": (10.0, 2, 0.75), "VL": (230.0, 2.2, 0.75)}
        self.assertAlmostEqual(scope16.power(d, 2.25), 2.3)
        self.assertIsNone(scope16.power(d, 3.0))
        d["VL"] = (230.0, 2.6, 0.75)
        self.assertIsNone(scope16.power(d, 2.65))
        d["IB"] = (0.0, 2.6, 0.75)
        self.assertEqual(scope16.power(d, 2.65), 0.0)

    def test_web(self):
        # Isolated loopback service without any CAN device.
        r = app.Recorder(self.a, Dummy(), frame, self.groups, self.root)
        disk = app.Disk(r, None)
        scope = disk.scope
        scope.frame(0.3, 1, 0x382, bytes.fromhex("0e3800"))
        scope.reply(0.4, (0x7E2, "2101"), "ok", [("RPM", "Engine", "1234", "rpm", "ok")])
        scope.publish(0.5, disk)
        self.assertEqual(json.loads(scope.latest())["p"]["RPM"][0], 1234.0)
        self.assertEqual(json.loads(scope.latest())["p"]["SET"][0], 22.5)
        with contextlib.redirect_stdout(io.StringIO()):
            panel = app.Dashboard(scope, app.LABELS, False)
        try:
            op = build_opener(ProxyHandler({}))
            base = panel.url
            host = "http://" + urlsplit(base).netloc

            def command(s, origin=host):
                req = Request(
                    base + s, method="POST", data=b"", headers={"Origin": origin, "X-Axis": "16"}
                )
                with op.open(req, timeout=2) as resp:
                    return resp.status

            with op.open(base, timeout=2) as resp:
                self.assertIn(b"const online=true;", resp.read())
            with op.open(base + "live", timeout=2) as resp:
                self.assertEqual(json.load(resp)["p"]["RPM"][0], 1234)
            self.assertRaises(HTTPError, command, "x")
            self.assertRaises(HTTPError, command, "m", "http://example.invalid")
            self.assertTrue(r.commands.empty())
            self.assertEqual(command("i"), 204)
            r.controls()
            self.assertEqual(r.last_mark[1], "VIDEO_SYNC")
            self.assertEqual(r.stats["sent"], 0)
            self.assertEqual(command("stop"), 204)
            self.assertTrue(r.stop.is_set())
        finally:
            panel.close()

    def test_schedule(self):
        self.assertEqual(len(self.groups), 14)
        self.assertEqual(sum(map(len, self.groups.values())), 74)
        plan = app.plan_for(self.groups, PROFILE.with_name("schedule.csv"))
        self.assertEqual(plan, app.plan_for(self.groups))
        periods = {k: [] for k in plan}
        s = app.Planner(plan)
        for i in range(2500):
            t = i / 100.0
            k = s.choose(t, set())
            if k:
                s.started(k, t)
                periods[k].append(t)
        for k, times in periods.items():
            self.assertTrue(
                all(b - a >= plan[k][1] * 0.001 - 1e-8 for a, b in zip(times, times[1:]))
            )
            self.assertGreater(len(times), 5)
        self.assertGreater(len(periods[0x7E2, "2101"]), 8 * len(periods[0x7E2, "2187"]))
        # High priority wins at equal due time. A late slow group can still run.
        a, b = (0x7E2, "2101"), (0x7E2, "2187")
        p = app.Planner({b: (4, 2000), a: (1, 200)})
        self.assertEqual(p.choose(0.1, set()), a)
        p.started(a, 0.1)
        self.assertEqual(p.choose(0.35, set()), b)
        self.assertEqual(p.choose(0.35, {b}), a)
        s = PROFILE.with_name("schedule.csv").read_text(encoding="utf-8")
        f = self.root / "custom.csv"
        f.write_text(s.replace("2187,1,4,2000", "2187,0,4,8000"), encoding="utf-8")
        self.assertNotIn((0x7E2, "2187"), app.plan_for(self.groups, f))
        f.write_text(s.replace("2187,1,4", "2187,1,9"), encoding="utf-8")
        self.assertRaises(ValueError, app.plan_for, self.groups, f)
        self.assertRaises(ValueError, app.calc, '__import__("sys")')

    def test_grid_periods_and_layout(self):
        import bench_grid

        self.assertEqual("фгдщезйч".translate(app.RU_LAYOUT), "aulotpqx")
        # A long-period item must not be discarded just before its next reading.
        p = self.root / "pids.csv"
        p.write_text(
            "t_rel,header,mode_pid,shortname,units,quality,value\n0.0,0x7E2,2181,V01,V,ok,15\n0.0,0x7E2,2101,RPM,rpm,ok,100\n5.0,0x7E2,2101,RPM,rpm,ok,101\n",
            encoding="utf-8",
        )
        out = self.root / "grid.csv"
        bench_grid.grid(p, out, 1, PROFILE.with_name("schedule.csv"))
        rows = read(out)
        self.assertEqual(rows[1]["RPM"], "")
        self.assertEqual(rows[4]["V01"], "15")
        self.assertEqual(rows[5]["V01"], "")

    def test_matching(self):
        bus = Dummy()
        r = app.Recorder(self.a, bus, frame, self.groups, self.root)

        def rx(h, raw, **kw):
            r.receive(frame(h, bytes.fromhex(raw), **kw), r.clock())

        rx(0x7EA, "100A619880626693")
        r.begin((0x7E2, "2198"))
        rx(0x7E2, "0221980000000000", is_rx=True)
        rx(0x7E2, "0221980000000000", is_rx=False)
        rx(0x7EA, "0361FF3300000000")
        rx(0x7EA, "0361983300000000", is_extended_id=True)
        rx(0x7EA, "100A619880626693")
        rx(0x49A, "00000000000032A0")
        rx(0x7EA, "2100727872")
        rx(0x7EA, "03619833")
        self.assertIsNone(r.pending)
        self.assertEqual([x.data[:3].hex() for x in bus.sent], ["022198", "300000"])
        self.assertEqual(r.stats["received_background"], 5)
        self.assertEqual(r.stats["received_possible_echo"], 1)
        self.assertEqual(r.stats["received_echo"], 1)
        self.assertEqual(r.stats["status_ok"], 1)
        r.begin((0x7E2, "2198"))
        rx(0x7EA, "100A619880626693")
        rx(0x7EA, "2200727872")
        self.assertEqual(r.stats["status_bad_sequence"], 1)
        r.begin((0x7E2, "2198"))
        rx(0x7EA, "037F2178")
        rx(0x7EA, "037F2131")
        self.assertEqual(r.stats["status_negative"], 1)
        r.begin((0x7E2, "2198"))
        rx(0x7EA, "03619880")
        rows = [p[-1] for p in list(r.work.queue) if p[0] == "result"]
        self.assertEqual(rows[0]["payload"].hex(), "61988062669300727872")
        self.assertEqual(
            list(app.decode(self.groups[0x7E2, "2198"], rows[-1]["payload"][2:]))[0][-1], "short"
        )

    def test_queue_loss_and_no_tx(self):
        self.a.queue_size = 1
        b = Dummy()
        r = app.Recorder(self.a, b, frame, {}, self.root)
        r.commands.put(("x", 0))
        r.controls()
        self.assertFalse(r.polling)
        r.receive(frame(1, b"123"), 0.1)
        r.receive(frame(2, b"123"), 0.2)
        self.assertEqual(r.stats["queue_lost"], 1)
        self.assertEqual(len(b.sent), 0)

    def test_off_during_poll(self):
        b = Dummy()
        r = app.Recorder(self.a, b, frame, self.groups, self.root)
        r.begin((0x7E2, "2198"))
        r.commands.put(("x", 0))
        r.controls()
        self.assertFalse(r.polling)
        r.receive(frame(0x7EA, bytes.fromhex("100A619880626693")), r.clock())
        r.receive(frame(0x7EA, bytes.fromhex("2100727872")), r.clock())
        self.assertEqual(r.stats["status_ok"], 1)

        def fail(m):
            raise OSError()

        b.send = fail
        r.begin((0x7E2, "2198"))
        self.assertFalse(r.polling)
        self.assertEqual(r.stats["status_send_error"], 1)

    @unittest.skipUnless(can, "optional python-can virtual test")
    def test_passive_virtual(self):
        channel = "T16-test-" + self.temp.name
        with (
            can.Bus(interface="virtual", channel=channel) as a,
            can.Bus(interface="virtual", channel=channel) as b,
        ):

            def drive(r):
                # Generated data stays on a process-local virtual interface.
                for i in range(2000):
                    b.send(
                        can.Message(
                            arbitration_id=0x456, data=[i % 256], is_extended_id=bool(i % 2)
                        )
                    )
                b.send(
                    can.Message(arbitration_id=0x7EA, is_extended_id=False, data=[3, 0x61, 0x98, 0])
                )
                b.send(
                    can.Message(
                        arbitration_id=0x456, is_extended_id=False, is_remote_frame=True, dlc=4
                    )
                )
                r.commands.put(("m", r.clock()))
                r.commands.put(("a", r.clock()))
                r.commands.put(("u", r.clock()))
                deadline = time.monotonic() + 3
                while r.stats["rx"] < 2002 and time.monotonic() < deadline:
                    time.sleep(0.005)
                self.assertIsNone(b.recv(timeout=0))

            with contextlib.redirect_stdout(io.StringIO()):
                info = app.run_logger(self.a, a, can.Message, {}, {}, None, drive)
            self.assertEqual(info["background_saved"], 2002)
            self.assertEqual(info["all_saved"], 2002)
            self.assertEqual(info["tx_sent"], 0)
            self.assertEqual(info["queue_lost"], 0)
            self.assertEqual(
                [x["note"] for x in read(self.a.out / "markers.csv")], ["MARK", "ARM", "DISARM"]
            )
            self.assertEqual(len(read(self.a.out / "counts.csv")), 4)
            self.assertFalse((self.a.out / "raw.csv").exists())
            self.assertEqual(read(self.a.out / "can.csv")[-1]["dlc"], "4")

    @unittest.skipUnless(can, "optional python-can virtual test")
    def test_combined_virtual(self):
        name = "T16-read-" + self.temp.name
        with (
            can.Bus(interface="virtual", channel=name, receive_own_messages=True) as a,
            can.Bus(interface="virtual", channel=name) as b,
        ):
            g = {(0x7E2, "2198"): self.groups[0x7E2, "2198"]}

            def drive(r):
                for _ in range(3):
                    req = b.recv(timeout=1.0)
                    self.assertEqual(req.data[:3], bytes.fromhex("022198"))

                    def give(x):
                        b.send(
                            can.Message(
                                arbitration_id=0x7EA, is_extended_id=False, data=bytes.fromhex(x)
                            )
                        )

                    give("0361FF01")
                    give("100A619880626693")
                    self.assertEqual(b.recv(timeout=1.0).data[0], 0x30)
                    give("2100727872")
                end = time.monotonic() + 0.1
                while r.stats["status_ok"] < 3 and time.monotonic() < end:
                    time.sleep(0.001)

            with contextlib.redirect_stdout(io.StringIO()):
                info = app.run_logger(self.a, a, can.Message, g, app.plan_for(g), None, drive)
                app.replay(SimpleNamespace(raw=self.a.out / "raw.csv", out=self.root / "replay"), g)
            self.assertEqual(info["background_saved"], 3)
            self.assertEqual(info["stats"]["status_ok"], 3)
            self.assertEqual(info["tx_sent"], 6)
            self.assertEqual(read(self.a.out / "pids.csv"), read(self.root / "replay/pids.csv"))
            self.assertTrue(all(x["data"] == "0361ff01" for x in read(self.a.out / "can.csv")))
            self.assertGreaterEqual(
                float(read(self.a.out / "timing.csv")[0]["request_median_ms"]), 199
            )


if __name__ == "__main__":
    unittest.main()
