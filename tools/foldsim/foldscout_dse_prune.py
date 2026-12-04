#!/usr/bin/env python3
"""foldscout_dse_prune.py: profile-guided design-space pruning (FOLDSCOUT_DSE_PRUNE; C14).

FoldScout still sweeps a design space on the card, but only its meaningful points. A few probe configurations
are run first from the same image. Their exact RTL counters (FOLDSIM_PROFILE profiles, decoded as foldsim_profile_matrix.py
takes them, configuration names k=v;k=v) then discard the points that general rules show to be wasteful. The kept
set is swept exhaustively. Nothing is keyed to a design: the user's TOML (foldsim_profile_search.py's
[[parameter]] and [objective] tables, plus the ones below) says which events each rule reads and which parameter
they bound.

    [[parameter]]                 # the space: each parameter's values, in order of size (the cheapest first)
    name = "depth"
    values = [2, 4, 8, 16]
    [objective]                   # what a configuration achieves: the summed metric of the matching events
    events = ":cycles$"
    sense = "min"
    [size]                        # optional: a configuration's size (the Pareto front's other axis), an
    expr = "depth * 4 + units"    #   arithmetic expression of the parameters (numbers; a name's position if it
                                  #   is not a number); default the sum of the parameters' positions
    [probe]                       # optional: which configurations are run first (the policy; --policy overrides)
    policy = "corners"            #   corners: every parameter at its first and last value; grid:K: K values a
                                  #   parameter, evenly spaced, the first and last included
    [[rule]]
    name = "queue"
    kind = "unused"               # unused | idle | saturate
    events = "q0:full$"           # saturate: optional, default the objective
    parameter = "depth"           # saturate: "*" is every parameter
    direction = "up"              # the way the parameter grows (costs more, relieves more); default up
    tolerance = 0                 # unused / idle: an absolute metric; saturate: a fraction of the value

The metric of an event is foldsim_profile_matrix.py's: the rate per target cycle for the cumulative kinds, else the
last value. A rule reads the probes in LINES: probe configurations that differ only in the rule's parameter.

  unused    At a value v of the parameter, the events are 0 at every probe (every line): the structure the
            parameter sizes never stalls, is never full, there. Values beyond v cost more and relieve nothing.
  idle      The events are 0 at every probe: the unit is never used. Its enable or count collapses to the first
            value of its direction.
  saturate  On every line the metric stops changing from v up to the last probed value: values beyond v add size
            without changing it. Unprobed values between two equal probes are assumed to lie between them
            (monotone in the parameter); that and the reach of the probes over the other parameters are the
            rules' premises, which --replay and the validation sample check.

Each rule keeps a prefix of its parameter's values; a parameter keeps the values every rule keeps, so the kept set
is a box (a product of value lists) that foldsim_profile_sweep.py --space sweeps (--kept-space). Every pruned
configuration gets its reasons (--pruned CSV; --explain CONFIG for one), and its DOMINATOR: the configuration with
each pruned value moved back to the kept value at the rule's cut, which the rule says does as well for less size.

    foldscout_dse_prune.py probe --space S.toml [--policy P] [--probe-space OUT.toml]
    foldscout_dse_prune.py prune PROFILES... --space S.toml [--policy P] [--kept-space OUT.toml] [--pruned CSV]
                           [--explain CONFIG] [--validate-sample K [--seed N]]
    foldscout_dse_prune.py replay PROFILES... --space S.toml [--policy P] [--csv CSV]     (development only)

prune needs the profile of every probe configuration (refused by name otherwise) and uses only those to prune.
Profiles given for other configurations (not probes) are a check: a pruned configuration whose dominator was also
run is reported as dominated or as a WRONG PRUNE. --validate-sample K lists K pruned configurations (random, --seed) and
their dominators to run for that check (development verification; the user's path needs no more than the probes).

replay (development only) takes the profiles of EVERY configuration (the ground truth), prunes from the probes
alone, and reports: whether every best configuration and every configuration of the Pareto front (objective
against size) is kept, the fraction pruned, every pruned configuration against its dominator, and the runs and
target cycles of probes plus the kept sweep against the full sweep.
"""

