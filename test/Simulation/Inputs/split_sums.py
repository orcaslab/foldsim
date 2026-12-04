"""--split-counters: at every sample of an instance, the children's counters of a split counter add up to the
counter modulo 2^its width. Usage: split_sums.py SIM_CSV INSTANCE COUNTER CHILD,CHILD,... MODULUS
(the rows of foldsim_profile.py decode --raw: config,t,class,copy,instance,path,label,kind,value)."""
import sys
from collections import defaultdict

path, inst, counter, children, mod = sys.argv[1], sys.argv[2], sys.argv[3], sys.argv[4].split(','), int(sys.argv[5])
at = defaultdict(dict)
for line in open(path):
    f = line.rstrip('\n').split(',')
    if f[4] == inst:
        at[f[1]][f[6]] = int(f[8])
n = 0
for t, v in sorted(at.items(), key=lambda kv: int(kv[0])):
    if counter not in v or any(c not in v for c in children):
        continue
    if sum(v[c] for c in children) % mod != v[counter] % mod:
        sys.exit(f'at {t}: {counter} = {v[counter]}, its children ' + ' + '.join(f'{c} {v[c]}' for c in children))
    n += 1
if not n:
    sys.exit(f'no sample of {counter} and its children in {inst}')
print(f'{counter} = {" + ".join(children)} (mod {mod}) at {n} samples')
