#!/usr/bin/env python3
"""foldsim_profile_search.py: profile-guided choice of the next configuration to run (FOLDSIM_PROFILE, C14).

Input: the decoded profile CSVs of the configurations run so far (as foldsim_profile_matrix.py takes them;
configuration names k=v;k=v) and a TOML file that the user writes. Nothing is keyed to a design: the user says
which parameters there are, which events each parameter controls and which way, and what to optimise.

    [[parameter]]                    # the space: every parameter, its values in order
    name = "threads"
    values = [4, 8, 16, 32]

    [objective]                      # the sum of the metric of the matching events; min or max
    events = ":cycles$"              # re.search over "<rtl path>:<label>"
    sense = "min"

    [[map]]                          # a stall class and the parameter that relieves it
    name = "mshr"
    events = "l2.*:stall_mshr$"
    parameter = "threads"
    direction = "up"                 # up: the next larger value relieves it; down: the next smaller

The metric of an event is foldsim_profile_matrix.py's: the rate per target cycle for the cumulative kinds, else
the last value. A class's stall share at a configuration is its events' summed metric over the sum of every
class's.

propose (default): from the best configuration run so far (by the objective), move the parameter of the class
with the highest stall share one value in its direction; ties by that class's sensitivity to its parameter in the
runs so far (C13: the largest change of its summed metric between two adjacent values with the others held), then
by the order in the file. A move that leaves the space or reaches a configuration already run goes to the next
class. Prints the next configuration, or "next: none" with the reason when no class has a move.

--replay: the profiles of EVERY configuration of the space (refused by name if one is missing). From --start (or
from every configuration, --all-starts) the policy runs: each step it sees only the configurations it has visited.
Reported: the configurations it visits up to and including the best one (or that it stops without it), against an
exhaustive sweep in the space's order (the best one's position) and a random order (the expected position of the
first best one, (N + 1) / (k + 1) for k best of N, exact). --csv FILE: one row per start.

No fitting: a Bayesian comparison would need scikit-optimize, which this tool does not use.
"""

import argparse
import itertools
import os
import re
import sys
import tomllib
from fractions import Fraction

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import foldsim_profile_table as pt  # noqa: E402
import foldsim_profile_matrix as pm  # noqa: E402


class Space:
    def __init__(self, path, need_maps=True):
        with open(path, "rb") as f:
            cfg = tomllib.load(f)
        self.params = []
        for p in cfg.get("parameter", []):
            if "name" not in p or len(p.get("values", [])) < 2:
                raise pt.ProfileError(f"{path}: every [[parameter]] needs a name and two or more values ({p})")
            vals = [str(v) for v in p["values"]]
            if len(set(vals)) != len(vals):
                raise pt.ProfileError(f"{path}: parameter {p['name']} lists a value twice")
            self.params.append((p["name"], vals))
        if not self.params:
            raise pt.ProfileError(f"{path}: no [[parameter]] entries")
        self.names = [n for n, _ in self.params]
        if len(set(self.names)) != len(self.names):
            raise pt.ProfileError(f"{path}: a parameter is named twice")
        obj = cfg.get("objective")
        if not obj or "events" not in obj or obj.get("sense") not in ("min", "max"):
            raise pt.ProfileError(f"{path}: [objective] needs events and sense = \"min\" or \"max\"")
        self.objective, self.sense = re.compile(obj["events"]), obj["sense"]
        self.cfg = cfg   # the whole file, for tools that read more tables from it (foldscout_dse_prune.py)
        self.maps = []
        for m in cfg.get("map", []):
            if not all(k in m for k in ("name", "events", "parameter", "direction")):
                raise pt.ProfileError(f"{path}: every [[map]] needs name, events, parameter and direction ({m})")
            if m["parameter"] not in self.names:
                raise pt.ProfileError(f"{path}: map {m['name']}: no parameter '{m['parameter']}' in the space")
            if m["direction"] not in ("up", "down"):
                raise pt.ProfileError(f"{path}: map {m['name']}: direction must be up or down")
            self.maps.append((m["name"], re.compile(m["events"]), m["parameter"], m["direction"]))
        if not self.maps and need_maps:
            raise pt.ProfileError(f"{path}: no [[map]] entries")

    def points(self):
        """Every configuration as a tuple of value strings, in the space's order (the first parameter slowest)."""
        return list(itertools.product(*[v for _, v in self.params]))

    def point_of(self, kv, cfg):
        if set(kv) != set(self.names):
            raise pt.ProfileError(f"configuration '{cfg}' names {','.join(sorted(kv))}; the space has "
                                  f"{','.join(sorted(self.names))}")
        pt_ = tuple(kv[n] for n in self.names)
        for (n, vals), v in zip(self.params, pt_):
            if v not in vals:
                raise pt.ProfileError(f"configuration '{cfg}': {n}={v} is not a value of the space ({','.join(vals)})")
        return pt_


