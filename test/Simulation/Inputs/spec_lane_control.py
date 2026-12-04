"""static-snapshot-spec.test's control: the design's stimulus as an environment that never learns a fire would
give it (each spec group member the value offered for no fire in the D cycles before, chunk 0 of its token's field,
at every cycle), from the simulator's stimulus (foldsim_replay.cpp +sim's layout: a member 2^D values wide).
The design run on it must differ from the simulator's run: the value a frame loads is told apart by the fires.

    spec_lane_control.py <foldsim_tools> <foldsim_sim.json> <check's work dir> <cycles>

writes <work>/lane0.hex from <work>/stim.hex and runs the design's harness (<work>/ref/replay) on it from cycle 0 to
<work>/lane0.trace (its outputs a cycle).
"""
import json
import os
import subprocess
import sys

tools, sim_json, work, cycles = sys.argv[1:]
stim, out = os.path.join(work, 'stim.hex'), os.path.join(work, 'lane0.hex')
j = json.load(open(sim_json))
spec = json.load(open(os.path.join(os.path.dirname(sim_json), 'snapshot_spec.json')))
d = spec['depth']
members = {m for g in spec['groups'] for m in g['members']}
width = {p['name']: p['width'] for p in j['ports']}
ins = [p['name'][:-6] for p in j['ports'] if p['dir'] == 'in' and p['name'].endswith('_valid')
       and p['name'][:-6] + '_ready' in width and p['name'][:-6] + '_bits' in width]
total = sum(width[n + '_bits'] for n in ins)
with open(out, 'w') as f:
    for line in open(stim):
        v, at, o, ow = int(line, 16), total, 0, 0
        for n in ins:
            w = width[n + '_bits']
            at -= w
            x = (v >> at) & ((1 << w) - 1)
            if n in members:
                w >>= d
                x &= (1 << w) - 1
            o, ow = (o << w) | x, ow + w
        f.write(f'{o:0{(ow + 3) // 4}x}\n')
args = subprocess.run([sys.executable, os.path.join(tools, 'foldsim_snapshot.py'), 'args', 'ref', '--sim-json', sim_json],
                      check=True, stdout=subprocess.PIPE, text=True).stdout.split()
subprocess.run([os.path.join(work, 'ref', 'replay')] + args + ['+stim=' + out, '+verilator+rand+reset+0', '+from=0',
               f'+cycles={cycles}', '+trace=' + os.path.join(work, 'lane0.trace')], check=True, stdout=subprocess.DEVNULL)
