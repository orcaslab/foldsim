#!/usr/bin/env python3
"""foldsim_profile_stacks.py (foldsim-stacks): call stacks and flame graphs from instruction traces, for any ELF program.

A trace is a stream of (context, cycle, pc) records: one record per committed instruction, where the context
names who executed it (a hart, a GPU warp, a thread block: any string). Each context gets its own call stack.
Every target cycle between two records of a context is charged to the stack that held after the first of them,
so the profile is cycle-exact: a sample every cycle, not a statistical one.

Function names come from the ELF symbol table (one or more ELF files, each at its link addresses). Calls and
returns are recognised by one of two rule sets, chosen by the user:
  --rules riscv   decode the instruction that made each control transfer (RV32/RV64, with the compressed
                  forms), using the RISC-V return-address hints: a jal/jalr that writes a link register
                  (x1 or x5) is a call, a jalr that reads a link register and writes none is a return, any
                  other jump that leaves its function is a tail call. Exact for recursion and tail calls.
  --rules entry   for any ISA: a transfer to a function's first address is a call, a transfer into the middle
                  of a function that is on the stack returns to it, anything else that leaves the function
                  replaces the top of the stack (a tail call). Recursion shows as one frame.
A jump that stays inside one function (a loop, including a jump to its own first address) is never a new call:
the stack is the same either way, and a self tail call cannot be told from a loop.
A transfer the rules do not explain (a trap, a longjmp, code with no symbol) resynchronises the stack: it pops
to the function if it is on the stack, else pushes it. Every resynchronisation is counted and reported, never
hidden.

Inlined frames and source lines come from the ELF's DWARF, only when asked for:
  --inline        each frame is followed by the functions inlined at its pc, outermost first, named
                  "name [inline]": the DW_TAG_inlined_subroutine entries of .debug_info whose address ranges
                  hold the pc (the innermost entry holding it and its inlined ancestors, as llvm-symbolizer
                  --inlining finds them). A frame's pc is the current pc for the innermost frame and the pc of
                  its call instruction for every frame below.
  --lines         each frame gets its source location " (file:line)": the line table's row for the pc, or for
                  a frame with a function inlined into it, the call_file:call_line of that inlined call.
Without them the frames come from the symbol table alone (the summary says so). Either flag refuses by name an
ELF set with no .debug_info. A pc outside every DWARF unit keeps its symbol-table frame; such records are counted.

Outputs (any of them):
  --collapsed FILE   one line per distinct stack, "context;outer;...;inner cycles" (FlameGraph's input format)
  --calls FILE       CSV of every call: context, function, depth, enter cycle, exit cycle, cycles, closed
  --functions FILE   CSV per (context, function): calls, inclusive cycles, exclusive cycles (with --inline or
                     --lines: per frame name, inlined ones included; calls counts real calls only)
  --svg FILE         a self-contained flame graph
Trace input: CSV with a header naming the columns context, cycle, pc (pc in hex with 0x, or decimal); other
column names with --context (one or more columns, joined with /), --cycle and --pc, so a decoded C6 trace reads
as it is (e.g. --context instance,warp --cycle target_cycle). A column `fields` ("name=hex;name=hex", as
foldsim_trace.py decode writes a record's fields) supplies any of them that is no column: --pc pc reads the field
pc. A cycle known only modulo the tick (`~T`, a trace decoded --lossy) is refused by name. Cycles and pcs are
0..2^64-1; a value outside, a value that is not UTF-8, or a row too short for a needed column is refused by name.

--core python (the default) runs this script's own reconstruction, the reference. --core compiled runs the
compiled core foldsim_profile_stacks_core installed beside this script (built with FOLDSIM_PROFILE=ON); its
outputs are byte-identical, and a missing core is refused by name. The ELF and DWARF are always read here.
"""

import argparse
import bisect
import csv
import heapq
import io
import os
import struct
import subprocess
import sys
import tempfile
import zlib
from collections import defaultdict

EM_RISCV = 243
SHT_SYMTAB = 2
SHF_EXECINSTR = 0x4
SHF_COMPRESSED = 0x800
STT_NOTYPE, STT_FUNC = 0, 2
SHN_UNDEF = 0
ET_REL = 1
NO_SYMBOL = "[no symbol]"
CORE = "foldsim_profile_stacks_core"


class ElfError(Exception):
    pass


