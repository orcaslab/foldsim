#!/usr/bin/env python3
"""foldsim-stacks: the compiled core (--core compiled) against the Python reference (--core python), byte for byte.

  core_parity.py TOOL WORKDIR [--seeds N] [--records N]
Every case runs the tool twice, once per core, with the same arguments; the exit status, stderr and every output
file (collapsed, calls, functions, SVG) must be identical. Cases: stacks_gen.py's random programs over both rule
sets, 1 to 64 contexts, --merge-contexts and --end-cycle; its DWARF 4 and 5 programs with --inline, --lines and
both; and hand-written traces for the reader's corners (quoting, line ends, blank and short rows, duplicate and
packed columns, number forms, UTF-8, the field limit, stdin) and for every refusal.
Prints each difference and a summary; exit status 1 if any case differs.
"""
import argparse
import os
import subprocess
import sys

ap = argparse.ArgumentParser()
ap.add_argument("tool")
ap.add_argument("work")
ap.add_argument("--seeds", type=int, default=2)
ap.add_argument("--records", type=int, default=600)
a = ap.parse_args()
gen = os.path.join(os.path.dirname(os.path.abspath(__file__)), "stacks_gen.py")
os.makedirs(a.work, exist_ok=True)
OUTS = ("collapsed", "calls", "functions", "svg")


def run_case(name, args, stdin=None, outs=OUTS):
    res = []
    for core in ("python", "compiled"):
        d = os.path.join(a.work, name, core)
        os.makedirs(d, exist_ok=True)
        files = []
        extra = []
        for o in outs:
            p = os.path.join(d, o)
            if os.path.exists(p):
                os.remove(p)
            files.append(p)
            extra += ["--" + o, p]
        r = subprocess.run([sys.executable, a.tool] + args + extra + ["--core", core], input=stdin,
                           capture_output=True)
        got = [r.returncode, r.stderr]
        for p in files:
            got.append(open(p, "rb").read() if os.path.exists(p) else None)
        res.append(got)
    if res[0] != res[1]:
        what = ["exit", "stderr"] + list(outs)
        diff = [w for w, x, y in zip(what, res[0], res[1]) if x != y]
        print(f"DIFFERS: {name}: {', '.join(diff)}")
        for w, x, y in zip(what, res[0], res[1]):
            if x != y and w in ("exit", "stderr"):
                print(f"  python   {w}: {x!r}"[:600])
                print(f"  compiled {w}: {y!r}"[:600])
        return 0
    return 1


ok = total = 0
# -- random programs --
for seed in range(a.seeds):
    for rules, xlen, comp, ctx, depth in (("riscv", 32, 1, 1, 3), ("riscv", 64, 1, 7, 8), ("riscv", 32, 0, 64, 16),
                                          ("riscv", 64, 0, 2, 1), ("entry", 32, 1, 7, 8), ("entry", 64, 0, 1, 3)):
        d = os.path.join(a.work, "gen", f"{rules}-x{xlen}-c{comp}-n{ctx}-d{depth}-s{seed}")
        extra = ["--no-tail", "--no-recursion"] if rules == "entry" else []
        subprocess.run([sys.executable, gen, d, "--seed", str(seed * 100 + depth * 10 + ctx), "--xlen", str(xlen),
                        "--contexts", str(ctx), "--records", str(a.records), "--depth", str(depth)] + extra +
                       (["--compressed"] if comp else []), check=True)
        base = [os.path.join(d, "trace.csv"), "--elf", os.path.join(d, "prog.elf"), "--rules", rules]
        name = os.path.relpath(d, a.work)
        for k, opts in enumerate(([], ["--merge-contexts"], ["--end-cycle", "999999999"])):
            total += 1
            ok += run_case(f"{name}-o{k}", base + opts)
