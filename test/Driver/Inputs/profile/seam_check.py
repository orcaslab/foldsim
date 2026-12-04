#!/usr/bin/env python3
"""prune -> BO (foldscout_dse_compare.py's prune-bo-<m> and prune-bo-kept-<m>, dse-bo.test) on generated designs
(prune_gen.py), in process: for each design, BO method and variant, one seed with a budget past the kept set, and
checks what the seam promises:

  the order    every probe first, then only kept configurations not probed, none twice
  the budget   at most --budget BO runs after the probes (a second run with budget 3 stops at probes + 3)
  the stop     certified exactly when the whole kept set has run; then the runs are prune's count
  the result   the best and the whole front found whenever the kept set holds them (never more runs than prune)

  seam_check.py TOOLS --designs fam:seed:params,... [--methods gp,rf,...] [--seed S]
"""
import argparse
import os
import sys
import tempfile

ap = argparse.ArgumentParser()
ap.add_argument("tools")
ap.add_argument("--designs", required=True)
ap.add_argument("--methods", default="gp,rf,gp-size,parego,ehvi")
ap.add_argument("--seed", type=int, default=1)
a = ap.parse_args()
sys.path.insert(0, a.tools)
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import foldscout_dse_compare as dc  # noqa: E402
import foldscout_dse_prune as dp  # noqa: E402
import prune_gen as pg  # noqa: E402

cases = found = below = cert = 0
for spec in a.designs.split(","):
    fam, seed, params = spec.split(":")
    d = pg.Design(int(seed), int(params), fam)
    with tempfile.NamedTemporaryFile("w", suffix=".toml", delete=False) as f:
        f.write(d.toml("grid:3"))
        path = f.name
    prob = dp.Problem(path)
    os.unlink(path)
    res = dp.prune(prob, d.metric)
    truth = dc.Truth(prob, d.objective, d.size)
    p = dc.run_prune(truth, res)
    probes = dp.probe_list(prob)
    kept = {i for i in dp.all_indices(prob) if res.is_kept(i)}
    for m in [v + m for v in ("prune-bo-", "prune-bo-kept-") for m in a.methods.split(",")]:
        r = dc.run_prune_bo(truth, res, m, a.seed, prob.n, p["runs"], keep_order=True)
        o = r["order"]
        bad = []
        if sorted(o[:len(probes)]) != sorted(probes):
            bad.append("the probes are not first")
        if not all(i in kept and i not in set(probes) for i in o[len(probes):]):
            bad.append("a BO choice outside the kept set or a probe")
        if len(set(o)) != len(o):
            bad.append("a configuration ran twice")
        if (r["certified"] == "yes") != (set(o) >= kept):
            bad.append("certified does not match the kept set run")
        if r["certified"] == "yes" and r["runs"] != p["runs"]:
            bad.append("the whole kept set run is not prune's count")
        if r["runs"] > p["runs"]:
            bad.append("more runs than prune")
        if r["kept_front"] and r["kept_best"] and (r["to_front"] is None or r["to_best"] is None):
            bad.append("the kept set holds the front but BO did not find it")
        r3 = dc.run_prune_bo(truth, res, m, a.seed, 3, p["runs"])
        if r3["runs"] != min(len(probes) + 3, p["runs"]):
            bad.append(f"budget 3: {r3['runs']} runs, not the probes + 3")
        if bad:
            sys.exit(f"seam check: {fam} {seed} {m}: " + "; ".join(bad))
        cases += 1
        found += r["to_front"] is not None
        below += r["runs"] < p["runs"]
        cert += r["certified"] == "yes"
        print(f"{fam} {seed} N {prob.n} {m}: probes {len(probes)}, kept {len(kept)}, runs {r['runs']} "
              f"(prune {p['runs']}), to front {r['to_front']}")
print(f"seam check: {cases} cases, invariants hold; front found in {found}/{cases}; fewer runs than prune in "
      f"{below}/{cases}; certified in {cert}/{cases}")