class Program:
    """The functions and the executable bytes of one or more ELF files."""

    def __init__(self):
        self.starts, self.ends, self.names = [], [], []
        self.text = []          # (start, end, bytes) of executable sections
        self.machine = None
        self.elfclass = None
        self.elfs = []          # (path, e_type, {section name: (flags, bytes)}) of the debug sections

    def load(self, path):
        with open(path, "rb") as f:
            data = f.read()
        if data[:4] != b"\x7fELF":
            raise ElfError(f"{path}: not an ELF file")
        cls, enc = data[4], data[5]
        if cls not in (1, 2) or enc not in (1, 2):
            raise ElfError(f"{path}: unknown ELF class {cls} or data encoding {enc}")
        e = "<" if enc == 1 else ">"
        if cls == 1:
            (etype, machine, _, _, _, shoff, _, _, _, _, shentsize, shnum, shstrndx) = struct.unpack_from(
                e + "HHIIIIIHHHHHH", data, 16)
        else:
            (etype, machine, _, _, _, shoff, _, _, _, _, shentsize, shnum, shstrndx) = struct.unpack_from(
                e + "HHIQQQIHHHHHH", data, 16)
        if self.machine is not None and (machine, cls) != (self.machine, self.elfclass):
            raise ElfError(f"{path}: machine {machine} class {cls} differs from the first ELF's "
                           f"({self.machine}, {self.elfclass})")
        self.machine, self.elfclass, self.endian = machine, cls, e
        sections = []
        for i in range(shnum):
            off = shoff + i * shentsize
            if cls == 1:
                name, typ, flags, addr, offset, size, link, _, _, entsize = struct.unpack_from(
                    e + "IIIIIIIIII", data, off)
            else:
                name, typ, flags, addr, offset, size, link, _, _, entsize = struct.unpack_from(
                    e + "IIQQQQIIQQ", data, off)
            sections.append((name, typ, flags, addr, offset, size, link, entsize))
        debug = {}
        if shstrndx < len(sections):
            shstr = sections[shstrndx][4]
            for (name, typ, flags, _, offset, size, _, _) in sections:
                nm = data[shstr + name:data.index(b"\0", shstr + name)].decode("utf-8", "replace")
                if nm.startswith((".debug_", ".zdebug_")) and typ != 8:
                    debug[nm] = (flags, data[offset:offset + size])
        self.elfs.append((path, etype, debug))
        for (_, typ, flags, addr, offset, size, _, _) in sections:
            if flags & SHF_EXECINSTR and typ != 8 and size:      # 8: SHT_NOBITS
                self.text.append((addr, addr + size, data[offset:offset + size]))
        funcs = {}
        for (_, typ, _, _, offset, size, link, entsize) in sections:
            if typ != SHT_SYMTAB:
                continue
            stroff = sections[link][4]
            for k in range(size // entsize):
                so = offset + k * entsize
                if cls == 1:
                    st_name, value, sz, info, _, shndx = struct.unpack_from(e + "IIIBBH", data, so)
                else:
                    st_name, info, _, shndx, value, sz = struct.unpack_from(e + "IBBHQQ", data, so)
                styp = info & 0xF
                if shndx == SHN_UNDEF or styp not in (STT_FUNC, STT_NOTYPE):
                    continue
                if not self._in_text(value):
                    continue
                end = data.index(b"\0", stroff + st_name)
                nm = data[stroff + st_name:end].decode("utf-8", "replace")
                if not nm or nm.startswith((".L", "$")) or (styp == STT_NOTYPE and sz == 0 and
                                                           nm in ("_start_text",)):
                    continue
                # A sized function symbol wins over a label at the same address.
                prev = funcs.get(value)
                if prev is None or (prev[1] == 0 and sz):
                    funcs[value] = (nm, sz)
        for addr, (nm, sz) in funcs.items():
            self.starts.append(addr)
            self.ends.append(addr + sz if sz else None)
            self.names.append(nm)
        order = sorted(range(len(self.starts)), key=lambda i: self.starts[i])
        self.starts = [self.starts[i] for i in order]
        self.ends = [self.ends[i] for i in order]
        self.names = [self.names[i].replace(";", ":") for i in order]
        # A label with no size ends at the next symbol.
        for i in range(len(self.starts)):
            if self.ends[i] is None:
                self.ends[i] = self.starts[i + 1] if i + 1 < len(self.starts) else self._text_end(self.starts[i])
        self.text.sort()

    def _in_text(self, addr):
        return any(s <= addr < e for s, e, _ in self.text)

    def _text_end(self, addr):
        for s, e, _ in self.text:
            if s <= addr < e:
                return e
        return addr + 1

    def function(self, pc):
        """(index, name) of the function holding pc; index -1 if none."""
        i = bisect.bisect_right(self.starts, pc) - 1
        if i >= 0 and pc < self.ends[i]:
            return i
        return -1

    def name(self, i):
        return self.names[i] if i >= 0 else NO_SYMBOL

    def is_entry(self, i, pc):
        return i >= 0 and self.starts[i] == pc

    def fetch(self, pc, n):
        for s, e, b in self.text:
            if s <= pc and pc + n <= e:
                return b[pc - s:pc - s + n]
        return None


# ---- DWARF: inlined subroutines and line rows ----------------------------------------------------------------
class DwarfError(Exception):
    pass


DW_TAG_compile_unit, DW_TAG_partial_unit = 0x11, 0x3C
DW_TAG_subprogram, DW_TAG_inlined_subroutine = 0x2E, 0x1D
DW_AT_name, DW_AT_low_pc, DW_AT_high_pc, DW_AT_stmt_list, DW_AT_comp_dir = 0x03, 0x11, 0x12, 0x10, 0x1B
DW_AT_abstract_origin, DW_AT_specification, DW_AT_ranges = 0x31, 0x47, 0x55
DW_AT_call_file, DW_AT_call_line, DW_AT_linkage_name, DW_AT_MIPS_linkage_name = 0x58, 0x59, 0x6E, 0x2007
DW_AT_str_offsets_base, DW_AT_addr_base, DW_AT_rnglists_base = 0x72, 0x73, 0x74
WANTED = {DW_AT_name, DW_AT_low_pc, DW_AT_high_pc, DW_AT_stmt_list, DW_AT_comp_dir, DW_AT_abstract_origin,
          DW_AT_specification, DW_AT_ranges, DW_AT_call_file, DW_AT_call_line, DW_AT_linkage_name,
          DW_AT_MIPS_linkage_name, DW_AT_str_offsets_base, DW_AT_addr_base, DW_AT_rnglists_base}
# Form classes of the raw values: a plain value, or one to resolve through the unit's bases.
ADDR, ADDRX, STRX, RNGX, REF, STR, CONST, SECOFF = range(8)


class Reader:
    __slots__ = ("d", "p", "e")

    def __init__(self, data, pos, endian):
        self.d, self.p, self.e = data, pos, endian

    def u(self, n):
        v = int.from_bytes(self.d[self.p:self.p + n], "little" if self.e == "<" else "big")
        if self.p + n > len(self.d):
            raise DwarfError("a section ends inside a value")
        self.p += n
        return v

    def uleb(self):
        v = shift = 0
        d = self.d
        while True:
            b = d[self.p]
            self.p += 1
            v |= (b & 0x7F) << shift
            shift += 7
            if b < 0x80:
                return v

    def sleb(self):
        v = shift = 0
        while True:
            b = self.d[self.p]
            self.p += 1
            v |= (b & 0x7F) << shift
            shift += 7
            if b < 0x80:
                return v - (1 << shift) if b & 0x40 else v

    def cstr(self):
        end = self.d.index(b"\0", self.p)
        s = self.d[self.p:end].decode("utf-8", "replace")
        self.p = end + 1
        return s


def _join(*parts):
    """llvm::sys::path::append (POSIX): empty parts skipped, one '/' between."""
    out = ""
    for c in parts:
        if not c:
            continue
        if out and not out.endswith("/") and not c.startswith("/"):
            out += "/"
        out += c
    return out


class Unit:
    __slots__ = ("off", "version", "offsize", "asize", "dies", "cu", "bases", "comp_dir", "lines", "subs",
                 "ranges")


class Dwarf:
    """The inlined-subroutine tree and the line tables of one ELF's DWARF (versions 2 to 5, DWARF32 and DWARF64),
    looked up as llvm-symbolizer --inlining does: a pc's unit is the first (lowest offset) whose ranges hold it;
    in it, the innermost subroutine entry whose ranges hold the pc (the last in pre-order) and its inlined
    ancestors up to the subprogram; the line row is the last row of the unit's sequence holding the pc whose
    address is <= pc. Split DWARF, supplementary (dwz) files and VLIW line tables are refused by name."""

    def __init__(self, path, etype, secs, endian, elfclass):
        self.path, self.e = path, endian
        if etype == ET_REL:
            raise DwarfError(f"{path} is a relocatable object: its debug sections need relocation; link it first")
        self.sec = {}
        for nm, (flags, b) in secs.items():
            if nm.startswith(".zdebug_"):
                if b[:4] != b"ZLIB":
                    raise DwarfError(f"{path}: {nm}: compressed without the ZLIB header")
                self.sec[".debug_" + nm[8:]] = zlib.decompress(b[12:])
            elif flags & SHF_COMPRESSED:
                ctype = int.from_bytes(b[:4], "little" if endian == "<" else "big")
                hdr = 12 if elfclass == 1 else 24
                if ctype != 1:
                    raise DwarfError(f"{path}: {nm}: compression type {ctype} (only zlib, 1, is read)")
                self.sec[nm] = zlib.decompress(b[hdr:])
            else:
                self.sec[nm] = b
        self.units = []
        self.die_unit = {}          # die offset -> unit
        self._parse_info()
        for u in self.units:
            self._unit_lines(u)

    def s(self, name):
        return self.sec.get(name, b"")

    # -- .debug_info --
    def _abbrevs(self, off):
        r = Reader(self.s(".debug_abbrev"), off, self.e)
        tab = {}
        while True:
            code = r.uleb()
            if code == 0:
                return tab
            tag = r.uleb()
            children = r.u(1)
            specs = []
            while True:
                at, form = r.uleb(), r.uleb()
                if at == 0 and form == 0:
                    break
                ic = r.sleb() if form == 0x21 else None
                specs.append((at, form, ic))
            tab[code] = (tag, children, specs)

    def _form(self, r, form, u, ic):
        """(class, value) of one attribute value, or None for a value no lookup needs."""
        os_, asz = u.offsize, u.asize
        if form == 0x01:
            return ADDR, r.u(asz)
        if form in (0x0B, 0x05, 0x06, 0x07):
            return CONST, r.u({0x0B: 1, 0x05: 2, 0x06: 4, 0x07: 8}[form])
        if form == 0x0D:
            return CONST, r.sleb()
        if form == 0x0F:
            return CONST, r.uleb()
        if form == 0x21:
            return CONST, ic
        if form == 0x1E:
            r.p += 16
            return None
        if form == 0x08:
            return STR, r.cstr()
        if form == 0x0E:
            return STR, self._cstr(".debug_str", r.u(os_))
        if form == 0x1F:
            return STR, self._cstr(".debug_line_str", r.u(os_))
        if form == 0x1A:
            return STRX, r.uleb()
        if form in (0x25, 0x26, 0x27, 0x28):
            return STRX, r.u(form - 0x24)
        if form == 0x1B:
            return ADDRX, r.uleb()
        if form in (0x29, 0x2A, 0x2B, 0x2C):
            return ADDRX, r.u(form - 0x28)
        if form in (0x11, 0x12, 0x13, 0x14):
            return REF, u.off + r.u({0x11: 1, 0x12: 2, 0x13: 4, 0x14: 8}[form])
        if form == 0x15:
            return REF, u.off + r.uleb()
        if form == 0x10:
            return REF, r.u(asz if u.version == 2 else os_)
        if form == 0x17:
            return SECOFF, r.u(os_)
        if form == 0x23:
            return RNGX, r.uleb()
        if form == 0x22:
            r.uleb()
            return None
        if form == 0x0C:
            r.p += 1
            return None
        if form == 0x19:
            return CONST, 1
        if form in (0x0A, 0x03, 0x04, 0x09, 0x18):
            n = r.u(1) if form == 0x0A else r.u(2) if form == 0x03 else r.u(4) if form == 0x04 else r.uleb()
            r.p += n
            return None
        if form == 0x20:
            r.p += 8
            return None
        if form == 0x16:
            return self._form(r, r.uleb(), u, ic)
        if form in (0x1C, 0x1D, 0x24, 0x1F20, 0x1F21):
            raise DwarfError(f"{self.path}: DWARF form 0x{form:x} refers to a supplementary (dwz) file, "
                             "which is not read")
        if form in (0x1F01, 0x1F02):
            raise DwarfError(f"{self.path}: DWARF form 0x{form:x} is split DWARF (.dwo), which is not read")
        raise DwarfError(f"{self.path}: unknown DWARF form 0x{form:x}")

    def _cstr(self, sec, off):
        d = self.s(sec)
        if off >= len(d):
            raise DwarfError(f"{self.path}: string offset {off} past the end of {sec}")
        return d[off:d.index(b"\0", off)].decode("utf-8", "replace")

    def _parse_info(self):
        info = self.s(".debug_info")
        off = 0
        while off < len(info):
            r = Reader(info, off, self.e)
            length, offsize = r.u(4), 4
            if length == 0xFFFFFFFF:
                length, offsize = r.u(8), 8
            elif length >= 0xFFFFFFF0:
                raise DwarfError(f"{self.path}: .debug_info unit at {off}: reserved length 0x{length:x}")
            end = r.p + length
            version = r.u(2)
            if not 2 <= version <= 5:
                raise DwarfError(f"{self.path}: .debug_info unit at {off}: DWARF version {version} (2 to 5 are read)")
            if version >= 5:
                ut, asz, aoff = r.u(1), r.u(1), r.u(offsize)
                if ut in (2, 6):                        # type units: no code
                    off = end
                    continue
                if ut in (4, 5):
                    raise DwarfError(f"{self.path}: .debug_info unit at {off} is split DWARF (a skeleton or .dwo "
                                     "unit), which is not read")
                if ut not in (1, 3):
                    raise DwarfError(f"{self.path}: .debug_info unit at {off}: unknown unit type {ut}")
            else:
                aoff, asz = r.u(offsize), r.u(1)
            u = Unit()
            u.off, u.version, u.offsize, u.asize = off, version, offsize, asz
            u.dies, u.subs, u.ranges, u.lines, u.comp_dir = {}, [], [], None, ""
            abbrevs = self._abbrevs(aoff)
            parents = []
            order = []
            while r.p < end:
                doff = r.p
                code = r.uleb()
                if code == 0:
                    if parents:
                        parents.pop()
                    continue
                if code not in abbrevs:
                    raise DwarfError(f"{self.path}: .debug_info at {doff}: unknown abbreviation {code}")
                tag, children, specs = abbrevs[code]
                attrs = {}
                for at, form, ic in specs:
                    v = self._form(r, form, u, ic)
                    if at in WANTED and v is not None:
                        attrs[at] = v
                parent = parents[-1] if parents else None
                u.dies[doff] = (tag, attrs, parent)
                self.die_unit[doff] = u
                order.append(doff)
                if children:
                    parents.append(doff)
            u.cu = order[0] if order else None
            cu_attrs = u.dies[u.cu][1] if order else {}
            if order and u.dies[u.cu][0] not in (DW_TAG_compile_unit, DW_TAG_partial_unit):
                raise DwarfError(f"{self.path}: .debug_info unit at {off} starts with tag 0x{u.dies[u.cu][0]:x}")
            u.bases = {}
            for at in (DW_AT_str_offsets_base, DW_AT_addr_base, DW_AT_rnglists_base):
                if at in cu_attrs:
                    u.bases[at] = cu_attrs[at][1]
            u.comp_dir = self.string(u, cu_attrs.get(DW_AT_comp_dir)) or ""
            self.units.append(u)
            # Subroutine entries with addresses, in pre-order.
            for doff in order:
                tag, attrs, _ = u.dies[doff]
                if tag in (DW_TAG_subprogram, DW_TAG_inlined_subroutine):
                    rs = self.die_ranges(u, attrs)
                    if rs:
                        u.subs.append((doff, rs))
            u.ranges = self.die_ranges(u, cu_attrs) if order else []
            if not u.ranges:
                u.ranges = [rg for _, rs in u.subs for rg in rs]
            off = end

    def string(self, u, v):
        if v is None:
            return None
        cls, x = v
        if cls == STR:
            return x
        if cls == STRX:
            if DW_AT_str_offsets_base not in u.bases:
                raise DwarfError(f"{self.path}: unit at {u.off}: a string index with no DW_AT_str_offsets_base")
            r = Reader(self.s(".debug_str_offsets"), u.bases[DW_AT_str_offsets_base] + x * u.offsize, self.e)
            return self._cstr(".debug_str", r.u(u.offsize))
        return None

    def address(self, u, v):
        cls, x = v
        if cls == ADDR:
            return x
        if cls == ADDRX:
            if DW_AT_addr_base not in u.bases:
                raise DwarfError(f"{self.path}: unit at {u.off}: an address index with no DW_AT_addr_base")
            return Reader(self.s(".debug_addr"), u.bases[DW_AT_addr_base] + x * u.asize, self.e).u(u.asize)
        return None

    def die_ranges(self, u, attrs):
        """[(lo, hi)] of a DIE, empty ranges dropped."""
        out = []
        if DW_AT_low_pc in attrs and DW_AT_high_pc in attrs:
            lo = self.address(u, attrs[DW_AT_low_pc])
            hv = attrs[DW_AT_high_pc]
            hi = self.address(u, hv) if hv[0] in (ADDR, ADDRX) else lo + hv[1]
            if lo is not None and hi is not None and lo < hi:
                out.append((lo, hi))
        if DW_AT_ranges in attrs:
            out += self._ranges(u, attrs[DW_AT_ranges])
        return out

    def _base(self, u):
        a = u.dies[u.cu][1] if u.cu is not None else {}
        return self.address(u, a[DW_AT_low_pc]) if DW_AT_low_pc in a else 0

    def _ranges(self, u, v):
        cls, x = v
        out = []
        mask = (1 << (8 * u.asize)) - 1
        if u.version < 5:
            r = Reader(self.s(".debug_ranges"), x, self.e)
            base = self._base(u)
            while True:
                lo, hi = r.u(u.asize), r.u(u.asize)
                if lo == 0 and hi == 0:
                    return out
                if lo == mask:
                    base = hi
                    continue
                if base + lo < base + hi:
                    out.append((base + lo, base + hi))
        sec = self.s(".debug_rnglists")
        if cls == RNGX:
            if DW_AT_rnglists_base not in u.bases:
                raise DwarfError(f"{self.path}: unit at {u.off}: a range list index with no DW_AT_rnglists_base")
            b = u.bases[DW_AT_rnglists_base]
            off = b + Reader(sec, b + x * u.offsize, self.e).u(u.offsize)
        else:
            off = x
        r = Reader(sec, off, self.e)
        base = self._base(u)
        addrx = (lambda i: self.address(u, (ADDRX, i)))
        while True:
            k = r.u(1)
            if k == 0:
                return out
            if k == 1:
                base = addrx(r.uleb())
                continue
            if k == 5:
                base = r.u(u.asize)
                continue
            if k == 2:
                lo, hi = addrx(r.uleb()), addrx(r.uleb())
            elif k == 3:
                lo = addrx(r.uleb())
                hi = lo + r.uleb()
            elif k == 4:
                a, b = r.uleb(), r.uleb()
                lo, hi = base + a, base + b
            elif k == 6:
                lo, hi = r.u(u.asize), r.u(u.asize)
            elif k == 7:
                lo = r.u(u.asize)
                hi = lo + r.uleb()
            else:
                raise DwarfError(f"{self.path}: .debug_rnglists at {r.p - 1}: unknown entry kind {k}")
            if lo < hi:
                out.append((lo, hi))

    # -- names (DWARFDie::getSubroutineName with linkage names) --
    def _find(self, doff, ats):
        seen, work = set(), [doff]
        while work:
            d = work.pop()
            if d in seen or d not in self.die_unit:
                continue
            seen.add(d)
            u = self.die_unit[d]
            attrs = u.dies[d][1]
            for at in ats:
                if at in attrs:
                    return u, attrs[at]
            for at in (DW_AT_abstract_origin, DW_AT_specification):
                if at in attrs and attrs[at][0] == REF:
                    work.append(attrs[at][1])
        return None, None

    def sub_name(self, doff):
        u, v = self._find(doff, (DW_AT_MIPS_linkage_name, DW_AT_linkage_name))
        if v is None:
            u, v = self._find(doff, (DW_AT_name,))
        s = self.string(u, v) if v is not None else None
        return s if s is not None else "??"

    # -- .debug_line --
    def _unit_lines(self, u):
        attrs = u.dies[u.cu][1] if u.cu is not None else {}
        if DW_AT_stmt_list not in attrs:
            return
        sec = self.s(".debug_line")
        off = attrs[DW_AT_stmt_list][1]
        if off >= len(sec):
            raise DwarfError(f"{self.path}: unit at {u.off}: DW_AT_stmt_list {off} past the end of .debug_line")
        r = Reader(sec, off, self.e)
        length, os_ = r.u(4), 4
        if length == 0xFFFFFFFF:
            length, os_ = r.u(8), 8
        end = r.p + length
        version = r.u(2)
        if not 2 <= version <= 5:
            raise DwarfError(f"{self.path}: .debug_line at {off}: version {version} (2 to 5 are read)")
        asz = u.asize
        if version >= 5:
            asz = r.u(1)
            r.u(1)
        hlen = r.u(os_)
        prog = r.p + hlen
        min_inst = r.u(1)
        max_ops = r.u(1) if version >= 4 else 1
        if max_ops != 1:
            raise DwarfError(f"{self.path}: .debug_line at {off}: a VLIW line table (maximum_operations_per_"
                             f"instruction {max_ops}), which is not read")
        default_stmt = r.u(1)
        line_base = r.u(1)
        line_base -= 256 if line_base >= 128 else 0
        line_range = r.u(1)
        opcode_base = r.u(1)
        std_len = [0] + [r.u(1) for _ in range(opcode_base - 1)]
        dirs, files = [], []
        if version >= 5:
            def entries():
                fmt = [(r.uleb(), r.uleb()) for _ in range(r.u(1))]
                out = []
                for _ in range(r.uleb()):
                    ent = {}
                    for ct, form in fmt:
                        v = self._lform(r, form, u, os_)
                        ent[ct] = v
                    out.append(ent)
                return out
            dirs = [e.get(1, "") or "" for e in entries()]
            files = [(f.get(1, "") or "", f.get(2, 0) or 0) for f in entries()]
        else:
            while True:
                d = r.cstr()
                if not d:
                    break
                dirs.append(d)
            while True:
                nm = r.cstr()
                if not nm:
                    break
                di = r.uleb()
                r.uleb()
                r.uleb()
                files.append((nm, di))
        r.p = prog
        rows, seqs = [], []

        def reset():
            return dict(addr=0, file=1, line=1)
        st = reset()
        first = 0
        while r.p < end:
            op = r.u(1)
            if op >= opcode_base:
                adj = op - opcode_base
                st["addr"] += (adj // line_range) * min_inst
                st["line"] += line_base + adj % line_range
                rows.append((st["addr"], st["file"], st["line"]))
            elif op == 0:
                n = r.uleb()
                nxt = r.p + n
                sub = r.u(1) if n else 0
                if sub == 1:
                    rows.append((st["addr"], st["file"], st["line"]))
                    seq = rows[first:]
                    if seq and seq[0][0] < seq[-1][0]:
                        seqs.append((seq[0][0], seq[-1][0], seq[:-1]))
                    first = len(rows)
                    st = reset()
                elif sub == 2:
                    st["addr"] = r.u(n - 1)
                elif sub == 3 and version < 5:
                    files.append((r.cstr(), r.uleb()))
                r.p = nxt
            elif op == 1:
                rows.append((st["addr"], st["file"], st["line"]))
            elif op == 2:
                st["addr"] += r.uleb() * min_inst
            elif op == 3:
                st["line"] += r.sleb()
            elif op == 4:
                st["file"] = r.uleb()
            elif op in (5, 12):
                r.uleb()
            elif op == 8:
                st["addr"] += ((255 - opcode_base) // line_range) * min_inst
            elif op == 9:
                st["addr"] += r.u(2)
            elif op in (6, 7, 10, 11):
                pass
            else:
                for _ in range(std_len[op]):
                    r.uleb()
        mask = (1 << (8 * asz)) - 1
        seqs = [(lo & mask, hi & mask, [(a & mask, f, ln) for a, f, ln in rs]) for lo, hi, rs in seqs]
        seqs.sort(key=lambda s: s[1])                   # by high pc (LLVM's orderByHighPC)
        u.lines = dict(version=version, dirs=dirs, files=files, seqs=seqs, highs=[s[1] for s in seqs])

    def _lform(self, r, form, u, os_):
        if form == 0x08:
            return r.cstr()
        if form == 0x1F:
            return self._cstr(".debug_line_str", r.u(os_))
        if form == 0x0E:
            return self._cstr(".debug_str", r.u(os_))
        if form in (0x1A, 0x25, 0x26, 0x27, 0x28):
            return self.string(u, (STRX, r.uleb() if form == 0x1A else r.u(form - 0x24)))
        if form == 0x0F:
            return r.uleb()
        if form in (0x0B, 0x05, 0x06, 0x07):
            return r.u({0x0B: 1, 0x05: 2, 0x06: 4, 0x07: 8}[form])
        if form == 0x1E:
            r.p += 16
            return None
        if form == 0x09:
            r.p += r.uleb()
            return None
        raise DwarfError(f"{self.path}: .debug_line: unknown form 0x{form:x} in an entry format")

    def file_name(self, u, idx):
        """The file's path as llvm-symbolizer prints it (absolute: with the include and compilation directories)."""
        lt = u.lines
        if lt is None:
            return None
        v = lt["version"]
        if v >= 5:
            if idx >= len(lt["files"]):
                return None
            nm, di = lt["files"][idx]
        else:
            if idx == 0 or idx > len(lt["files"]):
                return None
            nm, di = lt["files"][idx - 1]
        if nm.startswith("/"):
            return nm
        inc = ""
        if v >= 5:
            if di < len(lt["dirs"]):
                inc = lt["dirs"][di]
        elif 0 < di <= len(lt["dirs"]):
            inc = lt["dirs"][di - 1]
        comp = u.comp_dir if (v < 5 or di != 0) and u.comp_dir and not inc.startswith("/") else ""
        return _join(comp, inc, nm)

    def line_at(self, u, pc):
        """(file, line) of the unit's row for pc, or None."""
        lt = u.lines
        if lt is None:
            return None
        i = bisect.bisect_right(lt["highs"], pc)
        if i == len(lt["seqs"]):
            return None
        lo, hi, rows = lt["seqs"][i]
        if not lo <= pc < hi:
            return None
        k = bisect.bisect_right(rows, (pc, float("inf"), 0), 1) - 1
        _, f, ln = rows[k]
        return self.file_name(u, f), ln

    # -- the address maps --
    def boundaries(self, with_lines):
        pts = set()
        for u in self.units:
            for lo, hi in u.ranges:
                pts.update((lo, hi))
            for _, rs in u.subs:
                for lo, hi in rs:
                    pts.update((lo, hi))
            if with_lines and u.lines:
                for lo, hi, rows in u.lines["seqs"]:
                    pts.add(hi)
                    pts.update(a for a, _, _ in rows)
        return pts

    @staticmethod
    def _sweep(items):
        """items: (lo, hi, rank, value): the elementary intervals [(lo, hi, value)] where the item of the highest
        rank holding them wins."""
        ev = sorted({p for lo, hi, _, _ in items for p in (lo, hi)})
        starts = sorted(items)
        out, heap, k = [], [], 0
        for a, b in zip(ev, ev[1:]):
            while k < len(starts) and starts[k][0] <= a:
                lo, hi, rank, val = starts[k]
                heapq.heappush(heap, (-rank, hi, val))
                k += 1
            # Lazy deletion: an item that ended at or before a leaves when it reaches the top.
            while heap and heap[0][1] <= a:
                heapq.heappop(heap)
            if heap:
                out.append((a, b, heap[0][2]))
        return out

    def maps(self):
        """(unit map, {unit off: subroutine map}) as sorted [(lo, hi, value)] elementary intervals."""
        if hasattr(self, "_maps"):
            return self._maps
        items = [(lo, hi, -k, k) for k, u in enumerate(self.units) for lo, hi in u.ranges]
        umap = self._sweep(items)
        smaps = {}
        for k, u in enumerate(self.units):
            items = [(lo, hi, rank, doff) for rank, (doff, rs) in enumerate(u.subs) for lo, hi in rs]
            smaps[k] = self._sweep(items)
        self._maps = (umap, smaps)
        return self._maps

    @staticmethod
    def _at(m, pc):
        i = bisect.bisect_right(m, (pc, float("inf"), 0)) - 1
        if i >= 0 and m[i][0] <= pc < m[i][1]:
            return m[i][2]
        return None

    def frames_at(self, pc):
        """None if no unit holds pc, else (unit, [inlined DIE offsets, outermost first], line row or None,
        the subprogram DIE offset or None)."""
        umap, smaps = self.maps()
        k = self._at(umap, pc)
        if k is None:
            return None
        u = self.units[k]
        chain = []
        d = self._at(smaps[k], pc)
        while d is not None:
            tag, _, parent = u.dies[d]
            if tag == DW_TAG_subprogram:
                break
            if tag == DW_TAG_inlined_subroutine:
                chain.append(d)
            d = parent
        chain.reverse()
        return u, chain, self.line_at(u, pc), d

    def call_loc(self, u, doff):
        attrs = u.dies[doff][1]
        f = attrs.get(DW_AT_call_file)
        ln = attrs.get(DW_AT_call_line)
        return (self.file_name(u, f[1]) if f is not None and f[0] == CONST else None,
                ln[1] if ln is not None and ln[0] == CONST else 0)


class Frames:
    """Per pc, what DWARF adds to a frame: an interval table [(lo, hi, seg)] and the segments, each
    (location of the frame itself or None, ((inlined name, location or None), ...)). Built once from every
    elementary interval of the DWARF's address maps, so both cores look the same table up."""

    def __init__(self, dwarfs, inline, lines):
        self.inline, self.lines = inline, lines
        self.segs, self.index = [], {}
        self.ivs = []
        for dw in dwarfs:
            pts = sorted(dw.boundaries(lines))
            for a, b in zip(pts, pts[1:]):
                r = dw.frames_at(a)
                if r is None:
                    continue
                u, chain, row, _ = r
                inl = []
                if inline:
                    for k, d in enumerate(chain):
                        nxt = chain[k + 1] if k + 1 < len(chain) else None
                        loc = (dw.call_loc(u, nxt) if nxt is not None else row or (None, 0)) if lines else None
                        inl.append((dw.sub_name(d), loc))
                own = None
                if lines:
                    own = dw.call_loc(u, chain[0]) if inline and chain else (row or (None, 0))
                seg = (own, tuple(inl))
                sid = self.index.get(seg)
                if sid is None:
                    sid = self.index[seg] = len(self.segs)
                    self.segs.append(seg)
                if self.ivs and self.ivs[-1][1] == a and self.ivs[-1][2] == sid:
                    self.ivs[-1] = (self.ivs[-1][0], b, sid)
                else:
                    self.ivs.append((a, b, sid))
        self.ivs.sort()
        self.los = [lo for lo, _, _ in self.ivs]

    def seg(self, pc):
        i = bisect.bisect_right(self.los, pc) - 1
        if i >= 0 and pc < self.ivs[i][1]:
            return self.ivs[i][2]
        return -1

    @staticmethod
    def loc(l):
        f, ln = l
        return f" ({(f if f is not None else '??').replace(';', ':')}:{ln})"

    def labels(self, name, seg):
        """[(frame label, frame name)] of one stack level: the function and what is inlined at its pc."""
        if seg < 0:
            return [(name + (" (??:0)" if self.lines else ""), name)]
        own, inl = self.segs[seg]
        out = [(name + (self.loc(own) if self.lines else ""), name)]
        for nm, l in inl:
            n = nm.replace(";", ":") + " [inline]"
            out.append((n + (self.loc(l) if self.lines else ""), n))
        return out


# ---- rule sets: what kind of transfer the instruction at pc is ----------------------------------------------
CALL, RET, JUMP, SWAP, OTHER, UNKNOWN = "call", "ret", "jump", "swap", "other", "unknown"
LINK = (1, 5)


def riscv_kind(prog, pc):
    """call / ret / jump / swap (pop then push) / other, from the instruction at pc (RISC-V)."""
    b = prog.fetch(pc, 2)
    if b is None:
        return UNKNOWN
    h = int.from_bytes(b, "little")
    if h & 3 != 3:                                  # compressed, 16 bits
        op, f3 = h & 3, h >> 13
        if op == 1 and f3 == 1 and prog.elfclass == 1:    # c.jal (RV32 only; RV64 has c.addiw here)
            return CALL
        if op == 1 and f3 == 5:                     # c.j
            return JUMP
        if op == 2 and f3 == 4 and (h >> 2) & 0x1F == 0:
            rs1 = (h >> 7) & 0x1F
            if rs1 == 0:
                return OTHER                        # c.ebreak / reserved
            if (h >> 12) & 1:                       # c.jalr: rd = x1
                return SWAP if rs1 == 5 else CALL
            return RET if rs1 in LINK else JUMP     # c.jr
        return OTHER
    w = prog.fetch(pc, 4)
    if w is None:
        return UNKNOWN
    ins = int.from_bytes(w, "little")
    opcode, rd, rs1 = ins & 0x7F, (ins >> 7) & 0x1F, (ins >> 15) & 0x1F
    if opcode == 0x6F:                              # jal
        return CALL if rd in LINK else JUMP
    if opcode == 0x67 and (ins >> 12) & 7 == 0:    # jalr
        rd_link, rs1_link = rd in LINK, rs1 in LINK
        if rd_link and rs1_link and rd != rs1:
            return SWAP
        if rd_link:
            return CALL
        if rs1_link:
            return RET
        return JUMP
    return OTHER


def entry_kind(prog, pc):
    return UNKNOWN


RULES = {"riscv": riscv_kind, "entry": entry_kind}


# ---- reconstruction ------------------------------------------------------------------------------------------
class Context:
    __slots__ = ("stack", "enter", "last_cycle", "last_pc", "key", "sites")

    def __init__(self):
        self.stack, self.enter, self.sites = [], [], []
        self.last_cycle = self.last_pc = None
        self.key = None


class Stacks:
    """With frames (DWARF), a stack key is (functions, segments of the call sites below the top, segment of the
    top's pc); without, the tuple of functions."""

    def __init__(self, prog, rules, keep_calls, frames=None):
        self.prog, self.kind = prog, RULES[rules]
        self.rules = rules
        self.ctx = {}
        self.collapsed = defaultdict(int)          # (context, stack key) -> cycles
        self.calls = [] if keep_calls else None
        self.resyncs = defaultdict(int)
        self.records = 0
        self.fcache, self.kcache = {}, {}           # code is static: function and kind per pc
        self.frames = frames
        self.scache = {}
        self.no_dwarf = 0                           # records at a pc no DWARF unit holds (with frames)

    def seg(self, pc):
        s = self.scache.get(pc)
        if s is None:
            s = self.scache[pc] = self.frames.seg(pc)
        return s

    def _push(self, c, f, cycle, site=False):
        """site: the frame below made this call at the last pc (a call, not a tail call or a resync after a pop)."""
        if self.frames is not None and site and c.stack:
            c.sites[-1] = self.seg(c.last_pc)
        c.stack.append(f)
        c.enter.append(cycle)
        c.sites.append(-1)
        c.key = None

    def _pop(self, cname, c, cycle):
        f, t = c.stack.pop(), c.enter.pop()
        c.sites.pop()
        if self.calls is not None:
            self.calls.append((cname, f, len(c.stack), t, cycle, True))
        c.key = None

    def _resync(self, cname, c, f, cycle, why, site):
        self.resyncs[why] += 1
        if f in c.stack:
            while c.stack[-1] != f:
                self._pop(cname, c, cycle)
        else:
            self._push(c, f, cycle, site)

    def _key(self, c):
        if c.key is None:
            c.key = (tuple(c.stack), tuple(c.sites[:-1])) if self.frames is not None else tuple(c.stack)
        if self.frames is not None:
            return c.key + (self.seg(c.last_pc),)
        return c.key

    def record(self, cname, cycle, pc):
        self.records += 1
        c = self.ctx.get(cname)
        if c is None:
            c = self.ctx[cname] = Context()
        prog = self.prog
        if c.last_cycle is not None:
            if cycle < c.last_cycle:
                raise ValueError(f"context {cname}: cycle {cycle} after {c.last_cycle} (records out of order)")
            self.collapsed[(cname, self._key(c))] += cycle - c.last_cycle
        f = self.fcache.get(pc)
        if f is None:
            f = self.fcache[pc] = prog.function(pc)
        if self.frames is not None and self.seg(pc) < 0:
            self.no_dwarf += 1
        if not c.stack:
            self._push(c, f, cycle)
        else:
            top = c.stack[-1]
            kind = self.kcache.get(c.last_pc)
            if kind is None:
                kind = self.kcache[c.last_pc] = self.kind(prog, c.last_pc)
            if kind == CALL:
                self._push(c, f, cycle, True)
            elif kind == RET:
                self._pop(cname, c, cycle)
                if not c.stack:
                    self._push(c, f, cycle)
                    self.resyncs["return past the outermost frame"] += 1
                elif c.stack[-1] != f:
                    self._resync(cname, c, f, cycle, "return to a function not below on the stack", False)
            elif kind == SWAP:
                self._pop(cname, c, cycle)
                self._push(c, f, cycle)
            elif f != top:
                if kind == JUMP:
                    self._pop(cname, c, cycle)
                    self._push(c, f, cycle)              # tail call
                elif kind == UNKNOWN:                     # the entry rule set
                    if prog.is_entry(f, pc):
                        self._push(c, f, cycle, True)
                    elif f in c.stack:
                        while c.stack[-1] != f:
                            self._pop(cname, c, cycle)
                    else:
                        self._pop(cname, c, cycle)
                        self._push(c, f, cycle)
                else:
                    self._resync(cname, c, f, cycle, "control left a function without a jump", True)
        c.last_cycle, c.last_pc = cycle, pc

    def finish(self, end_cycle=None):
        """Charge each context up to end_cycle (default: one past its last record) and close open frames."""
        for cname, c in self.ctx.items():
            end = end_cycle if end_cycle is not None else c.last_cycle + 1
            if end < c.last_cycle:
                raise ValueError(f"--end-cycle {end} is before context {cname}'s last record {c.last_cycle}")
            self.collapsed[(cname, self._key(c))] += end - c.last_cycle
            while c.stack:
                f, t = c.stack.pop(), c.enter.pop()
                if self.calls is not None:
                    self.calls.append((cname, f, len(c.stack), t, end, False))

    def levels(self, key):
        """[(label, name)] of every frame of a stack key, outermost first."""
        if self.frames is None:
            return [(n, n) for n in (self.prog.name(i) for i in key)]
        funcs, sites, top = key
        out = []
        for k, fi in enumerate(funcs):
            out += self.frames.labels(self.prog.name(fi), sites[k] if k < len(sites) else top)
        return out


U64 = 1 << 64


def number(path, line, what, v, base=0):
    """An integer 0..2^64-1 as int(v, base) reads an ASCII string; anything else refused by name."""
    try:
        if not v.isascii():
            raise ValueError
        n = int(v, base)
    except ValueError:
        raise ValueError(f"{path}:{line}: {what} '{v}' is not a number") from None
    if not 0 <= n < U64:
        raise ValueError(f"{path}:{line}: {what} '{v}' is outside 0..2^64-1")
    return n


def read_trace(path, context=("context",), cycle="cycle", pc="pc"):
    """(context, cycle, pc) of each record. `context` names one or more columns, joined with '/' (a decoded C6
    trace: instance and a hart or warp field, say); `cycle` and `pc` name a column each."""
    try:
        if path == "-":
            f = io.TextIOWrapper(sys.stdin.buffer, encoding="utf-8", errors="surrogateescape", newline="")
        else:
            f = open(path, newline="", encoding="utf-8", errors="surrogateescape")
    except OSError as ex:
        raise ValueError(f"cannot read {path}: {ex.strerror}") from None
    rd = csv.DictReader(f)
    need = [*context, cycle, pc]
    cols = rd.fieldnames or []
    # A decoded C6 trace (foldsim_trace.py decode) packs a record's fields into one column `fields`,
    # "name=hex;name=hex": a name that is no column is looked up there, its value hex.
    packed = {c for c in need if c not in cols} if "fields" in cols else set()
    missing = sorted(set(need) - set(cols) - packed)
    if rd.fieldnames is None or missing:
        raise ValueError(f"{path}: no column {', '.join(missing or need)} (columns: {', '.join(cols)}; "
                         f"name them with --context, --cycle, --pc)")

    def text(row, c, line):
        s = row[c]
        if s is None:
            raise ValueError(f"{path}:{line}: no value in column {c} (the row has fewer fields than the header)")
        if not s.isascii():
            try:
                s.encode("utf-8")
            except UnicodeEncodeError:
                raise ValueError(f"{path}:{line}: column {c} is not UTF-8 text") from None
        return s

    def value(row, c, line):
        if c not in packed:
            return text(row, c, line)
        fields = text(row, "fields", line)
        kv = dict(p.split("=", 1) for p in fields.split(";") if "=" in p)
        if c not in kv:
            raise ValueError(f"{path}:{line}: no column {c} and no field {c} in its fields ({fields}); "
                             f"name them with --context, --cycle, --pc")
        return str(number(path, line, f"field {c}", kv[c], 16))

    for line, row in enumerate(rd, 2):
        cyc = value(row, cycle, line)
        if cyc.startswith("~"):
            raise ValueError(f"{path}:{line}: cycle {cyc} is known only modulo the tick (a trace decoded --lossy); "
                             f"exact cycles need --profile-stall in the build")
        yield ("/".join(value(row, c, line) for c in context), number(path, line, "cycle", cyc),
               number(path, line, "pc", value(row, pc, line)))


# ---- outputs -------------------------------------------------------------------------------------------------
def stack_names(st, cname, key, merge):
    names = [lab for lab, _ in st.levels(key)]
    return names if merge else [cname] + names


def write_collapsed(st, path, merge):
    agg = defaultdict(int)
    for (cname, key), n in st.collapsed.items():
        if n:
            agg[";".join(stack_names(st, cname, key, merge))] += n
    with open(path, "w", encoding="utf-8") as f:
        for k in sorted(agg):
            f.write(f"{k} {agg[k]}\n")
    return agg


def write_calls(st, path):
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["context", "function", "depth", "enter_cycle", "exit_cycle", "cycles", "closed"])
        for cname, fi, depth, t0, t1, closed in sorted(st.calls, key=lambda r: (r[0], r[3], r[2])):
            w.writerow([cname, st.prog.name(fi), depth, t0, t1, t1 - t0, int(closed)])


def write_functions(st, path):
    """Per (context, function); with DWARF frames per (context, frame name), inlined frames included."""
    calls = defaultdict(int)
    by_name = st.frames is not None
    if st.calls is not None:
        for cname, fi, _, _, _, _ in st.calls:
            calls[(cname, st.prog.name(fi) if by_name else fi)] += 1
    incl, excl = defaultdict(int), defaultdict(int)
    for (cname, key), n in st.collapsed.items():
        if not key:
            continue
        ids = [nm for _, nm in st.levels(key)] if by_name else key
        excl[(cname, ids[-1])] += n
        for fi in set(ids):
            incl[(cname, fi)] += n
    name = (lambda x: x) if by_name else st.prog.name
    tie = (lambda x: 0) if by_name else (lambda x: x)
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["context", "function", "calls", "inclusive_cycles", "exclusive_cycles"])
        for (cname, fi) in sorted(incl, key=lambda k: (k[0], -incl[k], name(k[1]), tie(k[1]))):
            w.writerow([cname, name(fi), calls.get((cname, fi), ""), incl[(cname, fi)],
                        excl.get((cname, fi), 0)])


def write_svg(agg, path, title):
    """A static flame graph: x is the share of cycles, y the stack depth, frames sorted by name."""
    root = {"n": 0, "kids": {}}
    for stack, n in agg.items():
        node = root
        node["n"] += n
        for fr in stack.split(";"):
            node = node["kids"].setdefault(fr, {"n": 0, "kids": {}})
            node["n"] += n
    total = root["n"] or 1
    width, rowh, pad = 1200, 16, 10
    rects = []

    def depth_of(node):
        return 1 + max((depth_of(k) for k in node["kids"].values()), default=0)

    depth = depth_of(root) - 1
    height = depth * rowh + 3 * pad + 20

    def walk(node, x, d):
        for nm in sorted(node["kids"]):
            k = node["kids"][nm]
            w = k["n"] / total * (width - 2 * pad)
            if w >= 0.3:
                rects.append((x, d, w, nm, k["n"]))
                walk(k, x, d + 1)
            x += w

    walk(root, pad, 0)

    def esc(s):
        return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;")

    out = [f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" '
           f'font-family="Verdana" font-size="11">',
           f'<rect width="100%" height="100%" fill="#fdfdf6"/>',
           f'<text x="{width / 2}" y="18" text-anchor="middle" font-size="14">{esc(title)}</text>']
    for x, d, w, nm, n in rects:
        y = height - pad - (d + 1) * rowh
        hue = (sum(map(ord, nm)) * 37) % 60
        out.append(f'<g><title>{esc(nm)} ({n} cycles, {100.0 * n / total:.2f}%)</title>'
                   f'<rect x="{x:.2f}" y="{y}" width="{w:.2f}" height="{rowh - 1}" '
                   f'fill="hsl({hue},85%,60%)" rx="2"/>')
        chars = int(w / 7)
        if chars >= 3:
            label = nm if len(nm) <= chars else nm[:chars - 2] + ".."
            out.append(f'<text x="{x + 3:.2f}" y="{y + rowh - 4}">{esc(label)}</text>')
        out.append("</g>")
    out.append("</svg>")
    with open(path, "w", encoding="utf-8") as f:
        f.write("\n".join(out) + "\n")


# ---- the compiled core ---------------------------------------------------------------------------------------
def _pstr(s):
    b = s.encode("utf-8", "surrogateescape")
    return struct.pack("<I", len(b)) + b


def write_core_input(path, prog, frames, a, columns, outs):
    """The program and the job for foldsim_profile_stacks_core (its reader is the mirror of this writer)."""
    b = bytearray(b"FSSTACKS1\n")
    b += struct.pack("<BBBBBBQ", prog.elfclass, 0 if a.rules == "riscv" else 1, int(bool(a.inline)),
                     int(bool(a.lines)), int(a.merge_contexts), int(a.end_cycle is not None), a.end_cycle or 0)
    b += _pstr(a.trace)
    b += struct.pack("<I", len(columns[0]))
    for c in columns[0]:
        b += _pstr(c)
    b += _pstr(columns[1]) + _pstr(columns[2])
    for o in outs:
        b += _pstr(o or "")
    b += struct.pack("<I", len(prog.text))
    for s, e, t in prog.text:
        b += struct.pack("<QQ", s, e) + t
    b += struct.pack("<I", len(prog.starts))
    for s, e, nm in zip(prog.starts, prog.ends, prog.names):
        b += struct.pack("<QQ", s, e) + _pstr(nm)
    segs = frames.segs if frames is not None else []
    b += struct.pack("<I", len(segs))
    for k in range(len(segs)):
        levels = frames.labels("", k)              # the function's own label is "" + its location
        b += struct.pack("<I", len(levels))
        for lab, nm in levels:
            b += _pstr(lab) + _pstr(nm)
    ivs = frames.ivs if frames is not None else []
    b += struct.pack("<I", len(ivs))
    for lo, hi, sid in ivs:
        b += struct.pack("<QQI", lo, hi, sid)
    b += _pstr(" (??:0)" if frames is not None and frames.lines else "")
    with open(path, "wb") as f:
        f.write(bytes(b))


def run_core(prog, frames, a, columns):
    core = os.path.join(os.path.dirname(os.path.realpath(__file__)), CORE)
    if not os.access(core, os.X_OK):
        sys.exit(f"foldsim-stacks: --core compiled: no {CORE} beside this script ({os.path.dirname(core)}); "
                 "it is built with -DFOLDSIM_PROFILE=ON. --core python needs none.")
    with tempfile.TemporaryDirectory(prefix="foldsim-stacks-") as tmp:
        stats = os.path.join(tmp, "stats")
        stacks = os.path.join(tmp, "stacks") if a.svg else ""
        job = os.path.join(tmp, "job")
        write_core_input(job, prog, frames, a, columns, (a.collapsed, a.calls, a.functions, stats, stacks))
        r = subprocess.run([core, job])
        if r.returncode:
            sys.exit(r.returncode)
        res = {}
        resyncs = []
        with open(stats, encoding="utf-8") as f:
            for ln in f:
                k, v = ln.rstrip("\n").split("\t", 1)
                if k == "resync":
                    n, why = v.split("\t", 1)
                    resyncs.append((why, int(n)))
                else:
                    res[k] = int(v)
        agg = {}
        if a.svg:                                   # "<cycles> <bytes>\n<stack>\n" per stack (a context may hold \n)
            with open(stacks, "rb") as f:
                b = f.read()
            k = 0
            while k < len(b):
                e = b.index(b"\n", k)
                n, ln = map(int, b[k:e].split())
                agg[b[e + 1:e + 1 + ln].decode("utf-8")] = n
                k = e + 2 + ln
    return res, dict(resyncs), agg


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("trace", help="trace CSV (context, cycle, pc), or - for stdin")
    ap.add_argument("--elf", action="append", required=True, help="an ELF file at its link addresses (repeatable)")
    ap.add_argument("--rules", choices=sorted(RULES), required=True,
                    help="how calls and returns are recognised (see the module help)")
    ap.add_argument("--context", default="context",
                    help="the column(s) naming a record's context, comma-separated, joined with / (default context)")
    ap.add_argument("--cycle", default="cycle", help="the column of the record's cycle (default cycle)")
    ap.add_argument("--pc", default="pc", help="the column of the record's pc (default pc)")
    ap.add_argument("--end-cycle", type=int, help="charge every context up to this cycle (default: last record + 1)")
    ap.add_argument("--merge-contexts", action="store_true", help="leave the context out of the stacks")
    ap.add_argument("--inline", action="store_true", help="add the inlined frames from the ELF's DWARF")
    ap.add_argument("--lines", action="store_true", help="add each frame's source location from the ELF's DWARF")
    ap.add_argument("--core", choices=("python", "compiled"), default="python",
                    help="the reconstruction: this script's (the reference, default) or the compiled core beside it")
    ap.add_argument("--collapsed")
    ap.add_argument("--calls")
    ap.add_argument("--functions")
    ap.add_argument("--svg")
    ap.add_argument("--title", default="foldsim-stacks")
    a = ap.parse_args(argv)
    if a.end_cycle is not None and not 0 <= a.end_cycle < U64:
        sys.exit(f"foldsim-stacks: --end-cycle {a.end_cycle} is outside 0..2^64-1")
    prog = Program()
    try:
        for p in a.elf:
            prog.load(p)
    except (ElfError, OSError) as ex:
        sys.exit(f"foldsim-stacks: {ex}")
    if a.rules == "riscv" and prog.machine != EM_RISCV:
        sys.exit(f"foldsim-stacks: --rules riscv needs a RISC-V ELF (e_machine {EM_RISCV}); got {prog.machine}. "
                 "Use --rules entry for other ISAs.")
    if not prog.starts:
        sys.exit("foldsim-stacks: no function symbols in the executable sections (stripped ELF?)")
    with_dwarf = [(p, t, d) for p, t, d in prog.elfs if ".debug_info" in d or ".zdebug_info" in d]
    frames = None
    if a.inline or a.lines:
        flag = "--inline" if a.inline else "--lines"
        if not with_dwarf:
            sys.exit(f"foldsim-stacks: {flag} needs DWARF (a .debug_info section) and "
                     f"{', '.join(p for p, _, _ in prog.elfs)} has none (built without -g?). "
                     "Without it the frames come from the symbol table.")
        try:
            dwarfs = [Dwarf(p, t, d, prog.endian, prog.elfclass) for p, t, d in with_dwarf]
            frames = Frames(dwarfs, a.inline, a.lines)
        except (DwarfError, IndexError, zlib.error) as ex:
            sys.exit(f"foldsim-stacks: {flag}: the DWARF is not read: {ex}")
        how = (f"frames from the symbol table + DWARF ({'inlined frames' if a.inline else ''}"
               f"{', ' if a.inline and a.lines else ''}{'source lines' if a.lines else ''}; "
               f"{len(with_dwarf)} of {len(prog.elfs)} ELFs with DWARF)")
    else:
        how = ("frames from the symbol table" +
               (" (the ELF has DWARF: --inline and --lines add inlined frames and source lines)" if with_dwarf
                else " (no DWARF in the ELF)"))
    columns = (a.context.split(","), a.cycle, a.pc)
    if a.core == "compiled":
        res, resyncs, agg = run_core(prog, frames, a, columns)
        records, contexts, total, no_dwarf = res["records"], res["contexts"], res["cycles"], res["no_dwarf"]
    else:
        st = Stacks(prog, a.rules, keep_calls=bool(a.calls or a.functions), frames=frames)
        try:
            for cname, cycle, pc in read_trace(a.trace, *columns):
                st.record(cname, cycle, pc)
            st.finish(a.end_cycle)
        except ValueError as ex:
            sys.exit(f"foldsim-stacks: {ex}")
        except csv.Error as ex:
            sys.exit(f"foldsim-stacks: {a.trace}: {ex}")
        out = a.collapsed or os.devnull
        try:
            agg = write_collapsed(st, out, a.merge_contexts)
            if a.calls:
                out = a.calls
                write_calls(st, out)
            if a.functions:
                out = a.functions
                write_functions(st, out)
        except OSError as ex:
            sys.exit(f"foldsim-stacks: cannot write {out}: {ex.strerror}")
        records, contexts, total, resyncs, no_dwarf = (st.records, len(st.ctx), sum(agg.values()), st.resyncs,
                                                       st.no_dwarf)
    if a.svg:
        try:
            write_svg(agg, a.svg, a.title)
        except OSError as ex:
            sys.exit(f"foldsim-stacks: cannot write {a.svg}: {ex.strerror}")
    resync = sum(resyncs.values())
    print(f"foldsim-stacks: {records} records, {contexts} contexts, {total} cycles, "
          f"{len(prog.starts)} functions, rules {a.rules}, {resync} resynchronisations; {how}", file=sys.stderr)
    if frames is not None and no_dwarf:
        print(f"  {no_dwarf} records at a pc no DWARF unit holds: symbol-table frames only there", file=sys.stderr)
    for why, n in sorted(resyncs.items()):
        print(f"  resynchronised {n} x: {why}", file=sys.stderr)


if __name__ == "__main__":
    main()
