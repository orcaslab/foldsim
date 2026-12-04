#!/usr/bin/env python3
"""Random configuration spaces with stall profiles and known truth (tests of foldsim_profile_search.py).

1 to 3 parameters of 2 to 4 values (names or numbers, listed in a random order: the space's order is the list's);
1 to 2 stall classes per parameter, each relieved by moving its parameter in a random direction; one decoded profile
CSV per configuration (a run of 1000 target cycles; a class's events on 1 to 3 instances, acc). The objective is the
sum of every stall rate, min.
  --mode separable: each class's stall falls strictly with every step in its direction and depends on nothing
     else, so the best configuration is every parameter at its relieving end, and from any start the policy moves
     one parameter one step toward it per configuration: it reaches the best after (index distance + 1).
  --mode rugged: stalls are random. Only the exhaustive and random-order truths hold.
Writes OUTDIR/space.toml, OUTDIR/c<k>.csv and OUTDIR/truth.txt: "best <names>", "exhaustive <position>",
"random <n> <k>", "first <start> <next>" (the policy's
first proposal from each start, from the stall counts), and in separable mode "visits <start> <count>" for every start.
  search_gen.py OUTDIR --seed S --mode separable|rugged
"""
import argparse, csv, itertools, os, random

ap = argparse.ArgumentParser()
ap.add_argument("outdir"); ap.add_argument("--seed", type=int, required=True)
ap.add_argument("--mode", choices=["separable", "rugged"], required=True)
a = ap.parse_args()
rng = random.Random(a.seed)
names = [f"p{i}" for i in range(rng.randint(1, 3))]
values = {}
for p in names:
    vs = rng.sample(range(1, 100), rng.randint(2, 4))
    values[p] = [str(v) for v in vs] if rng.random() < 0.7 else [f"v{v}" for v in vs]
classes = []
for p in names:
    pdir = rng.choice(["up", "down"])        # separable: a parameter's classes agree on its direction
    for c in range(rng.randint(1, 2)):
        d = pdir if a.mode == "separable" else rng.choice(["up", "down"])
        classes.append((f"{p}c{c}", p, d, rng.randint(1, 3)))
T = 1000
points = list(itertools.product(*[range(len(values[p])) for p in names]))


def relief(cls, pt):
    """How far the class's parameter is toward its relieving end (0 = the far end)."""
    name, p, d, _ = cls
    i = pt[names.index(p)]
    return i if d == "up" else len(values[p]) - 1 - i


stall = {}
for cls in classes:
    n = len(values[cls[1]])
    drops = sorted(rng.sample(range(1, 300), n - 1), reverse=True)
    for pt in points:
        if a.mode == "separable":
            r = relief(cls, pt)
            stall[(cls[0], pt)] = 50 + sum(drops[r:])        # strictly falls with each step toward the end
        else:
            stall[(cls[0], pt)] = rng.randint(0, 800)
os.makedirs(a.outdir, exist_ok=True)
order = rng.sample(names, len(names))


def cname(pt):
    return ";".join(f"{p}={values[p][pt[names.index(p)]]}" for p in order)


for k, pt in enumerate(points):
    rows = []
    for name, p, d, ninst in classes:
        # the class's stall count split over its instances
        total = stall[(name, pt)]
        cuts = sorted(rng.randint(0, total) for _ in range(ninst - 1))
        parts = [b - a_ for a_, b in zip([0] + cuts, cuts + [total])]
        for i, n in enumerate(parts):
            rows.append([cname(pt), T, "U", 0, f"top/u_{name}[{i}]", "", f"stall_{name}", "acc", n])
            rows.append([cname(pt), T, "U", 0, f"top/u_{name}[{i}]", "", "busy", "acc", rng.randint(0, T)])
    rows.append([cname(pt), T, "Top", 0, "logic", "", "cycles", "acc", T])
    with open(os.path.join(a.outdir, f"c{k}.csv"), "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["config", "target_cycle", "class", "copy", "instance", "path", "label", "kind", "value"])
        w.writerows(rows)
with open(os.path.join(a.outdir, "space.toml"), "w") as f:
    for p in names:
        vals = ", ".join(v if v.isdigit() else f'"{v}"' for v in values[p])
        f.write(f'[[parameter]]\nname = "{p}"\nvalues = [{vals}]\n')
    f.write('[objective]\nevents = ":stall_"\nsense = "min"\n')
    filed = rng.sample(classes, len(classes))
    for name, p, d, _ in filed:
        f.write(f'[[map]]\nname = "{name}"\nevents = ":stall_{name}$"\nparameter = "{p}"\ndirection = "{d}"\n')
obj = {pt: sum(stall[(c[0], pt)] for c in classes) for pt in points}
top = min(obj.values())
best = [pt for pt in points if obj[pt] == top]
with open(os.path.join(a.outdir, "truth.txt"), "w") as f:
    f.write(f"best {','.join(cname(b) for b in best)}\n")
    f.write(f"exhaustive {points.index(best[0]) + 1}\n")
    f.write(f"random {len(points)} {len(best)}\n")
    # The first proposal from each start (only the start run): the class with the most stall (shares have one
    # denominator), ties by the order in the file (no sensitivity yet), whose step stays in the space.
    for pt in points:
        for _, i, (name, p, d, _n) in sorted((-stall[(c[0], pt)], i, c) for i, c in enumerate(filed)):
            j = pt[names.index(p)] + (1 if d == "up" else -1)
            if 0 <= j < len(values[p]):
                q = list(pt); q[names.index(p)] = j
                f.write(f"first {cname(pt)} {cname(tuple(q))}\n")
                break
        else:
            f.write(f"first {cname(pt)} none\n")
    if a.mode == "separable":
        b = best[0]
        for pt in points:
            f.write(f"visits {cname(pt)} {sum(abs(x - y) for x, y in zip(pt, b)) + 1}\n")
