#!/usr/bin/env python3
"""ref_paths.py <ref.svh> <target.sv> <top> -o <ref_dump.svh>: foldsim_profile.py refgen's observer paths
(target.<instance path, its levels joined by '_'>.foldsim_obs_*; the top's own model at target.foldsim_obs_*) as the
models netlist exported by firtool has them (target.<a>.<b>...: every level an instance, a level's own model the
instance `logic_0`). Each refgen path is matched to the one netlist path with the same names once '.' and '_' are
dropped (`logic` and `logic_0` alike); none or two is an error, never a guess."""
import argparse
import re
import sys

ap = argparse.ArgumentParser()
ap.add_argument('ref')
ap.add_argument('target')
ap.add_argument('top')
ap.add_argument('-o', required=True)
a = ap.parse_args()

children = {}
mod = None
for line in open(a.target):
    m = re.match(r'module (\w+)\s*\(', line)
    if m:
        mod = m.group(1)
        children[mod] = []
        continue
    m = re.match(r'  (\w+) (\w+) \(', line)
    if m and mod and m.group(1) not in ('wire', 'reg', 'logic', 'assign', 'always', 'initial', 'input', 'output'):
        children[mod].append((m.group(2), m.group(1)))

paths = ['']
work = [('', a.top)]
while work:
    p, m = work.pop()
    for inst, sub in children.get(m, []):
        q = f'{p}.{inst}' if p else inst
        paths.append(q)
        work.append((q, sub))

key = lambda s: re.sub(r'logic_0', 'logic', s).replace('.', '').replace('_', '')
by_key = {}
for p in paths:
    by_key.setdefault(key(p), []).append(p)


def mapped(m):
    inst, var = m.group(1), m.group(2)
    if inst is None:
        cands = by_key.get(key('logic_0'), [])  # (the top's own model)
    else:
        cands = by_key.get(key(inst), []) or by_key.get(key(inst + '_logic'), [])
    if len(cands) != 1:
        sys.exit(f'ref_paths.py: target.{inst + "." if inst else ""}{var}: {len(cands)} netlist paths {cands[:3]}')
    return f'target.{cands[0]}.{var}'


text = re.sub(r'target\.(?:([\w.]+?)\.)?(foldsim_obs_\w+)', mapped, open(a.ref).read())
open(a.o, 'w').write(text)
