#!/usr/bin/env python3
"""Check foldsim_profile_table.py's outputs on a real simulator run against the unfolded RTL's own observers.

  e2e_check.py REF_CSV SUMMARY_CSV INTERVALS_CSV WIDE_CSV
REF_CSV is the bench's ref.csv (the unfolded target's observers, columns as profile.csv, raw: valid as totals
while no counter wraps and no tick wraps in the run). Requires: every event's summary value = the RTL's value at
the last sample; its interval counts add up to it; every RTL path is present at every sample cycle (a consistent
cut). Prints one line and exits 1 on any difference.
"""
import csv, sys
from collections import defaultdict

ref, summ, ints, wide = sys.argv[1:5]
truth, cycles = {}, set()
COLS = ["config", "target_cycle", "class", "copy", "instance", "path", "label", "kind", "value"]
for r in csv.DictReader(open(ref), fieldnames=COLS):    # ref.csv has no header line
    rtl = f"{r['instance']}/{r['path']}" if r["path"] else r["instance"]
    key, t = f"{rtl}:{r['label']}", int(r["target_cycle"])
    cycles.add(t)
    if t >= truth.get(key, (-1, 0))[0]:
        truth[key] = (t, int(r["value"]))
bad = []
got = {r["event"]: (int(r["target_cycle"]), int(r["value"])) for r in csv.DictReader(open(summ))}
if set(got) != set(truth):
    bad.append(f"events differ: {sorted(set(got) ^ set(truth))}")
for k, v in truth.items():
    if got.get(k) != v:
        bad.append(f"{k}: summary {got.get(k)} vs RTL {v}")
sums = defaultdict(int)
for r in csv.DictReader(open(ints)):
    sums[r["event"]] += int(r["count"])
for k, n in sums.items():
    if n != truth[k][1]:
        bad.append(f"{k}: intervals add up to {n}, RTL total {truth[k][1]}")
at = defaultdict(set)
for r in csv.DictReader(open(wide)):
    at[r["rtl_path"]].add(int(r["target_cycle"]))
for p, cs in at.items():
    if cs != cycles:
        bad.append(f"{p}: sampled at {len(cs)} of the {len(cycles)} sample cycles")
print("e2e:", "MATCH" if not bad else "DIFFERS", f"{len(truth)} events, {len(cycles)} sample cycles, "
      f"{len(sums)} counting events, {len(at)} RTL paths")
for b in bad[:10]:
    print("  ", b)
sys.exit(1 if bad else 0)
