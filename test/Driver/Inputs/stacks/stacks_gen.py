#!/usr/bin/env python3
"""Random RISC-V programs, their ELF, an execution trace and the true call stacks (tests of foldsim-stacks).

The program is random: functions of random straight-line code, conditional branches inside the function, calls
and tail calls in every RISC-V form (jal/jalr with link x1 or x5, c.jal on RV32, c.jalr, c.j, c.jr, auipc+jalr)
and returns (jalr x0 via x1 or x5, c.jr ra). Some functions are bare labels with no size. An executor runs it
with its own call stack, for several contexts interleaved, with random stall gaps between records, and writes the
reference: the collapsed stacks and the call list that foldsim-stacks must reproduce exactly. The reference comes
from the executor's stack, never from decoding instructions.

  stacks_gen.py OUTDIR --seed S --xlen 32|64 [--compressed] [--contexts N] [--records N] [--depth D]
                [--no-tail] [--no-recursion] [--dwarf 4|5]
writes OUTDIR/prog.elf, trace.csv, expect.collapsed, expect.calls.csv; with --dwarf the ELF has DWARF (random
inlined subroutines and line rows over each function's code) and expect.{inline,lines,both}.collapsed are the true
stacks with --inline, --lines and both.
"""

import argparse
import bisect
import csv
import os
import random
import struct
from collections import defaultdict

ZERO, RA, T0, T1 = 0, 1, 5, 6


# ---- encodings -----------------------------------------------------------------------------------------------
def i_type(op, rd, f3, rs1, imm):
    return ((imm & 0xFFF) << 20) | (rs1 << 15) | (f3 << 12) | (rd << 7) | op


def jal(rd, off):
    o = off & 0x1FFFFF
    imm = ((o >> 20) & 1) << 31 | ((o >> 1) & 0x3FF) << 21 | ((o >> 11) & 1) << 20 | ((o >> 12) & 0xFF) << 12
    return imm | (rd << 7) | 0x6F


def jalr(rd, rs1, imm=0):
    return i_type(0x67, rd, 0, rs1, imm)


def addi(rd, rs1, imm):
    return i_type(0x13, rd, 0, rs1, imm)


def auipc(rd, imm20):
    return ((imm20 & 0xFFFFF) << 12) | (rd << 7) | 0x17


def beq(rs1, rs2, off):
    o = off & 0x1FFF
    return (((o >> 12) & 1) << 31 | ((o >> 5) & 0x3F) << 25 | rs2 << 20 | rs1 << 15 | 0 << 12 |
            ((o >> 1) & 0xF) << 8 | ((o >> 11) & 1) << 7 | 0x63)


def cj_imm(off):
    o = off & 0xFFF
    return (((o >> 11) & 1) << 12 | ((o >> 4) & 1) << 11 | ((o >> 8) & 3) << 9 | ((o >> 10) & 1) << 8 |
            ((o >> 6) & 1) << 7 | ((o >> 7) & 1) << 6 | ((o >> 1) & 7) << 3 | ((o >> 5) & 1) << 2)


def c_j(off):
    return (5 << 13) | cj_imm(off) | 1


def c_jal(off):        # RV32 only
    return (1 << 13) | cj_imm(off) | 1


def c_jr(rs1):
    return (4 << 13) | (0 << 12) | (rs1 << 7) | 2


def c_jalr(rs1):
    return (4 << 13) | (1 << 12) | (rs1 << 7) | 2


def c_nop():
    return 0x0001


