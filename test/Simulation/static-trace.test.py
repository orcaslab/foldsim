# static-trace.test: every record of a lossy decode is one of the reference's (cycle modulo 2^Wt where `~T`).
import sys
from collections import Counter

ref_path, sim_path, bits = sys.argv[1], sys.argv[2], int(sys.argv[3])
exact, modulo = Counter(), Counter()
for line in open(ref_path):
    cycle, rest = line.strip().split(',', 1)
    exact[(int(cycle), rest)] += 1
    modulo[(int(cycle) % (1 << bits), rest)] += 1
n = mod = 0
for line in open(sim_path):
    if line.startswith('target_cycle'):
        continue
    cycle, rest = line.strip().split(',', 1)
    if cycle.startswith('~'):
        mod += 1
        found = modulo[(int(cycle[1:]), rest)] > 0
    else:
        found = exact[(int(cycle), rest)] > 0
    if not found:
        sys.exit(f'NOT IN THE REFERENCE: {line.strip()}')
    n += 1
print(f'SUBSET {n} records, {mod} dated modulo')
