#!/usr/bin/env python3
"""rows_after.py <ref.csv> <sim.csv> <T0> [<Tmax>]: foldsim_profile.py decode --raw rows (cycle in field 2, the count
last) of the reference and the simulator compared as counts since target cycle T0: each row's count minus the same
source's count at T0 (rows of cycles T0 < T < Tmax). Prints SAME <rows> or the first difference and exits 1. Shows a
difference confined to the cycles up to T0 (e.g. the first reset edge from uninitialised state, where each side starts
from its own random values)."""
import sys
def rows(p):
    out = {}
    for line in open(p):
        f = line.rstrip('\n').split(',')
        out[(int(f[1]), tuple(f[2:-1]))] = int(f[-1])
    return out
r, s, t0 = rows(sys.argv[1]), rows(sys.argv[2]), int(sys.argv[3])
tmax = int(sys.argv[4]) if len(sys.argv) > 4 else 1 << 62
base_r = {k: v for (t, k), v in r.items() if t == t0}
base_s = {k: v for (t, k), v in s.items() if t == t0}
if set(base_r) != set(base_s) or not base_r:
    sys.exit(f'rows_after: the sources at T0 = {t0} differ or are none')
n = 0
for (t, k), v in sorted(r.items()):
    if t0 < t < tmax:
        if (t, k) not in s or v - base_r[k] != s[(t, k)] - base_s[k]:
            print(f'DIFFER at {t} {",".join(k)}: ref {v - base_r[k]}, sim {s.get((t, k), "none")} - {base_s[k]}')
            sys.exit(1)
        n += 1
extra = [x for x in s if t0 < x[0] < tmax and x not in r]
if extra:
    print(f'DIFFER: {len(extra)} rows the reference lacks, e.g. {extra[0]}'); sys.exit(1)
print(f'SAME {n} rows')