# ---- the random program -------------------------------------------------------------------------------------
# An op is (kind, size, form, arg): kind in nop, branch (arg: skip target slot or loop-back slot), call (arg:
# callee), tail (arg: callee), ret, spin (function 0's endless loop to its start).
def make_program(rng, nfuncs, compressed, xlen, tail, recursion):
    funcs = []
    for f in range(nfuncs):
        ops = []
        for _ in range(rng.randint(1, 4)):
            ops.append(("nop", None))
        nsites = rng.randint(0, 3)
        for _ in range(nsites):
            callee = rng.randrange(1, nfuncs) if nfuncs > 1 else 0
            if not recursion and callee == f:
                callee = (f % (nfuncs - 1)) + 1 if nfuncs > 2 else None
            if callee is None or callee == 0:
                continue
            ops.append(("guard", None))          # a branch that skips the call at the depth limit
            ops.append(("call", callee))
            for _ in range(rng.randint(0, 2)):
                ops.append(("nop", None))
        if rng.random() < 0.3:
            ops.append(("loop", None))           # a branch back to the start, taken a few times
        if f == 0:
            ops.append(("spin", None))
        elif tail and rng.random() < 0.35 and nfuncs > 2:
            callee = rng.randrange(1, nfuncs)
            if recursion or callee != f:
                ops.append(("guard", None))
                ops.append(("tail", callee))
            ops.append(("ret", None))
        else:
            ops.append(("ret", None))
        funcs.append(ops)
    # Choose each op's form and size.
    out = []
    for f, ops in enumerate(funcs):
        link = T0 if rng.random() < 0.2 else RA     # this function is called and returns through x5 or x1
        fo = []
        for kind, arg in ops:
            if kind == "nop":
                fo.append([kind, arg, "c" if compressed and rng.random() < 0.5 else "w"])
            elif kind in ("guard", "loop"):
                fo.append([kind, arg, "w"])
            elif kind == "call":
                forms = ["jal", "auipc_jalr"] + (["c_jalr"] if compressed else []) + \
                        (["c_jal"] if compressed and xlen == 32 else [])
                fo.append([kind, arg, rng.choice(forms)])
            elif kind == "tail":
                forms = ["jal0", "auipc_jr"] + (["c_j", "c_jr"] if compressed else [])
                fo.append([kind, arg, rng.choice(forms)])
            elif kind == "ret":
                fo.append([kind, arg, "c_jr" if compressed and rng.random() < 0.5 else "w"])
            else:
                fo.append([kind, arg, "w"])
        out.append((link, fo))
    # c.jal and c.jalr link x1 only: a function called by one returns through x1.
    for link, fo in list(out):
        for kind, arg, form in fo:
            if kind == "call" and form in ("c_jal", "c_jalr"):
                out[arg] = (RA, out[arg][1])
    return out


def size_of(op):
    kind, arg, form = op
    if kind == "nop":
        return 2 if form == "c" else 4
    if kind == "call":
        return {"jal": 4, "auipc_jalr": 8, "c_jalr": 2, "c_jal": 2}[form]
    if kind == "tail":
        return {"jal0": 4, "auipc_jr": 8, "c_j": 2, "c_jr": 2}[form]
    if kind == "ret":
        return 2 if form == "c_jr" else 4
    return 4


def layout(prog, base):
    addrs, starts, a = [], [], base
    for link, ops in prog:
        starts.append(a)
        pos = []
        for op in ops:
            pos.append(a)
            a += size_of(op)
        addrs.append(pos)
        if a % 4:
            a += 2                                  # pad: keeps the next function word aligned (a c.nop)
    return starts, addrs, a


def encode(prog, starts, addrs, end, base, xlen):
    text = bytearray()
    for f, (link, ops) in enumerate(prog):
        for k, op in enumerate(ops):
            kind, arg, form = op
            pc = addrs[f][k]
            assert len(text) == pc - base
            words = []
            if kind == "nop":
                words = [(c_nop(), 2)] if form == "c" else [(addi(ZERO, ZERO, 0), 4)]
            elif kind in ("guard",):
                words = [(beq(T1, ZERO, size_of(op) + size_of(ops[k + 1])), 4)]
            elif kind == "loop":
                words = [(beq(T1, ZERO, starts[f] - pc), 4)]
            elif kind == "spin":
                words = [(jal(ZERO, starts[f] - pc), 4)]
            elif kind == "call":
                lk = prog[arg][0]
                tgt = starts[arg]
                if form == "jal":
                    words = [(jal(lk, tgt - pc), 4)]
                elif form == "auipc_jalr":
                    words = [(auipc(T1, 0), 4), (jalr(lk, T1, 0), 4)]
                elif form == "c_jalr":
                    words = [(c_jalr(T1), 2)]          # links x1 only
                else:
                    words = [(c_jal(tgt - pc), 2)]      # links x1 only
            elif kind == "tail":
                tgt = starts[arg]
                words = {"jal0": [(jal(ZERO, tgt - pc), 4)], "auipc_jr": [(auipc(T1, 0), 4), (jalr(ZERO, T1), 4)],
                         "c_j": [(c_j(tgt - pc), 2)], "c_jr": [(c_jr(T1), 2)]}[form]
            elif kind == "ret":
                words = [(c_jr(RA), 2)] if form == "c_jr" else [(jalr(ZERO, link, 0), 4)]
            for w, n in words:
                text += w.to_bytes(n, "little")
        while len(text) < (starts[f + 1] if f + 1 < len(starts) else end) - base:
            text += c_nop().to_bytes(2, "little")
    return bytes(text)


