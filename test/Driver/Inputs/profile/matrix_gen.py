#!/usr/bin/env python3
"""Random profiles of one workload over a configuration grid, with known truth (tests of foldsim_profile_matrix.py).

Parameters p0.. (1 to 3, 2 to 4 integer values each, sometimes a value that is not a number); configurations are
the grid less some points, named k=v;k=v. Instances (hierarchical RTL paths) are present at a configuration when
p0's value index reaches their threshold; an absent instance has no rows or rows of "absent" (both forms occur).
Every present (configuration, instance) runs its own number of target cycles and is sampled 1 to 4 times; events
of every kind: acc and histogram bins (cumulative, a known last count N at the last target cycle T), val, cnt, reg
(a last value), and the simulator's own `self`. The truth is computed from the generator's own tables, keyed by the
parameter tuple (never parsed from names):
  expect.matrix.csv  every (configuration, event): T, N or value, rate = N / T (cumulative kinds)
  expect.diff.csv    configuration B against A (the first and last configuration): the metric change and ratio
  expect.sens.csv    per parameter, adjacent values with the others held: the metric at both and the change
Rates are exact fractions, printed as %.6g. The runs go to several files (a configuration per file or several),
lines shuffled, some repeated.

  matrix_gen.py OUTDIR --seed S        (prints the base and against configurations)
"""
import argparse
import csv
import itertools
import os
import random
from fractions import Fraction


