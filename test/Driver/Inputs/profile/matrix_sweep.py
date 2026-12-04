#!/usr/bin/env python3
"""Sweep matrix_gen.py's random configuration grids; foldsim_profile_matrix.py must reproduce the truth exactly.

  matrix_sweep.py TOOLS_DIR WORKDIR [--seeds N]
Per case: --matrix, --diff (last configuration against the first) and --sensitivity equal the generator's tables
row for row (as sets: the tool's order is its own), and --heatmap draws. Exit status 1 if any case differs.
"""
import argparse, csv, glob, os, subprocess, sys

ap = argparse.ArgumentParser()
ap.add_argument("tools"); ap.add_argument("work"); ap.add_argument("--seeds", type=int, default=24)
a = ap.parse_args()
gen = os.path.join(os.path.dirname(os.path.abspath(__file__)), "matrix_gen.py")
tool = os.path.join(a.tools, "foldsim_profile_matrix.py")
bad = 0


def rows(path):
    return sorted(tuple(r) for r in list(csv.reader(open(path)))[1:])


for seed in range(a.seeds):
    d = os.path.join(a.work, f"s{seed}")
    base, against, _ = subprocess.run([sys.executable, gen, d, "--seed", str(seed)], check=True,
                                      capture_output=True, text=True).stdout.split()
    r = subprocess.run([sys.executable, tool, *sorted(glob.glob(os.path.join(d, "run*.csv"))),
                        "--matrix", os.path.join(d, "got.matrix.csv"), "--diff", os.path.join(d, "got.diff.csv"),
                        "--base", base, "--against", against, "--sensitivity", os.path.join(d, "got.sens.csv"),
                        "--heatmap", os.path.join(d, "got.svg")], capture_output=True, text=True)
    why = r.stderr.strip()[:300] if r.returncode else ""
    for what in ("" if why else "matrix diff sens").split():
        if rows(os.path.join(d, f"expect.{what}.csv")) != rows(os.path.join(d, f"got.{what}.csv")):
            why = f"{what} differs"
            break
    if not why and "</svg>" not in open(os.path.join(d, "got.svg")).read():
        why = "no heatmap"
    if why:
        bad += 1
        print("DIFFERS:", d, why)
print(f"matrix sweep: {a.seeds - bad} of {a.seeds} cases exact")
sys.exit(1 if bad else 0)
