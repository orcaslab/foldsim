#!/usr/bin/env python3
"""A trace through a real compiled RISC-V program, and its true stacks with inlined frames (tests of foldsim-stacks).

  walk_trace.py ELF OUTDIR [--contexts N] [--records N] [--seed S] [--start FUNC] [--indirect FUNC ...]
                [--objdump PATH] [--symbolizer PATH]
Walks the program's disassembly (llvm-objdump -M no-aliases) from FUNC (default _start) with its own call stack:
a jal/jalr that links ra or t0 is a call (an indirect one goes to one of the --indirect functions, or ends the
walk), jalr x0 through ra or t0 is a return, another indirect jump ends the walk, a branch is taken at random (a backward one at most
twice per frame), a jal x0 is followed. Each context is one walk; contexts interleave at random cycle gaps.
The reference stacks come from that walk and from llvm-symbolizer --inlining (the frames at the current pc for the
top, at the call instruction for each frame below), never from foldsim-stacks' own DWARF reading. Writes
OUTDIR/trace.csv and expect.{plain,inline,lines,both}.collapsed for no flag, --inline, --lines, both.
"""
import argparse
import os
import random
import re
import subprocess
from collections import defaultdict

ap = argparse.ArgumentParser()
ap.add_argument("elf")
ap.add_argument("out")
ap.add_argument("--contexts", type=int, default=3)
ap.add_argument("--records", type=int, default=3000)
ap.add_argument("--seed", type=int, default=1)
ap.add_argument("--start", default="_start")
ap.add_argument("--indirect", action="append", default=[],
                help="a function an indirect call may reach (repeatable; one is chosen at random per call)")
ap.add_argument("--objdump", default="llvm-objdump")
ap.add_argument("--symbolizer", default="llvm-symbolizer")
a = ap.parse_args()
rng = random.Random(a.seed)

dis = subprocess.run([a.objdump, "-d", "--no-show-raw-insn", "-M", "no-aliases", a.elf],
                     capture_output=True, text=True, check=True).stdout
ins, order, funcs, fname = {}, [], {}, None
for ln in dis.splitlines():
    m = re.match(r"^([0-9a-f]+) <(.+)>:$", ln)
    if m:
        fname = m.group(2)
        funcs[fname] = int(m.group(1), 16)
        continue
    m = re.match(r"^\s*([0-9a-f]+):\s+(\S+)\s*(.*)$", ln)
    if m and fname is not None:
        pc = int(m.group(1), 16)
        ins[pc] = (m.group(2), m.group(3), fname)
        order.append(pc)
nxt = {p: q for p, q in zip(order, order[1:])}
func_of = {pc: v[2] for pc, v in ins.items()}


def target(ops):
    m = re.search(r"0x([0-9a-f]+)", ops)
    return int(m.group(1), 16) if m else None


def regs(ops):
    return [r.strip() for r in ops.split(",")]


def step(pc, w):
    """(next pc, action) for the instruction at pc; action: call, ret, None."""
    mn, ops, f = ins[pc]
    if mn in ("jal", "c.jal"):
        rd = "ra" if mn == "c.jal" else regs(ops)[0]
        t = target(ops)
        if rd in ("ra", "t0") and t in ins:
            return t, "call"
        if rd == "zero" and t is not None and t in ins:
            if t <= pc:
                w["back"][pc] += 1
                if w["back"][pc] > 2:
                    w["back"][pc] = 0
                    return nxt.get(pc), None
            return t, None
        return nxt.get(pc), None
    if mn in ("jalr", "c.jalr", "c.jr"):
        r = regs(ops)
        if mn == "c.jr" and r[0] in ("ra", "t0") or mn == "jalr" and r[0] == "zero" and re.search(r"\((ra|t0)\)", ops):
            return None, "ret"
        if mn == "c.jalr" or mn == "jalr" and r[0] in ("ra", "t0"):
            if not a.indirect:
                return None, "stop"                # an indirect call, no --indirect target: the walk ends
            return funcs[rng.choice(a.indirect)], "call"
        return None, "stop"                        # an indirect jump: target unknown, the walk ends
    if mn.startswith("b") or mn in ("c.beqz", "c.bnez"):
        t = target(ops)
        if t is not None and t in ins and ins[t][2] == f and rng.random() < 0.4:
            if t <= pc:
                w["back"][pc] += 1
                if w["back"][pc] > 2:
                    w["back"][pc] = 0
                    return nxt.get(pc), None
            return t, None
        return nxt.get(pc), None
    if mn == "c.j":
        t = target(ops)
        if t is not None and t <= pc:
            w["back"][pc] += 1
            if w["back"][pc] > 2:
                w["back"][pc] = 0
                return nxt.get(pc), None
        return t, None
    return nxt.get(pc), None


