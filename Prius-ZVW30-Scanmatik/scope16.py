"""T16 • passive observations and a local dashboard. No CAN driver calls here."""

import csv
import json
import secrets
import statistics
import threading
import webbrowser
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path


def observed(h, b):
    # Indexes are zero-based. Only decode combinations present in this capture.
    if h == 0x1C4 and len(b) == 8:
        return (("RAW", int.from_bytes(b[:2], "big"), 0.35),)
    if h == 0x3BC and len(b) == 8:
        mode = {(False, False): "Normal", (True, False): "POWER", (False, True): "ECO"}.get(
            (bool(b[0] & 4), bool(b[5] & 1))
        )
        gear = {(True, 0): "P?", (False, 128): "D?", (False, 2): "B?"}.get(
            (bool(b[1] & 32), b[5] & 130)
        )
        return (("MODE", mode, 2.4), ("GEAR", gear, 2.4))
    if h == 0x382 and len(b) == 3:
        temp = "OFF" if b[0] == 57 else b[0] / 2 + 15.5 if 6 <= b[0] <= 29 else None
        return (("SET", temp, 6.5),)
    if h == 0x381 and len(b) == 8:
        return (("FAN", b[2] if b[2] <= 7 else None, 6.5),)
    return ()


def fresh(store, name, t):
    v, s, ttl = store.get(name, (None, 0, 0))
    return v if 0 <= t - s <= ttl else None


def power(store, t):
    v = fresh(store, "VL", t)
    i = fresh(store, "IB", t)
    if v is None or i is None or abs(store["VL"][1] - store["IB"][1]) > 0.45:
        return None
    return round(i * v / 1000, 3)


class Scope:
    def __init__(self, r):
        self.r = r
        self.values = {}
        self.hist = deque(maxlen=625)
        self.marks = deque(maxlen=28)
        self.memo = {}
        self.rows = {}
        self.intervals = {}
        self.last = {}
        self.packet = None
        self.last_rx = 0
        self.last_t = 0
        self.out = None
        self.last_seen = None
        for key, params in r.groups.items():
            priority, ms = r.plan.get(key, (0, 0))
            self.rows[key] = dict(
                k=f"{key[0]:03X}/{key[1]}",
                p=priority,
                ms=ms,
                items=[[x[0], x[1], x[2]] for x in params],
                attempts=0,
                ok=0,
                status="waiting" if ms else "off",
                dt=None,
            )
            self.intervals[key] = deque(maxlen=20)

    def open(self, stack):
        f = stack.enter_context(
            (self.r.dest / "passive.csv").open("x", encoding="utf-8", newline="", buffering=262144)
        )
        self.out = csv.writer(f, lineterminator="\n")
        self.out.writerow(
            [
                "t_rel",
                "n",
                "id",
                "hex",
                "raw_1c4",
                "mode_est",
                "range_est",
                "setpoint_est",
                "fan_code",
                "rpm_pid",
                "rpm_age_ms",
            ]
        )
        return f

    def mark(self, t, kind, note):
        self.marks.append([round(t, 4), kind, note])

    def frame(self, t, n, h, b):
        obs = observed(h, b)
        if not obs:
            return
        for key, value, ttl in obs:
            self.values[key] = (value, t, ttl)
        if self.out:
            vals = {k: v for k, v, _ in obs}
            rpm = fresh(self.values, "RPM", t)
            self.out.writerow(
                [
                    f"{t:.6f}",
                    n,
                    f"0x{h:03X}",
                    b.hex(),
                    *[vals.get(k) for k in ("RAW", "MODE", "GEAR", "SET", "FAN")],
                    rpm,
                    None if rpm is None else round((t - self.values["RPM"][1]) * 1000, 2),
                ]
            )

    def reply(self, t, key, status, rows):
        g = self.rows[key]
        g["status"] = status
        g["attempts"] += 1
        if status != "ok":
            return
        g["ok"] += 1
        if key in self.last:
            self.intervals[key].append((t - self.last[key]) * 1000)
            g["dt"] = round(statistics.median(self.intervals[key]))
        self.last[key] = t
        for short, _, v, _, quality in rows:
            self.values[short] = (
                float(v) if quality == "ok" and v != "" else None,
                t,
                max(0.75, g["ms"] * 0.0018),
            )

    def publish(self, t, disk):
        r = self.r
        st = r.stats
        bg = disk.stats["bg_written"]
        if t - self.last_t < 0.08:
            return
        hz = round((st["rx"] - self.last_rx) / max(0.001, t - self.last_t))
        self.last_t = t
        self.last_rx = st["rx"]
        if "VL" in self.values and "IB" in self.values:
            self.values["KW"] = (
                power(self.values, t),
                min(self.values[k][1] for k in ["VL", "IB"]),
                0.75,
            )

        def number(k):
            v = fresh(self.values, k, t)
            return round(v, 3) if isinstance(v, (int, float)) else None

        self.hist.append(
            [
                round(t, 3),
                *(
                    number(k)
                    for k in ("RPM", "TGT", "KW", "IB", "LIMC", "LIMD", "RAW", "SET", "FAN")
                ),
                hz,
            ]
        )
        rows = []
        for k, g in self.rows.items():
            rows.append(dict(g, status="disabled" if k in r.disabled else g["status"]))
        cans = []
        for idx, (key, state) in enumerate(disk.states.items()):
            if idx >= 384:
                break
            h, x, kind = key
            if not state.rx_times:
                continue
            age = t - state.rx_times[-1]
            cans.append(
                [
                    ("%08X" if x else "%03X") % h,
                    state.last_data.hex().upper(),
                    round(state.rate(), 1) if age < 1.6 else 0,
                    round(max(0, age), 2),
                    state.total,
                    state.last_changed_bytes if t - state.last_change < 0.55 else [],
                    state.decoded[:150] if kind == "DATA" else kind,
                ]
            )
        self.packet = dict(
            t=round(t, 3),
            kind="ride" if r.plan else "listen",
            adapter=r.backend,
            p=self.values.copy(),
            marks=list(self.marks),
            hist=list(self.hist),
            groups=rows,
            can=cans,
            rx=st["rx"],
            tx=st["sent"],
            bg=bg,
            ids=len(disk.states),
            rate=hz,
            lost=st["queue_lost"],
            queue=r.work.qsize(),
            err=st["recv_errors"] + st["tx_errors"],
            stall=len(r.disabled),
            ok=st["status_ok"],
            asked=st["attempts"],
            poll=r.polling,
        )

    def latest(self):
        return json.dumps(
            self.packet, ensure_ascii=False, allow_nan=False, separators=(",", ":")
        ).encode("utf-8")


