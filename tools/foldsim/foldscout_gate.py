#!/usr/bin/env python3
"""FoldScout's gate of the simulator it built: at every value, against the RTL.

FoldScout's per-value checks compare designs: the generalized models bound
at a value with that value's own. Everything after them -- the fold with
its run-time counts, latencies, inputs and enables, the schedules united,
the tables a host sets the simulator's run-time inputs from -- makes a
statically scheduled simulator, which is no design of the same cycle and
which those checks do not see. Here that simulator is run, at each
configuration of the run matrix (foldscout.json `matrix`), against the RTL
elaborated at the configuration's values, on the same input tokens:

  - the RTL: the top as it is, elaborated with the row's values
    (-D<PARAMETER>=<value>), one target cycle a clock (foldsim_gate.py's
    gate_ref);
  - the simulator: one build for every row, its run-time inputs set to the
    row's numbers before its reset falls, its channels offered the same
    tokens, once with every channel always ready and once with channels
    stalled at random (--stall percent of the host cycles);
  - the storage both start with: zeros, the state the simulator is defined
    to start in (a register's first value, else 0; a memory's zeros, as an
    FPGA configures them): every output compared in every cycle. With
    --starts N (and --reset), also N runs of the simulator from storage of
    random bits: a design gives the same outputs whatever its storage held
    wherever its reset and its inputs decide them, and the simulator must
    give them there whatever its own storage held -- a link, a state row
    or a table read before it is written shows as a difference. Where the
    RTL decides an output is found by running it: from the cycle after
    the reset's first, the bits that are the same from storage of zeros, of
    ones and of two random fills are compared. (A simulator that reads a
    link in its first frame, as an early output's reader does, is exact
    from zeros and differs here: what a restart without a reconfiguration
    would see.);
  - the tokens: random, each input of one bit with a bias of its own a
    seed (mostly 0, even, mostly 1: a reset or an enable is then mostly off
    in some run and mostly on in another, whatever its name), wider inputs
    uniform; --reset NAME:N[:low] holds an input active for the first N
    cycles and inactive after.

Every output of the top is compared in every target cycle. This is a run,
not a proof: it shows the simulator exact on the tokens given, at every
value, and refuses a simulator that is not. Exits 1 unless every row
matches; --json writes the rows' results.

usage: foldscout_gate.py --out <foldscout's out> --verilator VERILATOR [--srcs LIST] [--define M[=V] ...]
                         [--cycles T] [--seeds S] [--stall PERCENT] [--reset NAME:N[:low]] [--clock NAME]
                         [--pick all|ends|I,J,...] [--jobs J] [--work DIR] [--json FILE] [<source> ...]

A `{PARAMETER}` in --srcs, --define or a source is the row's value of it
(sources written per configuration).
"""
import argparse
import concurrent.futures
import json
import os
import random
import re
import subprocess
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
import foldsim_gate  # noqa: E402


def sim_tb(ins, outs, advance, maxt, set_ports):
    """foldsim_gate's gate_sim with the simulator's run-time inputs: each
    read from +set_<port>=<number> (decimal) before the reset falls."""
    text = foldsim_gate.sim_tb(ins, outs, advance, maxt)
    decl = ''.join(f'  logic [{max(w, 1) - 1}:0] set_{n} = 0;\n' for n, w in set_ports)
    read = ''.join(f'    void\'($value$plusargs("set_{n}=%d", set_{n}));\n' for n, w in set_ports)
    conn = ''.join(f'.{n}(set_{n}),\n    ' for n, w in set_ports)
    text = text.replace('  always #5 clk = ~clk;\n', '  always #5 clk = ~clk;\n' + decl
                        + ('  initial begin\n' + read + '  end\n' if read else ''), 1)
    return text.replace('  foldsim_sim dut(', '  foldsim_sim dut(' + conn, 1)


