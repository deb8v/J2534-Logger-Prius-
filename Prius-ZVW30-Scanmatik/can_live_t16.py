#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""CAN Live T16 · Prius ZVW30 / Scanmatik. Python 3.9+.

Default is receive only. --csv enables the T14 diagnostic read profile.
Only one thread reads from the adapter. Both views use one monotonic clock.
Based on can_live.py and Axis T14.
"""

from scope16 import Dashboard, Scope
import argparse, ast, collections, csv, json, math, operator, os
import queue, re, statistics, sys, threading, time
from collections import deque
from contextlib import ExitStack, nullcontext
from pathlib import Path

try:
    from rich.console import Console, Group
    from rich.live import Live
    from rich.panel import Panel
    from rich.table import Table
    from rich.text import Text
except ImportError:
    Live = None
try:
    from can_ids import CAN_IDS
except ImportError:
    CAN_IDS = {}


def _s16(hi, lo):
    v = (hi << 8) | lo
    return v - 0x10000 if v & 0x8000 else v


def _s12(hi, lo):
    v = (hi << 8) | lo
    return v - 0x1000 if v & 0x800 else v


def decode_260(d):
    if len(d) < 7:
        return ""
    eps = _s16(d[5], d[6]) * 0.66
    drv = _s16(d[1], d[2])
    return f"EPS={eps:+.1f} drv={drv:+d} ovr={d[0] & 1}"


def decode_262(d):
    if len(d) < 4:
        return ""
    return f"STATE={d[0] & 0x0F} LKA={d[3]}"


def decode_25(d):
    if len(d) < 2:
        return ""
    return f"ang={_s12(d[0] & 0x0F, d[1]) * 1.5:+.1f}"


def decode_1D2(d):
    if len(d) < 7:
        return ""
    return (
        f"cruise={(d[6] >> 4) & 0xF} gas_rel={(d[0] >> 4) & 1} "
        f"accel={_s16(d[2], d[3]) * 0.001:+.2f}"
    )


def decode_2E4(d):
    if len(d) < 3:
        return ""
    return f"req={d[0] & 1} cnt={(d[0] >> 1) & 0x3F} trq={_s16(d[1], d[2]):+d}"


def decode_AA(d):
    if len(d) < 8:
        return ""
    # On the stationary ZVW30 in the supplied capture every channel was
    # 0x1A6F. The old scale displayed 67.67 km/h while parked. No assumed slope.
    return "wheel words (raw) " + " ".join(d[i : i + 2].hex().upper() for i in (0, 2, 4, 6))


DECODERS = {
    0x260: decode_260,
    0x262: decode_262,
    0x025: decode_25,
    0x1D2: decode_1D2,
    0x2E4: decode_2E4,
    0x0AA: decode_AA,
}


# ---------------------------------------------------------------- состояние
class IDState:
    __slots__ = (
        "addr",
        "last_data",
        "last_changed_bytes",
        "last_change",
        "rx_times",
        "chg_times",
        "decoded",
        "total",
    )

    def __init__(self, addr):
        self.addr = addr
        self.last_data = None
        self.last_changed_bytes = []
        self.last_change = 0.0
        self.rx_times = deque(maxlen=250)
        self.chg_times = deque(maxlen=200)
        self.decoded = ""
        self.total = 0

    def rate(self):
        if len(self.rx_times) < 2:
            return 0.0
        dt = self.rx_times[-1] - self.rx_times[0]
        return (len(self.rx_times) - 1) / dt if dt > 0 else 0.0

    def chg_rate(self, now):
        if not self.chg_times:
            return 0.0
        return sum(1 for t in self.chg_times if now - t <= 1.0)


DEFAULT = Path(__file__).with_name("Prius-ZVW30-Scanmatik-T14.csv")
ALLOWED = {
    0x7E2: {0x01, 0x98, 0x74, 0x68, 0x62, 0x61, 0x67, 0x41, 0x7D, 0x87, 0x81},
    0x7E0: {0x49, 0x01, 0x03, 0x04, 0x3C, 0x45},
    0x7B0: {0x58, 0x07},
}
FAST = [(0x7E2, "2101"), (0x7E0, "2149"), (0x7E2, "2198"), (0x7E2, "2174"), (0x7E2, "2168")]
WATCH = {(0x49A, 8), (0x039, 6)}
FMT = ["t_rel", "seq", "header", "mode_pid", "shortname", "name", "value", "units", "quality"]
RAW = [
    "seq",
    "t_request_s",
    "t_first_s",
    "t_rel",
    "elapsed_ms",
    "header",
    "response_id",
    "mode_pid",
    "status",
    "response_hex",
    "frames",
]


def calc(expr):
    """Compile the arithmetic subset used by these profiles. Never run CSV code."""
    if len(expr) > 120:
        raise ValueError("Formula too long")
    bit = re.fullmatch(r"\{([A-Z]):([0-7])\}", expr)
    if bit:
        i = ord(bit[1]) - 65
        b = int(bit[2])
        return i + 1, lambda d: (d[i] >> b) & 1
    ops = {
        ast.Add: operator.add,
        ast.Sub: operator.sub,
        ast.Mult: operator.mul,
        ast.Div: operator.truediv,
    }
    count = [0]

    def parse(n):
        if isinstance(n, ast.Constant) and type(n.value) in (float, int) and math.isfinite(n.value):
            return lambda d: n.value
        if isinstance(n, ast.Name) and re.fullmatch("[A-Z]{1,2}", n.id):
            i = ord(n.id[-1]) - 65 + (26 * (ord(n.id[0]) - 64) if len(n.id) == 2 else 0)
            count[0] = max(i + 1, count[0])
            return lambda d: d[i]
        if isinstance(n, ast.BinOp) and type(n.op) in ops:
            a, b, op = parse(n.left), parse(n.right), ops[type(n.op)]
            return lambda d: op(a(d), b(d))
        raise ValueError("Unsupported formula " + expr)

    f = parse(ast.parse(expr, mode="eval").body)
    if not count[0]:
        raise ValueError("No byte name")
    return count[0], f


def load(path):
    groups = {}
    names = set()
    with Path(path).open(encoding="utf-8-sig", newline="") as f:
        for x in csv.DictReader(f):
            h = int(x["Header"], 16)
            cmd = x["ModeAndPID"].strip().upper()
            s = x["ShortName"]
            if not re.fullmatch("21[0-9A-F]{2}", cmd) or int(cmd[2:], 16) not in ALLOWED.get(h, ()):
                raise ValueError("Not a T14 read group: " + repr((h, cmd)))
            if s in names or not re.fullmatch("[A-Za-z0-9_]+", s):
                raise ValueError("Bad or duplicate short name " + s)
            names.add(s)
            n, fn = calc(x["Equation"])
            groups.setdefault((h, cmd), []).append((s, x["Name"], x["Units"], n, fn))
    if not groups:
        raise ValueError("Empty profile")
    return groups


def decode(params, data):
    for short, name, unit, n, f in params:
        if len(data) < n:
            yield short, name, "", unit, "short"
            continue
        try:
            val = f(data)
            if not math.isfinite(val):
                raise ArithmeticError()
            yield short, name, format(val, ".11g"), unit, "ok"
        except ArithmeticError:
            yield short, name, "", unit, "formula"


def makecsv(path, fields):
    f = path.open("x", encoding="utf-8", newline="")
    w = csv.writer(f, lineterminator="\n")
    w.writerow(fields)
    return f, w


def num(t):
    return "" if t is None else f"{t:.6f}"


def positive(cmd, d):
    return len(d) > 2 and d[:2] == bytes((0x61, int(cmd[2:], 16)))


def replay(a, g):
    path = a.raw
    folder = a.out
    folder.mkdir(parents=True, exist_ok=False)
    stats = collections.defaultdict(list)
    errors = collections.Counter()
    pf, p = makecsv(folder / "pids.csv", FMT)
    with (
        path.open(encoding="utf-8-sig", newline="") as f,
        pf,
        (folder / "bench.jsonl").open("x", encoding="utf-8") as out,
    ):
        last = -1
        for row in csv.DictReader(f):
            t = float(row["t_rel"])
            seq = int(row["seq"])
            h = int(row["header"], 16)
            cmd = row["mode_pid"]
            key = h, cmd
            if t < last or not math.isfinite(t):
                raise ValueError("Non-monotonic clock")
            last = t
            if key not in g:
                continue
            d = bytes.fromhex(row["response_hex"])
            state = row["status"]
            values = {}
            if state == "ok":
                if not positive(cmd, d) or int(row["response_id"], 16) != h + 8:
                    state = "mismatch"
                else:
                    stats[key].append(t)
                    for item in decode(g[key], d[2:]):
                        s, name, v, u, quality = item
                        p.writerow([num(t), seq, f"0x{h:03X}", cmd, *item])
                        values[s] = float(v) if v != "" else None
                        if quality != "ok":
                            errors[quality] += 1
            if state != "ok":
                errors[state] += 1
            out.write(
                json.dumps(
                    dict(t_s=t, seq=seq, request=f"{h:03X}/{cmd}", status=state, signals=values),
                    ensure_ascii=False,
                    separators=(",", ":"),
                )
                + "\n"
            )
    with (folder / "timing.csv").open("x", encoding="utf8", newline="") as f:
        w = csv.writer(f, lineterminator="\n")
        w.writerow(["request", "ok", "median_gap_ms", "p95_gap_ms", "max_gap_ms"])
        for h, cmd in g:
            ts = stats[(h, cmd)]
            dt = sorted(round((r - l) * 1000, 3) for l, r in zip(ts, ts[1:]))
            w.writerow(
                [
                    f"{h:03X}/{cmd}",
                    len(ts),
                    statistics.median(dt) if dt else "",
                    dt[math.ceil(0.95 * len(dt)) - 1] if dt else "",
                    max(dt) if dt else "",
                ]
            )
    print("Offline replay", folder, "issues:", dict(errors))


# Per-request periods. A response may contain many values; it costs one request.
# Priority is used among already-due groups. Aging limits starvation.
BASE_PLAN = {
    "7E2/2101": (1, 200),
    "7E0/2149": (1, 200),
    "7E2/2198": (1, 200),
    "7E2/2174": (2, 300),
    "7E2/2168": (2, 400),
    "7E2/2162": (2, 400),
    "7E2/2161": (2, 600),
    "7E2/2167": (2, 600),
    "7E2/2141": (2, 500),
    "7E2/217D": (3, 1000),
    "7B0/2158": (3, 1000),
    "7B0/2107": (3, 750),
    "7E2/2181": (4, 3000),
    "7E2/2187": (4, 2000),
    "7E0/2101": (2, 300),
    "7E0/2103": (2, 300),
    "7E0/2104": (1, 200),
    "7E0/213C": (2, 400),
    "7E0/2145": (3, 1000),
}


def group_name(k):
    return f"{k[0]:03X}/{k[1]}"


def plan_for(groups, path=None):
    plan = {k: BASE_PLAN[group_name(k)] for k in groups}
    if not path:
        return plan
    seen = set()
    with Path(path).open("r", encoding="utf-8-sig", newline="") as f:
        sep = ";" if ";" in f.readline() else ","
        f.seek(0)
        rows = csv.DictReader(f, delimiter=sep)
        if not {"header", "mode_pid", "enabled", "priority", "period_ms"}.issubset(
            rows.fieldnames or []
        ):
            raise ValueError("schedule.csv needs header,mode_pid,enabled,priority,period_ms")
        for row in rows:
            h = int(row["header"].strip(), 16)
            cmd = row["mode_pid"].strip().upper()
            k = h, cmd
            if k in seen:
                raise ValueError("Duplicate group " + group_name(k))
            seen.add(k)
            if group_name(k) not in BASE_PLAN:
                raise ValueError("Unknown read group " + group_name(k))
            on = int(row["enabled"])
            priority = int(row["priority"])
            ms = int(row["period_ms"])
            if on not in (0, 1) or not 1 <= priority <= 4 or not 20 <= ms <= 3600000:
                raise ValueError(
                    group_name(k) + ": enabled 0/1, priority 1..4, period 20..3600000 ms"
                )
            if k in groups:
                if on:
                    plan[k] = (priority, ms)
                else:
                    del plan[k]
        if set(groups) - seen:
            missing = ", ".join(group_name(k) for k in groups if k not in seen)
            raise ValueError("Missing PID groups in schedule: " + missing)
    return plan


def save_plan(path, groups, plan):
    with path.open("x", encoding="utf-8", newline="") as f:
        w = csv.writer(f, lineterminator="\n")
        w.writerow(["header", "mode_pid", "enabled", "priority", "period_ms", "signals"])
        for k, params in groups.items():
            priority, ms = plan.get(k, BASE_PLAN[group_name(k)])
            w.writerow(
                [
                    f"0x{k[0]:03X}",
                    k[1],
                    int(k in plan),
                    priority,
                    ms,
                    " ".join(x[0] for x in params),
                ]
            )


def show_plan(groups, plan):
    print("Group         P    period   target   signals")
    for k in groups:
        if k not in plan:
            print(group_name(k), "  OFF")
            continue
        p, ms = plan[k]
        print(
            f"{group_name(k):12}  {p}  {ms:5} ms  {1000 / ms:4.2f} Hz   "
            + " ".join(x[0] for x in groups[k])
        )
    print(
        f"{len(plan)} groups | {sum(len(groups[k]) for k in plan)} fields | "
        f"{sum(1000 / ms for _, ms in plan.values()):.2f} requested groups/s"
    )


class Planner:
    penalty = (0, 0, 0.040, 0.100, 0.200)

    def __init__(self, plan):
        self.plan = plan
        self.due = {k: 0.0 for k in plan}

    def resume(self, t):
        self.due = {k: t for k in self.plan}

    def next_time(self, disabled):
        return min((v for k, v in self.due.items() if k not in disabled), default=math.inf)

    def choose(self, t, disabled):
        candidates = (k for k, v in self.due.items() if v <= t and k not in disabled)
        return min(
            candidates, key=lambda k: self.due[k] + self.penalty[self.plan[k][0]], default=None
        )

    def started(self, k, t):
        self.due[k] = t + self.plan[k][1] * 0.001


def timing_summary(dest, plan):
    # Re-read sequentially after closing, so long trips do not grow the RAM log.
    from array import array

    starts = {k: None for k in plan}
    ends = starts.copy()
    gaps = {k: array("I") for k in plan}
    ok_gaps = {k: array("I") for k in plan}
    counts = collections.Counter()
    ok = collections.Counter()
    status = collections.Counter()

    def remember(buf, delta):
        buf.append(min(4294967295, max(0, round(delta * 1000))))

    with (dest / "raw.csv").open(encoding="utf-8", newline="") as f:
        for r in csv.DictReader(f):
            k = int(r["header"], 16), r["mode_pid"]
            a = float(r["t_request_s"])
            b = float(r["t_rel"])
            if starts[k] is not None:
                remember(gaps[k], a - starts[k])
            starts[k] = a
            counts[k] += 1
            status[k, r["status"]] += 1
            if r["status"] == "ok":
                if ends[k] is not None:
                    remember(ok_gaps[k], b - ends[k])
                ends[k] = b
                ok[k] += 1

    def numbers(v):
        if not v:
            return ["", "", ""]
        v = sorted(v)
        return [statistics.median(v), v[math.ceil(0.95 * len(v)) - 1], v[-1]]

    with (dest / "timing.csv").open("x", encoding="utf-8", newline="") as f:
        w = csv.writer(f, lineterminator="\n")
        w.writerow(
            "group priority target_ms attempts ok timeouts request_median_ms request_p95_ms request_max_ms response_median_ms response_p95_ms response_max_ms".split()
        )
        for k in plan:
            w.writerow(
                [
                    group_name(k),
                    *plan[k],
                    counts[k],
                    ok[k],
                    status[k, "timeout"],
                    *numbers(gaps[k]),
                    *numbers(ok_gaps[k]),
                ]
            )


# Recording keys only. No button here generates a vehicle command.
LABELS = {
    "i": "VIDEO_SYNC",
    "c": "CLIMATE",
    "p": "PARK",
    "e": "ECO",
    "v": "EV",
    "w": "PWR",
    "b": "BRND",
    "m": "MARK",
    "1": "POWER",
    "2": "ECO",
    "3": "Normal",
    "4": "B",
    "5": "D",
    "a": "ARM",
    "u": "DISARM",
    "l": "LOCK",
    "o": "UNLOCK",
    "t": "ALARM",
    "z": "QUIET",
    "6": "SCENE_6",
    "7": "SCENE_7",
    "8": "SCENE_8",
    "9": "SCENE_9",
    "0": "SCENE_0",
}
RU_LAYOUT = str.maketrans("йцукенгшщзфывапролдячсмить", "qwertyuiopasdfghjklzxcvbnm")


def stamp(v):
    return "" if v is None else f"{v:.6f}"


def as_id(addr, ext=False):
    return f"0x{addr:08X}" if ext else f"0x{addr:03X}"


def can_flags(m):
    return "".join(
        k
        for k, field in [
            ("X", "is_extended_id"),
            ("R", "is_remote_frame"),
            ("E", "is_error_frame"),
            ("F", "is_fd"),
            ("B", "bitrate_switch"),
            ("I", "error_state_indicator"),
        ]
        if getattr(m, field, False)
    )


class Recorder:
    """Single owner of the bus. Matching is local to the pending transaction."""

    def __init__(self, args, bus, factory, groups, dest, plan=None):
        self.args = args
        self.bus = bus
        self.factory = factory
        self.groups = groups
        self.dest = dest
        self.plan = plan_for(groups) if plan is None else plan
        self.planner = Planner(self.plan)
        self.pending = None
        self.polling = bool(self.plan)
        self.disabled = set()
        self.fail = collections.Counter()
        self.commands = queue.SimpleQueue()
        self.work = queue.Queue(maxsize=args.queue_size)
        self.stop = threading.Event()
        self.io_done = threading.Event()
        self.writer_error = threading.Event()
        self.stats = collections.Counter()
        self.errors = []
        self.echoes = deque(maxlen=64)
        self.tick0 = time.perf_counter()
        self.epoch = time.time()
        self.next_tx = 0.05
        self.highwater = 0
        self.snapshot = ()
        self.last_mark = None
        self.backend = "J2534" if args.j2534_channel else args.interface
        self.mode = "pid+can" if self.plan else "listen"

    def clock(self):
        return time.perf_counter() - self.tick0

    def error(self, where, e):
        self.errors.append(f"{where}: {type(e).__name__}: {e}")
        self.stop.set()

    def emit(self, item, important=False):
        if self.writer_error.is_set():
            return
        try:
            if important:
                self.work.put(item, timeout=0.25)
            else:
                self.work.put_nowait(item)
        except queue.Full:
            self.stats["queue_lost"] += 1
            if important:
                raise RuntimeError("Writer stalled during a marker or a diagnostic result")
        if self.stats["rx"] % 128 == 0:
            self.highwater = max(self.highwater, self.work.qsize())

    def mark(self, label, t=None):
        t = self.clock() if t is None else t
        self.last_mark = (t, label)
        self.emit(("event", t, "MARKER", label), True)

    def controls(self):
        while not self.commands.empty():
            k, t = self.commands.get()
            if k in LABELS:
                self.mark(LABELS[k], t)
            elif k == "x" and self.plan:
                self.polling = not self.polling
                if self.polling:
                    self.planner.resume(t)
                self.emit(("event", t, "POLL", "ON" if self.polling else "PAUSE_AFTER_REPLY"), True)
            elif k == "r" and self.groups:
                self.disabled.clear()
                self.fail.clear()
                self.planner.resume(t)
                self.emit(("event", t, "RETRY", "READ_GROUPS"), True)

    def write_tx(self, h, d, kind):
        # Only a loaded 21xx group or ISO-TP flow control can reach the driver.
        p = self.pending
        if not p or not self.plan or h != p["key"][0] or p["key"] not in self.plan:
            raise RuntimeError("No matching read request")
        if kind == "query":
            if d != b"\x02" + bytes.fromhex(p["key"][1]):
                raise ValueError("Unexpected read")
        elif kind == "flow":
            if not p["size"] or d != b"\x30\x00\x00":
                raise ValueError("Unexpected FC")
        else:
            raise ValueError("TX kind")
        data = d.ljust(8, b"\0")
        at = self.clock()
        message = self.factory(arbitration_id=h, data=data, is_extended_id=False)
        try:
            self.bus.send(message)
        except Exception as exc:
            # Keep logging all other frames if diagnostic transmission fails.
            self.polling = False
            self.stats["tx_errors"] += 1
            self.complete("send_error", self.clock())
            self.emit(("event", self.clock(), "POLL", "TX_FAILED_" + type(exc).__name__), True)
            return
        self.echoes.append((at, h, data, p["seq"]))
        self.stats["sent"] += 1
        self.enqueue_frame(at, "TX", kind, p["seq"], h, 8, data, "", None)

    def enqueue_frame(self, t, direction, role, seq, h, dlc, data, flags, driver_ts):
        self.stats["frame_index"] += 1
        self.emit(
            (
                "frame",
                self.stats["frame_index"],
                t,
                direction,
                role,
                seq,
                h,
                dlc,
                data,
                flags,
                driver_ts,
            )
        )

    def begin(self, k):
        self.stats["attempts"] += 1
        self.pending = {
            "seq": self.stats["attempts"],
            "key": k,
            "start": self.clock(),
            "first": None,
            "payload": b"",
            "size": 0,
            "next": 1,
            "frames": 0,
        }
        self.planner.started(k, self.pending["start"])
        self.write_tx(k[0], b"\x02" + bytes.fromhex(k[1]), "query")

    def complete(self, status, t):
        p = self.pending
        if p is None:
            return
        self.pending = None
        self.next_tx = t + self.args.delay
        k = p["key"]
        self.stats["status_" + status] += 1
        self.emit(("result", t, status, p), True)
        if status == "ok":
            self.fail[k] = 0
        elif status != "stopped":
            self.fail[k] += 1
            if self.fail[k] >= 4:
                self.disabled.add(k)
                self.emit(("event", t, "DISABLED", f"{k[0]:03X}/{k[1]} {status}"), True)

    def classify(self, t, h, data, flags, is_rx):
        # Tuple (role, local query number, action). Unknowns stay in background.
        bg = ("background", "", "")
        if flags:
            return bg
        while self.echoes and t - self.echoes[0][0] > 0.100:
            self.echoes.popleft()
        for e in reversed(self.echoes):
            if h == e[1] and data == e[2]:
                if not is_rx:
                    self.echoes.remove(e)
                    return "echo", e[3], ""
                # RX-marked echoes cannot be reliably distinguished from another
                # tool issuing the same command. Keep them in the background.
                return "possible_echo", e[3], ""
        p = self.pending
        if p is None or h != p["key"][0] + 8 or not is_rx or not 1 <= len(data) <= 8:
            return bg
        pid = int(p["key"][1][2:], 16)
        seq = p["seq"]
        pci = data[0] >> 4
        if pci == 0 and not p["size"]:
            n = data[0] & 15
            if not 1 <= n <= 7 or n >= len(data):
                return bg
            body = data[1 : n + 1]
            if body[:2] == b"\x7f\x21" and len(body) == 3:
                # A negative reply echoes service only. Preserve even in can.csv.
                if body[2] == 0x78:
                    return "pending_candidate", seq, ""
                p.update(first=t, payload=body, frames=1)
                return "negative_candidate", seq, "negative"
            if body[:2] != bytes((0x61, pid)):
                return bg
            p.update(first=t, payload=body, frames=1)
            return "reply_sf", seq, "ok" if n > 2 else "empty"
        if pci == 1 and len(data) == 8 and data[2:4] == bytes((0x61, pid)):
            n = ((data[0] & 15) << 8) | data[1]
            if p["size"]:
                return "ambiguous", seq, "duplicate_ff"
            if not 8 <= n <= 256:
                return "ambiguous", seq, "bad_length"
            p.update(first=t, payload=data[2:], frames=1, size=n)
            return "reply_ff", seq, "flow"
        if pci == 2 and p["size"]:
            if data[0] & 15 != p["next"]:
                return "ambiguous", seq, "bad_sequence"
            need = min(7, p["size"] - len(p["payload"]))
            if len(data) < need + 1:
                return "ambiguous", seq, "short_cf"
            p["payload"] += data[1 : need + 1]
            p["frames"] += 1
            p["next"] = (p["next"] + 1) & 15
            return "reply_cf", seq, "ok" if len(p["payload"]) == p["size"] else ""
        return bg

    def receive(self, m, t):
        h = m.arbitration_id
        data = bytes(m.data)
        flags = can_flags(m)
        is_rx = getattr(m, "is_rx", True) is not False
        role, seq, action = self.classify(t, h, data, flags, is_rx)
        self.stats["rx"] += 1
        self.stats["received_" + role] += 1
        self.enqueue_frame(
            t,
            "RX" if is_rx else "TX_REPORT",
            role,
            seq,
            h,
            getattr(m, "dlc", len(data)),
            data,
            flags,
            getattr(m, "timestamp", None),
        )
        if action == "flow":
            self.write_tx(self.pending["key"][0], b"\x30\x00\x00", "flow")
        elif action:
            self.complete(action, t)

    def io(self):
        try:
            consecutive = 0
            while not self.stop.is_set():
                self.controls()
                now = self.clock()
                if self.args.duration and now >= self.args.duration:
                    break
                if self.pending and now - self.pending["start"] >= self.args.timeout:
                    self.complete("incomplete" if self.pending["size"] else "timeout", now)
                ready = self.polling and len(self.disabled) < len(self.plan)
                if self.pending is None and ready and now >= self.next_tx:
                    k = self.planner.choose(now, self.disabled)
                    if k:
                        self.begin(k)
                timeout = 0.015
                if self.pending:
                    timeout = min(
                        timeout, self.args.timeout - (self.clock() - self.pending["start"])
                    )
                elif ready:
                    timeout = min(
                        timeout,
                        max(self.next_tx, self.planner.next_time(self.disabled)) - self.clock(),
                    )
                try:
                    m = self.bus.recv(timeout=max(0.0, timeout))
                    consecutive = 0
                except Exception as exc:
                    self.stats["recv_errors"] += 1
                    consecutive += 1
                    if consecutive == 1:
                        self.emit(("event", self.clock(), "RECV_ERROR", type(exc).__name__), True)
                    if consecutive >= 5:
                        raise
                    self.stop.wait(0.03)
                    continue
                if m is not None:
                    self.receive(m, self.clock())
        except Exception as e:
            self.error("CAN", e)
        finally:
            try:
                self.controls()
                if self.pending:
                    self.complete("stopped", self.clock())
            except Exception as e:
                self.error("stop", e)
            self.io_done.set()
            self.stop.set()


BACKGROUND = {"background", "possible_echo", "negative_candidate", "pending_candidate", "ambiguous"}


class Disk:
    """Single writer. No DBC lookups, rendering, or disk access in bus.recv()."""

    def __init__(self, rec, dbc):
        self.rec = rec
        self.scope = Scope(rec)
        self.args = rec.args
        self.dbc = dbc
        self.cache = {}
        self.states = {}
        self.files = []
        self.stats = collections.Counter()
        self.by_id = collections.Counter()
        self.last_flush = 0.0
        self.last_publish = 0.0

    def open(self, stack):
        def new(name):
            f = stack.enter_context(
                (self.rec.dest / name).open("x", encoding="utf-8", newline="", buffering=262144)
            )
            self.files.append(f)
            return f

        def tab(name, fields):
            w = csv.writer(new(name), lineterminator="\n")
            w.writerow(fields)
            return w

        self.files.append(self.scope.open(stack))
        self.all = tab(
            "all_frames.csv",
            ["n", "t_rel", "direction", "role", "seq", "id", "dlc", "data", "flags", "driver_ts"],
        )
        self.bg = tab(
            "can.csv",
            ["t_abs", "t_rel", "id", "dlc", "data", "decoded", "n", "flags", "role", "driver_ts"],
        )
        self.ev = tab(
            "events.csv",
            ["t_abs", "t_rel", "type", "id", "old", "new", "xor", "bytes", "decoded", "note"],
        )
        self.mark = tab("markers.csv", ["t_rel", "type", "note"])
        self.wire = new("selected_can.log")
        self.dump = new("background.log") if self.args.candump else None
        if self.rec.groups:
            self.raw = tab("raw.csv", RAW)
            self.pids = tab("pids.csv", FMT)
        self.flush()

    def flush(self):
        for f in self.files:
            f.flush()

    def decoded(self, key, d):
        h, extended, kind = key
        if kind != "DATA":
            return ""
        if self.dbc is not None:
            if key not in self.cache:
                try:
                    msg = self.dbc.get_message_by_frame_id(h | (0x80000000 if extended else 0))
                    self.cache[key] = msg if msg.is_extended_frame == extended else None
                except Exception:
                    self.cache[key] = None
            msg = self.cache[key]
            if msg:
                try:
                    vals = msg.decode(d, decode_choices=False, scaling=True)
                    return ", ".join(
                        f"{k}={v:.2f}" if isinstance(v, float) else f"{k}={v}"
                        for k, v in list(vals.items())[:6]
                    )
                except Exception:
                    self.stats["dbc_failed"] += 1
        fn = DECODERS.get(h) if not extended else None
        return fn(d) if fn else ""

    def event(self, t, kind, note):
        self.ev.writerow([stamp(self.rec.epoch + t), stamp(t), kind, "", "", "", "", "", "", note])
        self.mark.writerow([stamp(t), kind, note])
        self.scope.mark(t, kind, note)
        if kind == "MARKER":
            self.stats["marks"] += 1
            mode = {"POWER": "P", "PWR": "P", "ECO": "E", "Normal": "N"}.get(note)
            if mode:
                self.wire.write(f"({t:.6f}) can0 ;MODE {mode}\n")
            if note == "MARK":
                self.wire.write(f"({t:.6f}) can0 ;MARK\n")
        self.flush()

    def result(self, t, status, p):
        h, cmd = p["key"]
        d = p["payload"]
        seq = p["seq"]
        self.raw.writerow(
            [
                seq,
                stamp(p["start"]),
                stamp(p["first"]),
                stamp(t),
                f"{(t - p['start']) * 1000:.3f}",
                as_id(h),
                as_id(h + 8),
                cmd,
                status,
                d.hex().upper(),
                p["frames"],
            ]
        )
        rows = list(decode(self.rec.groups[p["key"]], d[2:])) if status == "ok" else []
        self.scope.reply(t, p["key"], status, rows)
        if status == "ok":
            for row in rows:
                self.pids.writerow([stamp(t), seq, as_id(h), cmd, *row])
                if row[-1] != "ok":
                    self.stats["invalid_fields"] += 1
        self.stats["results_written"] += 1

    def frame(self, n, t, direction, role, seq, h, dlc, data, flags, driver_ts):
        ext = "X" in flags
        addr = as_id(h, ext)
        hexdata = data.hex()
        tr = stamp(t)
        hw = "" if driver_ts is None else str(driver_ts)
        self.all.writerow([n, tr, direction, role, seq, addr, dlc, hexdata, flags, hw])
        self.stats["all_written"] += 1
        if not flags and direction == "RX" and ((h, len(data)) in WATCH or h == 0x7EA):
            self.wire.write(f"({tr}) can0 {addr[2:]}#{hexdata.upper()}\n")
        if role not in BACKGROUND:
            return
        kind = "ERROR" if "E" in flags else "RTR" if "R" in flags else "DATA"
        key = (h, ext, kind)
        if not flags and direction == "RX" and h in (0x1C4, 0x3BC, 0x381, 0x382):
            self.scope.frame(t, n, h, data)
        txt = self.decoded(key, data)
        ta = stamp(self.rec.epoch + t)
        self.bg.writerow([ta, tr, addr, dlc, hexdata, txt, n, flags, role, hw])
        self.stats["bg_written"] += 1
        self.by_id[(addr, flags, dlc)] += 1
        if self.dump:
            if kind == "ERROR":
                self.stats["dump_error_omitted"] += 1
            else:
                body = hexdata.upper()
                if kind == "RTR":
                    body = "R" + str(dlc)
                elif "F" in flags:
                    body = "#" + str(int("B" in flags) + 2 * int("I" in flags)) + body
                self.dump.write(f"({tr}) can0 {addr[2:]}#{body}\n")
        # Bound UI memory independently of the unfiltered data files.
        st = self.states.get(key)
        if st is None:
            if len(self.states) >= 8192:
                self.stats["view_skipped"] += 1
                return
            st = IDState(h)
            self.states[key] = st
            st.last_change = t
        st.rx_times.append(t)
        st.total += 1
        st.decoded = txt
        old = st.last_data
        if old is not None and old != data:
            common = min(len(old), len(data))
            changed = [i for i in range(common) if old[i] != data[i]]
            changed.extend(range(common, max(len(old), len(data))))
            st.chg_times.append(t)
            st.last_change = t
            st.last_changed_bytes = changed
            if not self.args.no_changes:
                xor = bytes(a ^ b for a, b in zip(old, data)).hex()
                note = "" if len(old) == len(data) else f"len {len(old)}->{len(data)}"
                self.ev.writerow(
                    [
                        ta,
                        tr,
                        "CHANGE",
                        addr,
                        old.hex(),
                        hexdata,
                        xor,
                        ",".join(map(str, changed)),
                        txt,
                        note,
                    ]
                )
        st.last_data = data

    def publish(self, now):
        self.rec.snapshot = tuple(
            (
                key,
                s.last_data,
                tuple(s.last_changed_bytes),
                s.last_change,
                s.rate() if now - s.rx_times[-1] < 1.5 else 0.0,
                s.chg_rate(now),
                s.decoded,
            )
            for key, s in self.states.items()
        )
        if self.args.dash:
            self.scope.publish(now, self)
        self.last_publish = now

    def run(self):
        r = self.rec
        try:
            while not r.io_done.is_set() or not r.work.empty():
                try:
                    pkg = r.work.get(timeout=0.05)
                except queue.Empty:
                    pkg = None
                if pkg:
                    if pkg[0] == "frame":
                        self.frame(*pkg[1:])
                    elif pkg[0] == "event":
                        self.event(*pkg[1:])
                    else:
                        self.result(*pkg[1:])
                now = r.clock()
                if now - self.last_flush >= 1.0:
                    self.flush()
                    self.last_flush = now
                if now - self.last_publish >= 0.20:
                    self.publish(now)
            self.publish(r.clock())
            self.flush()
        except Exception as e:
            r.writer_error.set()
            r.error("writer", e)

    def finish(self):
        with (self.rec.dest / "counts.csv").open("x", encoding="utf8", newline="") as f:
            w = csv.writer(f, lineterminator="\n")
            w.writerow(["id", "flags", "dlc", "background_frames"])
            w.writerows((*k, n) for k, n in sorted(self.by_id.items()))


def read_key():
    if os.name == "nt":
        import msvcrt

        if not msvcrt.kbhit():
            return ""
        k = msvcrt.getwch()
        if k in ("\x00", "\xe0"):
            if msvcrt.kbhit():
                msvcrt.getwch()
            return ""
        return k.lower()
    if sys.stdin and sys.stdin.isatty():
        import select

        if select.select([sys.stdin], [], [], 0)[0]:
            return sys.stdin.read(1).lower()
    return ""


class View:
    def __init__(self, r, disk):
        self.r = r
        self.disk = disk
        self.args = r.args
        self.all = r.args.show_all
        self.hide = not r.args.show_noisy
        self.paused = False
        self.console = None if r.args.plain or Live is None else Console()

    def status(self):
        r = self.r
        st = r.stats
        d = self.disk.stats
        if not r.plan:
            mode = "LISTEN"
        elif not r.polling:
            mode = "CAN | PID paused"
        elif len(r.disabled) == len(r.plan):
            mode = "CAN | all PID offline"
        else:
            mode = "CAN + PID"
        info = (
            f"{mode}  {r.clock():.1f}s  RX {st['rx']}  BG {d['bg_written']}  "
            f"TX {st['sent']}  queue {r.work.qsize()}  lost {st['queue_lost']}  err {st['recv_errors'] + st['tx_errors']}"
        )
        if r.plan:
            info += f"  PID {st['status_ok']}/{st['attempts']} off {len(r.disabled)}"
        if r.last_mark:
            info += f"  |  {r.last_mark[1]} @ {r.last_mark[0]:.2f}s"
        if self.args.dash:
            from scope16 import fresh

            values = self.disk.scope.values
            info += "  |  " + "  ".join(
                f"{key}={value if value is not None else '-'}"
                for key in (
                    ("SPD", "RPM", "SOC", "IB", "ECT") if r.plan else ("MODE", "GEAR", "SET", "RAW")
                )
                for value in (fresh(values, key, r.clock()),)
            )
        return info

    def build(self):
        r = self.r
        a = self.args
        t = r.clock()
        snap = r.snapshot
        header = Panel(
            Text(self.status(), style="bold red" if r.stats["queue_lost"] else "bold cyan"),
            border_style="cyan",
        )
        table = Table(expand=True, padding=(0, 1))
        for col, width in [
            ("CAN ID", 12),
            ("Name", 19),
            ("Hz", 6),
            ("Data", 25),
            ("Decoded", None),
        ]:
            table.add_column(col, width=width, no_wrap=True, overflow="ellipsis")
        shown = []
        for item in snap:
            (h, x, kind), d, changed, last, hz, rate, txt = item
            if not self.all and t - last > a.active_window:
                continue
            meta = CAN_IDS.get(h) if not x else None
            if self.hide and ((meta and len(meta) > 1 and meta[1]) or rate > 20):
                continue
            shown.append(item)
        if a.sort_by_change:
            shown.sort(key=lambda i: (-i[3], i[0]))
        cap = max(3, self.console.size.height - 12)
        for (h, x, kind), d, changed, last, hz, rate, dec in shown[:cap]:
            data = Text()
            near = bool(
                r.last_mark and abs(last - r.last_mark[0]) <= 2.0 and t - r.last_mark[0] < 5.0
            )
            for i, b in enumerate(d):
                flash = i in changed and t - last < a.flash_ms / 1000
                data.append(
                    f"{b:02x} ",
                    style=("bold black on green" if near else "bold black on yellow")
                    if flash
                    else "",
                )
            meta = CAN_IDS.get(h) if not x else None
            name = kind if kind != "DATA" else str(meta[0]) if meta else "—"
            table.add_row(Text(as_id(h, x)), Text(name), Text(f"{hz:.0f}"), data, Text(dec[:110]))
        footer = Panel(
            f"A ARM  U DISARM  L LOCK  O UNLOCK  T ALARM  Z QUIET  M MARK    1 PWR  2 ECO  3 Normal  4 B  5 D\n"
            f"X PID pause/resume  R retry  H hide({int(self.hide)})  F all({int(self.all)})  S freeze view  Q quit"
            f"    IDs {min(cap, len(shown))}/{len(snap)}",
            border_style="dim",
        )
        return Group(header, table, footer)

    def run(self):
        ctx = (
            Live(
                self.build(),
                console=self.console,
                screen=not self.args.no_screen,
                auto_refresh=False,
            )
            if self.console is not None
            else nullcontext()
        )
        last = -10.0
        with ctx as live:
            while not self.r.stop.is_set():
                k = read_key().translate(RU_LAYOUT)
                if k == "q":
                    break
                if k == "s":
                    self.paused = not self.paused
                elif k == "f":
                    self.all = not self.all
                elif k == "h":
                    self.hide = not self.hide
                elif k in LABELS or k in ("r", "x"):
                    self.r.commands.put((k, self.r.clock()))
                t = self.r.clock()
                if not self.paused and (t - last >= (0.22 if live else 1.0) or k):
                    if live:
                        live.update(self.build(), refresh=True)
                    else:
                        print(self.status(), flush=True)
                    last = t
                self.r.stop.wait(0.025)


def run_logger(a, bus, factory, groups, plan, dbc=None, controller=None):
    dest = a.out
    dest.mkdir(exist_ok=False, parents=True)
    if groups:
        (dest / "profile.csv").write_bytes(a.csv.read_bytes())
        if a.schedule:
            (dest / "schedule.csv").write_bytes(a.schedule.read_bytes())
        else:
            save_plan(dest / "schedule.csv", groups, plan)
    r = Recorder(a, bus, factory, groups, dest, plan)
    disk = Disk(r, dbc)
    view = View(r, disk)
    print("Saving", dest.resolve())
    try:
        with ExitStack() as stack:
            disk.open(stack)
            if a.dash:
                try:
                    page = Dashboard(disk.scope, LABELS, not a.no_browser)
                    stack.callback(page.close)
                except (ImportError, OSError) as exc:
                    print("Dashboard unavailable, keeping recording:", exc)
                    a.dash = False
            writer = threading.Thread(target=disk.run, name="CAN-disk")
            reader = threading.Thread(target=r.io, name="CAN-adapter")
            writer.start()
            try:
                reader.start()
                if controller:
                    controller(r)
                else:
                    view.run()
            except KeyboardInterrupt:
                pass
            finally:
                r.stop.set()
                if reader.ident is not None:
                    reader.join()
                else:
                    r.io_done.set()
                writer.join()
        disk.finish()
        if groups:
            timing_summary(dest, plan)
    except Exception as e:
        r.error("session", e)
    info = {
        "format": "Axis CAN Live T16",
        "mode": r.mode,
        "adapter": r.backend,
        "elapsed_s": round(r.clock(), 6),
        "queue_capacity": a.queue_size,
        "queue_peak_sampled": r.highwater,
        "pending_items": r.work.qsize(),
        "stats": dict(r.stats),
        "disk": dict(disk.stats),
        "errors": r.errors,
        "queue_lost": r.stats["queue_lost"],
        "rx_from_driver": r.stats["rx"],
        "tx_sent": r.stats["sent"],
        "background_saved": disk.stats["bg_written"],
        "all_saved": disk.stats["all_written"],
        "disabled_at_end": sorted(group_name(k) for k in r.disabled),
        "clock": "perf_counter at recv, driver timestamps are separate",
        "adapter_loss": "unknown",
    }
    info["software_counts_match"] = (
        info["rx_from_driver"] + info["tx_sent"] == info["all_saved"]
        and not info["errors"]
        and not info["queue_lost"]
        and not info["pending_items"]
    )
    (dest / "session.json").write_text(
        json.dumps(info, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    print(view.status())
    print("Saved", dest.resolve())
    if not info["software_counts_match"]:
        raise RuntimeError("Recording incomplete. Check session.json. " + ", ".join(r.errors))
    return info


def options(argv=None):
    p = argparse.ArgumentParser(
        description="CAN Live T16 / background recorder. Default: listen, no polling."
    )
    p.add_argument("--interface", default="socketcan")
    p.add_argument("--channel", default="can0")
    p.add_argument(
        "--bitrate",
        type=int,
        default=500000,
        help="for native CAN interfaces only; J2534 uses channel configuration",
    )
    p.add_argument("--j2534-channel")
    p.add_argument("--dbc", type=Path)
    p.add_argument("--out", type=Path, help="new output folder")
    p.add_argument("--out-prefix", default="log")
    p.add_argument("--duration", type=float, default=0, help="seconds, default until Q or Ctrl+C")
    p.add_argument("--active-window", type=float, default=1000.0)
    for flag in (
        "show-all",
        "show-noisy",
        "dash",
        "no-browser",
        "no-screen",
        "sort-by-change",
        "plain",
        "no-changes",
        "candump",
    ):
        p.add_argument("--" + flag, action="store_true")
    p.add_argument("--flash-ms", type=int, default=500)
    group = p.add_mutually_exclusive_group()
    group.add_argument("--listen", "--passive", action="store_true", help="receive only, default")
    group.add_argument("--csv", type=Path, help="enable diagnostic reads with T14 profile")
    p.add_argument(
        "--schedule",
        type=Path,
        help="read periods and priorities, default schedule.csv next to profile",
    )
    p.add_argument(
        "--delay",
        "--request-delay",
        type=float,
        default=0.010,
        help="seconds between reply and next request",
    )
    p.add_argument("--timeout", "--isotp-timeout", type=float, default=0.25)
    p.add_argument("--queue-size", type=int, default=65536)
    p.add_argument("--check", action="store_true", help="print plan offline")
    p.add_argument("--replay", type=Path, metavar="RAW_CSV", help="decode diagnostic file offline")
    a = p.parse_args(argv)
    if a.schedule and not a.csv:
        p.error("--schedule requires --csv")
    if a.replay and (a.listen or a.check or a.schedule):
        p.error("Replay takes --out and optional --csv")
    if a.dash:
        a.plain = True
    if not 0.005 <= a.delay <= 2 or not 0.05 <= a.timeout <= 2:
        p.error("Expected --delay 0.005..2 and --timeout 0.05..2 s")
    if not math.isfinite(a.duration) or a.duration < 0 or not 1 <= a.queue_size <= 1000000:
        p.error("Invalid duration or queue size")
    if a.no_browser:
        a.dash = True
        a.plain = True
    if a.out is None:
        a.out = Path(("bench" if a.replay else a.out_prefix) + time.strftime("_%Y%m%d_%H%M%S"))
    return a


def main(argv=None):
    a = options(argv)
    if a.replay:
        a.raw = a.replay
        replay(a, load(a.csv or a.raw.with_name("profile.csv")))
        return
    groups = load(a.csv) if a.csv else {}
    if a.csv and not a.schedule:
        candidate = a.csv.with_name("schedule.csv")
        if candidate.exists() and a.csv.name == DEFAULT.name:
            a.schedule = candidate
    plan = plan_for(groups, a.schedule)
    if groups:
        show_plan(groups, plan)
    else:
        print("LISTEN: no PID requests. A/U/L/O/T/Z/M = marker only. Q = quit.")
    if a.check:
        return
    if a.out.exists():
        raise FileExistsError("Select a new folder for --out: " + str(a.out))
    dbc = None
    if a.dbc:
        import cantools

        dbc = cantools.database.load_file(a.dbc, strict=False)
    import can

    if a.j2534_channel:
        try:
            bus = can.interface.Bus(interface="j2534", channel=a.j2534_channel)
        except Exception as exc:
            raise RuntimeError(
                f"J2534 channel {a.j2534_channel!r}: {exc}. Use the Python environment and J2534 plugin of can_live.py and close other CAN programs."
            ) from exc
    else:
        bus = can.interface.Bus(interface=a.interface, channel=a.channel, bitrate=a.bitrate)
    try:
        run_logger(a, bus, can.Message, groups, plan, dbc)
    finally:
        bus.shutdown()


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
    except Exception as exc:
        print(f"Error: {type(exc).__name__}: {exc}", file=sys.stderr)
        sys.exit(1)
