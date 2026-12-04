#!/usr/bin/env python3
"""Runs a simulator at the configurations of foldscout's run matrix.

usage: run_matrix.py --json <out>/foldscout.json --verilator VERILATOR --work DIR
                     [--pick all|ends|I,J,...] [--stall PERCENT] [--other]
                     [--ports-macro NAME] [--define NAME=VALUE ...] [--jobs J]
                     <bench.sv> <design.sv ...> <foldsim_sim.sv>

foldscout.json's `matrix` lists every configuration the simulator serves:
the parameters' values and the number each run-time input of the simulator
takes there. For each row picked (all; the first, the last and the middle
one; or the rows numbered) this builds the bench with the design elaborated
at the row's values (-D<PARAMETER>=<value>) and the simulator's inputs at
the row's numbers (mix_ports.vh, which the bench includes in the
simulator's port list; or, with --ports-macro, the macro NAME defined as
`,.<input>(<number>)...`, for a bench that ends its port list with it), runs
it plain and with stalled channels, and
prints the bench's line for each: MATCH <row> ... where the simulator gives
what the design elaborated there gives. Exits 1 unless every run matches.
With --other, the simulator's inputs are another row's (the next one whose
inputs differ): a run that still matches is printed as SAME (a check that
the bench tells configurations apart; no failure).
"""
import argparse
import concurrent.futures
import json
import os
import subprocess
import sys


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--json', required=True)
    ap.add_argument('--verilator', required=True)
    ap.add_argument('--work', required=True)
    ap.add_argument('--pick', default='all')
    ap.add_argument('--stall', type=int, default=40)
    ap.add_argument('--other', action='store_true')
    ap.add_argument('--ports-macro', default='')
    ap.add_argument('--define', action='append', default=[], help='a macro of every build, besides the row\'s')
    ap.add_argument('--jobs', type=int, default=1)
    ap.add_argument('--start', type=int, default=2, choices=(0, 1, 2),
                    help='what unset storage starts as (+verilator+rand+reset: 2 random, the default; 0 zeros, as '
                         'the FPGA starts its memories -- for a target whose state has first values and no reset)')
    ap.add_argument('sources', nargs='+')
    a = ap.parse_args()
    report = json.load(open(a.json))
    rows = report.get('matrix')
    if not rows:
        sys.exit(f'run_matrix: {a.json} has no run matrix')
    if a.pick == 'ends':
        picked = sorted({0, len(rows) // 2, len(rows) - 1})
    elif a.pick == 'all':
        picked = list(range(len(rows)))
    else:
        picked = [int(k) for k in a.pick.split(',')]
    env = {k: v for k, v in os.environ.items() if k != 'VERILATOR_ROOT'}

    def one(k):
        row = rows[k]
        name = ' '.join(f'{p}={v}' for p, v in row['values'].items())
        inputs = row['inputs']
        if a.other:
            inputs = next((rows[(k + j) % len(rows)]['inputs'] for j in range(1, len(rows))
                           if rows[(k + j) % len(rows)]['inputs'] != inputs), None)
            if inputs is None:
                return name, ['no other row']
        d = os.path.join(a.work, f'row{k}' + ('x' if a.other else ''))
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, 'mix_ports.vh'), 'w') as f:
            f.write(''.join(f'    .{port}({n}),\n' for port, n in inputs.items()))
        cmd = [a.verilator, '--binary', '--timing', '-Wno-fatal', '-Wno-lint', '--x-initial', 'unique',
               '--top-module', 'tb', *(f'-D{p}={v}' for p, v in row['values'].items()), f'+incdir+{d}',
               *(f'-D{x}' for x in a.define),
               *([f'-D{a.ports_macro}=' + ''.join(f',.{port}({n})' for port, n in inputs.items())]
                 if a.ports_macro else []),
               '-Mdir', os.path.join(d, 'obj'), *a.sources]
        r = subprocess.run(cmd, text=True, capture_output=True, env=env)
        if r.returncode:
            return name, ['verilator failed: ' + (r.stderr.strip().splitlines() or ['?'])[-1][:300]]
        out = []
        for seed, stall in ((1 + k, 0), (51 + k, a.stall)):
            r = subprocess.run([os.path.join(d, 'obj', 'Vtb'), f'+verilator+rand+reset+{a.start}', f'+verilator+seed+{seed}',
                                *([f'+stall={stall}'] if stall else [])], text=True, capture_output=True, env=env)
            line = next((l for l in r.stdout.splitlines() if l.split()[:1] and
                         l.split()[0] in ('MATCH', 'MISMATCH', 'TIMEOUT')), 'no result')
            out.append(('stalled: ' if stall else '') + line)
        return name, out

    with concurrent.futures.ThreadPoolExecutor(max(1, a.jobs)) as pool:
        results = list(pool.map(one, picked))
    bad = 0
    for k, (name, out) in zip(picked, results):
        ok = all(l.replace('stalled: ', '').startswith('MATCH') for l in out)
        if a.other:
            print(f'{"SAME" if ok else "OTHER"} row {k} ({name}) at another row\'s inputs: {"; ".join(out)}')
            continue
        bad += not ok
        print(f'{"MATCH" if ok else "DIFFERS"} row {k} ({name}): {"; ".join(out)}')
    if not a.other:
        print(f'{"ALL" if not bad else "NOT ALL"} {len(picked)} of {len(rows)} configurations match'
              + (f' ({bad} differ)' if bad else ''))
    sys.exit(1 if bad else 0)


if __name__ == '__main__':
    main()
