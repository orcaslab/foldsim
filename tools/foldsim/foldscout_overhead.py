#!/usr/bin/env python3
"""FoldScout's overhead in the simulator, by foldsim's own pre-synthesis
estimator (Beacon): each mechanism's simulator built with and without its
FoldScout option at the same maximum, and both priced.

  foldscout_overhead.py [--inputs <dir>] [--out <dir>] [--target versal]
                        [--jobs N] [--cases <name>,...] [--json <file>]

Each case is a design of test/Driver/Inputs (--inputs) built by the driver
beside this script (`foldsim --static`), once as the design is (`plain`) and
once with the run-time input (`scout`): instance counts (count_chain,
count_cores nested, copies), a pipeline's latency (latency_pipe), a reset
chain's depth (chain_alone), sizes (size_fifo, size_table, generalized over
their values by --runtime-sizes from the models of each), enables
(enable_buf, enable_unit, enable_width: every value's design united by
--runtime-enables from the flat designs of each; `plain` is the design at
the value built, and the JSON also prices the plain design at each other
value, `plain_at`). The simulator
(<out>/<case>/<variant>/foldsim_sim.mlir) is priced by foldsim-opt:

  area    beacon-map{area}, beacon-estimate-area: LUTs (logic and
          distributed RAM, Beacon's device scale), flip-flops, the
          distributed RAM's LUTs (`memLUT`), block RAMs;
  timing  beacon-map{carry-block-size=8}, beacon-estimate-timing:
          the logic levels of the deepest end point overall and of the
          deepest end point of the sequencer and its decision (registers
          named pos<k>, <class>_seq.., count_skip.., <class>_count, an output
          channel's <port>_count/_due and an input's <port>_held: the frame's
          position, the counts and the tables the counts choose, and the
          tokens the decision waits for).

Prints a table, a row a case: each measure plain, scout and the difference
(LUTs also in percent of the plain simulator's).
"""
import argparse
import concurrent.futures
import csv
import json
import os
import re
import subprocess
import sys

HERE = os.path.dirname(os.path.realpath(__file__))
INPUTS = [os.path.join(HERE, '..', '..', 'test', 'Driver', 'Inputs'),
          os.path.join(HERE, '..', 'test', 'Driver', 'Inputs')]
SEQ = re.compile(r'^(pos\d*|\w+_seq\w*|count_skip\w*|\w+_count|\w+_due|\w+_held|parity\d*)$')


