#!/usr/bin/env python3
"""foldsim_profile_matrix.py: one workload's profiles over many configurations, as a matrix (FOLDSIM_PROFILE, C13).

Input: decoded profile CSVs (foldsim_profile.py decode), one or more runs; the `config` column names a
run's configuration (`foldsim_profile.py decode --counts M=n,... --value K` writes `M=n;value=K`, or --config
NAME). An event is (RTL path, label; a histogram bin as label[k]), aligned across configurations by that name. An
instance a configuration does not have (no rows, or the value "absent") is ABSENT there: an empty cell, never 0.

The metric of an event: for the cumulative kinds (acc, hist<k>, self) the rate per target cycle, the last sample's
count over its target cycle; for the others (val, max, min, cnt, reg) the last sample's value.

Outputs (any of them):
  --matrix FILE        configuration x RTL path x event -> last target cycle, value, rate (CSV, or .parquet with
                       pyarrow, refused by name without it)
  --diff FILE --base A --against B
                       the differential profile of configuration B against A, every event of either: both values,
                       both rates, the change of the metric (B - A) and the ratio B / A; ranked by the relative
                       change |B - A| / max(|A|, |B|), events that one side lacks last
  --sensitivity FILE   the effect of each configuration parameter on each event: configuration names are parsed as
                       k=v;k=v; for each parameter, between each two of its values that are next to each other with
                       every other parameter held, the metric at both and the change. A plain effect table, no fit.
  --heatmap FILE.svg   events (rows) x configurations (columns), each row scaled to its own largest metric;
                       ABSENT hatched
  --select REGEX       only events whose name "<rtl path>:<label>" matches (re.search)
Refused by name: two runs that disagree about one sample; one event of two kinds; for --sensitivity, a configuration
name that is not k=v;k=v, configurations that name different parameters, or two that name the same values.
"""

import argparse
import os
import re
import sys
from collections import defaultdict
from fractions import Fraction

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import foldsim_profile_table as pt  # noqa: E402
import foldsim_profile_heatmap as hm  # noqa: E402


def load_runs(paths, select):
    """{(config, event): last Sample} and {event: (rtl, column, kind)} over every file."""
    seen, origin = {}, {}
    for path in paths:
        for s in pt.load(path):
            key = (s.config, s.event, s.cycle)
            old = seen.get(key)
            if old is not None and old.value != s.value:
                raise pt.ProfileError(f"{s.event} at target cycle {s.cycle} (config {s.config}): {origin[key]} has "
                                      f"{pt.show(old.value)}, {path} has {pt.show(s.value)}")
            seen[key], origin[key] = s, path
    last, events = {}, {}
    rx = re.compile(select) if select else None
    for s in sorted(seen.values(), key=lambda s: s.cycle):
        if rx and not rx.search(s.event):
            continue
        ident = (s.rtl, pt.column(s.label, s.kind), s.kind)
        if events.setdefault(s.event, ident)[2] != s.kind:
            raise pt.ProfileError(f"event {s.event} is of kind {events[s.event][2]} and of kind {s.kind}")
        last[(s.config, s.event)] = s
    if not events:
        raise pt.ProfileError("no events" + (f" match --select {select}" if select else ""))
    return last, events


def metric(s):
    """The event's metric at one configuration: a Fraction (rate) or an int (value); None where absent."""
    if s is None or s.value is None:
        return None
    if pt.counting(s.kind):
        return Fraction(s.value, s.cycle) if s.cycle else None
    return s.value


def fmt(x):
    if x is None:
        return ""
    if isinstance(x, Fraction):
        return f"{float(x):.6g}"
    return str(x)


def ordered_events(events):
    return sorted(events, key=lambda e: (pt.natural(events[e][0]), pt.natural(events[e][1])))


def matrix_rows(last, events, configs):
    rows = []
    for cfg in configs:
        for e in ordered_events(events):
            rtl, col, kind = events[e]
            s = last.get((cfg, e))
            present = s is not None and s.value is not None
            rate = metric(s) if pt.counting(kind) else None
            rows.append([cfg, rtl, e, col, kind, s.cycle if present else "", s.value if present else "",
                         fmt(rate)])
    return rows


def diff_rows(last, events, a, b):
    rows = []
    for e in events:
        rtl, col, kind = events[e]
        sa, sb = last.get((a, e)), last.get((b, e))
        ma, mb = metric(sa), metric(sb)
        if ma is None and mb is None:
            continue
        change = mb - ma if ma is not None and mb is not None else None
        ratio = Fraction(mb) / Fraction(ma) if change is not None and ma != 0 else None
        val = [s.value if s is not None and s.value is not None else "" for s in (sa, sb)]
        rates = [fmt(m) if pt.counting(kind) else "" for m in (ma, mb)]
        # Ranked by the relative change |B - A| / max(|A|, |B|), which has no unit: rates and values mix.
        rel = abs(change) / max(abs(ma), abs(mb)) if change else 0
        rows.append((change is None, -rel, pt.natural(e),
                     [e, rtl, col, kind, "rate" if pt.counting(kind) else "value", *val, *rates, fmt(change),
                      fmt(ratio)]))
    return [r for *_, r in sorted(rows, key=lambda r: r[:3])]


