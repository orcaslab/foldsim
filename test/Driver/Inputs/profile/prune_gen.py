#!/usr/bin/env python3
"""Generated test designs with a known truth for foldscout_dse_prune.py (FOLDSCOUT_DSE_PRUNE).

A design is a set of structures, each sized by one parameter, whose counters are exact integers of a run of WORK
target operations, as a folded simulator would report them:

  queue i    parameter q<i> (entries 1, 2, 4, ... 64): full_stall = WORK * max(0, need - entries) * c // need;
             a queue whose need is at most its first value never fills.
  pool i     parameter u<i> (units 1, 2, 3, 4, 6, 8): busy = WORK * demand // 8, stall = WORK * max(0, demand -
             units) * c // demand; demand 0 (a quarter of the pools) is a unit that is never used.
  accel i    parameter a<i> (0, 1): if the workload uses it, enabling it saves WORK * g // 10 cycles and its busy
             counter counts them; an unused accelerator is never busy.

cycles = WORK + every stall - every saving (the objective, min); size = the sum of entries x a per-queue weight,
units x a per-pool weight and 40 per enabled accelerator. Families:

  mono    each stall falls as its own parameter grows (the rules' premises hold).
  inter   a queue's need grows with a pool's busy units (more units, more in flight): the parameters interact.
  rugged  as inter, and one parameter's cycles are not monotone (a dip at an unprobed value): saturate's premise
          fails there, and a wrong prune is possible.

Used in-process (Design.metric / truth) by dse_eval.py and the lit tests, and as CSVs (--csv-dir) for the tool's
command line on small spaces.
"""

import argparse
import itertools
import os
import random
import re
from fractions import Fraction

WORK = 100000
QVALS = [1, 2, 4, 8, 16, 32, 64]
UVALS = [1, 2, 3, 4, 6, 8]