start = funcs[a.start]
walks = [dict(pc=start, stack=[], frames=[start], cycle=rng.randint(0, 9), back=defaultdict(int), n=0, done=False)
         for _ in range(a.contexts)]
trace, states = [], []                       # states: (context, cycle, (pc of each frame's site...))
while not all(w["done"] for w in walks):
    k = rng.choice([i for i, w in enumerate(walks) if not w["done"]])
    w = walks[k]
    pc = w["pc"]
    trace.append((f"ctx{k}", w["cycle"], pc))
    sites = [s for s, _ in w["stack"]] + [pc]
    states.append((f"ctx{k}", w["cycle"], tuple(func_of[s] for s in sites), tuple(sites)))
    w["n"] += 1
    npc, act = step(pc, w)
    if act == "call":
        w["stack"].append((pc, nxt.get(pc)))
    elif act == "stop":
        w["done"] = True
        continue
    elif act == "ret":
        if not w["stack"]:
            w["done"] = True
            continue
        npc = w["stack"].pop()[1]
    if npc is None or npc not in ins or w["n"] >= a.records:
        w["done"] = True
        continue
    w["pc"] = npc
    w["cycle"] += rng.choice((1, 1, 1, 2, 3, 9))

pcs = sorted({p for _, _, _, sites in states for p in sites})
out = subprocess.run([a.symbolizer, "--obj=" + a.elf, "--inlining", "--functions=linkage", "--no-demangle"],
                     input="".join(f"0x{p:x}\n" for p in pcs), capture_output=True, text=True, check=True).stdout
sym = {}
for p, g in zip(pcs, out.strip("\n").split("\n\n")):
    ls = g.split("\n")
    sym[p] = [(ls[i], ls[i + 1].rsplit(":", 1)[0]) for i in range(0, len(ls), 2)]   # innermost first


def labels(fn, p, inline, lines):
    fr = sym[p]
    if fr[-1][0] == "??":                       # no subroutine entry: no inlined frames
        return [fn + (f" ({fr[0][1]})" if lines else "")]
    if not inline:
        return [fn + (f" ({fr[0][1]})" if lines else "")]
    outer = list(reversed(fr))
    out = [fn + (f" ({outer[0][1]})" if lines else "")]
    for nm, loc in outer[1:]:
        out.append(nm + " [inline]" + (f" ({loc})" if lines else ""))
    return out


os.makedirs(a.out, exist_ok=True)
with open(os.path.join(a.out, "trace.csv"), "w") as f:
    f.write("context,cycle,pc\n")
    for c, cyc, pc in trace:
        f.write(f"{c},{cyc},0x{pc:x}\n")
last = {}
for mode, inline, lines in (("plain", 0, 0), ("inline", 1, 0), ("lines", 0, 1), ("both", 1, 1)):
    agg, prev = defaultdict(int), {}
    for c, cyc, fns, sites in states:
        if c in prev:
            pcyc, key = prev[c]
            agg[key] += cyc - pcyc
        key = ";".join([c] + [lab for fn, p in zip(fns, sites) for lab in labels(fn, p, inline, lines)])
        prev[c] = (cyc, key)
    for c, (pcyc, key) in prev.items():
        agg[key] += 1
    with open(os.path.join(a.out, f"expect.{mode}.collapsed"), "w") as f:
        for k in sorted(agg):
            if agg[k]:
                f.write(f"{k} {agg[k]}\n")
print(f"walk: {len(trace)} records, {a.contexts} contexts, {len(pcs)} distinct pcs, "
      f"max depth {max(len(s) for _, _, s, _ in states)}")
