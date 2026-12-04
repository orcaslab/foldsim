#!/usr/bin/env python3
"""Sweep stacks_gen.py's random programs over ranges and require foldsim-stacks to reproduce the true stacks.

  stacks_sweep.py TOOL WORKDIR [--seeds N] [--records N] [--core python|compiled] [--dwarf]
Prints one line per failing case and a summary; exit status 1 if any case differs.
--dwarf sweeps programs with DWARF 4 and 5 instead (stacks_gen.py --dwarf): the stacks with --inline, --lines and
both must equal the generator's (its inlined regions and line rows), and the symbol-table stacks stay exact.
"""
import argparse, itertools, os, subprocess, sys

ap = argparse.ArgumentParser()
ap.add_argument("tool"); ap.add_argument("work")
ap.add_argument("--seeds", type=int, default=3); ap.add_argument("--records", type=int, default=600)
ap.add_argument("--core", default="python"); ap.add_argument("--dwarf", action="store_true")
a = ap.parse_args()
gen = os.path.join(os.path.dirname(os.path.abspath(__file__)), "stacks_gen.py")
cases = []
if a.dwarf:
    for v, xlen, comp, ctx, depth, seed in itertools.product((4, 5), (32, 64), (0, 1), (1, 7), (3, 8),
                                                             range(a.seeds)):
        cases.append(("riscv", xlen, comp, ctx, depth, seed, ["--dwarf", str(v)]))
    for v, xlen, seed in itertools.product((4, 5), (32, 64), range(a.seeds)):
        cases.append(("entry", xlen, 1, 3, 3, seed, ["--no-tail", "--no-recursion", "--dwarf", str(v)]))
else:
    for xlen, comp, ctx, depth, seed in itertools.product((32, 64), (0, 1), (1, 2, 7, 64), (1, 3, 8, 16),
                                                          range(a.seeds)):
        cases.append(("riscv", xlen, comp, ctx, depth, seed, []))
    for xlen, comp, ctx, depth, seed in itertools.product((32, 64), (0, 1), (1, 7), (1, 3, 8, 16), range(a.seeds)):
        cases.append(("entry", xlen, comp, ctx, depth, seed, ["--no-tail", "--no-recursion"]))
MODES = [("collapsed", [])]
if a.dwarf:
    MODES += [("inline.collapsed", ["--inline"]), ("lines.collapsed", ["--lines"]),
              ("both.collapsed", ["--inline", "--lines"])]
bad = 0
for rules, xlen, comp, ctx, depth, seed, extra in cases:
    d = os.path.join(a.work, f"{rules}-x{xlen}-c{comp}-n{ctx}-d{depth}-s{seed}" + "".join(extra[-2:] if a.dwarf else []))
    args = [sys.executable, gen, d, "--seed", str(seed * 1000 + depth * 10 + ctx), "--xlen", str(xlen),
            "--contexts", str(ctx), "--records", str(a.records), "--depth", str(depth)] + extra
    if comp:
        args.append("--compressed")
    subprocess.run(args, check=True)
    ok, why = True, []
    for name, flags in MODES:
        r = subprocess.run([sys.executable, a.tool, os.path.join(d, "trace.csv"), "--elf", os.path.join(d, "prog.elf"),
                            "--rules", rules, "--collapsed", os.path.join(d, "got." + name),
                            "--calls", os.path.join(d, "got.calls.csv"), "--core", a.core] + flags,
                           capture_output=True, text=True)
        good = r.returncode == 0
        for nm in (name, "calls.csv"):
            if good and open(os.path.join(d, "expect." + nm)).read() != open(os.path.join(d, "got." + nm)).read():
                good = False
        if good and " 0 resynchronisations" not in r.stderr:
            good = False
        if not good:
            ok = False
            why = [name] + r.stderr.strip().splitlines()[:3]
    if not ok:
        bad += 1
        print("DIFFERS:", d, why)
print(f"stacks sweep{' (DWARF)' if a.dwarf else ''}: {len(cases) - bad} of {len(cases)} cases exact")
sys.exit(1 if bad else 0)