class Dashboard:
    """Bind only to loopback. The page can place predefined local notes or stop logging."""

    def __init__(self, scope, labels, open_browser):
        body = (
            Path(__file__)
            .with_name("dashboard.html")
            .read_bytes()
            .replace(b"const online=/*ON*/false;", b"const online=true;")
        )
        base = "/" + secrets.token_urlsafe(24) + "/"

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def setup(self):
                super().setup()
                self.connection.settimeout(3)

            def respond(self, status, payload=b"", ct="text/plain"):
                self.send_response(status)
                for k, v in [
                    ("Content-Type", ct + "; charset=utf-8"),
                    ("Cache-Control", "no-store"),
                    ("Referrer-Policy", "no-referrer"),
                    ("X-Content-Type-Options", "nosniff"),
                    ("X-Frame-Options", "DENY"),
                    (
                        "Content-Security-Policy",
                        "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; connect-src 'self'; img-src data:; frame-ancestors 'none'",
                    ),
                    ("Content-Length", str(len(payload))),
                ]:
                    self.send_header(k, v)
                self.end_headers()
                if payload:
                    try:
                        self.wfile.write(payload)
                    except (OSError, ConnectionError):
                        pass

            def do_GET(self):
                if self.headers.get("Host") != host:
                    return self.respond(403)
                if self.path == base:
                    return self.respond(200, body, "text/html")
                if self.path == base + "live":
                    return self.respond(200, scope.latest(), "application/json")
                self.respond(404)

            def do_POST(self):
                if (
                    self.headers.get("Host") != host
                    or self.headers.get("Origin") != "http://" + host
                    or self.headers.get("X-Axis") != "16"
                ):
                    return self.respond(403)
                if not self.path.startswith(base):
                    return self.respond(404)
                k = self.path[len(base) :]
                if k in labels:
                    scope.r.commands.put((k, scope.r.clock()))
                elif k == "stop":
                    scope.r.stop.set()
                else:
                    return self.respond(404)
                self.respond(204)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        host = "127.0.0.1:" + str(self.server.server_address[1])
        self.url = "http://" + host + base
        self.thread = threading.Thread(
            target=self.server.serve_forever, args=(0.15,), daemon=True, name="T16-monitor"
        )
        self.thread.start()
        print("T16  |  " + self.url, flush=True)
        if open_browser:
            threading.Thread(target=webbrowser.open, args=(self.url,), daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(1)