# ---- the ELF ----------------------------------------------------------------------------------------------------
def write_elf(path, xlen, base, text, syms, extra=()):
    """syms: (name, addr, size, is_func); extra: (name, bytes) of further sections (DWARF)."""
    e = "<"
    shstr = bytearray(b"\0.text\0.symtab\0.strtab\0.shstrtab\0")
    extra_names = []
    for nm, _ in extra:
        extra_names.append(len(shstr))
        shstr += nm.encode() + b"\0"
    shstr = bytes(shstr)
    strtab = bytearray(b"\0")
    entries = [b"\0" * (16 if xlen == 32 else 24)]
    for nm, addr, sz, is_func in syms:
        off = len(strtab)
        strtab += nm.encode() + b"\0"
        info = (1 << 4) | (2 if is_func else 0)     # STB_GLOBAL, STT_FUNC or STT_NOTYPE
        if xlen == 32:
            entries.append(struct.pack(e + "IIIBBH", off, addr, sz, info, 0, 1))
        else:
            entries.append(struct.pack(e + "IBBHQQ", off, info, 0, 1, addr, sz))
    symtab = b"".join(entries)
    ehsize = 52 if xlen == 32 else 64
    shentsize = 40 if xlen == 32 else 64
    body = bytearray()
    offs = {}
    for name, blob in (("text", text), ("symtab", symtab), ("strtab", bytes(strtab)), ("shstrtab", shstr)) + \
            tuple((nm, b) for nm, b in extra):
        while (ehsize + len(body)) % 8:
            body += b"\0"
        offs[name] = ehsize + len(body)
        body += blob
    while (ehsize + len(body)) % 8:
        body += b"\0"
    shoff = ehsize + len(body)

    def sh(name, typ, flags, addr, off, size, link, info, align, entsize):
        if xlen == 32:
            return struct.pack(e + "IIIIIIIIII", name, typ, flags, addr, off, size, link, info, align, entsize)
        return struct.pack(e + "IIQQQQIIQQ", name, typ, flags, addr, off, size, link, info, align, entsize)

    shdrs = sh(0, 0, 0, 0, 0, 0, 0, 0, 0, 0)
    shdrs += sh(1, 1, 0x6, base, offs["text"], len(text), 0, 0, 4, 0)
    shdrs += sh(7, 2, 0, 0, offs["symtab"], len(symtab), 3, 1, 8, 16 if xlen == 32 else 24)
    shdrs += sh(15, 3, 0, 0, offs["strtab"], len(strtab), 0, 0, 1, 0)
    shdrs += sh(23, 3, 0, 0, offs["shstrtab"], len(shstr), 0, 0, 1, 0)
    for (nm, b), no in zip(extra, extra_names):
        shdrs += sh(no, 1, 0, 0, offs[nm], len(b), 0, 0, 1, 0)
    nsec = 5 + len(extra)
    ident = b"\x7fELF" + bytes([1 if xlen == 32 else 2, 1, 1]) + b"\0" * 9
    if xlen == 32:
        hdr = ident + struct.pack(e + "HHIIIIIHHHHHH", 2, 243, 1, base, 0, shoff, 0, ehsize, 0, 0, shentsize, nsec, 4)
    else:
        hdr = ident + struct.pack(e + "HHIQQQIHHHHHH", 2, 243, 1, base, 0, shoff, 0, ehsize, 0, 0, shentsize, nsec, 4)
    with open(path, "wb") as f:
        f.write(hdr + bytes(body) + shdrs)


# ---- DWARF (--dwarf 4|5): inlined subroutines, lexical blocks, two units and a line table, with the truth --------
# The truth (which inlined subroutines hold each op, each op's line row) is the generator's own; the DWARF bytes
# only encode it. Version 5 uses the index forms (strx1, addrx, rnglistx with the unit's bases, the name before
# the bases in the unit entry), line_strp paths, implicit_const; version 4 strp, addr, .debug_ranges with base
# address entries. Some inlined subroutines have two address ranges with a gap that stays in the parent, some sit
# in a lexical block; inline names repeat across functions; one has a linkage name, one reaches its name through
# DW_AT_specification.
POOL = ["fold_a", "fold_b", "fold_c", "mix", "fold_e", "fold_f"]
LINKAGE = {"mix": "_ZN4fold3mixEii"}           # the name the tool must show (linkage first, as llvm-symbolizer)
FILES = [("a.c", 0), ("h.h", 1), ("/abs/x.c", 0)]   # (name, directory: 0 the compilation directory, 1 "inc")
COMP_DIR = "/work"


