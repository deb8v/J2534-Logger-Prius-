#!/usr/bin/env python3
"""Offline only. Emit a regular causal input table with sample ages."""

import csv, argparse
from pathlib import Path
from itertools import groupby
from decimal import Decimal


def grid(src, out, hz, schedule=None):
    if not 1 <= hz <= 100:
        raise ValueError("1..100 Hz")
    ttl_by_group = {}
    if schedule is None and src.with_name("schedule.csv").exists():
        schedule = src.with_name("schedule.csv")
    if schedule:
        with Path(schedule).open(encoding="utf-8-sig", newline="") as f:
            sep = ";" if ";" in f.readline() else ","
            f.seek(0)
            for row in csv.DictReader(f, delimiter=sep):
                k = (int(row["header"], 16), row["mode_pid"].strip().upper())
                period = int(row["period_ms"])
                if not 20 <= period <= 3600000 or k in ttl_by_group:
                    raise ValueError("Bad schedule")
                ttl_by_group[k] = max(750, Decimal("1.5") * period)
    info = {}
    with src.open(encoding="utf-8-sig", newline="") as f:
        for x in csv.DictReader(f):
            k = x["shortname"]
            v = x["mode_pid"], x["units"], int(x["header"], 16)
            if k in info and info[k] != v:
                raise ValueError("Non-unique key " + k)
            info[k] = v
    if not info:
        raise ValueError("Empty log")
    keys = list(info)
    with (
        src.open(encoding="utf-8-sig", newline="") as f,
        out.open("x", encoding="utf-8", newline="") as w,
    ):
        reader = csv.DictReader(f)
        writer = csv.writer(w, lineterminator="\n")
        writer.writerow(["t_s", *keys, *["age_ms_" + k for k in keys]])
        a = {}
        tick = 0
        last = Decimal(-1)

        def output(t):
            row = []
            age = []
            for k in keys:
                if k not in a:
                    row.append("")
                    age.append("")
                    continue
                when, v = a[k]
                ms = (t - when) * 1000
                ttl = ttl_by_group.get(
                    (info[k][2], info[k][0]), 3000 if info[k][0] in ("2187", "2181") else 750
                )
                row.append(v if ms <= ttl else "")
                age.append(str(round(ms, 3)))
            writer.writerow([f"{t:.6f}", *row, *age])

        for t, rows in groupby(reader, lambda r: Decimal(r["t_rel"])):
            if t < last or t < 0:
                raise ValueError("Time order")
            while Decimal(tick) / hz < t:
                output(Decimal(tick) / hz)
                tick += 1
            for row in rows:
                k = row["shortname"]
                if row.get("quality", "ok") == "ok" and row["value"]:
                    a[k] = t, row["value"]
                else:
                    a.pop(k, None)
            last = t
        if Decimal(tick) / hz == last:
            output(last)
    print(out, "fields", len(keys), "Hz", hz)


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("pids", type=Path)
    p.add_argument("--hz", type=int, default=10)
    p.add_argument("--out", type=Path, default=Path("bench_grid.csv"))
    p.add_argument("--schedule", type=Path, help="T16 schedule.csv, auto-detected beside pids.csv")
    a = p.parse_args()
    grid(a.pids, a.out, a.hz, a.schedule)
