#!/usr/bin/env python3
"""foldscout_dse_space.py: the design space shared by FoldScout's design-space tools (FOLDSIM_PROFILE, C14).

foldscout_dse_prune.py (FOLDSCOUT_DSE_PRUNE: profile-guided pruning), foldscout_dse_bo.py (FOLDSCOUT_DSE_BO: Bayesian
optimisation) and foldscout_dse_compare.py (their evaluation) read one space TOML and one run/evaluate interface:

  the space    [[parameter]] (name, values: the cheapest first), [objective] (events, sense = "min" or "max") and
               an optional [size] expr (foldscout_dse_prune.py's docstring); each tool reads its own tables beside them
  runs         the configurations to run are written as a foldsim_profile_sweep.py --space TOML: a box of value lists
               (write_box), or explicit [[point]] entries (write_points); foldsim_profile_sweep.py runs and decodes them
  results      the decoded profiles of the configurations run (ProfileOracle: the objective and any event's metric of
               each), the Pareto front of objective against size (pareto) and the hypervolume it covers (hypervolume)
  the seam     a kept set (foldscout_dse_prune.py prune --kept-space) is a box that read_box turns back into
               configurations: foldscout_dse_bo.py suggest --within takes it
"""

import ast
import itertools
import operator
import os
import re
import sys
import tomllib
from fractions import Fraction

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import foldsim_profile_table as pt  # noqa: E402
import foldsim_profile_search as ps  # noqa: E402


def number(v):
    try:
        return Fraction(v)
    except (ValueError, ZeroDivisionError):
        return None


class SizeExpr:
    """A configuration's size: a safe arithmetic expression of the parameters."""
    OPS = {ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul, ast.Div: operator.truediv,
           ast.Pow: operator.pow, ast.FloorDiv: operator.floordiv, ast.Mod: operator.mod}

    def __init__(self, expr, space):
        self.space, self.expr = space, expr
        if expr is None:
            return
        try:
            self.tree = ast.parse(expr, mode="eval").body
        except SyntaxError as ex:
            raise pt.ProfileError(f"[size] expr '{expr}': {ex.msg}")
        for n in ast.walk(self.tree):
            if isinstance(n, ast.Name):
                if n.id not in space.names and n.id not in ("min", "max"):
                    raise pt.ProfileError(f"[size] expr '{expr}': no parameter '{n.id}' in the space")
            elif not isinstance(n, (ast.BinOp, ast.UnaryOp, ast.Constant, ast.Call, ast.Load, ast.USub, ast.UAdd,
                                    *self.OPS)):
                raise pt.ProfileError(f"[size] expr '{expr}': only numbers, parameters, + - * / // % ** and "
                                      f"min/max ({type(n).__name__})")
            if isinstance(n, ast.Constant) and not isinstance(n.value, (int, float)):
                raise pt.ProfileError(f"[size] expr '{expr}': only numbers, not {n.value!r}")
            if isinstance(n, ast.Call) and not (isinstance(n.func, ast.Name) and n.func.id in ("min", "max")):
                raise pt.ProfileError(f"[size] expr '{expr}': the only calls are min and max")
        self.vals = [[number(v) if number(v) is not None else Fraction(k) for k, v in enumerate(vs)]
                     for _, vs in space.params]

    def _ev(self, n, env):
        if isinstance(n, ast.Constant):
            return Fraction(n.value)
        if isinstance(n, ast.Name):
            return env[n.id]
        if isinstance(n, ast.UnaryOp):
            v = self._ev(n.operand, env)
            return -v if isinstance(n.op, ast.USub) else v
        if isinstance(n, ast.BinOp):
            return self.OPS[type(n.op)](self._ev(n.left, env), self._ev(n.right, env))
        f = min if n.func.id == "min" else max
        return f(self._ev(a, env) for a in n.args)

    def of(self, idx):
        """The size of the configuration with value positions idx."""
        if self.expr is None:
            return Fraction(sum(idx))
        env = {name: self.vals[i][k] for i, (name, k) in enumerate(zip(self.space.names, idx))}
        return self._ev(self.tree, env)

class DseSpace:
    """The space TOML: parameters, objective, size. Configurations are tuples of value positions (idx)."""

    def __init__(self, path):
        self.path = path
        self.space = sp = ps.Space(path, need_maps=False)
        self.size = SizeExpr(sp.cfg.get("size", {}).get("expr"), sp)
        self.n = 1
        for _, v in sp.params:
            self.n *= len(v)

    def point(self, idx):
        return tuple(self.space.params[i][1][k] for i, k in enumerate(idx))

    def index(self, point):
        return tuple(self.space.params[i][1].index(v) for i, v in enumerate(point))

    def name(self, idx):
        return ";".join(f"{n}={v}" for n, v in zip(self.space.names, self.point(idx)))