def case_list():
    """(name, design, options, classes, scout options, sizes): sizes, for a
    size parameter, (model, param, most, [other values]) -- the models of
    each other value are built first (--models-only) for --runtime-sizes."""
    cases = []
    for n in (8, 32, 128):
        cases.append((f'count chain N={n}', 'count_chain', ['--define', f'N={n}'], ['Leaf'],
                      ['--runtime-counts', 'Leaf:1'], None))
    # count_cores: C cores of N leaves, the leaves counted under their core (nest).
    for c, n in ((2, 4), (4, 8), (8, 16)):
        cases.append((f'count cores {c}x{n}', 'count_cores', ['--define', f'C={c}', '--define', f'N={n}', '--nest'],
                      ['Leaf', 'Core'], ['--runtime-counts', 'Leaf:1'], None))
    for k in (2, 4):
        cases.append((f'count chain N=32 copies {k}', 'count_chain',
                      ['--define', 'N=32', '--copies', f'Leaf:{k}', '--interleave-copies'], ['Leaf'],
                      ['--runtime-counts', 'Leaf:1'], None))
    for l in (8, 64):
        cases.append((f'latency pipe L={l}', 'latency_pipe', ['--define', f'L={l}'], ['Unit'],
                      ['--runtime-latencies', 'Unit:0:3'], None))
    for l in (8, 64):
        cases.append((f'chain alone L={l}', 'chain_alone', ['--define', f'L={l}'], ['Unit'],
                      ['--runtime-chains', 'Unit:0:2'], None))
    cases.append(('size fifo 4..16', 'size_fifo', ['--define', 'DEPTH=16'], ['Fifo'], [],
                  ('Fifo', 'DEPTH', 16, [8, 4])))
    cases.append(('size table 2..16', 'size_table', ['--define', 'ENTRIES=16'], ['Table'], [],
                  ('Table', 'ENTRIES', 16, [8, 4, 2])))
    # Run-time widths (--runtime-widths): units whose fields truncate, over
    # every N of 1..8 and of 1..32 (a fifth entry: the option).
    for unit in ('WRAP', 'PERMUTE', 'ENCODE', 'SHUFFLE'):
        # (The permute unit cuts its index off bits 4 and up of a byte: to 16.)
        for most in (8, 16 if unit == 'PERMUTE' else 32):
            cases.append((f'widths {unit.lower()} 1..{most}', 'rt_widths',
                          ['--define', unit, '--define', f'N={most}'], ['Unit'], [],
                          ('Unit', 'N', most, list(range(most - 1, 0, -1)), '--runtime-widths')))
    # A chain of stages whose number and per-stage work follow N, read at its
    # end (rt_stages, --runtime-widths): over a list and over a range.
    # (At N=1 the chain has no stage: the unit's output is logic of its
    # input, as the design's is there, which takes the frame a pass more.)
    for most, others in ((32, [16, 8, 4]), (7, [3, 2]), (12, list(range(11, 1, -1))),
                         (12, list(range(11, 0, -1)))):
        listed = ','.join(map(str, sorted(others) + [most]))
        cases.append((f'stages {listed if len(others) < 5 else f"{min(others)}..{most}"}', 'rt_stages',
                      ['--define', f'N={most}'], ['Unit'], [], ('Unit', 'N', most, others, '--runtime-widths')))
    # A record register with a union field beside fields that follow N
    # (rt_union), a memory of N lanes written by lane (rt_maskmem), and a
    # link between two units with more bits at a value in between than at
    # the largest (rt_wide: the link at the most bits, --widen-ports, at
    # every value), --runtime-widths: over a list and over a range.
    for design, label, wide in (('rt_union', 'union', {}), ('rt_maskmem', 'mask memory', {}),
                                ('rt_wide', 'wide link', {32: 18, 9: 18})):
        for most, others in ((32, [16, 8, 4]), (9, list(range(8, 1, -1)))):
            listed = ','.join(map(str, sorted(others) + [most]))
            widen = ['--widen-ports', f'Unit:s={wide[most]},Unit:t={wide[most]}'] if wide else []
            cases.append((f'{label} {listed if len(others) < 5 else f"{min(others)}..{most}"}', design,
                          ['--define', f'N={most}'], ['Unit'], [],
                          ('Unit', 'N', most, others, '--runtime-widths', *widen)))
    # Lanes kept in wide words (foldscout --runtime-widths over a range or a
    # list, built at its most: the lanes packed in their holders' models,
    # each generalized over their number; `plain` is the design at the most
    # lanes as it is): ('lanes', sources, top, least or the list, most,
    # foldscout's options) in place of sizes.
    for most in (8, 32):
        cases.append((f'lanes xfer 2..{most}', 'lane_split', ['--define', f'N={most}'],
                      ['XferSrc', 'XferExe', 'XferAcc'], [], ('lanes', 'xfer.f', 'XferRow', 2, most, [])))
    # (Logic between the lanes: xfer -DSHUF, a lane taking the word another
    # lane's index of $clog2(N) bits picks.)
    for most in (8, 32):
        cases.append((f'lanes xshuf 2..{most}', 'lane_split', ['--define', 'SHUF', '--define', f'N={most}'],
                      ['XferSrc', 'XferExe', 'XferAcc'], [],
                      ('lanes', 'xfer.f', 'XferRow', 2, most, ['--define', 'SHUF'])))
    # (Ports whose number follows the lanes: chan.sv's channels of R lanes,
    # C of them, both following N, the receiver's merge a pass-through or a
    # round-robin by C; a list of values, the least given as the list.)
    for values, most in (('4,8,16,32', 32), ('2,4,8,16', 16)):
        cases.append((f'lanes chan {values}', 'lane_split', ['--define', f'N={most}'],
                      ['ChanLsu', 'ChanMem'], [], ('lanes', 'chan.f', 'ChanTop', values, most, [])))
    # (A word of a class's results put together by wiring, its fields of
    # widths that follow N at different rates: chanreq.sv's requests.)
    cases.append(('lanes chanreq 4,8,16,32', 'lane_split', ['--define', 'N=32', '--nest', '--direct-outputs'],
                  ['ReqSide', 'ReqLsu'], [],
                  ('lanes', 'chanreq.f', 'ReqTop', '4,8,16,32', 32, ['--nest', '--direct-outputs'])))
    # (A class port that is an array of N words read whole by logic between
    # the lanes -- xfer -DSHUF -DWHOLE; -DWRAP: passed on by a class of no
    # lanes that reads it too.)
    for variant, defines, extra in (('xwhole', ['SHUF', 'WHOLE'], []),
                                    ('xwrap', ['SHUF', 'WHOLE', 'WRAP'], ['XferWrap'])):
        flags = [x for d in defines for x in ('--define', d)]
        for most in (8, 32):
            cases.append((f'lanes {variant} 2..{most}', 'lane_split', flags + ['--define', f'N={most}'],
                          ['XferSrc', 'XferExe', 'XferAcc'] + extra, [],
                          ('lanes', 'xfer.f', 'XferRow', 2, most, flags)))
    # Enables: (param, the value built, [other values]) in place of sizes.
    cases.append(('enable buf 0,1', 'enable_buf', ['--define', 'BUF=1'], ['Prod', 'Buf', 'Cons'], [],
                  ('enable', 'BUF', 1, [0])))
    cases.append(('enable unit 0..2', 'enable_unit', ['--define', 'ALG=2'], ['Unit', 'UnitW', 'Acc'], [],
                  ('enable', 'ALG', 2, [0, 1])))
    cases.append(('enable width 0,1', 'enable_width', ['--define', 'WIDE=1'], ['Lane', 'Tap'], [],
                  ('enable', 'WIDE', 1, [0])))
    return cases


