#!/usr/bin/env python3
"""FOLDSCOUT_PR: a reconfigurable class's two forms side by side, by
Beacon's pre-synthesis estimate (a dev aid, not part of a user's build).

  reconfig_compare.py --built <out of foldsim --reconfigurable> [--plain V=<dir>,...]
                      [--target versal] [--json <file>]

RESIDENT is the union's simulator (<built>/foldsim_sim.mlir: every backend's
copy on the FPGA, a switch of backend a configuration change). PARTIAL is
the static part (that simulator without the class's copy) plus the largest
backend's region in each resource (<built>/regions/...: one backend on the
FPGA, a switch a partial image loaded). Both have the union's frame. Each --plain V=<dir> is
plain FoldSim built at backend V (its foldsim_sim.mlir and schedule.txt),
the matched build each form is compared with.
"""
import argparse
import json
import os
import re
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.realpath(__file__))


def price(mlir, top, target, work):
    opt = os.path.join(HERE, 'foldsim-opt')
    opt = opt if os.path.exists(opt) else 'foldsim-opt'
    table, rep = os.path.join(work, 'area.json'), os.path.join(work, 'area.txt')
    r = subprocess.run([opt, mlir, f'--pass-pipeline=builtin.module(beacon-map{{target={target} area}},'
                        f'beacon-estimate-area{{target={target} top={top} modules={table} report={rep}}})',
                        '-o', os.devnull], capture_output=True, text=True)
    if r.returncode:
        sys.exit(f'reconfig_compare: pricing {mlir} failed:\n{r.stderr[-2000:]}')
    return json.load(open(table))['modules']


def frame(d):
    m = re.search(r'^foldsim-fold-static: II = (\d+)', open(os.path.join(d, 'schedule.txt')).read(), re.M)
    return int(m.group(1)) if m else None


KEYS = ('lut', 'lutram', 'ff', 'bram', 'uram', 'dsp')


def pick(m):
    return {k: round(float(m.get(k, 0)), 1) for k in KEYS}


def add(x, y, sign=1):
    return {k: round(x[k] + sign * y[k], 1) for k in KEYS}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--built', required=True)
    ap.add_argument('--plain', default='')
    ap.add_argument('--target', default='versal')
    ap.add_argument('--json', default='')
    a = ap.parse_args()
    rc = json.load(open(os.path.join(a.built, 'reconfig.json')))
    copies = rc['copies']
    zero = {k: 0.0 for k in KEYS}
    with tempfile.TemporaryDirectory() as work:
        mods = price(os.path.join(a.built, 'foldsim_sim.mlir'), 'foldsim_sim', a.target, work)
        resident = pick(mods['foldsim_sim'])
        # Each copy module as many times as it is instantiated.
        union_copy = zero
        for c, inst in copies.items():
            union_copy = add(union_copy, {k: len(inst) * w for k, w in pick(mods[c]).items()})
        static = add(resident, union_copy, -1)
        regions = {}
        for r in rc['regions']:
            total = zero
            for sv in r['sv']:
                c = os.path.splitext(os.path.basename(sv))[0]
                got = pick(price(os.path.join(a.built, os.path.splitext(sv)[0] + '.mlir'), c, a.target, work)[c])
                total = add(total, {k: len(copies[c]) * w for k, w in got.items()})
            regions[r['value']] = total
        # (A region's room holds the largest backend in each resource.)
        largest = {k: max(x[k] for x in regions.values()) for k in KEYS}
        partial = add(static, largest)
        plain = {}
        for spec in filter(None, a.plain.split(',')):
            v, d = spec.split('=', 1)
            plain[int(v)] = dict(pick(price(os.path.join(d, 'foldsim_sim.mlir'), 'foldsim_sim', a.target,
                                            work)['foldsim_sim']), frame=frame(d))
    res = {'class': rc['class'], 'frame': frame(a.built), 'resident': resident, 'static': static,
           'union_copy': union_copy, 'regions': regions, 'partial': partial, 'plain': plain}
    fmt = lambda x: ' '.join(f'{k} {x[k]:g}' for k in KEYS if x[k])
    print(f'{rc["class"]} (copies {", ".join(f"{c} x{len(i)}" for c, i in copies.items())}), frame {res["frame"]} '
          '(both forms)')
    print(f'  resident: {fmt(resident)}  (the union copies: {fmt(union_copy)})')
    print(f'  partial:  {fmt(partial)}  (static {fmt(static)} + the room of the largest region in each resource)')
    for v, x in sorted(regions.items()):
        print(f'    region {rc["param"]}={v}: {fmt(x)}')
    for v, x in sorted(plain.items()):
        loaded = add(static, regions[v]) if v in regions else None
        print(f'  plain {rc["param"]}={v}: {fmt(x)}, frame {x["frame"]}; LUT over plain: resident '
              f'{resident["lut"] / x["lut"]:.3f}, partial (room) {partial["lut"] / x["lut"]:.3f}'
              + (f', static + this region {loaded["lut"] / x["lut"]:.3f}' if loaded else ''))
    if a.json:
        json.dump(res, open(a.json, 'w'), indent=1)


if __name__ == '__main__':
    main()