def all_indices(prob):
    return itertools.product(*[range(len(v)) for _, v in prob.space.params])


def toml_values(vals):
    return "[" + ", ".join(v if re.fullmatch(r"-?\d+", v) else '"' + v.replace('"', '\\"') + '"' for v in vals) + "]"


def write_box(path, prob, box):
    """A box (one set of value positions a parameter) as a foldsim_profile_sweep.py --space TOML."""
    with open(path, "w") as f:
        for (n, vals), keep in zip(prob.space.params, box):
            f.write(f'[[parameter]]\nname = "{n}"\nvalues = {toml_values([vals[k] for k in sorted(keep)])}\n')


def write_points(path, prob, idxs):
    """Explicit configurations as a foldsim_profile_sweep.py --space TOML: the parameters with the values used,
    then one [[point]] per configuration (the sweep runs those, not the product)."""
    with open(path, "w") as f:
        for d, (n, vals) in enumerate(prob.space.params):
            used = sorted({i[d] for i in idxs})
            f.write(f'[[parameter]]\nname = "{n}"\nvalues = {toml_values([vals[k] for k in used])}\n')
        for i in idxs:
            f.write("[[point]]\n" + "".join(f"{n} = {toml_values([v])[1:-1]}\n"
                                             for n, v in zip(prob.space.names, prob.point(i))))


def read_box(path, prob):
    """The configurations of a box TOML (write_box's, e.g. foldscout_dse_prune.py --kept-space) of this space."""
    with open(path, "rb") as f:
        cfg = tomllib.load(f)
    box = {p.get("name"): [str(v) for v in p.get("values", [])] for p in cfg.get("parameter", [])}
    keep = []
    for n, vals in prob.space.params:
        if n not in box:
            raise pt.ProfileError(f"{path}: no parameter {n} (the kept set of another space?)")
        bad = [v for v in box[n] if v not in vals]
        if bad:
            raise pt.ProfileError(f"{path}: parameter {n}: value {bad[0]} is not in the space")
        keep.append({vals.index(v) for v in box[n]})
    return [i for i in all_indices(prob) if all(k in keep[d] for d, k in enumerate(i))]


class ProfileOracle:
    """The decoded profiles given, by position tuple."""

    def __init__(self, prob, profiles):
        self.prob = prob
        self.runs = ps.Runs(prob.space, profiles)
        self.have = {prob.index(p): c for p, c in self.runs.cfg.items()}
        self.length = {}
        for (c, _), s in self.runs.last.items():
            self.length[c] = max(self.length.get(c, 0), s.cycle)

    def metric(self, idx, rx):
        if idx not in self.have:
            raise pt.ProfileError(f"no profile for configuration {self.prob.name(idx)}")
        return self.runs.summed(self.prob.point(idx), rx)

    def objective(self, idx):
        return self.runs.objective(self.prob.point(idx))

    def cycles(self, idx):
        return self.length[self.have[idx]]


def better_or_equal(sense, a, b):
    return a <= b if sense == "min" else a >= b


def pareto(points, sense):
    """The non-dominated (size, objective) points: [(idx, size, obj)] -> set of idx (size and objective both no
    worse with one better is domination; equal points are all on the front)."""
    sign = 1 if sense == "min" else -1
    pts = sorted(points, key=lambda t: (t[1], sign * t[2]))
    front, best = set(), None
    i = 0
    while i < len(pts):
        j = i
        while j < len(pts) and pts[j][1] == pts[i][1]:
            j += 1
        top = sign * pts[i][2]     # the best objective at this size
        if best is None or top < best:
            for t in pts[i:j]:
                if sign * t[2] == top:
                    front.add(t[0])
            best = top
        i = j
    return front


def hypervolume(points, sense, smax):
    """The area the points [(idx, size, obj)] dominate, the size divided by smax and the objective normalised over
    the points (both minimised), up to the reference point (1.1, 1.1); 0 for no points."""
    if not points:
        return 0.0
    ys = [(1 if sense == "min" else -1) * float(o) for _, _, o in points]
    lo, span = min(ys), (max(ys) - min(ys)) or 1.0
    pts = sorted((float(s) / smax, (y - lo) / span) for (_, s, _), y in zip(points, ys))
    area, low, prev = 0.0, 1.1, None
    for s, y in pts:
        if y < low:
            if prev is not None:
                area += (s - prev[0]) * (1.1 - prev[1])
            prev, low = (s, y), y
    return area + (1.1 - prev[0]) * (1.1 - prev[1])