import argparse
import itertools
import os
import random
import re
import sys
import tomllib
from fractions import Fraction

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import foldsim_profile_table as pt  # noqa: E402
# The space, the runs and the results are shared with foldscout_dse_bo.py (foldscout_dse_space.py).
from foldscout_dse_space import (DseSpace, ProfileOracle, SizeExpr, all_indices, better_or_equal,  # noqa: E402,F401
                                 number, pareto, read_box, toml_values, write_box, write_points)

KINDS = ("unused", "idle", "saturate")


class Rule:
    def __init__(self, space, r, param, path):
        self.name, self.kind = r["name"], r["kind"]
        self.param = space.names.index(param)
        n = len(space.params[self.param][1])
        d = r.get("direction", "up")
        if d not in ("up", "down"):
            raise pt.ProfileError(f"{path}: rule {self.name}: direction must be up or down")
        self.direction = d
        self.order = list(range(n)) if d == "up" else list(range(n - 1, -1, -1))   # positions, cheapest first
        self.events = r.get("events")
        if self.events is None and self.kind != "saturate":
            raise pt.ProfileError(f"{path}: rule {self.name}: a {self.kind} rule needs events")
        self.rx = re.compile(self.events) if self.events is not None else space.objective
        self.what = f"'{self.events}'" if self.events is not None else "the objective"
        tol = r.get("tolerance", 0)
        if not isinstance(tol, (int, float)) or tol < 0:
            raise pt.ProfileError(f"{path}: rule {self.name}: tolerance must be a number >= 0")
        self.tol = Fraction(tol)


class Problem(DseSpace):
    """A space with its rules and probe policy (the TOML file)."""

    def __init__(self, path, policy=None):
        super().__init__(path)
        sp = self.space
        cfg = sp.cfg
        self.policy = policy or cfg.get("probe", {}).get("policy", "corners")
        self.grid = policy_grid(self.policy)
        self.rules = []
        for r in cfg.get("rule", []):
            if not all(k in r for k in ("name", "kind", "parameter")):
                raise pt.ProfileError(f"{path}: every [[rule]] needs name, kind and parameter ({r})")
            if r["kind"] not in KINDS:
                raise pt.ProfileError(f"{path}: rule {r['name']}: kind must be one of {', '.join(KINDS)}")
            params = sp.names if r["parameter"] == "*" else [r["parameter"]]
            if r["parameter"] == "*" and r["kind"] != "saturate":
                raise pt.ProfileError(f"{path}: rule {r['name']}: parameter \"*\" is for saturate rules")
            for p in params:
                if p not in sp.names:
                    raise pt.ProfileError(f"{path}: rule {r['name']}: no parameter '{p}' in the space")
                self.rules.append(Rule(sp, r, p, path))
        if not self.rules:
            raise pt.ProfileError(f"{path}: no [[rule]] entries")

    def probe_box(self):
        return [grid_positions(len(v), self.grid) for _, v in self.space.params]


def policy_grid(policy):
    if policy == "corners":
        return 2
    m = re.fullmatch(r"grid:(\d+)", policy)
    if not m or int(m.group(1)) < 2:
        raise pt.ProfileError(f"probe policy '{policy}': corners or grid:K with K >= 2")
    return int(m.group(1))


def grid_positions(n, k):
    if k >= n:
        return list(range(n))
    return sorted({round(i * (n - 1) / (k - 1)) for i in range(k)})


class Result:
    def __init__(self, prob):
        self.prob = prob
        self.kept = [set(range(len(v))) for _, v in prob.space.params]
        self.reasons = {}     # (param, position) -> [reason]
        self.dom = {}         # (param, position) -> the kept position at the cut of the rule that pruned it
        self.notes = []
        self.fired = []       # (rule, pruned positions)

    def kept_count(self):
        n = 1
        for k in self.kept:
            n *= len(k)
        return n

    def is_kept(self, idx):
        return all(k in self.kept[i] for i, k in enumerate(idx))

    def dominator(self, idx):
        return tuple(k if k in self.kept[i] else self.dom[(i, k)] for i, k in enumerate(idx))

    def why(self, idx):
        out = []
        for i, k in enumerate(idx):
            if k not in self.kept[i]:
                out += self.reasons[(i, k)]
        return out


