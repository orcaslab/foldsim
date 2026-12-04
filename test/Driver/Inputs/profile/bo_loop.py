#!/usr/bin/env python3
"""The user's loop around foldscout_dse_bo.py (dse-bo.test), with a stub evaluator: the by-hand space's profiles
(prune_hand.py) stand for the runs on the card. Each step asks `suggest` for one configuration given the profiles
"run" so far and "runs" it (takes its profile); after --steps it prints `front`.

  bo_loop.py TOOLS SPACE PROFILE_DIR --method M --steps N [--seed S] [--initial K] [--within KEPT.toml]
"""
import argparse
import os
import subprocess
import sys

ap = argparse.ArgumentParser()
ap.add_argument("tools")
ap.add_argument("space")
ap.add_argument("profiles")
ap.add_argument("--method", required=True)
ap.add_argument("--steps", type=int, required=True)
ap.add_argument("--seed", default="1")
ap.add_argument("--initial", default="4")
ap.add_argument("--within")
a = ap.parse_args()
tool = [sys.executable, os.path.join(a.tools, "foldscout_dse_bo.py")]


def csv_of(name):
    kv = dict(f.split("=") for f in name.split(";"))
    return os.path.join(a.profiles, f"d{kv['depth']}_u{kv['units']}_a{kv['acc']}.csv")


ran = []
for _ in range(a.steps):
    cmd = tool + ["suggest", *ran, "--space", a.space, "--method", a.method, "--seed", a.seed, "--initial", a.initial]
    if a.within:
        cmd += ["--within", a.within]
    out = subprocess.run(cmd, check=True, capture_output=True, text=True).stdout.splitlines()
    nxt = [ln.strip() for ln in out if ln.startswith("  ")]
    if not nxt:
        break
    ran.append(csv_of(nxt[0]))
print(f"loop {a.method}: {len(ran)} runs: " + " ".join(os.path.basename(r)[:-4] for r in ran))
print(subprocess.run(tool + ["front", *ran, "--space", a.space], check=True, capture_output=True, text=True).stdout,
      end="")
