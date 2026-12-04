#!/usr/bin/env python3
"""Sweep profile_gen.py's random profiles and require foldsim_profile_table.py to reproduce the truth exactly.

  profile_sweep.py TOOLS_DIR WORKDIR [--seeds N]
Per case: the --intervals output equals the simulated counts per interval, the --summary output holds every
event's last value, and the heatmap tool draws both views. Exit status 1 if any case differs.
"""
import argparse, csv, itertools, os, subprocess, sys

ap = argparse.ArgumentParser()
ap.add_argument("tools"); ap.add_argument("work"); ap.add_argument("--seeds", type=int, default=4)
a = ap.parse_args()
gen = os.path.join(os.path.dirname(os.path.abspath(__file__)), "profile_gen.py")
table = os.path.join(a.tools, "foldsim_profile_table.py")
heat = os.path.join(a.tools, "foldsim_profile_heatmap.py")
bad = n = 0
for configs, seed in itertools.product((0, 1, 3, 5), range(a.seeds)):
    n += 1
    d = os.path.join(a.work, f"c{configs}-s{seed}")
    subprocess.run([sys.executable, gen, d, "--seed", str(seed * 10 + configs), "--configs", str(configs),
                    "--samples", str(1 + seed % 7)], check=True)
    r = subprocess.run([sys.executable, table, os.path.join(d, "profile.csv"), "--intervals",
                        os.path.join(d, "got.intervals.csv"), "--summary", os.path.join(d, "got.summary.csv"),
                        "--wide", os.path.join(d, "got.wide.csv"), "--long", os.path.join(d, "got.long.csv")],
                       capture_output=True, text=True)
    ok = r.returncode == 0
    if ok:
        ok = open(os.path.join(d, "expect.intervals.csv")).read() == open(os.path.join(d, "got.intervals.csv")).read()
    if ok:
        got = sorted([row[0], row[1], row[4], row[5], row[6]] for row in list(csv.reader(open(os.path.join(d, "got.summary.csv"))))[1:])
        exp = sorted(list(csv.reader(open(os.path.join(d, "expect.last.csv"))))[1:])
        ok = got == exp
    if ok:
        cfg = [] if configs == 0 else ["--config", "n=1"]
        for view in (["--event", "ev0"], ["--event", "occ[1]"], ["--event", "peak"], ["--at", "last"]):
            h = subprocess.run([sys.executable, heat, os.path.join(d, "profile.csv"), "-o",
                                os.path.join(d, "h.svg")] + view + cfg, capture_output=True, text=True)
            ok = ok and h.returncode == 0 and "</svg>" in open(os.path.join(d, "h.svg")).read()
    if ok:
        # The histogram's bins partition every target cycle: as categories they must account for all of them,
        # over the whole run and over the interval between the last two samples.
        cats = os.path.join(d, "bins.toml")
        open(cats, "w").write("".join(f'[[category]]\nname = "bin{b}"\nevents = ["occ[{b}]"]\n' for b in range(3)))
        cycles = sorted({int(row[1]) for row in list(csv.reader(open(os.path.join(d, "profile.csv"))))[1:]})
        spans = [[]] + ([["--from", str(cycles[-2]), "--to", str(cycles[-1])]] if len(cycles) > 1 else [])
        for span in spans:
            t = subprocess.run([sys.executable, os.path.join(a.tools, "foldsim_profile_topdown.py"),
                                os.path.join(d, "profile.csv"), "--categories", cats, "--csv",
                                os.path.join(d, "td.csv")] + span, capture_output=True, text=True)
            rows = list(csv.reader(open(os.path.join(d, "td.csv"))))[1:] if t.returncode == 0 else []
            un = [r for r in rows if r[3] == "unattributed"]
            ok = ok and t.returncode == 0 and un and all(r[4] == "0" for r in un)
    if not ok:
        bad += 1
        print("DIFFERS:", d, r.stderr.strip()[:300])
print(f"profile sweep: {n - bad} of {n} cases exact")
sys.exit(1 if bad else 0)
