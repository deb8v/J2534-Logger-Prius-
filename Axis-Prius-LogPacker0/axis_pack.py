#!/usr/bin/env python3
"""Axis T17. Offline log packer for the Prius ZVW30 T14–T16 recorders. Python 3.9+."""

import argparse, csv, io, json, math, os, re, shutil, sys, tempfile, time, zipfile
from bisect import bisect_right
from collections import Counter, defaultdict
from contextlib import contextmanager, ExitStack
from heapq import merge
from pathlib import Path, PurePosixPath
import html

HERE = Path(__file__).resolve().parent
NAMES = set(
    "session.json markers.csv counts.csv events.csv background.log selected_can.log all_frames.csv can.csv raw.csv pids.csv profile.csv timing.csv schedule.csv passive.csv".split()
)
SIGNATURES = {"pids.csv", "can.csv", "all_frames.csv", "passive.csv"}
RELEVANT = {"1C4", "3BC", "381", "382"}
CAN = RELEVANT | {"0AA", "0B4", "49A", "49B", "039", "245", "247"}
MARKS = set(
    "POWER PWR ECO NORMAL B D EV PARK BRND MARK CLIMATE VIDEO_SYNC SCENE_6 SCENE_7 SCENE_8 SCENE_9 SCENE_0".split()
)


def dictionary(file):
    with open(HERE / file, encoding="utf-8-sig", newline="") as f:
        return list(csv.DictReader(f))


FIELD = {x["ShortName"]: x for x in dictionary("fields.csv")}
GROUP = {k: f"{int(x['Header'], 16):03X}/{x['ModeAndPID']}" for k, x in FIELD.items()}
PERIOD = {
    f"{int(x['header'], 16):03X}/{x['mode_pid']}": int(x["period_ms"]) for x in dictionary("periods.csv")
}
BLOCKS = ["V%02d" % j for j in range(1, 15)]
EXTRA = "MODE RANGE SET_C FAN ICE_WORD P_EST_KW SPREAD_V".split()
COLS = list(FIELD) + EXTRA
GI = list(PERIOD)
UNITS = {k: x["Units"] for k, x in FIELD.items()}
UNITS.update(SET_C="C", FAN="code", ICE_WORD="raw", P_EST_KW="kW", SPREAD_V="V")
FOCUS = "RPM TGT REQ SPD PED SOC IB LIMC LIMD ECT VL VH P_EST_KW MG1RPM MG2RPM MODE RANGE SET_C FAN ICE_WORD SPREAD_V".split()
TOPICS = {
    "02_HYBRID": "SPD PED LOAD RPM TGT REQ TRQ WARM STOPFC ECT IAT SOC IB VL VH P_EST_KW LIMC LIMD MG1RPM MG1T MG1EX MG2RPM MG2T MG2EX REGEN WCP MODE RANGE SET_C ICE_WORD".split(),
    "03_BATTERY": "SOC SDEL IB IB_RAW LIMC LIMD C_RAW D_RAW VL VH VB P_EST_KW BOOST BCU BCL TB1 TB2 TB3 TBIN SPREAD_V RPM SPD MG1EX MG2EX REGEN".split()
    + BLOCKS,
    "04_MODES_CLIMATE": "MODE RANGE SET_C FAN ICE_WORD RPM REQ TGT SPD PED SOC IB ECT IAT TEMP WARM STOPFC ACW SH1 SH2 SL1 SL2".split(),
}
TTL = {"ICE_WORD": 0.35, "MODE": 2.4, "RANGE": 2.4, "SET_C": 6.5, "FAN": 6.5}
SOURCE = {
    **GROUP,
    "ICE_WORD": "1C4",
    "MODE": "3BC",
    "RANGE": "3BC",
    "SET_C": "382",
    "FAN": "381",
    "SPREAD_V": "7E2/2181",
}


def size(b):
    return f"{b / 1048576:.2f} MiB" if b >= 1048576 else f"{b / 1024:.1f} KiB"


def progress(s):
    print(s, flush=True)


def num(x):
    v = float(x)
    if not math.isfinite(v) or abs(v) > 1e12:
        raise ValueError("Некорректное число")
    return v


def stamp(x):
    v = num(x)
    if v < 0 or v > 365 * 86400:
        raise ValueError("Некорректное относительное время")
    return v


def fmt(x):
    if x is None:
        return ""
    if type(x) in (float, int):
        return f"{x:.6f}".rstrip("0").rstrip(".") if x else "0"
    return str(x)


def cell(x):
    return fmt(x) if x is not None else "—"


def clock(t):
    return f"{int(t // 60):02d}:{t % 60:06.3f}"


def stamp_arg(s):
    a = s.strip().replace(",", ".").split(":")
    if not 1 <= len(a) <= 3:
        raise ValueError("Формат времени ЧЧ:ММ:СС или секунды")
    return stamp(sum(stamp(x) * 60**i for i, x in enumerate(reversed(a))))


def slug(z):
    return str(z).strip().upper().removeprefix("0X").zfill(3)


def group(h, p):
    return slug(h) + "/" + p.strip().upper()


def selected_dir(p):
    return p.is_dir() and not p.is_symlink() and any((p / n).is_file() for n in SIGNATURES)


class Input:
    def __init__(self, path):
        self.path = path
        self.z = None
        self.map = {}
        self.sig = {}

    def __enter__(self):
        try:
            if self.path.is_dir():
                for p in self.path.iterdir():
                    if p.name.lower() in NAMES and p.is_file() and not p.is_symlink():
                        s = p.stat()
                        self.map[p.name.lower()] = p
                        self.sig[p.name.lower()] = (s.st_size, s.st_mtime_ns)
            else:
                self.z = zipfile.ZipFile(self.path)
                sets = defaultdict(dict)
                for zi in self.z.infolist():
                    name = PurePosixPath(zi.filename.replace("\\", "/"))
                    key = name.name.lower()
                    if key not in NAMES or zi.is_dir() or "__MACOSX" in name.parts:
                        continue
                    if key in sets[name.parent]:
                        raise ValueError(
                            "В ZIP есть повторяющиеся имена. Выбери одну распакованную папку."
                        )
                    sets[name.parent][key] = zi
                roots = [m for m in sets.values() if SIGNATURES.intersection(m)]
                if len(roots) != 1:
                    raise ValueError(
                        "В ZIP нужен один сеанс T14–T16. Для нескольких укажи их общую распакованную папку."
                    )
                self.map = roots[0]
                self.sig = {k: (v.file_size, 0) for k, v in self.map.items()}
            if not SIGNATURES.intersection(self.map):
                raise ValueError("Не найдены журналы T14–T16.")
            self.total = sum(s[0] for s in self.sig.values())
            return self
        except Exception:
            if self.z:
                self.z.close()
            raise

    def __exit__(self, *args):
        if self.z:
            self.z.close()

    def verify(self):
        if self.z:
            return
        for k, p in self.map.items():
            s = p.stat()
            if (s.st_size, s.st_mtime_ns) != self.sig[k]:
                raise RuntimeError("Файлы изменились. Останови регистратор и повтори запуск.")

    def binary(self, name):
        return self.z.open(self.map[name]) if self.z else open(self.map[name], "rb", buffering=524288)

    def text(self, name):
        return io.TextIOWrapper(self.binary(name), encoding="utf-8-sig", errors="replace", newline="")

    def objects(self, name, delim=","):
        if name in self.map:
            with self.text(name) as f:
                yield from csv.DictReader(f, delimiter=delim)

    def meta(self):
        if "session.json" not in self.map or self.sig["session.json"][0] > 3000000:
            return {}
        try:
            with self.text("session.json") as f:
                m = json.load(f)
            return m if isinstance(m, dict) else {}
        except (ValueError, OSError):
            return {}

    def rows(self, name, req):
        with self.text(name) as f:
            rd = csv.reader(f)
            head = next(rd, [])
            if not set(req).issubset(head):
                raise ValueError(name + " имеет другую структуру. Нужен формат Axis T14–T16.")
            yield head
            yield from rd


