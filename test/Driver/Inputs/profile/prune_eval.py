#!/usr/bin/env python3
"""foldscout_dse_prune.py over generated test designs (prune_gen.py), in process, against the exhaustive truth.

For each design: prune from the probes alone (the tool's prune(), the metric read from the design's exact
counters at the probe configurations), then compute every configuration's objective and size and check:
  best    every best configuration is kept
  front   every configuration of the Pareto front (objective against size) is kept
  wrong   pruned configurations that do better than their dominator (a wrong prune; with --check-all)
and report the fraction pruned, the runs (probes + the kept set not probed) and their target cycles against the
full sweep. One line per design, then totals. --expect-safe FAMILIES: exit 1 if a design of those families loses
its best or a front configuration (the lit test's check; rugged designs may, by construction).
"""

import argparse
import os
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import prune_gen as pg  # noqa: E402


def evaluate(tools, d, policy, check_all):
    sys.path.insert(0, tools)
    import foldscout_dse_prune as dp
    with tempfile.NamedTemporaryFile("w", suffix=".toml", delete=False) as f:
        f.write(d.toml(policy))
        path = f.name
    try:
        prob = dp.Problem(path)
    finally:
        os.unlink(path)
    t0 = time.time()
    res = dp.prune(prob, d.metric)
    t_prune = time.time() - t0
    probes = set(dp.probe_list(prob))
    pts, cyc, kept_cyc = [], 0, 0
    for idx in d.indices():
        c = d.objective(idx)
        pts.append((idx, d.size(idx), c))
        cyc += c
        if res.is_kept(idx) or idx in probes:
            kept_cyc += c
    top = min(c for _, _, c in pts)
    best = [i for i, _, c in pts if c == top]
    front = dp.pareto(pts, "min")
    # Safe for the best: some best configuration is kept (ties of a larger size are dominated, rightly pruned).
    lost_best = 0 if any(res.is_kept(i) for i in best) else 1
    lost_front = sum(1 for i in front if not res.is_kept(i))
    wrong = None
    if check_all:
        obj = {i: c for i, _, c in pts}
        wrong = sum(1 for i, _, c in pts if not res.is_kept(i) and obj[res.dominator(i)] > c)
    k = res.kept_count()
    runs = k + sum(1 for p in probes if not res.is_kept(p))
    return dict(n=d.n, probes=len(probes), kept=k, runs=runs, cyc=cyc, run_cyc=kept_cyc, best=len(best),
                lost_best=lost_best, front=len(front), lost_front=lost_front, wrong=wrong, t_prune=t_prune,
                fired=len(res.fired))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("tools")
    ap.add_argument("--families", default="mono,inter,rugged")
    ap.add_argument("--policies", default="corners,grid:3")
    ap.add_argument("--sizes", default="1000:20000", help="lo:hi[,lo:hi...] space sizes")
    ap.add_argument("--designs", type=int, default=4, help="designs a family and size")
    ap.add_argument("--seed", type=int, default=1)
    ap.add_argument("--check-all", action="store_true")
    ap.add_argument("--expect-safe", default="")
    ap.add_argument("--csv")
    a = ap.parse_args()
    rows, bad = [], 0
    safe_fams = set(filter(None, a.expect_safe.split(",")))
    for fam in a.families.split(","):
        for sz in a.sizes.split(","):
            lo, hi = map(int, sz.split(":"))
            seed = a.seed
            for _ in range(a.designs):
                d = pg.find(seed, lo, hi, fam)
                seed = d.seed + 1
                for pol in a.policies.split(","):
                    r = evaluate(a.tools, d, pol, a.check_all)
                    r.update(family=fam, seed=d.seed, policy=pol)
                    rows.append(r)
                    safe = not r["lost_best"] and not r["lost_front"]
                    if not safe and fam in safe_fams:
                        bad += 1
                    print(f"{fam:6} seed {d.seed:<9} {pol:8} N {r['n']:>8} probes {r['probes']:>5} kept {r['kept']:>8} "
                          f"pruned {100 * (r['n'] - r['kept']) / r['n']:6.2f} % runs {100 * r['runs'] / r['n']:6.2f} % "
                          f"cycles {100 * r['run_cyc'] / r['cyc']:6.2f} % best {'kept' if not r['lost_best'] else 'LOST'} ({r['best']} tied) "
                          f"front {r['front'] - r['lost_front']}/{r['front']}"
                          + (f" wrong {r['wrong']}" if r["wrong"] is not None else "")
                          + f" {'SAFE' if safe else 'UNSAFE'}", flush=True)
    tot = len(rows)
    nsafe = sum(1 for r in rows if not r["lost_best"] and not r["lost_front"])
    print(f"prune eval: {tot} cases, {nsafe} safe" + (f"; {bad} unsafe in {a.expect_safe}" if safe_fams else ""))
    if a.csv:
        keys = ["family", "seed", "policy", "n", "probes", "kept", "runs", "cyc", "run_cyc", "best", "lost_best",
                "front", "lost_front", "wrong", "fired", "t_prune"]
        with open(a.csv, "w") as f:
            f.write(",".join(keys) + "\n")
            for r in rows:
                f.write(",".join(str(r[k]) for k in keys) + "\n")
    sys.exit(1 if bad else 0)


if __name__ == "__main__":
    main()
