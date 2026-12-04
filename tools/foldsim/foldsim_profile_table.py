#!/usr/bin/env python3
"""foldsim_profile_table.py: counter samples as tables labelled by RTL path (FOLDSIM_PROFILE, C8).

Input: profile.csv as foldsim_profile.py decodes it (docs/profiling.md, "The CSV"), one line per sample,
instance and event:
    config,target_cycle,class,copy,instance,path,label,kind,value
`value` is the cumulative total over target cycles [0, target_cycle) for the counting kinds (acc, the bins of a
histogram, kind hist<k>, and the simulator's own host cycles, self), and the sampled value for val, max, min, cnt
(a design's own counter: the design clears it) and reg (a target register). `config` is "-" for plain FoldSim; under
FoldScout an instance or body that a configuration leaves out has the value "absent", which stays absent here
(never 0).

The event's RTL identity is "<instance>/<path>:<label>" (the instance path of the class instance, the path inside
its model, the label), or "<instance>:<label>" when the path is empty.

Outputs (any of them):
  --long FILE       the samples with the RTL identity: config, target_cycle, rtl_path, event, class, copy, label,
                    kind, value (CSV; .parquet if FILE ends so: needs pyarrow, refused by name without it)
  --wide FILE       one row per (config, target_cycle, rtl_path), one column per event label (histogram bins as
                    label[k]); cells empty where the instance has no such event
  --intervals FILE  counting kinds only: per (config, rtl event) and sample interval, the count in the interval
                    and the rate (count / target cycles); the first interval starts at target cycle 0
  --summary FILE    per (config, rtl event): the value at the last sample, ranked by label then value
Refused by name: a file without the columns, a counting value that falls between two samples (counts are
cumulative and never cleared), two samples of one event at one target cycle that differ.
"""

import argparse
import csv
import re
import sys
from collections import defaultdict

COLUMNS = ["config", "target_cycle", "class", "copy", "instance", "path", "label", "kind", "value"]
ABSENT = "absent"
HIST = re.compile(r"^hist(\d+)$")
KINDS = {"acc", "self", "val", "max", "min", "cnt", "reg"}
# Cumulative (decode unwraps them; never cleared): acc, the bins of a histogram, and the simulator's own host
# cycles (self, class "(simulator)"). Values at the sample: val, max, min, cnt (a design's own counter, lifted:
# the design clears it) and reg (a target register sampled in place). docs/profiling.md, "Observers".


class ProfileError(Exception):
    pass


def counting(kind):
    return kind in ("acc", "self") or HIST.match(kind) is not None


def column(label, kind):
    m = HIST.match(kind)
    return f"{label}[{m.group(1)}]" if m else label


def rtl_path(instance, path):
    return f"{instance}/{path}" if path else instance


class Sample:
    __slots__ = ("config", "cycle", "cls", "copy", "instance", "path", "label", "kind", "value")

    def __init__(self, row):
        self.config, self.cls, self.copy = row["config"], row["class"], row["copy"]
        self.instance, self.path, self.label, self.kind = row["instance"], row["path"], row["label"], row["kind"]
        self.cycle = int(row["target_cycle"])
        if self.kind not in KINDS and not HIST.match(self.kind):
            raise ProfileError(f"unknown kind '{self.kind}' (event {self.event})")
        v = row["value"]
        self.value = None if v == ABSENT else int(v)

    @property
    def rtl(self):
        return rtl_path(self.instance, self.path)

    @property
    def event(self):
        return f"{self.rtl}:{column(self.label, self.kind)}"


def load(path):
    """The samples, de-duplicated and checked, sorted by (config, event, target cycle)."""
    f = sys.stdin if path == "-" else open(path, newline="")
    rd = csv.DictReader(f)
    if rd.fieldnames is None or not set(COLUMNS) <= set(rd.fieldnames):
        raise ProfileError(f"{path}: the header must name the columns {','.join(COLUMNS)} (got {rd.fieldnames})")
    seen = {}
    for row in rd:
        s = Sample(row)
        key = (s.config, s.event, s.cycle)
        old = seen.get(key)
        if old is not None and old.value != s.value:
            raise ProfileError(f"{s.event} at target cycle {s.cycle} (config {s.config}): two samples differ "
                               f"({old.value} and {s.value})")
        seen[key] = s
    samples = sorted(seen.values(), key=lambda s: (s.config, s.event, s.cycle))
    prev = {}
    for s in samples:
        k = (s.config, s.event)
        if counting(s.kind) and s.value is not None:
            p = prev.get(k)
            if p is not None and s.value < p.value:
                raise ProfileError(f"{s.event} (config {s.config}) falls from {p.value} at target cycle {p.cycle} "
                                   f"to {s.value} at {s.cycle}: counting values are cumulative")
            prev[k] = s
    return samples