def f6(x):
    return "" if x is None else f"{float(x):.6g}"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("outdir")
    ap.add_argument("--seed", type=int, required=True)
    a = ap.parse_args()
    rng = random.Random(a.seed)
    names = [f"p{i}" for i in range(rng.randint(1, 3))]
    values = {}
    for p in names:
        vs = sorted(rng.sample(range(1, 65), rng.randint(2, 4)))
        values[p] = [str(v) for v in vs] if rng.random() < 0.8 else [f"x{v}" for v in vs]
    # The truth orders values as the tool must: numbers by value, other names in natural order.
    grid = list(itertools.product(*[range(len(values[p])) for p in names]))
    drop = rng.sample(grid, rng.randint(0, max(0, len(grid) - 2)) // 3)
    points = [g for g in grid if g not in drop]
    order = rng.sample(names, len(names))           # the key order in a name is free

    def cname(g):
        return ";".join(f"{p}={values[p][g[names.index(p)]]}" for p in order)

    insts = []
    for k in range(rng.randint(1, 3)):
        path = rng.choice(["", "u_sub", "u_q/u_r"])
        for i in range(rng.randint(1, 4)):
            evs = [("acc", f"ev{e}") for e in range(rng.randint(1, 2))] + [("hist0", "occ"), ("hist1", "occ")]
            evs += [(kd, nm) for kd, nm in (("val", "lvl"), ("cnt", "pc_cnt"), ("reg", "mode")) if rng.random() < 0.6]
            insts.append((f"C{k}", f"top/u_{k}[{i}]", path, rng.randint(0, len(values[names[0]]) - 1), evs))
    lines = defaultdict_list()
    truth = {}                                       # (point, event) -> (kind, rtl, column, T, value)
    for g in points:
        cfg = cname(g)
        runlen = rng.randint(50, 5000)
        cuts = sorted(rng.sample(range(1, runlen + 1), rng.randint(1, 4)))
        T = cuts[-1]
        self_n = sorted(rng.sample(range(0, 10 * runlen), len(cuts)))
        for t, v in zip(cuts, self_n):
            lines[cfg].append([cfg, t, "(simulator)", "-", "-", "", "busy", "self", v])
        truth[(g, "-:busy")] = ("self", "-", "busy", T, self_n[-1])
        for cls, inst, path, thr, evs in insts:
            rtl = f"{inst}/{path}" if path else inst
            present = g[0] >= thr
            if not present and rng.random() < 0.5:
                continue                              # no rows at all
            for kind, label in evs:
                col = f"{label}[{kind[4:]}]" if kind.startswith("hist") else label
                vs = sorted(rng.sample(range(0, 40 * T), len(cuts))) if kind == "acc" or kind.startswith("hist") \
                    else [rng.randint(0, 999) for _ in cuts]
                for t, v in zip(cuts, vs):
                    lines[cfg].append([cfg, t, cls, 0, inst, path, label, kind, v if present else "absent"])
                if present:
                    truth[(g, f"{rtl}:{col}")] = (kind, rtl, col, T, vs[-1])
    cum = {"acc", "self", "hist0", "hist1"}

    def met(g, e):
        t = truth.get((g, e))
        if t is None:
            return None
        kind, rtl, col, T, v = t
        return Fraction(v, T) if kind in cum else v

    events = {}
    for (g, e), (kind, rtl, col, T, v) in truth.items():
        events[e] = (kind, rtl, col)
    # Events that only ever appear absent still are events (their rows exist): every event of every instance.
    for cls, inst, path, thr, evs in insts:
        rtl = f"{inst}/{path}" if path else inst
        for kind, label in evs:
            col = f"{label}[{kind[4:]}]" if kind.startswith("hist") else label
            events.setdefault(f"{rtl}:{col}", (kind, rtl, col))
    os.makedirs(a.outdir, exist_ok=True)
    # Events with no line in any file are not known to the tool.
    def ev_of(r):
        rtl = f"{r[4]}/{r[5]}" if r[5] else r[4]
        col = f"{r[6]}[{r[7][4:]}]" if r[7].startswith("hist") else r[6]
        return f"{rtl}:{col}"
    seen = {ev_of(r) for c in lines for r in lines[c]}
    events = {e: v for e, v in events.items() if e in seen}

    mrows = []
    for g in points:
        for e, (kind, rtl, col) in events.items():
            t = truth.get((g, e))
            mrows.append([cname(g), rtl, e, col, kind, "" if t is None else t[3], "" if t is None else t[4],
                          f6(met(g, e)) if (t is not None and kind in cum) else ""])
    write(a.outdir, "expect.matrix.csv", ["config", "rtl_path", "event", "label", "kind", "target_cycle", "value",
                                          "rate"], mrows)
    ga, gb = points[0], points[-1]
    drows = []
    for e, (kind, rtl, col) in events.items():
        ma, mb = met(ga, e), met(gb, e)
        if ma is None and mb is None:
            continue
        ch = mb - ma if ma is not None and mb is not None else None
        ra = Fraction(mb) / Fraction(ma) if ch is not None and ma != 0 else None
        va = truth.get((ga, e)); vb = truth.get((gb, e))
        drows.append([e, rtl, col, kind, "rate" if kind in cum else "value", "" if va is None else va[4],
                      "" if vb is None else vb[4], f6(ma) if kind in cum else "", f6(mb) if kind in cum else "",
                      f6(ch) if kind in cum else ("" if ch is None else ch), f6(ra)])
    write(a.outdir, "expect.diff.csv", ["event", "rtl_path", "label", "kind", "metric", "value_a", "value_b", "rate_a",
                                        "rate_b", "change", "ratio"], drows)
    srows = []
    for pi, p in enumerate(names):
        others = [q for q in range(len(names)) if q != pi]
        groups = {}
        for g in points:
            groups.setdefault(tuple(g[q] for q in others), []).append(g)
        for held, gs in groups.items():
            gs.sort(key=lambda g: g[pi])               # values were generated in their order
            hname = ";".join(f"{names[q]}={values[names[q]][g_]}" for q, g_ in
                             sorted(zip(others, held), key=lambda x: names[x[0]])) or "-"
            for g0, g1 in zip(gs, gs[1:]):
                for e, (kind, rtl, col) in events.items():
                    m0, m1 = met(g0, e), met(g1, e)
                    if m0 is None and m1 is None:
                        continue
                    ch = m1 - m0 if m0 is not None and m1 is not None else None
                    show = f6 if kind in cum else (lambda x: "" if x is None else x)
                    srows.append([p, values[p][g0[pi]], values[p][g1[pi]], hname, e, rtl, col, kind,
                                  "rate" if kind in cum else "value", show(m0), show(m1), show(ch)])
    write(a.outdir, "expect.sens.csv", ["parameter", "from", "to", "held", "event", "rtl_path", "label", "kind",
                                        "metric", "at_from", "at_to", "change"], srows)
    cfgs = list(lines)
    rng.shuffle(cfgs)
    files, i = [], 0
    while i < len(cfgs):
        n = rng.randint(1, 3)
        files.append(cfgs[i:i + n])
        i += n
    for k, group in enumerate(files):
        rows = [r for c in group for r in lines[c]]
        rng.shuffle(rows)
        rows += rng.sample(rows, min(3, len(rows)))
        write(a.outdir, f"run{k}.csv", ["config", "target_cycle", "class", "copy", "instance", "path", "label", "kind",
                                        "value"], rows)
    print(cname(ga), cname(gb), len(files))


class defaultdict_list(dict):
    def __missing__(self, k):
        self[k] = []
        return self[k]


def write(d, name, header, rows):
    with open(os.path.join(d, name), "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(header)
        w.writerows(rows)


if __name__ == "__main__":
    main()