def parameters(configs):
    """config -> {parameter: value string}; refused by name unless every name is k=v;k=v over one set of keys."""
    params = {}
    for cfg in configs:
        items = [p for p in cfg.split(";") if p]
        if not items or any("=" not in p or not p.split("=", 1)[0] for p in items):
            raise pt.ProfileError(f"--sensitivity: configuration '{cfg}' is not named k=v;k=v")
        kv = dict(p.split("=", 1) for p in items)
        if len(kv) != len(items):
            raise pt.ProfileError(f"--sensitivity: configuration '{cfg}' names a parameter twice")
        params[cfg] = kv
    keys = {frozenset(kv) for kv in params.values()}
    if len(keys) > 1:
        a, b = sorted(sorted(k) for k in keys)[:2]
        raise pt.ProfileError(f"--sensitivity: the configurations name different parameters ({','.join(a)} and "
                              f"{','.join(b)})")
    by_values = {}
    for cfg, kv in params.items():
        key = tuple(sorted(kv.items()))
        if key in by_values:
            raise pt.ProfileError(f"--sensitivity: configurations '{by_values[key]}' and '{cfg}' name the same "
                                  f"parameter values")
        by_values[key] = cfg
    return params


def value_order(v):
    return (0, int(v), "") if re.fullmatch(r"-?\d+", v) else (1, 0, pt.natural(v))


def sensitivity_rows(last, events, configs):
    params = parameters(configs)
    keys = sorted(next(iter(params.values())), key=pt.natural)
    rows = []
    for p in keys:
        groups = defaultdict(list)
        for cfg, kv in params.items():
            held = ";".join(f"{k}={kv[k]}" for k in keys if k != p) or "-"
            groups[held].append((value_order(kv[p]), kv[p], cfg))
        for held in sorted(groups, key=pt.natural):
            steps = sorted(groups[held])
            for (_, v0, c0), (_, v1, c1) in zip(steps, steps[1:]):
                for e in ordered_events(events):
                    rtl, col, kind = events[e]
                    m0, m1 = metric(last.get((c0, e))), metric(last.get((c1, e)))
                    if m0 is None and m1 is None:
                        continue
                    change = m1 - m0 if m0 is not None and m1 is not None else None
                    rows.append([p, v0, v1, held, e, rtl, col, kind, "rate" if pt.counting(kind) else "value",
                                 fmt(m0), fmt(m1), fmt(change)])
    return rows


def heatmap(path, last, events, configs, title):
    rows = ordered_events(events)
    cells = {}
    for e in rows:
        ms = {c: metric(last.get((c, e))) for c in configs}
        top = max((m for m in ms.values() if m is not None), default=0)
        for c in configs:
            m = ms[c]
            shade = None if m is None else (float(m) / float(top) if top else 0.0)
            what = "absent" if m is None else ("rate " if pt.counting(events[e][2]) else "value ") + fmt(m)
            cells[(e, c)] = (shade, f"{e} at {c}: {what}")
    note = "rate per target cycle (cumulative kinds) or last value; each row scaled to its own largest; hatched = absent"
    hm.svg(path, title, rows, configs, cells, note, left=max(hm.LEFT, 12 + 6 * max(len(r) for r in rows)))


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("profiles", nargs="+", help="decoded profile CSVs (one or more runs)")
    ap.add_argument("--matrix")
    ap.add_argument("--diff")
    ap.add_argument("--base", help="--diff: configuration A")
    ap.add_argument("--against", help="--diff: configuration B")
    ap.add_argument("--sensitivity")
    ap.add_argument("--heatmap")
    ap.add_argument("--title", default="profile matrix")
    ap.add_argument("--select", help="only events whose <rtl path>:<label> matches this regular expression")
    a = ap.parse_args(argv)
    try:
        if not (a.matrix or a.diff or a.sensitivity or a.heatmap):
            raise pt.ProfileError("nothing to write: give --matrix, --diff, --sensitivity or --heatmap")
        if bool(a.diff) != bool(a.base and a.against):
            raise pt.ProfileError("--diff needs --base A and --against B (and they need --diff)")
        last, events = load_runs(a.profiles, a.select)
        configs = sorted({c for c, _ in last}, key=pt.natural)
        for name in filter(None, (a.base, a.against)):
            if name not in configs:
                raise pt.ProfileError(f"no configuration '{name}' (configurations: {', '.join(configs)})")
        if a.matrix:
            pt.write_rows(a.matrix, ["config", "rtl_path", "event", "label", "kind", "target_cycle", "value", "rate"],
                          matrix_rows(last, events, configs))
        if a.diff:
            pt.write_rows(a.diff, ["event", "rtl_path", "label", "kind", "metric", "value_a", "value_b", "rate_a",
                                   "rate_b", "change", "ratio"], diff_rows(last, events, a.base, a.against))
        if a.sensitivity:
            pt.write_rows(a.sensitivity, ["parameter", "from", "to", "held", "event", "rtl_path", "label", "kind",
                                          "metric", "at_from", "at_to", "change"],
                          sensitivity_rows(last, events, configs))
        if a.heatmap:
            heatmap(a.heatmap, last, events, configs, a.title)
    except (pt.ProfileError, OSError, ValueError, re.error) as ex:
        sys.exit(f"foldsim_profile_matrix: {ex}")
    print(f"foldsim_profile_matrix: {len(configs)} configurations, {len(events)} events", file=sys.stderr)


if __name__ == "__main__":
    main()