class Runs:
    """The profiles run so far, by point of the space."""

    def __init__(self, space, profiles):
        self.last, self.events = pm.load_runs(profiles, None)
        configs = sorted({c for c, _ in self.last}, key=pt.natural)
        params = pm.parameters(configs)
        self.space = space
        self.cfg = {}
        for c in configs:
            self.cfg[space.point_of(params[c], c)] = c
        first = configs[0]
        self.order = [kv.split("=", 1)[0] for kv in first.split(";") if kv]   # the key order of the names

    def name(self, point):
        if point in self.cfg:
            return self.cfg[point]
        kv = dict(zip(self.space.names, point))
        return ";".join(f"{k}={kv[k]}" for k in self.order)

    def summed(self, point, rx):
        """The summed metric of the events matching rx at point; None if no such event is present there."""
        c, total, any_ = self.cfg[point], Fraction(0), False
        for e in self.events:
            if rx.search(e):
                m = pm.metric(self.last.get((c, e)))
                if m is not None:
                    total += Fraction(m)
                    any_ = True
        return total if any_ else None

    def objective(self, point):
        v = self.summed(point, self.space.objective)
        if v is None:
            raise pt.ProfileError(f"no objective event at configuration {self.name(point)}")
        return v


def best_of(runs, visited):
    sign = 1 if runs.space.sense == "min" else -1
    order = {p: i for i, p in enumerate(visited)}
    return min(visited, key=lambda p: (sign * runs.objective(p), order[p]))


def step(space, point, param, direction):
    i = space.names.index(param)
    vals = space.params[i][1]
    j = vals.index(point[i]) + (1 if direction == "up" else -1)
    if not 0 <= j < len(vals):
        return None
    return point[:i] + (vals[j],) + point[i + 1:]


def sensitivity(runs, visited, rx, param):
    """The largest |change| of rx's summed metric between two visited points adjacent in param, others held."""
    best = Fraction(0)
    vs = set(visited)
    for p in visited:
        q = step(runs.space, p, param, "up")
        if q in vs:
            a, b = runs.summed(p, rx), runs.summed(q, rx)
            if a is not None and b is not None:
                best = max(best, abs(b - a))
    return best


def propose(runs, visited):
    """(next point or None, reason)."""
    space = runs.space
    cur = best_of(runs, visited)
    sums = [(name, rx, par, d, runs.summed(cur, rx) or Fraction(0)) for name, rx, par, d in space.maps]
    total = sum(s for *_, s in sums)
    ranked = []
    for k, (name, rx, par, d, s) in enumerate(sums):
        share = s / total if total else Fraction(0)
        ranked.append((-share, -sensitivity(runs, visited, rx, par), k, name, par, d, share))
    ranked.sort()
    vs = set(visited)
    why = []
    for _, negsens, _, name, par, d, share in ranked:
        nxt = step(space, cur, par, d)
        if nxt is None:
            why.append(f"{name}: {par} has no value {'above' if d == 'up' else 'below'} {cur[space.names.index(par)]}")
            continue
        if nxt in vs:
            why.append(f"{name}: {runs.name(nxt)} already run")
            continue
        return nxt, (f"from {runs.name(cur)} (best so far): {name} has stall share {float(share):.4g}"
                     f" (sensitivity {float(-negsens):.4g}); move {par} {d}")
    return None, f"from {runs.name(cur)} (best so far): no class has a move ({'; '.join(why)})"