def prune(prob, metric):
    """metric(position tuple, regex) -> the summed metric at that probe, or None if no event matches there."""
    sp = prob.space
    box = prob.probe_box()
    res = Result(prob)
    per_param = {}
    for r in prob.rules:
        i = r.param
        pname, vals = sp.params[i]
        others = [box[j] for j in range(len(box)) if j != i]
        lines = list(itertools.product(*others))
        probed = [p for p, k in enumerate(r.order) if k in box[i]]

        def at(line, p):
            idx = list(line)
            idx.insert(i, r.order[p])
            return tuple(idx)
        m = {}
        missing = None
        for line in lines:
            for p in probed:
                v = metric(at(line, p), r.rx)
                if v is None and missing is None:
                    missing = at(line, p)
                m[(line, p)] = v
        if missing is not None:
            res.notes.append(f"rule {r.name}: no event matches {r.what} at probe {prob.name(missing)}; "
                             "the rule prunes nothing")
            continue
        nl = len(lines)
        cut, reason = None, None
        if r.kind == "unused":
            for p in probed:
                if all(m[(l, p)] <= r.tol for l in lines):
                    cut = p
                    break
            if cut is not None:
                bound = "0" if r.tol == 0 else f"at most {float(r.tol):.4g}"
                reason = (f"rule {r.name} (unused): {r.what} is {bound} at {pname}={vals[r.order[cut]]} at all {nl} "
                          f"probe{'s' if nl > 1 else ''} with {pname}={vals[r.order[cut]]}, so a larger {pname} "
                          "relieves nothing")
        elif r.kind == "idle":
            if all(v <= r.tol for v in m.values()):
                cut = 0
                bound = "0" if r.tol == 0 else f"at most {float(r.tol):.4g}"
                reason = (f"rule {r.name} (idle): {r.what} is {bound} at all {len(m)} probes "
                          f"({pname} = {', '.join(vals[r.order[p]] for p in probed)}): the unit is never used, so "
                          f"{pname} stays at {vals[r.order[0]]}")
        else:
            for a, p in enumerate(probed[:-1]):
                if all(abs(m[(l, q)] - m[(l, p)]) <= r.tol * abs(m[(l, p)]) for l in lines for q in probed[a + 1:]):
                    cut = p
                    break
            if cut is not None:
                within = "" if r.tol == 0 else f" (within {float(r.tol):.4g} of its value)"
                reason = (f"rule {r.name} (saturate): {r.what} does not change{within} from {pname}="
                          f"{vals[r.order[cut]]} to {pname}={vals[r.order[probed[-1]]]} on any of the {nl} probe "
                          f"line{'s' if nl > 1 else ''}, so a larger {pname} adds size and changes nothing")
        if cut is None or cut == len(r.order) - 1:
            continue
        keep = set(r.order[:cut + 1])
        gone = r.order[cut + 1:]
        res.fired.append((r, gone, reason))
        per_param.setdefault(i, []).append((r, keep, gone, r.order[cut], reason))
    for i, entries in per_param.items():
        keep = set(range(len(sp.params[i][1])))
        for _, k, _, _, _ in entries:
            keep &= k
        if not keep:
            res.notes.append(f"parameter {sp.names[i]}: its rules keep no value in common "
                             f"({'; '.join(r.name for r, *_ in entries)}); nothing of it is pruned")
            continue
        res.kept[i] = keep
        for r, _, gone, cutpos, reason in entries:
            for g in gone:
                res.reasons.setdefault((i, g), []).append(reason)
                if (i, g) not in res.dom:
                    res.dom[(i, g)] = cutpos if cutpos in keep else min(keep, key=lambda x: abs(x - g))
    return res


def probe_list(prob):
    return list(itertools.product(*prob.probe_box()))


