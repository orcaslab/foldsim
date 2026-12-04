#!/usr/bin/env python3
"""foldscout_dse_bo.py: Bayesian optimisation over a FoldScout design space (FOLDSCOUT_DSE_BO; C14).

The other way to explore a space whose configurations run on the card from one image: instead of sweeping, ask which
configurations to run next given the profiles of those run so far, run them (foldsim_profile_sweep.py with the
--space TOML written here), decode, and ask again. Stateless: the state is the set of decoded profiles given.

Input: the space TOML of foldscout_dse_prune.py ([[parameter]], [objective], [size]; [[rule]] and [probe] are read only
by the pruning tool and ignored here) and the decoded profiles of the configurations run so far.

Modes:
  suggest   the next --count configurations by --method, written with --out-space as a sweep --space TOML (one
            [[point]] per configuration) and printed. While fewer than --initial configurations have run, the
            suggestions are uniformly random (seeded) among the candidates.
  front     the best objective and the Pareto front (objective against size) of the configurations run so far,
            and the hypervolume they cover.

The seam with pruning (foldscout_dse_prune.py, FOLDSCOUT_DSE_PRUNE): --within KEPT.toml, the kept set that
`foldscout_dse_prune.py prune --kept-space KEPT.toml` writes, restricts the candidates to it; the probes' profiles
still inform the model. Pruning first and then BO over the kept set is one combination; it is not tuned here.

Methods (one implementation, also used by foldscout_dse_compare.py's evaluation):
  gp       single objective: a Gaussian process (Matern 5/2 with a length per parameter, a noise term), expected
           improvement (as scikit-optimize's gp_minimize: the practice of gem5 design-space studies)
  rf       single objective: extremely randomised trees (100, the spread of the trees as the uncertainty), expected
           improvement (as scikit-optimize's forest_minimize, SMAC-like)
  gp-size  gp on the objective plus 0.05 x the size (both normalised): one scalarisation of the front
  parego   the front: each step a random weight, the augmented Chebyshev scalarisation of the normalised objective
           and size, gp and expected improvement on it (Knowles 2006)
  ehvi     the front: gp on the objective, the size known from the parameters, the expected hypervolume improvement
           over the observed front (Gauss-Hermite quadrature, 20 points)
Each parameter is modelled by its value position (0 .. n-1, scaled to [0, 1]). The acquisition is taken over every
candidate not yet run, or 2,000 drawn at random when there are more. --count > 1: the next ones by the kriging
believer (each choice added with the model's mean as its value). Needs numpy, scipy and scikit-learn (refused by name
without them; scikit-optimize installs all three).
"""

import argparse
import math
import os
import sys
import warnings

# One thread for the surrogates' linear algebra (BLAS would take every core of a shared server).
for _v in ("OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS"):
    os.environ.setdefault(_v, "1")

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import foldsim_profile_table as pt  # noqa: E402
import foldscout_dse_space as ds  # noqa: E402

METHODS = ("gp", "rf", "gp-size", "parego", "ehvi")
FRONT_METHODS = ("parego", "ehvi")
MAX_CANDIDATES = 2000


def need():
    try:
        import numpy as np
        from scipy.stats import norm
        from sklearn.ensemble import ExtraTreesRegressor
        from sklearn.gaussian_process import GaussianProcessRegressor
        from sklearn.gaussian_process.kernels import ConstantKernel, Matern, WhiteKernel
    except ImportError as ex:
        raise pt.ProfileError(f"Bayesian optimisation needs numpy, scipy and scikit-learn ({ex.name} is missing; "
                              "pip install scikit-optimize)")
    return np, norm, ExtraTreesRegressor, GaussianProcessRegressor, ConstantKernel, Matern, WhiteKernel


class Model:
    """The space as arrays: every configuration's scaled positions and normalised size; candidates by index."""

    def __init__(self, prob, sense, size):
        np = need()[0]
        self.np = np
        self.prob = prob
        self.keys = list(ds.all_indices(prob))
        self.where = {k: j for j, k in enumerate(self.keys)}
        dims = [len(v) for _, v in prob.space.params]
        self.pos = np.array(self.keys, dtype=float) / np.maximum(np.array(dims, dtype=float) - 1, 1)
        s = np.array([float(size(k)) for k in self.keys])
        self.sn = s / (s.max() or 1.0)
        self.sign = 1.0 if sense == "min" else -1.0