def replay(runs, start):
    visited = [start]
    target = set(bests(runs))
    while visited[-1] not in target:
        nxt, _ = propose(runs, visited)
        if nxt is None:
            return visited, False
        visited.append(nxt)
    return visited, True


def bests(runs):
    vals = {p: runs.objective(p) for p in runs.space.points()}
    top = (min if runs.space.sense == "min" else max)(vals.values())
    return [p for p in runs.space.points() if vals[p] == top]


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("profiles", nargs="+", help="decoded profile CSVs of the configurations run so far")
    ap.add_argument("--space", required=True, help="TOML: parameters, objective, map")
    ap.add_argument("--replay", action="store_true", help="evaluate the policy over a complete space")
    ap.add_argument("--start", help="--replay: the first configuration")
    ap.add_argument("--all-starts", action="store_true", help="--replay: every configuration as the first")
    ap.add_argument("--csv", help="--replay: one row per start")
    a = ap.parse_args(argv)
    try:
        space = Space(a.space)
        runs = Runs(space, a.profiles)
        if not a.replay:
            if a.start or a.all_starts or a.csv:
                raise pt.ProfileError("--start, --all-starts and --csv are for --replay")
            nxt, why = propose(runs, list(runs.cfg))
            print(f"next: {runs.name(nxt) if nxt else 'none'}")
            print(f"  {why}")
            return
        missing = [p for p in space.points() if p not in runs.cfg]
        if missing:
            raise pt.ProfileError(f"--replay needs every configuration of the space: {len(missing)} of "
                                  f"{len(space.points())} missing ({', '.join(runs.name(p) for p in missing[:4])}"
                                  f"{' ...' if len(missing) > 4 else ''})")
        if bool(a.start) == bool(a.all_starts):
            raise pt.ProfileError("--replay needs --start CONFIG or --all-starts")
        pts = space.points()
        top = bests(runs)
        n, k = len(pts), len(top)
        exhaustive = pts.index(top[0]) + 1
        rand = Fraction(n + 1, k + 1)
        if a.start:
            by_name = {c: p for p, c in runs.cfg.items()}
            if a.start not in by_name:
                raise pt.ProfileError(f"--start: no configuration '{a.start}'")
            starts = [by_name[a.start]]
        else:
            starts = pts
        rows = []
        for s in starts:
            path, ok = replay(runs, s)
            rows.append((s, path, ok))
        print(f"replay: {n} configurations; best {', '.join(runs.name(p) for p in top)} "
              f"(objective {float(runs.objective(top[0])):.6g}, {space.sense})")
        print(f"  exhaustive sweep (space order): the best at position {exhaustive} of {n}; "
              f"random order: expected position {float(rand):.4g} ({rand})")
        if a.start:
            s, path, ok = rows[0]
            print(f"  policy from {runs.name(s)}: {'reaches the best' if ok else 'stops without the best'} after "
                  f"{len(path)} configurations: {' -> '.join(runs.name(p) for p in path)}")
        else:
            reached = [len(p) for _, p, ok in rows if ok]
            mean = Fraction(sum(reached), len(reached)) if reached else None
            print(f"  policy from each of the {n} starts: reaches the best from {len(reached)}; visits to the best: "
                  + (f"mean {float(mean):.4g}, worst {max(reached)}" if reached else "none"))
        if a.csv:
            pt.write_rows(a.csv, ["start", "reached", "visits", "path", "exhaustive_position", "random_expected"],
                          [[runs.name(s), "yes" if ok else "no", len(path), " > ".join(runs.name(p) for p in path),
                            exhaustive, f"{float(rand):.6g}"] for s, path, ok in rows])
    except (pt.ProfileError, OSError, ValueError, re.error, tomllib.TOMLDecodeError) as ex:
        sys.exit(f"foldsim_profile_search: {ex}")


if __name__ == "__main__":
    main()
