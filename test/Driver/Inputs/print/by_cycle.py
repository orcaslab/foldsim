#!/usr/bin/env python3
"""FOLDSIM_PROFILE C9 (c) test helper: printed text by target cycle, each cycle's lines sorted (the order of the
prints of two instances in one cycle is the simulator's own), as `<cycle>\\t<line>`.
    by_cycle.py vl FILE     a simulator's output with marks `@@ t` before the lines of cycle t (tb_ref.sv +marks,
                            tb_prof_late.sv MARKS; `@@ end`: the rest is not the target's)
    by_cycle.py host CSV    foldsim_trace.py prints (no --text): its records' texts, by their target cycle
--fd keeps one stream's records of the CSV (- for $display / $write)."""
import ast
import sys
from collections import defaultdict

mode, path = sys.argv[1], sys.argv[2]
fd = sys.argv[sys.argv.index('--fd') + 1] if '--fd' in sys.argv else None
text = defaultdict(str)
if mode == 'vl':
    cycle = None
    for line in open(path):
        if line.startswith('@@ end'):
            cycle = None
        elif line.startswith('@@ '):
            cycle = int(line[3:])
        elif line.startswith('- ') or cycle is None:
            continue
        else:
            text[cycle] += line
else:
    for line in list(open(path))[1:]:
        cycle, inst, rest = line.split(',', 2)
        p, task, f, t = rest.split(',', 3)
        if fd is None or f == fd:
            text[int(cycle)] += ast.literal_eval(t.rstrip('\n'))
for cycle in sorted(text):
    for l in sorted(text[cycle].split('\n')):
        if l:
            print(f'{cycle}\t{l}')
