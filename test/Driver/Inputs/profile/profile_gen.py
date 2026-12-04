#!/usr/bin/env python3
"""Random counter profiles with known truth (tests of foldsim_profile_table.py / _heatmap.py).

Simulates classes of instances (hierarchical RTL paths) with events of every sampled kind (acc with increments
up to max_inc, a histogram's bins, val, max), cycle by cycle, samples them at random target cycles into a
profile.csv of docs/profiling.md ("The CSV"), optionally over several runs (the config column) that leave
instances out ("absent"), and writes the truth: the count of every counting event in every sample interval
(summed from the simulated increments, not differenced from the samples) and every event's last value.

  profile_gen.py OUTDIR --seed S [--configs N] [--cycles N] [--samples N]
writes OUTDIR/profile.csv (lines shuffled, some repeated), expect.intervals.csv, expect.last.csv.
"""
import argparse
import csv
import os
import random


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("outdir")
    ap.add_argument("--seed", type=int, required=True)
    ap.add_argument("--configs", type=int, default=0, help="0: plain FoldSim (config '-')")
    ap.add_argument("--cycles", type=int, default=400)
    ap.add_argument("--samples", type=int, default=6)
    a = ap.parse_args()
    rng = random.Random(a.seed)
    classes = []
    for k in range(rng.randint(1, 3)):
        n = rng.randint(1, 9)
        insts = [f"top/u_{chr(97 + k)}{'/g' if rng.random() < 0.5 else ''}[{i}]" for i in range(n)]
        path = rng.choice(["", "u_sub", "u_sub/u_q"])
        events = [("acc", f"ev{e}", rng.randint(1, 4)) for e in range(rng.randint(1, 3))]
        events.append(("hist", "occ", 3))
        events.append(("val", "level", 0))
        events.append(("max", "peak", 0))
        classes.append((f"C{k}", insts, path, events))
    configs = ["-"] if a.configs == 0 else [f"n={c}" for c in range(1, a.configs + 1)]
    cuts = sorted(rng.sample(range(1, a.cycles + 1), a.samples))
    lines, intervals, last = [], [], []
    for cfg in configs:
        for cls, insts, path, events in classes:
            for copy_i, inst in enumerate(insts):
                absent = cfg != "-" and rng.random() < 0.3
                rtl = f"{inst}/{path}" if path else inst
                state = {}
                for kind, label, mi in events:
                    if kind == "acc":
                        state[label] = [0]
                    elif kind == "hist":
                        state[label] = [0] * mi
                    else:
                        state[label] = [0]
                inc_since = {(label, b): 0 for kind, label, mi in events
                             for b in range(mi if kind == "hist" else 1)}
                prev_cut = 0
                for t in range(a.cycles):
                    for kind, label, mi in events:
                        if kind == "acc":
                            d = rng.randint(0, mi)
                            state[label][0] += d
                            inc_since[(label, 0)] += d
                        elif kind == "hist":
                            b = rng.randrange(mi)
                            state[label][b] += 1
                            inc_since[(label, b)] += 1
                        elif kind == "val":
                            state[label][0] = rng.randint(0, 50)
                        else:
                            state[label][0] = max(state[label][0], rng.randint(0, 50))
                    T = t + 1
                    if T not in cuts:
                        continue
                    for kind, label, mi in events:
                        for b in range(mi if kind == "hist" else 1):
                            k = f"hist{b}" if kind == "hist" else kind
                            col = f"{label}[{b}]" if kind == "hist" else label
                            v = "absent" if absent else state[label][b]
                            lines.append([cfg, T, cls, copy_i % 2, inst, path, label, k, v])
                            if kind in ("acc", "hist"):
                                n = "absent" if absent else inc_since[(label, b)]
                                rate = "absent" if absent else f"{inc_since[(label, b)] / (T - prev_cut):.6g}"
                                intervals.append([cfg, f"{rtl}:{col}", rtl, col, prev_cut, T, n, rate])
                                inc_since[(label, b)] = 0
                            if T == cuts[-1]:
                                last.append([cfg, f"{rtl}:{col}", k, T, v])
                    prev_cut = T
    rng.shuffle(lines)
    lines += rng.sample(lines, min(5, len(lines)))      # repeated identical samples are de-duplicated
    os.makedirs(a.outdir, exist_ok=True)
    with open(os.path.join(a.outdir, "profile.csv"), "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["config", "target_cycle", "class", "copy", "instance", "path", "label", "kind", "value"])
        w.writerows(lines)
    with open(os.path.join(a.outdir, "expect.intervals.csv"), "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["config", "event", "rtl_path", "label", "from_cycle", "to_cycle", "count", "rate"])
        w.writerows(sorted(intervals, key=lambda r: (r[0], r[1], r[5])))
    with open(os.path.join(a.outdir, "expect.last.csv"), "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["config", "event", "kind", "target_cycle", "value"])
        w.writerows(sorted(last))


if __name__ == "__main__":
    main()