def summary(prob, res, out):
    n, k = prob.n, res.kept_count()
    probes = probe_list(prob)
    extra = sum(1 for p in probes if not res.is_kept(p))
    out(f"foldscout_dse_prune: {n} configurations ({', '.join(f'{nm} {len(v)}' for nm, v in prob.space.params)}); "
        f"{len(probes)} probes ({prob.policy})")
    for r, gone, reason in res.fired:
        vals = prob.space.params[r.param][1]
        out(f"  prunes {prob.space.names[r.param]}={','.join(vals[g] for g in gone)}: {reason}")
    for note in res.notes:
        out(f"  note: {note}")
    box = " x ".join(f"{nm} {','.join(v[x] for x in sorted(kk))}" for (nm, v), kk in zip(prob.space.params, res.kept))
    out(f"kept: {k} of {n} configurations ({box}); pruned {n - k} ({100 * (n - k) / n:.4g} %)")
    runs = k + extra
    out(f"runs: {len(probes)} probes + {k - (len(probes) - extra)} kept not probed = {runs} of {n} "
        f"(saves {100 * (n - runs) / n:.4g} % of the runs)")
    return probes


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("mode", choices=["probe", "prune", "replay"])
    ap.add_argument("profiles", nargs="*", help="decoded profile CSVs")
    ap.add_argument("--space", required=True, help="TOML: parameters, objective, rules (size, probe optional)")
    ap.add_argument("--policy", help="probe policy: corners or grid:K (default the TOML's [probe], else corners)")
    ap.add_argument("--probe-space", help="probe: write the probe configurations as a sweep --space TOML")
    ap.add_argument("--kept-space", help="prune: write the kept set as a sweep --space TOML")
    ap.add_argument("--pruned", help="prune / replay: one row per pruned configuration with its reasons")
    ap.add_argument("--list-limit", type=int, default=200000, help="--pruned: at most this many configurations")
    ap.add_argument("--explain", help="prune: the reasons for one configuration")
    ap.add_argument("--validate-sample", type=int, help="prune: K pruned configurations and dominators to run")
    ap.add_argument("--seed", type=int, default=1)
    ap.add_argument("--csv", help="replay: one row per configuration")
    a = ap.parse_args(argv)
    try:
        prob = Problem(a.space, a.policy)
        if a.mode == "probe":
            if a.profiles:
                raise pt.ProfileError("probe takes no profiles")
            probes = probe_list(prob)
            print(f"foldscout_dse_prune: {len(probes)} probes ({prob.policy}) of {prob.n} configurations")
            for p in probes:
                print(f"  {prob.name(p)}")
            if a.probe_space:
                write_box(a.probe_space, prob, prob.probe_box())
            return
        if not a.profiles:
            raise pt.ProfileError(f"{a.mode} needs the decoded profiles")
        orc = ProfileOracle(prob, a.profiles)
        probes = probe_list(prob)
        miss = [p for p in probes if p not in orc.have]
        if miss:
            raise pt.ProfileError(f"{len(miss)} of the {len(probes)} probes ({prob.policy}) have no profile: "
                                  f"{', '.join(prob.name(p) for p in miss[:4])}{' ...' if len(miss) > 4 else ''}")
        if a.mode == "replay":
            allmiss = [p for p in all_indices(prob) if p not in orc.have]
            if allmiss:
                raise pt.ProfileError(f"replay needs every configuration of the space: {len(allmiss)} of {prob.n} "
                                      f"missing ({', '.join(prob.name(p) for p in allmiss[:4])}"
                                      f"{' ...' if len(allmiss) > 4 else ''})")
        res = prune(prob, orc.metric)
        summary(prob, res, print)
        if a.pruned:
            rows = []
            for idx in all_indices(prob):
                if not res.is_kept(idx):
                    if len(rows) >= a.list_limit:
                        break
                    rows.append([prob.name(idx), prob.name(res.dominator(idx)), " | ".join(res.why(idx))])
            pt.write_rows(a.pruned, ["config", "dominator", "reasons"], rows)
        if a.mode == "prune":
            if a.kept_space:
                write_box(a.kept_space, prob, res.kept)
            if a.explain:
                by = {prob.name(i): i for i in all_indices(prob)} if prob.n <= 10 ** 6 else None
                idx = by.get(a.explain) if by else None
                if idx is None:
                    raise pt.ProfileError(f"--explain: no configuration '{a.explain}' (names: "
                                          f"{prob.name(next(all_indices(prob)))})")
                if res.is_kept(idx):
                    print(f"explain {a.explain}: kept")
                else:
                    print(f"explain {a.explain}: pruned, dominated by {prob.name(res.dominator(idx))}")
                    for w in res.why(idx):
                        print(f"  {w}")
            pset = set(probes)
            checked = [(i, res.dominator(i)) for i in orc.have
                       if i not in pset and not res.is_kept(i) and res.dominator(i) in orc.have]
            for i, d in sorted(checked):
                ok = better_or_equal(prob.space.sense, orc.objective(d), orc.objective(i))
                print(f"validate {prob.name(i)}: {'dominated' if ok else 'WRONG PRUNE'} by {prob.name(d)} "
                      f"(objective {float(orc.objective(i)):.6g} vs {float(orc.objective(d)):.6g})")
            if a.validate_sample:
                pruned = [i for i in all_indices(prob) if not res.is_kept(i)] if prob.n <= 10 ** 6 else []
                rnd = random.Random(a.seed)
                sample = rnd.sample(pruned, min(a.validate_sample, len(pruned)))
                print(f"validation sample: {len(sample)} pruned configurations and their dominators (run both)")
                for i in sample:
                    print(f"  {prob.name(i)} <= {prob.name(res.dominator(i))}")
            return
        # replay: the ground truth
        sense = prob.space.sense
        pts = [(i, prob.size.of(i), orc.objective(i)) for i in all_indices(prob)]
        obj = {i: o for i, _, o in pts}
        top = (min if sense == "min" else max)(obj.values())
        best = [i for i, o in obj.items() if o == top]
        front = pareto(pts, sense)
        kept_best = [i for i in best if res.is_kept(i)]
        lost_best = [] if kept_best else best      # a tie of a larger size is dominated: one kept best suffices
        lost_front = [i for i in front if not res.is_kept(i)]
        wrong = [i for i in obj if not res.is_kept(i)
                 and not better_or_equal(sense, obj[res.dominator(i)], obj[i])]
        size = {i: s for i, s, _ in pts}
        bigger = [i for i in obj if not res.is_kept(i) and size[res.dominator(i)] > size[i]]
        print(f"replay: best objective {float(top):.6g} ({sense}) at {len(best)} configuration{'s' if len(best) > 1 else ''}: "
              + (f"kept at {', '.join(prob.name(i) for i in kept_best[:4])}{' ...' if len(kept_best) > 4 else ''}"
                 if kept_best else "ALL PRUNED"))
        print(f"  Pareto front (objective against size): {len(front)} configurations, "
              + ("all kept" if not lost_front else f"{len(lost_front)} PRUNED: "
                 + ", ".join(prob.name(i) for i in lost_front[:6])))
        np_ = prob.n - res.kept_count()
        print(f"  pruned configurations against their dominators: {np_ - len(wrong)} of {np_} dominated"
              + ("" if not wrong else f"; WRONG PRUNE: {', '.join(prob.name(i) for i in wrong[:6])}")
              + ("" if not bigger else f"; {len(bigger)} dominators larger than the pruned configuration"))
        ran = set(probes) | {i for i in obj if res.is_kept(i)}
        full = sum(orc.cycles(i) for i in obj)
        part = sum(orc.cycles(i) for i in ran)
        print(f"  runs: {len(ran)} of {prob.n} ({100 * len(ran) / prob.n:.4g} %); target cycles: {part} of {full} "
              f"({100 * part / full:.4g} %)")
        print(f"replay verdict: {'SAFE (the best objective and every front configuration kept)' if not lost_best and not lost_front else 'UNSAFE'}"
              + (f"; {len(wrong)} pruned configurations off the front beat their dominators" if wrong and not lost_best
                 and not lost_front else ""))
        if a.csv:
            rows = []
            for i, s, o in pts:
                rows.append([prob.name(i), f"{float(o):.6g}", f"{float(s):.6g}", "yes" if i in set(probes) else "",
                             "kept" if res.is_kept(i) else "pruned", "yes" if i in best else "",
                             "yes" if i in front else "", "" if res.is_kept(i) else prob.name(res.dominator(i)),
                             " | ".join(res.why(i))])
            pt.write_rows(a.csv, ["config", "objective", "size", "probe", "status", "best", "front", "dominator",
                                  "reasons"], rows)
    except (pt.ProfileError, OSError, ValueError, re.error, tomllib.TOMLDecodeError) as ex:
        sys.exit(f"foldscout_dse_prune: {ex}")


if __name__ == "__main__":
    main()
