#!/usr/bin/env python3
"""FOLDSIM_PROFILE C9 test helper: Verilator's assertion report of an RTL bench (verilator --assert,
+verilator+error+limit) in the form `foldsim_profile.py asserts` prints the simulator's, for its rows:
    instance,path,label,kind,failures,first[,cycles]
--like names the simulator's report: each of its rows (instance, label, kind, and the cycles its sample
covers, if the column is there) gets Verilator's failures and first failing cycle of those cycles; a
failure Verilator reports of an instance and label the report does not have is a row of its own (so
that the comparison fails). A failure at time `[n]` is target cycle n // 2 (the benches set inputs at
2t, the posedge at 2t + 1); one a cycle (an always_comb assert is evaluated as often as its inputs
settle). The label is the scope's last component when it is a label the report has, else l<line>; the
scope before it is the report's instance (the target's top: --top-instance) and path."""
import argparse
import re

ap = argparse.ArgumentParser()
ap.add_argument('log')
ap.add_argument('--like', required=True, metavar='CSV')
ap.add_argument('--top-instance', default='logic')
a = ap.parse_args()
rows = [l.rstrip('\n').split(',') for l in open(a.like)]
head, rows = rows[0], rows[1:]
with_cycles = 'cycles' in head
labels = {r[2] for r in rows}
cycles = {}
for line in open(a.log):
    m = re.match(r'\[(\d+)\] %Error: \S+:(\d+): Assertion failed in tb\.target(\S*?): ', line)
    if not m:
        continue
    time, src, full = int(m[1]), m[2], m[3].lstrip('.')
    scope, _, last = full.rpartition('.')
    if last not in labels:
        scope, last = full, f'l{src}'
    cycles.setdefault((re.sub(r'\[(\d+)\]', r'_\1', scope), last), set()).add(time // 2)
print(','.join(head))
seen = set()
for r in rows:
    # (The report's instance, and the path in it (a monitor's instance): Verilator's scope.)
    inst, label = r[0], r[2]
    scope = '.'.join(x for x in ['' if inst == a.top_instance else inst] + r[1].split('/') if x)
    seen.add((scope, label))
    c = cycles.get((scope, label), set())
    if with_cycles:
        c = {t for t in c if t < int(r[6])}
    print(','.join([inst, r[1], label, r[3], str(len(c)), str(min(c)) if c else '-'] + r[6:7]))
for (inst, label), c in sorted(cycles.items()):
    if (inst, label) not in seen:
        print(f'{inst},,{label},?,{len(c)},{min(c)}' + (',?' if with_cycles else ''))
