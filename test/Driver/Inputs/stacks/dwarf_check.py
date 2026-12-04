#!/usr/bin/env python3
"""Check foldsim-stacks' DWARF reading against llvm-symbolizer, address by address.

  dwarf_check.py TOOL ELF [--step N] [--symbolizer PATH]
For every address of the ELF's executable sections (every N bytes), the tool's inlined chain (the subprogram,
then each inlined subroutine, with the location of each: a call site, or the line row for the innermost) must be
what `llvm-symbolizer --inlining --functions=linkage --no-demangle` prints (file:line; the column is not compared).
Prints each difference and a summary; exit status 1 if any address differs.
"""
import argparse
import importlib.util
import subprocess
import sys

ap = argparse.ArgumentParser()
ap.add_argument("tool")
ap.add_argument("elf")
ap.add_argument("--step", type=int, default=1)
ap.add_argument("--symbolizer", default="llvm-symbolizer", help="its llvm-nm is taken beside it")
a = ap.parse_args()
spec = importlib.util.spec_from_file_location("stacks", a.tool)
st = importlib.util.module_from_spec(spec)
spec.loader.exec_module(st)

prog = st.Program()
prog.load(a.elf)
# llvm-symbolizer names code no subprogram entry holds (assembly with line rows) from the symbol table: any of the
# symbols at the start of the tool's function there is accepted.
nm = subprocess.run([a.symbolizer.replace("llvm-symbolizer", "llvm-nm"), "--defined-only", a.elf],
                    capture_output=True, text=True, check=True).stdout
aliases = {}
for ln in nm.splitlines():
    parts = ln.split()
    if len(parts) == 3:
        aliases.setdefault(int(parts[0], 16), set()).add(parts[2])
path, etype, secs = prog.elfs[0]
dw = st.Dwarf(path, etype, secs, prog.endian, prog.elfclass)
addrs = [pc for s, e, _ in prog.text for pc in range(s, e, a.step)]
out = subprocess.run([a.symbolizer, "--obj=" + a.elf, "--inlining", "--functions=linkage", "--no-demangle"],
                     input="".join(f"0x{pc:x}\n" for pc in addrs), capture_output=True, text=True, check=True).stdout
groups = [g.split("\n") for g in out.strip("\n").split("\n\n")]
if len(groups) != len(addrs):
    sys.exit(f"llvm-symbolizer gave {len(groups)} answers for {len(addrs)} addresses")


def fl(f, ln):
    return f"{f if f is not None else '??'}:{ln}"


bad = inl = 0
for pc, g in zip(addrs, groups):
    want = [(g[k], g[k + 1].rsplit(":", 1)[0]) for k in range(0, len(g), 2)]
    r = dw.frames_at(pc)
    if r is None:
        got = [("??", "??:0")]
    else:
        u, chain, row, sub = r
        # innermost first, as llvm-symbolizer prints
        names = [dw.sub_name(d) for d in reversed(chain)] + [dw.sub_name(sub) if sub is not None else "??"]
        locs = [fl(*(row or (None, 0)))] + [fl(*dw.call_loc(u, d)) for d in reversed(chain)]
        got = list(zip(names, locs))
        inl += bool(chain)
    if (r is None or r[3] is None) and want and len(got) == len(want) and got[1:] == want[1:]:
        fi = prog.function(pc)
        if got[0][1] == want[0][1] and (want[-1][0] == "??" or fi >= 0 and want[-1][0] in aliases.get(prog.starts[fi], ())):
            got = want
    if got != want:
        bad += 1
        if bad <= 10:
            print(f"DIFFERS at 0x{pc:x}: tool {got} symbolizer {want}")
print(f"dwarf check: {len(addrs)} addresses, {inl} in inlined code, {len(addrs) - bad} agree, {bad} differ")
sys.exit(1 if bad else 0)