# -- DWARF programs --
for seed in range(a.seeds):
    for v, xlen in ((4, 32), (5, 64), (5, 32), (4, 64)):
        d = os.path.join(a.work, "dwarf", f"v{v}-x{xlen}-s{seed}")
        subprocess.run([sys.executable, gen, d, "--seed", str(seed + 11), "--xlen", str(xlen), "--compressed",
                        "--contexts", "4", "--records", str(a.records), "--depth", "6", "--dwarf", str(v)],
                       check=True)
        base = [os.path.join(d, "trace.csv"), "--elf", os.path.join(d, "prog.elf"), "--rules", "riscv"]
        name = os.path.relpath(d, a.work)
        for k, opts in enumerate(([], ["--inline"], ["--lines"], ["--inline", "--lines"],
                                  ["--inline", "--lines", "--merge-contexts"])):
            total += 1
            ok += run_case(f"{name}-o{k}", base + opts)
# -- hand-written traces: the reader's corners and the refusals --
p = os.path.join(a.work, "gen", "riscv-x64-c1-n7-d8-s0")
elf = os.path.join(p, "prog.elf")
rows = open(os.path.join(p, "trace.csv"), newline="").read().splitlines()[1:40]
recs = [r.split(",") for r in rows]               # context, cycle, pc
pc0 = recs[0][2]


def body(fmt, sep="\n"):
    return sep.join(fmt(c, y, q) for c, y, q in recs) + sep


CASES = {
    "crlf": b"context,cycle,pc\r\n" + body(lambda c, y, q: f"{c},{y},{q}", "\r\n").encode(),
    "cr": b"context,cycle,pc\r" + body(lambda c, y, q: f"{c},{y},{q}", "\r").encode(),
    "no-final-newline": ("context,cycle,pc\n" + body(lambda c, y, q: f"{c},{y},{q}").rstrip("\n")).encode(),
    "blank-lines": ("context,cycle,pc\n\n" + body(lambda c, y, q: f"{c},{y},{q}\n")).encode(),
    "quoted": ("context,cycle,pc\n" + body(lambda c, y, q: f'"{c}, ""x""\nnext",{y},"{q}"')).encode(),
    "quote-mid-field": ("context,cycle,pc\n" + body(lambda c, y, q: f'{c}"a"b,"{y}"0,{q}')).encode(),
    "eof-in-quotes": ("context,cycle,pc\n" + body(lambda c, y, q: f"{c},{y},{q}") + 'h,999999,"0x0').encode(),
    "extra-columns": ("x,context,y,cycle,pc,z\n" + body(lambda c, y, q: f"1,{c},2,{y},{q},3,4,5")).encode(),
    "duplicate-columns": ("pc,context,cycle,pc\n" + body(lambda c, y, q: f"0x7,{c},{y},{q}")).encode(),
    "duplicate-short": ("context,cycle,pc,pc\n" + body(lambda c, y, q: f"{c},{y},{q}")).encode(),
    "short-row": ("context,cycle,pc\n" + body(lambda c, y, q: f"{c},{y},{q}") + "h,5\n").encode(),
    "numbers": ("context,cycle,pc\n" + "\n".join(
        f"{c},{v},{q}" for (c, y, q), v in zip(recs, [" 10 ", "0x1_0", "0b1_0001", "0o22", "+19", "0_0_20",
                                                       "1_000", "1_001", "\t1002\r", "0X3eB"] * 4)) + "\n").encode(),
    "number-bad": b"context,cycle,pc\nh,1_,0x0\n",
    "number-old-octal": b"context,cycle,pc\nh,017,0x0\n",
    "number-unicode-digit": "context,cycle,pc\nh,٣,0x0\n".encode(),
    "number-range": b"context,cycle,pc\nh,18446744073709551616,0x0\n",
    "number-max": f"context,cycle,pc\nh,18446744073709551614,{pc0}\nh,18446744073709551615,{pc0}\n".encode(),
    "number-negative": b"context,cycle,pc\nh,-1,0x0\n",
    "number-minus-zero": f"context,cycle,pc\nh,-0,{pc0}\nh,-0x0,{pc0}\n".encode(),
    "pc-range": b"context,cycle,pc\nh,1,0x1_0000_0000_0000_0000\n",
    "order": b"context,cycle,pc\nh,5,0x0\nh,4,0x0\n",
    "lossy": b"context,cycle,pc\nh,~5,0x0\n",
    "columns": b"hart,time,addr\n0,0,0\n",
    "empty": b"",
    "blank-header": b"\ncontext,cycle,pc\n",
    "bom": "﻿context,cycle,pc\nh,1,0x0\n".encode(),
    "bad-utf8-used": b"context,cycle,pc\nh\xff\xfe,1,0x0\n",
    "bad-utf8-unused": ("context,cycle,pc,note\n" + body(lambda c, y, q: f"{c},{y},{q},") + "\n").encode()
                       .replace(b",\n", b",\xc3\x28\n"),
    "bad-utf8-header": b"cont\xffext,cycle,pc\nh,1,0x0\n",
    "utf8-context": ("context,cycle,pc\n" + body(lambda c, y, q: f"é中\U0001F600{c},{y},{q}")).encode(),
    "nul": ("context,cycle,pc\n" + body(lambda c, y, q: f"{c}\0x,{y},{q}")).encode(),
    "field-limit-ok": ("context,cycle,pc\n" + "x" * 131072 + f",1,{pc0}\n").encode(),
    "field-limit": ("context,cycle,pc\n" + "é" * 131073 + ",1,0x0\n").encode(),
    "packed": ("instance,target_cycle,fields\n" + body(
        lambda c, y, q: f'{c},{y},"pc={int(q, 16):x};warp=3;pc={int(q, 16):x};x"')).encode(),
    "packed-no-field": b"instance,target_cycle,fields\nh,1,warp=3\n",
    "packed-bad-hex": b"instance,target_cycle,fields\nh,1,pc=0xzz\n",
    "packed-cycle": ("instance,fields\n" + body(lambda c, y, q: f'{c},"cyc={int(y):x};pc={q}"')).encode(),
}
OPTS = {"packed": ["--context", "instance,warp", "--cycle", "target_cycle"],
        "packed-no-field": ["--context", "instance", "--cycle", "target_cycle"],
        "packed-bad-hex": ["--context", "instance", "--cycle", "target_cycle"],
        "packed-cycle": ["--context", "instance", "--cycle", "cyc"]}
