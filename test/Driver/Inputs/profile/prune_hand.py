#!/usr/bin/env python3
"""A by-hand space for foldscout_dse_prune.py (dse-prune.test): one decoded profile CSV per configuration.

depth in 4, 8, 16   a queue that is never full (top/q:full 0 everywhere)
units in 1, 2, 4    a unit pool: busy 600, stall 400 / 100 / 0
acc in 0, 1         an accelerator the workload never uses (top/acc:busy 0)
cycles = 1000 + the pool's stall (a value, the objective). Runs of `cycles` target cycles.
--break: at units=2 only (a configuration no corner probe reaches) the accelerator is used: busy 50, 50 cycles
saved, so pruning acc=1 there is a wrong prune (dominated by acc=0 nowhere else).
"""
import itertools
import os
import sys

out = sys.argv[1]
brk = "--break" in sys.argv
os.makedirs(out, exist_ok=True)
for d, u, a in itertools.product([4, 8, 16], [1, 2, 4], [0, 1]):
    stall = {1: 400, 2: 100, 4: 0}[u]
    abusy = 50 if brk and u == 2 and a == 1 else 0
    cyc = 1000 + stall - abusy
    c = f"depth={d};units={u};acc={a}"
    with open(os.path.join(out, f"d{d}_u{u}_a{a}.csv"), "w") as f:
        f.write("config,target_cycle,class,copy,instance,path,label,kind,value\n")
        for path, label, kind, v in (("top/q", "full", "acc", 0), ("top/u", "busy", "acc", 600),
                                     ("top/u", "stall", "acc", stall), ("top/acc", "busy", "acc", abusy),
                                     ("top", "cycles", "max", cyc)):
            f.write(f"{c},{cyc},X,0,{path},,{label},{kind},{v}\n")
