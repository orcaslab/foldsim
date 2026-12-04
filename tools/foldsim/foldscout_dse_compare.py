#!/usr/bin/env python3
"""foldscout_dse_compare.py: profile-guided pruning against Bayesian optimisation and other DSE methods
(FOLDSCOUT_DSE_PRUNE with FOLDSCOUT_DSE_BO, development evaluation).

Input: a complete space, the decoded profiles of EVERY configuration (the ground truth, as
foldscout_dse_prune.py replay takes them) and the prune TOML. Other designs plug in the same way, by their profiles;
generated designs plug in in process (compare() with an oracle). Each method spends RUNS: one run is one
configuration on the card, counted once however often a method asks for it. Reported for each method:

  to best    runs until a configuration with the best objective has run
  to front   runs until every configuration of the Pareto front (objective against size) has run
  certified  whether the method itself knows it is done (pruning: the kept set swept, under the rules' premises;
             the others never know when to stop)

Methods:
  prune      foldscout_dse_prune.py: the probes, then the kept set swept exhaustively (runs = probes + kept not
             probed; to best and to front are that count, or "lost" if pruning dropped them)
  random     configurations in a random order: exact expectations, (N + 1) / (k + 1) runs to the first of k best and
             f (N + 1) / (f + 1) to all f of the front
  bo-<m>     foldscout_dse_bo.py's method m (FOLDSCOUT_DSE_BO), from its own 10 random initial runs over the whole
             space: bo-gp (GP, expected improvement: the practice of gem5 design-space studies), bo-rf (random-forest
             surrogate, SMAC-like), bo-gp-size (GP on the objective plus a small size penalty), bo-parego and bo-ehvi
             (multi-objective, for the front); a run stops once a best configuration and the whole front have run
  prune-bo-<m>  the seam (foldscout_dse_bo.py suggest --within the kept set, the probes' profiles given): pruning's
             probes run first and inform the model (no random initial runs: there are more probes than 10), then BO
             method m over the kept configurations not probed; runs = the probes + BO's runs (to best and to front
             count the probes as run first). --budget bounds BO's runs after the probes; certified only if BO ran the
             whole kept set (then it is prune's count). Not tuned.
  prune-bo-kept-<m>  as prune-bo-<m>, but only the probes in the kept set inform the model (the user gives
             suggest only their profiles); the other probes still count as runs
Each BO method runs --seeds times with up to --budget runs; "> B" when it did not get there within the budget. Its
front coverage is reported at prune's run count, or at the budget if prune needs more (the GP's cost grows with the
cube of the runs, so the budget, not prune's count, bounds every BO run).
The bo-* methods need foldscout_dse_bo.py and its packages (numpy, scipy, scikit-learn), refused by name without them.
"""

import argparse
import os

# One thread for the surrogates' linear algebra (BLAS would take every core of a shared server); --threads.
for _v in ("OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS"):
    os.environ.setdefault(_v, "1")
import sys
from fractions import Fraction

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import foldsim_profile_table as pt  # noqa: E402
import foldscout_dse_prune as dp  # noqa: E402

METHODS = ("prune", "random", "bo-gp", "bo-rf", "bo-gp-size", "bo-parego", "bo-ehvi")   # bo-<m>: foldscout_dse_bo.py
SEAM_METHODS = tuple(f"prune-bo-{k}{m}" for k in ("", "kept-") for m in ("gp", "rf", "gp-size", "parego", "ehvi"))


class Truth:
    """objective(idx) and size(idx) over the whole space, the best set and the front."""

    def __init__(self, prob, objective, size):
        self.prob = prob
        self.sense = prob.space.sense
        self.pts = [(i, size(i), objective(i)) for i in dp.all_indices(prob)]
        self.obj = {i: o for i, _, o in self.pts}
        self.size = {i: s for i, s, _ in self.pts}
        top = (min if self.sense == "min" else max)(self.obj.values())
        self.top = top
        self.best = {i for i, o in self.obj.items() if o == top}
        self.front = dp.pareto(self.pts, self.sense)
        self.dims = [len(v) for _, v in prob.space.params]


def run_prune(truth, res):
    prob = truth.prob
    probes = dp.probe_list(prob)
    ran = set(probes) | {i for i in truth.obj if res.is_kept(i)}
    n = len(ran)
    best_ok = bool(truth.best & ran)
    front_ok = truth.front <= ran
    return dict(method="prune", to_best=n if best_ok else None, to_front=n if front_ok else None, runs=n,
                certified="yes", front_at=len(truth.front & ran))


def run_random(truth):
    n, k, f = len(truth.obj), len(truth.best), len(truth.front)
    return dict(method="random", to_best=float(Fraction(n + 1, k + 1)), to_front=float(Fraction(f * (n + 1), f + 1)),
                runs=None, certified="no", front_at=None)