def stimulus(path, ins, cycles, seed, resets):
    """A stimulus file: one line a target cycle, the inputs packed as
    foldsim_gate packs them."""
    rnd = random.Random(seed)
    sl, w = foldsim_gate.slices(ins), max(foldsim_gate.bits(ins), 1)
    bias = {n: rnd.choice((1 / 16, 1 / 2, 15 / 16)) for n, width in ins if width == 1}
    with open(path, 'w') as f:
        for t in range(cycles):
            v = 0
            for n, (hi, lo) in sl.items():
                if n in resets:
                    x = int((t < resets[n][0]) != resets[n][1])
                elif n in bias:
                    x = int(rnd.random() < bias[n])
                else:
                    x = rnd.getrandbits(hi - lo + 1)
                v |= x << lo
            f.write('%0*x\n' % ((w + 3) // 4, v))


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--out', required=True)
    ap.add_argument('--verilator', default='verilator')
    ap.add_argument('--srcs', default='')
    ap.add_argument('--define', action='append', default=[])
    ap.add_argument('--incdir', action='append', default=[])
    ap.add_argument('--cycles', type=int, default=2000)
    ap.add_argument('--seeds', type=int, default=2)
    ap.add_argument('--stall', type=int, default=40)
    ap.add_argument('--starts', type=int, default=0, help='random starts of the simulator\'s storage a seed, with --reset (0: zeros alone)')
    ap.add_argument('--reset', action='append', default=[], metavar='NAME:N[:low]')
    ap.add_argument('--clock', default='clk')
    ap.add_argument('--pick', default='all')
    ap.add_argument('--jobs', type=int, default=1)
    ap.add_argument('--work', default='')
    ap.add_argument('--json', default='')
    ap.add_argument('--verilator-flag', action='append', default=[], help='a flag of every Verilator build')
    ap.add_argument('sources', nargs='*')
    a = ap.parse_args()
    out = lambda f: os.path.join(a.out, f)
    work = a.work or out('gate')
    os.makedirs(work, exist_ok=True)
    report = json.load(open(out('foldscout.json')))
    rows = report.get('matrix')
    if not rows:
        sys.exit(f'foldscout_gate: {out("foldscout.json")} has no run matrix: nothing gated')
    sim_json = out('foldsim_sim.json')
    info = json.load(open(sim_json))
    ins, outs, advance = foldsim_gate.channels(sim_json)
    width = {p['name']: p['width'] for p in info['ports'] if p['dir'] == 'in'}
    set_ports = [(n, width[n]) for n in sorted({p for r in rows for p in r['inputs']})]
    if any(n not in width for n, _ in set_ports):
        sys.exit('foldscout_gate: the run matrix sets inputs the simulator has not')
    # (The clock is no channel; an input of the top that is none of the
    # simulator's channels is not driven: said.)
    resets = {}
    for r in a.reset:
        f = r.split(':')
        if f[0] not in dict(ins) or len(f) not in (2, 3) or (len(f) == 3 and f[2] != 'low'):
            sys.exit(f'--reset {r}: not NAME:N[:low] of an input')
        resets[f[0]] = (int(f[1]), len(f) == 3)
    if a.starts and not resets:
        sys.exit('foldscout_gate: --starts needs --reset (what brings the design to one state)')
    if a.pick == 'ends':
        picked = sorted({0, len(rows) // 2, len(rows) - 1})
    elif a.pick == 'all':
        picked = list(range(len(rows)))
    else:
        picked = [int(k) for k in a.pick.split(',')]
    env = {k: v for k, v in os.environ.items() if k != 'VERILATOR_ROOT'}
    top = info['top']
    with open(os.path.join(work, 'gate_ref.sv'), 'w') as f:
        f.write(foldsim_gate.ref_tb(top, a.clock, ins, outs, a.cycles))
    with open(os.path.join(work, 'gate_sim.sv'), 'w') as f:
        f.write(sim_tb(ins, outs, advance, a.cycles, set_ports))
    base = [a.verilator, '--binary', '--timing', '-Wno-fatal', '-Wno-lint', '--x-initial', 'unique', '--x-assign', '0',
            *a.verilator_flag]
    times = {'sim build': 0.0, 'rtl builds': 0.0, 'runs': 0.0}

    def build(cmd, log):
        t0 = time.time()
        r = subprocess.run(cmd, text=True, capture_output=True, env=env)
        with open(log, 'w') as f:
            f.write(' '.join(cmd) + '\n' + r.stdout + r.stderr)
        return r, time.time() - t0

    r, dt = build(base + ['--top-module', 'gate_sim', '-Mdir', os.path.join(work, 'sim'),
                          os.path.join(work, 'gate_sim.sv'), out('foldsim_sim.sv')], os.path.join(work, 'sim.log'))
    times['sim build'] = dt
    if r.returncode:
        sys.exit('foldscout_gate: the simulator does not build in Verilator: '
                 + (r.stderr.strip().splitlines() or ['?'])[-1][:300])
    stims = []
    for s in range(a.seeds):
        stims.append(os.path.join(work, f'stim{s}.hex'))
        stimulus(stims[-1], ins, a.cycles, 1 + s, resets)

    def run(cmd):
        r = subprocess.run(cmd, text=True, capture_output=True, env=env)
        return r.stdout + r.stderr

    def one(k):
        row = rows[k]
        at = lambda text: re.sub(r'\{(\w+)\}', lambda m: str(row['values'].get(m.group(1), m.group(0))), text)
        name = ' '.join(f'{p}={v}' for p, v in row['values'].items())
        d = os.path.join(work, f'row{k}')
        os.makedirs(d, exist_ok=True)
        cmd = base + ['--top-module', 'gate_ref', *(f'-D{p}={v}' for p, v in row['values'].items()),
                      *(f'-D{at(x)}' for x in a.define), *(f'+incdir+{at(x)}' for x in a.incdir),
                      '-Mdir', os.path.join(d, 'ref'), os.path.join(work, 'gate_ref.sv'),
                      *(['-f', at(a.srcs)] if a.srcs else []), *(at(x) for x in a.sources)]
        r, dt = build(cmd, os.path.join(d, 'ref.log'))
        if r.returncode:
            return name, ['the RTL does not build in Verilator: ' + (r.stderr.strip().splitlines() or ['?'])[-1][:300]], dt, 0
        t0 = time.time()
        lines = []
        sets = [f'+set_{p}={n}' for p, n in row['inputs'].items()]
        so = foldsim_gate.slices(outs)

        def differs(want, got, mask=None):
            """The first cycle and the outputs where the two traces
            differ (in the bits of `mask`, a number a cycle, if given)."""
            for t, (x, y) in enumerate(zip(want, got)):
                d = (int(x, 16) ^ int(y, 16)) & (mask[t] if mask else -1)
                if d:
                    return (f'MISMATCH cycle {t}: '
                            + ', '.join(n for n, (hi, lo) in so.items() if (d >> lo) & ((1 << (hi - lo + 1)) - 1))
                            + f' (RTL {x}, simulator {y})')
            return None if len(want) == len(got) else f'MISMATCH: {len(want)} cycles of the RTL, {len(got)} simulated'
        for s, stim in enumerate(stims):
            # The RTL from storage of zeros, of ones and of two random fills.
            refs = []
            for j, start in enumerate(('0', '1', f'2+verilator+seed+{11 + s}', f'2+verilator+seed+{23 + s}')
                                      if a.starts else ('0',)):
                ref = os.path.join(d, f'ref{s}_{j}.trace')
                flags = [f'+verilator+rand+reset+{x}' if i == 0 else f'+verilator+seed+{x.split("+")[-1]}'
                         for i, x in enumerate(start.split('+verilator+seed+'))]
                got = run([os.path.join(d, 'ref', 'Vgate_ref'), f'+cycles={a.cycles}', f'+stim={stim}',
                           f'+trace={ref}', *flags])
                if 'REF ' not in got:
                    lines.append(f'seed {s}: the RTL did not run: ' + got.strip()[-200:])
                    break
                refs.append(open(ref).read().split())
            else:
                mask = None
                if a.starts:
                    mask = [0] + [~0] * (len(refs[0]) - 1)
                    for other in refs[1:]:
                        for t, (x, y) in enumerate(zip(refs[0], other)):
                            mask[t] &= ~(int(x, 16) ^ int(y, 16))
                    decided = sum(bin(m & ((1 << max(foldsim_gate.bits(outs), 1)) - 1)).count('1') for m in mask)
                for stall in (0, a.stall):
                    for j in range(1 + a.starts):
                        trace = os.path.join(d, f'sim{s}_{stall}_{j}.trace')
                        if os.path.exists(trace):
                            os.remove(trace)
                        got = run([os.path.join(work, 'sim', 'Vgate_sim'), f'+cycles={a.cycles}', f'+stim={stim}',
                                   f'+trace={trace}', f'+stall={stall}', f'+verilator+rand+reset+{2 if j else 0}',
                                   f'+verilator+seed+{1 + s + 7 * j + k}', *sets])
                        h = re.search(r'H (\S+)', got)
                        what = f'seed {s}' + (f' stalled {stall}%' if stall else '') \
                            + (f' random start {j}' if j else '')
                        if not os.path.exists(trace):
                            lines.append(f'{what}: ' + ('TIMEOUT' if 'TIMEOUT' in got else 'no trace') + ': '
                                         + (got.strip().splitlines() or ['?'])[-1][:200])
                            continue
                        bad = differs(refs[0], open(trace).read().split(), mask if j else None)
                        lines.append(f'{what}: ' + (bad or f'MATCH {len(refs[0])} cycles'
                                                    + (f' ({decided} bits the RTL decides)' if j else '')
                                                    + (f', H {h.group(1)}' if h else '')))
        return name, lines, dt, time.time() - t0

    with concurrent.futures.ThreadPoolExecutor(max(1, a.jobs)) as pool:
        results = list(pool.map(one, picked))
    bad, rep = 0, []
    for k, (name, lines, tb, tr) in zip(picked, results):
        ok = bool(lines) and all(': MATCH ' in l for l in lines)
        bad += not ok
        times['rtl builds'] += tb
        times['runs'] += tr
        rep.append({'row': k, 'values': rows[k]['values'], 'inputs': rows[k]['inputs'], 'match': ok, 'runs': lines})
        print(f'{"MATCH" if ok else "DIFFERS"} row {k} ({name}): {"; ".join(lines)}')
    print(f'foldscout_gate: {"ALL" if not bad else "NOT ALL"} {len(picked)} of {len(rows)} configurations match the '
          f'RTL on {a.seeds} x {a.cycles} cycles of random tokens, plain and stalled'
          + (f' ({bad} differ)' if bad else '')
          + f' [simulator build {times["sim build"]:.1f} s, RTL builds {times["rtl builds"]:.1f} s, '
            f'runs {times["runs"]:.1f} s]')
    if a.json:
        with open(a.json, 'w') as f:
            json.dump({'match': not bad, 'rows': rep, 'cycles': a.cycles, 'seeds': a.seeds, 'stall': a.stall,
                       'seconds': times}, f, indent=1)
            f.write('\n')
    return 1 if bad else 0


if __name__ == '__main__':
    sys.exit(main())