class Design:
    def __init__(self, seed, nparams, family="mono", target=None):
        rnd = random.Random(seed)
        self.family, self.seed = family, seed
        self.structs = []
        for i in range(nparams):
            t = rnd.choice(["queue", "queue", "pool", "pool", "accel"])
            if t == "queue":
                k = rnd.randint(4, len(QVALS))
                vals = QVALS[:k]
                need = rnd.choice([1, rnd.randint(1, 8), rnd.randint(1, 80)])
                self.structs.append(dict(t=t, name=f"q{i}", vals=vals, need=need, c=rnd.randint(1, 4),
                                         w=rnd.randint(1, 4)))
            elif t == "pool":
                k = rnd.randint(3, len(UVALS))
                vals = UVALS[:k]
                demand = 0 if rnd.random() < 0.25 else rnd.randint(1, 8)
                self.structs.append(dict(t=t, name=f"u{i}", vals=vals, demand=demand, c=rnd.randint(1, 4),
                                         w=rnd.randint(10, 40)))
            else:
                g = 0 if rnd.random() < 0.4 else rnd.randint(1, 3)
                self.structs.append(dict(t=t, name=f"a{i}", vals=[0, 1], g=g, w=40))
        pools = [k for k, s in enumerate(self.structs) if s["t"] == "pool"]
        for s in self.structs:
            s["link"] = None
            if family != "mono" and s["t"] == "queue" and pools and rnd.random() < 0.6:
                s["link"] = rnd.choice(pools)
        self.dip = None
        if family == "rugged":
            cand = [k for k, s in enumerate(self.structs) if len(s["vals"]) >= 4]
            if cand:
                k = rnd.choice(cand)
                self.dip = (k, rnd.randint(1, len(self.structs[k]["vals"]) - 2))
        self.n = 1
        for s in self.structs:
            self.n *= len(s["vals"])

    # -- the counters at one configuration (value positions)
    def counters(self, idx):
        ev, cyc = {}, WORK
        for k, (s, p) in enumerate(zip(self.structs, idx)):
            v = s["vals"][p]
            if s["t"] == "pool":
                d = s["demand"]
                ev[f"top/{s['name']}:busy"] = WORK * d // 8
                st = WORK * max(0, d - v) * s["c"] // d if d else 0
                ev[f"top/{s['name']}:stall"] = st
                cyc += st
            elif s["t"] == "accel":
                save = WORK * s["g"] // 10 if v else 0
                ev[f"top/{s['name']}:busy"] = save
                cyc -= save
        for k, (s, p) in enumerate(zip(self.structs, idx)):
            if s["t"] != "queue":
                continue
            need = s["need"]
            if s["link"] is not None:
                u = self.structs[s["link"]]
                need = need * (1 + min(u["vals"][idx[s["link"]]], u["demand"])) // 2 if u["demand"] else need
                need = max(need, 1)
            st = WORK * max(0, need - s["vals"][p]) * s["c"] // need
            ev[f"top/{s['name']}:full"] = st
            cyc += st
        if self.dip is not None and idx[self.dip[0]] == self.dip[1]:
            cyc -= WORK // 20
        ev["top:cycles"] = cyc
        return ev, cyc

    def metric(self, idx, rx):
        ev, cyc = self.counters(idx)
        tot, any_ = Fraction(0), False
        for e, v in ev.items():
            if rx.search(e):
                any_ = True
                tot += Fraction(v) if e == "top:cycles" else Fraction(v, cyc)
        return tot if any_ else None

    def size(self, idx):
        return sum(s["vals"][p] * s["w"] for s, p in zip(self.structs, idx))

    def objective(self, idx):
        return self.counters(idx)[1]

    def toml(self, policy="corners"):
        out = []
        for s in self.structs:
            out.append(f'[[parameter]]\nname = "{s["name"]}"\nvalues = [{", ".join(map(str, s["vals"]))}]\n')
        out.append('[objective]\nevents = "^top:cycles$"\nsense = "min"\n')
        out.append("[size]\nexpr = \"" + " + ".join(f"{s['name']} * {s['w']}" for s in self.structs) + "\"\n")
        out.append(f'[probe]\npolicy = "{policy}"\n')
        for s in self.structs:
            n = s["name"]
            if s["t"] == "queue":
                out.append(f'[[rule]]\nname = "{n} full"\nkind = "unused"\nevents = "^top/{n}:full$"\nparameter = "{n}"\n')
            elif s["t"] == "pool":
                out.append(f'[[rule]]\nname = "{n} stall"\nkind = "unused"\nevents = "^top/{n}:stall$"\nparameter = "{n}"\n')
                out.append(f'[[rule]]\nname = "{n} busy"\nkind = "idle"\nevents = "^top/{n}:busy$"\nparameter = "{n}"\n')
            else:
                out.append(f'[[rule]]\nname = "{n} busy"\nkind = "idle"\nevents = "^top/{n}:busy$"\nparameter = "{n}"\n')
        out.append('[[rule]]\nname = "flat"\nkind = "saturate"\nparameter = "*"\n')
        return "".join(out)

    def indices(self):
        return itertools.product(*[range(len(s["vals"])) for s in self.structs])

    def name(self, idx):
        return ";".join(f"{s['name']}={s['vals'][p]}" for s, p in zip(self.structs, idx))

    def write_csvs(self, d):
        """One decoded profile CSV per configuration (foldsim_profile_table.py's columns)."""
        os.makedirs(d, exist_ok=True)
        for idx in self.indices():
            ev, cyc = self.counters(idx)
            c = self.name(idx)
            with open(os.path.join(d, re.sub(r"[;=]", "_", c) + ".csv"), "w") as f:
                f.write("config,target_cycle,class,copy,instance,path,label,kind,value\n")
                for e, v in ev.items():
                    path, label = e.split(":")
                    kind = "max" if label == "cycles" else "acc"
                    f.write(f"{c},{cyc},X,0,{path},,{label},{kind},{v}\n")


def find(seed0, target_lo, target_hi, family, nmin=4, nmax=12):
    """The first design from seed0 on whose space size is in [target_lo, target_hi]."""
    s = seed0
    while True:
        rnd = random.Random(s * 7919 + 13)
        d = Design(s, rnd.randint(nmin, nmax), family)
        if target_lo <= d.n <= target_hi:
            return d
        s += 1000003


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--seed", type=int, default=1)
    ap.add_argument("--params", type=int, default=3)
    ap.add_argument("--family", default="mono")
    ap.add_argument("--toml")
    ap.add_argument("--policy", default="corners")
    ap.add_argument("--csv-dir")
    a = ap.parse_args()
    d = Design(a.seed, a.params, a.family)
    if a.toml:
        open(a.toml, "w").write(d.toml(a.policy))
    if a.csv_dir:
        d.write_csvs(a.csv_dir)
    print(f"design seed {a.seed}: {d.n} configurations")