class Step:
    """One method's model across steps: the GP's fitted kernel kept between refits (every `refit` steps)."""

    def __init__(self, model, method, seed, refit=1):
        if method not in METHODS:
            raise pt.ProfileError(f"no method '{method}' ({', '.join(METHODS)})")
        self.m, self.method, self.refit = model, method, refit
        self.rng = model.np.random.default_rng(seed)
        self.kernel, self.steps = None, 0
        self.seed = seed

    def _gp(self, X, t):
        np, _, _, GPR, CK, Matern, White = need()
        fresh = self.kernel is None or self.steps % self.refit == 0
        k = CK(1.0) * Matern(length_scale=np.ones(X.shape[1]), nu=2.5) + White(1e-4) if fresh else self.kernel
        gp = GPR(k, normalize_y=True, optimizer="fmin_l_bfgs_b" if fresh else None, random_state=self.seed)
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            gp.fit(X, t)
        self.kernel = gp.kernel_
        return gp

    def candidates(self, pool, seen):
        """Up to MAX_CANDIDATES indices from pool (a list of indices) not in seen."""
        np = self.m.np
        free = [j for j in pool if j not in seen] if len(pool) - len(seen) <= 4 * MAX_CANDIDATES else None
        if free is not None:
            if len(free) <= MAX_CANDIDATES:
                return np.array(free)
            return self.rng.choice(np.array(free), size=MAX_CANDIDATES, replace=False)
        out = []
        while len(out) < MAX_CANDIDATES:
            for j in self.rng.integers(0, len(pool), size=MAX_CANDIDATES):
                if pool[j] not in seen:
                    out.append(pool[j])
            out = list(dict.fromkeys(out))
        return np.array(out[:MAX_CANDIDATES])

    def choose(self, obs_idx, obs_y, cand):
        """The candidate (an index) the acquisition prefers. obs_y: the raw objective of each observed index."""
        np, norm, ET = self.m.np, need()[1], need()[2]
        X = self.m.pos[obs_idx]
        y = self.m.sign * np.asarray(obs_y, dtype=float)
        span = (y.max() - y.min()) or 1.0
        yn = (y - y.min()) / span
        s = self.m.sn[obs_idx]
        if self.method == "parego":
            w = self.rng.uniform()
            t = np.maximum(w * yn, (1 - w) * s) + 0.05 * (w * yn + (1 - w) * s)
        elif self.method == "gp-size":
            t = yn + 0.05 * s
        else:
            t = yn
        Xc = self.m.pos[cand]
        if self.method == "rf":
            et = ET(n_estimators=100, min_samples_leaf=3, random_state=self.seed).fit(X, t)
            per = np.stack([e.predict(Xc) for e in et.estimators_])
            mu, sd = per.mean(axis=0), per.std(axis=0)
        else:
            mu, sd = self._gp(X, t).predict(Xc, return_std=True)
        sd = np.maximum(sd, 1e-9)
        self.steps += 1
        if self.method != "ehvi":
            best = t.min()
            z = (best - mu) / sd
            acq = (best - mu) * norm.cdf(z) + sd * norm.pdf(z)
        else:
            acq = ehvi(np, s, yn, self.m.sn[cand], mu, sd)
        return int(cand[int(np.argmax(acq))]), float(mu[int(np.argmax(acq))]) * span + y.min()


def ehvi(np, s, yn, cs, mu, sd):
    """Expected hypervolume improvement (both minimised) of candidates of size cs, objective ~ N(mu, sd), over the
    observed points (s, yn); reference point (1.1, 1.1) (the size is scaled by the space's largest, the objective
    by the observed range)."""
    order = np.lexsort((yn, s))
    fs, fy, low = [], [], math.inf
    for j in order:
        if yn[j] < low:
            fs.append(s[j])
            fy.append(yn[j])
            low = yn[j]
    edges = np.array(fs + [1.1])
    level = np.array(fy)
    c = cs[:, None]
    span = np.clip(edges[1:][None, :] - np.maximum(edges[:-1][None, :], c), 0, None)
    before = np.clip(edges[0] - cs, 0, None)
    z, w = np.polynomial.hermite_e.hermegauss(20)
    w = w / w.sum()
    yq = mu[:, None] + sd[:, None] * z[None, :]
    gain = (span[:, None, :] * np.clip(level[None, None, :] - yq[:, :, None], 0, None)).sum(axis=2)
    gain = gain + before[:, None] * np.clip(1.1 - yq, 0, None)
    return gain @ w


def suggest(model, method, seed, obs, pool, count, initial):
    """count indices to run next. obs: {index: objective} of the configurations run; pool: candidate indices."""
    step = Step(model, method, seed)
    seen = {model.where[k] for k in obs}
    pool_j = [model.where[k] for k in pool]
    obs_idx = [model.where[k] for k in obs]
    obs_y = [float(v) for v in obs.values()]
    out = []
    free = [j for j in pool_j if j not in seen]
    while len(out) < count and free:
        if len(obs_idx) < initial:
            j = int(step.rng.choice(free))
            mean = None
        else:
            j, mean = step.choose(obs_idx, obs_y, step.candidates(pool_j, seen))
        out.append(model.keys[j])
        seen.add(j)
        free.remove(j)
        if mean is not None:   # the kriging believer for the next of this batch
            obs_idx.append(j)
            obs_y.append(mean * model.sign)
    return out


