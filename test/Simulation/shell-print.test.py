# shell-print.test: the host's prints (foldsim_trace.py prints CSV: target_cycle,instance,path,task,fd,text) against
# the RTL's (tb_prof_kern.sv PRINT: `@@ t` before the prints of the edge ending cycle t; each line starts with its %m)
# over the cycles en+1 .. c1-2 of the shell host's run (tracing was set in cycle en and the target stopped in c1, both
# maybe partial; a print of cycle c1-1 is in c1): per cycle and instance the same lines, in order.
import ast
import sys
from collections import defaultdict

ref_path, csv_path, run_path = sys.argv[1:4]
run = open(run_path).read().split()
en, c1 = int(run[4]), int(run[1])
first, last = (en + 1 if en >= 0 else 0), c1 - 1
ref, cycle = defaultdict(list), None
for line in open(ref_path):
    line = line.rstrip('\n')
    if line.startswith('@@ '):
        cycle = None if line == '@@ end' else int(line[3:])
    elif cycle is not None and first <= cycle < last and ': ' in line:
        ref[(cycle, line.split(': ', 1)[0])].append(line)
sim = defaultdict(list)
for line in list(open(csv_path))[1:]:
    c, inst, rest = line.split(',', 2)
    text = ast.literal_eval(rest.split(',', 3)[3].rstrip('\n'))
    if first <= int(c) < last:
        for l in text.rstrip('\n').split('\n'):
            sim[(int(c), l.split(': ', 1)[0])].append(l)
n = 0
for key in sorted(set(ref) | set(sim)):
    if ref.get(key) != sim.get(key):
        sys.exit(f'DIFFER at cycle {key[0]}, {key[1]}:\n  RTL: {ref.get(key)}\n  sim: {sim.get(key)}')
    n += len(ref[key])
print(f'PRINTS SAME {n} lines, cycles {first} to {last - 1}')