@contextmanager
def tab(path, fields):
    with open(path, "w", encoding="utf-8", newline="", buffering=262144) as f:
        wr = csv.writer(f, lineterminator="\n")
        wr.writerow(fields)
        yield wr


def read_period(src):
    plan = PERIOD.copy()
    if "schedule.csv" in src.map:
        with src.text("schedule.csv") as f:
            sep = ";" if ";" in f.readline() else ","
        for row in src.objects("schedule.csv", sep):
            try:
                k = group(row["header"], row["mode_pid"])
                v = int(row["period_ms"])
                if k in plan and 20 <= v <= 3600000:
                    plan[k] = v
            except (TypeError, KeyError, ValueError, AttributeError):
                pass
    return plan


def passive_fields(h, b):
    if h == "1C4" and len(b) == 8:
        return {"ICE_WORD": int.from_bytes(b[:2], "big")}
    if h == "3BC" and len(b) == 8:
        mode = {(False, False): "Normal", (True, False): "POWER", (False, True): "ECO"}.get(
            (bool(b[0] & 4), bool(b[5] & 1))
        )
        gear = {(True, 0): "P?", (False, 128): "D?", (False, 2): "B?"}.get((bool(b[1] & 32), b[5] & 130))
        return {"MODE": mode, "RANGE": gear}
    if h == "382" and len(b) == 3:
        return {"SET_C": "OFF" if b[0] == 57 else b[0] / 2 + 15.5 if 6 <= b[0] <= 29 else None}
    if h == "381" and len(b) == 8:
        return {"FAN": b[2] if b[2] <= 7 else None}
    return {}


def canfile(src):
    return next((n for n in ("can.csv", "all_frames.csv", "passive.csv") if n in src.map), None)