def natural(s):
    return [int(t) if t.isdigit() else t for t in re.split(r"(\d+)", s)]


def show(v):
    return ABSENT if v is None else v


def write_rows(path, header, rows):
    if path.endswith(".parquet"):
        try:
            import pyarrow
            import pyarrow.parquet
        except ImportError:
            raise ProfileError(f"{path}: Parquet output needs the Python package pyarrow; write .csv instead")
        cols = list(zip(*rows)) if rows else [[] for _ in header]
        table = pyarrow.table({h: [None if v == ABSENT else v for v in c] for h, c in zip(header, cols)})
        pyarrow.parquet.write_table(table, path)
        return
    with open(path, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(header)
        w.writerows(rows)


def long_rows(samples):
    return [[s.config, s.cycle, s.rtl, s.event, s.cls, s.copy, s.label, s.kind, show(s.value)] for s in samples]


def wide_rows(samples):
    cols = sorted({column(s.label, s.kind) for s in samples}, key=natural)
    cells = defaultdict(dict)
    for s in samples:
        cells[(s.config, s.cycle, s.rtl)][column(s.label, s.kind)] = show(s.value)
    rows = []
    for (cfg, cyc, rtl) in sorted(cells, key=lambda k: (k[0], k[1], natural(k[2]))):
        c = cells[(cfg, cyc, rtl)]
        rows.append([cfg, cyc, rtl] + [c.get(col, "") for col in cols])
    return ["config", "target_cycle", "rtl_path"] + cols, rows


def interval_rows(samples):
    rows, prev = [], {}
    for s in samples:
        if not counting(s.kind):
            continue
        k = (s.config, s.event)
        p = prev.get(k)
        start, base = (p.cycle, p.value) if p is not None else (0, 0)
        if s.value is None or base is None:
            rows.append([s.config, s.event, s.rtl, column(s.label, s.kind), start, s.cycle, ABSENT, ABSENT])
        else:
            n, span = s.value - base, s.cycle - start
            rows.append([s.config, s.event, s.rtl, column(s.label, s.kind), start, s.cycle, n,
                         f"{n / span:.6g}" if span else ""])
        prev[k] = s
    return rows


def summary_rows(samples):
    last = {}
    for s in samples:
        last[(s.config, s.event)] = s
    def order(s):
        return (s.config, natural(column(s.label, s.kind)), s.value is None, -(s.value or 0), natural(s.rtl))
    return [[s.config, s.event, s.rtl, column(s.label, s.kind), s.kind, s.cycle, show(s.value)]
            for s in sorted(last.values(), key=order)]


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("profile", help="profile.csv, or - for stdin")
    ap.add_argument("--long")
    ap.add_argument("--wide")
    ap.add_argument("--intervals")
    ap.add_argument("--summary")
    a = ap.parse_args(argv)
    try:
        samples = load(a.profile)
        if a.long:
            write_rows(a.long, ["config", "target_cycle", "rtl_path", "event", "class", "copy", "label", "kind",
                                "value"], long_rows(samples))
        if a.wide:
            header, rows = wide_rows(samples)
            write_rows(a.wide, header, rows)
        if a.intervals:
            write_rows(a.intervals, ["config", "event", "rtl_path", "label", "from_cycle", "to_cycle", "count",
                                     "rate"], interval_rows(samples))
        if a.summary:
            write_rows(a.summary, ["config", "event", "rtl_path", "label", "kind", "target_cycle", "value"],
                       summary_rows(samples))
    except (ProfileError, OSError, ValueError) as ex:
        sys.exit(f"foldsim_profile_table: {ex}")
    events = len({(s.config, s.event) for s in samples})
    configs = len({s.config for s in samples})
    cycles = len({s.cycle for s in samples})
    print(f"foldsim_profile_table: {len(samples)} samples, {events} events, {cycles} sample cycles, "
          f"{configs} configurations", file=sys.stderr)


if __name__ == "__main__":
    main()
