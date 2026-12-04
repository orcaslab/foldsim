#!/usr/bin/env python3
"""The RV32 program that Driver/Inputs/trace_stacks's call machine walks, as an ELF (tests of foldsim_profile_stacks.py
on a decoded C6 trace), and a check of the stacks against the trace itself.

  trace_stacks_elf.py elf OUT.elf
  trace_stacks_elf.py check TRACE.csv FUNCTIONS.csv
check: by construction every entry to f or g is a call (nothing else jumps to their first address) and main is
entered once per context and after each reset; so per context the calls of f and g in FUNCTIONS.csv (from the
stacks tool) must equal the trace's records at f's and g's first address, and the inclusive cycles of the outermost
frame (main) the context's cycles from its first record to its last + 1. Prints CHECK OK or the first difference.
"""
import csv
import os
import sys
from collections import Counter

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "stacks"))
from stacks_gen import ZERO, RA, T1, jal, jalr, addi, beq, write_elf  # noqa: E402

BASE = 0x1000
MAIN, F, G, END = 0x1000, 0x1018, 0x1028, 0x1038


def program():
    w = [addi(ZERO, ZERO, 0), beq(T1, ZERO, 8), jal(RA, F - 0x1008), beq(T1, ZERO, 8), jal(RA, G - 0x1010),
         jal(ZERO, MAIN - 0x1014),                                       # main
         addi(ZERO, ZERO, 0), beq(T1, ZERO, 8), jal(RA, G - 0x1020), jalr(ZERO, RA, 0),     # f
         addi(ZERO, ZERO, 0), beq(T1, ZERO, 8), jal(RA, G - 0x1030), jalr(ZERO, RA, 0)]     # g
    return b"".join(x.to_bytes(4, "little") for x in w)


def fields(row):
    return {k: int(v, 16) for k, v in (p.split("=", 1) for p in row["fields"].split(";"))}


def check(trace, functions):
    entries, first, last = Counter(), {}, {}
    for row in csv.DictReader(open(trace)):
        ctx, t, pc = row["instance"], int(row["target_cycle"]), fields(row)["pc"]
        first.setdefault(ctx, t)
        last[ctx] = t
        if pc in (F, G):
            entries[(ctx, "f" if pc == F else "g")] += 1
    got = {(r["context"], r["function"]): r for r in csv.DictReader(open(functions))}
    n = 0
    for ctx in sorted(first):
        for fn in ("f", "g"):
            calls = int(got[(ctx, fn)]["calls"]) if (ctx, fn) in got else 0
            if calls != entries[(ctx, fn)]:
                sys.exit(f"DIFFERS {ctx} {fn}: stacks {calls} calls, trace {entries[(ctx, fn)]} entries")
            n += calls
        incl = int(got[(ctx, "main")]["inclusive_cycles"])
        if incl != last[ctx] + 1 - first[ctx]:
            sys.exit(f"DIFFERS {ctx} main: inclusive {incl}, trace {first[ctx]}..{last[ctx]}")
    print(f"CHECK OK {len(first)} contexts, {n} calls of f and g")


if __name__ == "__main__":
    if sys.argv[1] == "elf":
        write_elf(sys.argv[2], 32, BASE, program(),
                  [("main", MAIN, F - MAIN, True), ("f", F, G - F, True), ("g", G, END - G, True)])
    else:
        check(sys.argv[2], sys.argv[3])
