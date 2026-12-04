"""static-trace-rtl.test: the design's harness (<dir>/ref/replay, foldsim_snapshot.py build ref) from its reset on
<dir>/stim.rle for <cycles> cycles, the records of <dir>/probe.txt read each cycle into <dir>/ref.csv, its outputs
into <dir>/ref.trace (the harness's arguments: foldsim_snapshot.py args ref).

    run_ref_probe.py <foldsim_tools> <dir> <cycles>
"""
import os
import subprocess
import sys

tools, d, cycles = sys.argv[1:]
at = lambda f: os.path.join(d, f)
args = subprocess.run([sys.executable, os.path.join(tools, 'foldsim_snapshot.py'), 'args', 'ref', '--sim-json',
                       at('foldsim_sim.json')], check=True, stdout=subprocess.PIPE, text=True).stdout.split()
subprocess.run([at('ref/replay')] + args + ['+stim=' + at('stim.rle'), '+verilator+rand+reset+0', '+from=0',
               f'+cycles={cycles}', '+probe=' + at('probe.txt'), '+probe_out=' + at('ref.csv'),
               '+trace=' + at('ref.trace')], check=True, stdout=subprocess.DEVNULL)
