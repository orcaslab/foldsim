#!/usr/bin/env python3
"""A swap of a reconfigurable class's backends in one simulation (FOLDSCOUT_PR, foldsim --reconfigurable).

    reconfig_swap.py <out> <value>,<value>,... -o <dir>

<out> is the build (<out>/reconfig.json, <out>/foldsim_sim_static.mlir). For each copy module of the class,
<dir>/swap.sv gets every listed value's region, its modules renamed <module>_v<value>, and a module of the copy's
name (the static part's external module) that instantiates them all on the same inputs and gives the outputs of
the one loaded: `swap_pkg::loaded`, a value, which the bench sets while the simulator is held in reset -- what
loading a partial image does, the other regions standing for the bitstreams that are not loaded (their state is
anything when they are loaded, as a region's is after a load)."""
import json
import os
import re
import sys


def main():
    if len(sys.argv) != 5 or sys.argv[3] != '-o':
        sys.exit(__doc__)
    out, values, dst = sys.argv[1], [int(v) for v in sys.argv[2].split(',')], sys.argv[4]
    info = json.load(open(os.path.join(out, 'reconfig.json')))
    static = open(os.path.join(out, 'foldsim_sim_static.mlir')).read()
    regions = {r['value']: r for r in info['regions']}
    text = ['package swap_pkg;', '  int loaded = %d;' % values[0], 'endpackage', '']
    for v in values:
        r = regions[v]
        names = sorted(r['modules'], key=len, reverse=True)
        for sv in r['sv']:
            body = open(os.path.join(out, sv)).read()
            body = re.sub(r'\b(' + '|'.join(map(re.escape, names)) + r')\b', lambda m: f'{m.group(1)}_v{v}', body)
            text.append(body)
    for copy in info['copies']:
        m = re.search(r'hw\.module\.extern private @' + re.escape(copy) + r'\((.*?)\)\n', static)
        ports = []
        for p in m.group(1).split(', '):
            d, rest = p.split(' ', 1)
            name, ty = rest.split(' : ')
            width = 1 if ty == '!seq.clock' else int(ty[1:])
            ports.append((d, name.lstrip('%'), width))
        rng = lambda w: f'[{w - 1}:0] ' if w > 1 else ''
        text.append(f'module {copy}(' + ', '.join(f'{"input" if d == "in" else "output"} {rng(w)}{n}'
                                                 for d, n, w in ports) + ');')
        outs = [(n, w) for d, n, w in ports if d == 'out']
        for v in values:
            for n, w in outs:
                text.append(f'  wire {rng(w)}{n}_v{v};')
            conns = ', '.join(f'.{n}({n}_v{v})' if d == 'out' else f'.{n}({n})' for d, n, w in ports)
            text.append(f'  {copy}_v{v} r_v{v}({conns});')
        for n, w in outs:
            pick = ' : '.join(f'swap_pkg::loaded == {v} ? {n}_v{v}' for v in values[:-1])
            text.append(f'  assign {n} = {pick + " : " if pick else ""}{n}_v{values[-1]};')
        text.append('endmodule')
    os.makedirs(dst, exist_ok=True)
    open(os.path.join(dst, 'swap.sv'), 'w').write('\n'.join(text) + '\n')


if __name__ == '__main__':
    main()
