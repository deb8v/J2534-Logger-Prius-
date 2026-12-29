"""Small reproducible tests, no dependencies or vehicle data needed."""

import unittest, contextlib, tempfile, io, csv, zipfile, shutil
from pathlib import Path
import axis_pack as p


class Test(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.inp = self.base / "Тест каталога" / "ride_01"
        self.inp.mkdir(parents=True)
        self.out = self.base / "output"
        shutil.copyfile(p.HERE / "fields.csv", self.inp / "profile.csv")
        (self.inp / "markers.csv").write_text(
            "t_rel,type,note\n0.7,MARKER,SECRET_PLACE\n1,MARKER,ECO\n", encoding="utf-8"
        )
        (self.inp / "other.bin").write_bytes(b"PRIVATE")
        (self.inp / "can.csv").write_text(
            "t_abs,t_rel,id,dlc,data,decoded,n,flags,role,driver_ts\n1700000000,0,0x1C4,8,0000000000000000,SECRET,1,,background,1700000000\n1700000001,1,0x1C4,8,0100000000000000,SECRET,2,,background,1700000001\n1700000001,1.1,0x333,4,FFEEFFEE,SECRET,3,,background,1700000001\n1700000002,2,0x382,3,1d3800,SECRET,4,,background,1700000002\n",
            encoding="utf-8",
        )
        with p.tab(
            self.inp / "pids.csv",
            ["t_rel", "seq", "header", "mode_pid", "shortname", "name", "value", "units", "quality"],
        ) as w:
            for i, v in enumerate([0, 0, 800, 900, 0, 0]):
                w.writerow([0.5 * i, i + 1, "0x7E2", "2101", "RPM", "SECRET", v, "rpm", "ok"])
                w.writerow([0.5 * i, i + 1, "0x7E2", "2101", "SPD", "SECRET", 0, "km/h", "ok"])
            w.writerow([3, 8, "0x7E2", "2101", "RPM", "SECRET", 700, "rpm", "short"])
        (self.inp / "raw.csv").write_text(
            "seq,t_request_s,t_rel,header,response_id,mode_pid,status,response_hex\n1,0,0.2,0x7E2,0x7EA,2101,ok,610100\n3,0.8,1,0x7E2,0x7EA,2101,ok,610111\n",
            encoding="utf-8",
        )

    def tearDown(self):
        self.tmp.cleanup()

    def pack(self, *options, path=None, expect=0):
        with contextlib.redirect_stdout(io.StringIO()):
            status = p.main([str(path or self.inp), "--out", str(self.out), *options])
        self.assertEqual(status, expect)
        return self.out / "PACK_ride_01"

    def test_privacy_and_fields(self):
        d = self.pack()
        with zipfile.ZipFile(d / "01_AI_START.zip") as z:
            buf = b"".join(z.read(k) for k in z.namelist())
            self.assertNotIn(b"SECRET", buf)
            self.assertNotIn(b"1700000000", buf)
            self.assertNotIn(b"610111", buf)
            self.assertIn(b"ICE_START", buf)
            self.assertIn(b"ICE_STOP", buf)
            self.assertIn(b"MARK_ECO", buf)
            self.assertIn(b"RPM,rpm,6,0,0,900,1.5", buf)
        with zipfile.ZipFile(d / "05_RAW_WINDOWS.zip") as z:
            self.assertNotIn(b"FFEEFFEE", z.read("can_focus.csv"))
            self.assertIn(b"610111", z.read("pid_replies.csv"))
            self.assertIn(b"0100000000000000", z.read("pairs.csv"))

    def test_manual(self):
        d = self.pack("--quick", "--at", "0:01", "--span", "1")
        with zipfile.ZipFile(d / "01_AI_START.zip") as z:
            self.assertNotIn("overview.csv", z.namelist())
            self.assertNotIn("ranges.csv", z.namelist())
            r = list(csv.DictReader(io.StringIO(z.read("focus.csv").decode())))
            self.assertTrue(r)
            self.assertTrue(all(0 <= float(x["t_rel"]) <= 2 for x in r))
        self.assertFalse((d / "LOCAL/BENCH_LOCAL.zip").exists())

    def test_outside_window(self):
        self.pack("--at", "5:05", expect=1)
        self.assertFalse(list(self.out.glob("PACK_*")))

    def test_full_and_again(self):
        d = self.pack("--full")
        with zipfile.ZipFile(d / "LOCAL/FULL_LOGS.zip") as z:
            self.assertNotIn("other.bin", z.namelist())
            for item in z.namelist():
                self.assertEqual(z.read(item), (self.inp / item).read_bytes())
        self.pack()
        self.assertTrue((self.out / "PACK_ride_01_2" / "INDEX.html").exists())

    def test_from_zip(self):
        file = self.base / "test.zip"
        with zipfile.ZipFile(file, "w") as z:
            for f in self.inp.iterdir():
                z.write(f, "ride_01/" + f.name)
        self.pack(path=file)
        self.assertTrue((self.out / "PACK_test" / "INDEX.html").exists())

    def test_timing(self):
        self.assertAlmostEqual(p.stamp_arg("1:02:03,5"), 3723.5)
        self.assertEqual(p.passive_fields("382", bytes.fromhex("063800"))["SET_C"], 18.5)
        self.assertEqual(p.passive_fields("382", bytes.fromhex("393800"))["SET_C"], "OFF")
        self.assertRaises(ValueError, p.stamp_arg, "nan")


if __name__ == "__main__":
    unittest.main()
