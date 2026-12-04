#!/usr/bin/env python3
"""A stand-in for the driver's `--models-only` (foldscout.test): writes the
models of a design of C cores (`--define C=<n>`), each a netlist of one leaf
with no logic of its own -- which the driver itself never writes (a netlist
always has its logic's model)."""
import os
import sys

a = sys.argv[1:]
out = a[a.index('--out') + 1]
cores = [int(a[i + 1].split('=')[1]) for i, x in enumerate(a) if x == '--define' and a[i + 1].startswith('C=')][0]
lines = ['module {',
         '  hw.module @Leaf(in %clk : !seq.clock, in %d : i8, out q : i8) {',
         '    %r = seq.firreg %d clock %clk : i8',
         '    hw.output %r : i8',
         '  }',
         '  hw.module @Core(in %clk : !seq.clock, in %x : i8, out o : i8) attributes {foldsim.netlist} {',
         '    %l.q = hw.instance "l" @Leaf(clk: %clk: !seq.clock, d: %x: i8) -> (q: i8)',
         '    hw.output %l.q : i8',
         '  }',
         '  hw.module @Top(in %clk : !seq.clock, in %x : i8, out y : i8) attributes {foldsim.netlist} {']
last = '%x'
for k in range(cores):
    lines.append(f'    %k_{k}.o = hw.instance "k_{k}" @Core(clk: %clk: !seq.clock, x: {last}: i8) -> (o: i8)')
    last = f'%k_{k}.o'
lines += [f'    hw.output {last} : i8', '  }', '}']
os.makedirs(out, exist_ok=True)
with open(os.path.join(out, 'models.mlir'), 'w') as f:
    f.write('\n'.join(lines) + '\n')