def file_path(fi):
    nm, di = FILES[fi]
    return nm if nm.startswith("/") else COMP_DIR + "/" + ("inc/" if di == 1 else "") + nm


def uleb(v):
    out = bytearray()
    while True:
        b = v & 0x7F
        v >>= 7
        out.append(b | (0x80 if v else 0))
        if not v:
            return bytes(out)


def sleb(v):
    out = bytearray()
    while True:
        b = v & 0x7F
        v >>= 7
        done = (v == 0 and not b & 0x40) or (v == -1 and b & 0x40)
        out.append(b | (0 if done else 0x80))
        if done:
            return bytes(out)


def make_regions(rng, nops):
    """Nested inline regions over op indices: dict(name, ranges [(lo, hi)], call (file, line), parent, block)."""
    regs = []

    def build(lo, hi, parent, depth):
        k = lo
        while k < hi and depth < 3:
            if rng.random() < 0.45:
                a = rng.randrange(k, hi)
                b = rng.randrange(a + 1, hi + 1)
                r = dict(name=rng.choice(POOL), parent=parent, call=(rng.randrange(len(FILES)), rng.randint(1, 300)),
                         block=rng.random() < 0.3)
                if b - a >= 3 and rng.random() < 0.4:
                    g = rng.randrange(a + 1, b - 1)
                    r["ranges"] = [(a, g), (g + 1, b)]
                else:
                    r["ranges"] = [(a, b)]
                regs.append(r)
                idx = len(regs) - 1
                for x, y in r["ranges"]:
                    build(x, y, idx, depth + 1)
                k = b
            else:
                k += rng.randint(1, 3)
    build(0, nops, None, 0)
    return regs