def run_bo(truth, method, seed, budget, front_budget):
    """One seed of a BO method of foldscout_dse_bo.py (bo-<its name>) over the whole space: runs until the budget is
    spent, or until a best configuration and the whole front have run."""
    bo = bo_module()
    model = bo.Model(truth.prob, truth.sense, lambda i: truth.size[i])
    best, front = truth.best, truth.front
    order = bo.loop(model, method[3:], seed, budget, lambda i: truth.obj[i],
                    done=lambda ran: front <= ran and bool(best & ran))
    to_best = next((k + 1 for k, i in enumerate(order) if i in best), None)
    got, to_front = set(), None
    for k, i in enumerate(order):
        if i in front:
            got.add(i)
            if len(got) == len(front):
                to_front = k + 1
                break
    at = set(order[:min(front_budget, budget)]) if front_budget else set()
    return dict(method=method, to_best=to_best, to_front=to_front, runs=len(order), certified="no",
                front_at=len(front & at), seed=seed)


def run_prune_bo(truth, res, method, seed, budget, front_budget, keep_order=False):
    """One seed of prune -> BO: the probes, then foldscout_dse_bo.py's method m over the kept set, as
    `suggest --within KEPT.toml` given the profiles of every probe (prune-bo-<m>) or only of the probes in the kept
    set (prune-bo-kept-<m>; the others ran but the model does not see them): until budget runs after the probes,
    or until a best configuration and the whole front have run."""
    bo = bo_module()
    prob = truth.prob
    model = bo.Model(prob, truth.sense, lambda i: truth.size[i])
    probes = dp.probe_list(prob)
    kept = [i for i in dp.all_indices(prob) if res.is_kept(i)]
    best, front = truth.best, truth.front
    if method.startswith("prune-bo-kept-"):
        m, seen = method[len("prune-bo-kept-"):], [p for p in probes if res.is_kept(p)]
    else:
        m, seen = method[len("prune-bo-"):], probes
    unseen = [p for p in probes if p not in set(seen)]
    order = unseen + bo.loop(model, m, seed, budget, lambda i: truth.obj[i], pool=kept,
                             done=lambda ran: front <= ran | set(unseen) and bool(best & (ran | set(unseen))),
                             start=seen)
    np_ = len(probes)
    ran_best = [k + 1 for k, i in enumerate(order) if i in best]
    to_best = (np_ if ran_best[0] <= np_ else ran_best[0]) if ran_best else None   # the probes run as one batch
    got, to_front = set(), None
    for k, i in enumerate(order):
        if i in front:
            got.add(i)
            if len(got) == len(front):
                to_front = max(k + 1, np_)
                break
    whole = set(order) >= set(kept)
    at = set(order[:min(front_budget, np_ + budget)]) if front_budget else set()
    return dict(method=method, to_best=to_best, to_front=to_front, runs=len(order), certified="yes" if whole else "no",
                front_at=len(front & at), seed=seed, probes=np_, kept=len(kept),
                kept_best=bool(best & (set(probes) | set(kept))), kept_front=front <= set(probes) | set(kept),
                **(dict(order=order) if keep_order else {}))


def bo_module():
    try:
        import foldscout_dse_bo as bo
    except ImportError:
        raise pt.ProfileError("the bo-* methods need foldscout_dse_bo.py (configure with -DFOLDSCOUT_DSE_BO=ON)")
    bo.need()
    return bo


def compare(prob, objective, size, res, methods, seeds, budget):
    """The rows of every method on one space. res: foldscout_dse_prune.prune()'s result on it."""
    truth = Truth(prob, objective, size)
    rows = []
    p = run_prune(truth, res)
    if "prune" in methods:
        rows.append(p)
    if "random" in methods:
        rows.append(run_random(truth))
    for m in methods:
        if m.startswith("bo-"):
            for s in range(seeds):
                rows.append(run_bo(truth, m, s + 1, budget, p["runs"]))
        elif m.startswith("prune-bo-"):
            for s in range(seeds):
                rows.append(run_prune_bo(truth, res, m, s + 1, budget, p["runs"]))
    return truth, rows


def fmt(v, budget):
    if v is None:
        return f"> {budget}" if budget else "lost"
    return f"{v:.4g}" if isinstance(v, float) else str(v)