def run(cmd, cwd, log):
    with open(log, 'w') as f:
        r = subprocess.run(cmd, cwd=cwd, stdout=f, stderr=subprocess.STDOUT, text=True)
    if r.returncode:
        raise RuntimeError(f'{" ".join(cmd)} failed (see {log})')


def price(a, sim, work):
    """Beacon's area and depth of the simulator."""
    opt = os.path.join(HERE, 'foldsim-opt')
    opt = opt if os.path.exists(opt) else 'foldsim-opt'
    table = os.path.join(work, 'area.json')
    rep = os.path.join(work, 'area.txt')
    run([opt, sim, f'--pass-pipeline=builtin.module(beacon-map{{target={a.target} area}},'
         f'beacon-estimate-area{{target={a.target} top=foldsim_sim modules={table} report={rep}}})',
         '-o', os.devnull], work, os.path.join(work, 'area.log'))
    m = json.load(open(table))['modules']['foldsim_sim']
    text = open(rep).read()
    lut = re.search(r': ([\d.]+) LUTs \(([\d.]+) logic, ([\d.]+) distributed RAM\), (\d+) flip-flops, '
                    r'([\d.]+) block RAMs', text)
    if not lut:
        raise RuntimeError(f'no summary in {rep}')
    ends = os.path.join(work, 'timing.csv')
    run([opt, sim, f'--pass-pipeline=builtin.module(beacon-map{{target={a.target} carry-block-size=8}},'
         f'beacon-estimate-timing{{target={a.target} top=foldsim_sim output={ends} report={os.path.join(work, "timing.txt")}'
         f' top-paths=5}})', '-o', os.devnull], work, os.path.join(work, 'timing.log'))
    deep = seq = 0
    seq_end = ''
    for row in csv.DictReader(open(ends)):
        lv = int(row['levels'])
        deep = max(deep, lv)
        base = re.sub(r'(\.\w+)?\[.*$', '', row['end']).lstrip('/')
        base = re.sub(r'\.(d|rst|en|wd|wa|we)$', '', base)
        if SEQ.match(base) and lv > seq:
            seq, seq_end = lv, base
    return {'lut': float(lut.group(1)), 'lut_logic': float(lut.group(2)), 'mem_lut': float(lut.group(3)),
            'ff': int(lut.group(4)), 'bram': float(lut.group(5)), 'levels': deep, 'seq_levels': seq,
            'seq_end': seq_end, 'lut_mapped': m.get('lut_mapped')}