for name, data in CASES.items():
    f = os.path.join(a.work, "csv", name + ".csv")
    os.makedirs(os.path.dirname(f), exist_ok=True)
    open(f, "wb").write(data)
    total += 1
    ok += run_case("csv-" + name, [f, "--elf", elf, "--rules", "riscv"] + OPTS.get(name, []))
# a resynchronisation (the refuse test's: from fn_0's entry into no symbol), C6 column names, two context columns
total += 3
open(os.path.join(a.work, "csv", "resync.csv"), "w").write(f"context,cycle,pc\nh,0,{pc0}\nh,1,0x7fffffff\n")
ok += run_case("resync", [os.path.join(a.work, "csv", "resync.csv"), "--elf", elf, "--rules", "riscv"])
c6 = os.path.join(a.work, "csv", "c6.csv")
open(c6, "w").write("config,target_cycle,instance,lane,kind,pc\n" +
                    "".join(f"-,{y},{c},w1,trace,{q}\n" for c, y, q in recs))
ok += run_case("c6", [c6, "--context", "instance", "--cycle", "target_cycle", "--elf", elf, "--rules", "riscv"])
ok += run_case("c6-lane", [c6, "--context", "instance,lane", "--cycle", "target_cycle", "--elf", elf,
                           "--rules", "riscv"])
# stdin, an --end-cycle before a record, a missing trace, a directory, an output that cannot be written
total += 4
std = open(os.path.join(p, "trace.csv"), "rb").read()
ok += run_case("stdin", ["-", "--elf", elf, "--rules", "riscv"], stdin=std)
ok += run_case("end-before", [os.path.join(p, "trace.csv"), "--elf", elf, "--rules", "riscv", "--end-cycle", "3"])
ok += run_case("no-trace", [os.path.join(a.work, "nonexistent.csv"), "--elf", elf, "--rules", "riscv"])
ok += run_case("dir-trace", [a.work, "--elf", elf, "--rules", "riscv"])
total += 1
ok += run_case("unwritable", [os.path.join(p, "trace.csv"), "--elf", elf, "--rules", "riscv", "--calls",
                              os.path.join(a.work, "no", "such", "dir", "k.csv")], outs=("collapsed",))
print(f"core parity: {ok} of {total} cases identical")
sys.exit(0 if ok == total else 1)