def report(truth, rows, budget, out):
    n = len(truth.obj)
    out(f"compare: {n} configurations; best objective {float(truth.top):.6g} at {len(truth.best)}; front "
        f"{len(truth.front)} configurations")
    pr = next((r for r in rows if r["method"] == "prune"), None)
    for r in rows:
        if r["method"] in ("prune", "random"):
            extra = f", front {r['front_at']}/{len(truth.front)} kept" if r["method"] == "prune" else ""
            out(f"  {r['method']:10} to best {fmt(r['to_best'], 0 if r['method'] == 'prune' else None):>8}  to front "
                f"{fmt(r['to_front'], 0 if r['method'] == 'prune' else None):>8}  certified {r['certified']}{extra}")
    for m in sorted({r["method"] for r in rows if r["method"].startswith("bo-")}):
        rs = [r for r in rows if r["method"] == m]
        tb = [r["to_best"] for r in rs]
        tf = [r["to_front"] for r in rs]
        ok_b = [x for x in tb if x is not None]
        ok_f = [x for x in tf if x is not None]
        fa = [r["front_at"] for r in rs]
        out(f"  {m:10} to best: reached in {len(ok_b)}/{len(rs)} seeds within {budget} runs"
            + (f" (median {sorted(ok_b)[len(ok_b) // 2]}, worst {max(ok_b)})" if ok_b else "")
            + f"; to front: {len(ok_f)}/{len(rs)}" + (f" (median {sorted(ok_f)[len(ok_f) // 2]})" if ok_f else "")
            + (f"; at {min(pr['runs'], budget)} runs (prune's {pr['runs']}) it has "
               f"{sorted(fa)[len(fa) // 2]}/{len(truth.front)} of the front "
               "(median)" if pr else "") + "; certified no")
    for m in sorted({r["method"] for r in rows if r["method"].startswith("prune-bo-")}):
        rs = [r for r in rows if r["method"] == m]
        ok_b = [r["to_best"] for r in rs if r["to_best"] is not None]
        ok_f = [r["to_front"] for r in rs if r["to_front"] is not None]
        runs = sorted(r["runs"] for r in rs)
        out(f"  {m} ({rs[0]['probes']} probes, then BO over {rs[0]['kept']} kept, up to {budget} BO runs): to best "
            f"{len(ok_b)}/{len(rs)}" + (f" (median {sorted(ok_b)[len(ok_b) // 2]})" if ok_b else "")
            + f"; to front {len(ok_f)}/{len(rs)}" + (f" (median {sorted(ok_f)[len(ok_f) // 2]})" if ok_f else "")
            + f"; runs median {runs[len(runs) // 2]}; certified {sum(r['certified'] == 'yes' for r in rs)}/{len(rs)}"
            + ("" if all(r["kept_front"] for r in rs) else "; the kept set LOST part of the front"))


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("profiles", nargs="+", help="decoded profiles of every configuration")
    ap.add_argument("--space", required=True, help="the prune TOML (foldscout_dse_prune.py's)")
    ap.add_argument("--policy", help="probe policy (default the TOML's)")
    ap.add_argument("--methods", default="prune,random,bo-gp,bo-rf",
                    help=f"comma list of {', '.join(METHODS + SEAM_METHODS)}")
    ap.add_argument("--seeds", type=int, default=5, help="runs of each BO method")
    ap.add_argument("--budget", type=int, default=200, help="most runs a BO method may spend (prune-bo-*: after the "
                    "probes)")
    ap.add_argument("--csv", help="one row per method and seed")
    a = ap.parse_args(argv)
    try:
        methods = [m for m in a.methods.split(",") if m]
        bad = [m for m in methods if m not in METHODS + SEAM_METHODS]
        if bad:
            raise pt.ProfileError(f"--methods: no method {', '.join(bad)} ({', '.join(METHODS + SEAM_METHODS)})")
        prob = dp.Problem(a.space, a.policy)
        orc = dp.ProfileOracle(prob, a.profiles)
        miss = [p for p in dp.all_indices(prob) if p not in orc.have]
        if miss:
            raise pt.ProfileError(f"the comparison needs every configuration of the space: {len(miss)} of {prob.n} "
                                  f"missing ({', '.join(prob.name(p) for p in miss[:4])})")
        res = dp.prune(prob, orc.metric)
        truth, rows = compare(prob, orc.objective, prob.size.of, res, methods, a.seeds, a.budget)
        report(truth, rows, a.budget, print)
        if a.csv:
            pt.write_rows(a.csv, ["method", "seed", "to_best", "to_front", "runs", "front_at", "certified"],
                          [[r["method"], r.get("seed", ""), "" if r["to_best"] is None else r["to_best"],
                            "" if r["to_front"] is None else r["to_front"], "" if r["runs"] is None else r["runs"],
                            "" if r["front_at"] is None else r["front_at"], r["certified"]] for r in rows])
    except (pt.ProfileError, OSError, ValueError) as ex:
        sys.exit(f"foldscout_dse_compare: {ex}")


if __name__ == "__main__":
    main()