def frame(d):
    """The frame of the simulator built in `d` (host cycles a target cycle,
    at the most of every count), from its schedule report."""
    m = re.search(r'^foldsim-fold-static: II = (\d+)', open(os.path.join(d, 'schedule.txt')).read(), re.M)
    return int(m.group(1)) if m else None


def build(a, case):
    name, design, opts, classes, scout, sizes = case
    src = os.path.join(a.inputs, design)
    work = os.path.join(a.out, re.sub(r'[^\w=.-]+', '_', name))
    os.makedirs(work, exist_ok=True)
    driver = os.path.join(HERE, 'foldsim')
    driver = driver if os.path.exists(driver) else 'foldsim'
    out = {'case': name}
    if sizes and sizes[0] == 'lanes':
        _, srcs, top, least, most, options = sizes
        d = os.path.join(work, 'plain')
        run([driver, '--srcs', srcs, '--top', top, '--out', d, '--static'] + opts + classes, src, d + '.log')
        out['plain'] = price(a, os.path.join(d, 'foldsim_sim.mlir'), d)
        out['plain']['frame'] = frame(d)
        d = os.path.join(work, 'scout')
        scout_tool = os.path.join(HERE, 'foldscout')
        run([scout_tool if os.path.exists(scout_tool) else 'foldscout', '--param', f'N={least}' if isinstance(least, str) else f'N={least}..{most}',
             '--runtime-widths', '--srcs', srcs, '--top', top, '--out', d] + options + classes, src, d + '.log')
        out['scout'] = price(a, os.path.join(d, 'foldsim_sim.mlir'), d)
        out['scout']['frame'] = frame(d)
        return out
    if sizes and sizes[0] == 'enable':
        _, param, most, others = sizes
        variants, out['plain_at'] = [], {}
        for v in others:
            d = os.path.join(work, f'e{v}')
            # (The case's options with the parameter's own definition at v.)
            at = [x for i, x in enumerate(opts) if not (x.startswith(f'{param}=') or
                                                        (x == '--define' and opts[i + 1].startswith(f'{param}=')))]
            run([driver, '--srcs', 'top.f', '--top', 'Top', '--out', d, '--static', '--alternative-of', param,
                 '--define', f'{param}={v}'] + at + classes, src, d + '.log')
            variants.append(f'{v}={os.path.join(d, "flat.mlir")}')
            out['plain_at'][str(v)] = price(a, os.path.join(d, 'foldsim_sim.mlir'), d)
        scout = ['--runtime-enables', f'{param}={most}:' + ','.join(variants)]
    elif sizes:
        model, param, most, others = sizes[:4]
        variants = []
        # (The case's own definitions but the parameter's, at each value.)
        at = [x for i, x in enumerate(opts) if not (x.startswith(f'{param}=') or
                                                    (x == '--define' and opts[i + 1].startswith(f'{param}=')))]
        at = at if len(sizes) > 4 else []
        for v in others:
            d = os.path.join(work, f'm{v}')
            run([driver, '--srcs', 'top.f', '--top', 'Top', '--out', d, '--static', '--models-only',
                 '--define', f'{param}={v}'] + at + [x for x in sizes[4:] if x != '--runtime-widths'] + [model],
                src, d + '.log')
            variants.append(f'{v}={os.path.join(d, "models.mlir")}')
        scout = ['--runtime-sizes', f'{model}:{param}={most}:' + ','.join(variants)] + list(sizes[4:])
    # (An enable's plain design leaves out a class it has not at its value, as its alternatives do.)
    plain = ['--alternative-of', sizes[1]] if sizes and sizes[0] == 'enable' else []
    for variant, extra in (('plain', plain), ('scout', scout)):
        d = os.path.join(work, variant)
        run([driver, '--srcs', 'top.f', '--top', 'Top', '--out', d, '--static'] + opts + extra + classes,
            src, d + '.log')
        out[variant] = price(a, os.path.join(d, 'foldsim_sim.mlir'), d)
        out[variant]['frame'] = frame(d)
    return out


