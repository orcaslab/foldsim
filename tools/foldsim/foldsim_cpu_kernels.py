#!/usr/bin/env python3
# Copyright © 2019-2023
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
# http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""foldsim-cpu's default backend for batched classes: a class compiled once
for all its instances, into C++ over a structure-of-arrays state.

    foldsim_cpu.py ... --batch <class> | --batch-min N   (this module is the default backend)

The class's compiled unit (units/<k>/pre.mlir: hw, comb, seq.firreg,
seq.firmem, llhd.combinational processes and the DPI calls in them, clocked
DPI calls) is translated into C++ over blocks of `lanes` instances: every
64-bit word of every port is an array of `lanes` words, every word of a
register an array of `lanes` words of its size (8, 16, 32 or 64 bits; a memory
of words up to 32 bits is an array of its words' size), and the logic is
straight-line code in a loop over the lanes. With several lanes the loop is a
vector loop; a combinational process (llhd.combinational, typically around a
DPI call) is a scalar loop over the lanes between the vector stages and, like
arcilator's, executes only when its inputs changed since its last execution
(IEEE 1800 always_comb), its results otherwise the last ones. With one lane
(scalar code per instance) a register's next value is computed only when the
register does not hold (the literals of its mux chain), as arcilator computes
it under its enable, and the outputs' function (comb) evaluates the outputs'
cone alone.

Semantics are arcilator's (pipeline: LowerFirMem, InferMemories, LowerState):
a register takes its next value at the rising edge (its reset value if a
synchronous reset is high); a memory of read latency
0 reads combinationally (0 when disabled); of read latency 1 and
read-under-write `old`, its read data is a register that takes the word read
before the edge's writes when enabled and holds otherwise; of read latency 1
otherwise, its address and enable are registers and the data is the word they
select after the writes (0 when disabled); a read or write out of the
memory's range reads 0 or does nothing; writes apply in port order (the
read-write ports' first), masked. A read-write port is a read enabled when
enabled and not writing, its data the word after the writes whatever the
read-under-write, and a write enabled when enabled and writing.

The interface (docs/cpu_backend.md, "Batched classes"):

    size_t    fscpu_b<k>_bytes(uint32_t n);
    void      fscpu_b<k>_init(void* st, uint32_t n);
    void      fscpu_b<k>_tick(void* st, uint32_t lo, uint32_t hi);  // the edge, then the outputs
    void      fscpu_b<k>_comb(void* st, uint32_t lo, uint32_t hi);  // the outputs
    uint64_t* fscpu_b<k>_port(void* st, uint32_t inst, uint32_t port, uint32_t word);

and units/<k>/batch.json: the ports and the outputs with a combinational path
from inputs (mealy).

A class is batched only if it passes a lockstep test against its arcilator
model (units/<k>/m.o): instances of both driven with the same random inputs,
ticks and partial evaluations, every output compared every step, the DPI
functions replaced by deterministic functions of their arguments (the same
for both, so argument passing and the change detection are checked too).
Anything else (an op the translator does not know, a mismatch, a compile
error) declines the class: it stays per instance (build() returns False, the
reason in units/<k>/batch.log).

Whether a class is batched is decided by code size, so that two builds of
the same design make the same engine: in a simulator whose units each run
once a cycle, an evaluation's code is fetched cold, and an instance's cost
per cycle follows the size of the code it runs (measured in situ, Vortex:
~15 ns per KB for arcilator's models and the batched classes alike). A class
of several instances is built both as scalar code per instance and as
vector blocks (if it has registers or memories: without, it is only port
copies, which a block cannot share, and only the scalar form is built). A
form's code per instance is the code an instance runs per evaluation: the
scalar form's executable bytes; a vector form's full block (its tick and
comb over all the lanes, functions of their own) divided by the instances it
holds, as one vector instruction serves all of them. The form with the least
is kept, and the class is batched if that is MARGIN below the executable
bytes of arcilator's model (MARGIN2 for a block of 2 lanes). The log also gives the instructions per
instance on the same paths (a disassembler on the PATH). On request (FOLDSIM_CPU_BATCH_TIME, cycles) the test
also times both models (busy inputs, changing every cycle, and idle ones: a
1-bit input 1 one cycle in 16, a wider one changing one cycle in 64), for the
log only: timings depend on the load and decide nothing; off by default, as
they were most of the test's time."""

import concurrent.futures as cf
import json
import os
import re
import shutil
import subprocess
import time

import foldsim_cpu

LANES = 16
# A batched class's code per instance must be this fraction below that of
# arcilator's model (FOLDSIM_CPU_BATCH_MARGIN): half. A block runs all its
# code every cycle; arcilator's model runs the regions whose inputs changed
# and the mux arms taken, a fraction of its code in situ (Rocket's data TLB,
# 2 lanes at 0.75 of arcilator's code per instance: 60 % slower in situ;
# the 4- to 16-lane classes of the multi-core designs, 0.1 to 0.45, faster).
MARGIN = float(os.environ.get('FOLDSIM_CPU_BATCH_MARGIN') or 0.5)
# A block of 2 lanes, more (FOLDSIM_CPU_BATCH_MARGIN2): it runs whenever one
# of its two instances is busy, while arcilator's instances each skip their
# edge when idle (the engine's edge skipping), and its vector code serves 2
# instances only. Rocket's dual-core FP units (IntToFP, the FMA pipe), 2
# lanes at 0.48 of arcilator's code: 3 % slower in situ than per instance.
MARGIN2 = float(os.environ.get('FOLDSIM_CPU_BATCH_MARGIN2') or 0.6)
# A class larger than this (its pre.mlir, MB) is left to arcilator alone.
MAX_MB = float(os.environ.get('FOLDSIM_CPU_BATCH_MAX_MB') or 16)
# Generated C++ larger than this (MB or lines) or clang++ compiles taking longer
# than COMPILE_TIMEOUT (s) are skipped/aborted before hanging large builds.
MAX_CPP_MB = float(os.environ.get('FOLDSIM_CPU_BATCH_MAX_CPP_MB') or 4.2)
MAX_CPP_LINES = int(os.environ.get('FOLDSIM_CPU_BATCH_MAX_CPP_LINES') or 85000)
COMPILE_TIMEOUT = float(os.environ.get('FOLDSIM_CPU_BATCH_COMPILE_TIMEOUT') or 90)
W64 = (1 << 64) - 1
TOK = re.compile(r'%[\w$.\-]+(?:#\d+)?')
RES_RE = re.compile(r'^(%[\w$.\-]+)(?::(\d+))? = (.*)$')
ATTR_RE = re.compile(r' \{[^{}]*\}')


class Unsupported(Exception):
    pass


class Transient(Unsupported):
    """A failure the machine decided, not the class: a compiler or the check
    killed, out of time or out of memory. A build's result that depends on
    one is not a function of its inputs: build() marks it batch.nocache, and
    a class cache does not keep it."""


def transient(r):
    """A tool's exit (a CompletedProcess) that the machine's load decided:
    killed by a signal, timeout(1)'s 124 (137 after its -k), a shell's
    128 + SIGKILL, SIGTERM or SIGXCPU, or out of memory."""
    return r.returncode < 0 or r.returncode in (124, 137, 143, 152) or \
        re.search(r'out of memory|Cannot allocate memory|std::bad_alloc', r.stderr or '') is not None


# ---------------------------------------------------------------------------
# Types and parsing

def type_width(t):
    t = t.strip()
    if t.startswith('!hw.'):
        t = t[4:]
    m = re.fullmatch(r'i(\d+)', t)
    if m:
        return int(m.group(1))
    m = re.fullmatch(r'array<(\d+)x(.*)>', t)
    if m:
        return int(m.group(1)) * type_width(m.group(2))
    m = re.fullmatch(r'struct<(.*)>', t)
    if m:
        return sum(type_width(f.split(':', 1)[1]) for f in foldsim_cpu.split_top(m.group(1)))
    raise Unsupported(f'type {t}')


def nwords(w):
    return max(1, (w + 63) // 64)


def mask_of(n):
    return (1 << n) - 1


class Op:
    """An operation: kind, results [(name, width)], operands (names), and
    kind-specific fields."""
    def __init__(self, kind, results, operands, **kw):
        self.kind, self.results, self.operands = kind, results, operands
        self.__dict__.update(kw)


def strip_attrs(s):
    prev = None
    while prev != s:
        prev, s = s, ATTR_RE.sub('', s)
    return s


def parse_simple(res, rest):
    """A comb/hw op (rest: the text after '= '): an Op."""
    rest = strip_attrs(rest).strip()
    opname, _, args = rest.partition(' ')
    if args.startswith('bin '):
        args = args[4:]
    name = res[0]
    if opname == 'hw.constant':
        m = re.fullmatch(r'(true|false|-?\d+)(?: : (i\d+))?', args.strip())
        if not m:
            raise Unsupported(f'constant {args}')
        w = type_width(m.group(2)) if m.group(2) else 1
        v = {'true': 1, 'false': 0}.get(m.group(1))
        v = int(m.group(1)) if v is None else v
        return Op('const', [(name, w)], [], value=v & mask_of(w))
    if opname in ('comb.extract',):
        m = re.fullmatch(r'(%\S+) from (\d+) : \((.+)\) -> (.+)', args)
        return Op('extract', [(name, type_width(m.group(4)))], [m.group(1)], lo=int(m.group(2)))
    if opname in ('comb.replicate', 'hw.bitcast'):
        m = re.fullmatch(r'(%\S+) : \((.+)\) -> (.+)', args)
        if not m:
            raise Unsupported(f'{opname} {args[:80]}')
        return Op(opname.split('.')[1], [(name, type_width(m.group(3)))], [m.group(1)])
    if opname == 'comb.concat':
        ops, _, tys = args.partition(' : ')
        return Op('concat', [(name, sum(type_width(t) for t in foldsim_cpu.split_top(tys)))],
                  [o.strip() for o in ops.split(',')])
    if opname == 'comb.icmp':
        m = re.fullmatch(r'(\w+) (%\S+), (%\S+) : (.+)', args)
        if not m:
            raise Unsupported(f'icmp {args[:80]}')
        return Op('icmp', [(name, 1)], [m.group(2), m.group(3)], pred=m.group(1))
    if opname == 'comb.mux':
        m = re.fullmatch(r'(%\S+), (%\S+), (%\S+) : (.+)', args)
        return Op('mux', [(name, type_width(m.group(4)))], [m.group(1), m.group(2), m.group(3)])
    if opname == 'hw.wire':
        m = re.fullmatch(r'(%\S+)\s+(?:sym \S+\s+)?(?:name "[^"]*"\s*)?: (.+)', args)
        if not m:
            raise Unsupported(f'wire {args[:80]}')
        return Op('bitcast', [(name, type_width(m.group(2)))], [m.group(1)])
    if opname == 'comb.parity':
        m = re.fullmatch(r'(%\S+) : (.+)', args)
        return Op('parity', [(name, 1)], [m.group(1)])
    if opname == 'hw.aggregate_constant':
        # an array of integers: its first element the highest index (as
        # hw.array_create), index 0 the low bits of its bits
        m = re.fullmatch(r'\[([^\[\]]*)\] : (.+)', args)
        t = m and re.fullmatch(r'(?:!hw\.)?array<(\d+)xi(\d+)>', m.group(2).strip())
        if not t:
            raise Unsupported(f'aggregate constant {args[:80]}')
        n, ew = int(t.group(1)), int(t.group(2))
        elems = [e.strip() for e in m.group(1).split(',')]
        if len(elems) != n:
            raise Unsupported(f'aggregate constant {args[:80]}')
        v = 0
        for e in elems:
            x = re.fullmatch(r'(true|false|-?\d+)(?: : i\d+)?', e)
            if not x:
                raise Unsupported(f'aggregate constant {args[:80]}')
            ev = {'true': 1, 'false': 0}.get(x.group(1))
            v = (v << ew) | ((int(x.group(1)) if ev is None else ev) & mask_of(ew))
        return Op('const', [(name, n * ew)], [], value=v)
    if opname in ('comb.and', 'comb.or', 'comb.xor', 'comb.add', 'comb.sub', 'comb.mul',
                  'comb.shl', 'comb.shru', 'comb.shrs', 'comb.divu', 'comb.modu'):
        ops, _, ty = args.rpartition(' : ')
        return Op(opname.split('.')[1], [(name, type_width(ty))], [o.strip() for o in ops.split(',')])
    raise Unsupported(f'op {opname}')


class Unit:
    """A compiled unit's single module, parsed."""

    def __init__(self, text):
        mods, _externs, dpis = foldsim_cpu.parse_modules(text)
        if len(mods) != 1:
            raise Unsupported(f'{len(mods)} modules')
        mod = next(iter(mods.values()))
        if mod.header_tail.strip() not in ('{',) and 'attributes' not in mod.header_tail:
            pass
        self.dpis = {}
        for sym, line in dpis.items():
            self.dpis[sym] = parse_dpi_decl(line)
        self.ports = []      # (dir, name, ssa, width) without the clock
        self.clock = None
        for (d, n, ssa, ty) in mod.ports:
            if foldsim_cpu.is_clock(ty):
                if d != 'in' or self.clock is not None:
                    raise Unsupported('a clock output or two clocks')
                self.clock = ssa
                continue
            self.ports.append((d, n, ssa, type_width(ty)))
        self.width = {ssa: w for (d, n, ssa, w) in self.ports if d == 'in'}
        self.ops = []        # top-level combinational ops and processes
        self.regs = []       # (name, next, width)
        self.mems = {}       # name -> dict(depth, width, mask_bits, rlat, ruw)
        self.reads = []      # (name, mem, addr, enable or None)
        self.writes = []     # (mem, addr, data, enable or None, mask or None)
        self.rw_reads = set()  # the reads of read-write ports
        self.rw_writes = []    # their writes, before the write ports' (arcilator's order)
        self.outputs = None
        self.consts = {}
        self.ccalls = []     # clocked DPI calls
        self._parse(mod.body)
        self.writes = self.rw_writes + self.writes

    def _parse(self, body):
        i = 0
        while i < len(body):
            line = body[i]
            st = line.strip()
            i += 1
            if not st or st.startswith('//'):
                continue
            if st.startswith('hw.output'):
                rest = st[len('hw.output'):]
                self.outputs = [o.strip() for o in rest.split(' : ')[0].split(',')] if ' : ' in rest else []
                continue
            if st.startswith('seq.firmem.write_port '):
                m = re.match(r'seq\.firmem\.write_port (%\S+)\[(%\S+)\] = (%\S+), clock (%\S+)'
                             r'(?: enable (%\S+))?(?: mask (%\S+))? :', st)
                if not m or m.group(4) != self.clock:
                    raise Unsupported(f'write port {st[:120]}')
                self.writes.append((m.group(1), m.group(2), m.group(3), m.group(5), m.group(6)))
                continue
            if st.startswith('sim.func.dpi.call ') and ' clock ' in st:
                # a clocked call without results (a check of the host's):
                # at the rising edge, if enabled, on the inputs before it
                mm = re.fullmatch(r'sim\.func\.dpi\.call (@[\w$.]+)\((.*?)\) clock (%\S+)(?: enable (%\S+))? : '
                                  r'\((.*?)\) -> \(\)', strip_attrs(st).strip())
                if not mm or mm.group(3) != self.clock or mm.group(1) not in self.dpis:
                    raise Unsupported(f'DPI call {st[:160]}')
                operands = [o.strip() for o in mm.group(2).split(',')] if mm.group(2).strip() else []
                self.ccalls.append(Op('dpi', [], operands, decl=self.dpis[mm.group(1)], enable=mm.group(4)))
                continue
            m = RES_RE.match(st)
            if not m:
                raise Unsupported(f'line {st[:120]}')
            name, nres, rest = m.group(1), m.group(2), m.group(3)
            if rest.startswith('llhd.combinational'):
                tys = rest[len('llhd.combinational'):].strip()
                if not tys.endswith('{'):
                    raise Unsupported(f'process {st[:120]}')
                tys = tys[:-1].strip()
                tys = tys[2:].strip() if tys.startswith('->') else ''
                types = foldsim_cpu.split_top(tys) if tys else []
                depth, j = 1, i
                inner = []
                while j < len(body):
                    s2 = body[j].strip()
                    depth += s2.count('{') - s2.count('}')
                    if depth == 0:
                        break
                    inner.append(s2)
                    j += 1
                i = j + 1
                op = self._process(name, types, inner)
                self.ops.append(op)
                for o in op.body:
                    for (r, w) in o.results:
                        self.width[r] = w
                for (r, w) in op.results:
                    self.width[r] = w
                continue
            if rest.startswith('sim.func.dpi.call ') and ' clock ' in rest:
                # a clocked call: at the rising edge, if enabled, its results
                # (state) take the call's on the inputs before the edge
                mm = re.fullmatch(r'sim\.func\.dpi\.call (@[\w$.]+)\((.*?)\) clock (%\S+)(?: enable (%\S+))? : '
                                  r'\((.*?)\) -> (.+)', strip_attrs(rest).strip())
                if not mm or mm.group(3) != self.clock or mm.group(1) not in self.dpis:
                    raise Unsupported(f'DPI call {st[:160]}')
                operands = [o.strip() for o in mm.group(2).split(',')] if mm.group(2).strip() else []
                rt = mm.group(6).strip()
                rtypes = foldsim_cpu.split_top(rt[1:-1]) if rt.startswith('(') else [rt]
                n = int(nres) if nres else 1
                if len(rtypes) != n:
                    raise Unsupported(f'DPI call results {st[:120]}')
                results = [(f'{name}#{k}' if n > 1 else name, type_width(t)) for k, t in enumerate(rtypes)]
                self.ccalls.append(Op('dpi', results, operands, decl=self.dpis[mm.group(1)], enable=mm.group(4)))
                for (r, w) in results:
                    self.width[r] = w
                continue
            if nres is not None and not rest.startswith('llhd.combinational'):
                raise Unsupported(f'multiple results {st[:120]}')
            if rest.startswith('seq.firmem '):
                # without a mask, a memory's writes are whole words (one
                # mask bit)
                mm = re.match(r'seq\.firmem (?:name "[^"]*" )?(\d+), (\d+), (\w+), (\w+) : '
                              r'<(\d+) x (\d+)(?:, mask (\d+))?>$', strip_attrs(rest))
                if not mm or int(mm.group(2)) != 1 or int(mm.group(1)) > 1:
                    raise Unsupported(f'memory {st[:160]}')
                self.mems[name] = {'rlat': int(mm.group(1)), 'ruw': mm.group(3), 'depth': int(mm.group(5)),
                                   'width': int(mm.group(6)), 'mask_bits': int(mm.group(7) or 1)}
                continue
            if rest.startswith('seq.firmem.read_write_port '):
                # a read port enabled when enabled and not writing, its data
                # the word after the writes whatever the memory's
                # read-under-write, and a write port enabled when enabled
                # and writing (arcilator's InferMemories)
                mm = re.match(r'seq\.firmem\.read_write_port (%\S+)\[(%\S+)\] = (%\S+) if (%\S+), clock (%\S+)'
                              r'(?: enable (%\S+))?(?: mask (%\S+))? :', strip_attrs(rest))
                if not mm or mm.group(5) != self.clock:
                    raise Unsupported(f'read-write port {st[:120]}')
                mem = self.mems.get(mm.group(1))
                if mem is None:
                    raise Unsupported(f'read-write port before its memory {st[:120]}')
                wmode, en = mm.group(4), mm.group(6)
                one = f'{name}$one'
                self.ops.append(Op('const', [(one, 1)], [], value=1))
                self.consts[one] = self.ops[-1]
                self.ops.append(Op('xor', [(f'{name}$rd', 1)], [wmode, one]))
                ren = f'{name}$rd'
                wen = wmode
                if en:
                    self.ops.append(Op('and', [(f'{name}$ren', 1)], [en, ren]))
                    ren = f'{name}$ren'
                    self.ops.append(Op('and', [(f'{name}$wen', 1)], [en, wmode]))
                    wen = f'{name}$wen'
                for x in (one, f'{name}$rd', f'{name}$ren', f'{name}$wen'):
                    self.width.setdefault(x, 1)
                self.width[name] = mem['width']
                self.reads.append((name, mm.group(1), mm.group(2), ren))
                self.rw_reads.add(name)
                self.rw_writes.append((mm.group(1), mm.group(2), mm.group(3), wen, mm.group(7)))
                continue
            if rest.startswith('seq.firmem.read_port '):
                mm = re.match(r'seq\.firmem\.read_port (%\S+)\[(%\S+)\], clock (%\S+)(?: enable (%\S+))? :',
                              strip_attrs(rest))
                if not mm or mm.group(3) != self.clock:
                    raise Unsupported(f'read port {st[:120]}')
                mem = self.mems.get(mm.group(1))
                if mem is None:
                    raise Unsupported(f'read port before its memory {st[:120]}')
                self.width[name] = mem['width']
                self.reads.append((name, mm.group(1), mm.group(2), mm.group(4)))
                continue
            if rest.startswith('seq.firreg '):
                # a synchronous reset is a mux in front of the next value
                # (the reset value at an edge with reset high), as
                # arcilator's state; the random-initialization attributes
                # are dropped with the others (state starts at 0)
                mm = re.fullmatch(r'seq\.firreg (%\S+) clock (%\S+)(?: reset sync (%\S+), (%\S+))? : (.+)',
                                  strip_attrs(rest).strip())
                if not mm or mm.group(2) != self.clock:
                    raise Unsupported(f'register {st[:160]}')
                w = type_width(mm.group(5))
                nx = mm.group(1)
                if mm.group(3):
                    nx = f'{name}$rst'
                    self.ops.append(Op('mux', [(nx, w)], [mm.group(3), mm.group(4), mm.group(1)]))
                    self.width[nx] = w
                self.regs.append((name, nx, w))
                self.width[name] = w
                continue
            if rest.startswith(('seq.', 'sim.', 'llhd.', 'hw.instance', 'verif.', 'sv.')):
                raise Unsupported(f'op {rest.split(" ")[0]}')
            op = parse_simple([name], rest)
            self.ops.append(op)
            if op.kind == 'const':
                self.consts[name] = op
            for (r, w) in op.results:
                self.width[r] = w
        if self.outputs is None:
            raise Unsupported('no hw.output')
        if not os.environ.get('FOLDSIM_CPU_BATCH_NO_WORDS'):
            self.word_level()
        # constants defined outside a process are literals inside, not inputs
        for op in self.ops:
            if op.kind == 'process':
                consts = [c for c in op.captures if c in self.consts]
                op.captures = [c for c in op.captures if c not in self.consts]
                op.operands = op.captures
                op.body = [self.consts[c] for c in consts] + op.body
        if self.clock is not None:
            for op in self.ops:
                if self.clock in op.operands or self.clock in getattr(op, 'captures', ()):
                    raise Unsupported('the clock used as a value')

    def _process(self, name, types, inner):
        """An llhd.combinational body: its ops (comb, hw and DPI calls), the
        values it captures and the values it yields."""
        ops, defined, yields = [], set(), None
        for s in inner:
            if s.startswith('llhd.yield'):
                rest = s[len('llhd.yield'):]
                yields = [o.strip() for o in rest.split(' : ')[0].split(',')] if ' : ' in rest else []
                continue
            if s.startswith(('^', 'cf.', 'scf.')):
                raise Unsupported('control flow in a process')
            m = RES_RE.match(s)
            if not m:
                raise Unsupported(f'process line {s[:120]}')
            r, nres, rest = m.group(1), m.group(2), m.group(3)
            if rest.startswith('sim.func.dpi.call '):
                mm = re.fullmatch(r'sim\.func\.dpi\.call (@[\w$.]+)\((.*?)\) : \((.*?)\) -> (.+)', strip_attrs(rest).strip())
                if not mm or ' clock ' in rest or ' enable ' in rest:
                    raise Unsupported(f'DPI call {s[:160]}')
                decl = self.dpis.get(mm.group(1))
                if decl is None:
                    raise Unsupported(f'DPI call to an undeclared {mm.group(1)}')
                operands = [o.strip() for o in mm.group(2).split(',')] if mm.group(2).strip() else []
                rt = mm.group(4).strip()
                rtypes = foldsim_cpu.split_top(rt[1:-1]) if rt.startswith('(') else [rt]
                n = int(nres) if nres else 1
                if len(rtypes) != n:
                    raise Unsupported(f'DPI call results {s[:120]}')
                results = [(f'{r}#{k}' if n > 1 else r, type_width(t)) for k, t in enumerate(rtypes)]
                ops.append(Op('dpi', results, operands, decl=decl))
            elif nres is not None:
                raise Unsupported(f'multiple results {s[:120]}')
            else:
                ops.append(parse_simple([r], rest))
            for (x, w) in ops[-1].results:
                defined.add(x)
        if yields is None or len(yields) != len(types):
            raise Unsupported(f'process {name}: its yield')
        # a process's values are scoped to it (sibling regions reuse names):
        # renamed apart
        ren = {}
        for op in ops:
            op.operands = [ren.get(o, o) for o in op.operands]
            new_results = []
            for (x, w) in op.results:
                base, _, idx = x.partition('#')
                ren[x] = f'{base}@{name[1:]}' + (f'#{idx}' if idx else '')
                new_results.append((ren[x], w))
            op.results = new_results
        yields = [ren.get(y, y) for y in yields]
        defined = {x for op in ops for (x, w) in op.results}
        captures = []
        for op in ops:
            for o in op.operands:
                if o not in defined and o not in captures:
                    captures.append(o)
        for y in yields:
            if y not in defined and y not in captures:
                captures.append(y)
        results = [(f'{name}#{k}' if len(types) > 1 else name, type_width(t)) for k, t in enumerate(types)]
        return Op('process', results, captures, body=ops, yields=yields, captures=captures)

    def word_level(self):
        """Bit-sliced logic back to word-level logic. The front end leaves
        word-wide operations computed one bit at a time: bit j of a result is
        the reduction (icmp ne/eq of a concat with 0) or the and/or/xor of bit
        j of several words, and the bits are concatenated again. Each such
        bit is bit j of a word-level operation on those words (exact: and,
        or and xor are bitwise; a reduction or is the or of its bits); the
        word-level operation, created once, is shared by every bit position
        that uses it, and a concat of consecutive bits of one word is a slice
        of it."""
        defs = {r: op for op in self.ops for (r, _) in op.results}
        width = self.width
        order = self._topo(defs)
        synth, made, uses = {}, [], {}

        def mk(kind, operands, w, **kw):
            key = (kind, tuple(operands), tuple(sorted(kw.items())))
            if key not in synth:
                name = f'%wl{len(synth)}'
                op = Op(kind, [(name, w)], list(operands), **kw)
                synth[key] = name
                made.append(op)
                width[name] = w
                defs[name] = op
            return synth[key]

        def zero(v):
            op = defs.get(v)
            return op is not None and op.kind == 'const' and op.value == 0

        def ones(w):
            return mk('const', [], w, value=mask_of(w))

        prov = {}
        for v in order:
            op = defs[v]
            if width.get(v) != 1 or len(op.results) != 1 or op.kind == 'process':
                continue
            res = None
            if op.kind == 'extract':
                res = (op.operands[0], op.lo)
            elif op.kind == 'bitcast' and width.get(op.operands[0]) == 1:
                res = prov.get(op.operands[0])
            elif op.kind in ('and', 'or', 'xor'):
                ps = [prov.get(o) for o in op.operands]
                if all(ps) and len({p[1] for p in ps}) == 1 and len({width[p[0]] for p in ps}) == 1 \
                        and len({p[0] for p in ps}) > 1:
                    res = (mk(op.kind, [p[0] for p in ps], width[ps[0][0]]), ps[0][1])
            elif op.kind == 'icmp' and op.pred in ('ne', 'eq') and zero(op.operands[1]):
                c = defs.get(op.operands[0])
                bits = c.operands if c is not None and c.kind == 'concat' else [op.operands[0]]
                ps = [prov.get(o) if width.get(o) == 1 else None for o in bits]
                if all(ps) and len({p[1] for p in ps}) == 1 and len({width[p[0]] for p in ps}) == 1:
                    W = width[ps[0][0]]
                    e = mk('or', [p[0] for p in ps], W) if len({p[0] for p in ps}) > 1 else ps[0][0]
                    if op.pred == 'eq':
                        e = mk('xor', [e, ones(W)], W)
                    res = (e, ps[0][1])
            if res is not None:
                prov[v] = res
                uses[res[0]] = uses.get(res[0], 0) + 1
        # rewrite: a bit whose word-level operation serves two bits or more
        # becomes a bit of it; a concat of consecutive bits of a word, a slice
        changed = 0
        for v in order:
            op = defs[v]
            p = prov.get(v)
            if p is not None and op.kind in ('and', 'or', 'xor', 'icmp') and uses.get(p[0], 0) >= 2:
                op.kind, op.operands, op.lo = 'extract', [p[0]], p[1]
                changed += 1
            elif op.kind == 'concat' and len(op.operands) > 1:
                ps = [prov.get(o) if width.get(o) == 1 else None for o in op.operands]
                if all(ps) and len({q[0] for q in ps}) == 1:
                    lo = ps[-1][1]
                    if all(q[1] == lo + len(ps) - 1 - i for i, q in enumerate(ps)):
                        e = ps[0][0]
                        if lo == 0 and width[e] == len(ps):
                            op.kind, op.operands = 'bitcast', [e]
                        else:
                            op.kind, op.operands, op.lo = 'extract', [e], lo
                        changed += 1
        # the synthesized ops that a rewrite uses join the module
        used = {o for op in self.ops for o in op.operands}
        live = []
        frontier = [x for x in made if x.results[0][0] in used]
        seen = set()
        while frontier:
            x = frontier.pop()
            if id(x) in seen:
                continue
            seen.add(id(x))
            live.append(x)
            for o in x.operands:
                if o in defs and defs[o] in made:
                    frontier.append(defs[o])
        self.ops += live
        for x in live:
            if x.kind == 'const':
                self.consts[x.results[0][0]] = x
        self.word_level_stats = (changed, len(live))

    def _topo(self, defs):
        """The top-level values, operands first (state and inputs cut)."""
        order, state = [], {}
        for v0 in defs:
            if v0 in state:
                continue
            stack = [(v0, False)]
            while stack:
                v, done = stack.pop()
                if done:
                    if state.get(v) != 2:
                        state[v] = 2
                        order.append(v)
                    continue
                if state.get(v):
                    continue
                state[v] = 1
                stack.append((v, True))
                op = defs[v]
                if op.kind == 'process':
                    continue
                for o in op.operands:
                    if o in defs and not state.get(o):
                        stack.append((o, False))
        return order



def parse_dpi_decl(line):
    """A sim.func.dpi declaration: its C name and arguments [(dir, width)]."""
    m = re.match(r'\s*sim\.func\.dpi (?:private )?@([\w$.]+)\((.*)\)(?: attributes (\{.*\}))?\s*$', line)
    if not m:
        raise Unsupported(f'DPI declaration {line.strip()[:120]}')
    args = []
    for it in foldsim_cpu.split_top(m.group(2)) if m.group(2).strip() else []:
        d, rest = it.split(' ', 1)
        ty = rest.rsplit(':', 1)[1]
        if d not in ('in', 'out', 'return'):
            raise Unsupported(f'DPI argument {it}')
        args.append((d, type_width(ty)))
    cname = m.group(1)
    if m.group(3):
        vm = re.search(r'verilogName = "([^"]+)"', m.group(3))
        if vm:
            cname = vm.group(1)
    rets = [a for a in args if a[0] == 'return']
    if len(rets) > 1 or any(w not in (1, 8, 16, 32, 64) for d, w in rets):
        raise Unsupported(f'DPI return of {cname}')
    return {'cname': cname, 'args': args}


# ---------------------------------------------------------------------------
# Code generation

def c_word(w, k):
    """The width of word k of a w-bit value."""
    return min(64, w - 64 * k) if w > 64 else w


class Gen:
    """C++ for one unit."""

    def __init__(self, u, k, lanes=LANES):
        self.u, self.k, self.lanes = u, k, lanes
        # 64-bit locals everywhere: typing scalar code by width (bool, uint32_t)
        # measured slower (conversions), so it is only an experiment's option
        self.assume = not os.environ.get('FOLDSIM_CPU_BATCH_NO_ASSUME')
        self.gating = not os.environ.get('FOLDSIM_CPU_BATCH_NO_GATE')
        self.defs = {}        # value -> Op (top-level; processes for each result)
        for op in u.ops:
            for (r, w) in op.results:
                self.defs[r] = op
        self.state_of = {}    # value -> state row (registers, read data registers)
        self.rows = 0
        # rows: a port's words are 64-bit (the interface); every other row is
        # stored at its word's size, a block's rows of all its lanes (the
        # state's footprint is a large part of an evaluation's cost in situ,
        # where it is cold: with vector lanes, 64-bit rows of 1-bit registers
        # took SmallBoom4's L1 data misses to 4x the scalar models')
        self.pack = not os.environ.get('FOLDSIM_CPU_BATCH_NO_PACK')
        self.direct = set()   # registers whose next value is stored in place (emit_fn)
        self.row_loc = []     # row -> (array, index)
        self.nrow = {'s': 0, 's32': 0, 's16': 0, 's8': 0}
        self.port_row = []    # per batch.json port, its first row
        self.bport = []       # batch.json ports
        used = set()
        for op in u.ops:
            used.update(op.operands)
        for (_, nx, _) in u.regs:
            used.add(nx)
        for (_, mem, a, e) in u.reads:
            used.update([a] + ([e] if e else []))
        for wr in u.writes:
            used.update(x for x in wr[1:] if x)
        for c in u.ccalls:
            used.update(c.operands + ([c.enable] if c.enable else []))
        used.update(u.outputs)
        self.in_row = {}
        for (d, n, ssa, w) in u.ports:
            if d == 'in' and ssa not in used:
                continue   # unused: no port (links into it are dropped)
            self.bport.append({'name': n, 'bits': w, 'dir': d, 'words': nwords(w)})
            r = self.alloc(w, wide=True)
            self.port_row.append(r)
            if d == 'in':
                self.in_row[ssa] = r
        self.out_rows = []
        oi = 0
        for (d, n, ssa, w) in u.ports:
            if d == 'out':
                idx = next(i for i, p in enumerate(self.bport) if p['name'] == n and p['dir'] == 'out')
                self.out_rows.append((self.port_row[idx], w, u.outputs[oi]))
                oi += 1
        for (r, nx, w) in u.regs:
            self.state_of[r] = self.alloc(w)
        for c in u.ccalls:
            for (r, w) in c.results:
                self.state_of[r] = self.alloc(w)
        self.read_kind = {}
        for (r, mem, a, e) in u.reads:
            m = u.mems[mem]
            if m['rlat'] == 0:
                self.read_kind[r] = 'comb'
            elif m['ruw'] == 'old' and r not in u.rw_reads:
                self.read_kind[r] = 'old'
                self.state_of[r] = self.alloc(m['width'])
            else:
                self.read_kind[r] = 'new'
                self.state_of[r + '$addr'] = self.alloc(64)
                self.state_of[r + '$en'] = self.alloc(1)
        # a memory of words up to 32 bits is an array of its words' size (the
        # footprint of a large memory is the cost of touching it), a wider
        # one rows of 64-bit words
        self.mem_row = {}
        self.mem_field = {}   # memory -> (member, C type)
        for name, m in u.mems.items():
            if m['width'] <= 32:
                ct = 'uint8_t' if m['width'] <= 8 else 'uint16_t' if m['width'] <= 16 else 'uint32_t'
                self.mem_field[name] = (f'm{len(self.mem_field)}', ct)
                continue
            first = self.alloc(64 * m['depth'] * nwords(m['width']), wide=True)
            self.mem_row[name] = self.row_loc[first][1]   # its index in s
        self.memo = {}        # process -> (executed row, [(capture, row)], [(result, row)])
        for op in u.ops:
            if op.kind != 'process':
                continue
            ex = self.alloc(1)
            caps = []
            for c in op.captures:
                caps.append((c, self.alloc(self.width_of(c))))
            res = []
            for (r, w) in op.results:
                res.append((r, self.alloc(w)))
            self.memo[id(op)] = (ex, caps, res)
        self.read_of = {r: (mem, a, e) for (r, mem, a, e) in u.reads}
        self.n = 0

    def alloc(self, w, wide=False):
        """Rows for a value of w bits (wide: all 64-bit, consecutive in s);
        the first."""
        first = self.rows
        for j in range(nwords(w)):
            cw = 64 if (wide or not self.pack) else c_word(w, j)
            arr = 's' if cw > 32 else 's32' if cw > 16 else 's16' if cw > 8 else 's8'
            self.row_loc.append((arr, self.nrow[arr]))
            self.nrow[arr] += 1
            self.rows += 1
        return first

    def st(self, row, lane='l'):
        """State row `row` of lane `lane`, as a C lvalue."""
        arr, i = self.row_loc[row]
        return f'B->{arr}[{i}][{lane}]'

    def width_of(self, v):
        if v in self.u.width:
            return self.u.width[v]
        raise Unsupported(f'no width for {v}')

    # -- the graph -----------------------------------------------------------
    def operands_of(self, v):
        """The values v's computation reads in this cycle (none for state)."""
        if v in self.in_row or v in self.state_of:
            return []
        if v in self.read_of:
            mem, a, e = self.read_of[v]
            if self.read_kind[v] == 'comb':
                return [a] + ([e] if e else [])
            return []
        op = self.defs.get(v)
        if op is None:
            raise Unsupported(f'undefined value {v}')
        return op.operands

    def cone(self, roots):
        """The values roots need, dependencies first."""
        order, done, onstack = [], set(), set()
        for r in roots:
            stack = [(r, False)]
            while stack:
                v, expanded = stack.pop()
                if expanded:
                    onstack.discard(v)
                    if v not in done:
                        done.add(v)
                        order.append(v)
                    continue
                if v in done:
                    continue
                if v in onstack:
                    raise Unsupported(f'a combinational loop through {v}')
                onstack.add(v)
                stack.append((v, True))
                for o in self.operands_of(v):
                    if o not in done:
                        stack.append((o, False))
        return order

    def node(self, v):
        """The node that computes v: its op, or the value itself (read ports,
        state, inputs)."""
        op = self.defs.get(v)
        return op if op is not None else v

    def levels(self, order):
        """Per value, its stage: even stages are vector loops, odd ones the
        scalar loops of processes."""
        lv = {}
        for v in order:
            ops = self.operands_of(v)
            base = max((lv[o] for o in ops), default=0)
            op = self.defs.get(v)
            if op is not None and op.kind == 'process':
                lv[v] = base + 1 if base % 2 == 0 else base + 2
            else:
                lv[v] = base if base % 2 == 0 else base + 1
        return lv

    # -- expressions ---------------------------------------------------------
    def fresh(self):
        self.n += 1
        return f'v{self.n}'

    def emit_fn(self, name, roots, sinks):
        """A function over a block's lanes [l0, l1). sinks: (value, store, gate,
        hold[, in_place]): store(words) -> the lines that consume value, run in
        the stage that defines it, right after value; gate: None, or the
        literals ((cond, polarity), ...) under all of which the consumer keeps
        its current value (hold() -> its lines) and value need not be computed;
        in_place: (register, store_in_place), a register's next value that may
        be stored into the register itself (see below). Even stages are vector
        loops, odd ones the processes' scalar loops.

        With one lane, the values only gated consumers of the same gate need
        are computed under it (as arcilator computes a register's next value
        under its enable)."""
        sinks = [tuple(sk) + (None, None, None)[:5 - len(sk)] for sk in sinks]
        roots_ = []
        for (r, fn, gate, hold, alt) in sinks:
            roots_.append(r)
            for (c, pol) in gate or ():
                roots_.append(c)
        order = self.cone(roots_)
        # one lane: every loop is scalar, one stage (processes may then be
        # gated like any value); vector lanes: processes are scalar stages
        lv = self.levels(order) if self.lanes > 1 else {v: 0 for v in order}
        nst = max(lv.values(), default=0) + 1
        uses = {}
        users = {}
        for v in order:
            for o in self.operands_of(v):
                uses.setdefault(o, set()).add(lv[v])
                users.setdefault(o, []).append(v)
        # the gate each value is exclusive to, or 'U'
        owner = {}
        root_owner = {}
        for (r, fn, gate, hold, alt) in sinks:
            g = gate if (gate and self.lanes == 1) else 'U'
            root_owner.setdefault(r, set()).add(g)
            for (c, pol) in gate or ():
                root_owner.setdefault(c, set()).add('U')
        for v in reversed(order):
            ows = set(root_owner.get(v, ()))
            for x in users.get(v, ()):
                ows.add(owner[x])
            ow = next(iter(ows)) if len(ows) == 1 else 'U'
            if ow != 'U':
                op = self.defs.get(v)
                if (op is not None and op.kind == 'process' and self.lanes > 1) or not self.is_computed(v) \
                        or any(lv[c] > lv[v] for (c, pol) in ow):
                    ow = 'U'
            owner[v] = ow
        spilled = {v for v in order if any(s != lv[v] for s in uses.get(v, ())) and self.is_computed(v)}
        # A register's next value is stored into the register (no temporary,
        # no commit copy, a hold no store) when no stage after the one that
        # stores it reads the register. In that stage, a reader emitted after
        # the store uses the value loaded before it: the register is loaded
        # (if this stage reads it) just before it is stored, a sink's own
        # value or literal that is a register at the stage's start; a value
        # under a gate (one lane) reading it disqualifies (its gate's block
        # starts from the values loaded before the gates).
        reads_at, late, gated = {}, {}, set()
        for (r, fn, gate, hold, alt) in sinks:
            for x in [r] + [c for (c, pol) in gate or ()]:
                reads_at.setdefault(x, set()).add(lv.get(r, 0))
                late.setdefault(x, set()).add(lv.get(r, 0))
        for v in order:
            for o in self.operands_of(v):
                reads_at.setdefault(o, set()).add(lv[v])
                if owner[v] != 'U':
                    gated.add(o)
        preload = {}
        sk2 = []
        for sk in sinks:
            (r, fn, gate, hold, alt) = sk
            if alt is not None:
                reg, dfn = alt
                S = lv.get(r, 0)
                if reg not in gated and all(x <= S for x in reads_at.get(reg, ())):
                    self.direct.add(reg)
                    for x in late.get(reg, ()):
                        preload.setdefault(x, []).append(reg)
                    sk = (r, dfn, gate, lambda: [], reg)
                else:
                    sk = (r, fn, gate, hold, None)
            sk2.append(sk)
        sinks = sk2
        lines = [f'static inline __attribute__((always_inline)) void {name}(blk_t* __restrict B, int l0, int l1) {{']
        for v in sorted(spilled, key=order.index):
            for k in range(nwords(self.width_of(v))):
                lines.append(f'  alignas(64) uint64_t T{self.cid(v)}_{k}[{self.lanes}];')
        emitted = set()

        def emit_vals(vals, env, body, odd, after=None):
            # a value's spill and consumers right after it, not all at the
            # stage's end: every value would then live to the end, and a large
            # loop's registers spill to a stack frame of that size (the
            # SmallBoom tile's edge: 117 KB, 57 KB in place and interleaved)
            for v in vals:
                op = self.defs.get(v)
                if not (op is not None and id(op) in emitted):
                    if op is not None and op.kind == 'process':
                        self.emit_process(op, env, body)
                    else:
                        self.emit_value(v, env, body)
                    if op is not None:
                        emitted.add(id(op))
                if v in spilled:
                    for k, x in enumerate(self.ref(v, env, body)):
                        body.append(f'T{self.cid(v)}_{k}[l] = {x};')
                if after:
                    after(v, env, body)

        def store(sk, env, body, s):
            (r, fn, gate, hold, reg) = sk
            if reg is not None and s in reads_at.get(reg, ()):
                self.ref(reg, env, body)   # read in this stage: loaded before it is stored
            return fn(self.ref(r, env, body))

        for s in range(nst):
            vals = [v for v in order if lv[v] == s and self.is_computed(v)]
            snk = [sk for sk in sinks if lv.get(sk[0], 0) == s]
            if not vals and not snk:
                continue
            body = []
            env = {}
            for reg in preload.get(s, ()):
                self.ref(reg, env, body)
            by_root, done = {}, set()
            for i, sk in enumerate(snk):
                if not (sk[2] and self.lanes == 1):
                    by_root.setdefault(sk[0], []).append(i)

            def after(v, env_, body_, s=s):
                for i in by_root.get(v, ()):
                    if i not in done:
                        done.add(i)
                        body_.extend(store(snk[i], env_, body_, s))
            emit_vals([v for v in vals if owner[v] == 'U'], env, body, s % 2 == 1, after)
            gates = []
            for v in vals:
                if owner[v] != 'U' and owner[v] not in gates:
                    gates.append(owner[v])
            for i, (r, fn, gate, hold, alt) in enumerate(snk):
                g = gate if (gate and self.lanes == 1) else 'U'
                if g == 'U':
                    if i not in done:
                        body += store(snk[i], env, body, s)
                elif g not in gates:
                    gates.append(g)
            for g in gates:
                # computed when any literal is false: the consumers update
                lits = ' && '.join(f'({self.ref(c, env, body)[0]} {"!=" if pol else "=="} 0)' for (c, pol) in g)
                genv, gbody, ghold = dict(env), [], []
                emit_vals([v for v in vals if owner[v] == g], genv, gbody, False)
                for (r, fn, gate, hold, alt) in snk:
                    if gate == g:
                        gbody += fn(self.ref(r, genv, gbody))
                        ghold += hold()
                body.append(f'if (!({lits})) {{')
                body += ['  ' + x for x in gbody]
                if ghold:
                    body.append('} else {')
                    body += ['  ' + x for x in ghold]
                body.append('}')
            # an iteration is one instance: it reads and writes its lane's
            # column alone, so no iteration depends on another's accesses
            # (assume_safety: the memories' indexed reads otherwise stop the
            # vectorizer, their bounds unknown)
            hdr = '  _Pragma("clang loop vectorize(assume_safety) interleave(enable)")' if s % 2 == 0 else ''
            if hdr:
                lines.append(hdr)
            lines.append('  for (int l = l0; l < l1; ++l) {')
            lines += ['    ' + b for b in body]
            lines.append('  }')
        lines.append('}')
        return lines

    def hold_gate(self, nx, reg):
        """The literals ((cond, polarity), ...) under all of which nx is reg
        itself (a register's hold: mux chains whose other branches do not
        hold), or None."""
        def base(v):
            while v in self.defs and self.defs[v].kind == 'bitcast':
                v = self.defs[v].operands[0]
            return v
        lits = []
        v = base(nx)
        while True:
            if v == reg:
                return tuple(lits) if lits else None
            op = self.defs.get(v)
            if op is None or op.kind != 'mux':
                return None
            c, a, b = op.operands
            if base(b) == reg or self.holds(b, reg):
                lits.append((c, False))
                v = base(b)
            elif base(a) == reg or self.holds(a, reg):
                lits.append((c, True))
                v = base(a)
            else:
                return None

    def holds(self, v, reg, depth=0):
        """v may be reg through a chain of muxes."""
        while v in self.defs and self.defs[v].kind == 'bitcast':
            v = self.defs[v].operands[0]
        if v == reg:
            return True
        op = self.defs.get(v)
        if op is None or op.kind != 'mux' or depth > 16:
            return False
        return self.holds(op.operands[1], reg, depth + 1) or self.holds(op.operands[2], reg, depth + 1)

    def is_computed(self, v):
        """v is computed by code (not read from state or an input)."""
        if v in self.in_row or v in self.state_of:
            return False
        op = self.defs.get(v)
        return op is None or op.kind != 'const'

    def cid(self, v):
        if not hasattr(self, '_cid'):
            self._cid = {}
        if v not in self._cid:
            self._cid[v] = len(self._cid)
        return self._cid[v]

    def ref(self, v, env, body):
        """v's words as C expressions (locals or literals) in the current
        stage: emitted earlier in it, loaded from state, an input or a spill."""
        if v in env:
            return env[v]
        w = self.width_of(v)
        op = self.defs.get(v)
        if op is not None and op.kind == 'const':
            env[v] = [f'{(op.value >> (64 * k)) & W64}ull' for k in range(nwords(w))]
            return env[v]
        if v in self.in_row:
            row = self.in_row[v]
        elif v in self.state_of:
            row = self.state_of[v]
        else:
            row = None
        words = []
        for k in range(nwords(w)):
            src = self.st(row + k) if row is not None else f'T{self.cid(v)}_{k}[l]'
            words.append(self.local(body, src, c_word(w, k)))
            if self.assume and c_word(w, k) < 64:
                # a word in memory holds its bits only: known to the compiler
                body.append(f'__builtin_assume({words[-1]} <= {mask_of(c_word(w, k))}ull);')
        env[v] = words
        return words

    def local(self, body, expr, w=64):
        """A 64-bit local of the value of expr (a word of w bits at most).

        Not const: a const integer local with an initializer is usable in constant expressions, and
        clang (18) then tries to evaluate every reference to it as a constant, walking the initializer
        chain again each time without remembering a failure. On a deep, reconverging value graph that
        is exponential in the front end (an H100 VX_tcu_block kernel: > 50 min, 6.5 s without const).
        The optimizer sees the same SSA values either way."""
        t = self.fresh()
        body.append(f'uint64_t {t} = {expr};')
        return t

    def bits(self, words, w, lo, n):
        """C expression (64-bit) of bits [lo, lo+n) (n <= 64) of a w-bit value."""
        if n == 0:
            return '0ull'
        k, sh = lo // 64, lo % 64
        x = f'(uint64_t){words[k]}' if not words[k].endswith('ull') else words[k]
        e = f'({x} >> {sh})' if sh else x
        if sh and sh + n > 64 and k + 1 < len(words):
            e = f'({e} | ((uint64_t){words[k + 1]} << {64 - sh}))'
        if n < 64 and lo + n < w and not (lo == 0 and n >= w):
            e = f'({e} & {mask_of(n)}ull)'
        elif n < 64 and sh and sh + n > 64:
            e = f'({e} & {mask_of(n)}ull)'
        return e

    def from_parts(self, body, w, parts):
        """A w-bit value from (offset, words, width) parts."""
        out = []
        for j in range(nwords(w)):
            lo, hi = 64 * j, min(64 * j + 64, w)
            terms = []
            for off, pw, pwidth in parts:
                a, b = max(lo, off), min(hi, off + pwidth)
                if a >= b:
                    continue
                e = self.bits(pw, pwidth, a - off, b - a)
                terms.append(f'({e} << {a - lo})' if a > lo else e)
            out.append(self.local(body, ' | '.join(terms) if terms else '0ull', c_word(w, j)))
        return out

    def masked(self, body, w, k, e):
        cw = c_word(w, k)
        return self.local(body, f'({e}) & {mask_of(cw)}ull' if cw < 64 else e, cw)

    def emit_value(self, v, env, body):
        if v in self.read_of:
            mem, a, e = self.read_of[v]
            if self.read_kind[v] == 'new':
                # the registered address and enable select the word after the writes
                ra = self.local(body, self.st(self.state_of[v + "$addr"]))
                re_ = self.local(body, self.st(self.state_of[v + "$en"]))
                env[v] = self.mem_read(body, mem, [ra], [re_])
                return
            env[v] = self.mem_read(body, mem, self.ref(a, env, body), self.ref(e, env, body) if e else None)
            return
        op = self.defs[v]
        if op.kind == 'const':
            self.ref(v, env, body)
            return
        self.emit_op(op, env, body)

    def mem_read(self, body, mem, addr, en):
        m = self.u.mems[mem]
        K = nwords(m['width'])
        inb = f'({addr[0]} < {m["depth"]}ull)' + ''.join(f' && ({x} == 0)' for x in addr[1:])
        cond = f'({inb})' + (f' && ({en[0]} != 0)' if en else '')
        ok = self.local(body, f'(uint64_t)({cond})', 1)
        ix = self.local(body, f'{ok} ? {addr[0]} : 0ull')
        if self.lanes > 1:
            # vector lanes: the word at the index (in range) loaded whatever
            # the condition (a gather, not a branch), then selected
            ws = [self.local(body, self.mem_word(mem, ix, k)) for k in range(K)]
            return [self.local(body, f'{ok} ? {x} : 0ull', c_word(m['width'], k)) for k, x in enumerate(ws)]
        return [self.local(body, f'{ok} ? {self.mem_word(mem, ix, k)} : 0ull', c_word(m['width'], k)) for k in range(K)]

    def block_layout(self):
        """With one lane a block (a strided class: an instance's state): its bytes, sizeof(blk_t) as the C++
        compiler lays it out (natural alignment, 8 for the block), its memories' (offset, bytes), and the offsets of
        the narrow memories' fields; else (0, [], {}). The generated code asserts them (static_assert)."""
        if self.lanes != 1:
            return 0, [], {}
        mems = [(8 * row, 8 * self.u.mems[m]['depth'] * nwords(self.u.mems[m]['width']))
                for m, row in self.mem_row.items()]
        off = 8 * max(1, self.nrow['s'])
        for a, sz in (('s32', 4), ('s16', 2), ('s8', 1)):
            off += sz * self.nrow[a]
        fields = {}
        for m, (f, ct) in self.mem_field.items():
            sz = {'uint8_t': 1, 'uint16_t': 2, 'uint32_t': 4}[ct]
            off = (off + sz - 1) // sz * sz
            fields[f] = off
            mems.append((off, sz * self.u.mems[m]['depth']))
            off += sz * self.u.mems[m]['depth']
        return (off + 7) // 8 * 8, sorted(mems), fields

    def mem_word(self, mem, ix, k, lane='l'):
        """Word k of memory mem's word ix, as a C lvalue."""
        if mem in self.mem_field:
            return f'B->{self.mem_field[mem][0]}[{ix}][{lane}]'
        K = nwords(self.u.mems[mem]['width'])
        return f'B->s[{self.mem_row[mem]} + ({ix}) * {K} + {k}][{lane}]'

    def emit_op(self, op, env, body):
        (r, w) = op.results[0]
        K = nwords(w)
        kind = op.kind
        if kind in ('bitcast',):
            env[r] = self.ref(op.operands[0], env, body)
            return
        ops = [self.ref(o, env, body) for o in op.operands]
        ows = [self.width_of(o) for o in op.operands]
        if kind in ('and', 'or', 'xor'):
            sym = {'and': ' & ', 'or': ' | ', 'xor': ' ^ '}[kind]
            env[r] = [self.local(body, sym.join(x[k] for x in ops), c_word(w, k)) for k in range(K)]
            return
        if kind in ('add', 'sub', 'mul'):
            if w <= 64:
                sym = {'add': ' + ', 'sub': ' - ', 'mul': ' * '}[kind]
                env[r] = [self.masked(body, w, 0, sym.join(x[0] for x in ops))]
                return
            if kind == 'mul':
                if K != 2:
                    raise Unsupported(f'a {w}-bit multiplication')
                # the low 128 bits: a0 b0 + (a0 b1 + a1 b0) << 64
                acc = ops[0]
                for b in ops[1:]:
                    lo = self.local(body, f'{acc[0]} * {b[0]}')
                    hi = self.local(body, f'(uint64_t)(((unsigned __int128){acc[0]} * {b[0]}) >> 64) + '
                                          f'{acc[0]} * {b[1]} + {acc[1]} * {b[0]}')
                    acc = [lo, self.masked(body, w, 1, hi)]
                env[r] = acc
                return
            acc = ops[0]
            for b in ops[1:]:
                words, carry = [], '0ull'
                for k in range(K):
                    x, y = acc[k], b[k]
                    if kind == 'add':
                        s = self.local(body, f'{x} + {y}')
                        t = self.local(body, f'{s} + {carry}')
                        carry = self.local(body, f'(uint64_t)(({s} < {x}) | ({t} < {s}))')
                    else:
                        s = self.local(body, f'{x} - {y}')
                        t = self.local(body, f'{s} - {carry}')
                        carry = self.local(body, f'(uint64_t)(({x} < {y}) | ({s} < {carry}))')
                    words.append(t)
                words[-1] = self.masked(body, w, K - 1, words[-1])
                acc = words
            env[r] = acc
            return
        if kind in ('divu', 'modu'):
            # a zero divisor divides by 1 (arcilator's lowering, CombToArith):
            # the quotient is the dividend, the remainder 0
            if w > 64:
                raise Unsupported(f'a {w}-bit division')
            a, b = ops[0][0], ops[1][0]
            e = f'({b} == 0 ? {a} : {a} / {b})' if kind == 'divu' else f'({b} == 0 ? 0ull : {a} % {b})'
            env[r] = [self.local(body, e, w)]
            return
        if kind == 'mux':
            c = ops[0][0]
            env[r] = [self.local(body, f'{c} ? {a} : {b}', c_word(w, k)) for k, (a, b) in enumerate(zip(ops[1], ops[2]))]
            return
        if kind == 'extract':
            iw = ows[0]
            env[r] = [self.local(body, self.bits(ops[0], iw, op.lo + 64 * k, c_word(w, k)), c_word(w, k)) for k in range(K)]
            return
        if kind == 'concat':
            parts, off = [], w
            for x, xw in zip(ops, ows):
                off -= xw
                parts.append((off, x, xw))
            env[r] = self.from_parts(body, w, parts)
            return
        if kind == 'replicate':
            xw = ows[0]
            if xw == 1:
                # every word all ones or all zeros: one negation shared by the words, not a term per bit
                m = self.local(body, f'(0ull - (uint64_t){ops[0][0]})' + (f' & {mask_of(w)}ull' if w < 64 else ''),
                               min(w, 64))
                env[r] = [m if w <= 64 or c_word(w, j) == 64 else self.masked(body, w, j, m) for j in range(nwords(w))]
                return
            env[r] = self.from_parts(body, w, [(i * xw, ops[0], xw) for i in range(w // xw)])
            return
        if kind == 'parity':
            xs = ' ^ '.join(ops[0])
            env[r] = [self.local(body, f'(uint64_t)__builtin_parityll({xs})', 1)]
            return
        if kind == 'icmp':
            env[r] = [self.local(body, f'(uint64_t)({self.icmp(op.pred, ops[0], ops[1], ows[0])})', 1)]
            return
        if kind in ('shl', 'shru', 'shrs'):
            env[r] = self.shift(body, kind, ops[0], ops[1], w)
            return
        raise Unsupported(f'op {kind}')

    def icmp(self, pred, a, b, w):
        if pred in ('eq', 'ceq', 'weq'):
            return ' && '.join(f'({x} == {y})' for x, y in zip(a, b))
        if pred in ('ne', 'cne', 'wne'):
            return '!(' + ' && '.join(f'({x} == {y})' for x, y in zip(a, b)) + ')'
        signed = pred[0] == 's'
        K = len(a)
        top = c_word(w, K - 1)

        def key(x, k):
            # the signed order is the unsigned order of the sign bit flipped
            if signed and k == K - 1:
                return f'({x} ^ {1 << (top - 1)}ull)'
            return x

        def lt(p, q):
            e = None
            for k in range(K):    # low word first; the high word decides
                x, y = key(p[k], k), key(q[k], k)
                e = f'({x} < {y})' if e is None else f'(({x} < {y}) || (({x} == {y}) && {e}))'
            return e
        base = pred[1:]
        if base == 'lt':
            return lt(a, b)
        if base == 'gt':
            return lt(b, a)
        if base == 'le':
            return f'!{lt(b, a)}'
        if base == 'ge':
            return f'!{lt(a, b)}'
        raise Unsupported(f'icmp {pred}')

    def shift(self, body, kind, a, b, w):
        K = len(a)
        big = ' || '.join(f'({x} != 0)' for x in b[1:]) or '0'
        amt = b[0]
        if K == 1:
            if kind == 'shl':
                e = f'(({big}) || {amt} >= {w}ull) ? 0ull : (((uint64_t){a[0]} << ({amt} & 63)) & {mask_of(w)}ull)'
            elif kind == 'shru':
                e = f'(({big}) || {amt} >= {w}ull) ? 0ull : ((uint64_t){a[0]} >> ({amt} & 63))'
            else:
                sx = self.local(body, f'(uint64_t)(((int64_t)((uint64_t){a[0]} << {64 - w})) >> {64 - w})')
                fill = self.local(body, f'(uint64_t)((int64_t){sx} >> 63)')
                e = (f'((({big}) || {amt} >= {w}ull) ? {fill} : (uint64_t)((int64_t){sx} >> ({amt} & 63)))'
                     f' & {mask_of(w)}ull')
            return [self.local(body, e, w)]
        over = self.local(body, f'(uint64_t)(({big}) || {amt} >= {w}ull)')
        q = self.local(body, f'{amt} >> 6')
        sh = self.local(body, f'{amt} & 63')
        topw = c_word(w, K - 1)
        if kind == 'shrs':
            sign = self.local(body, f'0ull - (((uint64_t){a[K - 1]} >> {topw - 1}) & 1)')
            ext = list(a[:-1]) + [self.local(body, f'(uint64_t){a[K - 1]} | ({sign} << {topw})') if topw < 64 else a[K - 1]]
            fill = sign
        else:
            ext, fill = list(a), '0ull'

        def word(j):
            return f'((uint64_t){ext[j]})' if 0 <= j < K else fill
        out = []
        if self.lanes > 1:
            # vector lanes: branch-free (a chain of conditionals becomes a
            # switch, which stops the vectorizer): a shift by 0..63 is
            # (lo >> sh) | ((hi << 1) << (63 - sh)), the word offset an
            # or of masked candidates
            for j in range(K):
                cands = []
                for qq in range(K):
                    if kind == 'shl':
                        hi, lo = word(j - qq), word(j - qq - 1)
                        cand = f'(({hi} << {sh}) | (({lo} >> 1) >> (63 - {sh})))'
                    else:
                        lo, hi = word(j + qq), word(j + qq + 1)
                        cand = f'(({lo} >> {sh}) | (({hi} << 1) << (63 - {sh})))'
                    cands.append(f'((0ull - (uint64_t)({q} == {qq}ull)) & {cand})')
                e = self.local(body, ' | '.join(cands))
                out.append(self.local(body, f'{over} ? {fill} : {e}'))
            if topw < 64:
                out[-1] = self.local(body, f'{out[-1]} & {mask_of(topw)}ull')
            return out
        for j in range(K):
            e = fill
            for qq in range(K):
                if kind == 'shl':
                    hi, lo = word(j - qq), word(j - qq - 1)
                    cand = f'({sh} ? (({hi} << {sh}) | ({lo} >> (64 - {sh}))) : {hi})'
                else:
                    lo, hi = word(j + qq), word(j + qq + 1)
                    cand = f'({sh} ? (({lo} >> {sh}) | ({hi} << (64 - {sh}))) : {lo})'
                e = f'({q} == {qq}ull ? {cand} : {e})'
            out.append(self.local(body, f'{over} ? {fill} : {e}'))
        if topw < 64:
            out[-1] = self.local(body, f'{out[-1]} & {mask_of(topw)}ull')
        return out

    def emit_process(self, op, env, body):
        """A process's scalar code: executed when a capture changed since its
        last execution (or never executed), else its last results."""
        ex, caps, res = self.memo[id(op)]
        cw = {c: self.ref(c, env, body) for c, _ in caps}
        conds = [f'({self.st(ex)} == 0)']
        for c, row in caps:
            for k, x in enumerate(cw[c]):
                conds.append(f'({x} != {self.st(row + k)})')
        body.append(f'if ({" || ".join(conds)}) {{')
        inner, ienv = [], dict((c, cw[c]) for c, _ in caps)
        for o in op.body:
            if o.kind == 'dpi':
                self.emit_dpi(o, ienv, inner)
            elif o.kind == 'const':
                ienv[o.results[0][0]] = [f'{(o.value >> (64 * k)) & W64}ull'
                                         for k in range(nwords(o.results[0][1]))]
            else:
                self.emit_op(o, ienv, inner)
        for (r, row), y in zip(res, op.yields):
            words = ienv[y] if y in ienv else self.ref(y, env, body)
            for k, x in enumerate(words):
                inner.append(f'{self.st(row + k)} = {x};')
        for c, row in caps:
            for k, x in enumerate(cw[c]):
                inner.append(f'{self.st(row + k)} = {x};')
        inner.append(f'{self.st(ex)} = 1;')
        body += ['  ' + x for x in inner]
        body.append('}')
        for (r, row) in res:
            w = self.width_of_result(op, r)
            words = []
            for k in range(nwords(w)):
                t = self.fresh()
                body.append(f'uint64_t {t} = {self.st(row + k)};')
                words.append(t)
            env[r] = words

    def width_of_result(self, op, r):
        return dict(op.results)[r]

    def emit_dpi(self, o, env, body):
        decl = o.decl
        ins = [self.ref_in(x, env) for x in o.operands]
        iws = [self.width_of_in(x, o, env) for x in o.operands]
        args, outs, it, pre = [], [], 0, []
        ret = None
        for (d, w) in decl['args']:
            if d == 'in':
                words = ins[it]
                it += 1
                if w == 1:
                    args.append(f'(bool)({words[0]} & 1)')
                elif w in (8, 16, 32, 64):
                    args.append(f'(uint{w}_t){words[0]}')
                else:
                    t = self.fresh()
                    pre.append(f'uint64_t {t}[{nwords(w)}] = {{{", ".join(words)}}};')
                    args.append(f'reinterpret_cast<const uint32_t*>({t})')
            elif d == 'out':
                t = self.fresh()
                if w in (1, 8):
                    pre.append(f'uint8_t {t} = 0;')
                    args.append(f'&{t}')
                elif w in (16, 32, 64):
                    pre.append(f'uint{w}_t {t} = 0;')
                    args.append(f'&{t}')
                else:
                    pre.append(f'uint64_t {t}[{nwords(w)}] = {{}};')
                    args.append(f'reinterpret_cast<uint32_t*>({t})')
                outs.append((t, w))
            else:
                ret = (self.fresh(), w)
                outs.append(ret)
        del iws
        body += pre
        call = f'{decl["cname"]}({", ".join(args)});'
        if ret is not None:
            body.append(f'uint64_t {ret[0]} = (uint64_t){call}')
        else:
            body.append(call)
        # results in declaration order of the non-input arguments
        for (r, rw), (t, w) in zip(o.results, outs):
            if (t, w) == ret or w <= 64 and w in (1, 8, 16, 32, 64):
                env[r] = [self.local(body, f'(uint64_t){t} & {mask_of(w)}ull' if w < 64 else f'(uint64_t){t}', w)]
            else:
                env[r] = [self.local(body, f'{t}[{k}]' + (f' & {mask_of(c_word(w, k))}ull'
                                                         if c_word(w, k) < 64 else ''))
                          for k in range(nwords(w))]

    def ref_in(self, x, env):
        if x in env:
            return env[x]
        raise Unsupported(f'DPI argument {x} not in scope')

    def width_of_in(self, x, o, env):
        return None

    # -- the unit ------------------------------------------------------------
    def emit(self):
        u, k = self.u, self.k
        L = [f'// Generated by foldsim_cpu_kernels.py: {self.module_name} batched, {self.lanes} instances a block.',
             '#include <cstddef>', '#include <cstdint>', '#include <cstring>', '']
        protos = {}
        for op in u.ops:
            if op.kind == 'process':
                for o in op.body:
                    if o.kind == 'dpi':
                        protos[o.decl['cname']] = self.proto(o.decl)
        for c in u.ccalls:
            protos[c.decl['cname']] = self.proto(c.decl)
        for p in protos.values():
            L.append(p)
        L.append('')
        L.append('namespace {')
        L.append(f'struct blk_t {{ uint64_t s[{max(1, self.nrow["s"])}][{self.lanes}];'
                 + ''.join(f' {ct} {a}[{self.nrow[a]}][{self.lanes}];' for a, ct in
                           (('s32', 'uint32_t'), ('s16', 'uint16_t'), ('s8', 'uint8_t')) if self.nrow[a])
                 + ''.join(f' {ct} {f}[{u.mems[m]["depth"]}][{self.lanes}];' for m, (f, ct) in self.mem_field.items())
                 + ' };')
        blk, _, fields = self.block_layout()
        if blk:
            # the layout batch.json gives the engine (its snapshots leave the memories out) is the compiler's
            L.append(f'static_assert(sizeof(blk_t) == {blk}, "blk_t as block_layout");')
            for f, off in fields.items():
                L.append(f'static_assert(offsetof(blk_t, {f}) == {off}, "blk_t as block_layout");')
        L.append(f'const uint32_t kPortRow[{max(1, len(self.port_row))}] = {{'
                 + (', '.join(str(self.row_loc[r][1]) for r in self.port_row) or '0') + '};')  # (no port: a placeholder)
        # the outputs
        out_sinks = []
        for (row, w, v) in self.out_rows:
            out_sinks.append((v, lambda words, row=row: [f'{self.st(row + j)} = {x};' for j, x in enumerate(words)]))
        cb = self.emit_fn('comb_blk', None, out_sinks) if out_sinks else \
            ['static inline void comb_blk(blk_t* __restrict, int, int) {}']
        if self.lanes == 1 and out_sinks:
            # one copy of the outputs' code, shared by the edge and comb: in
            # situ both run in a cycle, and code is fetched cold
            cb[0] = cb[0].replace('static inline __attribute__((always_inline))', 'static __attribute__((noinline))')
        L += cb
        # the edge: next values into temporaries, then committed (a register's
        # stored in place where emit_fn can: no temporary, no commit)
        nxt, commit, tmps = [], [], []
        regtmp = []
        for (r, nx, w) in u.regs:
            t = f'N{len(tmps)}'
            tmps.append((t, nwords(w)))
            row = self.state_of[r]
            nxt.append((nx, lambda words, t=t: [f'{t}_{j}[l] = {x};' for j, x in enumerate(words)],
                        self.hold_gate(nx, r) if self.gating else None,
                        lambda t=t, row=row, K=nwords(w): [f'{t}_{j}[l] = {self.st(row + j)};' for j in range(K)],
                        (r, lambda words, row=row: [f'{self.st(row + j)} = {x};' for j, x in enumerate(words)])))
            regtmp.append((r, t))
            commit += [(r, f'{self.st(row + j)} = {t}_{j}[l];') for j in range(nwords(w))]
        for (r, mem, a, e) in u.reads:
            kind = self.read_kind[r]
            if kind == 'old':
                m = u.mems[mem]
                t = f'N{len(tmps)}'
                K = nwords(m['width'])
                tmps.append((t, K))
                row = self.state_of[r]
                # the word before the writes when enabled, else held
                ta = f'N{len(tmps)}'
                tmps.append((ta, 1))
                nxt.append((a, lambda words, ta=ta: [f'{ta}_0[l] = {words[0]};'] +
                            ([f'{ta}_0[l] |= (({" | ".join(words[1:])}) != 0) ? ~0ull : 0ull;']
                             if len(words) > 1 else [])))
                te = None
                if e:
                    te = f'N{len(tmps)}'
                    tmps.append((te, 1))
                    nxt.append((e, lambda words, te=te: [f'{te}_0[l] = {words[0]};']))
                rd = [f'{{ const uint64_t a_ = {ta}_0[l]; const bool ok_ = a_ < {m["depth"]}ull;',
                      f'  const bool en_ = {f"{te}_0[l] != 0" if te else "true"};',
                      f'  const uint64_t ix_ = ok_ ? a_ : 0;']
                for j in range(K):
                    rd.append(f'  {t}_{j}[l] = en_ ? (ok_ ? (uint64_t){self.mem_word(mem, "ix_", j)} : 0ull)'
                              f' : {self.st(row + j)};')
                rd.append('}')
                commit = rd + commit
                commit += [f'{self.st(row + j)} = {t}_{j}[l];' for j in range(K)]
            elif kind == 'new':
                ta = f'N{len(tmps)}'
                tmps.append((ta, 1))
                nxt.append((a, lambda words, ta=ta: [f'{ta}_0[l] = {words[0]};'] +
                            ([f'{ta}_0[l] = (({" | ".join(words[1:])}) != 0) ? ~0ull : {ta}_0[l];']
                             if len(words) > 1 else [])))
                commit.append(f'{self.st(self.state_of[r + "$addr"])} = {ta}_0[l];')
                if e:
                    te = f'N{len(tmps)}'
                    tmps.append((te, 1))
                    nxt.append((e, lambda words, te=te: [f'{te}_0[l] = {words[0]};']))
                    commit.append(f'{self.st(self.state_of[r + "$en"])} = {te}_0[l];')
                else:
                    commit.append(f'{self.st(self.state_of[r + "$en"])} = 1;')
        writes = []
        for (mem, a, d, e, mk) in u.writes:
            m = u.mems[mem]
            K = nwords(m['width'])
            ta = f'N{len(tmps)}'
            tmps.append((ta, 1))
            nxt.append((a, lambda words, ta=ta: [f'{ta}_0[l] = {words[0]};'] +
                        ([f'{ta}_0[l] = (({" | ".join(words[1:])}) != 0) ? ~0ull : {ta}_0[l];']
                         if len(words) > 1 else [])))
            td = f'N{len(tmps)}'
            tmps.append((td, K))
            nxt.append((d, lambda words, td=td: [f'{td}_{j}[l] = {x};' for j, x in enumerate(words)]))
            te = tm = None
            if e:
                te = f'N{len(tmps)}'
                tmps.append((te, 1))
                nxt.append((e, lambda words, te=te: [f'{te}_0[l] = {words[0]};']))
            if mk:
                tm = f'N{len(tmps)}'
                mw = nwords(m['mask_bits'])
                tmps.append((tm, mw))
                nxt.append((mk, lambda words, tm=tm: [f'{tm}_{j}[l] = {x};' for j, x in enumerate(words)]))
            gran = m['width'] // m['mask_bits']
            wl = [f'{{ const uint64_t a_ = {ta}_0[l];',
                  f'  if (a_ < {m["depth"]}ull' + (f' && {te}_0[l] != 0' if te else '') + ') {',
                  ]
            for j in range(K):
                w_ = self.mem_word(mem, 'a_', j)
                ct = self.mem_field[mem][1] if mem in self.mem_field else 'uint64_t'
                if tm and m['mask_bits'] > 1:
                    # the word's bits whose mask bit is set
                    mexpr = self.mask_expr(tm, m['mask_bits'], gran, j, m['width'])
                    wl.append(f'    {{ const uint64_t mk_ = {mexpr}; {w_} = ({ct})(({w_} & ~mk_) | '
                              f'({td}_{j}[l] & mk_)); }}')
                else:
                    wl.append(f'    {w_} = ({ct}){td}_{j}[l];')
            wl.append('  }')
            wl.append('}')
            writes += wl
        calls = []
        for c in u.ccalls:
            env = {}
            for x in c.operands:
                if x in env:
                    continue
                if x in self.defs and self.defs[x].kind == 'const':
                    op = self.defs[x]
                    env[x] = [f'{(op.value >> (64 * j)) & W64}ull' for j in range(nwords(self.width_of(x)))]
                    continue
                t = f'N{len(tmps)}'
                K = nwords(self.width_of(x))
                tmps.append((t, K))
                nxt.append((x, lambda words, t=t: [f'{t}_{j}[l] = {w_};' for j, w_ in enumerate(words)]))
                env[x] = [f'{t}_{j}[l]' for j in range(K)]
            cond = 'true'
            if c.enable:
                te = f'N{len(tmps)}'
                tmps.append((te, 1))
                nxt.append((c.enable, lambda words, te=te: [f'{te}_0[l] = {words[0]};']))
                cond = f'{te}_0[l] != 0'
            body = []
            self.emit_dpi(c, env, body)
            for (r, w) in c.results:
                row = self.state_of[r]
                body += [f'{self.st(row + j)} = {x};' for j, x in enumerate(env[r])]
            calls += [f'if ({cond}) {{'] + ['  ' + b for b in body] + ['}']
        L += self.emit_fn('next_blk', None, nxt) if nxt else []
        gone = {t for (r, t) in regtmp if r in self.direct}
        tmps = [x for x in tmps if x[0] not in gone]
        commit = [c[1] if isinstance(c, tuple) else c for c in commit
                  if not (isinstance(c, tuple) and c[0] in self.direct)]
        L.append('static inline __attribute__((always_inline)) void tick_blk(blk_t* __restrict B, int l0, int l1) {')
        for (t, K) in tmps:
            for j in range(K):
                L.append(f'  alignas(64) uint64_t {t}_{j}[{self.lanes}];')
        if nxt:
            L.append('  next_blk_into(B, l0, l1' + ''.join(f', {t}_{j}' for (t, K) in tmps for j in range(K)) + ');')
            if commit:
                L.append('  _Pragma("clang loop vectorize(enable)")')
                L.append('  for (int l = l0; l < l1; ++l) {')
                L += ['    ' + x for x in commit]
                L.append('  }')
            if writes:
                L.append('  for (int l = l0; l < l1; ++l) {')
                L += ['    ' + x for x in writes]
                L.append('  }')
            if calls:
                L.append('  for (int l = l0; l < l1; ++l) {')
                L += ['    ' + x for x in calls]
                L.append('  }')
        L.append('  comb_blk(B, l0, l1);')
        L.append('}')
        L.append('} // namespace')
        L.append('')
        L.append((API1 if self.lanes == 1 else API).format(k=k, lanes=self.lanes))
        src = '\n'.join(L) + '\n'
        # next_blk writes the temporaries through pointers
        if nxt:
            params = ''.join(f', uint64_t* __restrict {t}_{j}' for (t, K) in tmps for j in range(K))
            src = src.replace('void next_blk(blk_t* __restrict B, int l0, int l1) {',
                              f'void next_blk_into(blk_t* __restrict B, int l0, int l1{params}) {{')
        return src

    def mask_expr(self, tm, mask_bits, gran, j, width):
        """The 64-bit write mask of word j from the mask bits (temporaries
        tm_*), each covering gran bits."""
        terms = []
        lo, hi = 64 * j, min(64 * j + 64, width)
        for b in range(mask_bits):
            a, z = max(lo, b * gran), min(hi, (b + 1) * gran)
            if a >= z:
                continue
            bit = f'(({tm}_{b // 64}[l] >> {b % 64}) & 1)'
            terms.append(f'((0ull - {bit}) & {mask_of(z - a) << (a - lo)}ull)')
        return ' | '.join(terms) if terms else '0ull'

    def proto(self, decl):
        ps, ret = [], 'void'
        for (d, w) in decl['args']:
            if d == 'in':
                ps.append('bool' if w == 1 else f'uint{w}_t' if w in (8, 16, 32, 64) else 'const uint32_t*')
            elif d == 'out':
                ps.append('uint8_t*' if w in (1, 8) else f'uint{w}_t*' if w in (16, 32, 64) else 'uint32_t*')
            else:
                ret = 'bool' if w == 1 else f'uint{w}_t'
        return f'extern "C" {ret} {decl["cname"]}({", ".join(ps)});'

    def mealy(self):
        """Per output (batch.json index), the inputs (indices) a combinational
        path reaches it from."""
        idx_in = {}
        for i, p in enumerate(self.bport):
            if p['dir'] == 'in':
                ssa = next(s for (d, n, s, w) in self.u.ports if d == 'in' and n == p['name'])
                idx_in[ssa] = i
        out = []
        oi = 0
        for (d, n, ssa, w) in self.u.ports:
            if d != 'out':
                continue
            v = self.u.outputs[oi]
            oi += 1
            ins = sorted({idx_in[x] for x in self.cone([v]) if x in idx_in})
            if ins:
                j = next(i for i, p in enumerate(self.bport) if p['dir'] == 'out' and p['name'] == n)
                out.append([j, ins])
        return out


API = r'''
extern "C" size_t fscpu_b{k}_bytes(uint32_t n) {{
  return size_t((n + {lanes} - 1) / {lanes}) * sizeof(blk_t);
}}

extern "C" void fscpu_b{k}_init(void* st, uint32_t n) {{
  memset(st, 0, fscpu_b{k}_bytes(n));
}}

// a full block (constant lanes: the vector loops alone) and a part of one,
// functions of their own (the build counts a full block's instructions),
// named after the class (profiles tell the classes apart) as its interface
// is (fscpu_b<k>: the class cache renames them for another unit)
static __attribute__((noinline)) void fscpu_b{k}_tick_full(blk_t* b) {{ tick_blk(b, 0, {lanes}); }}
static __attribute__((noinline)) void fscpu_b{k}_tick_part(blk_t* b, int l0, int l1) {{ tick_blk(b, l0, l1); }}
static __attribute__((noinline)) void fscpu_b{k}_comb_full(blk_t* b) {{ comb_blk(b, 0, {lanes}); }}
static __attribute__((noinline)) void fscpu_b{k}_comb_part(blk_t* b, int l0, int l1) {{ comb_blk(b, l0, l1); }}

extern "C" void fscpu_b{k}_tick(void* st, uint32_t lo, uint32_t hi) {{
  blk_t* b = static_cast<blk_t*>(st);
  for (uint32_t i = lo; i < hi;) {{
    const uint32_t l0 = i % {lanes}, l1 = (hi - i + l0 < {lanes}) ? hi - i + l0 : {lanes};
    if (l0 == 0 && l1 == {lanes}) fscpu_b{k}_tick_full(&b[i / {lanes}]);
    else fscpu_b{k}_tick_part(&b[i / {lanes}], int(l0), int(l1));
    i += l1 - l0;
  }}
}}

extern "C" void fscpu_b{k}_comb(void* st, uint32_t lo, uint32_t hi) {{
  blk_t* b = static_cast<blk_t*>(st);
  for (uint32_t i = lo; i < hi;) {{
    const uint32_t l0 = i % {lanes}, l1 = (hi - i + l0 < {lanes}) ? hi - i + l0 : {lanes};
    if (l0 == 0 && l1 == {lanes}) fscpu_b{k}_comb_full(&b[i / {lanes}]);
    else fscpu_b{k}_comb_part(&b[i / {lanes}], int(l0), int(l1));
    i += l1 - l0;
  }}
}}

extern "C" uint64_t* fscpu_b{k}_port(void* st, uint32_t inst, uint32_t port, uint32_t word) {{
  return &static_cast<blk_t*>(st)[inst / {lanes}].s[kPortRow[port] + word][inst % {lanes}];
}}
'''

# one instance a block: one copy of the code
API1 = r'''
extern "C" size_t fscpu_b{k}_bytes(uint32_t n) {{
  return size_t(n) * sizeof(blk_t);
}}

extern "C" void fscpu_b{k}_init(void* st, uint32_t n) {{
  memset(st, 0, fscpu_b{k}_bytes(n));
}}

extern "C" void fscpu_b{k}_tick(void* st, uint32_t lo, uint32_t hi) {{
  blk_t* b = static_cast<blk_t*>(st);
  for (uint32_t i = lo; i < hi; ++i) tick_blk(&b[i], 0, 1);
}}

extern "C" void fscpu_b{k}_comb(void* st, uint32_t lo, uint32_t hi) {{
  blk_t* b = static_cast<blk_t*>(st);
  for (uint32_t i = lo; i < hi; ++i) comb_blk(&b[i], 0, 1);
}}

extern "C" uint64_t* fscpu_b{k}_port(void* st, uint32_t inst, uint32_t port, uint32_t word) {{
  return &static_cast<blk_t*>(st)[inst].s[kPortRow[port] + word][0];
}}
'''


# ---------------------------------------------------------------------------
# The lockstep test against the arcilator model

def check_source(gen, k, state, n, cycles):
    """A test: n instances of the batched class and of its arcilator model
    (units/<k>/m.o), driven alike; returns C++."""
    u = gen.u
    st = {s['name']: s for s in state['states']}
    stride = (state['numStateBytes'] + 63) // 64 * 64
    clk = st[foldsim_cpu_clock_name(u)]['offset'] if u.clock else -1
    prev = st.get(f'{foldsim_cpu_clock_name(u)}$prev', {}).get('offset', -1) if u.clock else -1
    L = ['#include <chrono>', '#include <cstdint>', '#include <cstdio>', '#include <cstdlib>',
         '#include <cstring>', '#include <vector>',
         f'extern "C" void fscpu_u{k}_eval(void*);',
         f'extern "C" void {state["initialFnSym"]}(void*);' if state.get('initialFnSym') else '',
         f'extern "C" size_t fscpu_b{k}_bytes(uint32_t);',
         f'extern "C" void fscpu_b{k}_init(void*, uint32_t);',
         f'extern "C" void fscpu_b{k}_tick(void*, uint32_t, uint32_t);',
         f'extern "C" void fscpu_b{k}_comb(void*, uint32_t, uint32_t);',
         f'extern "C" uint64_t* fscpu_b{k}_port(void*, uint32_t, uint32_t, uint32_t);',
         'static uint64_t mix(uint64_t h, uint64_t x) { h ^= x + 0x9e3779b97f4a7c15ull + (h << 6) + (h >> 2);'
         ' h ^= h >> 31; h *= 0xbf58476d1ce4e5b9ull; return h ^ (h >> 29); }']
    # deterministic DPI functions: results from the arguments (masked as the
    # standard passes them), the same for both models
    seen = set()
    calls = [o for op in u.ops if op.kind == 'process' for o in op.body if o.kind == 'dpi'] + list(u.ccalls)
    for o in calls:
        if True:
            if o.decl['cname'] in seen:
                continue
            seen.add(o.decl['cname'])
            ps, ret, code = [], 'void', [f'uint64_t h = {hash_name(o.decl["cname"])}ull;']
            outs = []
            for i, (d, w) in enumerate(o.decl['args']):
                a = f'a{i}'
                if d == 'in':
                    if w <= 64 and w in (1, 8, 16, 32, 64):
                        ps.append(f'uint{max(w, 32) if w < 32 else w}_t {a}')
                        code.append(f'h = mix(h, (uint64_t){a} & {mask_of(w)}ull);')
                    else:
                        ps.append(f'const uint32_t* {a}')
                        nw = (w + 31) // 32
                        for j in range(nw):
                            cw = min(32, w - 32 * j)
                            code.append(f'h = mix(h, {a}[{j}] & {mask_of(cw)}u);')
                elif d == 'out':
                    if w in (1, 8):
                        ps.append(f'uint8_t* {a}')
                    elif w in (16, 32, 64):
                        ps.append(f'uint{w}_t* {a}')
                    else:
                        ps.append(f'uint32_t* {a}')
                    outs.append((a, w))
                else:
                    ret = 'bool' if w == 1 else f'uint{w}_t'
                    outs.append(('ret', w))
            for j, (a, w) in enumerate(outs):
                code.append(f'uint64_t r{j} = mix(h, {j + 1});')
                if a == 'ret':
                    code.append(f'uint64_t rv = r{j} & {mask_of(w)}ull;')
                elif w in (1, 8, 16, 32, 64):
                    code.append(f'*{a} = r{j} & {mask_of(w)}ull;')
                else:
                    for q in range((w + 31) // 32):
                        cw = min(32, w - 32 * q)
                        code.append(f'{a}[{q}] = uint32_t(mix(r{j}, {q}) & {mask_of(cw)}u);')
            if ret != 'void':
                code.append(f'return ({ret})rv;')
            L.append(f'extern "C" {ret} {o.decl["cname"]}({", ".join(ps)}) {{ {" ".join(code)} }}')
    ins, outs = [], []
    for i, p in enumerate(gen.bport):
        s = st.get(p['name'])
        if s is None:
            # an input arcilator dropped: unused by the model as by this one
            if p['dir'] == 'in':
                continue
            raise Unsupported(f'output {p["name"]} not in the state file')
        (ins if p['dir'] == 'in' else outs).append((i, p['name'], s['offset'], p['bits']))
    L.append('static uint64_t rng = 0x2545f4914f6cdd1dull;')
    L.append('static inline uint64_t rnd() { rng ^= rng << 13; rng ^= rng >> 7; rng ^= rng << 17; return rng; }')
    L.append(f'constexpr uint32_t N = {n}; constexpr size_t STRIDE = {stride}; constexpr int CLK = {clk};')
    L.append('static uint8_t* arc; static void* bst; static long mism = 0;')
    # an evaluation with the clock low (a falling edge at most: no state
    # changes), or a rising edge after one
    L.append('static void arc_eval(uint32_t i, bool edge) {')
    L.append('  uint8_t* s = arc + i * STRIDE;')
    if prev >= 0:
        # the engine's evaluation: the clock held high, its previous value
        # set low for a rising edge
        L.append(f'  s[{clk}] = 1; if (edge) s[{prev}] = 0;')
        L.append(f'  fscpu_u{k}_eval(s);')
    else:
        L.append('  if (CLK >= 0) s[CLK] = 0;')
        L.append(f'  fscpu_u{k}_eval(s);')
        L.append(f'  if (edge && CLK >= 0) {{ s[CLK] = 1; fscpu_u{k}_eval(s); }}')
    L.append('}')
    L.append(f'constexpr bool kOneEvalEdge = {"true" if prev >= 0 else "false"};')
    # The ports' words as tables walked by a loop, not a statement each: a
    # class with thousands of port words otherwise makes a function of tens
    # of thousands of lines, which the compiler takes minutes over.
    # (port, word, state offset, bytes, mask, one-bit input / output's name)
    L.append('struct PortWord { uint32_t port, word, off, nb; uint64_t mask; uint32_t aux; };')

    def words(ports, aux):
        rows = [f'{{{i}, {j}, {off + 8 * j}, {min(8, (bits + 7) // 8 - 8 * j)}, {mask_of(c_word(bits, j))}ull, {aux(q, bits)}}}'
                for q, (i, name, off, bits) in enumerate(ports) for j in range(nwords(bits))]
        return rows or ['{0, 0, 0, 0, 0, 0}']
    ins_rows = words(ins, lambda q, bits: int(bits == 1))
    outs_rows = words(outs, lambda q, bits: q)
    L.append(f'static const PortWord kIn[{len(ins_rows)}] = {{{", ".join(ins_rows)}}};')
    L.append(f'constexpr uint32_t kNumIn = {sum(nwords(b) for *_, b in ins)};')
    L.append(f'static const PortWord kOut[{len(outs_rows)}] = {{{", ".join(outs_rows)}}};')
    L.append(f'constexpr uint32_t kNumOut = {sum(nwords(b) for *_, b in outs)};')
    L.append(f'static const char* const kOutName[{max(len(outs), 1)}] = {{'
             + (', '.join(json.dumps(name) for _, name, _, _ in outs) or '""') + '};')
    # an input's value: per mode, uniform, rare ones, or held
    L.append('static void set_inputs(uint32_t i, int mode) {')
    L.append('  uint8_t* s = arc + i * STRIDE;')
    L.append('  for (uint32_t q = 0; q < kNumIn; ++q) {')
    L.append('    const PortWord& e = kIn[q];')
    L.append(f'    uint64_t* d = fscpu_b{k}_port(bst, i, e.port, e.word); uint64_t r = rnd();')
    L.append('    if (e.aux) {')
    L.append('      r = mode == 0 ? (r & 1) : mode == 1 || mode == 4 ? ((r & 15) == 0) : mode == 2 ? ((r & 15) != 0) : *d;')
    L.append('    } else {')
    L.append('      r = (mode == 3 && (r & 7)) || (mode == 4 && (r & 63)) ? *d : (mode == 1 && (rnd() & 1) ? (r & 7) : r) & e.mask;')
    L.append('      if (mode == 5) r = *d;')
    L.append('    }')
    L.append('    *d = r; memcpy(s + e.off, &r, e.nb);')
    L.append('  }')
    L.append('}')
    L.append('static void compare(long c, const char* what) {')
    L.append('  for (uint32_t i = 0; i < N; ++i) {')
    L.append('    const uint8_t* s = arc + i * STRIDE;')
    L.append('    for (uint32_t q = 0; q < kNumOut; ++q) {')
    L.append('      const PortWord& e = kOut[q];')
    L.append('      uint64_t a = 0; memcpy(&a, s + e.off, e.nb); a &= e.mask;')
    L.append(f'      uint64_t b = *fscpu_b{k}_port(bst, i, e.port, e.word);')
    L.append('      if (a != b) { if (mism < 8) printf("step %ld (%s) instance %u %s[%u]: arcilator %llx batched %llx\\n",'
             ' c, what, i, kOutName[e.aux], e.word, (unsigned long long)a, (unsigned long long)b); ++mism; }')
    L.append('    }')
    L.append('  }')
    L.append('}')
    init_call = f'{state["initialFnSym"]}(arc + i * STRIDE);' if state.get('initialFnSym') else ''
    prev_init = f'arc[i * STRIDE + {clk}] = 1; arc[i * STRIDE + {prev}] = 1;' if prev >= 0 else ''
    L.append(f'''int main(int argc, char** argv) {{
  const long cycles = argc > 1 ? atol(argv[1]) : {cycles};
  arc = static_cast<uint8_t*>(aligned_alloc(64, N * STRIDE + 64));
  memset(arc, 0, N * STRIDE + 64);
  const size_t bb = fscpu_b{k}_bytes(N);
  bst = aligned_alloc(64, (bb + 63) / 64 * 64);
  fscpu_b{k}_init(bst, N);
  for (uint32_t i = 0; i < N; ++i) {{ {init_call} {prev_init} arc_eval(i, false); }}
  fscpu_b{k}_comb(bst, 0, N);
  compare(-1, "initial");
  for (long c = 0; c < cycles && mism == 0; ++c) {{
    const int mode = int((c / 64) % 6);   // 5: every input held
    for (uint32_t i = 0; i < N; ++i) set_inputs(i, mode);
    for (uint32_t i = 0; i < N; ++i) arc_eval(i, false);
    fscpu_b{k}_comb(bst, 0, N);
    compare(c, "comb");
    // a few instances' inputs changed, each evaluated alone
    for (int t = 0; t < 3; ++t) {{
      const uint32_t i = uint32_t(rnd() % N);
      set_inputs(i, mode);
      arc_eval(i, false);
      fscpu_b{k}_comb(bst, i, i + 1);
    }}
    compare(c, "partial comb");
    for (uint32_t i = 0; i < N; ++i) arc_eval(i, true);
    fscpu_b{k}_tick(bst, 0, N);
    compare(c, "tick");
  }}
  if (mism) {{ printf("MISMATCH (%ld)\\n", mism); return 1; }}
  // the cost per instance and cycle of a tick and of a comb, both models,
  // the setting's own cost subtracted, best of 3: busy (inputs changing
  // every cycle) and idle (a 1-bit input 1 one cycle in 16, a wider one
  // changing one cycle in 16)
  const long tc = argc > 2 ? atol(argv[2]) : 0;
  for (int idle = 0; tc > 0 && idle < 2; ++idle) {{
    double best[5] = {{1e30, 1e30, 1e30, 1e30, 1e30}};
    for (int rep = 0; rep < 3; ++rep) {{
      for (int m = 0; m < 5; ++m) {{
        rng = 0x2545f4914f6cdd1dull;
        auto t0 = std::chrono::steady_clock::now();
        for (long c = 0; c < tc; ++c) {{
          const int mode = idle ? 4 : int((c / 64) % 3);
          for (uint32_t i = 0; i < N; ++i) set_inputs(i, mode);
          switch (m) {{
          case 1: for (uint32_t i = 0; i < N; ++i) arc_eval(i, true); break;
          case 2: for (uint32_t i = 0; i < N; ++i) arc_eval(i, false); break;
          case 3: fscpu_b{k}_tick(bst, 0, N); break;
          case 4: fscpu_b{k}_comb(bst, 0, N); break;
          default: break;
          }}
        }}
        const double t = std::chrono::duration<double>(std::chrono::steady_clock::now() - t0).count() * 1e9 / (tc * N);
        if (t < best[m]) best[m] = t;
      }}
    }}
    // arcilator's edge alone: one evaluation (the engine's), or two less the one with the clock low
    printf("%s ns per instance: tick arcilator %.1f batched %.1f, comb arcilator %.1f batched %.1f\\n", idle ? "idle" : "busy",
           kOneEvalEdge ? best[1] - best[0] : best[1] - best[2], best[3] - best[0], best[2] - best[0], best[4] - best[0]);
  }}
  printf("EXACT\\n");
  return 0;
}}''')
    return '\n'.join(L) + '\n'


def foldsim_cpu_clock_name(u):
    return u.clock[1:]


def hash_name(s):
    h = 1469598103934665603
    for ch in s.encode():
        h = ((h ^ ch) * 1099511628211) & W64
    return h


def lanes_for(n):
    """The lanes of a block: the instances' count up to a power of two, at most
    LANES (a class of one instance is scalar code over a compact state)."""
    lanes = 1
    while lanes < min(n, LANES):
        lanes *= 2
    return lanes


def cxx():
    c = os.environ.get('FOLDSIM_CPU_CXX')
    if c:
        return c
    for name in ('clang++', 'c++', 'g++'):
        p = shutil.which(name)
        if p:
            return p
    raise Unsupported('no C++ compiler')


def _env_float(name, default):
    v = os.environ.get(name)
    return float(v) if v not in (None, '') else default


def _env_int(name, default):
    v = os.environ.get(name)
    return int(v) if v not in (None, '') else default


def compile_and_check(u, name, unit, lanes, check_n, unit_dir, state, opt, march, tag):
    """One variant (a block of `lanes` instances): batch<tag>.cpp compiled and
    checked in lockstep against arcilator; (gen, object, timings (tick
    arcilator, tick batched, comb arcilator, comb batched), test output)."""
    g = Gen(u, unit, lanes)
    g.module_name = name
    src = g.emit()
    cpp_mb = len(src.encode()) / 2 ** 20
    cpp_lines = src.count('\n')
    max_cpp_mb = _env_float('FOLDSIM_CPU_BATCH_MAX_CPP_MB', MAX_CPP_MB)
    max_cpp_lines = _env_int('FOLDSIM_CPU_BATCH_MAX_CPP_LINES', MAX_CPP_LINES)
    if max_cpp_mb > 0 and cpp_mb > max_cpp_mb:
        raise Unsupported(f'{cpp_mb:.1f} MB of generated C++, over FOLDSIM_CPU_BATCH_MAX_CPP_MB ({max_cpp_mb:g})')
    if max_cpp_lines > 0 and cpp_lines > max_cpp_lines:
        raise Unsupported(f'{cpp_lines} lines of generated C++, over FOLDSIM_CPU_BATCH_MAX_CPP_LINES ({max_cpp_lines})')
    cpp = os.path.join(unit_dir, f'batch{tag}.cpp')
    open(cpp, 'w').write(src)
    obj = os.path.join(unit_dir, f'batch{tag}.o.tmp')
    flags = ['-std=c++17', '-O3' if opt in (None, '', '-O3') else opt, f'-march={march or "native"}',
             '-fPIC', '-fno-strict-aliasing', '-Wno-unused-variable']
    timeout_v = _env_float('FOLDSIM_CPU_BATCH_COMPILE_TIMEOUT', COMPILE_TIMEOUT)
    ctimeout = timeout_v if timeout_v > 0 else None
    try:
        r = subprocess.run([cxx()] + flags + ['-c', cpp, '-o', obj], capture_output=True, text=True, timeout=ctimeout)
    except subprocess.TimeoutExpired as e:
        raise Transient(f'compile timed out after {ctimeout:g} s (FOLDSIM_CPU_BATCH_COMPILE_TIMEOUT)') from e
    if r.returncode != 0:
        raise (Transient if transient(r) else Unsupported)('compile: ' + r.stderr[-2000:])
    csrc = os.path.join(unit_dir, f'batch{tag}_check.cpp')
    exe = os.path.join(unit_dir, f'batch{tag}_check')
    cycles = os.environ.get('FOLDSIM_CPU_BATCH_CHECK', '2000')
    open(csrc, 'w').write(check_source(g, unit, state, check_n, int(cycles)))
    try:
        r = subprocess.run([cxx(), '-std=c++17', '-O1', '-fno-strict-aliasing', csrc, obj,
                            os.path.join(unit_dir, 'm.o'), '-o', exe], capture_output=True, text=True, timeout=ctimeout)
    except subprocess.TimeoutExpired as e:
        raise Transient(f'check compile timed out after {ctimeout:g} s (FOLDSIM_CPU_BATCH_COMPILE_TIMEOUT)') from e
    if r.returncode != 0:
        raise (Transient if transient(r) else Unsupported)('check compile: ' + r.stderr[-2000:])
    r = subprocess.run([exe, cycles, os.environ.get('FOLDSIM_CPU_BATCH_TIME', '0')],
                       capture_output=True, text=True, timeout=600)
    if r.returncode != 0 or 'EXACT' not in r.stdout:
        raise (Transient if transient(r) else Unsupported)('lockstep test against arcilator failed:\n'
                                                           + r.stdout[-3000:] + r.stderr[-1000:])
    t = {m[0]: tuple(float(x) for x in m[1:]) for m in
         re.findall(r'(busy|idle) ns per instance: tick arcilator (\S+) batched (\S+), comb arcilator (\S+) batched (\S+)', r.stdout)}
    return g, obj, t or None, r.stdout.strip()


def func_sizes(path):
    """An ELF64 object's functions (local ones too): name -> bytes."""
    import struct
    b = open(path, 'rb').read()
    if b[:4] != b'\x7fELF' or b[4] != 2:
        raise Unsupported(f'{path}: not an ELF64 object')
    shoff, = struct.unpack_from('<Q', b, 0x28)
    shentsize, shnum = struct.unpack_from('<HH', b, 0x3A)
    secs = [struct.unpack_from('<IIQQQQIIQQ', b, shoff + i * shentsize) for i in range(shnum)]
    out = {}
    for x in secs:
        if x[1] != 2:   # SHT_SYMTAB
            continue
        strtab = secs[x[6]]
        for off in range(x[4], x[4] + x[5], 24):
            name, info, _, _, _, size = struct.unpack_from('<IBBHQQ', b, off)
            if info & 0xf == 2:   # STT_FUNC
                end = b.index(b'\0', strtab[4] + name)
                out[b[strtab[4] + name:end].decode()] = size
    return out


def func_instrs(path, names):
    """Instructions in the functions `names` of an object (a disassembler on
    the PATH: llvm-objdump or objdump), a gather counted as one per lane it
    loads; None without a disassembler."""
    dis = next((shutil.which(t) for t in ('llvm-objdump', 'objdump') if shutil.which(t)), None)
    if dis is None:
        return None
    r = subprocess.run([dis, '-d', '--no-show-raw-insn', path], capture_output=True, text=True)
    if r.returncode != 0:
        return None
    n, cur = 0, None
    for line in r.stdout.splitlines():
        m = re.match(r'^[0-9a-f]+ <(.+)>:$', line)
        if m:
            cur = m.group(1)
            continue
        if cur in names and re.match(r'^\s+[0-9a-f]+:\s', line):
            g = re.search(r'\bv(p)?gather[dq][dqps]+\s+.*%([xyz])mm', line)
            n += ({'x': 2, 'y': 4, 'z': 8}[g.group(2)] if g else 1)
    return n


def text_bytes(path, skip=()):
    """The bytes of an ELF64 object's executable sections, less the sizes of
    its functions whose names end with one of `skip`."""
    import struct
    b = open(path, 'rb').read()
    if b[:4] != b'\x7fELF' or b[4] != 2:
        raise Unsupported(f'{path}: not an ELF64 object')
    shoff, = struct.unpack_from('<Q', b, 0x28)
    shentsize, shnum = struct.unpack_from('<HH', b, 0x3A)
    secs = [struct.unpack_from('<IIQQQQIIQQ', b, shoff + i * shentsize) for i in range(shnum)]
    total = sum(x[5] for x in secs if x[2] & 0x4)   # SHF_EXECINSTR
    for x in secs:
        if x[1] != 2 or not skip:   # SHT_SYMTAB
            continue
        strtab = secs[x[6]]
        for off in range(x[4], x[4] + x[5], 24):
            name, info, _, _, _, size = struct.unpack_from('<IBBHQQ', b, off)
            if info & 0xf != 2:   # STT_FUNC
                continue
            end = b.index(b'\0', strtab[4] + name)
            if b[strtab[4] + name:end].decode().endswith(skip):
                total -= size
    return total


def plan(instances, lanes_max, stateless):
    """What build() makes of a class's instance count and block cap (all it
    uses them for): the forms it tries (lanes a block), per form the
    instances a block holds (code per instance divides by them), the
    instances the lockstep check runs, and whether the log notes a block
    capped below the class's lanes."""
    forced = int(os.environ.get('FOLDSIM_CPU_BATCH_LANES') or 0)
    # A class without registers or memories evaluates only its ports'
    # copies and a few operations, which a vector block cannot share: its
    # vector form is several times the scalar code (Vortex: 3x) and costs
    # the compiler most of the class's build, so only the scalar form is
    # built for it.
    vec = 1 if stateless else min(lanes_for(instances), lanes_max or LANES)
    forms = [forced] if forced else sorted({vec, 1}, reverse=True)
    return {'forms': forms, 'per_block': [min(f, instances) for f in forms], 'check': 37 if instances > 1 else 5,
            'capped': bool(lanes_max and lanes_max < lanes_for(instances) and not stateless and not forced)}


def cache_inputs(instances, lanes_max):
    """A class cache's key of build()'s instance count and block cap: their
    plan for a class with registers or memories and for one without (which
    one a class is follows from its IR, in the cache's key). Two counts with
    one plan build the same object (a Vortex class with one instance per
    core, its blocks capped at one lane: 2 cores or 8)."""
    return [plan(instances, lanes_max, st) for st in (False, True)]


def build(name, unit, instances, unit_dir, pre_mlir, state_json, tool=None, opt='-O3', march='native',
          lanes_max=None):
    """Compiles class `name` (unit k) into units/<k>/batch.o and batch.json;
    True, or False if declined (the reason in units/<k>/batch.log). An
    outcome a Transient failure decided (the machine's load, not the class)
    is marked by units/<k>/batch.nocache.

    A class of several instances is tried in two forms, vector blocks of up to
    LANES instances and scalar code per instance (which computes a register's
    next value only when it does not hold, as arcilator does): the one with
    the least code per instance is kept, and batched if that is MARGIN below
    arcilator's (the module docstring). A class without registers or
    memories is tried as scalar code only. lanes_max: the most instances a
    block may hold (the engine's: blocks within one subtree it may place on
    a thread of its own); a cap of 1 leaves the scalar form alone."""
    log = os.path.join(unit_dir, 'batch.log')
    t0 = time.time()
    load = False   # a form failed for the machine's load (Transient): the outcome is marked batch.nocache
    for f in ('batch.json', 'batch.o', 'batch.nocache'):
        p = os.path.join(unit_dir, f)
        if os.path.exists(p):
            os.remove(p)
    l1_dir = os.path.join(unit_dir, 'l1')
    shutil.rmtree(l1_dir, ignore_errors=True)
    tmps = []
    try:
        mb = os.path.getsize(pre_mlir) / 2 ** 20
        if mb > MAX_MB:
            raise Unsupported(f'{mb:.0f} MB of IR, over FOLDSIM_CPU_BATCH_MAX_MB ({MAX_MB:g}): '
                              'not worth a second compilation')
        u = Unit(open(pre_mlir).read())
        state = json.load(open(state_json))[0]
        # the instance count and the block cap enter only through the plan
        # (cache_inputs: a class cache's key of them)
        p = plan(instances, lanes_max, not u.regs and not u.mems)
        forms = p['forms']
        per_block = dict(zip(forms, p['per_block']))
        tried = []
        err = None
        l1_err = None

        def form(lanes):   # the forms are independent (files of their own): built side by side
            tag = '' if lanes == forms[0] else f'_l{lanes}'
            try:
                return compile_and_check(u, name, unit, lanes, p['check'], unit_dir, state, opt, march, tag) + (tag,), None, lanes
            except Unsupported as e:
                return None, e, lanes
        with cf.ThreadPoolExecutor(len(forms)) as ex:
            for r, e, lanes in ex.map(form, forms):
                if e is not None:
                    err = err or e
                    if lanes == 1:
                        l1_err = e
                    load = load or isinstance(e, Transient)
                    continue
                tmps.append(r[1])
                tried.append(r)
        if not tried:
            raise err
        # code per instance: a vector form's code serves the instances of a block
        # (arcilator's: its eval function, which holds all of its logic; not its variants _comb and _edge,
        # pruned copies of it (foldsim_cpu.py add_eval_variant): counting them moved classes to the batched
        # backend that ran slower there, Vortex c1w16 sgemm 1T -6 %)
        arc = text_bytes(os.path.join(unit_dir, 'm.o'), ('_comb', '_edge'))

        def full_path(x):
            # a vector form's code that a full block runs: its tick and comb
            # of all the lanes (the vector loops; a part of a block, the
            # loops' scalar remainders, runs only at a class's last block)
            sz = func_sizes(x[1])
            return [n for n in sz if re.search(r'(tick|comb)_full', n)], sz

        def per_instance(x):
            # the code an instance runs per evaluation: a vector form's full
            # block divided over its lanes; the scalar form's all of it (the
            # interface's functions an evaluation does not run excluded)
            if x[0].lanes > 1:
                names, sz = full_path(x)
                if names:
                    return sum(sz[n] for n in names) / per_block[x[0].lanes]
            return text_bytes(x[1], ('_bytes', '_init', '_port')) / per_block[x[0].lanes]

        def instrs(x):   # log only: instructions per instance on the same paths
            if x[0].lanes > 1:
                names, _ = full_path(x)
            else:
                names = [n for n in func_sizes(x[1]) if not n.endswith(('_bytes', '_init', '_port'))]
            n = func_instrs(x[1], set(names))
            return None if n is None else n / per_block[x[0].lanes]
        best = min(reversed(tried), key=per_instance)   # the scalar form on a tie
        g, obj, t, out, tag = best
        size = per_instance(best)
        if tag:   # the kept form's source and test under the plain names
            for f in ('batch{}.cpp', 'batch{}_check.cpp', 'batch{}_check'):
                os.replace(os.path.join(unit_dir, f.format(tag)), os.path.join(unit_dir, f.format('')))
        mo = os.path.join(unit_dir, 'm.o')
        ai = func_instrs(mo, {n for n in func_sizes(mo) if not n.endswith(('_comb', '_edge'))})
        notes = f'code per instance: arcilator {arc} bytes, ' + ', '.join(
            f'{x[0].lanes} lanes {per_instance(x):.0f}' for x in tried)
        if ai is not None:
            notes += f'; instructions per instance: arcilator {ai}, ' + ', '.join(
                f'{x[0].lanes} lanes {instrs(x) or 0:.0f}' for x in tried)
        if p['capped']:
            notes += f' (blocks of at most {lanes_max}: within a subtree)'
        if any(x[2] for x in tried):   # FOLDSIM_CPU_BATCH_TIME
            notes += '; ns per instance (log only): ' + '; '.join(
                f'{x[0].lanes} lanes: ' + re.sub(r'\s+', ' ', x[3].replace('EXACT', '').replace('ns per instance: ', '')).strip()
                for x in tried)
        def write_batch(out_dir, gen_obj, obj_src, log_msg):
            os.makedirs(out_dir, exist_ok=True)
            os.replace(obj_src, os.path.join(out_dir, 'batch.o'))
            # strided: with one lane a block, each instance's state is its own block
            blk, mems, _ = gen_obj.block_layout()
            json.dump({'module': name, 'granule': gen_obj.lanes, 'strided': gen_obj.lanes == 1,
                       'ports': gen_obj.bport, 'mealy': gen_obj.mealy(), 'block_bytes': blk, 'mems': mems},
                      open(os.path.join(out_dir, 'batch.json'), 'w'), indent=1)
            open(os.path.join(out_dir, 'batch.log'), 'w').write(log_msg)

        # Preserve a verified 1-lane artifact under units/<k>/l1/ so mt/ with
        # caps_mt == 1 can reuse it via objcopy instead of recompiling.
        if 1 in forms and g.lanes > 1:
            x1 = next((x for x in tried if x[0].lanes == 1), None)
            if x1 is not None:
                size1 = per_instance(x1)
                if os.environ.get('FOLDSIM_CPU_BATCH_FORCE') or size1 < (1 - MARGIN) * arc:
                    l1_msg = (f'{name}: batched, 1 lanes a block, {len(u.ops)} ops, {len(u.regs)} registers, '
                              f'{len(u.mems)} memories, {x1[0].rows} state rows; lockstep tests EXACT; '
                              f'{notes} ({time.time() - t0:.1f} s)\n')
                    write_batch(l1_dir, x1[0], x1[1], l1_msg)
                elif not load:
                    os.makedirs(l1_dir, exist_ok=True)
                    open(os.path.join(l1_dir, 'batch.log'), 'w').write(
                        f'{name}: declined: Unsupported: code per instance not {round(100 * MARGIN)} % '
                        f'below arcilator\'s: {notes}\n')
            elif l1_err is not None and not isinstance(l1_err, Transient):
                os.makedirs(l1_dir, exist_ok=True)
                open(os.path.join(l1_dir, 'batch.log'), 'w').write(
                    f'{name}: declined: {type(l1_err).__name__}: {l1_err}\n')

        margin = MARGIN2 if g.lanes == 2 else MARGIN
        if not os.environ.get('FOLDSIM_CPU_BATCH_FORCE') and size >= (1 - margin) * arc:
            raise Unsupported(f'code per instance not {round(100 * margin)} % below arcilator\'s'
                              f'{" (2 lanes)" if g.lanes == 2 else ""}: {notes}')
        msg = (f'{name}: batched, {g.lanes} lanes a block, {len(u.ops)} ops, {len(u.regs)} registers, '
               f'{len(u.mems)} memories, {g.rows} state rows; lockstep tests EXACT; '
               f'{notes} ({time.time() - t0:.1f} s)\n')
        write_batch(unit_dir, g, obj, msg)
        if load:
            open(os.path.join(unit_dir, 'batch.nocache'), 'w').write(f'{err}\n')
        return True
    except (Unsupported, subprocess.TimeoutExpired, KeyError, ValueError, AttributeError) as e:
        open(log, 'w').write(f'{name}: declined: {type(e).__name__}: {e}\n')
        if load or isinstance(e, (Transient, subprocess.TimeoutExpired)):
            open(os.path.join(unit_dir, 'batch.nocache'), 'w').write(f'{type(e).__name__}: {e}\n'[:4000])
        return False
    finally:
        for p in tmps:
            if os.path.exists(p):
                os.remove(p)
