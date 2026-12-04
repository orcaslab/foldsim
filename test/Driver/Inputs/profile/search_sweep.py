#!/usr/bin/env python3
"""Sweep search_gen.py's spaces through foldsim_profile_search.py.

  search_sweep.py TOOLS_DIR WORKDIR [--seeds N]
Per case: the policy's first proposal from every start
(computed by the generator from the stall counts), the best configuration, the exhaustive position and the random-order expectation equal the truth; in
separable spaces the policy reaches the best from EVERY start after exactly (distance + 1) configurations; in every
space, for one start, propose mode on the profiles of the first i configurations of the replayed path proposes the
(i+1)-th (the policy sees only what it has run), and the last proposal is "none" when the replay stopped short.
"""
import argparse, csv, glob, os, re, subprocess, sys
from fractions import Fraction

ap = argparse.ArgumentParser()
ap.add_argument("tools"); ap.add_argument("work"); ap.add_argument("--seeds", type=int, default=12)
a = ap.parse_args()
gen = os.path.join(os.path.dirname(os.path.abspath(__file__)), "search_gen.py")
tool = os.path.join(a.tools, "foldsim_profile_search.py")
bad = n = 0
for seed in range(a.seeds):
    for mode in ("separable", "rugged"):
        n += 1
        d = os.path.join(a.work, f"{mode}-{seed}")
        subprocess.run([sys.executable, gen, d, "--seed", str(seed), "--mode", mode], check=True)
        truth = [l.split() for l in open(os.path.join(d, "truth.txt"))]
        files = sorted(glob.glob(os.path.join(d, "c*.csv")))
        r = subprocess.run([sys.executable, tool, *files, "--space", os.path.join(d, "space.toml"), "--replay",
                            "--all-starts", "--csv", os.path.join(d, "replay.csv")], capture_output=True, text=True)
        why = r.stderr.strip()[:300] if r.returncode else ""
        if not why:
            t = {l[0]: l[1:] for l in truth if l[0] != "visits"}
            m = re.search(r"best (\S+(?:, \S+)*) \(objective", r.stdout)
            if not m or m.group(1).replace(", ", ",") != t["best"][0]:
                why = f"best: {m and m.group(1)} vs {t['best'][0]}"
            elif f"the best at position {t['exhaustive'][0]} of" not in r.stdout:
                why = "exhaustive position"
            elif f"({Fraction(int(t['random'][0]) + 1, int(t['random'][1]) + 1)})" not in r.stdout:
                why = "random expectation"
        rows = {row["start"]: row for row in csv.DictReader(open(os.path.join(d, "replay.csv")))} if not why else {}
        if not why and mode == "separable":
            for l in truth:
                if l[0] == "visits" and (rows[l[1]]["reached"] != "yes" or rows[l[1]]["visits"] != l[2]):
                    why = f"from {l[1]}: {rows[l[1]]['reached']} after {rows[l[1]]['visits']}, truth {l[2]}"
                    break
        if not why:
            bestset = set(t["best"][0].split(","))
            for l in truth:
                if l[0] == "first" and l[1] not in bestset:
                    path = rows[l[1]]["path"].split(" > ")
                    got = path[1] if len(path) > 1 else "none"
                    if got != l[2]:
                        why = f"first proposal from {l[1]}: {got}, truth {l[2]}"
                        break
        if not why:
            start = sorted(rows)[seed % len(rows)]
            path = rows[start]["path"].split(" > ")
            byname = {}
            for f in files:
                byname[open(f).readlines()[1].split(",")[0]] = f
            for i in range(1, len(path) + 1):
                p = subprocess.run([sys.executable, tool, *[byname[c] for c in path[:i]], "--space",
                                    os.path.join(d, "space.toml")], capture_output=True, text=True)
                want = path[i] if i < len(path) else ("none" if rows[start]["reached"] == "no" else None)
                got = p.stdout.split("\n")[0].removeprefix("next: ")
                if p.returncode or (want is not None and got != want):
                    why = f"propose after {path[:i]}: {got or p.stderr.strip()}, replay went {want}"
                    break
        if why:
            bad += 1
            print("DIFFERS:", d, why)
print(f"search sweep: {n - bad} of {n} cases exact")
sys.exit(1 if bad else 0)
