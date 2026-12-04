#!/usr/bin/env python3
"""shell-snapshot-unknown.test: a snapshot with values changed, against the RTL with what is not defined left out.

    snap_corrupt.py --tools <dir> --work <replay's work dir> --run <run.txt> [--set NAME=HEX]... [--not-defined]

The replay's snapshot at the first F (snap_<F>.txt, F the run file's third number), each element NAME (as the state
file names it, an R line) set to HEX, compared (foldsim_snapshot.py compare) with the design's own state at F
(ref_<F>.txt), with --not-defined the replay's not_defined_<F>.txt left out. Its output and exit status are
compare's."""
import argparse
import os
import subprocess
import sys

ap = argparse.ArgumentParser()
ap.add_argument('--tools', required=True)
ap.add_argument('--work', required=True)
ap.add_argument('--run', required=True)
ap.add_argument('--set', action='append', default=[])
ap.add_argument('--not-defined', action='store_true')
a = ap.parse_args()
f = int(open(a.run).read().split()[2])
sets = dict(s.split('=', 1) for s in a.set)
src, out = os.path.join(a.work, f'snap_{f}.txt'), os.path.join(a.work, f'corrupt_{f}.txt')
done = set()
with open(out, 'w') as fo:
    for line in open(src):
        x = line.split()
        if x and x[0] == 'R' and x[1] in sets:
            line = f'R {x[1]} {sets[x[1]]}\n'
            done.add(x[1])
        fo.write(line)
if done != set(sets):
    sys.exit(f'snap_corrupt: no register {", ".join(sorted(set(sets) - done))} in {src}')
cmd = [sys.executable, os.path.join(a.tools, 'foldsim_snapshot.py'), 'compare', out, os.path.join(a.work, f'ref_{f}.txt')]
if a.not_defined:
    cmd += ['--not-defined', os.path.join(a.work, f'not_defined_{f}.txt')]
sys.exit(subprocess.run(cmd).returncode)