def can_rows(src, name, ids, errors):
    if not name:
        return
    col = "hex" if name == "passive.csv" else "data"
    it = src.rows(name, ["t_rel", "id", col])
    head = next(it)
    tt, ii, dd = [head.index(k) for k in ("t_rel", "id", col)]
    nn = head.index("n") if "n" in head else None
    ff = head.index("flags") if "flags" in head else None
    dr = head.index("direction") if "direction" in head else None
    lookup = {a: h for h in ids for a in ("0x" + h, "0X" + h, h, "0x" + h.lower(), h.lower())}
    prev = -1
    for j, r in enumerate(it):
        if j > 0 and j % 1500000 == 0:
            progress("  " + name + " · " + str(j // 1000) + " тыс. строк")
        try:
            h = lookup.get(r[ii])
            if not h or (ff is not None and r[ff]) or (dr is not None and r[dr] != "RX"):
                continue
            t = stamp(r[tt])
            if t < prev:
                errors["can_order"] += 1
                continue
            prev = t
            v = bytes.fromhex(r[dd])
            if len(v) > 8:
                continue
            yield t, (int(r[nn]) if nn is not None else j + 1), h, v
        except (IndexError, ValueError):
            errors["can_bad"] += 1


def can_stream(src, err):
    name = (
        "passive.csv" if "passive.csv" in src.map and src.sig["passive.csv"][0] > 125 else canfile(src)
    )
    if name:
        progress("  Источник CAN · " + name)
    for t, n, h, b in can_rows(src, name, RELEVANT, err):
        vals = passive_fields(h, b)
        if vals:
            yield t, h, n, vals


def pid_stream(src, err):
    if "pids.csv" not in src.map:
        return
    it = src.rows("pids.csv", ["t_rel", "header", "seq", "mode_pid", "shortname", "value", "quality"])
    head = next(it)
    tt, hh, ss, mm, kk, vv, qq = [
        head.index(x) for x in ("t_rel", "header", "seq", "mode_pid", "shortname", "value", "quality")
    ]
    prev = -1
    key = None
    vals = {}
    for j, r in enumerate(it):
        if j and j % 1000000 == 0:
            progress("  pids.csv · " + str(j // 1000) + " тыс. строк")
        try:
            k = r[kk]
            if k not in FIELD:
                err["other_field"] += 1
                continue
            g = group(r[hh], r[mm])
            if GROUP[k] != g:
                err["other_group"] += 1
                continue
            t = stamp(r[tt])
            seq = int(r[ss])
            if t < prev:
                err["pid_order"] += 1
                continue
            if key != (t, g, seq):
                if vals:
                    yield (*key, vals)
                key = (t, g, seq)
                vals = {}
                prev = t
            if r[qq] != "ok" or not r[vv]:
                err["pid_quality"] += 1
                vals[k] = None
            else:
                vals[k] = num(r[vv])
        except (IndexError, ValueError):
            err["pid_bad"] += 1
    if vals:
        yield (*key, vals)


def markers(src, err):
    name = "markers.csv" if "markers.csv" in src.map else "events.csv"
    if name == "events.csv" and "pids.csv" not in src.map:
        return
    for row in src.objects(name):
        try:
            if row["type"].upper() != "MARKER":
                continue
            tag = row["note"].strip().upper()
            if tag in MARKS:
                yield stamp(row["t_rel"]), tag
            else:
                err["omitted_notes"] += 1
        except (TypeError, KeyError, ValueError, AttributeError):
            err["marker_bad"] += 1


def pct(counter, p):
    total = sum(counter.values())
    i = 0
    for k in sorted(counter):
        i += counter[k]
        if i >= total * p:
            return k
    return ""


def ntime(x):
    try:
        return stamp(x)
    except (ValueError, TypeError):
        return 0


# Event labels are observations or selection criteria, not diagnoses.
HYB = "02_HYBRID"
BAT = "03_BATTERY"
MOD = "04_MODES_CLIMATE"
EVENT_KEYS = ["t_rel", "topic", "event", "source", "reference", "previous", "value", "rank_score"]


def event_line(x):
    return list(map(fmt, x))


class Capture:
    def __init__(self, src, work, points):
        self.src = src
        self.work = work
        self.m = src.meta()
        self.notes = Counter()
        self.plan = read_period(src)
        self.ttl = {**TTL, **{k: max(0.75, self.plan[g] * 0.0018) for k, g in GROUP.items()}}
        self.ttl["SPREAD_V"] = self.ttl["V01"]
        self.ttl["P_EST_KW"] = 0.75
        self.t0 = None
        self.end = 0
        self.lag = defaultdict(Counter)
        self.last = {}
        self.counts = Counter()
        self.current = {}
        self.when = {}
        self.ranges = {}
        self.n = Counter()
        self.states = {}
        self.history = defaultdict(list)
        self.freq = Counter()
        self.manual = points
        self.lastpoint = {}
        self.profile_ok = set()
        self.vlimit = {}
        for d in src.objects("profile.csv"):
            k = d.get("ShortName", "")
            if (
                k in FIELD
                and group(d.get("Header") or "", d.get("ModeAndPID") or "") == GROUP[k]
                and d.get("Equation") == FIELD[k]["Equation"]
            ):
                self.profile_ok.add(k)

    def value(self, k, t):
        if k not in self.when or not 0 <= t - self.when[k] <= self.ttl[k]:
            return None
        return self.current.get(k)

    def event(self, t, topic, tag, key, ref, before=None, after=None, score=1):
        x = (t, topic, tag, key, ref, before, after, round(score, 4))
        self.ew.writerow(event_line(x))
        self.freq[tag] += 1
        pool = self.history[tag]
        # Hold a small set of non-adjacent examples per type.
        for j in range(len(pool) - 1, -1, -1):
            if abs(pool[j][0] - t) < 5:
                if pool[j][-1] < score:
                    pool[j] = x
                return
        if len(pool) < 64:
            pool.append(x)
        else:
            ix = min(range(1, 63), key=lambda j: pool[j][-1])
            if score > pool[ix][-1]:
                pool[ix] = x
            elif t > pool[-1][0]:
                pool[-1] = x

    def update(self, t, g, ref, vals):
        if self.t0 is None:
            self.t0 = t
        self.end = max(t, self.end)
        self.counts[g] += 1
        if g in self.last:
            ms = int(round((t - self.last[g]) * 1000))
            self.lag[g][min(60000, ms)] += 1
        self.last[g] = t
        if "V01" in vals and all(vals.get(k) != None for k in BLOCKS):
            v = [vals[k] for k in BLOCKS]
            vals["SPREAD_V"] = max(v) - min(v)
        if "IB" in vals or "VL" in vals:
            other = "VL" if "IB" in vals else "IB"
            v = self.value(other, t)
            u = vals["IB"] if other == "VL" else vals["VL"]
            vals["P_EST_KW"] = (
                u * v / 1000 if u != None and v != None and t - self.when[other] <= 0.45 else None
            )
        for k, v in vals.items():
            old = self.value(k, t)
            self.current[k] = v
            self.when[k] = t
            if v is None:
                continue
            self.n[k] += 1
            if isinstance(v, (float, int)):
                r = self.ranges.setdefault(k, [v, t, v, t, g, ref, g, ref])
                if v < r[0]:
                    r[0:2] = [v, t]
                    r[4:6] = [g, ref]
                if v > r[2]:
                    r[2:4] = [v, t]
                    r[6:8] = [g, ref]
            if k in ("RPM", "ICE_WORD"):
                state = self.states.get(k)
                if old is None:
                    state = None
                new = (v > 0) if k == "ICE_WORD" else (True if v >= 400 else False if v <= 50 else state)
                if state != None and new != state:
                    self.event(
                        t,
                        HYB,
                        ("ICE_" if k == "RPM" else "RAW_1C4_") + ("START" if new else "STOP"),
                        g,
                        ref,
                        old,
                        v,
                        70 if k == "RPM" else 52,
                    )
                self.states[k] = new
            elif k in ("MODE", "RANGE"):
                prev = self.lastpoint.get(k)
                if prev and t - prev[0] <= 2.6 and v != prev[1]:
                    self.event(t, MOD, k + "_" + v.replace("?", "").upper(), g, ref, prev[1], v, 67)
                self.lastpoint[k] = (t, v)
            elif old is not None and v != old:
                if k == "SET_C":
                    kind = (
                        "CLIMATE_OFF"
                        if v == "OFF"
                        else "CLIMATE_ON"
                        if old == "OFF"
                        else "HEAT_UP"
                        if v > old
                        else "HEAT_DOWN"
                    )
                    self.event(
                        t,
                        MOD,
                        kind,
                        g,
                        ref,
                        old,
                        v,
                        53 if kind.startswith("CLIMATE") else (20 + v if kind == "HEAT_UP" else 47 - v),
                    )
                elif k in ("WARM", "STOPFC", "REGEN"):
                    self.event(t, HYB, k + "_" + str(int(v)), g, ref, old, v, 42)
                elif k in ("LIMC", "LIMD", "PED", "TGT", "VH", "IB", "REQ"):
                    scale = {"LIMC": 1, "LIMD": 1, "PED": 8, "TGT": 300, "VH": 40, "IB": 20, "REQ": 6}
                    delta = abs(v - old)
                    if delta >= scale[k]:
                        self.event(
                            t,
                            BAT if k in ("IB", "LIMC", "LIMD", "VH") else HYB,
                            k + ("_UP" if v > old else "_DOWN"),
                            g,
                            ref,
                            old,
                            v,
                            38 + min(25, 2 * delta / scale[k]),
                        )
        if "RPM" in vals or "TGT" in vals:
            rpm, tgt = self.value("RPM", t), self.value("TGT", t)
            if None not in (rpm, tgt) and abs(self.when["RPM"] - self.when["TGT"]) <= 0.35:
                diff = abs(rpm - tgt)
                if diff > self.vlimit.get("RPM_GAP", (0,))[0]:
                    self.vlimit["RPM_GAP"] = (diff, t, g, ref, tgt, rpm)

    def targets(self):
        for k in (
            "SPD",
            "SOC",
            "IB",
            "LIMC",
            "LIMD",
            "VL",
            "VH",
            "P_EST_KW",
            "SPREAD_V",
            "TB1",
            "TB2",
            "TB3",
            "REQ",
            "MG1RPM",
            "MG2RPM",
            "RPM",
            "PED",
            "ECT",
            "SET_C",
        ):
            if k not in self.ranges:
                continue
            lo, tl, hi, th, gl, rl, gh, rh = self.ranges[k]
            if hi - lo < 1e-8:
                continue
            topic = (
                HYB
                if k in ("SPD", "REQ", "RPM", "PED", "MG1RPM", "MG2RPM", "ECT")
                else MOD
                if k == "SET_C"
                else BAT
            )
            if k in ("SOC", "IB", "LIMC", "LIMD", "P_EST_KW", "VL", "SET_C", "ECT"):
                self.event(tl, topic, k + "_MIN", gl, rl, None, lo, 47)
            self.event(
                th,
                topic,
                k + "_MAX",
                gh,
                rh,
                None,
                hi,
                60 if k in ("SPREAD_V", "VH", "IB", "P_EST_KW", "SPD") else 45,
            )
        for k, (diff, t, g, ref, tgt, rpm) in self.vlimit.items():
            self.event(t, HYB, k, g, ref, tgt, rpm, 54)

    def sample(self, t):
        vals = [self.value(k, t) for k in COLS]
        if all(v is None for v in vals):
            return
        self.tw.writerow(
            [fmt(t), *[fmt(x) for x in vals], *[fmt(self.last.get(g)) for g in GI + sorted(RELEVANT)]]
        )

    def run(self):
        times = ["t_" + g for g in GI + sorted(RELEVANT)]
        with (
            tab(self.work / "series.csv", ["t_rel", *COLS, *times]) as self.tw,
            tab(self.work / "events.csv", EVENT_KEYS) as self.ew,
        ):
            tick = None
            streams = merge(
                pid_stream(self.src, self.notes), can_stream(self.src, self.notes), key=lambda u: u[0]
            )
            for t, g, ref, vals in streams:
                if tick is None:
                    tick = int(math.ceil(t * 5))
                while tick / 5 < t:
                    if tick / 5 > self.end + max(8, max(self.plan.values()) * 0.002):
                        tick = int(math.ceil(t * 5))
                        break
                    self.sample(tick / 5)
                    tick += 1
                self.update(t, g, ref, vals)
            if self.t0 is not None:
                self.sample(self.end)
            self.end = max(self.end, ntime(self.m.get("elapsed_s")))
            for t, note in markers(self.src, self.notes):
                self.event(
                    t,
                    MOD,
                    "MARK_" + note,
                    "MARK",
                    "",
                    None,
                    None,
                    68 if note in ("MARK", "VIDEO_SYNC") else 51,
                )
                self.end = max(t, self.end)
            self.targets()
            if self.t0 is None:
                raise ValueError(
                    "Нет данных T14–T16 для профиля ZVW30. Нужны pids.csv либо кадры 1C4, 381, 382 или 3BC."
                )
            for t in self.manual:
                if t > self.end:
                    raise ValueError(f"Время {fmt(t)} с выходит за пределы сеанса {fmt(self.end)} с")
            for g, count in self.counts.items():
                if g in GI and self.lag[g] and pct(self.lag[g], 0.95) > 1.5 * self.plan[g]:
                    self.notes["slow_groups"] += 1
        with tab(
            self.work / "ranges.csv",
            ["field", "units", "valid", "min", "min_t", "max", "max_t", "source"],
        ) as w:
            for k in COLS:
                if k in self.n:
                    w.writerow(
                        [
                            k,
                            UNITS.get(k, ""),
                            self.n[k],
                            *map(fmt, self.ranges.get(k, [None] * 4)[:4]),
                            SOURCE.get(k, "VL*IB/1000"),
                        ]
                    )
        with tab(
            self.work / "timing.csv",
            ["group", "samples", "target_ms", "median_ms", "p95_ms", "max_ms_capped_60000"],
        ) as w:
            for k in sorted(self.counts):
                h = self.lag[k]
                w.writerow(
                    [
                        k,
                        self.counts[k],
                        self.plan.get(k, ""),
                        pct(h, 0.5),
                        pct(h, 0.95),
                        max(h, default=""),
                    ]
                )
        with tab(
            self.work / "signals.csv",
            ["source", "field", "unit", "description", "formula_verified_profile"],
        ) as w:
            for k, x in FIELD.items():
                if k in self.n:
                    w.writerow(
                        [
                            GROUP[k],
                            k,
                            x["Units"],
                            x["Name"],
                            x["Equation"] if k in self.profile_ok else "",
                        ]
                    )

    def choose(self, topic=None, limit=14, dist=10):
        if self.manual:
            return [(t, "USER", "CUSTOM", "USER", "", None, None, 100) for t in self.manual]
        pool = []
        for tag, values in self.history.items():
            pool.extend(
                e
                for e in values
                if topic is None or e[1] == topic or tag in ("MARK_MARK", "MARK_VIDEO_SYNC")
            )
        pick = []
        used = Counter()
        types = Counter()
        sections = Counter()

        def bucket(x):
            return min(7, int(8 * x[0] / max(1, self.end)))

        def value(x):
            rank = x[-1]
            if x[2].startswith("RAW_1C4") and self.n["RPM"]:
                rank -= 20
            if x[2] in ("SET_C_MAX", "SPREAD_V_MAX", "MODE_POWER", "RANGE_B"):
                rank += 12
            if x[2].startswith(("LIMC_", "LIMD_")):
                rank += 6
            return rank - 35 * used[x[2]] - 10 * sections[bucket(x)] - 11 * min(5, types[x[1]]), -x[0]

        while pool and len(pick) < limit:
            e = max(pool, key=value)
            pick.append(e)
            used[e[2]] += 1
            types[e[1]] += 1
            sections[bucket(e)] += 1
            pool = [x for x in pool if abs(x[0] - e[0]) >= dist]
        if not pick and (
            not topic
            or (topic == BAT and "IB" in self.n)
            or (topic == HYB and ("RPM" in self.n or "ICE_WORD" in self.n))
            or (topic == MOD and "MODE" in self.n)
        ):
            pick = [((self.t0 + self.end) / 2, topic or "BASE", "BASELINE", "WINDOW", "", None, None, 0)]
        return sorted(pick)


class Windows:
    def __init__(self, choices, span, end):
        self.items = choices
        self.times = [e[0] for e in choices]
        self.span = span
        self.end = end

    def near(self, t):
        i = bisect_right(self.times, t)
        if not self.times:
            return 0
        if i and (i == len(self.times) or t - self.times[i - 1] <= self.times[i] - t):
            i -= 1
        return i + 1 if abs(t - self.times[i]) <= self.span + 1e-8 else 0

    def write(self, path):
        with tab(path, ["window", "from_s", "to_s", *EVENT_KEYS]) as w:
            for j, e in enumerate(self.items, 1):
                w.writerow(
                    [
                        j,
                        fmt(max(0, e[0] - self.span)),
                        fmt(min(self.end, e[0] + self.span)),
                        *event_line(e),
                    ]
                )


def sampling(c, span):
    work = c.work
    centres = c.choose(limit=16, dist=2 * min(span, 6))
    main = Windows(centres, span, c.end)
    main.write(work / "windows.csv")
    topics = {}
    for topic, fields in TOPICS.items():
        subset = [k for k in fields if k in c.n]
        if not subset:
            continue
        if topic == BAT and not any(k in subset for k in ("IB", "SOC", "VB", "VL")):
            continue
        if topic == HYB and not ("RPM" in subset or "ICE_WORD" in subset):
            continue
        if topic == MOD and not any(k in subset for k in ("MODE", "SET_C", "SH1", "RANGE")):
            continue
        win = Windows(c.choose(topic, limit=12, dist=1.8 * span), span, c.end)
        if not win.items:
            continue
        win.write(work / (topic + "_windows.csv"))
        topics[topic] = (win, subset)
    with ExitStack() as stack:

        def make(fn, cols):
            return stack.enter_context(tab(work / fn, cols))

        brief_fields = [
            k
            for k in "SPD RPM TGT PED SOC IB LIMC LIMD ECT MODE RANGE SET_C ICE_WORD".split()
            if k in c.n
        ]
        short = [("№ | t_rel | " + " | ".join(brief_fields))]
        candidates = {}
        base = [k for k in FOCUS if k in c.n]
        focus = make("focus.csv", ["window", "t_rel", *base])
        overview = make("overview.csv", ["t_rel", *base])
        stream = stack.enter_context((work / "series.csv").open(encoding="utf-8", newline=""))
        rows = csv.reader(stream)
        head = next(rows)
        idx = [head.index(k) for k in base]
        bi = [head.index(k) for k in brief_fields]
        outs = {}
        for topic, (win, fields) in topics.items():
            sources = set(SOURCE.get(k) for k in fields)
            timecols = [k for k in head if k.startswith("t_") and k[2:] in sources]
            tabs = fields + timecols
            outs[topic] = (
                win,
                [head.index(k) for k in tabs],
                make(topic + ".csv", ["window", "t_rel", *tabs]),
            )
        step = max(0.2, c.end / 200)
        next_overview = 0
        last = defaultdict(lambda: -1e9)
        samples = Counter()
        for row in rows:
            t = float(row[0])
            i = main.near(t)
            if i:
                d = t - main.times[i - 1]
                for dt in (-1, 1):
                    if abs(d - dt) < 0.205 and abs(d - dt) < candidates.get((i, dt), (999,))[0]:
                        candidates[i, dt] = (
                            abs(d - dt),
                            str(i) + " | " + row[0] + " | " + " | ".join(row[k] or "—" for k in bi),
                        )
            if t >= next_overview and (not c.manual or i):
                overview.writerow([row[0], *[row[j] for j in idx]])
                next_overview = t + step - 1e-7
            if i and t - last[i] >= 0.9999:
                focus.writerow([i, row[0], *[row[j] for j in idx]])
                last[i] = t
                samples[i] += 1
            for win, ix, w in outs.values():
                j = win.near(t)
                if j:
                    w.writerow([j, row[0], *[row[x] for x in ix]])
        c.before_after = short + [v[1] for k, v in sorted(candidates.items())]
        if not samples:
            c.notes["empty_windows"] += 1
        ew = make("nearby.csv", ["window", *EVENT_KEYS])
        with open(work / "events.csv", encoding="utf-8") as f:
            r = csv.reader(f)
            next(r)
            for x in r:
                w = main.near(float(x[0]))
                if w and samples["events"] < 420:
                    ew.writerow([w, *x])
                    samples["events"] += 1
    return main, topics


def details(c, win):
    src = c.src
    work = c.work
    raw_n = 0
    can_n = 0
    states = Counter()
    pairs = {}

    def example(j, t, kind, ref, name, value):
        if not value:
            return
        delta = t - win.times[j - 1]
        k = (j, kind, name)
        sides = pairs.setdefault(k, [None, None])
        if delta < 0:
            sides[0] = (fmt(t), ref, value)
        elif sides[1] is None:
            sides[1] = (fmt(t), ref, value)

    with tab(
        work / "pid_replies.csv",
        ["window", "t_rel", "seq", "group", "t_request_s", "status", "response_hex"],
    ) as w:
        for r in src.objects("raw.csv"):
            try:
                g = group(r["header"], r["mode_pid"])
                if g not in PERIOD:
                    continue
                t = stamp(r["t_rel"])
                j = win.near(t)
                status = r["status"] if re.fullmatch("[a-z_]{1,32}", r["status"] or "") else "other"
                states[status] += 1
                if not j:
                    continue
                val = (r["response_hex"] or "").upper()
                ok = (
                    status == "ok"
                    and slug(r.get("response_id", "")) == f"{int(g[:3], 16) + 8:03X}"
                    and val.startswith("61" + g[-2:])
                    and 6 <= len(val) <= 512
                    and len(val) % 2 == 0
                    and re.fullmatch("[A-F0-9]+", val)
                )
                if status == "ok" and not ok:
                    c.notes["invalid_response"] += 1
                w.writerow(
                    [
                        j,
                        fmt(t),
                        int(r["seq"]),
                        g,
                        fmt(stamp(r["t_request_s"])),
                        status,
                        val if ok else "",
                    ]
                )
                if ok:
                    example(j, t, "PID", int(r["seq"]), g, val)
                raw_n += 1
            except (TypeError, KeyError, AttributeError, ValueError):
                c.notes["raw_bad"] += 1
    with tab(work / "can_focus.csv", ["window", "t_rel", "n", "id_hex", "data_hex"]) as w:
        end = win.items[-1][0] + win.span if win.items else 0
        for t, n, h, b in can_rows(src, canfile(src), CAN, c.notes):
            if t > end:
                break
            j = win.near(t)
            if j:
                w.writerow([j, fmt(t), n, "0x" + h, b.hex().upper()])
                can_n += 1
                example(j, t, "CAN", n, "0x" + h, b.hex().upper())
    with tab(
        work / "pairs.csv",
        [
            "window",
            "type",
            "group_or_id",
            "t_before",
            "ref_before",
            "hex_before",
            "t_after",
            "ref_after",
            "hex_after",
            "changed_byte_offsets_0based",
        ],
    ) as w:
        for (j, kind, h), (a, b) in sorted(pairs.items()):
            if not (a and b):
                continue
            u, v = bytes.fromhex(a[2]), bytes.fromhex(b[2])
            if u == v:
                continue
            offsets = " ".join(
                str(i) for i in range(max(len(u), len(v))) if u[i : i + 1] != v[i : i + 1]
            )
            w.writerow([j, kind, h, *a, *b, offsets])
    return raw_n, can_n, states


def report(c, win, stats):
    raw_n, can_n, status = stats
    src = c.src
    mt = c.m

    def flag(k):
        x = mt.get(k)
        if type(x) == bool:
            return "да" if x else "нет"
        if type(x) in (int, float) and math.isfinite(x):
            return fmt(x)
        return "нет данных"

    desc = [
        "AXIS T17  /  TOYOTA PRIUS ZVW30  /  ОТЧЁТ ПО ОДНОМУ СЕАНСУ",
        "",
        "Задача для анализа",
        "Найди условия переходов ДВС и изменения ограничений ВВБ. Сопоставь MODE, RANGE, SOC, температуры, педаль, REQ, TGT и RPM только там, где они измерены. Укажи секунды, частоту наблюдений, альтернативные объяснения и исключения. Отделяй факт от гипотезы. Не восстанавливай адреса кода и карты по одним логам. Пороги отбора программы не являются порогами ЭБУ.",
        "",
        "Сводка",
        "Длительность "
        + clock(c.end)
        + "   |   исходные журналы "
        + size(src.total)
        + "   |   PID "
        + str(sum(c.counts[k] for k in GI))
        + " ответов с полями профиля",
        "Фоновых кадров по session.json "
        + flag("background_saved")
        + "   |   потери очереди "
        + flag("queue_lost")
        + "   |   сверка счётчиков "
        + flag("software_counts_match"),
        "Потери до выдачи драйвером неизвестны. Время t_rel — секунды с начала сеанса по ПК. Пустая ячейка означает отсутствие свежего значения.",
    ]
    if not mt:
        desc.append("Нет читаемого session.json. Завершение записи проверить нельзя.")
    if mt.get("queue_lost") or mt.get("software_counts_match") is False:
        desc.append("ВНИМАНИЕ. Сеанс содержит пропуски или ошибки регистрации.")
    if not c.n["RPM"]:
        desc.append(
            "Диагностического RPM нет. ICE_WORD — исходное слово, обороты в об/мин по нему не установлены."
        )
    if status:
        desc.append(
            "Попыток в raw.csv "
            + str(sum(status.values()))
            + ", ok "
            + str(status["ok"])
            + ", прочие "
            + str(sum(status.values()) - status["ok"])
            + "."
        )
    if c.notes:
        desc.append(
            "Служебные счётчики "
            + ", ".join(k + "=" + str(n) for k, n in sorted(c.notes.items()) if n)
            + "."
        )
    if c.n["RPM"] and not c.profile_ok:
        desc.append("Формулы профиля не сверены. Проверить единицы по исходной конфигурации.")
    desc.extend(["", "Диапазоны по исходным замерам · минимум / максимум / число"])
    for k in dict.fromkeys(FOCUS + ["TB1", "TB2", "TB3", "MG1EX", "MG2EX", "VB"]):
        if k not in c.ranges:
            continue
        lo, tl, hi, th = c.ranges[k][:4]
        desc.append(
            f"{k} [{UNITS.get(k, '')}]   {fmt(lo)} @ {fmt(tl)}   /   {fmt(hi)} @ {fmt(th)}   /   {c.n[k]}"
        )
    desc.extend(["", "Группы · медиана и P95 интервала между обновлениями в мс"])
    for g in sorted(c.lag):
        a = c.lag[g]
        desc.append(f"{g}   {pct(a, 0.5)} / {pct(a, 0.95)}   n={c.counts[g]}")
    desc.extend(["", "Отмеченные события во всём сеансе"])
    desc.append(
        " · ".join(
            str(k) + " " + str(n) for k, n in sorted(c.freq.items()) if not k.endswith(("_MAX", "_MIN"))
        )
        or "Нет переходов"
    )
    desc.extend(["", "Выбранные эпизоды · время в секундах / признак / источник / ссылка"])
    for j, x in enumerate(win.items, 1):
        t, topic, key, source, ref, left, right, _ = x
        val = (
            ""
            if right is None
            else ("   " + cell(left) + " → " + cell(right) if left is not None else "   " + cell(right))
        )
        desc.append(f"{j:02}   {fmt(t)}   {key}{val}   {source} {ref}")
    if len(c.before_after) > 1:
        desc.extend(["", "Ближайшие срезы за секунду до и через секунду после события", *c.before_after])
    if c.manual:
        del desc[
            desc.index("Сводка") : desc.index(
                "Выбранные эпизоды · время в секундах / признак / источник / ссылка"
            )
        ]
        desc.insert(4, "Ручная выборка. Времена в секундах от начала сеанса. Вне окна показаний нет.")
    desc += [
        "",
        "Как читать",
        "Ссылка — seq ответа PID или n фонового кадра. MARK — ручная метка с возможной задержкой. У RPM_GAP указаны цель и факт при разнице времён до 0,35 с.",
        "ICE_START и ICE_STOP выбраны по пересечению 400 и 50 об/мин с гистерезисом. Это индикатор вращения, впрыск и причина пуска по нему не установлены.",
        "RAW_1C4 отражает переход исходного слова через ноль. MODE, RANGE, FAN и SET_C — оценки для этой машины. SET_C — уставка, OFF — выключение. WARM и STOPFC — гипотезы профиля.",
        "P_EST_KW ≈ VL × IB / 1000, разница времени отсчётов до 0,45 с. LIMC и LIMD — лимиты по соглашению профиля T14. SPREAD_V — максимум минус минимум 14 напряжений одного ответа в вольтах.",
        "Выборка событий преднамеренно смещена к изменениям и крайним значениям. Для оценки долей времени нужен полный сеанс. Соседние события не доказывают причинность.",
        "Для привязки к дизассемблеру нужно отдельно указать точный образ блока, версию, базовый адрес и соответствующий фрагмент кода с адресами. Эти материалы автоматически не добавляются.",
    ]
    return "\n".join(desc) + "\n"


def archive(path, items, src=None, native=(), readme=""):
    with zipfile.ZipFile(path, "x", zipfile.ZIP_DEFLATED, compresslevel=5, allowZip64=True) as z:
        if readme:
            z.writestr("README.txt", readme)
        for f in items:
            z.write(f, f.name)
        for k in native:
            if k not in src.map:
                continue
            if src.sig[k][0] > 10000000:
                progress("  " + k + " · " + size(src.sig[k][0]))
            with src.binary(k) as inp, z.open(k, "w", force_zip64=src.sig[k][0] >= 2**30) as out:
                shutil.copyfileobj(inp, out, length=1048576)
            if z.getinfo(k).file_size != src.sig[k][0]:
                raise IOError("Размер изменился при упаковке " + k)
    with zipfile.ZipFile(path) as z:
        if z.testzip() is not None:
            raise IOError("Ошибка проверки ZIP " + path.name)
    progress("  " + path.name + "  " + size(path.stat().st_size))


RULES = """Начни с 00_AI.txt. Все времена относительные, в секундах. Сопоставляй события одного сеанса по t_rel.
Сетка берёт последнее уже полученное значение. Частота сетки не равна частоте опроса. Пробелы не заполнять нулями.
При ручной выборке overview.csv, ranges.csv и timing.csv опущены. Срок поля PID — максимум из 0,75 с и 1,8 заданного периода. CAN 1C4 до 0,35 с, 3BC до 2,4 с, 381/382 до 6,5 с.
В тематических CSV колонка t_ИСТОЧНИК — время последнего обновления группы, даже если отдельное значение недоступно.
Точные времена основных событий смотри в таблице окон. Поле reference — seq для PID, n для CAN. Часть значений округлена до 6 знаков после запятой.
Окна могут пересекаться. В пересечении каждая строка относится к ближайшему центру. События отобраны для детального разбора, не для статистики всей поездки.
Интервалы в timing.csv округлены до миллисекунд и ограничены сверху 60000 мс. Максимум выше порога надо проверять в оригинале.
Обозначения событий с _MIN и _MAX показывают экстремумы. Поле rank_score служит только для сортировки. Направление движения и режим требуют сверки с приборкой.
"""


def build(src, temp, out, opt):
    c = Capture(src, temp, opt.at)
    progress("1/4  Выбор сигналов и поиск переходов · " + size(src.total))
    c.run()
    progress("2/4  Формирование временных окон")
    win, topics = sampling(c, opt.span)
    progress("3/4  Отбор ответов блоков и кадров вокруг событий")
    stats = details(c, win)
    raw_n, can_n, states = stats
    brief = report(c, win, stats)
    local = out / "LOCAL"
    local.mkdir()
    copy = out / "00_AI.txt"
    copy.write_text(brief, encoding="utf-8-sig")
    progress("4/4  Упаковка и проверка архивов")
    common = [copy, temp / "signals.csv"]
    summary_files = ["windows.csv", "focus.csv", "nearby.csv"]
    if not opt.at:
        summary_files.extend(["overview.csv", "ranges.csv", "timing.csv"])
    archive(
        out / "01_AI_START.zip",
        common + [temp / n for n in summary_files],
        readme=RULES
        + """
focus.csv — примерно один отсчёт в секунду вокруг выбранных событий. overview.csv — до 201 среза всей записи с возможными пробелами.
nearby.csv — до 420 соседних событий в выбранных окнах. Полный каталог событий хранится локально. ranges.csv — диапазоны до прореживания.
signals.csv — поля штатного комплекта T14. Формула заполнена только при совпадении с копией профиля. У измерительных полей источник определяется по заголовку блока и запросу вместе.
""",
    )
    for topic in topics:
        archive(
            out / (topic + ".zip"),
            common + [temp / (topic + ".csv"), temp / (topic + "_windows.csv")],
            readme=RULES
            + """
Сетка 5 Гц. Номера окон действуют только внутри этого тематического ZIP. Координата для сравнения разных архивов — t_rel. Общая сводка 00_AI.txt относится ко всему сеансу.
""",
        )
    if raw_n or can_n:
        archive(
            out / "05_RAW_WINDOWS.zip",
            common
            + [temp / k for k in ("windows.csv", "can_focus.csv", "pid_replies.csv", "pairs.csv")]
            + ([] if opt.at else [temp / "timing.csv"]),
            readme=RULES
            + """
Набор содержит исходные байты. Проверь содержимое перед передачей. Диапазон ограничен выбранными окнами. Отдельно передавать весь сеанс не требуется.
Начни с pairs.csv. Здесь для одного источника показаны последний образец перед центром и первый от центра включительно. Одинаковые пары опущены. Смещения отсчитываются от нуля по показанному HEX, включая 61 и PID, когда это диагностический ответ. Отличие само по себе не доказывает связь с событием.
pid_replies.csv — только 14 чтений профиля T14. Заголовок в group относится к запросу. В response_hex успешного ответа оставлены 61 и PID, затем байты формул A, B и далее. Для ошибок HEX пуст.
can_focus.csv — фоновые 11-битные кадры 039, 0AA, 0B4, 1C4, 245, 247, 381, 382, 3BC, 49A, 49B, только если встретились. Колонка n соответствует исходному регистратору, при её отсутствии — номеру строки данных.
Полезно сравнить 1C4 с RPM и 0AA/0B4 со SPD на устойчивых участках, учитывая задержку. Исходные байты и фактические единицы не следует отождествлять. Здесь нет кода прошивки.
""",
        )
    if not opt.quick:
        bench = [
            "raw.csv",
            "profile.csv",
            "schedule.csv",
            "timing.csv",
            "passive.csv",
            "markers.csv",
            "session.json",
        ]
        if not {"profile.csv", "raw.csv"}.issubset(src.map):
            bench.append("pids.csv")
        if any(s in src.map for s in ("raw.csv", "pids.csv", "passive.csv")):
            archive(
                local / "BENCH_LOCAL.zip",
                [],
                src,
                bench,
                readme="""Локальные данные стенда. Могут содержать служебные данные и исходные метки. Полный исходный CAN сюда не включён.
При наличии raw.csv и profile.csv распакуй этот комплект и используй автономный разбор из T16. Он создаст bench.jsonl и pids.csv.
py can_live_t16.py --replay bench/raw.csv --out replay
py bench_grid.py replay/pids.csv --schedule bench/schedule.csv --hz 10 --out grid.csv
Подставь путь к папке вместо bench. Если schedule.csv отсутствует, опусти --schedule и его аргумент. При одном лишь passive.csv доступен только пассивный поток выбранных каналов.
""",
            )
    shutil.copyfile(temp / "events.csv", local / "EVENTS_ALL.csv")
    if opt.full:
        progress("Дополнительно · архив известных файлов сеанса без изменений")
        archive(local / "FULL_LOGS.zip", [], src, sorted(src.map))
    src.verify()
    lines = [
        "AXIS T17 · КАК ПЕРЕДАВАТЬ",
        "",
        "Сначала отправь только 01_AI_START.zip. Если сервис не открывает ZIP, начни с 00_AI.txt.",
        "02_HYBRID.zip — ДВС, MG1/MG2, педаль, лимиты и рекуперация.",
        "03_BATTERY.zip — ток, напряжения, разброс 14 блоков, температуры и лимиты.",
        "04_MODES_CLIMATE.zip — режимы, D/B, климат и работа ДВС.",
        "05_RAW_WINDOWS.zip — выбранные кадры и точные ответы для проверки байтов. Просмотри перед передачей.",
        "Файлы без подходящих каналов не создаются. В LOCAL лежат местные материалы, там могут быть исходные метки.",
        "00_AI.txt и архивы 01–04 исключают произвольные комментарии, абсолютное время и сырые полезные нагрузки. Автоматическая фильтрация не гарантирует анонимность.",
        "При необходимости повтори запуск с 03-CLIP.cmd по времени из отчёта. Исходники сохраняй отдельно.",
        "",
        f"Выбранных окон {len(win.items)}, полуширина {fmt(opt.span)} с. Кадров в 05 — {can_n}, диагностических строк — {raw_n}.",
        "Вход "
        + size(src.total)
        + "   /   01_AI_START.zip "
        + size((out / "01_AI_START.zip").stat().st_size),
    ]
    if c.notes:
        lines += [
            "",
            "omitted_notes — исключённые метки, slow_groups — группы с P95 больше 1,5 целевого периода, *_bad — повреждённые строки, *_order — нарушения хронологии, pid_quality — отсутствующие или невалидные данные.",
        ]
    if opt.full:
        lines += [
            "",
            "В FULL_LOGS.zip упакованы только следующие распознанные файлы сеанса, без вложенных каталогов и посторонних материалов.",
        ] + sorted(src.map)
    (out / "HOW_TO_SEND.txt").write_text("\n".join(lines) + "\n", encoding="utf-8-sig")
    index_page(out, c, win)
    return c


def index_page(folder, c, windows):
    esc = html.escape
    help_map = {
        "00_AI.txt": "Текст для чата",
        "01_AI_START.zip": "Стартовый пакет",
        "02_HYBRID.zip": "ДВС и гибрид",
        "03_BATTERY.zip": "ВВБ и лимиты",
        "04_MODES_CLIMATE.zip": "Режимы и климат",
        "05_RAW_WINDOWS.zip": "Исходные байты",
        "LOCAL/EVENTS_ALL.csv": "Все события",
        "LOCAL/BENCH_LOCAL.zip": "Локальный стенд",
        "LOCAL/FULL_LOGS.zip": "Архив журналов",
    }
    labels = {HYB: "Гибрид", BAT: "Батарея", MOD: "Режимы", "USER": "Вручную", "BASE": "Обзор"}
    cards = []
    for name, title in help_map.items():
        path = folder / name
        if not path.is_file():
            continue
        color = (
            "primary"
            if name.startswith("01")
            else "raw"
            if name.startswith("05")
            else "local"
            if name.startswith("LOCAL")
            else ""
        )
        cards.append(
            f'<a href="{name}" class="{color}" download><b>{title}</b><span>{size(path.stat().st_size)}</span><code>{name}</code></a>'
        )
    entries = []
    for i, (t, cat, label, source, ref, x, y, rank) in enumerate(windows.items, 1):
        info = (cell(x) + " → " if x is not None else "") + cell(y)
        fields = [str(i), clock(t), fmt(t), labels[cat], label, info, source + " " + str(ref)]
        entries.append(
            '<tr data-cat="' + cat + '">' + "".join("<td>" + esc(s) + "</td>" for s in fields) + "</tr>"
        )
    page = """<!doctype html><html lang="ru"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>AXIS T17 · Журналы поездки</title>
<style>
*{box-sizing:border-box}body{margin:0;background:#0b141b;color:#e0eaf4;font:16px/1.5 "Segoe UI",sans-serif;font-variant-numeric:tabular-nums}main{width:min(1360px,94%);margin:38px auto 80px}
header,.row{display:flex;align-items:center;justify-content:space-between;gap:14px;flex-wrap:wrap}
small{color:#69dbba;font-weight:650;letter-spacing:1.6px}h1{font-size:clamp(24px,3vw,36px);margin:5px 0 0;letter-spacing:-.7px}h2{font-size:21px;margin:0}p,.muted{color:#a1bbce}
nav{display:grid;grid-template-columns:repeat(auto-fit,minmax(280px,1fr));gap:12px;margin:21px 0 32px}
a{border-radius:11px;color:#ecf5ff;text-decoration:none;padding:17px;border:1px solid #2b4252;display:grid;grid-template-columns:1fr auto;background:#12212d;gap:10px}a:hover{border-color:#7ed9f5}a.primary{border-color:#44d9b2;background:#10342f;color:#7eefd0}
a.raw{color:#ffc480}a.local{color:#bbbdff}a span{font-size:14px}code{grid-column:span 2;color:#96b1c6;font-size:13px}
select{background:#112635;color:#deeffa;padding:.7em;border:1px solid #304554;border-radius:7px}
.scroll{overflow:auto;background:#111f2a;border:1px solid #263d4d;border-radius:11px}
table{width:100%;border-collapse:collapse;white-space:nowrap}th,td{text-align:left;padding:.64em .9em;border-bottom:1px solid #233846}
th{font-size:14px;color:#a6bfd0;background:#192b38}tr:hover{background:#223644}td:nth-child(3){color:#69e8c1;font-weight:600;user-select:all}td:nth-child(5),td:last-child{font-family:Consolas,monospace;font-size:14px}p{max-width:95ch}
</style><main><header><div><small>AXIS　/　T17　/　PRIUS ZVW30</small><h1>Пакеты для разбора</h1></div><b>@@SIZE@@　 ·　 @@TIME@@　 ·　 @@N@@ эпизодов</b></header>
<p>Сначала отправь 01_AI_START.zip. Если чат не открывает архивы, вставь текст из 00_AI.txt. Дополнительные пакеты выбирай по задаче. Перед передачей 05 проверь исходные байты. Файлы LOCAL оставь на компьютере.</p>
<nav>@@LINKS@@</nav>
<div class="row"><h2>Выбранные эпизоды</h2><select id="topic" aria-label="Фильтр тем"><option value="">Все темы</option><option value="02_HYBRID">Гибрид</option><option value="03_BATTERY">Батарея</option><option value="04_MODES_CLIMATE">Режимы</option></select></div>
<p>Для точного фрагмента скопируй выделенное зелёным время в секундах. Перетащи исходную папку на 03-CLIP.cmd и вставь число.</p>
<div class="scroll"><table><thead><tr><th>№</th><th>Минуты</th><th>Секунды</th><th>Тема</th><th>Признак</th><th>Значение</th><th>Источник / ссылка</th></tr></thead><tbody>@@ROWS@@</tbody></table></div>
<p>Для PID указаны группа и seq, для CAN — ID и номер кадра. Обозначение MARK относится к ручной метке. Старт и стоп служат для отбора эпизодов по вращению. Правила отбора описаны в 00_AI.txt.</p>
</main><script>document.getElementById('topic').onchange=function(){for(let row of document.querySelectorAll('tbody tr'))row.hidden=!!this.value&&row.dataset.cat!==this.value}</script></html>"""
    for key, v in {
        "SIZE": size(c.src.total),
        "TIME": clock(c.end),
        "N": str(len(entries)),
        "LINKS": "".join(cards),
        "ROWS": "".join(entries),
    }.items():
        page = page.replace("@@" + key + "@@", v)
    (folder / "INDEX.html").write_text(page, encoding="utf-8")


def choose_dir():
    try:
        import tkinter as tk
        from tkinter import filedialog

        root = tk.Tk()
        root.withdraw()
        root.attributes("-topmost", True)
        s = filedialog.askdirectory(title="Выбери папку ride_… или listen_… с файлами регистрации")
        root.destroy()
        return s
    except Exception:
        return input("Путь к папке сеанса или ZIP > ").strip().strip('"')


def paths(paths):
    for text in paths:
        path = Path(text).expanduser().resolve()
        if path.is_file() and path.suffix.lower() != ".zip":
            path = path.parent
        if selected_dir(path) or (path.is_file() and path.suffix.lower() == ".zip"):
            yield path
            continue
        if not path.is_dir():
            raise ValueError("Не найдено " + str(path))
        subs = sorted(p for p in path.iterdir() if selected_dir(p))
        if not subs:
            raise ValueError("Укажи папку ride_… или listen_… с pids.csv либо can.csv.")
        yield from subs


def main(argv=None):
    p = argparse.ArgumentParser(
        description="Axis Pack T17. Локальная обработка CSV Prius ZVW30 без подключения к машине."
    )
    p.add_argument("inputs", nargs="*", help="папки или ZIP")
    p.add_argument("--out", type=Path, help="каталог для новых результатов")
    p.add_argument(
        "--full", action="store_true", help="добавить локальную копию всех известных журналов"
    )
    p.add_argument("--quick", action="store_true", help="без отдельного архива стенда")
    p.add_argument(
        "--at", action="append", default=[], type=stamp_arg, help="секунды, ММ:СС или ЧЧ:ММ:СС"
    )
    p.add_argument("--clip", action="store_true", help="спросить время окна в консоли")
    p.add_argument("--span", type=float, default=7.0, help="секунд до и после события, 1..60")
    p.add_argument("--open", action="store_true", help="показать результаты в Проводнике")
    a = p.parse_args(argv)
    if not a.inputs:
        x = choose_dir()
        if not x:
            return 0
        a.inputs = [x]
    if a.clip:
        when = input("Время от начала сеанса, например 09:25 или 565.6 > ").strip()
        if not when:
            return 0
        a.at.append(stamp_arg(when))
    a.at = sorted(set(a.at))
    if len(a.at) > 16 or not 1 <= a.span <= 60:
        raise ValueError("Не более 16 времён, --span от 1 до 60 секунд.")
    jobs = list(dict.fromkeys(paths(a.inputs)))
    results = []
    failed = 0
    for ix, path in enumerate(jobs, 1):
        try:
            progress(f"\n[{ix}/{len(jobs)}] " + str(path))
            t0 = time.monotonic()
            parent = (a.out or path.parent).resolve()
            parent.mkdir(parents=True, exist_ok=True)
            out = parent / ("PACK_" + path.stem[:42])
            base = out
            i = 1
            while out.exists():
                i += 1
                out = parent / (base.name + "_" + str(i))
            with Input(path) as src, tempfile.TemporaryDirectory(prefix=".axis17_", dir=parent) as tmp:
                work = Path(tmp)
                stage = work / "done"
                stage.mkdir()
                cap = build(src, work, stage, a)
                stage.rename(out)
            results.append(out)
            progress("Готово за %.1f с · %s" % (time.monotonic() - t0, out))
            if cap.m.get("software_counts_match") is False or cap.m.get("queue_lost"):
                progress("В исходном сеансе отмечены ошибки или потери. Проверь 00_AI.txt.")
        except Exception as e:
            failed += 1
            progress("Не удалось обработать · " + str(e))
    if results and a.open and os.name == "nt":
        try:
            os.startfile(str(results[0] if len(results) == 1 else results[0].parent))
        except OSError:
            pass
    return 1 if failed else 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        print("Прервано. Оригиналы сохранены.")
        sys.exit(130)
    except Exception as exc:
        print("Ошибка ·", exc)
        sys.exit(1)
