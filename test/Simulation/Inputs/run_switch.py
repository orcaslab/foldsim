#!/usr/bin/env python3
"""Every configuration of foldscout's run matrix in one run, switched.

usage: run_switch.py --json <out>/foldscout.json --verilator VERILATOR --work DIR
                     [--stall PERCENT] [--seed S] [--jobs J] [--pick all|I,J,...]
                     [--in-order] <design.sv> <foldsim_sim.sv>

For a design of clk, rst, x[7:0], y[7:0] (tb_enable_ref.sv, tb_switch.sv
beside this script): builds the RTL reference at each configuration picked
(-D<PARAMETER>=<value>) and writes its outputs on the stimulus of the row's
seed; builds the simulator's bench once, its run-time inputs those of the
matrix; runs every row picked in one run, in an order shuffled by --seed
(each row once, so each input changes between rows), plain and with
--stall percent of the host cycles stalled (--in-order: the rows in the
order picked, a row as often as it is named). Prints the bench's lines and
`ALL <n> segments match` or exits 1.
"""
import argparse, json, os, random, subprocess, sys
from concurrent.futures import ThreadPoolExecutor


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--json', required=True)
    ap.add_argument('--verilator', required=True)
    ap.add_argument('--work', required=True)
    ap.add_argument('--stall', type=int, default=40)
    ap.add_argument('--seed', type=int, default=1)
    ap.add_argument('--jobs', type=int, default=1)
    ap.add_argument('--pick', default='all')
    ap.add_argument('--in-order', action='store_true')
    ap.add_argument('design')
    ap.add_argument('sim')
    a = ap.parse_args()
    here = os.path.dirname(os.path.abspath(__file__))
    rows = json.load(open(a.json))['matrix']
    picked = list(range(len(rows))) if a.pick == 'all' else [int(x) for x in a.pick.split(',')]
    ports = sorted({p for r in rows for p in r['inputs']})
    os.makedirs(a.work, exist_ok=True)
    vl = [a.verilator, '--binary', '--timing', '-Wno-fatal', '-Wno-lint', '--x-initial', 'unique']

    def reference(i):
        r = rows[i]
        tag = '.'.join(f'{p}_{v}' for p, v in r['values'].items())
        obj = os.path.join(a.work, 'ref', tag)
        exe = os.path.join(obj, 'Vtb_enable_ref')
        os.makedirs(obj, exist_ok=True)
        if not os.path.exists(exe):
            b = subprocess.run(vl + ['--top-module', 'tb_enable_ref', *(f'-D{p}={v}' for p, v in r['values'].items()),
                                     '-Mdir', obj, os.path.join(here, 'tb_enable_ref.sv'), a.design],
                               capture_output=True, text=True)
            if b.returncode:
                sys.exit(f'run_switch: the reference at {tag} not built:\n{b.stdout[-2000:]}{b.stderr[-2000:]}')
        out = os.path.join(a.work, f'ref_{i}.txt')
        subprocess.run([exe, f'+seed={i}', f'+out={out}'], check=True, capture_output=True)
        return out

    with ThreadPoolExecutor(a.jobs) as pool:
        once = sorted(set(picked))
        refs = dict(zip(once, pool.map(reference, once)))
    cfg = ' '.join(f'.{p}(c[{j}]),' for j, p in enumerate(ports))
    obj = os.path.join(a.work, 'sim')
    os.makedirs(obj, exist_ok=True)
    with open(os.path.join(a.work, 'switch_ports.vh'), 'w') as f:
        f.write(f'`define CFG_N {len(ports)}\n`define CFG_PORTS(c) {cfg}\n')
    b = subprocess.run(vl + ['--top-module', 'tb', f'+incdir+{os.path.abspath(a.work)}', '-Mdir', obj,
                             os.path.join(here, 'tb_switch.sv'), a.sim], capture_output=True, text=True)
    if b.returncode:
        sys.exit(f'run_switch: the bench not built:\n{b.stdout[-2000:]}{b.stderr[-2000:]}')
    order = picked[:]
    if not a.in_order:
        random.Random(a.seed).shuffle(order)
    args = [f'+segments={len(order)}']
    for k, i in enumerate(order):
        args += [f'+c{k}_{j}={rows[i]["inputs"][p]}' for j, p in enumerate(ports)]
        args += [f'+s{k}={i}', f'+ref{k}={refs[i]}']
    ok = True
    print('inputs: ' + ','.join(ports))
    for stall in (0, a.stall):
        r = subprocess.run([os.path.join(obj, 'Vtb'), *args, f'+stall={stall}', '+verilator+seed+' + str(a.seed + 1)],
                           capture_output=True, text=True)
        lines = [l for l in r.stdout.splitlines() if l.startswith(('MATCH', 'MISMATCH', 'TIMEOUT', 'no '))]
        for l in lines:
            print(('stalled: ' if stall else '') + l)
        good = sum(l.startswith('MATCH') for l in lines)
        ok &= good == len(order)
        print(f'{"stalled: " if stall else ""}{good} of {len(order)} segments match')
    if not ok:
        sys.exit(1)
    print(f'ALL {len(order)} segments match')


if __name__ == '__main__':
    main()
