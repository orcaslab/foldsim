#!/usr/bin/env python3
"""The pins of a reconfigurable class's cut (FOLDSCOUT_PR, foldsim --reconfigurable).

    reconfig_pins.py <out> <copy module> [<out> <copy module> ...]

For each build <out>, the copy module's ports in the static part (<out>/foldsim_sim_static.mlir, its external
module): their bits but hostClock's, and those of the profile (obs_*, and the observers' stores' sweep
foldscout_clear, foldscout_clear_row), by name."""
import re
import sys


def main():
    args = sys.argv[1:]
    if not args or len(args) % 2:
        sys.exit(__doc__)
    for out, copy in zip(args[::2], args[1::2]):
        text = open(f'{out}/foldsim_sim_static.mlir').read()
        m = re.search(r'hw\.module\.extern private @' + re.escape(copy) + r'\((.*?)\)\n', text)
        if not m:
            sys.exit(f'no external module {copy} in {out}/foldsim_sim_static.mlir')
        total, prof = 0, {}
        for p in m.group(1).split(', '):
            _, rest = p.split(' ', 1)
            name, ty = rest.split(' : ')
            name = name.lstrip('%')
            if ty == '!seq.clock':
                continue
            width = int(ty[1:])
            total += width
            if name.startswith('obs_') or name.startswith('foldscout_clear'):
                prof[name] = width
        print(f'{out} {copy}: {total} pins, {sum(prof.values())} of the profile: ' +
              ', '.join(f'{n} {w}' for n, w in sorted(prof.items())))


if __name__ == '__main__':
    main()