def make_dwarf(rng, version, xlen, starts, addrs, end):
    """(sections, regions per function, rows per function: [(file, line)] per op)."""
    asz = 4 if xlen == 32 else 8
    nf = len(starts)
    fend = [starts[f + 1] if f + 1 < nf else end for f in range(nf)]
    regions = [make_regions(rng, len(addrs[f])) for f in range(nf)]
    rows = [[(rng.choice((0, 0, 1, 2)), rng.randint(1, 400)) for _ in addrs[f]] for f in range(nf)]

    def op_lo(f, i):
        return addrs[f][i]

    def op_hi(f, i):
        return addrs[f][i + 1] if i + 1 < len(addrs[f]) else fend[f]

    units = [list(range(nf))] if nf < 4 else [list(range(nf // 2)), list(range(nf // 2, nf))]
    v5 = version == 5
    info, line, rng4, rng5 = bytearray(), bytearray(), bytearray(), bytearray()
    dstr, dlstr, stroffs, daddr = bytearray(), bytearray(), bytearray(), bytearray()
    strtab, lstrtab = {}, {}

    def sp(s):            # .debug_str offset
        if s not in strtab:
            strtab[s] = len(dstr)
            dstr.extend(s.encode() + b"\0")
        return strtab[s]

    def lsp(s):
        if s not in lstrtab:
            lstrtab[s] = len(dlstr)
            dlstr.extend(s.encode() + b"\0")
        return lstrtab[s]

    # Abbreviations (one table, codes per version).
    A_ADDR = (0x1B,) if v5 else (0x01,)
    A_STR = 0x25 if v5 else 0x0E
    ab = bytearray()

    def abbrev(code, tag, children, specs):
        ab.extend(uleb(code) + uleb(tag) + bytes([children]))
        for spec in specs:
            ab.extend(uleb(spec[0]) + uleb(spec[1]))
            if spec[1] == 0x21:
                ab.extend(sleb(spec[2]))
        ab.extend(b"\0\0")

    cu_specs = [(0x03, A_STR), (0x1B, A_STR), (0x11, A_ADDR[0]), (0x12, 0x06), (0x10, 0x17)]
    if v5:
        cu_specs += [(0x72, 0x17), (0x73, 0x17), (0x74, 0x17)]
    abbrev(1, 0x11, 1, cu_specs)
    abbrev(2, 0x2E, 0, [(0x03, A_STR), (0x20, 0x0B)])
    abbrev(3, 0x2E, 0, [(0x6E, A_STR), (0x03, A_STR), (0x20, 0x0B)])
    abbrev(4, 0x2E, 0, [(0x03, A_STR), (0x3C, 0x19)])
    abbrev(5, 0x2E, 0, [(0x47, 0x13), (0x20, 0x0B)])
    abbrev(6, 0x2E, 1, [(0x03, A_STR), (0x11, A_ADDR[0]), (0x12, 0x06)])
    abbrev(7, 0x1D, 1, [(0x31, 0x13), (0x11, A_ADDR[0]), (0x12, 0x06), (0x58, 0x0B), (0x59, 0x0F)])
    abbrev(8, 0x1D, 1, [(0x31, 0x13), (0x55, 0x17), (0x58, 0x0B), (0x59, 0x0F)])
    abbrev(9, 0x0B, 1, [(0x11, A_ADDR[0]), (0x12, 0x06)])
    abbrev(10, 0x1D, 1, [(0x31, 0x13), (0x55, 0x23), (0x58, 0x0B), (0x59, 0x0F)])
    abbrev(11, 0x24, 0, [(0x03, A_STR), (0x3E, 0x0B), (0x0B, 0x21 if v5 else 0x0B, 4)])
    abbrev(12, 0x34, 0, [(0x03, A_STR), (0x02, 0x18)])
    ab.extend(b"\0")

    for ui, funcs in enumerate(units):
        lo, hi = starts[funcs[0]], fend[funcs[-1]]
        # -- the line program --
        stmt = len(line)
        hdr = bytearray()
        hdr += bytes([1, 1, 1, (-5) & 0xFF, 14, 13]) + bytes([0, 1, 1, 1, 1, 0, 0, 0, 1, 0, 0, 1])
        if v5:
            hdr += bytes([1]) + uleb(1) + uleb(0x1F)
            hdr += uleb(2) + struct.pack("<I", lsp(COMP_DIR)) + struct.pack("<I", lsp("inc"))
            hdr += bytes([2]) + uleb(1) + uleb(0x1F) + uleb(2) + uleb(0x0F)
            hdr += uleb(len(FILES))
            for nm, di in FILES:
                hdr += struct.pack("<I", lsp(nm)) + uleb(di)
        else:
            hdr += b"inc\0\0"
            for nm, di in FILES:
                hdr += nm.encode() + b"\0" + uleb(di) + uleb(0) + uleb(0)
            hdr += b"\0"
        fidx = (lambda fi: fi) if v5 else (lambda fi: fi + 1)
        prog = bytearray(b"\0" + uleb(1 + asz) + b"\2" + lo.to_bytes(asz, "little"))
        cur_a, cur_f, cur_l = lo, 1, 1
        for f in funcs:
            for i in range(len(addrs[f])):
                a = op_lo(f, i)
                emit = [rows[f][i]]
                if rng.random() < 0.15:                 # an earlier row at the same address: the last one counts
                    emit.insert(0, (rng.randrange(len(FILES)), rng.randint(1, 400)))
                for fi, ln in emit:
                    if fidx(fi) != cur_f:
                        prog += b"\4" + uleb(fidx(fi))
                        cur_f = fidx(fi)
                    dl, da = ln - cur_l, a - cur_a
                    op = (dl + 5) + 14 * da + 13
                    if -5 <= dl < 9 and 0 <= op <= 255 and rng.random() < 0.5:
                        prog += bytes([op])                 # a special opcode
                    else:
                        if da:
                            prog += b"\2" + uleb(da)
                        if dl:
                            prog += b"\3" + sleb(dl)
                        prog += b"\1"
                    cur_a, cur_l = a, ln
        prog += b"\2" + uleb(hi - cur_a) + b"\0\1\1"
        if v5:
            body = struct.pack("<HBB", 5, asz, 0) + struct.pack("<I", len(hdr)) + hdr + prog
        else:
            body = struct.pack("<H", 4) + struct.pack("<I", len(hdr)) + hdr + prog
        line += struct.pack("<I", len(body)) + body
        # -- the unit --
        if v5:
            str_base = len(stroffs) + 8
            soff = []

            def S(s):
                soff.append(sp(s))
                return bytes([len(soff) - 1])
            addr_base = len(daddr) + 8
            atab = []

            def AD(x):
                atab.append(x)
                return uleb(len(atab) - 1)
            rl_base = len(rng5) + 12
            rlists = []                              # rnglistx lists: bytes each
        else:
            def S(s):
                return struct.pack("<I", sp(s))

            def AD(x):
                return x.to_bytes(asz, "little")
        die = bytearray()
        cu_off = len(info)
        hsize = 12 if v5 else 11
        die += uleb(1) + S(f"unit{ui}.c") + S(COMP_DIR) + AD(lo) + struct.pack("<I", hi - lo) + struct.pack("<I", stmt)
        if v5:
            die += struct.pack("<III", str_base, addr_base, rl_base)
        abstract = {}
        die += uleb(11) + S("int") + bytes([5]) + (b"" if v5 else bytes([4]))
        die += uleb(12) + S("noise") + uleb(3) + b"\x91\x7c\x06"
        for nm in POOL:
            abstract[nm] = cu_off + hsize + len(die)
            if nm in LINKAGE:
                die += uleb(3) + S(LINKAGE[nm]) + S(nm) + bytes([1])
            elif nm == "fold_f":
                decl = cu_off + hsize + len(die)
                die += uleb(4) + S(nm)
                abstract[nm] = cu_off + hsize + len(die)
                die += uleb(5) + struct.pack("<I", decl - cu_off) + bytes([1])
            else:
                die += uleb(2) + S(nm) + bytes([1])

        def ranges_attr(rs, allow_x):
            """DW_AT_ranges value (abbrev code, bytes) for [(lo, hi)] addresses."""
            if v5:
                lst = bytearray()
                for a, b in rs:
                    k = rng.randrange(3)
                    if k == 0:
                        lst += b"\4" + uleb(a - lo) + uleb(b - lo)
                    elif k == 1:
                        lst += b"\3" + AD(a) + uleb(b - a)
                    else:
                        lst += b"\6" + a.to_bytes(asz, "little") + b.to_bytes(asz, "little")
                lst += b"\0"
                if allow_x and rng.random() < 0.5:
                    rlists.append(bytes(lst))
                    return 10, uleb(len(rlists) - 1)
                rlists.append(bytes(lst))
                return 8, ("SECOFF", len(rlists) - 1)
            off = len(rng4)
            if rng.random() < 0.5:
                rng4.extend((2 ** (8 * asz) - 1).to_bytes(asz, "little") + lo.to_bytes(asz, "little"))
            for a, b in rs:
                rng4.extend((a - lo).to_bytes(asz, "little") + (b - lo).to_bytes(asz, "little"))
            rng4.extend(b"\0" * (2 * asz))
            return 8, struct.pack("<I", off)

        fixups = []                                   # (position in die, list index): rnglist offsets in v5

        def emit_region(f, regs, idx):
            nonlocal die
            r = regs[idx]
            rs = [(op_lo(f, x), op_hi(f, y - 1)) for x, y in r["ranges"]]
            nblk = 0
            if r["block"]:
                die += uleb(9) + AD(rs[0][0]) + struct.pack("<I", rs[-1][1] - rs[0][0])
                nblk = 1
            ao = struct.pack("<I", abstract[r["name"]] - cu_off)
            cf, cl = fidx(r["call"][0]), r["call"][1]
            if len(rs) == 1:
                die += uleb(7) + ao + AD(rs[0][0]) + struct.pack("<I", rs[0][1] - rs[0][0])
            else:
                code, val = ranges_attr(rs, True)
                die += uleb(code) + ao
                if isinstance(val, tuple):
                    fixups.append((len(die), val[1]))
                    die += b"\0\0\0\0"
                else:
                    die += val
            die += bytes([cf]) + uleb(cl)
            for k, c in enumerate(regs):
                if c["parent"] == idx:
                    emit_region(f, regs, k)
            die += b"\0" * (1 + nblk)

        for f in funcs:
            die += uleb(6) + S(f"fn_{f}") + AD(starts[f]) + struct.pack("<I", fend[f] - starts[f])
            for k, r in enumerate(regions[f]):
                if r["parent"] is None:
                    emit_region(f, regions[f], k)
            die += b"\0"
        die += b"\0"
        if v5:
            n = len(rlists)
            offs, blob = [], bytearray()
            for lst in rlists:
                offs.append(4 * n + len(blob))
                blob += lst
            for pos, li in fixups:
                die[pos:pos + 4] = struct.pack("<I", rl_base + offs[li])
            body = struct.pack("<HBBI", 5, asz, 0, n) + b"".join(struct.pack("<I", o) for o in offs) + blob
            rng5 += struct.pack("<I", len(body)) + body
            body = struct.pack("<HH", 5, 0) + b"".join(struct.pack("<I", o) for o in soff)
            stroffs += struct.pack("<I", len(body)) + body
            body = struct.pack("<HBB", 5, asz, 0) + b"".join(x.to_bytes(asz, "little") for x in atab)
            daddr += struct.pack("<I", len(body)) + body
            hdr = struct.pack("<HBBI", 5, 1, asz, 0)
        else:
            hdr = struct.pack("<HIB", 4, 0, asz)
        info += struct.pack("<I", len(hdr) + len(die)) + hdr + die
    secs = [(".debug_info", bytes(info)), (".debug_abbrev", bytes(ab)), (".debug_line", bytes(line)),
            (".debug_str", bytes(dstr))]
    if v5:
        secs += [(".debug_line_str", bytes(dlstr)), (".debug_str_offsets", bytes(stroffs)),
                 (".debug_addr", bytes(daddr)), (".debug_rnglists", bytes(rng5))]
    else:
        secs += [(".debug_ranges", bytes(rng4))]
    return secs, regions, rows


def frame_labels(f, pc, addrs, names, regions, rows, inline, lines):
    """The true labels of one stack level: function f at pc."""
    i = bisect.bisect_right(addrs[f], pc) - 1
    chain = [r for r in regions[f] if any(x <= i < y for x, y in r["ranges"])]   # outermost first

    def loc(fl):
        return f" ({file_path(fl[0])}:{fl[1]})" if lines else ""
    if not inline:
        return [names[f] + loc(rows[f][i])]
    out = [names[f] + loc(chain[0]["call"] if chain else rows[f][i])]
    for k, r in enumerate(chain):
        nm = LINKAGE.get(r["name"], r["name"])
        out.append(nm + " [inline]" + loc(chain[k + 1]["call"] if k + 1 < len(chain) else rows[f][i]))
    return out


# ---- execution ---------------------------------------------------------------------------------------------------
def site_pc(prog, addrs, f, rk):
    """The pc of the instruction that made the call returning to op rk of f (the jalr of an auipc+jalr)."""
    kind, arg, form = prog[f][1][rk - 1]
    return addrs[f][rk - 1] + (4 if form == "auipc_jalr" else 0)


def execute(rng, prog, starts, addrs, names, contexts, records, depth):
    """Run each context; returns the trace records and the reference collapsed stacks and calls."""
    state = {}
    for c in range(contexts):
        state[c] = dict(f=0, k=0, stack=[], frames=[(0, None)], cycle=rng.randint(0, 5), loops=defaultdict(int),
                        last=None, n=0)
    trace, collapsed, calls = [], defaultdict(int), []
    live = list(range(contexts))
    while live:
        c = rng.choice(live)
        s = state[c]
        f, k = s["f"], s["k"]
        pc = addrs[f][k]
        sites = tuple(site_pc(prog, addrs, g, rk) for g, rk in s["stack"])
        stack_now = tuple(zip((fr[0] for fr in s["frames"]), sites + (pc,)))
        cyc = s["cycle"]
        if s["last"] is not None:
            lc, ls = s["last"]
            collapsed[(c, ls)] += cyc - lc
        # Opened frames record their enter cycle at their first record.
        if s["frames"][-1][1] is None:
            s["frames"][-1] = (s["frames"][-1][0], cyc)
        trace.append((f"ctx{c}", cyc, pc))
        s["n"] += 1
        kind, arg, form = prog[f][1][k]
        nk = k + 1
        if form in ("auipc_jalr", "auipc_jr"):     # two instructions: the auipc, then the jalr makes the jump
            cyc2 = cyc + rng.choice((1, 1, 2, 5))
            collapsed[(c, stack_now)] += cyc2 - cyc
            trace.append((f"ctx{c}", cyc2, pc + 4))
            s["n"] += 1
            cyc = cyc2
            stack_now = stack_now[:-1] + ((stack_now[-1][0], pc + 4),)
        if kind == "guard":
            nxt = prog[f][1][k + 1]
            stop = s["n"] >= records
            if nxt[0] == "call" and (len(s["frames"]) > depth or stop):
                nk = k + 2
            if nxt[0] == "tail" and (rng.random() < 0.5 or stop):
                nk = k + 2
        elif kind == "loop":
            if s["loops"][(f, len(s["frames"]))] < 2 and rng.random() < 0.5 and s["n"] < records:
                s["loops"][(f, len(s["frames"]))] += 1
                nk = 0
            else:
                s["loops"][(f, len(s["frames"]))] = 0
        elif kind == "spin":
            nk = 0
            if s["n"] >= records:
                s["last"] = (cyc, stack_now)
                live.remove(c)
                s["cycle"] = cyc
                continue
        elif kind == "call":
            s["stack"].append((f, k + 1))
            s["frames"].append((arg, None))
            f, nk = arg, 0
        elif kind == "tail":
            if arg != f:                         # a jump to its own entry is a loop, not a new call
                g, t0 = s["frames"].pop()
                s["pending_exit"] = (g, len(s["frames"]), t0)
                s["frames"].append((arg, None))
            f, nk = arg, 0
        elif kind == "ret":
            g, t0 = s["frames"].pop()
            s["pending_exit"] = (g, len(s["frames"]), t0)
            f, nk = s["stack"].pop()
        s["last"] = (cyc, stack_now)
        s["cycle"] = cyc + rng.choice((1, 1, 1, 2, 3, 7, 40))
        # The frame that just closed exits at the next record's cycle.
        if "pending_exit" in s:
            g, d, t0 = s.pop("pending_exit")
            calls.append((f"ctx{c}", names[g], d, t0, s["cycle"], 1))
        s["f"], s["k"] = f, nk
    end = {}
    for c, s in state.items():
        lc, ls = s["last"]
        collapsed[(c, ls)] += 1
        end[c] = lc + 1
        while s["frames"]:
            g, t0 = s["frames"].pop()
            calls.append((f"ctx{c}", names[g], len(s["frames"]), t0, lc + 1, 0))
    return trace, collapsed, calls


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("outdir")
    ap.add_argument("--seed", type=int, required=True)
    ap.add_argument("--xlen", type=int, choices=(32, 64), required=True)
    ap.add_argument("--compressed", action="store_true")
    ap.add_argument("--contexts", type=int, default=1)
    ap.add_argument("--records", type=int, default=2000)
    ap.add_argument("--depth", type=int, default=6)
    ap.add_argument("--funcs", type=int, default=0, help="number of functions (default: random 2..24)")
    ap.add_argument("--no-tail", action="store_true")
    ap.add_argument("--no-recursion", action="store_true")
    ap.add_argument("--dwarf", type=int, choices=(4, 5),
                    help="add DWARF of this version (inlined subroutines, line table) and write "
                         "expect.{inline,lines,both}.collapsed")
    a = ap.parse_args()
    rng = random.Random(a.seed)
    nf = a.funcs or rng.randint(2, 24)
    prog = make_program(rng, nf, a.compressed, a.xlen, not a.no_tail, not a.no_recursion)
    base = 0x80000000 if a.xlen == 32 else 0x1_0000_0000
    starts, addrs, end = layout(prog, base)
    text = encode(prog, starts, addrs, end, base, a.xlen)
    names = [f"fn_{i}" for i in range(nf)]
    syms = []
    for i in range(nf):
        size_known = rng.random() < 0.8
        sz = (starts[i + 1] if i + 1 < nf else end) - starts[i]
        syms.append((names[i], starts[i], sz if size_known else 0, size_known))
    rng.shuffle(syms)
    os.makedirs(a.outdir, exist_ok=True)
    extra, regions, rows = (), None, None
    if a.dwarf:
        extra, regions, rows = make_dwarf(random.Random(a.seed * 7919 + a.dwarf), a.dwarf, a.xlen, starts, addrs, end)
    write_elf(os.path.join(a.outdir, "prog.elf"), a.xlen, base, text, syms, extra)
    trace, collapsed, calls = execute(rng, prog, starts, addrs, names, a.contexts, a.records, a.depth)
    with open(os.path.join(a.outdir, "trace.csv"), "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["context", "cycle", "pc"])
        for cname, cyc, pc in trace:
            w.writerow([cname, cyc, hex(pc)])
    modes = [("collapsed", None)]
    if a.dwarf:
        modes += [("inline.collapsed", (1, 0)), ("lines.collapsed", (0, 1)), ("both.collapsed", (1, 1))]
    for fname, mode in modes:
        agg = defaultdict(int)
        for (c, st), n in collapsed.items():
            if n:
                if mode is None:
                    labs = [names[i] for i, _ in st]
                else:
                    labs = [lab for i, pc in st for lab in frame_labels(i, pc, addrs, names, regions, rows, *mode)]
                agg[";".join([f"ctx{c}"] + labs)] += n
        with open(os.path.join(a.outdir, "expect." + fname), "w") as f:
            for k in sorted(agg):
                f.write(f"{k} {agg[k]}\n")
    with open(os.path.join(a.outdir, "expect.calls.csv"), "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["context", "function", "depth", "enter_cycle", "exit_cycle", "cycles", "closed"])
        for r in sorted(calls, key=lambda r: (r[0], r[3], r[2])):
            w.writerow([r[0], r[1], r[2], r[3], r[4], r[4] - r[3], r[5]])


if __name__ == "__main__":
    main()