def fmt(rows):
    head = ['case', 'LUT plain', 'LUT scout', 'dLUT', 'dLUT%', 'FF plain', 'FF scout', 'dFF',
            'memLUT plain', 'memLUT scout', 'dmemLUT', 'seq lv plain', 'seq lv scout', 'lv plain', 'lv scout', 'II plain', 'II scout']
    lines = []
    for r in rows:
        p, s = r['plain'], r['scout']
        lines.append([r['case'], f'{p["lut"]:.0f}', f'{s["lut"]:.0f}', f'{s["lut"] - p["lut"]:+.0f}',
                      f'{100 * (s["lut"] - p["lut"]) / p["lut"]:+.1f}' if p['lut'] else '-',
                      str(p['ff']), str(s['ff']), f'{s["ff"] - p["ff"]:+d}',
                      f'{p["mem_lut"]:.1f}', f'{s["mem_lut"]:.1f}', f'{s["mem_lut"] - p["mem_lut"]:+.1f}',
                      str(p['seq_levels']), str(s['seq_levels']), str(p['levels']), str(s['levels']),
                      str(p.get('frame', '-')), str(s.get('frame', '-'))])
    widths = [max(len(x) for x in col) for col in zip(head, *lines)]
    row = lambda xs: '  '.join(x.ljust(w) if i == 0 else x.rjust(w) for i, (x, w) in enumerate(zip(xs, widths)))
    return '\n'.join([row(head), row(['-' * w for w in widths])] + [row(x) for x in lines])


def main():
    ap = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    ap.add_argument('--inputs', default=next((d for d in INPUTS if os.path.isdir(d)), ''),
                    help='the designs (test/Driver/Inputs of the source tree)')
    ap.add_argument('--out', default='foldscout_overhead', help='work directory')
    ap.add_argument('--target', default='versal', help='Beacon target (versal, virtexuplusHBM, ...)')
    ap.add_argument('--jobs', type=int, default=2)
    ap.add_argument('--cases', default='', help='only the cases whose name contains one of these (comma-separated)')
    ap.add_argument('--json', default='', help='also write the measures as JSON')
    a = ap.parse_args()
    if not a.inputs:
        ap.error('no designs: --inputs <source tree>/test/Driver/Inputs')
    a.inputs, a.out = os.path.abspath(a.inputs), os.path.abspath(a.out)
    cases = case_list()
    if a.cases:
        keys = a.cases.split(',')
        cases = [c for c in cases if any(k in c[0] for k in keys)]
    with concurrent.futures.ThreadPoolExecutor(a.jobs) as ex:
        rows = list(ex.map(lambda c: build(a, c), cases))
    print(f'FoldScout overhead, Beacon on {a.target} (beacon-estimate-area, beacon-estimate-timing)')
    print(fmt(rows))
    if a.json:
        with open(a.json, 'w') as f:
            json.dump({'target': a.target, 'rows': rows}, f, indent=1)


if __name__ == '__main__':
    main()