def loop(model, method, seed, budget, objective, pool=None, initial=10, done=None, refit=10, start=None):
    """A whole run for an evaluation: runs (indices, in order) until budget or done(set of indices run) is true.
    start (the seam: pruning's probes, with pool its kept set): configurations already run before the loop, first in
    the order and observed by the model; then random choices from the pool until `initial` have run in all (as
    suggest), then the method's. With start, budget counts the loop's own runs only, not start's."""
    step = Step(model, method, seed, refit=refit)
    pool_j = list(range(len(model.keys))) if pool is None else [model.where[k] for k in pool]
    if start is not None:
        order = [model.where[k] for k in start]
        seen = set(order)
        free = [j for j in pool_j if j not in seen]
        budget = len(order) + min(budget, len(free))
        rand = min(max(initial - len(order), 0), budget - len(order))
        if rand:
            order += [free[int(i)] for i in step.rng.choice(len(free), size=rand, replace=False)]
            seen = set(order)
        ys = [float(objective(model.keys[j])) for j in order]
        while len(order) < budget and not (done and done({model.keys[j] for j in order})):
            j, _ = step.choose(order, ys, step.candidates(pool_j, seen))
            order.append(j)
            seen.add(j)
            ys.append(float(objective(model.keys[j])))
        return [model.keys[j] for j in order]
    budget = min(budget, len(pool_j))
    first = step.rng.choice(len(pool_j), size=min(initial, budget), replace=False)
    order = [pool_j[int(i)] for i in first]
    seen = set(order)
    ys = [float(objective(model.keys[j])) for j in order]
    while len(order) < budget and not (done and done({model.keys[j] for j in order})):
        j, _ = step.choose(order, ys, step.candidates(pool_j, seen))
        order.append(j)
        seen.add(j)
        ys.append(float(objective(model.keys[j])))
    return [model.keys[j] for j in order]


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("mode", choices=("suggest", "front"))
    ap.add_argument("profiles", nargs="*", help="decoded profile CSVs of the configurations run so far")
    ap.add_argument("--space", required=True, help="the space TOML (foldscout_dse_prune.py's)")
    ap.add_argument("--method", default="ehvi", help=f"suggest: one of {', '.join(METHODS)}")
    ap.add_argument("--count", type=int, default=1, help="suggest: how many configurations")
    ap.add_argument("--initial", type=int, default=10, help="suggest: random suggestions until this many have run")
    ap.add_argument("--seed", type=int, default=1)
    ap.add_argument("--within", help="suggest: only the configurations of this kept set (foldscout_dse_prune.py "
                    "prune --kept-space)")
    ap.add_argument("--out-space", help="suggest: write the suggestions as a sweep --space TOML")
    a = ap.parse_args(argv)
    try:
        prob = ds.DseSpace(a.space)
        sense = prob.space.sense
        orc = ds.ProfileOracle(prob, a.profiles) if a.profiles else None
        obs = {i: orc.objective(i) for i in orc.have} if orc else {}
        obs = {i: v for i, v in obs.items() if v is not None}
        if a.mode == "front":
            if not obs:
                raise pt.ProfileError("front: no profiles given")
            pts = [(i, prob.size.of(i), o) for i, o in obs.items()]
            top = (min if sense == "min" else max)(obs.values())
            front = ds.pareto(pts, sense)
            smax = max(prob.size.of(i) for i in ds.all_indices(prob)) or 1
            print(f"front: {len(obs)} of {prob.n} configurations run; best objective {float(top):.6g} at "
                  + ", ".join(prob.name(i) for i in sorted(obs) if obs[i] == top))
            print(f"front: {len(front)} configurations on the Pareto front (objective against size); hypervolume "
                  f"{ds.hypervolume([p for p in pts if p[0] in front], sense, smax):.4f}")
            for i in sorted(front, key=lambda i: prob.size.of(i)):
                print(f"  {prob.name(i)}  size {prob.size.of(i)}  objective {float(obs[i]):.6g}")
            return
        if a.method not in METHODS:
            raise pt.ProfileError(f"--method: no method '{a.method}' ({', '.join(METHODS)})")
        if a.count < 1:
            raise pt.ProfileError("--count must be 1 or more")
        pool = ds.read_box(a.within, prob) if a.within else list(ds.all_indices(prob))
        model = Model(prob, sense, prob.size.of)
        nxt = suggest(model, a.method, a.seed, obs, pool, a.count, a.initial)
        how = "random (fewer than --initial run)" if len(obs) < a.initial else a.method
        print(f"suggest: {len(obs)} configurations run; candidates {len(pool)}"
              f"{' (within ' + a.within + ')' if a.within else ''}; next {len(nxt)} by {how}")
        for i in nxt:
            print(f"  {prob.name(i)}")
        if not nxt:
            print("suggest: every candidate has run")
        if a.out_space and nxt:
            ds.write_points(a.out_space, prob, nxt)
    except (pt.ProfileError, OSError, ValueError, ds.tomllib.TOMLDecodeError) as ex:
        sys.exit(f"foldscout_dse_bo: {ex}")


if __name__ == "__main__":
    main()
