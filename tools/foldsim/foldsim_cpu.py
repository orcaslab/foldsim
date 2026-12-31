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

"""foldsim-cpu: a foldsim extraction compiled into a CPU simulator.

    foldsim_cpu.py --models <gen>/models.mlir --top <top> --out <dir> [--jobs N]

The input is the models foldsim extracts (foldsim --static --models-only
writes <gen>/models.mlir): every class a module of its own, instantiated where
the target has it. Each module is compiled once, whatever its number of
instances (one copy per class), by arcilator into a function over a state
buffer; every instance is a state buffer of its own.

A module that instantiates others is cut at those instances first: an
instance's inputs become outputs of the module, its outputs inputs, so every
module compiles alone and every connection between instances is a link, a
copy of a port's bytes from one state buffer to another. The simulator is the
compiled modules, their instances' state buffers and the links (engine.cpp),
and one target cycle is (docs/cpu_backend.md, section 2)

  1. the edge: every instance evaluated once, a rising edge (its previous
     clock, arcilator's `<clock>$prev` state, set low): its registers take
     their next state, its outputs are recomputed; the links from Moore
     outputs (no combinational path from an input) copied;
  2. the combinational phase: the Mealy outputs settled in a static level
     order, each instance evaluated again only where an input its read Mealy
     outputs depend on changed; each link copied once, when final.

The environment reads and writes the top's ports between the steps
(fscpu_engine.h): its inputs before 2, its outputs after 2. The instances
may be partitioned over threads (FOLDSIM_CPU_THREADS, or FSIM_THREADS), and a class may be
compiled by a batched backend instead of arcilator (--batch; the contract is
in docs/cpu_backend.md, section 2.3).

Outputs in <dir>: units/<k>/ (each module's cut MLIR, arcilator's state file
and object, a batched class's batch.json and batch.o; a units/<k> of an
earlier run that this one has no module for is removed, so units/*/*.o is
this engine's objects), engine.cpp, fscpu_engine.h (the top's ports),
engine.json (the schedule's statistics).
"""

import argparse
import concurrent.futures as cf
import hashlib
import importlib
import inspect
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time

OPEN = '(<[{'
CLOSE = ')>]}'


def scan_group(s, i):
    """s[i] is an opening bracket: the index just past its match."""
    depth = 0
    q = False
    j = i
    while j < len(s):
        ch = s[j]
        if q:
            if ch == '\\':
                j += 2
                continue
            if ch == '"':
                q = False
        elif ch == '"':
            q = True
        elif ch == '-' and j + 1 < len(s) and s[j + 1] == '>':
            j += 2  # an arrow is not a bracket
            continue
        elif ch in OPEN:
            depth += 1
        elif ch in CLOSE:
            depth -= 1
            if depth == 0:
                return j + 1
        j += 1
    raise ValueError('unbalanced brackets')


def split_top(s):
    """Splits s at its commas outside brackets and strings."""
    out, depth, q, cur, j = [], 0, False, [], 0
    while j < len(s):
        ch = s[j]
        if q:
            cur.append(ch)
            if ch == '\\':
                cur.append(s[j + 1])
                j += 2
                continue
            if ch == '"':
                q = False
        elif ch == '"':
            q = True
            cur.append(ch)
        elif ch == '-' and j + 1 < len(s) and s[j + 1] == '>':
            cur.append('->')
            j += 2
            continue
        elif ch in OPEN:
            depth += 1
            cur.append(ch)
        elif ch in CLOSE:
            depth -= 1
            cur.append(ch)
        elif ch == ',' and depth == 0:
            out.append(''.join(cur).strip())
            cur = []
        else:
            cur.append(ch)
        j += 1
    if ''.join(cur).strip():
        out.append(''.join(cur).strip())
    return out


def unquote(name):
    return json.loads(name) if name.startswith('"') else name


def split_name(item):
    """'name: rest' with name maybe quoted: (name, rest)."""
    if item.startswith('"'):
        e = scan_string(item, 0)
        return unquote(item[:e]), item[e:].lstrip(': ').strip()
    k = item.index(':')
    return item[:k].strip(), item[k + 1:].strip()


def scan_string(s, i):
    j = i + 1
    while s[j] != '"':
        j += 2 if s[j] == '\\' else 1
    return j + 1


MOD_RE = re.compile(r'^  hw\.module (private )?@([\w$.]+)\(', re.M)
INST_RE = re.compile(r'^(\s*)(?:(.*?) = )?hw\.instance "((?:[^"\\]|\\.)*)" (?:sym @[\w$.]+ )?@([\w$.]+)\(')


class Module:
    def __init__(self, name, private, ports, header_tail, body):
        self.name = name
        self.private = private
        self.ports = ports              # [(dir, name, ssa, type)]
        self.header_tail = header_tail  # after the port list, up to and including '{'
        self.body = body                # lines


def parse_ports(s):
    ports = []
    for item in split_top(s):
        d, rest = item.split(' ', 1)
        if d == 'in':
            ssa, rest = rest.split(' ', 1)
            rest = rest.strip()
            name = ssa[1:]
            if rest.startswith('"'):
                e = scan_string(rest, 0)
                name = unquote(rest[:e])
                rest = rest[e:].strip()
            ports.append(('in', name, ssa, rest.lstrip(':').strip()))
        else:
            name, ty = split_name(rest)
            ports.append(('out', name, None, ty))
    return ports


DPI_RE = re.compile(r'^  sim\.func\.dpi (?:private )?(@(?:"[^"]*"|[\w$.]+))')
DPI_DECL_RE = re.compile(r'^  sim\.func\.dpi (?:private )?(@(?:"[^"]*"|[\w$.]+))(\(.*\))(.*)\n', re.M)
DPI_ARG_NAME_RE = re.compile(r'\b(in|out|inout|return)\s+%?(?:"[^"]*"|[\w$.]+)\s*:')


def unify_dpis(text):
    """The models' text with one declaration per DPI C function. The import
    declares an imported function once per scope that imports it (an
    `import "DPI-C"` inside a module: once per module and parameter set),
    each declaration a symbol of its own (f, f_1, ...) with the C name as its
    verilogName. A unit that holds several of those scopes (instances
    inlined into it) would declare the C function under each, and the
    lowering, which names the function by its C name, twice. Every
    declaration of a C name becomes the first's symbol, its calls too; two
    declarations of one C name with different arguments are an error (one C
    function has one prototype, IEEE 1800 35.5.4)."""
    first, alias = {}, {}
    for m in DPI_DECL_RE.finditer(text):
        sym, args, tail = m.group(1), m.group(2), m.group(3)
        vm = re.search(r'verilogName = "([^"]+)"', tail)
        cname = vm.group(1) if vm else sym[1:].strip('"')
        sig = (DPI_ARG_NAME_RE.sub(r'\1 :', args), re.sub(r'\s+', ' ', tail).strip())
        if cname not in first:
            first[cname] = (sym, sig)
        elif first[cname][1] != sig:
            sys.exit(f'foldsim-cpu: DPI function {cname} declared with two prototypes: '
                     f'{first[cname][0]}{first[cname][1][0]} and {sym}{sig[0]}')
        else:
            alias[sym] = first[cname][0]
    if not alias:
        return text
    text = DPI_DECL_RE.sub(lambda m: '' if m.group(1) in alias else m.group(0), text)
    pat = re.compile('(' + '|'.join(re.escape(s) for s in sorted(alias, key=len, reverse=True)) + r')(?![\w$."])')
    return pat.sub(lambda m: alias[m.group(1)], text)


def parse_modules(text):
    """{name: Module}, the extern modules, and {symbol: declaration} of the DPI
    functions (sim.func.dpi) the modules call."""
    mods, externs, dpis = {}, [], {}
    for line in text.split('\n'):
        if line.startswith('  hw.module.extern '):
            externs.append(line)
        m = DPI_RE.match(line)
        if m:
            dpis[m.group(1)] = line
    for m in MOD_RE.finditer(text):
        lp = m.end() - 1
        rp = scan_group(text, lp)
        brace = text.index('{\n', rp)
        # attributes {...} may hold braces: the body's brace ends its line
        tail_end = text.index('\n', rp)
        while not text[:tail_end].rstrip().endswith('{'):
            tail_end = text.index('\n', tail_end + 1)
        header_tail = text[rp:tail_end]
        end = text.index('\n  }\n', tail_end)
        body = text[tail_end + 1:end].split('\n')
        mods[m.group(2)] = Module(m.group(2), bool(m.group(1)), parse_ports(text[lp + 1:rp - 1]),
                                  header_tail, body)
        del brace
    return mods, externs, dpis


def parse_instance(line):
    m = INST_RE.match(line)
    if not m:
        return None
    lp = m.end() - 1
    rp = scan_group(line, lp)
    operands = []
    for it in split_top(line[lp + 1:rp - 1]):
        pname, rest = split_name(it)
        k = rest.index(':')
        operands.append((pname, rest[:k].strip(), rest[k + 1:].strip()))
    rest = line[rp:]
    am = re.match(r'\s*->\s*\(', rest)
    results = []
    if am:
        lq = rp + am.end() - 1
        rq = scan_group(line, lq)
        for it in split_top(line[lq + 1:rq - 1]):
            pname, ty = split_name(it)
            results.append((pname, ty))
    lhs = [v.strip() for v in m.group(2).split(',')] if m.group(2) else []
    if len(lhs) != len(results):
        raise ValueError(f'instance {m.group(3)}: {len(lhs)} values for {len(results)} results')
    return {'name': m.group(3), 'module': m.group(4), 'operands': operands, 'results': results, 'lhs': lhs}


def is_clock(ty):
    return ty == '!seq.clock'


def sanitize(s):
    return re.sub(r'[^A-Za-z0-9_]', '_', s)


def cut(mod, units):
    """mod with every instance of a module in `units` cut out: its text, and per
    cut instance the ports that stand for it."""
    insts, body = [], []
    new_in, new_out, out_vals = [], [], []
    renames = {}
    for line in mod.body:
        if 'hw.instance "' not in line:
            body.append(line)
            continue
        inst = parse_instance(line)
        if inst is None or inst['module'] not in units:
            body.append(line)
            continue
        k = len(insts)
        rec = {'name': inst['name'], 'module': inst['module'], 'in': {}, 'out': {}, 'clock': []}
        for (pname, val, ty) in inst['operands']:
            if is_clock(ty):
                rec['clock'].append((pname, val))
                continue
            oname = f'fscpu_c{k}_{sanitize(pname)}'
            new_out.append((oname, ty))
            out_vals.append((val, ty))
            rec['in'][pname] = oname     # the child's input pname is this module's output oname
        for (pname, ty), val in zip(inst['results'], inst['lhs']):
            ssa = val
            if re.fullmatch(r'%\d+', val) or is_clock(ty):
                if is_clock(ty):
                    raise ValueError(f'{mod.name}: instance {inst["name"]} drives a clock ({pname})')
                ssa = f'%fscpu_r{k}_{sanitize(pname)}'
                renames[val] = ssa
            new_in.append((ssa, ty))
            rec['out'][pname] = ssa[1:]   # the child's output pname is this module's input
        insts.append(rec)
    if renames:
        pat = re.compile(r'(%\d+)(?![\w$.])')
        body = [pat.sub(lambda m: renames.get(m.group(1), m.group(1)), l) for l in body]
    # the output op takes the cut instances' inputs after the module's own outputs
    for i in range(len(body) - 1, -1, -1):
        s = body[i].strip()
        if s.startswith('hw.output'):
            ind = body[i][:len(body[i]) - len(body[i].lstrip())]
            rest = s[len('hw.output'):].strip()
            vals, tys = ([], [])
            if rest:
                k = rest.index(' : ')
                vals = split_top(rest[:k])
                tys = split_top(rest[k + 3:])
            vals += [v for v, _ in out_vals]
            tys += [t for _, t in out_vals]
            body[i] = ind + 'hw.output' + (f' {", ".join(vals)} : {", ".join(tys)}' if vals else '')
            break
    else:
        raise ValueError(f'{mod.name}: no hw.output')
    ports = [(d, n, s, t) for (d, n, s, t) in mod.ports]
    ports += [('in', s[1:], s, t) for s, t in new_in]
    ports += [('out', n, None, t) for n, t in new_out]
    return ports, body, insts


BITCAST_RE = re.compile(r'^(\s*)(%[\w$.]+) = hw\.bitcast (%[\w$.]+) : \((.*)\) -> (.*)$')
FIRREG_RE = re.compile(r'^(\s*)(%[\w$.]+) = seq\.firreg (%[\w$.]+) clock (%[\w$.]+)(.*) : (.*)$')


def erase_unions(name, body):
    """Values of an aggregate type holding a union, as integers.

    arcilator does not lower unions. Where such a value only passes from an
    integer through registers back to an integer of the same width -- the form
    the extraction leaves a packed SystemVerilog union in -- it is that integer
    all along: each bitcast becomes the identity and each register takes the
    integer type. Any other use of such a value is reported."""
    if not any('!hw.union' in l for l in body):
        return body
    width = {}  # value -> its integer width
    out = []
    for l in body:
        if '!hw.union' not in l:
            out.append(l)
            continue
        m = BITCAST_RE.match(l)
        if m:
            ind, dst, src, sty, dty = m.groups()
            if re.fullmatch(r'i\d+', sty) and '!hw.union' in dty:
                width[dst] = sty
                out.append(f'{ind}{dst} = comb.or {src} : {sty}')
                continue
            if re.fullmatch(r'i\d+', dty) and '!hw.union' in sty and src in width and width[src] == dty:
                out.append(f'{ind}{dst} = comb.or {src} : {dty}')
                continue
        m = FIRREG_RE.match(l)
        if m:
            ind, dst, src, clk, mid, ty = m.groups()
            if src in width and 'reset' not in mid:
                width[dst] = width[src]
                out.append(f'{ind}{dst} = seq.firreg {src} clock {clk}{mid} : {width[src]}')
                continue
        raise ValueError(f'{name}: a union-typed value used other than through registers: {l.strip()[:200]}')
    return out


def port_text(p):
    d, n, s, t = p
    if d == 'in':
        bare = re.fullmatch(r'[A-Za-z_][\w$.]*', n) is not None
        return f'in {s} : {t}' if (bare and s[1:] == n) else f'in {s} {json.dumps(n)} : {t}'
    name = n if re.fullmatch(r'[A-Za-z_][\w$]*', n) else json.dumps(n)
    return f'out {name} : {t}'


TOKEN_RE = re.compile(r'%[A-Za-z0-9_$.]+')
FIRMEM_RE = re.compile(r'^\s*(%[\w$.]+) = seq\.firmem (?:name "(?:[^"\\]|\\.)*" )?(\d+), ')
# (a read port or a read-write port: its read data, as a read port's)
READ_PORT_RE = re.compile(r'^\s*%[\w$.]+ = seq\.firmem\.read(?:_write)?_port (%[\w$.]+)\[')
READ_PORTS = ('seq.firmem.read_port ', 'seq.firmem.read_write_port ')
RESULTS_RE = re.compile(r'^\s*((?:%[\w$.]+(?::\d+)?)(?:, %[\w$.]+(?::\d+)?)*) = ')
# An op's attribute dictionary before its type (`{sv.namehint = "req"}`).
ATTR_DICT_RE = re.compile(r' \{(?:[^{}"]|"(?:[^"\\]|\\.)*")*\}(?= : )')
# Ops whose results are state, set at a clock edge: no combinational path
# from their operands to their results.
SEQ_OPS = ('seq.firreg ', 'seq.compreg ', 'seq.firmem ')


def edge_pure(text):
    """Whether a module's edge has no effect outside its state but DPI calls
    without a clock: a combinational call (an always_comb block's or a
    continuous assignment's) is made when its arguments change, so an edge
    with the inputs and the state of the last one, which changed nothing,
    makes none. A clocked call, any other effect (a print, an assertion, a
    process) makes the edge impure."""
    if re.search(r'\bllhd\.(process|final)\b', text):
        return False
    for line in text.splitlines():
        if not re.search(r'\b(sim|func|llvm|verif|emit)\.', line):
            continue
        if re.match(r'\s*sim\.func\.dpi (private )?@', line):
            continue  # a declaration
        if re.search(r'=\s*sim\.func\.dpi\.call @[\w$.]+\([^)]*\)\s*:', line):
            continue  # a call without a clock (or an enable)
        return False
    return True


def comb_deps(name, text, clock):
    """The combinational dependencies of a compiled unit (its pre.mlir): per
    output port, the input ports some combinational path reaches it from
    ('deps'), and the same bit by bit ('bits'): per output, its bits from the
    least significant in runs (first bit, bits, atoms), each run's atoms the
    pieces of inputs (input, first bit, bits) a path reaches those bits from;
    the outputs that are an input as it is ('ident': output -> input); the
    inputs only such outputs use ('wire_only'). Its value names must be
    unique (check_unique_defs).

    Conservative: a value depends on every value its op names (for an op with
    regions, every value named inside them); registers, memories of read
    latency >= 1 and clocked DPI calls cut the paths. An input is split into
    pieces where slices (comb.extract) of it begin and end: a slice depends
    on the pieces it covers, any other use on the whole input. An output is
    split as the concatenations, slices and copies that make it: each part
    depends on what its value does. So a port that packs bits of different
    paths (an interface's request whose handshake bit only a register reads)
    is no path as a whole. The clock may only clock state: a unit that uses
    it as a value, or derives clocks, is refused (ValueError), since the
    engine evaluates it with the clock held high."""
    mods = parse_modules(text)[0]
    if len(mods) != 1:
        raise ValueError(f'{name}: {len(mods)} modules in its pre.mlir')
    mod = next(iter(mods.values()))
    check_unique_defs(name, mod.body)
    ins = [(n, ssa) for (d, n, ssa, ty) in mod.ports if d == 'in' and not is_clock(ty)]
    outs = [n for (d, n, ssa, ty) in mod.ports if d == 'out']
    out_w = [(int(m.group(1)) if m else None) for m in
             (INT_TY_RE.match(ty.strip()) for (d, n, ssa, ty) in mod.ports if d == 'out')]
    in_w = {}
    for (d, n, ssa, ty) in mod.ports:
        m = INT_TY_RE.match(ty.strip())
        if d == 'in' and not is_clock(ty):
            in_w[ssa] = int(m.group(1)) if m else None
    clk_ssa = [ssa for (d, n, ssa, ty) in mod.ports if d == 'in' and is_clock(ty)]
    # The inputs' pieces: an atom per run of bits between the bounds of the
    # slices taken of the input (one atom for the whole of an input of no
    # integer type), a bit of the dependency masks each.
    cuts = {ssa: {0, w} for ssa, w in in_w.items() if w is not None}
    for line in mod.body:
        m = DEF_RE.match(line)
        em = EXTRACT_RE.match(ATTR_DICT_RE.sub('', line[m.end():].strip())) if m else None
        if em and em.group(1) in cuts:
            cuts[em.group(1)].update((int(em.group(2)), int(em.group(2)) + int(em.group(4))))
    atoms = []      # (input, first bit, bits: None for the whole of an input of no integer type)
    pieces = {}     # input ssa -> [(first bit, bits, atom bit)]
    whole = {}      # input ssa -> the mask of all its atoms
    for (n, ssa) in ins:
        w = in_w[ssa]
        bounds = [0, None] if w is None else sorted(c for c in cuts[ssa] if 0 <= c <= w)
        pieces[ssa] = []
        for a, b in zip(bounds, bounds[1:]):
            pieces[ssa].append((a, None if b is None else b - a, 1 << len(atoms)))
            atoms.append((n, a, None if b is None else b - a))
        whole[ssa] = sum(x[2] for x in pieces[ssa])

    def slice_mask(ssa, lo, n):
        return sum(bit for (a, w, bit) in pieces[ssa] if w is None or (a < lo + n and lo < a + w))

    read_latency = {}
    nodes = []      # (results, operand names, mask of atoms read directly)
    defs = {}       # result -> its op, for a concatenation, a slice or a copy
    outputs = None
    region = None   # the region op open at depth 1: [results, names, mask]
    depth = 0
    for line in mod.body:
        st = line.strip()
        if region is not None:
            if st == '}' and depth == 1:
                nodes.append(region)
                region = None
                depth = 0
                continue
            region[1].update(TOKEN_RE.findall(st))
            depth += st.count('{') - st.count('}')
            continue
        if st.startswith('hw.output'):
            rest = st[len('hw.output'):]
            outputs = split_top(rest[:rest.index(' : ')]) if ' : ' in rest else []
            continue
        m = RESULTS_RE.match(line)
        if m is None:
            continue   # no results: write ports, comments
        results = [r.split(':')[0] for r in m.group(1).split(', ')]
        rhs = line[m.end():]
        names = TOKEN_RE.findall(rhs)
        fm = FIRMEM_RE.match(line)
        if fm:
            read_latency[fm.group(1)] = int(fm.group(2))
        if clk_ssa and clk_ssa[0] in names:
            # (Whole names: an input such as %clk_en is not the clock %clk.)
            by_clock = re.search(r'\bclock ' + re.escape(clk_ssa[0]) + r'(?![\w$.])', rhs) is not None
            clocked = rhs.startswith(SEQ_OPS) or rhs.startswith(READ_PORTS) \
                or (rhs.startswith('sim.func.dpi.call ') and by_clock)
            if not clocked or names.count(clk_ssa[0]) != 1 or not by_clock:
                raise ValueError(f'{name}: the clock used other than to clock state: {st[:200]}')
        base = 0
        if rhs.startswith(SEQ_OPS):
            names = []
        elif rhs.startswith('sim.func.dpi.call ') and ' clock ' in rhs:
            names = []
        elif rhs.startswith(READ_PORTS):
            mem = READ_PORT_RE.match(line).group(1)
            names = [] if read_latency.get(mem, 1) != 0 else [t for t in names if t != mem and t not in clk_ssa]
        elif any(t in clk_ssa for t in names):
            raise ValueError(f'{name}: a clock derived or used as a value: {st[:200]}')
        elif len(results) == 1 and rhs.startswith(('comb.concat ', 'comb.extract ', 'hw.bitcast ', 'hw.wire ')):
            defs[results[0]] = ATTR_DICT_RE.sub('', rhs.strip())
            em = EXTRACT_RE.match(defs[results[0]])
            if em and em.group(1) in pieces:     # a slice of an input: the pieces it covers
                base, names = slice_mask(em.group(1), int(em.group(2)), int(em.group(4))), []
        if rhs.rstrip().endswith('{'):
            region = [results, set(names), 0]
            depth = 1
            continue
        nodes.append([results, set(names), base])
    if outputs is None or len(outputs) != len(outs):
        raise ValueError(f'{name}: hw.output does not match the ports')
    for _, names, _ in nodes:
        for t in [t for t in names if '#' in t]:
            names.add(t.split('#')[0])
    # The input atoms each value depends on, to a fixed point (the body is a
    # graph region: values may be used before their definition).
    dep = dict(whole)
    changed = True
    while changed:
        changed = False
        for results, names, base in nodes:
            v = base
            for t in names:
                v |= dep.get(t, 0)
            if v and dep.get(results[0], 0) != v | dep.get(results[0], 0):
                v |= dep.get(results[0], 0)
                for r in results:
                    dep[r] = v
                changed = True

    def value_mask(val):
        v = 0
        for t in TOKEN_RE.findall(val):
            v |= dep.get(t, 0) | dep.get(t.split('#')[0], 0)
        return v

    def runs(v, lo, n, d=0):
        """Bits lo .. lo+n-1 of value v as runs (bits, mask), from the least
        significant: split as the concatenations, slices and copies that make
        v, down to the inputs' pieces."""
        if v in pieces:
            if any(w is None for (a, w, bit) in pieces[v]):
                return [(n, whole[v])]
            return [(min(lo + n, a + w) - max(lo, a), bit) for (a, w, bit) in pieces[v]
                    if a < lo + n and lo < a + w]
        rhs = defs.get(v)
        if rhs is not None and d < 256:
            m = CONCAT_RE.match(rhs)
            if m:
                out, at = [], 0
                # the first operand is the most significant
                for x, w in reversed(list(zip(m.group(1).split(', '),
                                              (int(t[1:]) for t in m.group(2).split(', '))))):
                    a, b = max(lo, at), min(lo + n, at + w)
                    if a < b:
                        out += runs(x, a - at, b - a, d + 1)
                    at += w
                return out
            m = EXTRACT_RE.match(rhs)
            if m:
                return runs(m.group(1), int(m.group(2)) + lo, n, d + 1)
            m = COPY_RE.match(rhs)
            if m and (m.group(4) or m.group(2) == m.group(3)):
                return runs(m.group(1) or m.group(4), lo, n, d + 1)
        return [(n, value_mask(v))]

    def atoms_of(mask):
        out = []
        while mask:
            low = mask & -mask
            out.append(atoms[low.bit_length() - 1])
            mask ^= low
        return tuple(out)

    out, bits = {}, {}
    for n, val, w in zip(outs, outputs, out_w):
        if w is None or not SSA_RE.fullmatch(val):
            rs = [(w, value_mask(val))]
        else:
            rs = []
            for k, mk in runs(val, 0, w):
                if rs and rs[-1][1] == mk:
                    rs[-1] = (rs[-1][0] + k, mk)
                else:
                    rs.append((k, mk))
        at, total = 0, 0
        bits[n] = []
        for k, mk in rs:
            bits[n].append((at, k, atoms_of(mk)))
            at += k or 0
            total |= mk
        out[n] = sorted({a[0] for a in atoms_of(total)})
    # Outputs that are an input as it is (a wire through the module), and the
    # inputs nothing else uses.
    in_name = {ssa: n for (n, ssa) in ins}
    ident = {n: in_name[val] for n, val in zip(outs, outputs) if val in in_name}
    used = set()
    for line in mod.body:
        if not line.strip().startswith('hw.output'):
            used.update(TOKEN_RE.findall(line))
    wire_only = {n for (n, ssa) in ins if ssa not in used}
    rewire, rewire_only = rewire_pieces(mod)
    return {'deps': out, 'bits': bits, 'ident': ident, 'wire_only': wire_only, 'rewire': rewire,
            'rewire_only': rewire_only}


# arcilator's LLVM IR: a state slot's address (a byte offset from the state
# pointer), a load and a store
LL_GEP_RE = re.compile(r'^\s*(%[\w.]+) = getelementptr i8, ptr %0, i64 (\d+)$')
LL_LOAD_RE = re.compile(r'^(\s*)(%[\w.]+) = load (i\d+), ptr (%[\w.]+)(?:, align \d+)?$')
LL_STORE_RE = re.compile(r'^\s*store i\d+ \S+, ptr (%[\w.]+)(?:, align \d+)?$')

# The widest integer an SLP bundle may hold. A wider one is a register array
# flattened into one value (256 entries of 74 bits as an i18944): llc splits
# each lane of such a vector into its words, and at <128 x i18944> its
# SelectionDAG legalization crashes. The lanes are word operations either way,
# so the vector saves nothing.
SLP_MAX_INT_BITS = 4096
LL_INT_RE = re.compile(r'(?<![\w%@$.])i(\d+)\b')


def widest_int(ll):
    """The widest integer type of the LLVM IR text ll, in bits (0 without one)."""
    return max(map(int, LL_INT_RE.findall(ll)), default=0)


def add_eval_variant(ll, sym, suffix, prev_off, drop_offs):
    """arcilator's LLVM IR `ll` of a model with eval function `<sym>_eval`,
    with a variant of it, `<sym>_<suffix>`: the eval function with its loads
    of the previous clock (offset `prev_off`; None: left as they are) the
    constant high, which makes the edge's code unreachable, and without its
    stores to the output slots at `drop_offs`. LLVM then drops the logic only
    those outputs read (and, the previous clock high, the edge). Outside the
    edge, an arcilator eval stores only its outputs and the previous clock
    (which it sets to the clock), so a variant leaves the rest of the state
    as the eval function would. Two variants (docs/cpu_backend.md, 2.1):

    - `<sym>_comb` (the previous clock high, the Moore outputs dropped): the
      combinational phase's evaluation. The engine evaluates an instance
      there with its clock and its previous clock high (no edge), its state
      as its last edge (or its initial settling) left it: its Moore outputs
      (no combinational path from an input) already hold what the eval
      function would store again from the same state.
    - `<sym>_edge` (the previous clock as it is, the outputs that are Mealy in
      all their bits dropped): the edge of an instance whose combinational
      phase evaluates it anyway (the engine then marks it dirty after its
      edge, so that its first item recomputes those outputs).

    Returns (the IR with the function added, a note), or (None, the reason) if
    the eval function is not in the expected form (the engine then uses the
    eval function instead)."""
    lines = ll.split('\n')
    head = f'define void @{sym}_eval(ptr %0)'
    s = next((i for i, x in enumerate(lines) if x.startswith(head)), None)
    if s is None:
        return None, f'no {head}'
    e = next((i for i in range(s, len(lines)) if lines[i] == '}'), None)
    if e is None:
        return None, f'{sym}_eval does not end'
    body = lines[s:e + 1]
    gep = {m.group(1): int(m.group(2)) for m in map(LL_GEP_RE.match, body) if m}

    def off(p):
        return 0 if p == '%0' else gep.get(p)

    out, nprev, nst = [body[0].replace(f'@{sym}_eval(', f'@{sym}_{suffix}(', 1)], 0, 0
    for x in body[1:]:
        m = LL_LOAD_RE.match(x)
        if m and prev_off is not None and off(m.group(4)) == prev_off:
            if m.group(3) != 'i1':
                return None, f'the previous clock loaded as {m.group(3)}'
            out.append(f'{m.group(1)}{m.group(2)} = or i1 true, false')
            nprev += 1
            continue
        m = LL_STORE_RE.match(x)
        if m and off(m.group(1)) in drop_offs:
            nst += 1
            continue
        out.append(x)
    if prev_off is not None and not nprev:
        return None, 'no load of the previous clock'
    return '\n'.join(lines + out + ['']), f'{nst} output stores dropped'


# an SSA name as MLIR allows it (`%c-3_i3`: a negative constant's)
SSA = r'%[\w$.\-]+'
SSA_RE = re.compile(SSA)
DEF_RE = re.compile(r'^\s*(' + SSA + r') = ')
INT_TY_RE = re.compile(r'^i(\d+)$')
# A unit's IR is read as text by value name, so it is printed with names unique
# across regions (the printer numbers sibling regions alike by default).
UNIQUE_SSA = '--mlir-print-unique-ssa-ids'
RESULTS_RE = re.compile(r'^\s*(' + SSA + r')(?::\d+)? = ')


def check_unique_defs(name, body):
    """Refuse (ValueError) a unit whose IR defines a value name twice: a
    reading by name would take one definition for the other (a use of the
    first, in one region, for a use of the second, in a sibling one)."""
    seen = set()
    for line in body:
        m = RESULTS_RE.match(line)
        if m:
            if m.group(1) in seen:
                raise ValueError(f'{name}: value {m.group(1)} defined twice in its pre.mlir (the unit must be '
                                 f'printed with unique value names, {UNIQUE_SSA})')
            seen.add(m.group(1))
CONST_RE = re.compile(r'^hw\.constant (-?\d+|true|false)(?: : i(\d+))?$')
EXTRACT_RE = re.compile(r'^comb\.extract (' + SSA + r') from (\d+) : \(i(\d+)\) -> i(\d+)$')
CONCAT_RE = re.compile(r'^comb\.concat ((?:' + SSA + r')(?:, ' + SSA + r')*) : ((?:i\d+)(?:, i\d+)*)$')
REPLICATE_RE = re.compile(r'^comb\.replicate (' + SSA + r') : \(i(\d+)\) -> i(\d+)$')
COPY_RE = re.compile(r'^hw\.(?:bitcast (' + SSA + r') : \(i(\d+)\) -> i(\d+)|wire (' + SSA + r')(?: sym \S+)? : i(\d+))$')


def rewire_pieces(mod):
    """The outputs of a module (its pre.mlir) whose value only rearranges the
    bits of its inputs and constants (concatenations, slices, replications,
    copies): per such output, its bits from the least significant, as pieces
    ('in', input port, first bit, bits) or ('const', value, bits). The engine
    copies these bits from wherever the inputs come from, so such an output is
    not evaluated (a glue module's repacking of an interface's fields costs no
    level). Outputs that depend on no input are left out. Also returns the
    inputs only such outputs use: {input: the outputs that use it}."""
    width, ins = {}, {}
    for (d, n, ssa, ty) in mod.ports:
        m = INT_TY_RE.match(ty.strip())
        if d == 'in' and m:
            width[ssa], ins[ssa] = int(m.group(1)), n
    defs, outputs = {}, None
    for line in mod.body:
        st = line.strip()
        if st.startswith('hw.output'):
            rest = st[len('hw.output'):]
            outputs = split_top(rest[:rest.index(' : ')]) if ' : ' in rest else []
            continue
        m = DEF_RE.match(line)
        if m is None:
            continue
        rhs = line[m.end():].strip()
        if rhs.startswith(('comb.concat ', 'comb.extract ', 'comb.replicate ', 'hw.constant ', 'hw.bitcast ',
                           'hw.wire ')):
            defs[m.group(1)] = rhs
    memo = {}

    def norm(ps):
        out = []
        for p in ps:
            if out and p[0] == 'in' and out[-1][0] == 'in' and out[-1][1] == p[1] and out[-1][2] + out[-1][3] == p[2]:
                out[-1] = ('in', p[1], out[-1][2], out[-1][3] + p[3])
            elif out and p[0] == 'const' and out[-1][0] == 'const':
                out[-1] = ('const', out[-1][1] | (p[1] << out[-1][2]), out[-1][2] + p[2])
            else:
                out.append(p)
        return out

    def piece_slice(ps, lo, n):
        out, at = [], 0
        for p in ps:
            w = p[3] if p[0] == 'in' else p[2]
            a, b = max(lo, at), min(lo + n, at + w)
            if a < b:
                if p[0] == 'in':
                    out.append(('in', p[1], p[2] + a - at, b - a))
                else:
                    out.append(('const', (p[1] >> (a - at)) & ((1 << (b - a)) - 1), b - a))
            at += w
        return out

    def pieces(v):
        if v in ins:
            return [('in', ins[v], 0, width[v])]
        if v in memo:
            return memo[v]
        rhs = defs.get(v)
        memo[v] = None  # (a loop: not a rearrangement)
        if rhs is None:
            return None
        r = None
        m = CONST_RE.match(rhs)
        if m:
            w = int(m.group(2) or 1)
            val = {'true': 1, 'false': 0}.get(m.group(1))
            val = (int(m.group(1)) if val is None else val) & ((1 << w) - 1)
            r = [('const', val, w)]
        m = None if r else EXTRACT_RE.match(rhs)
        if m:
            src = pieces(m.group(1))
            r = None if src is None else piece_slice(src, int(m.group(2)), int(m.group(4)))
        m = None if r is not None else CONCAT_RE.match(rhs)
        if m:
            r = []
            for x in reversed(m.group(1).split(', ')):  # the first operand is the most significant
                p = pieces(x)
                if p is None:
                    r = None
                    break
                r += p
        m = None if r is not None else REPLICATE_RE.match(rhs)
        if m:
            src = pieces(m.group(1))
            k = int(m.group(3)) // int(m.group(2))
            r = None if src is None or int(m.group(3)) % int(m.group(2)) else src * k
        m = None if r is not None else COPY_RE.match(rhs)
        if m:
            x, a, b = (m.group(1), m.group(2), m.group(3)) if m.group(1) else (m.group(4), m.group(5), m.group(5))
            r = pieces(x) if a == b else None
        memo[v] = None if r is None else norm(r)
        return memo[v]
    outs = [n for (d, n, ssa, ty) in mod.ports if d == 'out']
    found = {}
    for n, val in zip(outs, outputs or []):
        ps = pieces(val) if SSA_RE.fullmatch(val) else None
        if ps and any(p[0] == 'in' for p in ps):
            found[n] = ps
    # The inputs nothing but those outputs uses: every other use of a value
    # (an op that is not a rearrangement, another output) marks it and, through
    # rearrangements, the values it is made of.
    other = set()
    for line in mod.body:
        st = line.strip()
        if st.startswith('hw.output'):
            continue
        m = DEF_RE.match(line)
        if m is None:
            other.update(SSA_RE.findall(st))
        elif m.group(1) not in defs:
            other.update(SSA_RE.findall(line[m.end():]))
    for n, val in zip(outs, outputs or []):
        if n not in found:
            other.update(SSA_RE.findall(val))
    stack = [v for v in other if v in defs]
    while stack:
        v = stack.pop()
        for x in SSA_RE.findall(defs[v].split(' : ')[0]):
            if x not in other:
                other.add(x)
                if x in defs:
                    stack.append(x)
    only = {}
    for ssa, n in ins.items():
        if ssa not in other:
            only[n] = [o for o, ps in found.items() if any(p[0] == 'in' and p[1] == n for p in ps)]
    return found, only


def default_circt_bin():
    """FOLDSIM_CPU_CIRCT_BIN, else the installation's libexec/foldsim_cpu (the tools of
    the CIRCT foldsim was built on), else '' (PATH)."""
    if os.environ.get('FOLDSIM_CPU_CIRCT_BIN'):
        return os.environ['FOLDSIM_CPU_CIRCT_BIN']
    own = os.path.normpath(os.path.join(os.path.dirname(os.path.realpath(__file__)),
                                        '..', 'libexec', 'foldsim_cpu'))
    return own if os.path.isfile(os.path.join(own, 'arcilator')) else ''


def default_foldsim_opt():
    """FOLDSIM_OPT, else the foldsim-opt beside this script (the installation's or the
    build tree's bin), else 'foldsim-opt' (PATH)."""
    if os.environ.get('FOLDSIM_OPT'):
        return os.environ['FOLDSIM_OPT']
    own = os.path.join(os.path.dirname(os.path.realpath(__file__)), 'foldsim-opt')
    return own if os.path.isfile(own) else 'foldsim-opt'



def arcilator_has_option(arcilator, opt):
    """Whether an arcilator's option list names opt."""
    try:
        p = subprocess.run([arcilator, '--help-hidden'], capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.SubprocessError):
        return False
    return opt in p.stdout

def arcilator_has_activity(arcilator):
    """Whether an arcilator has the activity pass (--activity, the CIRCT fork's
    arc-activity): its option list names --activity-region-size."""
    return arcilator_has_option(arcilator, '--activity-region-size')

def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--models', required=True)
    ap.add_argument('--top', required=True)
    ap.add_argument('--out', required=True)
    ap.add_argument('--circt-bin', default=default_circt_bin())
    ap.add_argument('--foldsim-opt', default=default_foldsim_opt(),
                    help='foldsim-opt (default: the one beside this script, else PATH)')
    ap.add_argument('--jobs', type=int, default=os.cpu_count())
    ap.add_argument('--opt', default='-O3')
    ap.add_argument('--march', default=os.environ.get('FOLDSIM_CPU_MARCH') or 'native',
                    help='llc\'s -mcpu and the batched backend\'s -march (default FOLDSIM_CPU_MARCH, else native; '
                         'a fixed target such as x86-64-v3 makes objects any machine of it runs, and a class '
                         'cache shared by such machines)')
    ap.add_argument('--define', action='append', default=[], metavar='NAME=VALUE',
                    help='a constant of the build for the host, written into fscpu_engine.h')
    ap.add_argument('--batch', action='append',
                    default=[c for c in os.environ.get('FOLDSIM_CPU_BATCH', '').replace(',', ' ').split() if c],
                    metavar='CLASS',
                    help='a class (module) to compile into a batched backend, all its instances in one state '
                         '(default FOLDSIM_CPU_BATCH, a list); see docs/cpu_backend.md')
    ap.add_argument('--batch-min', type=int, default=int(os.environ.get('FOLDSIM_CPU_BATCH_MIN', '2') or 0),
                    help='also batch every class of at least this many instances, if the backend takes it '
                         '(default FOLDSIM_CPU_BATCH_MIN, else 2: multi-instance classes, as fsim; 0: none)')
    ap.add_argument('--batch-span', type=float, default=float(os.environ.get('FOLDSIM_CPU_BATCH_SPAN') or 0.25),
                    help='a batched block\'s instances lie within one subtree of at most this fraction of the '
                         'design (default FOLDSIM_CPU_BATCH_SPAN, else 0.25: no block spans the subtrees a tree '
                         'placement on 4 threads separates; 1: any)')
    ap.add_argument('--batch-span-1t', type=float,
                    default=float(os.environ.get('FOLDSIM_CPU_BATCH_SPAN_1T') or 1.0),
                    help='the span of the blocks of the form the engine runs on one thread (default '
                         'FOLDSIM_CPU_BATCH_SPAN_1T, else 1: a class\'s instances in as few blocks as its lanes '
                         'allow). Where it gives a class other blocks than --batch-span, the classes are built in '
                         'both forms and the engine takes one at start: this one on one thread, --batch-span\'s on '
                         'several (FOLDSIM_CPU_THREADS)')
    ap.add_argument('--batch-backend', default=os.environ.get('FOLDSIM_CPU_BATCH_BACKEND', 'foldsim_cpu_kernels'),
                    help='the Python module that builds batched backends (default FOLDSIM_CPU_BATCH_BACKEND, '
                         'else foldsim_cpu_kernels)')
    ap.add_argument('--no-comb-fn', dest='comb_fn', action='store_false',
                    default=os.environ.get('FOLDSIM_CPU_COMB_FN', '1') != '0',
                    help='no eval variants per unit (add_eval_variant): the engine evaluates a unit with its eval '
                         'function in both phases (default: _comb and _edge, unless FOLDSIM_CPU_COMB_FN=0)')
    ap.add_argument('--no-mem-flag', dest='mem_flag', action='store_false',
                    default=os.environ.get('FOLDSIM_CPU_MEM_FLAG', '1') != '0',
                    help='no memory-write flag per class (foldsim-mem-write-flag) and no memory layout: an instance '
                         'that may skip its edge snapshots its whole state, memories included (default: the state '
                         'outside its memories and the flag, unless FOLDSIM_CPU_MEM_FLAG=0)')
    ap.add_argument('--activity', type=int, metavar='N',
                    default=int(os.environ.get('FOLDSIM_CPU_ACTIVITY_REGION') or 150),
                    help='activity-driven evaluation inside each arcilator model (arcilator --activity, '
                         'docs/cpu_backend.md 2.4): its logic in regions of about N operations, each evaluated only '
                         'if a value it reads changed; 0: off (default FOLDSIM_CPU_ACTIVITY_REGION, else 150; off '
                         'with a warning if the arcilator has no --activity; the run-time FOLDSIM_CPU_ACTIVITY '
                         'picks the objects an instance runs)')
    ap.add_argument('--mux-cf', type=int, metavar='N',
                    default=int(os.environ.get('FOLDSIM_CPU_MUX_CF') or 30),
                    help='conditional lowering of large mux cones (arcilator --mux-to-control-flow): a mux whose '
                         'costlier arm has a cone of its own of cost >= N becomes a branch computing only the taken '
                         'arm; 0: off (default FOLDSIM_CPU_MUX_CF, else 30; off with a warning if the arcilator '
                         'has no --mux-to-control-flow)')
    ap.add_argument('--reg-arrays', type=int, metavar='N',
                    default=int(os.environ.get('FOLDSIM_CPU_REG_ARRAYS') or 4),
                    help='registers written through a decoded index as memories (circt-opt '
                         '--arc-infer-register-arrays on each unit before its form is chosen): a group of at least '
                         'N registers that one structure updates, each when an index selects it, becomes a '
                         'seq.firmem with a write port per index and a read port per index mux tree; 0: off '
                         '(default FOLDSIM_CPU_REG_ARRAYS, else 4; off with a warning if circt-opt has no '
                         'arc-infer-register-arrays)')
    ap.add_argument('--cache', default='',
                    help='the class cache, compiled classes shared between builds (default FOLDSIM_CPU_CACHE; '
                         'its size cap FOLDSIM_CPU_CACHE_MAX, default 5G): see foldsim_cpu_cache.py')
    a = ap.parse_args()

    tool = lambda t: os.path.join(a.circt_bin, t) if a.circt_bin else t
    # An arcilator without the activity pass (a stock CIRCT): the plain
    # objects only, as with --activity 0
    if a.activity > 0 and not arcilator_has_activity(tool('arcilator')):
        print(f'foldsim-cpu: warning: {tool("arcilator")} has no --activity (arc-activity); '
              'building without activity objects (--activity 0)', file=sys.stderr, flush=True)
        a.activity = 0
    if a.mux_cf > 0 and not arcilator_has_option(tool('arcilator'), '--mux-to-control-flow'):
        print(f'foldsim-cpu: warning: {tool("arcilator")} has no --mux-to-control-flow; '
              'building without it (--mux-cf 0)', file=sys.stderr, flush=True)
        a.mux_cf = 0
    # arcilator's options for every object
    if a.reg_arrays > 0 and not arcilator_has_option(tool('circt-opt'), '--arc-infer-register-arrays'):
        print(f'foldsim-cpu: warning: {tool("circt-opt")} has no arc-infer-register-arrays; '
              'building without it (--reg-arrays 0)', file=sys.stderr, flush=True)
        a.reg_arrays = 0
    arc_opts = [f'--mux-to-control-flow={a.mux_cf}'] if a.mux_cf > 0 else []
    # arcilator's options for the activity-driven evaluation
    # (FOLDSIM_CPU_ACTIVITY_STATS=1: each region counts its executions in a state named
    # act$n<region>$w<ops>, for a profile; slower)
    # (FOLDSIM_CPU_ACTIVITY_BRANCHLESS=N: a change that clears at most N flags
    # applied without a branch, arcilator --activity-branchless)
    bl = int(os.environ.get('FOLDSIM_CPU_ACTIVITY_BRANCHLESS', '0') or 0)
    # (FOLDSIM_CPU_ACTIVITY_PROFILE=FILE, a run's profile, written by an engine
    # built with FOLDSIM_CPU_ACTIVITY_STATS: lines `<class> <digest> <region>
    # <executions per cycle>`; a unit whose class and pre.mlir digest match is
    # compiled with the regions executed about every cycle not gated,
    # FOLDSIM_CPU_ACTIVITY_HOT_RATE (default 0.9) and more)
    prof = os.environ.get('FOLDSIM_CPU_ACTIVITY_PROFILE', '')
    prof_lines = {}
    if prof and os.path.exists(prof) and os.environ.get('FOLDSIM_CPU_ACTIVITY_STATS', '0') == '0':
        for line in open(prof):
            f = line.split()
            if len(f) == 4:
                prof_lines.setdefault((f[0], f[1]), []).append((f[2], f[3]))
    prof_opts = [f'--activity-hot-rate={os.environ.get("FOLDSIM_CPU_ACTIVITY_HOT_RATE", "0.9")}'] \
        if prof_lines else []
    act_opts = ['--activity', f'--activity-region-size={a.activity}'] + \
        ([f'--activity-branchless={bl}'] if bl else []) + prof_opts + \
        (['--activity-stats'] if os.environ.get('FOLDSIM_CPU_ACTIVITY_STATS', '0') != '0' else []) \
        if a.activity > 0 else []
    os.makedirs(a.out, exist_ok=True)
    sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
    import foldsim_cpu_cache
    # (the options that change what a class compiles to, beyond its cut MLIR, the tools and the target)
    cache = foldsim_cpu_cache.open_cache(a.cache, tool, a.opt, a.march, a.foldsim_opt,
                                         {'arc_opts': arc_opts, 'comb_fn': a.comb_fn, 'mem_flag': a.mem_flag,
                                          'reg_arrays': a.reg_arrays})
    t0 = time.time()
    text = unify_dpis(open(a.models).read())
    mods, externs, dpis = parse_modules(text)
    if a.top not in mods:
        sys.exit(f'foldsim-cpu: no module {a.top} in {a.models}')
    print(f'foldsim-cpu: {len(mods)} modules, {len(externs)} extern ({time.time() - t0:.1f} s)', flush=True)

    # The modules the top reaches, each cut at its instances of modules.
    names = set(mods)
    cuts, order = {}, []

    def visit(n):
        if n in cuts:
            return
        cuts[n] = cut(mods[n], names)
        for rec in cuts[n][2]:
            visit(rec['module'])
        order.append(n)

    sys.setrecursionlimit(10000)
    visit(a.top)
    uid = {n: k for k, n in enumerate(order)}

    # The instance tree, flat: every instance a unit with its own state buffer.
    units = []        # {'path','module'}
    links = []        # (src unit, src port, dst unit, dst port)

    def expand(n, path):
        u = len(units)
        units.append({'path': path, 'module': n})
        for rec in cuts[n][2]:
            c = expand(rec['module'], f'{path}.{rec["name"]}' if path else rec['name'])
            units[c]['parent'] = u
            for cport, oname in rec['in'].items():
                links.append((u, oname, c, cport))
            for cport, iname in rec['out'].items():
                links.append((c, cport, u, iname))
            for cport, val in rec['clock']:
                if val != '%' + clock_of(mods[n]):
                    sys.exit(f'foldsim-cpu: {n}: instance {rec["name"]} takes clock {val}, not the module\'s own')
        units[u]['end'] = len(units)   # depth first: u's subtree is units u .. end-1
        return u

    def clock_of(m):
        cl = [p[1] for p in m.ports if p[0] == 'in' and is_clock(p[3])]
        if len(cl) > 1:
            sys.exit(f'foldsim-cpu: {m.name} has {len(cl)} clocks; one clock domain only')
        return cl[0] if cl else ''

    expand(a.top, '')
    counts = {}
    for u in units:
        counts[u['module']] = counts.get(u['module'], 0) + 1
    print(f'foldsim-cpu: {len(order)} modules compiled, {len(units)} instances, {len(links)} links', flush=True)

    # An earlier run's units this one has no module for: gone, so that the
    # objects in units/ are the engine's own.
    udir = os.path.join(a.out, 'units')
    live = {str(k) for k in uid.values()}
    if os.path.isdir(udir):
        for k in os.listdir(udir):
            if k not in live:
                shutil.rmtree(os.path.join(udir, k))

    # A compiled unit's eval variants (add_eval_variant), added to its m.ll:
    # `_comb` without its Moore outputs (those comb_deps finds no input
    # reaching), `_edge` without its outputs that are Mealy in all their bits
    # (if it has any). Recorded in its variants.json: {'comb', 'edge': added,
    # 'note': what was dropped or why not (--no-comb-fn, or the unit's
    # analysis or IR does not allow it), 'comb_fn': the choice built for}.
    def eval_variants(n, d, ll_name='m.ll', state_name='state.json', sym_suffix='', edge=True):
        r = {'comb': False, 'edge': False, 'comb_fn': a.comb_fn, 'note': ''}
        if not a.comb_fn:
            return dict(r, note='--no-comb-fn')
        try:
            info = comb_deps(n, open(os.path.join(d, 'pre.mlir')).read(), clock_of(mods[n]))
        except ValueError as e:
            return dict(r, note=str(e).splitlines()[0])
        st = json.load(open(os.path.join(d, state_name)))[0]
        slots = {s['name']: s for s in st['states']}
        sym = st['evalFnSym']
        if not sym.endswith('_eval'):
            return dict(r, note=f'eval function {sym}')
        sym = sym[:-len('_eval')] + sym_suffix
        outs = {o: slots[o]['offset'] for o in info['deps'] if o in slots and slots[o]['type'] == 'output'}
        moore = {outs[o] for o in outs if not info['deps'][o]}
        mealy = {outs[o] for o in outs if info['bits'].get(o) and all(at for (_, _, at) in info['bits'][o])}
        clk = clock_of(mods[n])
        prev = slots.get(f'{clk}$prev', {}).get('offset') if clk else None
        ll = open(os.path.join(d, ll_name)).read()
        x, note = add_eval_variant(ll, sym, 'comb', prev, moore)
        if x is None:
            return dict(r, note=note)
        r.update(comb=True, note=f'comb: {note}')
        if mealy and edge:
            y, note = add_eval_variant(x, sym, 'edge', None, mealy)
            if y is not None:
                x = y
                r.update(edge=True)
            r['note'] += f'; edge: {note}'
        open(os.path.join(d, ll_name), 'w').write(x)
        return r

    # A unit's activity object (--activity, docs/cpu_backend.md 2.4): the
    # same pre.mlir through arcilator --activity, its functions renamed
    # fscpu_u<k>a_*, with a `_comb` variant (no `_edge`: a region that ran in an
    # edge is clean until a value it reads changes, so the combinational phase
    # would not run it again to store the outputs that edge left out; leaving
    # out the Moore outputs is exact, the evaluation with the edge that changes
    # what they read stores them). Its state is the unit's with the activity's
    # states after it (every state of the unit at the same offset: checked), so
    # the engine runs an instance with either object on one state. Recorded in
    # act.json: the options, its bytes, its flags' byte range, its variants.
    def drop_activity(d):
        for f in ('ma.o', 'act.json', 'ma.state.json', 'ma.ll', 'ma.bc', 'ma.o.tmp'):
            if os.path.exists(os.path.join(d, f)):
                os.remove(os.path.join(d, f))

    # A unit's lines of the profile (FOLDSIM_CPU_ACTIVITY_PROFILE), for its
    # class and its pre.mlir, written as arcilator takes them to act_prof.txt;
    # their digest ('' none).
    def unit_profile(n, d):
        lines = prof_lines.get((n, pre_digest(d))) if prof_lines else None
        if not lines:
            return ''
        text = ''.join(f'fscpu_u{uid[n]} {r} {x}\n' for r, x in lines)
        open(os.path.join(d, 'act_prof.txt'), 'w').write(text)
        return hashlib.sha256(text.encode()).hexdigest()

    def compile_activity(n):
        k = uid[n]
        d = os.path.join(a.out, 'units', str(k))
        af = os.path.join(d, 'act.json')
        # (and the arcilator that made it: the pass's output changes with it)
        arc = shutil.which(tool('arcilator')) or tool('arcilator')
        st = os.stat(arc) if os.path.exists(arc) else None
        want = {'act_opts': act_opts, 'arc_opts': arc_opts, 'comb_fn': a.comb_fn,
                'arcilator': [arc, st.st_size, int(st.st_mtime)] if st else [arc],
                'profile': unit_profile(n, d)}
        if os.path.exists(af) and os.path.exists(os.path.join(d, 'ma.o')):
            j = json.load(open(af))
            if all(j.get(x) == v for x, v in want.items()):
                return None
        drop_activity(d)
        xkey = None
        if cache and n in ckeys:
            # (the arcilator is in every key by its content; its path here is the record's)
            xkey = cache.derived_key('x', ckeys[n][0], {x: v for x, v in want.items() if x != 'arcilator'})
            if cache.fetch(xkey, d, k, ckeys[n][1], name=n) is not None:
                json.dump(dict(json.load(open(af)), arcilator=want['arcilator']), open(af, 'w'))
                how[n + '#act'] = 'cached'
                return None
        t = time.time()
        steps = [[tool('arcilator'), f'{d}/pre.mlir', '--no-generate-driver', '--observe-memories',
                  f'--state-file={d}/ma.state.json', '-o', f'{d}/ma.ll'] + arc_opts + act_opts +
                 ([f'--activity-profile={d}/act_prof.txt'] if want['profile'] else []),
                 'rename', 'eval-variants',
                 opt_step(n, f'{d}/ma.ll', f'{d}/ma.bc'),
                 [tool('llc'), a.opt, f'-mcpu={a.march}', '--relocation-model=pic', '-filetype=obj',
                  f'{d}/ma.bc', '-o', f'{d}/ma.o.tmp']]
        var = {}
        for st in steps:
            if st == 'rename':
                # (every global of the unit's: its functions, arcilator's runtime model record)
                ll = re.sub(r'@([\w.$]*?)fscpu_u' + str(k) + r'(?=_|[^\w$.]|$)', r'@\1fscpu_u' + str(k) + 'a',
                            open(f'{d}/ma.ll').read())
                # (any other function it defines, a DPI call's wrapper, local:
                # the plain object defines it too)
                ll = re.sub(r'^define (?!(?:private|internal|linkonce|linkonce_odr|weak|weak_odr|'
                            r'available_externally)\b)(?=[^@\n]*@(?![\w.$]*fscpu_u' + str(k) + r'a(?:_|\()))',
                            'define internal ', ll, flags=re.M)
                open(f'{d}/ma.ll', 'w').write(internal_runtime_record(ll))
                continue
            if st == 'eval-variants':
                var = eval_variants(n, d, 'ma.ll', 'ma.state.json', 'a', edge=False)
                continue
            st = st() if callable(st) else st
            p = subprocess.run(st, capture_output=True, text=True)
            if p.returncode:
                return f'{os.path.basename(st[0])} (--activity): ' + p.stderr.strip()[:2000]
        return lambda: finish_activity(n, d, af, want, var, t, xkey)

    # The activity object checked against the unit's state (its plain
    # object's, compiled by then) and recorded (and stored in the class
    # cache under xkey).
    def finish_activity(n, d, af, want, var, t, xkey=None):
        r = record_activity(n, d, af, want, var, t)
        if r is None and xkey:
            cache.store(xkey, d, uid[n], ckeys[n][1],
                        [f for f in ('act.json', 'ma.state.json', 'ma.o') if os.path.exists(os.path.join(d, f))],
                        time.time() - t, name=n)
        return r

    def record_activity(n, d, af, want, var, t):
        plain = json.load(open(f'{d}/state.json'))[0]
        act = json.load(open(f'{d}/ma.state.json'))[0]
        have = {(x['name'], x['type'], x['offset']) for x in act['states']}
        moved = [x['name'] for x in plain['states'] if (x['name'], x['type'], x['offset']) not in have]
        if moved or act['numStateBytes'] < plain['numStateBytes']:
            return f'arcilator --activity moved states of the unit: {moved[:5]}'
        # (the flag states: one byte each, or packed 64 to a word)
        fl = [x for x in act['states'] if re.fullmatch(r'act\$\d+', x['name'])]
        flags = [x['offset'] for x in fl]
        for f in ('ma.ll', 'ma.bc'):
            os.remove(os.path.join(d, f))
        if not flags:   # no region under a flag: nothing to skip
            os.remove(f'{d}/ma.o.tmp')
            json.dump(dict(want, regions=0), open(af, 'w'))
            return None
        os.replace(f'{d}/ma.o.tmp', f'{d}/ma.o')
        # (FOLDSIM_CPU_ACTIVITY_STATS: the counters' offsets, for the profile:
        # the evaluations, per region its executions and weight, per change site
        # its count)
        stats = {}
        for x in act['states']:
            m = re.fullmatch(r'act\$(?:(e)|n(\d+)\$w(\d+)|c\d+\$(.*)\$t(\d+))', x['name'])
            if m and m.group(1):
                stats['evals'] = x['offset']
            elif m and m.group(3):
                stats.setdefault('regions', []).append([x['offset'], int(m.group(3)), int(m.group(2))])
            elif m:
                stats.setdefault('changes', []).append([x['offset'], int(m.group(5)), m.group(4)])
        json.dump(dict(want, regions=len(flags), bytes=act['numStateBytes'], flags=[min(flags), max(x['offset'] + (x['numBits'] + 7) // 8 for x in fl)],
                       comb=bool(var.get('comb')), seconds=round(time.time() - t, 2),
                       **({'stats': stats} if 'evals' in stats else {})), open(af, 'w'))
        return None

    # Each module once: cut MLIR -> arcilator -> object (on_pre: called once
    # pre.mlir, the input of arcilator, is there). With the class cache, a
    # class an earlier build compiled is taken from it: by its cut MLIR (an
    # alias) before it is prepared, else by its prepared IR; a class compiled
    # here is stored in it (ckeys: each class's key and names; how: what the
    # cache gave).
    ckeys, how = {}, {}
    # the classes compiled without SLP vectorization: their widest integer
    slp_off = {}

    def opt_step(n, ll, out):
        """opt over the IR file ll, a step run once ll is written: without SLP
        vectorization where ll holds an integer wider than SLP_MAX_INT_BITS."""
        def cmd():
            w = widest_int(open(ll).read())
            if w <= SLP_MAX_INT_BITS:
                return [tool('opt'), a.opt, ll, '-o', out]
            slp_off[n] = w
            return [tool('opt'), a.opt, '-vectorize-slp=false', ll, '-o', out]
        return cmd

    def compile_one(n, on_pre=None):
        k = uid[n]
        d = os.path.join(a.out, 'units', str(k))
        os.makedirs(d, exist_ok=True)
        ports, body, _ = cuts[n]
        mp = os.path.join(d, 'm.mlir')
        # The DPI functions the module calls, declared as the models declare
        # them (the engine links their C code).
        text_body = '\n'.join(body)
        decls = [decl for sym, decl in dpis.items() if f'sim.func.dpi.call {sym}(' in text_body]
        src = ('module {\n' + '\n'.join(externs + decls) + '\n'
               f'  hw.module @fscpu_u{k}(' + ', '.join(port_text(p) for p in ports) + ')'
               + mods[n].header_tail + '\n' + '\n'.join(body) + '\n  }\n}\n')
        # An unpacked array (a port the import keeps unpacked: a top's
        # `logic x [N]`) as a packed one: the same elements in the same order
        # (the import converts between the two by hw.bitcast), which
        # hw-aggregate-ports-to-int then makes an integer as any packed array.
        src = src.replace('!hw.uarray<', '!hw.array<')
        old = open(mp).read() if os.path.exists(mp) else None
        vf = os.path.join(d, 'variants.json')
        # (an object of the other --comb-fn, --mux-cf or --reg-arrays choice is compiled again)
        flag = a.mem_flag and n != a.top
        var_ok = os.path.exists(vf) and json.load(open(vf)).get('comb_fn') == a.comb_fn \
            and json.load(open(vf)).get('mem_flag', False) == flag \
            and json.load(open(vf)).get('arc_opts', []) == arc_opts \
            and json.load(open(vf)).get('reg_arrays', 0) == a.reg_arrays
        if cache:
            akey, anames = cache.cut_key(src, k, extra=f'mem_flag={flag}')
        if old != src or not os.path.exists(os.path.join(d, 'm.o')) or not var_ok:
            drop_activity(d)
            if cache:
                r = cache.resolve_alias(akey, anames)
                if r and cache.fetch(r[0], d, k, r[1], final=False, name=n) is not None:
                    open(mp, 'w').write(src)
                    ckeys[n], how[n] = r, 'cached'
                    if on_pre:
                        on_pre()
                    return n, None, 0.0
            open(mp, 'w').write(src)
            # Bit-sliced logic merged back into words (a concatenation of per-bit muxes:
            # llc takes minutes on the shifts and ors of its lowering), then a cycle of
            # values no bit lies on (a packed array's part i+1 computed from its part i,
            # or one a merge closes) split into the bits each part reads: arcilator
            # orders whole values and refuses such a cycle as a combinational loop.
            steps = [[tool('circt-opt'), mp, '--pass-pipeline=builtin.module(hw-aggregate-ports-to-int,'
                      'hw.module(hw-aggregate-to-comb),canonicalize,cse)', '-o', f'{d}/pre0.mlir'],
                     # (the memory-write flag: not on the top, whose ports are the environment's).
                     # pre.mlir is read as text (comb_deps, rewire_pieces, the batched backend), by
                     # value name: printed with names unique across regions, as sibling regions (two
                     # processes) are otherwise numbered alike
                     [a.foldsim_opt, f'{d}/pre0.mlir', '--pass-pipeline=builtin.module('
                      'hw.module(foldsim-merge-bit-slices,foldsim-split-false-loops' + (',foldsim-mem-write-flag' if flag else '') +
                      '),canonicalize,cse)', UNIQUE_SSA, '-o', f'{d}/pre.mlir'],
                     'erase-unions',
                     'reg-arrays',
                     # --observe-memories: each memory named in the state file, where the host finds it
                     # by name (fscpu_memories), and its offsets, which the snapshots leave out (the code
                     # is the same)
                     [tool('arcilator'), f'{d}/pre.mlir', '--no-generate-driver', '--observe-memories',
                      f'--state-file={d}/state.json', '-o', f'{d}/m.ll'] + arc_opts,
                     'internalize',
                     'eval-variants',
                     opt_step(n, f'{d}/m.ll', f'{d}/m.bc'),
                     [tool('llc'), a.opt, f'-mcpu={a.march}', '--relocation-model=pic', '-filetype=obj',
                      f'{d}/m.bc', '-o', f'{d}/m.o.tmp']]
            t = time.time()
            for s in steps:
                if s == 'erase-unions':
                    pre = os.path.join(d, 'pre.mlir')
                    try:
                        lines = erase_unions(n, open(pre).read().split('\n'))
                    except ValueError as e:
                        return n, str(e), time.time() - t
                    open(pre, 'w').write('\n'.join(lines))
                    continue
                if s == 'reg-arrays':
                    # Registers written through a decoded index as memories, before the
                    # batched form is weighed against the plain one, so both see them; a
                    # unit without such registers keeps its pre.mlir as it is.
                    if a.reg_arrays > 0:
                        pre = os.path.join(d, 'pre.mlir')
                        p = subprocess.run([tool('circt-opt'), pre, '--pass-pipeline=builtin.module('
                                            f'arc-infer-register-arrays{{min-rows={a.reg_arrays}}},cse,canonicalize)',
                                            UNIQUE_SSA, '-o', f'{pre}.ra'], capture_output=True, text=True)
                        if p.returncode:
                            return n, 'circt-opt: ' + p.stderr.strip()[:2000], time.time() - t
                        if 'register_names = [' in open(f'{pre}.ra').read():
                            os.replace(f'{pre}.ra', pre)
                        else:
                            os.remove(f'{pre}.ra')
                    if cache:
                        # the prepared IR: a class of the same canonical form another build compiled
                        text = open(os.path.join(d, 'pre.mlir')).read()
                        ckeys[n] = cache.class_key(text, k)
                        if cache.fetch(ckeys[n][0], d, k, ckeys[n][1], local={'pre.mlir': text}, name=n) is not None:
                            cache.alias(akey, *ckeys[n])
                            how[n] = 'cached (prepared IR)'
                            os.remove(os.path.join(d, 'pre0.mlir'))
                            if on_pre:
                                on_pre()
                            return n, None, time.time() - t
                    if on_pre:
                        on_pre()
                    continue
                if s == 'internalize':
                    ll = os.path.join(d, 'm.ll')
                    text = open(ll).read()
                    x = internal_runtime_record(internalize(text, f'fscpu_u{k}_'))
                    if x != text:
                        open(ll, 'w').write(x)
                    continue
                if s == 'eval-variants':
                    var = eval_variants(n, d)
                    continue
                s = s() if callable(s) else s
                p = subprocess.run(s, capture_output=True, text=True)
                if p.returncode:
                    return n, f'{os.path.basename(s[0])}: ' + p.stderr.strip()[:2000], time.time() - t
            os.replace(f'{d}/m.o.tmp', f'{d}/m.o')
            json.dump(dict(var, mem_flag=flag, arc_opts=arc_opts, reg_arrays=a.reg_arrays), open(vf, 'w'))
            for f in ('pre0.mlir', 'm.ll', 'm.bc'):
                os.remove(os.path.join(d, f))
            if cache:
                cache.store(ckeys[n][0], d, k, ckeys[n][1], ('m.o', 'pre.mlir', 'state.json', 'variants.json'),
                            time.time() - t, aliases=(akey,), name=n)
            return n, None, time.time() - t
        if cache:   # unchanged since this directory's last build: its key, for its activity and batched objects
            ckeys[n] = cache.class_key(open(os.path.join(d, 'pre.mlir')).read(), k)
        if on_pre:
            on_pre()
        return n, None, 0.0

    # Each class's batched backend (--batch, --batch-min) is built as soon as
    # its own compilation is done: the classes are independent (each its own
    # directory), so both run side by side over the jobs, the largest class
    # first. The work is the tools' (the backend's Python is a small part), so
    # threads suffice.
    sel, backend = batch_setup(a, order, uid, counts)
    errors, results, batched = [], {}, {}
    t1 = time.time()
    # a unit's own weight: its module's text, its instances cut out
    weights = [sum(len(x) for x in cuts[u['module']][1]) for u in units]
    # the form for one thread (--batch-span-1t) and the one for several
    # (--batch-span): a class whose blocks differ between them is built twice
    caps = block_lanes(units, weights, a.batch_span_1t) if sel else {}
    caps_mt = block_lanes(units, weights, a.batch_span) if sel else {}

    # A batched class's backend object (its one-thread form, or with mt its
    # several-thread form), or its decline: from the class cache when an
    # earlier build made it, else built (and stored, unless the backend marks
    # the outcome batch.nocache: the machine's load decided it).
    def batch_job(n, lanes_max, mt=False):
        if not cache:
            return build_batch(a, backend, n, uid, counts, tool, lanes_max, mt=mt)
        k = uid[n]
        d = os.path.join(a.out, 'units', str(k))
        bkey = cache.batch_key(ckeys[n][0], backend, counts[n], lanes_max)
        if mt:
            bkey = cache.derived_key('m', bkey, {})
        sub = 'mt/' if mt else ''
        meta = cache.fetch(bkey, d, k, ckeys[n][1], name=n)
        if meta is not None:
            how[n + ('#batch_mt' if mt else '#batch')] = 'cached'
            return None if meta.get('declined') else json.load(open(os.path.join(d, sub + 'batch.json')))
        t = time.time()
        bj = build_batch(a, backend, n, uid, counts, tool, lanes_max, mt=mt)
        if os.path.exists(os.path.join(d, sub + 'batch.nocache')):
            cache.not_kept(n)
        else:
            files = ((sub + 'batch.json', 'batch_mt.o' if mt else 'batch.o') if bj else ()) + (sub + 'batch.log',)
            if not mt:
                files += tuple(f for f in ('l1/batch.json', 'l1/batch.o', 'l1/batch.log')
                               if os.path.exists(os.path.join(d, f)))
            cache.store(bkey, d, k, ckeys[n][1], [f for f in files if os.path.exists(os.path.join(d, f))],
                        time.time() - t, name=n, declined=bj is None)
        return bj

    # (a unit's activity object, --activity, compiled beside its plain object
    # from the same pre.mlir, finished once that is compiled and its class
    # known not batched; dropped if batched; deferred until batching declines
    # when batching is selected without a class cache)
    def unit_job(n):
        act = {}
        ready = threading.Event()
        th = None
        speculate_act = a.activity > 0 and (cache or n not in sel)
        if speculate_act:
            def run_act():
                ready.wait()
                if act.get('skip'):
                    return
                try:
                    act['r'] = compile_activity(n)
                except Exception as e:   # (reported as the unit's error)
                    act['r'] = f'--activity: {e!r}'
            th = threading.Thread(target=run_act)
            th.start()
        try:
            n, err, dt = compile_one(n, on_pre=ready.set)
        finally:
            act['skip'] = act.get('skip') or not ready.is_set()
            ready.set()
        b = None
        bm = 'same'   # the several-thread form: the same as the one-thread form's
        if not err and n in sel:
            t = time.time()
            b = (batch_job(n, caps.get(n)), time.time() - t)
            if caps_mt.get(n) != caps.get(n):
                bm = batch_job(n, caps_mt.get(n), mt=True)
        if th:
            th.join()
        d = os.path.join(a.out, 'units', str(uid[n]))
        if err:
            pass
        elif a.activity > 0 and (b is None or b[0] is None or bm is None):
            t = time.time()
            if speculate_act:
                r = act.get('r')
            else:
                try:
                    r = compile_activity(n)
                except Exception as e:
                    r = f'--activity: {e!r}'
            err = r() if callable(r) else r
            dt += time.time() - t
        else:   # batched, or no --activity
            # (an activity object compiled all the same, recorded into the class
            # cache: a later build of the class, batched or not, takes it)
            r = act.get('r')
            if cache and callable(r):
                r()
            drop_activity(d)
        return n, err, dt, b, bm

    big_first = sorted(order, key=lambda n: -sum(len(x) for x in cuts[n][1]))
    with cf.ThreadPoolExecutor(a.jobs) as ex:
        for fut in cf.as_completed([ex.submit(unit_job, n) for n in big_first]):
            n, err, dt, b, bm = fut.result()
            results[n] = (err, dt, b, bm)
            if err:
                errors.append((n, err))
    for n in order:
        err, dt, b, _ = results[n]
        print(f'  {n:50} x{counts[n]:<5} {dt:7.1f} s' + (f'  SLP off (i{slp_off[n]})' if n in slp_off else '') +
              (f'  ERROR {err.splitlines()[0][:200]}' if err else ''), flush=True)
    if errors:
        for n, err in errors:
            sys.stderr.write(f'\nfoldsim-cpu: {n} did not compile:\n{err}\n')
        sys.exit(1)
    for n in order:
        b = results[n][2]
        if b is None:
            continue
        bj, dt = b
        if bj is None:
            print(f'  {n:50} x{counts[n]:<5} {dt:7.1f} s  batch declined', flush=True)
            continue
        batched[n] = bj
        print(f'  {n:50} x{counts[n]:<5} {dt:7.1f} s  batched ({a.batch_backend})', flush=True)
    # the several-thread form's batched classes: the one-thread form's, but
    # those built again in blocks of their own (their batch.json, or declined)
    batched_mt = {}
    for n in order:
        if n not in results or results[n][2] is None:
            continue
        bm = results[n][3]
        if bm == 'same':
            if n in batched:
                batched_mt[n] = batched[n]
        elif bm is not None:
            batched_mt[n] = dict(bm, sym='t')
    if {n: bj.get('granule') for n, bj in batched_mt.items()} == {n: bj.get('granule') for n, bj in batched.items()}:
        batched_mt = None   # one form
    else:
        print('foldsim-cpu: several-thread form: ' + ', '.join(
            f'{n} {"x" + str(batched_mt[n]["granule"]) if n in batched_mt else "per instance"}'
            for n in order if (n in batched) != (n in batched_mt) or
            (n in batched and batched[n].get('granule') != batched_mt[n].get('granule'))), flush=True)
    print(f'foldsim-cpu: compiled in {time.time() - t1:.1f} s', flush=True)
    if cache:
        report_cache(cache, order, how)

    # State layouts.
    layout = {}
    for n in order:
        st = json.load(open(os.path.join(a.out, 'units', str(uid[n]), 'state.json')))[0]
        ports = {s['name']: (s['offset'], s['numBits'], s['type']) for s in st['states'] if s['type'] != 'memory'}
        # its memories' bytes (--observe-memories), and the flag that says an edge wrote one
        mems = sorted((s['offset'], s['stride'] * s['depth']) for s in st['states'] if s['type'] == 'memory')
        layout[n] = {'bytes': st['numStateBytes'], 'ports': ports, 'initial': st.get('initialFnSym', ''),
                     'mems': mems,
                     'clock': clock_of(mods[n]),
                     'variants': json.load(open(os.path.join(a.out, 'units', str(uid[n]), 'variants.json'))),
                     'memories': [(s['name'], s['offset'], s.get('stride', (s['numBits'] + 7) // 8),
                                   s.get('depth', 1), s['numBits']) for s in st['states'] if s['type'] == 'memory']}
        af = os.path.join(a.out, 'units', str(uid[n]), 'act.json')
        if os.path.exists(af) and json.load(open(af)).get('regions'):
            layout[n]['act'] = json.load(open(af))

    def plan(batched, quiet=False):
        """The links and schedule of the form with these batched classes."""
        layout = {n: dict(v) for n, v in base_layout.items()}
        def say(x, **k):
            print(x.replace('foldsim-cpu: ', 'foldsim-cpu: (several-thread form) ') if quiet else x, **k)
        # Batched classes: a backend may compile a class into one state for all
        # its instances; its ports are then the backend's (batch.json: a port's
        # offset is its index).
        for n, bj in batched.items():
            layout[n] = dict(layout[n], batch=bj,
                             ports={p['name']: (i, p['bits'], 'input' if p['dir'] == 'in' else 'output')
                                    for i, p in enumerate(bj['ports'])})

        def port(n, p, kind):
            q = layout[n]['ports'].get(p)
            if q is None:
                sys.exit(f'foldsim-cpu: {n} has no {kind} {p} in its state (arcilator dropped it?)')
            return q

        # Links, deduplicated and grouped by source unit; a link whose input the
        # model dropped (unused) is dropped too.
        lk = []
        dropped = 0
        for (su, sp, du, dp) in links:
            sm, dm = units[su]['module'], units[du]['module']
            s = layout[sm]['ports'].get(sp)
            dq = layout[dm]['ports'].get(dp)
            if dq is None:
                dropped += 1
                continue
            if s is None:
                sys.exit(f'foldsim-cpu: {sm} output {sp} missing from its state')
            if s[1] != dq[1]:
                sys.exit(f'foldsim-cpu: link {units[su]["path"]}.{sp} ({s[1]} bits) -> '
                         f'{units[du]["path"]}.{dp} ({dq[1]} bits)')
            lk.append((su, s[0], du, dq[0], s[1], sp, dp, 0, 0, False))
        lk = sorted(set(lk))
        say(f'foldsim-cpu: {len(lk)} links ({dropped} into unused inputs dropped)', flush=True)

        # The top's ports, for the environment.
        top = layout[a.top]
        top_ports = [(n, off, bits, ty) for n, (off, bits, ty) in sorted(top['ports'].items(), key=lambda x: x[1][0])]

        # Each module's combinational paths from inputs to outputs, and from them
        # the cycle's schedule.
        deps, info, errors = {}, {}, []
        for n in order:
            text = open(os.path.join(a.out, 'units', str(uid[n]), 'pre.mlir')).read()
            try:
                info[n] = comb_deps(n, text, layout[n]['clock'])
                deps[n] = info[n]['deps']
                # no op with an effect outside the state (a DPI call, a print, ...)
                layout[n]['pure'] = not re.search(r'\b(sim|func|llvm|verif|emit)\.', text)
                layout[n]['edge_pure'] = edge_pure(text)
                # no register or memory: its evaluation only computes its outputs
                layout[n]['stateless'] = not re.search(r'\bseq\.(firreg|compreg|firmem|hlmem|shiftreg)\b', text)
            except ValueError as e:
                errors.append(str(e))
            # an op clocked by the module's clock (a register, a memory port, a clocked call): clocked state
            layout[n]['clocked'] = bool(re.search(r' clock %', text))
            if 'batch' not in layout[n] and layout[n]['clocked'] \
                    and f'{layout[n]["clock"]}$prev' not in layout[n]['ports']:
                errors.append(f'{n}: no {layout[n]["clock"]}$prev in its state file: arcilator must name the '
                              'previous value of the clock (a CIRCT with the named posedge state)')
        if errors:
            sys.exit('foldsim-cpu: ' + '\nfoldsim-cpu: '.join(errors))
        # A batched class: the inputs its backend finds an output depending on
        # (by port) that this analysis does not, the whole port, on every bit of
        # the output. (The backend computes the module's function: where both
        # find the input, the analysis's bits are as sound and finer.)
        for n, bj in batched.items():
            names_ = [p['name'] for p in bj['ports']]
            for (o, ins_) in bj.get('mealy', []):
                on = names_[o]
                extra = sorted({names_[i] for i in ins_} - set(deps[n].get(on, [])))
                if not extra:
                    continue
                deps[n][on] = sorted(set(deps[n].get(on, [])) | set(extra))
                add = tuple((i, 0, layout[n]['ports'][i][1]) for i in extra)
                runs = info[n]['bits'].get(on) or [(0, layout[n]['ports'][on][1], ())]
                info[n]['bits'][on] = [(a, w, tuple(sorted(set(at) | set(add)))) for (a, w, at) in runs]
        # the top's outputs the environment reads: those no link reads
        env_outs = {p for p, (off, bits, ty) in layout[a.top]['ports'].items() if ty == 'output'} - \
            {x[5] for x in lk if x[0] == 0}
        lk, top_in, consts = forward_wires(units, layout, lk, info)
        lk, top_in, consts, dead = drop_dead(units, layout, lk, consts, info, env_outs)
        say(f'foldsim-cpu: {len(lk)} links after forwarding through wires ({sum(1 for x in lk if x[9])} bit segments, '
              f'{sum(c[3] for c in consts)} constant bits)', flush=True)
        lk, sched = schedule(units, lk, {n: info[n]['bits'] for n in order}, top_in)
        nlk = len(lk)
        lk, sched = merge_links(units, layout, lk, sched)
        say(f'foldsim-cpu: {len(lk)} copies per cycle ({nlk} links, those adjacent in both states merged)',
              flush=True)

        return layout, lk, top_ports, sched, consts, dead, deps

    base_layout = layout
    layout, lk, top_ports, sched, consts, dead, deps = plan(batched)
    if batched_mt is None:
        o = emit_engine(a, order, uid, units, layout, lk, top_ports, sched, consts, dead)
    else:
        f = plan(batched_mt, quiet=True)
        o = emit_engine(a, order, uid, units, *f[:6], nspace='fscpu_mt', header=False) + \
            emit_engine(a, order, uid, units, layout, lk, top_ports, sched, consts, dead, nspace='fscpu_1t',
                        header_batched=set(batched_mt)) + [ENGINE_FORMS_CPP]
    open(os.path.join(a.out, 'engine.cpp'), 'w').write('\n'.join(o))
    json.dump({'modules': {n: {'unit': uid[n], 'instances': counts[n], 'state_bytes': layout[n]['bytes'],
                               'outputs': len(deps[n]),
                               'mealy_outputs': sum(1 for v in deps[n].values() if v)}
                           for n in order},
               'instances': len(units), 'links': len(lk),
               'levels': sched['levels'],
               'comb_units_per_level': [sum(1 for (u, L) in sched['items'] if L == lv)
                                        for lv in range(1, sched['levels'] + 1)],
               'links_per_level': [sched['link_level'].count(lv) for lv in range(-1, sched['levels'] + 1)],
               'compared_links': sum(1 for c in sched['cmp_link'] if c),
               'bit_segments': sum(1 for x in lk if x[9]), 'constant_bits': sum(c[3] for c in consts),
               'dead_instances': len(dead)},
              open(os.path.join(a.out, 'engine.json'), 'w'), indent=1)
    print(f'foldsim-cpu: {sched["levels"]} combinational levels, '
          f'{len(sched["items"])} combinational evaluations per cycle at most', flush=True)
    print(f'foldsim-cpu: done in {time.time() - t0:.1f} s', flush=True)


LL_DEFINE_RE = re.compile(r'^define (?!(?:private|internal|available_externally|linkonce|weak|common|appending|'
                          r'extern_weak|linkonce_odr|weak_odr|external) )(.*?@)([\w$.]+)\(', re.M)


def internalize(ll, own):
    """A unit's LLVM IR (arcilator's) with every function it defines but its
    own (`own`: fscpu_u<k>_, what the engine calls) internal: a DPI call's
    wrapper (<symbol>_wrapper, its symbol the one declaration of the C
    function the models' units share) is the unit's alone, else two units
    that call one DPI function define its wrapper twice and do not link."""
    return LL_DEFINE_RE.sub(lambda m: m.group(0) if m.group(2).startswith(own)
                            else f'define internal {m.group(1)}{m.group(2)}(', ll)


def internal_runtime_record(ll):
    """A unit's LLVM IR (arcilator's) with its runtime model record
    (@arcRuntimeModel_<model>: the model's name and eval function, for
    arcilator's runtime library, which the engine does not link) internal, so
    that opt drops it: the object then holds the unit's index in its symbols'
    names only, and an object the class cache renames to another unit is the
    one compiled for it."""
    return re.sub(r'^(@arcRuntimeModel_[\w$.]+ = )(global|constant)\b', r'\1internal \2', ll, flags=re.M)


def report_cache(cache, order, how):
    """The class cache's lines of the output: its hits and misses, the classes
    and batched and activity objects it gave, the results it did not keep; in
    verify mode the entries checked (a mismatch is an error)."""
    removed = cache.evict()
    print(f'foldsim-cpu: class cache: {cache.hits} hits, {cache.misses} misses, '
          f'{cache.saved:.1f} s of compilation reused' + (f', {removed} entries evicted' if removed else '')
          + f' ({cache.root})', flush=True)
    taken = [n for n in order if how.get(n) == 'cached']
    canon = [n for n in order if how.get(n) == 'cached (prepared IR)']
    batches = [n for n in order if how.get(n + '#batch') or how.get(n + '#batch_mt')]
    acts = [n for n in order if how.get(n + '#act')]
    if taken or canon or batches or acts:
        print('foldsim-cpu: class cache: taken: ' + (', '.join(taken) or '-')
              + (f' (by the prepared IR: {", ".join(canon)})' if canon else '')
              + (f'; batched: {", ".join(batches)}' if batches else '')
              + (f'; activity: {", ".join(acts)}' if acts else ''), flush=True)
    if cache.unkept:
        print(f'foldsim-cpu: class cache: {cache.unkept} results not kept (an outcome the machine\'s load decided)',
              flush=True)
    for m in cache.mismatches:
        sys.stderr.write(f'foldsim-cpu: class cache: warning: entry {m}\n')
    if cache.verify:
        print(f'foldsim-cpu: class cache: verified {cache.verified} entries against this build, '
              f'{len(cache.mismatches)} mismatches', flush=True)
        if cache.mismatches:
            sys.exit('foldsim-cpu: class cache: an entry differs from the fresh compilation of its key')


def batch_setup(a, order, uid, counts):
    """The classes to batch and the backend that builds them: (classes,
    module), the module None when there is none to build. A class is selected
    by --batch or --batch-min; an earlier run's batches are removed (the
    simulator links units/*/*.o)."""
    sel = {n for n in order[:-1] if n in a.batch or (a.batch_min and counts[n] >= a.batch_min)}
    for n in a.batch:
        if n not in order:
            sys.exit(f'foldsim-cpu: --batch {n}: no such class')
        if n == order[-1]:
            sys.exit(f'foldsim-cpu: --batch {n}: the top is not batched')
    for n in order:
        for f in ('batch.json', 'batch.o', 'batch_mt.o', 'batch.nocache'):
            path = os.path.join(a.out, 'units', str(uid[n]), f)
            if os.path.exists(path):
                os.remove(path)
        shutil.rmtree(os.path.join(a.out, 'units', str(uid[n]), 'mt'), ignore_errors=True)
        shutil.rmtree(os.path.join(a.out, 'units', str(uid[n]), 'l1'), ignore_errors=True)
    if not sel:
        return set(), None
    sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
    try:
        return sel, importlib.import_module(a.batch_backend)
    except ImportError as e:
        if a.batch:
            sys.exit(f'foldsim-cpu: --batch: no backend {a.batch_backend} ({e})')
        return set(), None


def build_batch(a, backend, n, uid, counts, tool, lanes_max=None, mt=False):
    """Class n through the backend's build(), which compiles it into
    units/<k>/batch.json and batch.o (the contract: docs/cpu_backend.md):
    its batch.json, or None if the backend declined it (the class stays per
    instance). lanes_max: the most instances a block (granule) may hold
    (block_lanes), passed to a backend whose build() takes it. mt: the form
    for several threads (--batch-span-1t), built in units/<k>/mt and linked
    as units/<k>/batch_mt.o, its symbols fscpu_b<k>t_*."""
    d = os.path.join(a.out, 'units', str(uid[n]))
    if mt:
        u = d
        d = os.path.join(u, 'mt')
        os.makedirs(d, exist_ok=True)
        k = uid[n]
        # When caps_mt == 1, reuse the 1-lane object already compiled and checked
        # during the 1-thread build (units/<k>/batch.o if granule==1, or
        # units/<k>/l1/batch.o) by renaming symbols via objcopy.
        if lanes_max == 1 and not os.environ.get('FOLDSIM_CPU_BATCH_LANES') \
                and not os.path.exists(os.path.join(u, 'batch.nocache')):
            src_dir = None
            bj_path = os.path.join(u, 'batch.json')
            if os.path.exists(bj_path) and os.path.exists(os.path.join(u, 'batch.o')):
                if json.load(open(bj_path)).get('granule') == 1:
                    src_dir = u
            l1_dir = os.path.join(u, 'l1')
            if src_dir is None and os.path.exists(os.path.join(l1_dir, 'batch.json')) \
                    and os.path.exists(os.path.join(l1_dir, 'batch.o')):
                src_dir = l1_dir
            if src_dir is not None:
                tool_ = shutil.which('llvm-objcopy') or shutil.which('objcopy') or 'objcopy'
                ren = [f'--redefine-sym=fscpu_b{k}_{f}=fscpu_b{k}t_{f}' for f in ('bytes', 'init', 'tick', 'comb', 'port')]
                r = subprocess.run([tool_] + ren + [os.path.join(src_dir, 'batch.o'), os.path.join(u, 'batch_mt.o')],
                                   capture_output=True, text=True)
                if r.returncode:
                    sys.exit(f'foldsim-cpu: {n}: renaming the several-thread form\'s symbols: {r.stderr.strip()}')
                shutil.copyfile(os.path.join(src_dir, 'batch.json'), os.path.join(d, 'batch.json'))
                if os.path.exists(os.path.join(src_dir, 'batch.log')):
                    shutil.copyfile(os.path.join(src_dir, 'batch.log'), os.path.join(d, 'batch.log'))
                return json.load(open(os.path.join(d, 'batch.json')))
            if os.path.exists(os.path.join(l1_dir, 'batch.log')):
                shutil.copyfile(os.path.join(l1_dir, 'batch.log'), os.path.join(d, 'batch.log'))
                return None
        for f in ('pre.mlir', 'state.json', 'm.o'):
            shutil.copy(os.path.join(u, f), d)
    extra = {}
    if lanes_max and 'lanes_max' in inspect.signature(backend.build).parameters:
        extra['lanes_max'] = lanes_max
    ok = backend.build(name=n, unit=uid[n], instances=counts[n], unit_dir=d,
                       pre_mlir=os.path.join(d, 'pre.mlir'), state_json=os.path.join(d, 'state.json'),
                       tool=tool, opt=a.opt, march=a.march, **extra)
    if not ok:
        return None
    for f in ('batch.json', 'batch.o'):
        if not os.path.exists(os.path.join(d, f)):
            sys.exit(f'foldsim-cpu: {a.batch_backend} built {n} without {f}')
    if mt:
        k = uid[n]
        tool_ = shutil.which('llvm-objcopy') or shutil.which('objcopy') or 'objcopy'
        ren = [f'--redefine-sym=fscpu_b{k}_{f}=fscpu_b{k}t_{f}' for f in ('bytes', 'init', 'tick', 'comb', 'port')]
        r = subprocess.run([tool_] + ren + [os.path.join(d, 'batch.o'), os.path.join(u, 'batch_mt.o')],
                           capture_output=True, text=True)
        if r.returncode:
            sys.exit(f'foldsim-cpu: {n}: renaming the several-thread form\'s symbols: {r.stderr.strip()}')
    return json.load(open(os.path.join(d, 'batch.json')))


def block_lanes(units, weight, span):
    """Per class of several instances, the most lanes (a power of two) a
    vector block of its instances may have: every block's instances (blocks
    of consecutive instances in unit order, the engine's) within one subtree
    of at most `span` of the design's weight (`weight`: per unit, its own).

    A block is ticked by one thread, so the instances it holds stay together
    whatever the placement; the tree placement (FOLDSIM_CPU_PARTITION) keeps
    subtrees on threads, splitting those heavier than a thread's share. A
    block across such subtrees (Vortex, 4 cores: a class with one instance
    per core, 4 lanes) ties them to one thread: the tree then loads that
    thread with every core's instances of the class and copies their links
    across threads. With span 1/T no block spans the subtrees a placement on
    T threads separates; a class with one instance per such subtree is then
    scalar code (one lane, granule 1)."""
    pre = [0]
    for w in weight:
        pre.append(pre[-1] + w)
    total = pre[-1] or 1
    members = {}
    for i, u in enumerate(units):
        members.setdefault(u['module'], []).append(i)

    def lca_weight(lo, hi):   # units are numbered depth first: a subtree is a range
        v = lo
        while units[v]['end'] <= hi:
            v = units[v]['parent']
        return pre[units[v]['end']] - pre[v]
    out = {}
    for n, ms in members.items():
        if len(ms) < 2:
            continue
        lanes = 1
        while lanes < len(ms) and all(lca_weight(ms[b], ms[min(b + 2 * lanes, len(ms)) - 1]) <= span * total
                                      for b in range(0, len(ms), 2 * lanes)):
            lanes *= 2
        out[n] = lanes
    return out


def forward_wires(units, layout, lk, info):
    """Links through wires resolved: a link from an output that is an input as
    it is (a wire through the module, typically a glue module's) takes its
    value from that input's own source instead, transitively; a link into an
    input that only such wires use is dropped (nothing reads it any more). The
    top's ports stay as they are: the environment reads and writes them.

    Returns the links and the set of links (indices) whose source is now one of
    the top's inputs: the environment writes those, so they are copied at the
    start of the combinational phase."""
    src_of = {(du, dp): (su, sp) for (su, so, du, do, nb, sp, dp, *_) in lk}

    def resolve(u, p):
        seen = 0
        while True:
            i = info[units[u]['module']]['ident'].get(p)
            if i is None:
                return u, p
            if (u, i) not in src_of:
                return u, i     # an input no link drives: the top's
            u, p = src_of[(u, i)]
            seen += 1
            if seen > len(units) * 4:
                sys.exit('foldsim-cpu: a loop of wires')

    def bits_of(u, lo, n, p, depth=0):
        """Where bits lo .. lo+n-1 of unit u's output p come from, through the
        outputs that only rearrange their inputs' bits (rewire_pieces): pieces
        ('src', unit, output, first bit, bits) and ('const', value, bits), from
        the least significant; None where the bits cannot be followed (an
        input no link drives, a loop). A batched class computes its outputs
        as its module does: the same rearrangements."""
        if depth > 4 * len(units):
            return None
        ps = info[units[u]['module']]['rewire'].get(p)
        if ps is None:
            return [('src', u, p, lo, n)]
        out, at = [], 0
        for q in ps:
            w = q[3] if q[0] == 'in' else q[2]
            a, b = max(lo, at), min(lo + n, at + w)
            if a < b:
                if q[0] == 'const':
                    out.append(('const', (q[1] >> (a - at)) & ((1 << (b - a)) - 1), b - a))
                else:
                    if (u, q[1]) not in src_of:
                        if u != 0:
                            return None
                        out.append(('src', 0, q[1], q[2] + a - at, b - a))   # the top's input: the environment's
                        at += w
                        continue
                    su, sp = src_of[(u, q[1])]
                    sub = bits_of(su, q[2] + a - at, b - a, sp, depth + 1)
                    if sub is None:
                        return None
                    out += sub
            at += w
        return out

    out, consts = set(), set()
    rewire = os.environ.get('FOLDSIM_CPU_REWIRE', '1') != '0'
    for (su, so, du, do, nb, sp, dp, *_) in lk:
        if du != 0 and dp in info[units[du]['module']]['wire_only']:
            continue
        ps = bits_of(su, 0, nb, sp) if rewire else None
        if ps is not None and not (len(ps) == 1 and ps[0][0] == 'src' and ps[0][1] == su and ps[0][2] == sp):
            ok = all(q[0] == 'const' or q[2] in layout[units[q[1]]['module']]['ports'] for q in ps)
            whole = len(ps) == 1 and ps[0][0] == 'src' and ps[0][3] == 0 and \
                layout[units[ps[0][1]]['module']]['ports'][ps[0][2]][1] == nb if ok else False
            if whole:   # a wire through: the source's whole port
                ru, rp = ps[0][1], ps[0][2]
                out.add((ru, layout[units[ru]['module']]['ports'][rp][0], du, do, nb, rp, dp, 0, 0, False))
                continue
            if ok:      # bit segments into the destination's port, its constant bits set once
                at = 0
                for q in ps:
                    if q[0] == 'const':
                        consts.add((du, do, at, q[2], q[1]))
                        at += q[2]
                        continue
                    _, ru, rp, lo, n = q
                    out.add((ru, layout[units[ru]['module']]['ports'][rp][0], du, do, n, rp, dp, lo, at, True))
                    at += n
                continue
        ru, rp = resolve(su, sp)
        ro = layout[units[ru]['module']]['ports'][rp][0]
        out.add((ru, ro, du, do, nb, rp, dp, 0, 0, False))
    out = sorted(out)
    top_in = {k for k, (su, so, du, do, nb, sp, dp, *_) in enumerate(out)
              if su == 0 and layout[units[0]['module']]['ports'][sp][2] == 'input'}
    return out, top_in, sorted(consts)


def drop_dead(units, layout, lk, consts, info, env_outs=()):
    """What is left without a use once the links are forwarded: a link into an
    input that only outputs rearranging its bits use, none of them read any
    more (rewire_pieces); an instance with no state, no side effect and no
    output any link reads (a lift's wrapper, whose outputs only rearranged its
    inputs' bits, once those bits are copied from where they come from): it is
    not evaluated, and the links into it are dropped. The environment reads
    the top's outputs env_outs. Returns the links, the top-input links, the
    constant bits and the dead instances."""
    dead = set()
    while True:
        read = {(x[0], x[5]) for x in lk} | {(0, p) for p in env_outs}
        n0 = len(lk)
        lk = [x for x in lk if x[6] not in info[units[x[2]]['module']]['rewire_only']
              or any((x[2], o) in read for o in info[units[x[2]]['module']]['rewire_only'][x[6]])]
        users = {x[0] for x in lk}
        new = {u for u in range(1, len(units)) if u not in dead and u not in users
               and layout[units[u]['module']].get('stateless') and layout[units[u]['module']].get('pure')}
        if not new and len(lk) == n0:
            break
        dead |= new
        lk = [x for x in lk if x[2] not in dead]
    consts = [c for c in consts if c[0] not in dead]
    top_in = {k for k, x in enumerate(lk) if x[0] == 0 and layout[units[0]['module']]['ports'][x[5]][2] == 'input'}
    return lk, top_in, consts, dead


def merge_links(units, layout, lk, sched):
    """Links from one instance into consecutive inputs of another, final at the
    same point and laid out alike in both states, merged into one copy.

    arcilator allocates a state's slots in order, without filling holes, the
    inputs first in port order: the bytes between two consecutive input slots
    are padding, which a merged copy may overwrite. (Batched instances' ports
    are words behind pointers: not merged.)"""
    inputs = {}   # module -> its input slots' offsets in order
    for n, L in layout.items():
        if 'batch' not in L:
            inputs[n] = sorted(off for (off, bits, ty) in L['ports'].values() if ty == 'input')
    succ = {n: {a: b for a, b in zip(offs, offs[1:])} for n, offs in inputs.items()}
    order = sorted(range(len(lk)), key=lambda k: (lk[k][0], lk[k][2], sched['link_level'][k],
                                                 sched['link_item'][k], lk[k][3]))
    groups = []
    for k in order:
        su, so, du, do, bits, sp, dp, sb, db, seg = lk[k]
        if groups and not seg and not lk[groups[-1][0]][9]:
            g = groups[-1]
            f = lk[g[0]]
            last = lk[g[-1]]
            mod = units[du]['module']
            if (f[0] == su and f[2] == du and 'batch' not in layout[units[su]['module']]
                    and 'batch' not in layout[mod]
                    and sched['link_level'][g[0]] == sched['link_level'][k]
                    and sched['link_item'][g[0]] == sched['link_item'][k]
                    and succ[mod].get(last[3]) == do and so - f[1] == do - f[3]):
                g.append(k)
                continue
        groups.append([k])
    out, cmp_link, link_level, link_item = [], [], [], []
    for g in groups:
        f, last = lk[g[0]], lk[g[-1]]
        nbytes = last[3] + (last[4] + 7) // 8 - f[3]
        bits = f[4] if len(g) == 1 else 8 * nbytes
        out.append((f[0], f[1], f[2], f[3], bits, f[5], f[6], f[7], f[8], f[9]))
        m = 0
        for k in g:
            m |= sched['cmp_link'][k]
        cmp_link.append(m)
        link_level.append(sched['link_level'][g[0]])
        link_item.append(sched['link_item'][g[0]])
    return out, dict(sched, cmp_link=cmp_link, link_level=link_level, link_item=link_item)


def schedule(units, lk, bits, top_in=()):
    """The cycle's static schedule, over runs of output bits (comb_deps'
    'bits': per module and output, (first bit, bits, atoms)).

    A run of an output's bits is Moore (level 0) if no combinational path
    reaches it from an input: its value after the clock edge is final.
    Otherwise its level is one more than the highest level among the runs of
    output bits that the links into the input pieces it depends on carry
    (all of a link's runs, unless it is split: those into those pieces; an
    input no link drives, or a link from the top's inputs -- which the
    environment writes -- is level 0). So a port whose bits take paths of
    their own (a request packing a handshake bit that only the destination's
    registers read) is no loop where no bit depends on itself. A unit is
    evaluated combinationally at every level of a run that some link or the
    environment reads; the levels run in order. A link is copied once per
    cycle, when its value is final: after the edge from a Moore run, after
    its source's item (evaluated or, not dirty, skipped) at its run's level
    from a Mealy one. A link is copied whole, when its last bits are final,
    unless a cycle of the runs runs through it that its bits do not close:
    then it is split into bit segments, one per level, where a read run of
    its destination depends on bits final before the link's last. A cycle
    that bits close is a combinational loop.

    Returns the links (split so) and {'levels': the number of levels,
    'items': [(unit, level)] -- the combinational evaluations in level
    order --, 'cmp_link': [int: the destination's item bits a change sets,
    0: not compared], 'item_bit': [int], 'link_level': [int], 'link_item':
    [int]}: per link, whether it drives input bits that some read Mealy run
    of its destination depends on (a change makes the destination dirty);
    the level its value is final at (0: after the edge, a Moore run; -1: from
    the top's inputs, which the environment writes, final at the start of
    the combinational phase); and the item that makes it final (-1 for
    levels 0 and -1)."""
    def runs(u, p):
        r = bits[units[u]['module']].get(p)
        if r is None:
            raise ValueError(f'{units[u]["module"]} has no output {p}')
        return r

    def over(u, p, lo, hi):
        """The runs of u's output p over its bits lo .. hi-1, as (run, first
        bit, end) clipped to them."""
        out = []
        for s, (a, w, _) in enumerate(runs(u, p)):
            if w is None:
                out.append((s, lo, hi))
            elif a < hi and lo < a + w:
                out.append((s, max(a, lo), min(a + w, hi)))
        return out

    def name(u, p, s):
        r = runs(u, p)
        a, w, _ = r[s]
        at = f'[{a + w - 1}:{a}]' if len(r) > 1 and w is not None else ''
        return f'{units[u]["path"] or "<top>"}.{p}{at}'

    src_of = {}   # (unit, input) -> its sources: (unit, output, link, source bit, destination bit, bits)
    for k, (su, so, du, do, nb, sp, dp, sb, db, *_) in enumerate(lk):
        src_of.setdefault((du, dp), []).append((su, sp, k, sb, db, nb))

    class Loop(Exception):
        """A cycle through run `key`; `links`: the links it goes through."""
        def __init__(self, key, links):
            super().__init__()
            self.key, self.links = key, links

    # A link is copied whole, once all its bits are final, unless a cycle
    # runs through it that its bits do not close (bits final late, not the
    # ones the run depends on): those are copied piece by piece (`split`),
    # and the levels computed again, until no cycle is left or one closes
    # through bits only (a combinational loop).
    split = set()
    while True:
        level, path, depth = {}, [], {}

        def lev(u, p, s):
            key = (u, p, s)
            if key in level:
                if level[key] is None:
                    raise Loop(key, [k for (_, k) in path[depth[key]:]])
                return level[key]
            atoms = runs(u, p)[s][2]
            if not atoms:
                level[key] = 0
                return 0
            level[key] = None
            depth[key] = len(path)
            path.append([key, None])
            v = 1
            for (i, ilo, iw) in atoms:
                for (su, sp, k, sb, db, nb) in src_of.get((u, i), ()):
                    if k in top_in:
                        continue
                    a, b = (db, db + nb) if iw is None else (max(ilo, db), min(ilo + iw, db + nb))
                    if a >= b:
                        continue
                    if k not in split:
                        a, b = db, db + nb
                    path[-1][1] = k
                    for (s2, _, _) in over(su, sp, sb + a - db, sb + b - db):
                        v = max(v, 1 + lev(su, sp, s2))
            path.pop()
            del depth[key]
            level[key] = v
            return v

        try:
            read = set()
            for k, (su, so, du, do, nb, sp, dp, sb, db, seg) in enumerate(lk):
                if k not in top_in:
                    for (s, _, _) in over(su, sp, sb, sb + nb):
                        read.add((su, sp, s))
            for p in bits[units[0]['module']]:
                for s in range(len(runs(0, p))):
                    read.add((0, p, s))
            for (u, p, s) in sorted(read, key=lambda r: (r[0], r[1], r[2])):
                lev(u, p, s)
            break
        except Loop as e:
            new = [k for k in e.links if k not in split]
            if not new:
                sys.exit(f'foldsim-cpu: a combinational loop through {name(*e.key)}')
            split.update(new)
        except ValueError as e:
            sys.exit(f'foldsim-cpu: {e}')
    # A split link: a bit segment per piece of bits final at the same level,
    # unless every read run of its destination over its bits has a higher
    # level than its last piece anyway (then one copy when that is final).
    dst_runs = {}   # (unit, input) -> [(first bit, bits, level)] of the read runs over it
    for (u, p, s) in read:
        for (i, ilo, iw) in runs(u, p)[s][2]:
            dst_runs.setdefault((u, i), []).append((ilo, iw, level[(u, p, s)]))
    out, link_level = [], []
    for k, x in enumerate(lk):
        su, so, du, do, nb, sp, dp, sb, db, seg = x
        if k in top_in:
            out.append(x)
            link_level.append(-1)
            continue
        pieces = []   # [first bit in the link, bits, level]
        for (s, a, b) in over(su, sp, sb, sb + nb):
            L = level[(su, sp, s)]
            if pieces and pieces[-1][2] == L:
                pieces[-1][1] += b - a
            else:
                pieces.append([a - sb, b - a, L])
        last = max((L for (_, _, L) in pieces), default=0)
        if k not in split or len(pieces) <= 1 or \
                all(L > last for (ilo, iw, L) in dst_runs.get((du, dp), ())
                    if iw is None or (ilo < db + nb and db < ilo + iw)):
            out.append(x)
            link_level.append(last)
            continue
        for (off, n, L) in pieces:
            out.append((su, so, du, do, n, sp, dp, sb + off, db + off, True))
            link_level.append(L)
    lk = out
    unit_levels = {}
    # per item, its bit among its unit's items (8 at most: the 8th and later
    # share one), and the input pieces its read runs depend on; per link, the
    # bits of the items of its destination whose runs depend on the bits it
    # copies (0: copied without comparing). An item evaluates only if an
    # input of its own changed since its unit's last evaluation.
    item_ins = {}
    for (u, p, s) in read:
        v = level[(u, p, s)]
        if v:
            unit_levels.setdefault(u, set()).add(v)
            for (i, ilo, iw) in runs(u, p)[s][2]:
                item_ins.setdefault((u, v), {}).setdefault(i, []).append((ilo, iw))
    nlev = max((max(v) for v in unit_levels.values()), default=0)
    items = sorted(((L, u) for u, ls in unit_levels.items() for L in ls))
    item_of = {(u, L): i for i, (L, u) in enumerate(items)}
    item_bit = {}
    for u, ls in unit_levels.items():
        for j, L in enumerate(sorted(ls)):
            item_bit[(u, L)] = 1 << min(j, 7)
    unit_items = {}
    for (u, L), b in item_bit.items():
        unit_items.setdefault(u, []).append((b, item_ins.get((u, L), {})))
    cmp_link = []
    for (su, so, du, do, nb, sp, dp, sb, db, *_) in lk:
        m = 0
        for b, ins in unit_items.get(du, ()):
            if any(iw is None or (ilo < db + nb and db < ilo + iw) for (ilo, iw) in ins.get(dp, ())):
                m |= b
        cmp_link.append(m)
    # per link: the item (unit, level) that makes it final
    link_item = [item_of[(su, lv)] if lv > 0 else -1
                 for lv, (su, so, du, do, nb, sp, dp, *_) in zip(link_level, lk)]
    return lk, {'levels': nlev, 'items': [(u, L) for (L, u) in items], 'cmp_link': cmp_link,
                'item_bit': [item_bit[(u, L)] for (L, u) in items],
                'link_level': link_level, 'link_item': link_item}


ENGINE_CPP = r'''
// A link resolved to its bytes: a copy of n bytes from s to d, or, if n is 0,
// a 64-bit word d (a batched instance's port) set to the 8 bytes at s masked;
// if the destination's dirty flag is set on a change, dirty points to it, and
// touch to its touched flag if the destination may skip its edge. A link into
// or out of a batched instance is one copy if the instance's words of the
// port are consecutive, else one of these per 64-bit word.
struct rlink_t {
  uint8_t* d;
  const uint8_t* s;
  uint8_t* dirty;
  uint8_t* touch;
  uint32_t n;
  uint64_t mask;
  uint32_t room;  // the bytes from d a copy may write (padding past n: run-time merging)
  uint8_t dmask;  // the destination's items a change makes dirty (their bits)
};

// The bytes copied; true if they changed.
// Inline, in words: a link is most often a few bytes (a libc call per link
// costs more than the copy). n of 3, 5-7 and 9 or more: two overlapping
// words for the last bytes.
template <typename T> inline uint64_t diff_t(const uint8_t* d, const uint8_t* s) {
  T x, y;
  memcpy(&x, s, sizeof(T));
  memcpy(&y, d, sizeof(T));
  return uint64_t(x ^ y);
}

template <typename T> inline void copy_t(uint8_t* d, const uint8_t* s) {
  T x;
  memcpy(&x, s, sizeof(T));
  memcpy(d, &x, sizeof(T));
}

inline void copy_bytes(uint8_t* d, const uint8_t* s, uint32_t n) {
  switch (n) {
  case 0: return;
  case 1: *d = *s; return;
  case 2: copy_t<uint16_t>(d, s); return;
  case 3: copy_t<uint16_t>(d, s); d[2] = s[2]; return;
  case 4: copy_t<uint32_t>(d, s); return;
  case 5: case 6: case 7: { uint32_t a, b; memcpy(&a, s, 4); memcpy(&b, s + n - 4, 4); memcpy(d, &a, 4); memcpy(d + n - 4, &b, 4); return; }
  case 8: copy_t<uint64_t>(d, s); return;
  default:
    if (n > 256) { memcpy(d, s, n); return; }
    uint64_t last;
    memcpy(&last, s + n - 8, 8);
    for (uint32_t i = 0; i + 8 < n; i += 8) copy_t<uint64_t>(d + i, s + i);
    memcpy(d + n - 8, &last, 8);
    return;
  }
}

inline bool copy_changed(uint8_t* d, const uint8_t* s, uint32_t n) {
  uint64_t x;
  switch (n) {
  case 1: x = diff_t<uint8_t>(d, s); break;
  case 2: x = diff_t<uint16_t>(d, s); break;
  case 3: x = diff_t<uint16_t>(d, s) | uint64_t(d[2] ^ s[2]); break;
  case 4: x = diff_t<uint32_t>(d, s); break;
  case 5: case 6: case 7: x = diff_t<uint32_t>(d, s) | diff_t<uint32_t>(d + n - 4, s + n - 4); break;
  case 8: x = diff_t<uint64_t>(d, s); break;
  default:
    if (n > 256) {
      if (memcmp(d, s, n) == 0) return false;
      memcpy(d, s, n);
      return true;
    }
    x = diff_t<uint64_t>(d + n - 8, s + n - 8);
    for (uint32_t i = 0; i + 8 < n; i += 8) x |= diff_t<uint64_t>(d + i, s + i);
  }
  if (!x) return false;
  copy_bytes(d, s, n);
  return true;
}

inline bool copy_link_changed(const rlink_t& k) {
  if (k.n != 0) return copy_changed(k.d, k.s, k.n);
  uint64_t x, y;
  memcpy(&x, k.s, 8);
  x &= k.mask;
  memcpy(&y, k.d, 8);
  if (x == y) return false;
  memcpy(k.d, &x, 8);
  return true;
}

inline void copy_link(const rlink_t& k) {
  if (k.dirty || k.touch) {
    if (copy_link_changed(k)) {
      if (k.dirty) *k.dirty |= k.dmask;
      if (k.touch) *k.touch = 1;
    }
    return;
  }
  if (k.n == 0) { uint64_t x; memcpy(&x, k.s, 8); x &= k.mask; memcpy(k.d, &x, 8); return; }
  copy_bytes(k.d, k.s, k.n);
}

// A bit segment: n bits from bit sb of s into bit db of d (a port whose bits
// come from several sources: an output that only rearranged its inputs' bits
// is copied from where those bits come from, instead of evaluated). In steps
// of at most 56 bits: a word loaded from each side (a state is followed by
// other state or the arena's slack), only the bytes the bits occupy stored
// (the bytes around may be another thread's: a batched class's other
// instances).
struct slink_t {
  uint8_t* d;
  const uint8_t* s;
  uint8_t* dirty;
  uint8_t* touch;
  uint32_t sb, db, n;
  uint8_t dmask;
};

inline void store_n(uint8_t* d, uint64_t z, uint32_t n) {
  switch (n) {
  case 1: *d = uint8_t(z); return;
  case 2: { const uint16_t a = uint16_t(z); memcpy(d, &a, 2); return; }
  case 3: { const uint16_t a = uint16_t(z); memcpy(d, &a, 2); d[2] = uint8_t(z >> 16); return; }
  case 4: { const uint32_t a = uint32_t(z); memcpy(d, &a, 4); return; }
  case 5: { const uint32_t a = uint32_t(z); memcpy(d, &a, 4); d[4] = uint8_t(z >> 32); return; }
  case 6: { const uint32_t a = uint32_t(z); const uint16_t b = uint16_t(z >> 32); memcpy(d, &a, 4); memcpy(d + 4, &b, 2); return; }
  case 7: { const uint32_t a = uint32_t(z); const uint16_t b = uint16_t(z >> 32); memcpy(d, &a, 4); memcpy(d + 4, &b, 2); d[6] = uint8_t(z >> 48); return; }
  default: memcpy(d, &z, 8); return;
  }
}

inline bool copy_bits(uint8_t* d, const uint8_t* s, uint32_t sb, uint32_t db, uint32_t n) {
  bool changed = false;
  while (n) {
    const uint32_t c = n < 56 ? n : 56;
    uint64_t x, y;
    memcpy(&x, s + (sb >> 3), 8);
    memcpy(&y, d + (db >> 3), 8);
    const uint64_t m = ((1ull << c) - 1) << (db & 7);
    const uint64_t z = (y & ~m) | (((x >> (sb & 7)) << (db & 7)) & m);
    if (z != y) {
      store_n(d + (db >> 3), z, ((db & 7) + c + 7) >> 3);
      changed = true;
    }
    sb += c;
    db += c;
    n -= c;
  }
  return changed;
}

inline void copy_slink(const slink_t& k) {
  if (copy_bits(k.d, k.s, k.sb, k.db, k.n)) {
    if (k.dirty) *k.dirty |= k.dmask;
    if (k.touch) *k.touch = 1;
  }
}

// A 1-byte link (most are: a valid or a ready bit), in a run of its own:
// plain, or compared (f: the destination's dirty flags, then its touched
// flag, as one 16-bit word; fm: the dirty bits, and 0x100 to touch).
struct blink_t {
  uint8_t* d;
  const uint8_t* s;
};
struct clink_t {
  uint8_t* d;
  const uint8_t* s;
  uint8_t* f;
  uint16_t fm;
};

inline void cpu_relax() {
#if defined(__x86_64__) || defined(__i386__)
  __builtin_ia32_pause();
#endif
}

struct alignas(64) stamp_t {
  std::atomic<uint64_t> v{0};
};

// Waits until s reaches c, or stop does: false if stopped. Spins, then yields,
// then sleeps: a target the environment does not run leaves its threads idle.
inline bool wait_for(const stamp_t& s, uint64_t c, const stamp_t* stop = nullptr) {
  for (uint32_t i = 0;; ++i) {
    if (s.v.load(std::memory_order_acquire) >= c) return true;
    if (stop && stop->v.load(std::memory_order_relaxed)) return false;
    if (i < 4096) cpu_relax();
    else if (i < 65536) std::this_thread::yield();
    else std::this_thread::sleep_for(std::chrono::microseconds(50));
  }
}

inline uint64_t now_ns() {
  return uint64_t(std::chrono::duration_cast<std::chrono::nanoseconds>(
      std::chrono::steady_clock::now().time_since_epoch()).count());
}

// A run-time knob X: FSIM_X (the fsim engine's name), else FOLDSIM_CPU_X.
const char* knob(const char* name) {
  for (const char* prefix : {"FSIM_", "FOLDSIM_CPU_"}) {
    const std::string var = std::string(prefix) + name;
    const char* s = getenv(var.c_str());
    if (s && *s) return s;
  }
  return nullptr;
}

uint64_t knob_u64(const char* name, uint64_t dflt) {
  const char* s = knob(name);
  return s ? strtoull(s, nullptr, 0) : dflt;
}
} // namespace

// One target cycle is a rising edge (edge()) and a combinational phase
// (settle()). The clock input of every instance stays high; the edge sets an
// instance's previous clock low, so that one evaluation is one rising edge:
// its registers take their next state from its inputs, then its outputs are
// recomputed. An evaluation without the edge only recomputes the outputs. A
// batched class has the same two entry points, tick and comb, over a range of
// its instances.
//
// A link is copied once per cycle, when its value is final: from a Moore
// output (no combinational path from an input) after the edge; from the top's
// inputs at the start of the combinational phase (the environment wrote
// them); from a Mealy output after its source's combinational item at that
// output's level. The items run in level order (foldsim_cpu.py's schedule);
// an item evaluates its instance only if an input that its read Mealy outputs
// depend on changed since its last evaluation (dirty). The top is always
// dirty.
//
// An instance whose evaluation has no effect outside its state (no DPI call
// or other side effect) may skip its edge: if its last edge changed none of
// its state bytes and none of its inputs changed since, the edge would change
// nothing again (FOLDSIM_CPU_SKIP=0: never skip). Finding out costs a copy of
// the state before the edge and a compare after it; whether that pays is
// decided per instance from the sampled cycles, at cycles 1024, 2048, ...,
// 65536 and every 65536 cycles after. An instance with a state over
// FOLDSIM_CPU_SKIP_MAX_BYTES (default 1 MiB: a large memory) never skips.
//
// Threads (FOLDSIM_CPU_THREADS): the instances are partitioned over them, by
// their measured cost (FOLDSIM_CPU_CALIBRATE: the cycles at which the
// partition is recomputed), in one of two placements: cost (largest first to
// the least loaded thread) or tree (whole subtrees on a thread, so that the
// links inside one are not copied across threads). Which runs faster depends
// on the design, its batched classes and the thread count, so by default
// (FOLDSIM_CPU_PARTITION=auto; cost or tree forces one) each recalibration
// computes both and, if they differ, runs them on four alternating windows of
// cycles (A B B A: a steady drift of the workload cancels) and keeps the one
// with the least wall time per cycle (one far slower decides after two
// windows, and for the rest of the run). A thread ticks its own instances, and copies every
// link into them, once its source has produced it: a per-thread stamp after
// the edge, a per-item stamp after a combinational item. The only cycle-wide
// synchronization is the edge: no instance ticks before every thread has
// copied its inputs. The environment runs on the calling thread (thread 0),
// which owns the top, and is not pinned (FOLDSIM_CPU_PIN pins the workers).
// The results do not depend on the partition.
struct fscpu_engine::impl_t {
  // Per unit: an arcilator instance's state and model, or a batched one's
  // class state, comb function and index.
  struct unit_rt {
    uint8_t* st;
    void (*eval)(void*);
    void (*comb)(void*, uint32_t, uint32_t);
    void (*ceval)(void*);  // an arcilator instance's evaluation in the combinational phase
    void (*eedge)(void*);  // its edge without its Mealy outputs (lazy), or null
    uint32_t inst;
    int32_t prev;
    uint8_t* shadow;  // if it may skip its edge: its state before its last edge (its snapshot's bytes)
    uint32_t bytes;   // its state's bytes (a batched instance: if it may skip its edge)
    // Its snapshot: the state outside its memories, segments (offset, length) of nseg pairs, with mw the
    // offset of the flag that says an edge wrote a memory (foldsim-mem-write-flag); seg null: the whole
    // state. snap: the snapshot's bytes.
    const uint32_t* seg = nullptr;
    uint32_t nseg = 0;
    int32_t mw = -1;
    uint32_t snap = 0;
  };
  struct pull_t {
    rlink_t k;
    int32_t wait;  // the item (or, after the edge, the thread) that makes it final; -1: this thread's own
    const uint8_t* gate = nullptr;  // after the edge: its source's quiet flag (set: the copy is not needed)
  };
  // Copies final at the same point (same wait), with the same flags, whose
  // sources and destinations are equally far apart, merged into one copy when
  // the bytes between are the first copy's room (padding the destination may
  // take): links between batched ports, which foldsim_cpu.py cannot merge as
  // their addresses are the backend's.
  static void merge(std::vector<pull_t>& v) {
    auto key = [](const pull_t& x) { return std::make_tuple(x.wait, x.gate, x.k.dirty, x.k.dmask, x.k.touch, x.k.n == 0); };
    std::stable_sort(v.begin(), v.end(), [&](const pull_t& a, const pull_t& b) {
      return key(a) != key(b) ? key(a) < key(b) : a.k.d < b.k.d;
    });
    std::vector<pull_t> out;
    for (const auto& x : v) {
      if (!out.empty()) {
        auto& a = out.back().k;
        const auto& b = x.k;
        const ptrdiff_t dd = b.d - a.d, ds = b.s - a.s;
        if (key(out.back()) == key(x) && a.n != 0 && b.n != 0 && dd == ds && dd >= ptrdiff_t(a.n) &&
            dd <= ptrdiff_t(a.room)) {
          a.n = uint32_t(dd) + b.n;
          a.room = uint32_t(dd) + b.room;
          continue;
        }
      }
      out.push_back(x);
    }
    v.swap(out);
  }

  // Copies grouped by what they wait for: one wait per group, then its
  // copies (own links first, then by producer), in three runs: 1-byte plain,
  // 1-byte compared, the others (a run of one kind: no branch per link).
  // flags_adjacent: a unit's touched flag is the byte after its dirty flags
  // (else 1-byte compared links stay with the others).
  struct spull_t {
    slink_t k;
    int32_t wait;
    const uint8_t* gate = nullptr;
  };
  struct plist_t {
    struct seg_t {
      uint32_t ek, eb, ec, ex;  // ends in k, b, c, x
      int32_t wait;
      const uint8_t* gate;      // set (its source's last edge changed none of its state): its copies skipped
    };
    std::vector<rlink_t> k;
    std::vector<blink_t> b;
    std::vector<clink_t> c;
    std::vector<slink_t> x;  // bit segments
    std::vector<seg_t> seg;
    size_t size() const { return k.size() + b.size() + c.size() + x.size(); }
    void build(std::vector<pull_t>& v, std::vector<spull_t>& sv, bool flags_adjacent) {
      merge(v);
      // one group per wait, and within it per gate (ungated first)
      using key_t = std::pair<int32_t, uintptr_t>;
      auto kv = [](const pull_t& a) { return key_t(a.wait, uintptr_t(a.gate)); };
      auto ks = [](const spull_t& a) { return key_t(a.wait, uintptr_t(a.gate)); };
      std::stable_sort(v.begin(), v.end(), [&](const pull_t& a, const pull_t& b) { return kv(a) < kv(b); });
      std::stable_sort(sv.begin(), sv.end(), [&](const spull_t& a, const spull_t& b) { return ks(a) < ks(b); });
      k.clear(); b.clear(); c.clear(); x.clear(); seg.clear();
      size_t i = 0, j = 0;
      while (i < v.size() || j < sv.size()) {
        const key_t w = j == sv.size() || (i < v.size() && kv(v[i]) < ks(sv[j])) ? kv(v[i]) : ks(sv[j]);
        for (; i < v.size() && kv(v[i]) == w; ++i) {
          const rlink_t& l = v[i].k;
          const bool cmp = l.dirty || l.touch;
          if (l.n == 1 && !cmp) b.push_back({l.d, l.s});
          else if (l.n == 1 && flags_adjacent && (!l.dirty || !l.touch || l.touch == l.dirty + 1))
            c.push_back({l.d, l.s, l.dirty ? l.dirty : l.touch - 1,
                         uint16_t((l.dirty ? l.dmask : 0) | (l.touch ? 0x100 : 0))});
          else k.push_back(l);
        }
        for (; j < sv.size() && ks(sv[j]) == w; ++j) x.push_back(sv[j].k);
        seg.push_back({uint32_t(k.size()), uint32_t(b.size()), uint32_t(c.size()), uint32_t(x.size()), w.first,
                       reinterpret_cast<const uint8_t*>(w.second)});
      }
    }
  };
  struct tick_t {
    uint32_t unit;     // an arcilator unit or a batched instance that may skip its edge, or ~0u: a batched class's range
    uint32_t batch, lo, hi;
  };
  struct eval_t {
    uint32_t unit, item;
    uint8_t bit;   // the item's bit in its unit's dirty flags
    uint8_t run;   // batched instances of one block, consecutive: the run's items from this one (its first), else 1
  };
  static constexpr uint32_t kRunMax = 255;
  struct prog_t {
    std::vector<tick_t> ticks;
    std::vector<uint32_t> units;                // its own units
    plist_t moore;                              // after the edge
    plist_t start;                              // at the start of the combinational phase
    std::vector<plist_t> pulls;                 // [L]: links final at level L, copied before level L+1
    std::vector<std::vector<eval_t>> evals;     // [L-1]: its items of level L
    uint64_t comb_evals = 0;
    bool sample = false;                        // time this cycle's evaluations (profile, calibration)
    uint64_t ns_edge = 0, ns_moore = 0, ns_comb = 0;  // sampled: its ticks, its copies after them, its phase
  };

  std::vector<unit_rt> u;
  std::vector<uint8_t*> bst;  // per batched class, its state
  // per unit: an instance without clocked state and without side effects, which has no edge (its outputs are
  // functions of its inputs, evaluated in the combinational phase when those change)
  std::vector<uint8_t> edgeless;
  uint32_t n_edgeless = 0;
  // per unit, its flags, on a cache line of its own (each is written by its
  // unit's thread only, while the others work on theirs; read by thread 0 at
  // the edge, when the others wait)
  struct alignas(64) flag_t {
    uint8_t v;        // dirty: an input its read Mealy outputs depend on changed since its last evaluation
    uint8_t touched;  // an input changed since its last edge
    uint8_t quiet;    // its last edge changed none of its state
    uint8_t skip;     // it skips an edge that would change nothing
    uint8_t prepped;  // not skipping: its state after the last edge is in its shadow (a probe's first half)
    uint8_t lazy;     // its edge leaves its Mealy outputs to its first combinational item (eedge), which it forces
    uint8_t force;    // lazy: its first item evaluates though no input changed
    uint8_t hit;      // sampled: an item of it found an input changed in this combinational phase
    uint32_t n_ph, n_hit;  // sampled combinational phases since the last decision, those with a hit
    uint64_t n_ph_all, n_hit_all;  // over the run
    uint32_t n, real, idle;     // sampled since the last decision: edges, those evaluated, those skipped or that
                                // changed nothing with the same inputs as the last
    uint64_t ns_eval, ns_snap;  // and the time of the evaluated ones, of their copy and compare
    uint64_t n_all, idle_all;   // sampled, over the run
    std::atomic<uint64_t> skips{0};  // edges skipped
    flag_t() : v(0), touched(0), quiet(0), skip(0), prepped(0), lazy(0), force(0), hit(0), n_ph(0), n_hit(0),
               n_ph_all(0), n_hit_all(0), n(0), real(0), idle(0), ns_eval(0), ns_snap(0), n_all(0), idle_all(0) {}
    flag_t(const flag_t&) : flag_t() {}
  };
  std::vector<flag_t> dirty;
  uint8_t* arena = nullptr;

  uint32_t T = 1;
  std::vector<prog_t> prog;
  std::vector<uint32_t> owner;                // per unit, its thread
  std::unique_ptr<stamp_t[]> done;            // per item, the last combinational phase it completed in
  std::unique_ptr<stamp_t[]> ticked, combed;  // per thread, the last edge (cycle) / combinational phase it completed
  // The phases the environment started, in order: phase p may start once
  // epoch reaches p, and kinds[p % 8] says what it is. A cycle is one or more
  // combinational phases, then its edge: a phase starts only after the one
  // before on every thread, but for a combinational phase after an edge
  // (the waits of its copies order it), so the threads are at most two
  // phases behind the environment.
  enum : uint8_t { kComb = 0, kEdge = 1, kInputs = 2 };  // kInputs: a combinational phase after the environment wrote the inputs
  stamp_t epoch;
  uint8_t kinds[8] = {};
  uint64_t phase = 0;
  uint64_t comb_seq = 0;                      // the combinational phases so far
  bool settled = false;                       // a combinational phase since the last edge
  bool gates_on = false;                      // Moore copies gated by their source's quiet flag (after the first edge)
  bool fuse = false;                          // edge_settle(): the edge's combinational phase starts with it
  bool prestarted = false;                    // the next combinational phase was started with its edge
  stamp_t stop;
  std::vector<std::thread> workers;
  uint64_t cycle = 1;
  std::vector<uint64_t> calibrate;            // the cycles the partition is recomputed at
  // The placement (FSIM_PARTITION): kCost or kTree, or kAuto: at each
  // calibration both are computed and, if they differ, run on alternating
  // windows of cycles (place_trial), the faster per cycle kept.
  enum : uint8_t { kCost = 0, kTree = 1, kAuto = 2 };
  uint8_t place_knob = kAuto;
  uint8_t place = kCost;                      // the placement in use
  struct trial_t {
    bool on = false;
    std::vector<uint32_t> owner[2];
    std::vector<double> planned[2];
    uint8_t first = kCost;                    // the placement of windows 0 and 3 (ABBA: a drift cancels)
    uint32_t win = 0;                         // the window running
    uint64_t len = 0, next = 0;               // cycles per window, the cycle the running one ends at
    uint64_t start = 0, excluded = 0;         // its start (ns), and the time in it rebuilding programs
    uint64_t ns[2] = {0, 0}, cycles[2] = {0, 0};
    double margin = 0;                        // the last decision's: how much slower the other was (0.25: 25 %)
  } trial;
  // A trial decides after its first two windows if one placement is this
  // much slower than the other (a drift of the workload over two windows
  // does not make that), and a recalibration after such a decision keeps
  // its placement without a trial.
  static constexpr double kDecisive = 0.25;
  // A trial moves to the other placement only if it is this much faster: a
  // near tie, which noise from the machine's other work can tip either way,
  // keeps the placement in use.
  static constexpr double kHysteresis = 0.02;
  std::string place_log;                      // the placements decided, for placement()
  bool profile = false;
  bool skipping = true;                       // FOLDSIM_CPU_SKIP
  bool order_class = true;                    // FOLDSIM_CPU_ORDER: class (default) or unit
  uint64_t lazy_mode = 1;                     // FOLDSIM_CPU_LAZY: lazy Mealy outputs (0 never, 1 decide_lazy, 2 always)
  // The activity-driven evaluation (docs/cpu_backend.md 2.4), per arcilator
  // instance whose class has an activity object: the object it evaluates with
  // (mode 1: only the regions whose inputs changed; 0: its plain one), and
  // the sampled costs that decide (step_activity). Both objects run on the
  // same state (the activity's states after the unit's), so switching keeps
  // it; to mode 1, every region's flag cleared (all evaluated once).
  struct act_t {
    void (*eval[2])(void*) = {nullptr, nullptr};
    void (*ceval[2])(void*) = {nullptr, nullptr};
    void (*eedge)(void*) = nullptr;
    uint32_t flo = 0, fhi = 0;
    uint8_t mode = 0;           // the object it runs now
    uint8_t choice = 0;         // the object it runs between its tests
    double cost[2] = {-1, -1};  // the last decision's ns per sampled cycle (its ticks and evaluations), -1 none yet
    uint64_t ns[2] = {0, 0}, n[2] = {0, 0};  // since the last decision, per object: sampled ns and samples,
    double sx[2] = {0, 0}, sq[2] = {0, 0};  // and over its stretches (a test's sampled cycle, or the choice's
    uint64_t sqn[2] = {0, 0};                // sampled cycles between two tests): the sum of their ns per sampled
                                             // cycle, of its square, and their number
    uint64_t mark_ns = 0, mark_samples = 0;  // at the last switch
    uint32_t tests = 0;         // tests since the last decision
    uint32_t period = 2;        // a test every this many sampled cycles
    uint64_t n_switch = 0, n_tests = 0;  // choices changed, tests
    uint8_t lazy = 0;  // its lazy flag before it went to its activity object (restored when back)
  };
  std::vector<act_t> act;
  uint64_t act_mode = 1;     // FOLDSIM_CPU_ACTIVITY: 0 never, 1 (default) as step_activity decides, 2 always
  bool act_started = false;
  static constexpr uint64_t kActStart = 1024;   // the cycle the tests start at (after the reset)
  static constexpr uint64_t kActWarm = 2;       // the cycles a test runs the other object before its sample
  static constexpr uint32_t kActTests = 16;     // tests per decision
  static constexpr uint32_t kActPeriodMax = 32; // the longest test period (sampled cycles)
  static constexpr double kActMargin = 0.98;    // the other object chosen if below this fraction of the cost
  static constexpr double kActSigma = 2.0;      // and cheaper by this many standard errors

  void set_act(uint32_t i, uint8_t mode) {
    auto& a = act[i];
    if (a.mode == mode) return;
    if (mode) memset(u[i].st + a.flo, 0, a.fhi - a.flo);  // every region evaluated at its next evaluation
    a.mode = mode;
    u[i].eval = a.eval[mode];
    u[i].ceval = a.ceval[mode];
    u[i].eedge = mode ? nullptr : a.eedge;  // (no lazy edge: dirty[i].lazy cleared; a forced item stays)
    if (mode) {
      a.lazy = dirty[i].lazy;
      dirty[i].lazy = 0;
    } else {
      dirty[i].lazy = a.lazy;
    }
  }
  // The choice of object (FOLDSIM_CPU_ACTIVITY=1), from the edge of cycle c:
  // both objects measured in the same phase of the run. An instance runs its
  // choice and, every `period` sampled cycles, tests the other object on one
  // of them: it switches kActWarm cycles before that sampled cycle (the
  // activity object's first evaluation after a switch evaluates every region,
  // so it is not the one measured) and back after it. After kActTests tests it
  // compares the two objects' ns per sampled cycle since the last decision
  // (the other's from its tests, its choice's from the sampled cycles in
  // between, interleaved with them) and takes the other if it is below
  // kActMargin of its choice by kActSigma standard errors (a sampled cycle's
  // cost varies: an instance that skips some edges costs little on those).
  // A decision that keeps the choice doubles the period (to kActPeriodMax),
  // a change brings it back to 2.
  // (A probe window of the other object compared with the cost of the choice
  // in an earlier window measures them in different phases of the run: a
  // busy phase against an idle one switches instances back and forth.) A
  // test's sampled cycle is an odd multiple of 64, never a decision point of
  // decide_at nor a probe of the skipping (multiples of 1024).
  void act_account(act_t& a, uint32_t i) {
    const uint64_t ns = tick_ns[i] + comb_ns[i], n = samples - a.mark_samples;
    a.ns[a.mode] += ns - a.mark_ns;
    a.n[a.mode] += n;
    if (n) {
      const double x = double(ns - a.mark_ns) / n;
      a.sx[a.mode] += x;
      a.sq[a.mode] += x * x;
      ++a.sqn[a.mode];
    }
    a.mark_ns = ns;
    a.mark_samples = samples;
  }
  // (out of line: edge() runs it every cycle, and it acts on two of 64)
  __attribute__((noinline)) void step_activity(uint64_t c) {
    const uint64_t r = c % 64;
    if (!act_started) {
      act_started = true;
      for (uint32_t i = 1; i < kNumUnits; ++i)
        if (act[i].eval[1]) {
          act[i].mark_ns = tick_ns[i] + comb_ns[i];
          act[i].mark_samples = samples;
        }
    }
    const uint64_t k = (c + kActWarm) / 64;  // (r == 64 - kActWarm) the sampled cycle a test would measure
    for (uint32_t i = 1; i < kNumUnits; ++i) {
      auto& a = act[i];
      if (!a.eval[1]) continue;
      if (r != 1) {
        if ((k + 1) % a.period != 0) continue;
        act_account(a, i);  // its choice's sampled cycles since the last test
        set_act(i, 1 - a.choice);
        continue;
      }
      if (a.mode == a.choice) continue;
      act_account(a, i);  // the test's one sampled cycle
      set_act(i, a.choice);
      ++a.n_tests;
      if (++a.tests < kActTests) continue;
      const uint8_t o = 1 - a.choice, h = a.choice;
      if (a.sqn[0] < 2 || a.sqn[1] < 2) continue;
      a.cost[0] = double(a.ns[0]) / a.n[0];
      a.cost[1] = double(a.ns[1]) / a.n[1];
      // the standard error of the difference of the two means (over the
      // stretches: a test's sampled cycle, or the choice's sampled cycles
      // between two tests)
      double se2 = 0;
      for (uint8_t m = 0; m < 2; ++m) {
        const double ks = double(a.sqn[m]), mean = a.sx[m] / ks;
        se2 += std::max(0.0, a.sq[m] / ks - mean * mean) / (ks - 1);
      }
      const double d = a.cost[h] - a.cost[o], se = std::sqrt(se2);
      if (a.cost[o] < kActMargin * a.cost[h] && d > kActSigma * se) {
        a.choice = o;
        set_act(i, o);
        ++a.n_switch;
        a.period = 2;
      } else {
        a.period = std::min(2 * a.period, kActPeriodMax);
      }
      a.ns[0] = a.ns[1] = a.n[0] = a.n[1] = 0;
      a.sx[0] = a.sx[1] = a.sq[0] = a.sq[1] = 0;
      a.sqn[0] = a.sqn[1] = 0;
      a.tests = 0;
    }
  }
  std::vector<uint64_t> tick_ns, comb_ns, comb_n;  // per unit, over the sampled cycles
  uint64_t samples = 0;
  uint64_t host_ns = 0, host_mark = 0;  // the environment's time between the engine's calls (sampled)
  std::vector<int> cpus;
  std::vector<double> planned;  // per thread, the load the partition planned (ns per cycle)
  std::vector<uint64_t> ns_edge, ns_moore, ns_comb;  // per thread, over the programs it has had

  void eval_comb(uint32_t i) {
    const auto& x = u[i];
    if (x.comb) x.comb(x.st, x.inst, x.inst + 1); else x.ceval(x.st);
  }

  // Word w (64 bits) of a port: in an arcilator state, or a batched instance's.
  uint8_t* port_word(uint32_t unit, uint32_t port, uint32_t w) {
    const auto& x = kUnits[unit];
    return x.kind == 0 ? u[unit].st + port + 8 * w
                       : reinterpret_cast<uint8_t*>(kBatches[x.index].port(bst[x.index], x.inst, port, w));
  }

  // A bit segment's copies, appended to out: one, or, where a side is a
  // batched instance's port (its words are apart), one per piece within a
  // 64-bit word of that side.
  void resolve_seg(uint32_t l, std::vector<slink_t>& out) {
    const auto& k = kLinks[l];
    uint8_t* dirt = k.cmp ? &dirty[k.dst].v : nullptr;
    uint8_t* tch = (u[k.dst].shadow && dirty[k.dst].skip) ? &dirty[k.dst].touched : nullptr;
    const bool sw = kUnits[k.src].kind != 0, dw = kUnits[k.dst].kind != 0;
    for (uint32_t sb = k.sbit, db = k.dbit, n = k.bits; n;) {
      const uint32_t c = std::min(n, std::min(sw ? 64 - sb % 64 : n, dw ? 64 - db % 64 : n));
      out.push_back({port_word(k.dst, k.dst_port, dw ? db / 64 : 0), port_word(k.src, k.src_port, sw ? sb / 64 : 0),
                     dirt, tch, sw ? sb % 64 : sb, dw ? db % 64 : db, c, uint8_t(k.cmp)});
      sb += c;
      db += c;
      n -= c;
    }
  }

  // A link's resolved copies, appended to out.
  void resolve(uint32_t l, std::vector<rlink_t>& out) {
    const auto& k = kLinks[l];
    uint8_t* dirt = k.cmp ? &dirty[k.dst].v : nullptr;
    const uint8_t dm = uint8_t(k.cmp);
    uint8_t* tch = (u[k.dst].shadow && dirty[k.dst].skip) ? &dirty[k.dst].touched : nullptr;
    const uint32_t bytes = (k.bits + 7) / 8, words = (k.bits + 63) / 64;
    const auto& su = kUnits[k.src];
    const auto& du = kUnits[k.dst];
    if (su.kind == 0 && du.kind == 0) {
      out.push_back({u[k.dst].st + k.dst_port, u[k.src].st + k.src_port, dirt, tch, bytes, ~0ull, kLinkRoom[l], dm});
      return;
    }
    // a batched port whose words are consecutive (one instance a block): one
    // copy of its bytes, as between arcilator states (the bytes of its last
    // word past the port's are never written: zero)
    {
      const uint8_t* s0 = su.kind == 0 ? u[k.src].st + k.src_port
          : reinterpret_cast<const uint8_t*>(kBatches[su.index].port(bst[su.index], su.inst, k.src_port, 0));
      uint8_t* d0 = du.kind == 0 ? u[k.dst].st + k.dst_port
          : reinterpret_cast<uint8_t*>(kBatches[du.index].port(bst[du.index], du.inst, k.dst_port, 0));
      bool contiguous = true;
      for (uint32_t w = 1; w < words && contiguous; ++w) {
        if (su.kind != 0 && reinterpret_cast<const uint8_t*>(kBatches[su.index].port(bst[su.index], su.inst, k.src_port, w)) != s0 + 8 * w)
          contiguous = false;
        if (du.kind != 0 && reinterpret_cast<uint8_t*>(kBatches[du.index].port(bst[du.index], du.inst, k.dst_port, w)) != d0 + 8 * w)
          contiguous = false;
      }
      if (contiguous) {
        // the rest of a batched port's last word reads 0: a batched source's
        // (outputs are masked) may be copied into it, an arcilator one's not
        const uint32_t room = du.kind == 0 ? kLinkRoom[l] : (su.kind == 1 ? 8 * words : bytes);
        out.push_back({d0, s0, dirt, tch, bytes, ~0ull, room, dm});
        return;
      }
    }
    for (uint32_t w = 0; w < words; ++w) {
      const uint32_t nb = (bytes - 8 * w < 8) ? bytes - 8 * w : 8;
      const uint64_t mask = (k.bits - 64 * w >= 64) ? ~0ull : ((1ull << (k.bits - 64 * w)) - 1);
      const uint8_t* s = (su.kind == 0)
          ? u[k.src].st + k.src_port + 8 * w
          : reinterpret_cast<const uint8_t*>(kBatches[su.index].port(bst[su.index], su.inst, k.src_port, w));
      uint8_t* d = (du.kind == 0)
          ? u[k.dst].st + k.dst_port + 8 * w
          : reinterpret_cast<uint8_t*>(kBatches[du.index].port(bst[du.index], du.inst, k.dst_port, w));
      // into a batched port: the whole word, masked (an arcilator port's
      // last bytes may hold other state); out of one: its bytes
      out.push_back(du.kind == 0 ? rlink_t{d, s, dirt, tch, nb, ~0ull, nb, dm} : rlink_t{d, s, dirt, tch, 0, mask, 0, dm});
    }
  }

  // An instance's snapshot of its state `own` (its segments, or all of it),
  // and whether the state is as in its snapshot.
  static void snap_save(const unit_rt& y, const uint8_t* own) {
    if (!y.seg) {
      memcpy(y.shadow, own, y.bytes);
      return;
    }
    uint8_t* d = y.shadow;
    for (uint32_t k = 0; k < y.nseg; ++k) {
      memcpy(d, own + y.seg[2 * k], y.seg[2 * k + 1]);
      d += y.seg[2 * k + 1];
    }
  }
  static bool snap_same(const unit_rt& y, const uint8_t* own) {
    if (!y.seg) return memcmp(y.shadow, own, y.bytes) == 0;
    const uint8_t* d = y.shadow;
    for (uint32_t k = 0; k < y.nseg; ++k) {
      if (memcmp(d, own + y.seg[2 * k], y.seg[2 * k + 1]) != 0) return false;
      d += y.seg[2 * k + 1];
    }
    return true;
  }
  // Its edge changed none of its state: its snapshot's bytes are as before
  // and, if its memories are left out of it, the edge wrote none of them.
  static bool unchanged(const unit_rt& y, const uint8_t* own) {
    return snap_same(y, own) && (y.mw < 0 || own[y.mw] == 0);
  }

  // The layout of unit i's snapshot (snap_memories: the whole state, as
  // without the memory-write flag), its `bytes` set.
  void snap_layout(uint32_t i, bool snap_memories) {
    auto& y = u[i];
    y.snap = y.bytes;
    if (snap_memories) return;
    const auto& x = kUnits[i];
    uint32_t seg0 = 0, nseg = 0, snap = 0;
    int32_t mw = -1;
    if (x.kind == 0) {
      const auto& md = kModels[x.index];
      seg0 = md.seg0; nseg = md.nseg; snap = md.snap; mw = md.mw;
    } else {
      const auto& b = kBatches[x.index];
      if (!b.nseg || b.block != y.bytes) return;   // not the block the backend described
      const uint8_t* own = y.st + size_t(y.inst) * y.bytes;
      const ptrdiff_t at = reinterpret_cast<const uint8_t*>(b.port(y.st, y.inst, uint32_t(b.mw), 0)) - own;
      if (at < 0 || at >= ptrdiff_t(y.bytes)) return;
      seg0 = b.seg0; nseg = b.nseg; snap = b.snap; mw = int32_t(at);
    }
    if (!nseg || mw < 0) return;
    y.seg = kSnapSeg + 2 * seg0;
    y.nseg = nseg;
    y.mw = mw;
    y.snap = snap;
  }

  // The gate of the Moore links from unit i: its quiet flag if it may skip
  // its edge (the flag then says whether its last edge changed its state).
  // Not before the first edge, which copies every link (gates_on).
  const uint8_t* gate(uint32_t i) const {
    return gates_on && dirty[i].skip && u[i].shadow ? &dirty[i].quiet : nullptr;
  }

  // The threads' programs for the partition `owner`.
  void build_programs() {
    prog.assign(T, prog_t());
    for (auto& p : prog) {
      p.pulls.assign(kNumLevels + 1, {});
      p.evals.assign(kNumLevels, {});
    }
    for (uint32_t i = 0; i < kNumUnits; ++i) {
      prog[owner[i]].units.push_back(i);
      if (kDead[i] || edgeless[i]) continue;
      if (kUnits[i].kind == 0 || u[i].shadow) prog[owner[i]].ticks.push_back({i, 0, 0, 0});
    }
    // batched (not ticked alone): per thread and class, runs of consecutive
    // instance indices, wherever the instances are in the hierarchy (a
    // multi-core design interleaves the classes: c4's frontends are units
    // 14, 36, 58, 80, instances 0-3)
    std::vector<std::vector<uint32_t>> insts(size_t(T) * kNumBatches);
    for (uint32_t i = 0; i < kNumUnits; ++i)
      if (kUnits[i].kind == 1 && !u[i].shadow && !kDead[i] && !edgeless[i])
        insts[size_t(owner[i]) * kNumBatches + kUnits[i].index].push_back(kUnits[i].inst);
    for (uint32_t t = 0; t < T; ++t)
      for (uint32_t b = 0; b < kNumBatches; ++b) {
        auto& v = insts[size_t(t) * kNumBatches + b];
        std::sort(v.begin(), v.end());
        for (size_t a = 0; a < v.size();) {
          size_t z = a + 1;
          while (z < v.size() && v[z] == v[z - 1] + 1) ++z;
          prog[t].ticks.push_back({~0u, b, v[a], v[z - 1] + 1});
          a = z;
        }
      }
    // class-major order (FOLDSIM_CPU_ORDER, default class): a thread ticks
    // the instances of a class it has several of back to back, where it
    // meets the first, so the class's edge code runs while it is in the
    // caches (depth-first unit order interleaves the classes: c4's four
    // cores' units); an instance alone of its class on the thread stays in
    // unit order, next to its parent and children. The edges of one cycle
    // are independent (each reads its own state and inputs); those with side
    // effects (DPI calls) keep their places.
    if (order_class)
      for (auto& p : prog) {
        auto impure = [](const tick_t& x) {
          if (x.unit == ~0u) return !kBatches[x.batch].pure;
          const auto& k = kUnits[x.unit];
          return k.kind == 0 ? !kModels[k.index].pure : !kBatches[k.index].pure;
        };
        auto cls = [](const tick_t& x) {
          if (x.unit == ~0u) return (uint64_t(1) << 32) | x.batch;
          return (uint64_t(kUnits[x.unit].kind) << 32) | kUnits[x.unit].index;
        };
        const uint32_t n = uint32_t(p.ticks.size());
        std::unordered_map<uint64_t, std::pair<uint32_t, uint32_t>> first;  // class: its first tick, its ticks
        for (uint32_t j = 0; j < n; ++j) ++first.try_emplace(cls(p.ticks[j]), j, 0u).first->second.second;
        std::vector<std::pair<uint32_t, uint32_t>> key(n);  // (where it goes, its unit order)
        for (uint32_t j = 0; j < n; ++j) {
          const auto& f = first[cls(p.ticks[j])];
          key[j] = {impure(p.ticks[j]) || f.second < 2 ? j : f.first, j};
        }
        std::vector<uint32_t> ord(n);
        for (uint32_t j = 0; j < n; ++j) ord[j] = j;
        std::sort(ord.begin(), ord.end(), [&](uint32_t a, uint32_t b) { return key[a] < key[b]; });
        std::vector<tick_t> t(n);
        for (uint32_t j = 0; j < n; ++j) t[j] = p.ticks[ord[j]];
        p.ticks.swap(t);
      }
    std::vector<rlink_t> r;
    std::vector<std::vector<pull_t>> moore(T), pulls(size_t(T) * (kNumLevels + 1)), start(T);
    std::vector<std::vector<spull_t>> smoore(T), spulls(size_t(T) * (kNumLevels + 1)), sstart(T);
    std::vector<slink_t> sr;
    for (uint32_t l = 0; l < kNumLinks; ++l) {
      const auto& k = kLinks[l];
      const uint32_t t = owner[k.dst], ts = owner[k.src];
      if (k.seg) {
        sr.clear();
        resolve_seg(l, sr);
        for (const auto& x : sr) {
          if (kLinkLevel[l] < 0) sstart[t].push_back({x, -1});
          else if (kLinkLevel[l] == 0) smoore[t].push_back({x, ts == t ? -1 : int32_t(ts), gate(k.src)});
          else spulls[size_t(t) * (kNumLevels + 1) + kLinkLevel[l]].push_back({x, ts == t ? -1 : kLinkItem[l]});
        }
        continue;
      }
      r.clear();
      resolve(l, r);
      auto& p = prog[t];
      for (const auto& x : r) {
        if (kLinkLevel[l] < 0) start[t].push_back({x, -1});
        else if (kLinkLevel[l] == 0) moore[t].push_back({x, ts == t ? -1 : int32_t(ts), gate(k.src)});
        else pulls[size_t(t) * (kNumLevels + 1) + kLinkLevel[l]].push_back({x, ts == t ? -1 : kLinkItem[l]});
      }
    }
    const bool adj = &dirty[0].touched == &dirty[0].v + 1;
    for (uint32_t t = 0; t < T; ++t) {
      prog[t].start.build(start[t], sstart[t], adj);
      prog[t].moore.build(moore[t], smoore[t], adj);
      for (uint32_t lv = 0; lv <= kNumLevels; ++lv)
        prog[t].pulls[lv].build(pulls[size_t(t) * (kNumLevels + 1) + lv], spulls[size_t(t) * (kNumLevels + 1) + lv], adj);
    }
    for (uint32_t it = 0; it < kNumItems; ++it) {
      const uint32_t un = kItems[2 * it], lv = kItems[2 * it + 1];
      prog[owner[un]].evals[lv - 1].push_back({un, it, uint8_t(kItemBit[it]), 1});
    }
    // a level's items of batched instances of one block (one class, one
    // granule) with consecutive instance indices: one run, evaluated by one
    // call over the dirty ones' range (a full block: its vector code), where
    // its first member was (the items of a level are independent)
    for (auto& p : prog)
      for (auto& ev : p.evals) {
        auto blk = [&](const eval_t& e) -> uint64_t {
          const auto& k = kUnits[e.unit];
          if (k.kind != 1 || !u[e.unit].comb || kBatches[k.index].granule < 2) return ~uint64_t(0);
          return (uint64_t(k.index) << 32) | (k.inst / kBatches[k.index].granule);
        };
        std::unordered_map<uint64_t, std::vector<eval_t>> mem;  // block: its items
        for (const auto& e : ev)
          if (blk(e) != ~uint64_t(0)) mem[blk(e)].push_back(e);
        if (mem.empty()) continue;
        std::vector<eval_t> out;
        out.reserve(ev.size());
        for (const auto& e : ev) {
          const uint64_t b = blk(e);
          if (b == ~uint64_t(0)) { out.push_back(e); continue; }
          auto f = mem.find(b);
          if (f == mem.end()) continue;  // placed with its block's first item
          auto& v = f->second;
          std::sort(v.begin(), v.end(), [](const eval_t& x, const eval_t& y) { return kUnits[x.unit].inst < kUnits[y.unit].inst; });
          for (size_t a = 0; a < v.size();) {
            size_t z = a + 1;
            while (z < v.size() && z - a < kRunMax && kUnits[v[z].unit].inst == kUnits[v[z - 1].unit].inst + 1) ++z;
            v[a].run = uint8_t(z - a);
            out.insert(out.end(), v.begin() + a, v.begin() + z);
            a = z;
          }
          mem.erase(f);
        }
        ev.swap(out);
      }
  }

  // The instances over the threads by placement `mode` (owner, planned).
  void partition(uint8_t mode, const std::vector<double>& cost) {
    if (mode == kTree) partition_tree(cost); else partition_cost(cost);
  }

  // kCost: the instances over the threads, largest cost first to the least
  // loaded thread; a batched class's instances in blocks of its granule. The
  // top stays on thread 0 (the environment's).
  void partition_cost(const std::vector<double>& cost) {
    owner.assign(kNumUnits, 0);
    // a group: an arcilator instance, or a batched class's instances of one
    // granule (wherever they are in the hierarchy)
    std::vector<std::pair<double, std::vector<uint32_t>>> groups;
    std::unordered_map<uint64_t, uint32_t> keyed;  // (class, granule) -> its group
    for (uint32_t i = 1; i < kNumUnits; ++i) {
      if (kUnits[i].kind == 1) {
        const uint64_t key = (uint64_t(kUnits[i].index) << 32) | (kUnits[i].inst / kBatches[kUnits[i].index].granule);
        auto it = keyed.find(key);
        if (it != keyed.end()) {
          groups[it->second].first += cost[i];
          groups[it->second].second.push_back(i);
          continue;
        }
        keyed.emplace(key, uint32_t(groups.size()));
      }
      groups.push_back({cost[i], {i}});
    }
    std::stable_sort(groups.begin(), groups.end(), [](const auto& a, const auto& b) { return a.first > b.first; });
    std::vector<double> load(T, 0.0);
    load[0] = cost[0] + (samples ? double(host_ns) / samples : 0.0);  // thread 0 also runs the environment
    for (const auto& g : groups) {
      const uint32_t t = uint32_t(std::min_element(load.begin(), load.end()) - load.begin());
      load[t] += g.first;
      for (uint32_t x : g.second) owner[x] = t;
    }
    planned = load;
  }

  // kTree: the instances over the threads by subtree, so that the
  // links inside a subtree stay on one thread. Pieces start as the top's child
  // subtrees; the largest is opened (its root alone, its children's subtrees as
  // pieces) while it costs more than FSIM_PARTITION_FRAC (default 1) of a
  // thread's share; then largest first to the least loaded thread (the top
  // and the environment on thread 0), opening pieces on the most loaded thread
  // while it is over the mean. A batched class's granule (one block of
  // lanes, possibly across subtrees) goes to its first member's thread.
  void partition_tree(const std::vector<double>& cost) {
    owner.assign(kNumUnits, 0);
    std::vector<double> pre(kNumUnits + 1, 0.0);
    for (uint32_t i = 0; i < kNumUnits; ++i) pre[i + 1] = pre[i] + cost[i];
    auto sub = [&](uint32_t i) { return pre[kSubEnd[i]] - pre[i]; };
    const double env = samples ? double(host_ns) / samples : 0.0;
    static const char* fs = knob("PARTITION_FRAC");
    const double limit = (pre[kNumUnits] + env) / T * (fs ? atof(fs) : 1.0);
    struct piece_t { double c; uint32_t root; bool whole; };
    std::vector<piece_t> ps;
    auto open = [&](uint32_t r) {
      for (uint32_t c = r + 1; c < kSubEnd[r]; c = kSubEnd[c]) ps.push_back({sub(c), c, true});
    };
    open(0);
    for (;;) {   // open the largest piece above the limit
      auto it = std::max_element(ps.begin(), ps.end(), [](const piece_t& a, const piece_t& b) { return a.c < b.c; });
      if (it == ps.end() || it->c <= limit || !it->whole || kSubEnd[it->root] == it->root + 1) break;
      const uint32_t r = it->root;
      *it = {cost[r], r, false};
      open(r);
    }
    // Largest first to the least loaded thread; while the most loaded thread
    // is over the mean by more than FSIM_PARTITION_TOL (default 0.03) and holds
    // a piece that can open, open its largest and assign again: only the
    // subtrees balance needs are taken apart.
    static const char* ts = knob("PARTITION_TOL");
    const double tol = ts ? atof(ts) : 0.03;
    std::vector<double> load(T);
    std::vector<uint32_t> at;
    for (uint32_t round = 0; round < kNumUnits; ++round) {
      std::stable_sort(ps.begin(), ps.end(), [](const piece_t& a, const piece_t& b) { return a.c > b.c; });
      std::fill(load.begin(), load.end(), 0.0);
      load[0] = cost[0] + env;
      at.assign(ps.size(), 0);
      for (size_t k = 0; k < ps.size(); ++k) {
        const uint32_t t = uint32_t(std::min_element(load.begin(), load.end()) - load.begin());
        load[t] += ps[k].c;
        at[k] = t;
      }
      const uint32_t hot = uint32_t(std::max_element(load.begin(), load.end()) - load.begin());
      double mean = 0;
      for (double l : load) mean += l / T;
      if (load[hot] <= mean * (1 + tol)) break;
      size_t best = ps.size();
      for (size_t k = 0; k < ps.size(); ++k)
        if (at[k] == hot && ps[k].whole && kSubEnd[ps[k].root] > ps[k].root + 1 && (best == ps.size() || ps[k].c > ps[best].c))
          best = k;
      if (best == ps.size()) break;
      const uint32_t r = ps[best].root;
      ps[best] = {cost[r], r, false};
      open(r);
    }
    for (size_t k = 0; k < ps.size(); ++k) {
      const uint32_t e = ps[k].whole ? kSubEnd[ps[k].root] : ps[k].root + 1;
      for (uint32_t x = ps[k].root; x < e; ++x) owner[x] = at[k];
    }
    std::unordered_map<uint64_t, uint32_t> first;  // (class, granule) -> its first member's thread
    for (uint32_t i = 1; i < kNumUnits; ++i)
      if (kUnits[i].kind == 1) {
        const uint64_t key = (uint64_t(kUnits[i].index) << 32) | (kUnits[i].inst / kBatches[kUnits[i].index].granule);
        owner[i] = first.emplace(key, owner[i]).first->second;
      }
    planned.assign(T, 0.0);
    planned[0] = env;
    for (uint32_t i = 0; i < kNumUnits; ++i) planned[owner[i]] += cost[i];
  }

  // Per unit, its cost per cycle as sampled; before any sample, its state size.
  std::vector<double> costs() const {
    std::vector<double> c(kNumUnits);
    for (uint32_t i = 0; i < kNumUnits; ++i) {
      if (kDead[i]) c[i] = 0;
      else if (samples) c[i] = double(tick_ns[i] + comb_ns[i]) / samples;
      else c[i] = kUnits[i].kind == 0 ? double(kModels[kUnits[i].index].bytes)
                                      : double(kBatches[kUnits[i].index].bytes(kBatches[kUnits[i].index].n)) /
                                            kBatches[kUnits[i].index].n;
    }
    return c;
  }

  // Recomputes the partition by the costs sampled (every thread waits at
  // the edge of cycle c). kAuto: both placements; if they differ, a trial
  // of four windows of len cycles, A B B A, A the placement in use.
  void recalibrate(uint64_t c) {
    if (trial.on) finish_trial(c);
    const std::vector<double> cost = costs();
    if (place_knob != kAuto) {
      partition(place_knob, cost);
      build_programs();
      return;
    }
    for (uint8_t m : {kCost, kTree}) {
      partition(m, cost);
      trial.owner[m] = owner;
      trial.planned[m] = planned;
    }
    if (trial.owner[kCost] == trial.owner[kTree] || trial.margin > kDecisive) {
      owner = trial.owner[place];
      planned = trial.planned[place];
      build_programs();
      return;
    }
    trial.on = true;
    trial.first = place;
    trial.win = 0;
    // a window: an eighth of the cycles so far (the run is likely to go on
    // at least as long; 512 at the first default recalibration), within
    // 16 .. 32768
    trial.len = std::min<uint64_t>(32768, std::max<uint64_t>(16, c / 8));
    trial.next = c + trial.len;
    trial.ns[0] = trial.ns[1] = trial.cycles[0] = trial.cycles[1] = 0;
    owner = trial.owner[place];
    planned = trial.planned[place];
    build_programs();
    trial.excluded = 0;
    trial.start = now_ns();
  }

  // The placement of trial window w.
  uint8_t trial_place(uint32_t w) const { return (w == 0 || w == 3) ? trial.first : uint8_t(1 - trial.first); }

  // At the edge of cycle c (every thread waits): the window that ends here
  // counted, the next one started, or the trial decided.
  void trial_step(uint64_t c) {
    const uint8_t m = trial_place(trial.win);
    trial.ns[m] += now_ns() - trial.start - std::min(trial.excluded, now_ns() - trial.start);
    trial.cycles[m] += c - (trial.next - trial.len);
    if (++trial.win == 4 || (trial.win == 2 && decisive())) {
      finish_trial(c);
      return;
    }
    if (trial_place(trial.win) != m) {
      owner = trial.owner[trial_place(trial.win)];
      planned = trial.planned[trial_place(trial.win)];
      build_programs();
    }
    trial.next = c + trial.len;
    trial.excluded = 0;
    trial.start = now_ns();
  }

  double per_cycle(uint8_t m) const { return trial.cycles[m] ? double(trial.ns[m]) / trial.cycles[m] : 0.0; }

  // Both placements timed, one over kDecisive slower than the other.
  bool decisive() const {
    const double a = per_cycle(kCost), b = per_cycle(kTree);
    return a > 0 && b > 0 && std::max(a, b) > (1 + kDecisive) * std::min(a, b);
  }

  // The faster placement per cycle over the windows run (the one in use if
  // either has not run).
  void finish_trial(uint64_t c) {
    trial.on = false;
    const double a = per_cycle(kCost), b = per_cycle(kTree);
    uint8_t best = place;
    trial.margin = 0;
    if (a > 0 && b > 0) {
      const uint8_t other = uint8_t(1 - place);
      if (per_cycle(other) * (1 + kHysteresis) < per_cycle(place)) best = other;
      trial.margin = std::max(a, b) / std::min(a, b) - 1;
    }
    char buf[160];
    snprintf(buf, sizeof buf, "%s%s at %llu (cost %.0f, tree %.0f ns per cycle)", place_log.empty() ? "" : "; ",
             best == kTree ? "tree" : "cost", (unsigned long long)c, a, b);
    place_log += buf;
    place = best;
    if (owner != trial.owner[best]) {
      owner = trial.owner[best];
      planned = trial.planned[best];
      build_programs();
    }
  }

  void pull(const plist_t& v, uint64_t c, const stamp_t* stamps) {
    const rlink_t* k = v.k.data();
    const blink_t* b = v.b.data();
    const clink_t* q = v.c.data();
    const slink_t* x = v.x.data();
    uint32_t ik = 0, ib = 0, ic = 0, ix = 0;
    for (const auto& g : v.seg) {
      if (g.wait >= 0) wait_for(stamps[g.wait], c);
      if (g.gate && *g.gate) {  // its source's edge left its state, so its Moore outputs, as they were
        ik = g.ek; ib = g.eb; ic = g.ec; ix = g.ex;
        continue;
      }
      for (; ib < g.eb; ++ib) *b[ib].d = *b[ib].s;
      for (; ic < g.ec; ++ic) {
        const clink_t& x = q[ic];
        const uint8_t y = *x.s;
        if (y != *x.d) {
          *x.d = y;
          uint16_t f;
          memcpy(&f, x.f, 2);
          f |= x.fm;
          memcpy(x.f, &f, 2);
        }
      }
      for (; ik < g.ek; ++ik) copy_link(k[ik]);
      for (; ix < g.ex; ++ix) copy_slink(x[ix]);
    }
  }

  // inputs: the environment may have changed the top's inputs since the last
  // phase (else the links from them would copy nothing new, and the top is
  // evaluated only if a link into it changed)
  void run_comb(uint32_t t, uint64_t c, bool inputs) {
    auto& p = prog[t];
    const uint64_t t0 = p.sample ? now_ns() : 0;
    if (inputs) {
      pull(p.start, c, done.get());
      if (t == 0) dirty[0].v = 0xff;
    }
    for (uint32_t lv = 1; lv <= kNumLevels; ++lv) {
      pull(p.pulls[lv - 1], c, done.get());
      const auto& ev = p.evals[lv - 1];
      for (size_t j = 0; j < ev.size(); ++j) {
        const auto& e = ev[j];
        if (e.run > 1) {
          comb_run(p, &e, c);
          j += e.run - 1;
          continue;
        }
        auto& f = dirty[e.unit];
        if (p.sample && f.v) f.hit = 1;  // this item or a later one of its unit would evaluate it
        if ((f.v & e.bit) || f.force) {
          f.v = 0;  // all its outputs recomputed from its inputs as they are
          f.force = 0;
          if (p.sample) {
            const uint64_t t0 = now_ns();
            eval_comb(e.unit);
            comb_ns[e.unit] += now_ns() - t0;
            ++comb_n[e.unit];
          } else {
            eval_comb(e.unit);
          }
          ++p.comb_evals;
        }
        done[e.item].v.store(c, std::memory_order_release);
      }
    }
    pull(p.pulls[kNumLevels], c, done.get());
    if (p.sample) {
      p.ns_comb += now_ns() - t0;
      for (uint32_t i : p.units) {
        auto& f = dirty[i];
        if (!u[i].eedge) continue;
        ++f.n_ph;
        f.n_hit += f.hit;
        f.hit = 0;
      }
    }
    p.sample = false;
  }

  // A run of batched instances' items (consecutive instances of one block):
  // the dirty ones' range evaluated by one call (the clean ones between
  // recompute their outputs from their inputs as they are: the same)
  void comb_run(prog_t& p, const eval_t* g, uint64_t c) {
    uint32_t lo = ~0u, hi = 0, nd = 0, d[kRunMax];
    for (uint32_t k = 0; k < g->run; ++k) {
      auto& f = dirty[g[k].unit];
      if (p.sample && f.v) f.hit = 1;
      if ((f.v & g[k].bit) || f.force) {
        f.v = 0;
        f.force = 0;
        const uint32_t i = u[g[k].unit].inst;
        lo = std::min(lo, i);
        hi = std::max(hi, i + 1);
        d[nd++] = g[k].unit;
      }
    }
    if (nd) {
      const auto& x = u[g->unit];
      if (p.sample) {
        const uint64_t t0 = now_ns();
        x.comb(x.st, lo, hi);
        const uint64_t dt = (now_ns() - t0) / nd;
        for (uint32_t k = 0; k < nd; ++k) {
          comb_ns[d[k]] += dt;
          ++comb_n[d[k]];
        }
      } else {
        x.comb(x.st, lo, hi);
      }
      p.comb_evals += nd;
    }
    for (uint32_t k = 0; k < g->run; ++k) done[g[k].item].v.store(c, std::memory_order_release);
  }

  // An instance's edge: an arcilator model's evaluation with its previous
  // clock low, a batched instance's tick.
  void edge(const unit_rt& y, uint32_t i) {
    if (!y.eval) {
      kBatches[kUnits[i].index].tick(y.st, y.inst, y.inst + 1);
      return;
    }
    if (y.prev >= 0) y.st[y.prev] = 0;
    (dirty[i].lazy ? y.eedge : y.eval)(y.st);
  }

  // sample: time it. An instance not skipping has no touched flag (its links
  // copy without comparing); every 1024th cycle it is probed instead: its
  // state after the edge before (prep) is kept, and a difference before this
  // edge is a touched input (or an evaluation, which only a changed input
  // causes).
  void tick(const tick_t& x, bool sample, bool probe, bool prep) {
    if (x.unit == ~0u) {
      kBatches[x.batch].tick(bst[x.batch], x.lo, x.hi);
      return;
    }
    auto& y = u[x.unit];
    if (!y.shadow) {
      edge(y, x.unit);
      return;
    }
    // its own state: a batched instance's, of a strided class, at its index
    uint8_t* const own = y.eval ? y.st : y.st + size_t(y.inst) * y.bytes;
    auto& f = dirty[x.unit];
    if (f.skip && f.quiet && !f.touched) {  // the edge would change nothing
      f.skips.store(f.skips.load(std::memory_order_relaxed) + 1, std::memory_order_relaxed);
      if (sample) { ++f.n; ++f.idle; }
      return;
    }
    bool touched;
    if (f.skip) {
      touched = f.touched;
      f.touched = 0;
    } else if (probe && f.prepped) {
      touched = !snap_same(y, own);
      f.prepped = 0;
    } else {
      edge(y, x.unit);
      if (prep) {
        snap_save(y, own);
        f.prepped = 1;
      }
      return;
    }
    // sampled even when not skipping: whether skipping would pay
    const uint64_t t0 = sample ? now_ns() : 0;
    snap_save(y, own);
    const uint64_t t1 = sample ? now_ns() : 0;
    edge(y, x.unit);
    const uint64_t t2 = sample ? now_ns() : 0;
    f.quiet = unchanged(y, own);
    if (sample) {  // idle: the next edge would be skipped if its inputs stay
      ++f.n; ++f.real; f.idle += f.quiet && !touched;
      f.ns_eval += t2 - t1;
      f.ns_snap += (t1 - t0) + (now_ns() - t2);
    }
  }

  // Per instance that may skip its edge: skip if, over the sampled cycles
  // since the last decision, the edges skipped or skippable (q) save more
  // than the copies and compares of the others cost.
  // True if a decision changed (the links into it then compare or not:
  // the programs are rebuilt).
  bool decide_skips() {
    bool changed = false;
    for (uint32_t i = 0; i < kNumUnits; ++i) {
      if (!u[i].shadow) continue;
      auto& f = dirty[i];
      if (f.n >= 8 && f.real > 0) {
        const double q = double(f.idle) / f.n;
        const double te = double(f.ns_eval) / f.real, ts = double(f.ns_snap) / f.real;
        const uint8_t on = q * te > (1.0 - q) * ts;
        if (on != f.skip) {
          changed = true;
          f.skip = on;
          f.quiet = 0;  // its touched flag starts now: one edge evaluated first
          f.touched = 1;
          f.prepped = 0;
        }
      }
      f.n_all += f.n; f.idle_all += f.idle;
      f.n = f.real = f.idle = 0;
      f.ns_eval = f.ns_snap = 0;
    }
    return changed;
  }

  static bool decide_at(uint64_t c) { return c >= 1024 && (c % 65536 == 0 || (c & (c - 1)) == 0); }

  // Per arcilator instance with an edge without its Mealy outputs (eedge),
  // other than the top: lazy if, over the sampled combinational phases since
  // the last decision, at least kLazyHit of them found an input of it changed
  // (its first item would evaluate it anyway, and then its edge computing its
  // Mealy outputs is wasted). Below that, the edge computing them costs less
  // than the evaluations forced in the phases that would not evaluate it.
  static constexpr double kLazyHit = 0.9;
  void decide_lazy() {
    for (uint32_t i = 1; i < kNumUnits; ++i) {
      auto& f = dirty[i];
      if (!u[i].eedge || edgeless[i]) continue;
      if (f.n_ph >= 8) f.lazy = double(f.n_hit) >= kLazyHit * f.n_ph;
      f.n_ph_all += f.n_ph; f.n_hit_all += f.n_hit;
      f.n_ph = f.n_hit = 0;
    }
  }

  void run_edge(uint32_t t, uint64_t c, bool sample) {
    auto& p = prog[t];
    const uint64_t te = sample ? now_ns() : 0;
    if (sample) {
      const bool probe = (c % 1024) == 0;
      for (const auto& x : p.ticks) {
        const uint64_t t0 = now_ns();
        tick(x, true, probe, false);
        const uint64_t dt = now_ns() - t0;
        if (x.unit != ~0u) {
          tick_ns[x.unit] += dt;
        } else {
          for (uint32_t i = 0; i < kNumUnits; ++i)  // a range's time over its instances
            if (kUnits[i].kind == 1 && kUnits[i].index == x.batch && kUnits[i].inst >= x.lo && kUnits[i].inst < x.hi)
              tick_ns[i] += dt / (x.hi - x.lo);
        }
      }
      p.sample = true;  // and the next phase's evaluations
      p.ns_edge += now_ns() - te;
    } else {
      const bool prep = (c + 1) % 1024 == 0;
      for (const auto& x : p.ticks) tick(x, false, false, prep);
    }
    for (uint32_t i : p.units)
      if (!edgeless[i]) {
        dirty[i].v = 0;  // its outputs recomputed by its edge, a lazy one's Mealy outputs by its first item
        dirty[i].force = dirty[i].lazy;
      }
    ticked[t].v.store(c, std::memory_order_release);
    if (sample) {
      const uint64_t t1 = now_ns();
      pull(p.moore, c, ticked.get());
      p.ns_moore += now_ns() - t1;
    } else {
      pull(p.moore, c, ticked.get());
    }
  }

  // Thread t > 0: every phase in order (epoch, kinds).
  void worker(uint32_t t, uint64_t p0, uint64_t c, uint64_t s) {
    pin(t);
    for (uint64_t p = p0 + 1;; ++p) {
      if (!wait_for(epoch, p, &stop)) return;
      if ((kinds[p % 8] & kEdge) == 0) {
        run_comb(t, ++s, kinds[p % 8] & kInputs);
        combed[t].v.store(s, std::memory_order_release);
      } else {
        run_edge(t, c, sample_cycle(c));
        ++c;
      }
    }
  }

  // Starts phase `kind` on the other threads.
  void start_phase(uint8_t kind) {
    ++phase;
    kinds[phase % 8] = kind;
    epoch.v.store(phase, std::memory_order_release);
  }

  bool sample_cycle(uint64_t c) const {
    return (profile || skipping || !calibrate.empty() || act_mode == 1) && (c % 64) == 0;
  }

  // Thread t on its own CPU (find_cpus' order).
  void pin(uint32_t t) {
    if (cpus.empty()) return;
    cpu_set_t set;
    CPU_ZERO(&set);
    CPU_SET(cpus[t % cpus.size()], &set);
    pthread_setaffinity_np(pthread_self(), sizeof(set), &set);
  }

  // A CPU list (a,b-c), appended to out.
  static void parse_cpus(const char* l, std::vector<int>& out) {
    for (const char* p = l; *p;) {
      char* e;
      const long a = strtol(p, &e, 10);
      if (e == p) break;
      long b = a;
      if (*e == '-') b = strtol(e + 1, &e, 10);
      for (long c = a; c <= b && c < CPU_SETSIZE; ++c) if (c >= 0) out.push_back(int(c));
      p = (*e == ',') ? e + 1 : e;
    }
  }

  // FOLDSIM_CPU_CPUS (a list, ranges a-b), else the allowed CPUs in the
  // order below.
  void find_cpus() {
    if (const char* l = knob("CPUS")) {
      parse_cpus(l, cpus);
      if (!cpus.empty()) return;
    }
    cpu_set_t set;
    if (sched_getaffinity(0, sizeof(set), &set) != 0) return;
    // (L3 domain, SMT rank, cpu): threads stay within one last-level cache as
    // long as it has CPUs, physical cores before their siblings; a link
    // between L3 domains costs far more than one within.
    auto first_of = [](int c, const char* file) {
      std::string path = "/sys/devices/system/cpu/cpu" + std::to_string(c) + "/" + file;
      int v = c;
      if (FILE* f = fopen(path.c_str(), "r")) {
        if (fscanf(f, "%d", &v) != 1) v = c;
        fclose(f);
      }
      return v;
    };
    std::vector<std::tuple<int, int, int>> order;
    for (int c = 0; c < CPU_SETSIZE; ++c) {
      if (!CPU_ISSET(c, &set)) continue;
      order.emplace_back(first_of(c, "cache/index3/shared_cpu_list"),
                         first_of(c, "topology/thread_siblings_list") == c ? 0 : 1, c);
    }
    std::sort(order.begin(), order.end());
    for (const auto& x : order) cpus.push_back(std::get<2>(x));
  }

  void keep_times() {
    ns_edge.resize(T, 0); ns_moore.resize(T, 0); ns_comb.resize(T, 0);
    for (uint32_t t = 0; t < T; ++t) {
      ns_edge[t] += prog[t].ns_edge; ns_moore[t] += prog[t].ns_moore; ns_comb[t] += prog[t].ns_comb;
    }
  }

  // (the phase, cycle and phase count a worker starts from are taken here,
  // not when it runs: the environment may start a phase before then)
  // The calling thread (the environment's, not pinned) kept off the
  // workers' cores: the scheduler may otherwise put it on a worker's SMT
  // sibling, and the two then share one core every cycle (LargeBoom, 4
  // threads: one run in four to eight 25 to 60 % slower, at random). Its
  // allowed CPUs are restricted, not reduced to one, as the threads it starts
  // later inherit them (a runtime's polling thread): those of no worker's
  // core, else those of no worker, else left as they are. A set is taken
  // only if it has two CPUs or more: on one, the calling thread and a busy
  // thread it starts would share it.
  void keep_caller_off_workers() {
    if (cpus.empty() || T < 2) return;
    cpu_set_t allowed;
    if (sched_getaffinity(0, sizeof(allowed), &allowed) != 0) return;
    cpu_set_t no_core = allowed, no_cpu = allowed;
    for (uint32_t t = 1; t < T; ++t) {
      const int w = cpus[t % cpus.size()];
      CPU_CLR(w, &no_cpu);
      CPU_CLR(w, &no_core);
      std::vector<int> sib;
      const std::string path = "/sys/devices/system/cpu/cpu" + std::to_string(w) + "/topology/thread_siblings_list";
      if (FILE* f = fopen(path.c_str(), "r")) {
        char buf[256];
        if (fgets(buf, sizeof buf, f)) parse_cpus(buf, sib);
        fclose(f);
      }
      for (int s : sib) CPU_CLR(s, &no_core);
    }
    if (CPU_COUNT(&no_core) >= 2) pthread_setaffinity_np(pthread_self(), sizeof(no_core), &no_core);
    else if (CPU_COUNT(&no_cpu) >= 2) pthread_setaffinity_np(pthread_self(), sizeof(no_cpu), &no_cpu);
  }

  void start_threads() {
    keep_caller_off_workers();
    for (uint32_t t = 1; t < T; ++t)
      workers.emplace_back([this, t, p = phase, c = cycle, s = comb_seq] { worker(t, p, c, s); });
  }

  void stop_threads() {
    stop.v.store(1, std::memory_order_release);
    for (auto& w : workers) w.join();
    workers.clear();
    stop.v.store(0, std::memory_order_relaxed);
  }
};

fscpu_engine::fscpu_engine() : impl_(new impl_t) {
  auto& m = *impl_;
  size_t total = 0;
  std::vector<size_t> off(kNumUnits), boff(kNumBatches);
  for (uint32_t i = 0; i < kNumUnits; ++i) {
    off[i] = total;
    if (kUnits[i].kind == 0)
      total += (std::max(kModels[kUnits[i].index].bytes, kModels[kUnits[i].index].abytes) + 63) / 64 * 64;
  }
  for (uint32_t b = 0; b < kNumBatches; ++b) {
    boff[b] = total;
    total += (kBatches[b].bytes(kBatches[b].n) + 63) / 64 * 64;
  }
  // 64 bytes of slack: a word read from an arcilator port near the end
  m.arena = static_cast<uint8_t*>(aligned_alloc(64, total + 64));
  memset(m.arena, 0, total + 64);
  for (uint32_t b = 0; b < kNumBatches; ++b) {
    m.bst.push_back(m.arena + boff[b]);
    kBatches[b].init(m.bst[b], kBatches[b].n);
  }
  m.u.resize(kNumUnits);
  // FOLDSIM_CPU_COMB_FN=0: the eval function in the combinational phase too
  const bool comb_fn = knob_u64("COMB_FN", 1) != 0;
  for (uint32_t i = 0; i < kNumUnits; ++i) {
    const auto& x = kUnits[i];
    if (x.kind == 0) {
      const auto& md = kModels[x.index];
      m.u[i] = {m.arena + off[i], md.eval, nullptr, comb_fn && md.comb ? md.comb : md.eval,
                comb_fn && md.comb ? md.edge : nullptr, 0, md.prev, nullptr, md.bytes};
      if (md.initial) md.initial(m.u[i].st);
      if (md.clk >= 0) m.u[i].st[md.clk] = 1;
      if (md.prev >= 0) m.u[i].st[md.prev] = 1;
    } else {
      m.u[i] = {m.bst[x.index], nullptr, kBatches[x.index].comb, nullptr, nullptr, x.inst, -1, nullptr, 0};
    }
  }
  m.dirty.resize(kNumUnits);
  // The constant bits of ports whose other bits are segments.
  for (uint32_t i = 0; i < kNumConsts; ++i) {
    const auto& c = kConsts[i];
    uint8_t v[8];
    memcpy(v, &c.value, 8);
    copy_bits(m.port_word(c.unit, c.port, c.bit / 64), v, 0, c.bit % 64, c.bits);
  }
  // A module without a previous clock state in its arcilator state has no clocked state (main() checked):
  // with no side effect either, its edge (an arcilator evaluation, a batched tick) would only recompute
  // what its inputs already gave. (A dead instance has no edge either.)
  m.edgeless.assign(kNumUnits, 0);
  for (uint32_t i = 0; i < kNumUnits; ++i)
    if (kDead[i] || (kUnits[i].kind == 0 ? kModels[kUnits[i].index].prev < 0 && kModels[kUnits[i].index].pure
                                         : kBatches[kUnits[i].index].stateless && kBatches[kUnits[i].index].pure)) {
      m.edgeless[i] = 1;
      ++m.n_edgeless;
    }
  // The initial values settled: every instance's outputs from its initial
  // state, to a fixed point.
  std::vector<rlink_t> all;
  std::vector<slink_t> sall;
  for (uint32_t l = 0; l < kNumLinks; ++l) {
    if (kLinks[l].seg) m.resolve_seg(l, sall);
    else m.resolve(l, all);
  }
  for (uint32_t round = 0;; ++round) {
    for (uint32_t i = 0; i < kNumUnits; ++i)
      if (kUnits[i].kind == 0) m.u[i].eval(m.u[i].st);
    for (uint32_t b = 0; b < kNumBatches; ++b) kBatches[b].comb(m.bst[b], 0, kBatches[b].n);
    bool changed = false;
    for (const auto& k : all) changed |= copy_link_changed(k);
    for (const auto& k : sall) changed |= copy_bits(k.d, k.s, k.sb, k.db, k.n);
    if (!changed) break;
    if (round > kNumLevels + 2) {
      fprintf(stderr, "foldsim-cpu: the initial state does not settle\n");
      abort();
    }
  }

  m.T = uint32_t(std::max<uint64_t>(1, std::min<uint64_t>(knob_u64("THREADS", 1), kNumUnits)));
  m.profile = knob_u64("PROFILE", 0) != 0;
  // FOLDSIM_CPU_ACTIVITY: 0 the plain objects only, 1 (default) per instance
  // as step_activity decides, 2 the activity object wherever there is one
  m.act.resize(kNumUnits);
  m.act_mode = knob_u64("ACTIVITY", 1);
  bool any_act = false;
  for (uint32_t i = 1; i < kNumUnits; ++i) {
    const auto& x = kUnits[i];
    if (x.kind != 0 || !kModels[x.index].aeval || m.edgeless[i] || m.act_mode == 0) continue;
    const auto& md = kModels[x.index];
    auto& a = m.act[i];
    a.eval[0] = m.u[i].eval;
    a.ceval[0] = m.u[i].ceval;
    a.eedge = m.u[i].eedge;
    a.eval[1] = md.aeval;
    a.ceval[1] = comb_fn && md.acomb ? md.acomb : md.aeval;
    a.flo = md.flo;
    a.fhi = md.fhi;
    any_act = true;
  }
  if (!any_act) m.act_mode = 0;
  // FOLDSIM_CPU_LAZY: 0 never lazy, 1 (default) as decide_lazy decides, 2 every instance that can be from the start
  m.lazy_mode = knob_u64("LAZY", 1);
  // FOLDSIM_CPU_ORDER=unit: a thread ticks its instances in unit (depth-first) order, not class by class
  if (const char* o = knob("ORDER")) m.order_class = strcmp(o, "unit") != 0;
  if (m.lazy_mode == 2)
    for (uint32_t i = 1; i < kNumUnits; ++i) m.dirty[i].lazy = m.u[i].eedge && !m.edgeless[i];
  if (m.act_mode == 2)
    for (uint32_t i = 1; i < kNumUnits; ++i)
      if (m.act[i].eval[1]) {
        m.set_act(i, 1);
        m.act[i].choice = 1;
      }
  // Edge skipping: an instance other than the top (the environment writes its
  // inputs) whose edge has no side effect, skipping from the start; a
  // batched instance if its class's instances have states of their own
  // (strided: instance i's the bytes(1) bytes at i * bytes(1)). An edge
  // whose only effects are DPI calls without a clock (edge_pure) is one:
  // SV makes such a call when its arguments change, never on an edge with
  // the inputs and state of the last one, which changed nothing;
  // FOLDSIM_CPU_SKIP_CALLS=0 skips only the edges without any call.
  // An instance whose snapshot is over FOLDSIM_CPU_SKIP_MAX_BYTES (a large
  // memory with no write flag: a harness's main memory) does not: the copy
  // and compare of its state, even on the sampled cycles that only find
  // out, would cost more than its edges.
  m.skipping = knob_u64("SKIP", 1) != 0;
  const bool skip_calls = knob_u64("SKIP_CALLS", 1) != 0;
  // FOLDSIM_CPU_SNAP_MEMORIES=1: an instance's snapshot is its whole state,
  // its memories included (else, if its class has the memory-write flag,
  // the state outside them and the flag)
  const bool snap_memories = knob_u64("SNAP_MEMORIES", 0) != 0;
  if (m.skipping) {
    const uint64_t max_bytes = knob_u64("SKIP_MAX_BYTES", uint64_t(1) << 20);
    for (uint32_t i = 1; i < kNumUnits; ++i) {
      const auto& x = kUnits[i];
      if (m.edgeless[i]) continue;
      const bool ok = x.kind == 0 ? (skip_calls ? kModels[x.index].edge_pure : kModels[x.index].pure)
                                  : (skip_calls ? kBatches[x.index].edge_pure : kBatches[x.index].pure);
      if (x.kind == 1 && ok && kBatches[x.index].strided)
        m.u[i].bytes = uint32_t(kBatches[x.index].bytes(1));
      if (x.kind == 0 ? ok : m.u[i].bytes != 0) {
        m.snap_layout(i, snap_memories);
        if (m.u[i].snap > max_bytes)
          continue;
        m.u[i].shadow = static_cast<uint8_t*>(aligned_alloc(64, (m.u[i].snap + 63) / 64 * 64 + 64));
        m.dirty[i].skip = 1;
      }
    }
  }
  if (m.T > 1) {
    // FOLDSIM_CPU_CALIBRATE: the cycles to repartition at, by the costs
    // sampled until then (every 64th cycle); 0: never.
    const char* cal = knob("CALIBRATE");
    std::string s = cal ? cal : "4096,65536,1048576";
    for (size_t p = 0; p < s.size();) {
      const uint64_t v = strtoull(s.c_str() + p, nullptr, 0);
      if (v) m.calibrate.push_back(v);
      p = s.find(',', p);
      if (p == std::string::npos) break;
      ++p;
    }
    std::sort(m.calibrate.begin(), m.calibrate.end());
    if (knob_u64("PIN", 1)) m.find_cpus();
  }
  m.tick_ns.assign(kNumUnits, 0);
  m.comb_ns.assign(kNumUnits, 0);
  m.comb_n.assign(kNumUnits, 0);
  m.done.reset(new stamp_t[std::max(1u, kNumItems)]);
  m.ticked.reset(new stamp_t[m.T]);
  m.combed.reset(new stamp_t[m.T]);
  if (const char* pk = knob("PARTITION"))
    m.place_knob = !strcmp(pk, "tree") ? impl_t::kTree : !strcmp(pk, "cost") ? impl_t::kCost : impl_t::kAuto;
  m.place = m.place_knob == impl_t::kTree ? impl_t::kTree : impl_t::kCost;
  m.partition(m.place, m.costs());
  m.build_programs();
  // The calling thread (thread 0) is the environment's: it keeps the CPUs it
  // may run on, and so do the threads it starts later (a simulator's runtime
  // may start its own). Only the workers are pinned, to the CPUs after the
  // first in find_cpus' order.
  if (m.T > 1) m.start_threads();
}

fscpu_engine::~fscpu_engine() {
  auto& m = *impl_;
  if (m.T > 1) m.stop_threads();
  if (m.profile && m.samples) {
    m.keep_times();
    fprintf(stderr, "foldsim-cpu: per thread, ns per sampled cycle: planned load, its ticks, its copies after "
            "them (waits included), its combinational phase (waits included)\n");
    for (uint32_t t = 0; t < m.T; ++t) {
      size_t copies = m.prog[t].start.size() + m.prog[t].moore.size();
      for (const auto& x : m.prog[t].pulls) copies += x.size();
      fprintf(stderr, "  t%-2u %9.0f %9.0f %9.0f %9.0f  (%zu copies a cycle)\n", t, m.planned[t],
              double(m.ns_edge[t]) / m.samples, double(m.ns_moore[t]) / m.samples, double(m.ns_comb[t]) / m.samples,
              copies);
    }
    fprintf(stderr, "foldsim-cpu: profile over %lu sampled cycles: the environment %.0f ns per cycle; per "
            "unit, its thread, edge ns, combinational evaluations per cycle, ns per combinational evaluation, "
            "module:\n", (unsigned long)m.samples, double(m.host_ns) / m.samples);
    for (uint32_t i = 0; i < kNumUnits; ++i)
      fprintf(stderr, "  t%-2u %9.0f %6.2f %9.0f  u%-4u %s\n", m.owner[i], double(m.tick_ns[i]) / m.samples,
              double(m.comb_n[i]) / m.samples, m.comb_n[i] ? double(m.comb_ns[i]) / m.comb_n[i] : 0.0, i,
              kUnitModule[i]);
    fprintf(stderr, "foldsim-cpu: edges skipped, per instance that may skip: the fraction of its edges that "
            "changed nothing or were skipped (sampled), skipped, skipping at the end:\n");
    for (uint32_t i = 0; i < kNumUnits; ++i) {
      const auto& f = m.dirty[i];
      if (!m.u[i].shadow) continue;
      const uint64_t n = f.n_all + f.n, idle = f.idle_all + f.idle;
      fprintf(stderr, "  u%-4u %6.3f %6.3f %s  %s\n", i, n ? double(idle) / n : 0.0,
              double(f.skips.load()) / std::max<uint64_t>(1, m.cycle - 1), f.skip ? "yes" : "no ", kUnitModule[i]);
    }
  }
  // FOLDSIM_CPU_ACTIVITY_PROFILE=FILE (a build with FOLDSIM_CPU_ACTIVITY_STATS):
  // per activity model, each region's executions per cycle over its instances
  // (lines `<model> <region> <rate>`), the profile arcilator
  // --activity-profile takes (FOLDSIM_CPU_ACTIVITY_PROFILE at build).
  if (const char* pf = knob("ACTIVITY_PROFILE"); pf && kNumActStats && m.cycle > 1) {
    if (FILE* f = fopen(pf, "w")) {
      for (uint32_t s = 0; s < kNumActStats; ++s) {
        const auto& S = kActStats[s];
        std::vector<double> runs(S.nr, 0.0);
        uint64_t n = 0;
        for (uint32_t i = 1; i < kNumUnits; ++i) {
          if (kUnits[i].kind != 0 || kUnits[i].index != S.model) continue;
          ++n;
          for (uint32_t k = 0; k < S.nr; ++k) {
            uint64_t v;
            memcpy(&v, m.u[i].st + S.r[2 * k], 8);
            runs[k] += double(v);
          }
        }
        for (uint32_t k = 0; k < S.nr && n; ++k)
          fprintf(f, "%s %u %.4f\n", S.sym, S.rid[k], runs[k] / (double(n) * double(m.cycle - 1)));
      }
      fclose(f);
    }
  }
  if (m.profile && m.act_mode != 0) {
    fprintf(stderr, "foldsim-cpu: activity-driven evaluation, per instance with an activity object: ns per sampled "
            "cycle with its plain object and with its activity object (the last decision's; -1 none), its choices "
            "changed, its tests of the other object, its object at the end:\n");
    for (uint32_t i = 1; i < kNumUnits; ++i) {
      const auto& a = m.act[i];
      if (!a.eval[1]) continue;
      fprintf(stderr, "  u%-4u %9.0f %9.0f %6llu %7llu %s  %s\n", i, a.cost[0], a.cost[1],
              (unsigned long long)a.n_switch, (unsigned long long)a.n_tests,
              a.choice ? "activity" : "plain   ", kUnitModule[i]);
    }
    // With the counters (FOLDSIM_CPU_ACTIVITY_STATS at build): per instance
    // its activity evaluations, the fraction of its regions' operations they
    // ran, and its most frequent changes (per evaluation, flags cleared).
    for (uint32_t s = 0; s < kNumActStats; ++s) {
      const auto& S = kActStats[s];
      for (uint32_t i = 1; i < kNumUnits; ++i) {
        if (kUnits[i].kind != 0 || kUnits[i].index != S.model || !m.act[i].eval[1]) continue;
        auto rd = [&](uint32_t off) { uint64_t v; memcpy(&v, m.u[i].st + off, 8); return v; };
        const uint64_t e = rd(S.evals);
        double ops = 0, all = 0, runs = 0;
        for (uint32_t k = 0; k < S.nr; ++k) {
          const double n = double(rd(S.r[2 * k]));
          ops += n * S.r[2 * k + 1];
          all += double(S.r[2 * k + 1]);
          runs += n;
        }
        fprintf(stderr, "foldsim-cpu: activity counters u%u (%s): %llu evaluations, %u regions (%.0f ops), per "
                "evaluation %.1f regions and %.3f of their ops run\n", i, kUnitModule[i], (unsigned long long)e,
                S.nr, all, e ? runs / e : 0.0, e && all ? ops / (all * e) : 0.0);
        std::vector<std::pair<double, uint32_t>> big;
        for (uint32_t k = 0; k < S.nr; ++k) big.push_back({double(rd(S.r[2 * k])) * S.r[2 * k + 1], k});
        std::sort(big.begin(), big.end(), [](auto& a, auto& b) { return a.first > b.first; });
        for (size_t k = 0; k < big.size() && k < 8 && big[k].first > 0; ++k)
          fprintf(stderr, "    region %u: %u ops, run %.3f /eval\n", big[k].second, S.r[2 * big[k].second + 1],
                  e ? double(rd(S.r[2 * big[k].second])) / e : 0.0);
        std::vector<std::pair<uint64_t, uint32_t>> top;
        for (uint32_t k = 0; k < S.nc; ++k) top.push_back({rd(S.c[2 * k]), k});
        std::sort(top.begin(), top.end(), [](auto& a, auto& b) { return a.first > b.first; });
        for (size_t k = 0; k < top.size() && k < 8 && top[k].first; ++k)
          fprintf(stderr, "    %.3f /eval, %u flags: %s\n", e ? double(top[k].first) / e : 0.0,
                  S.c[2 * top[k].second + 1], S.cname[top[k].second]);
      }
    }
  }
  if (m.profile && m.lazy_mode != 0) {
    fprintf(stderr, "foldsim-cpu: lazy Mealy outputs, per instance with an edge without them: the fraction of its "
            "sampled combinational phases with an input of it changed, lazy at the end:\n");
    for (uint32_t i = 1; i < kNumUnits; ++i) {
      const auto& f = m.dirty[i];
      if (!m.u[i].eedge || m.edgeless[i]) continue;
      const uint64_t n = f.n_ph_all + f.n_ph, h = f.n_hit_all + f.n_hit;
      fprintf(stderr, "  u%-4u %6.3f %s  %s\n", i, n ? double(h) / n : 0.0, f.lazy ? "yes" : "no ", kUnitModule[i]);
    }
  }
  for (auto& x : m.u) free(x.shadow);
  free(m.arena);
  delete impl_;
}

uint8_t* fscpu_engine::top() { return impl_->u[0].st; }

uint8_t* fscpu_engine::state(uint32_t unit) {
  return unit < kNumUnits && kUnits[unit].kind == 0 ? impl_->u[unit].st : nullptr;
}

uint64_t fscpu_engine::comb_evals() const {
  uint64_t n = 0;
  for (const auto& p : impl_->prog) n += p.comb_evals;
  return n;
}

uint32_t fscpu_engine::threads() const { return impl_->T; }

const char* fscpu_engine::placement() const {
  const auto& m = *impl_;
  static thread_local std::string s;
  s = m.T == 1 ? "one thread" : m.place_knob == impl_t::kTree ? "tree" : m.place_knob == impl_t::kCost ? "cost"
      : "auto: " + (m.place_log.empty() ? std::string("cost (no trial)") : m.place_log);
  return s.c_str();
}

uint64_t fscpu_engine::edge_evals() const {
  uint64_t skipped = 0;
  for (const auto& f : impl_->dirty) skipped += f.skips.load(std::memory_order_relaxed);
  return (impl_->cycle - 1) * (kNumUnits - impl_->n_edgeless) - skipped;
}

// The edge, then its combinational phase, the top's inputs unchanged between.
uint32_t fscpu_engine::edge_settle() {
  impl_->fuse = true;
  this->edge();
  return this->settle(false);
}

// The combinational phase: every thread's items, level by level. A cycle
// may have more than one (the environment changed the top's inputs after
// one): each settles the outputs again from the inputs as they are.
uint32_t fscpu_engine::settle(bool inputs) {
  auto& m = *impl_;
  const uint64_t n = m.prog[0].comb_evals;
  // after a sampled edge; a gap longer than a cycle is the environment idle
  if (m.host_mark) m.host_ns += std::min<uint64_t>(now_ns() - m.host_mark, 20000);
  m.host_mark = 0;
  // a second phase of the cycle starts once every thread is done with the
  // first: its evaluations rewrite the outputs the others copy
  if (m.T > 1 && m.settled)
    for (uint32_t t = 1; t < m.T; ++t) wait_for(m.combed[t], m.comb_seq);
  const uint64_t s = ++m.comb_seq;
  if (m.T > 1 && !m.prestarted) m.start_phase(inputs ? impl_t::kComb | impl_t::kInputs : impl_t::kComb);
  m.prestarted = false;
  const bool sampled = m.prog[0].sample;
  m.run_comb(0, s, inputs);
  m.combed[0].v.store(s, std::memory_order_release);
  m.settled = true;
  if (sampled) m.host_mark = now_ns();
  return uint32_t(m.prog[0].comb_evals - n);
}

// The rising edge: once every thread has copied its inputs, every instance
// ticks, then the links from the Moore outputs are copied. The inputs are
// settled first if no combinational phase did since the last edge.
void fscpu_engine::edge() {
  auto& m = *impl_;
  if (!m.settled) this->settle();
  const uint64_t c = m.cycle;
  const bool sample = m.sample_cycle(c);
  if (m.host_mark) m.host_ns += std::min<uint64_t>(now_ns() - m.host_mark, 20000);  // after a sampled phase
  m.host_mark = 0;
  if (m.T > 1) {
    for (uint32_t t = 1; t < m.T; ++t) wait_for(m.combed[t], m.comb_seq);
    if (!m.calibrate.empty() && c >= m.calibrate.front()) {
      // every thread waits for this edge: repartition by the costs sampled
      m.calibrate.erase(m.calibrate.begin());
      const uint64_t evals = this->comb_evals();
      m.keep_times();
      m.recalibrate(c);
      m.prog[0].comb_evals = evals;
    } else if (m.trial.on && c >= m.trial.next) {
      const uint64_t evals = this->comb_evals();
      m.keep_times();
      m.trial_step(c);
      m.prog[0].comb_evals = evals;
    }
  }
  // every thread waits for this edge: the first edge copied every link, so
  // from now on a Moore link whose source's edge changed nothing is not copied
  if (m.skipping && !m.gates_on && c >= 1) {
    const uint64_t evals = this->comb_evals();
    m.keep_times();
    m.gates_on = true;
    m.build_programs();
    m.prog[0].comb_evals = evals;
  }
  if (m.act_mode == 1 && c >= m.kActStart && ((c % 64) == 64 - m.kActWarm || (c % 64) == 1)) m.step_activity(c);
  if (m.lazy_mode == 1 && m.decide_at(c)) m.decide_lazy();
  if (m.skipping && m.decide_at(c) && m.decide_skips()) {
    const uint64_t t0 = now_ns();
    const uint64_t evals = this->comb_evals();
    m.keep_times();
    m.build_programs();
    m.prog[0].comb_evals = evals;
    m.trial.excluded += now_ns() - t0;  // not the placement's time
  }
  if (m.T > 1) {
    m.start_phase(impl_t::kEdge);
    // edge_settle(): the other threads go on to the combinational phase as
    // soon as they are done with the edge (their copies wait for what they
    // need), not when this thread is
    if (m.fuse) {
      m.start_phase(impl_t::kComb);  // the inputs as they were
      m.prestarted = true;
    }
  }
  m.fuse = false;
  if (sample) ++m.samples;
  m.run_edge(0, c, sample);
  if (sample) m.host_mark = now_ns();
  ++m.cycle;
  m.settled = false;
}
'''


def pre_digest(d):
    """A unit's pre.mlir digest, which an activity profile's lines carry."""
    return hashlib.sha256(open(os.path.join(d, 'pre.mlir'), 'rb').read()).hexdigest()[:16]


ENGINE_CLASS = [
    'class fscpu_engine {\npublic:\n  fscpu_engine();\n  ~fscpu_engine();',
    '  uint8_t* top();         // the top instance\'s state: its ports at fscpu_top_ports\' offsets',
    '  // the combinational phase; returns the evaluations it took on this thread. inputs false: the top\'s',
    '  // inputs unchanged since the last phase (the links from them are not copied, the top is evaluated only',
    '  // if a link into it changed)',
    '  uint32_t settle(bool inputs = true);',
    '  uint8_t* state(uint32_t unit);  // an instance\'s arcilator state (nullptr: batched, or no such unit)',
    '  void edge();            // the rising edge: every instance\'s registers, then the links',
    '  uint32_t edge_settle(); // edge() then settle(false), the top\'s inputs unchanged between (one phase less to wait for)',
    '  uint64_t comb_evals() const;  // the combinational evaluations so far, on all threads',
    '  uint64_t edge_evals() const;  // the edge evaluations so far (those skipped not counted)',
    '  uint32_t threads() const;     // the threads it runs on (FOLDSIM_CPU_THREADS)',
    '  const char* placement() const;  // the placement of the instances on the threads (FOLDSIM_CPU_PARTITION)',
    'private:\n  struct impl_t;\n  impl_t* impl_;\n};\n']

# Two forms (--batch-span-1t): the engine of each in a namespace of its own,
# and fscpu_engine the one FOLDSIM_CPU_THREADS asks for, made at start.
ENGINE_FORMS_CPP = r'''
// The engine of the form for the thread count: the one-thread form's blocks
// hold as many instances as their lanes allow; on several threads, the
// blocks a placement may put on threads of their own (--batch-span).
struct fscpu_engine::impl_t {
  fscpu_1t::fscpu_engine* s = nullptr;
  fscpu_mt::fscpu_engine* m = nullptr;
};
fscpu_engine::fscpu_engine() : impl_(new impl_t) {
  if (fscpu_1t::knob_u64("THREADS", 1) > 1) impl_->m = new fscpu_mt::fscpu_engine;
  else impl_->s = new fscpu_1t::fscpu_engine;
}
fscpu_engine::~fscpu_engine() {
  delete impl_->s;
  delete impl_->m;
  delete impl_;
}
#define FSCPU_FORM(call) (impl_->s ? impl_->s->call : impl_->m->call)
uint8_t* fscpu_engine::top() { return FSCPU_FORM(top()); }
uint32_t fscpu_engine::settle(bool inputs) { return FSCPU_FORM(settle(inputs)); }
uint8_t* fscpu_engine::state(uint32_t unit) { return FSCPU_FORM(state(unit)); }
void fscpu_engine::edge() { FSCPU_FORM(edge()); }
uint32_t fscpu_engine::edge_settle() { return FSCPU_FORM(edge_settle()); }
uint64_t fscpu_engine::comb_evals() const { return FSCPU_FORM(comb_evals()); }
uint64_t fscpu_engine::edge_evals() const { return FSCPU_FORM(edge_evals()); }
uint32_t fscpu_engine::threads() const { return FSCPU_FORM(threads()); }
const char* fscpu_engine::placement() const { return FSCPU_FORM(placement()); }
#undef FSCPU_FORM
'''


def emit_engine(a, order, uid, units, layout, lk, top_ports, sched, consts=(), dead=(), nspace=None, header=True,
                header_batched=()):
    """engine.cpp's source (returned), and fscpu_engine.h (header). nspace:
    the engine as namespace nspace's fscpu_engine (one of two forms); a batched
    class's symbols are fscpu_b<k><sym>_* (batch.json's sym, else ''). The
    header leaves out the memories of the classes in header_batched too
    (batched in the other form)."""
    o = []
    w = o.append
    w('// Generated by foldsim-cpu: the target as compiled modules, their instances\' state and links.')
    w('#include "fscpu_engine.h"')
    w('#include <algorithm>\n#include <atomic>\n#include <chrono>\n#include <cstddef>\n#include <cstdint>\n'
      '#include <cmath>\n#include <cstdio>\n#include <cstdlib>\n#include <cstring>\n#include <memory>\n#include <string>\n'
      '#include <thread>\n#include <tuple>\n#include <unordered_map>\n#include <vector>\n#include <pthread.h>\n#include <sched.h>\n')
    if nspace:
        w(f'namespace {nspace} {{')
        o.extend(ENGINE_CLASS)
    arcs = [n for n in order if 'batch' not in layout[n]]
    batches = [n for n in order if 'batch' in layout[n]]
    for n in arcs:
        w(f'extern "C" void fscpu_u{uid[n]}_eval(void*);')
        for v in ('comb', 'edge'):
            if layout[n].get('variants', {}).get(v):
                w(f'extern "C" void fscpu_u{uid[n]}_{v}(void*);')
        if layout[n]['initial']:
            w(f'extern "C" void {layout[n]["initial"]}(void*);')
        if layout[n].get('act'):
            w(f'extern "C" void fscpu_u{uid[n]}a_eval(void*);')
            if layout[n]['act'].get('comb'):
                w(f'extern "C" void fscpu_u{uid[n]}a_comb(void*);')
    def bsym(n):
        return f'{uid[n]}{layout[n]["batch"].get("sym", "")}'
    for n in batches:
        k = bsym(n)
        w(f'extern "C" size_t fscpu_b{k}_bytes(uint32_t);')
        w(f'extern "C" void fscpu_b{k}_init(void*, uint32_t);')
        w(f'extern "C" void fscpu_b{k}_tick(void*, uint32_t, uint32_t);')
        w(f'extern "C" void fscpu_b{k}_comb(void*, uint32_t, uint32_t);')
        w(f'extern "C" uint64_t* fscpu_b{k}_port(void*, uint32_t, uint32_t, uint32_t);')
    # Per model or batched class, the bytes an instance's snapshot covers (fsim's edge skipping): its state
    # outside its memories, as (offset, length) segments, if it has memories and the flag that says an edge
    # wrote one (foldsim-mem-write-flag); else none (the whole state).
    segs = []

    def snap_segments(nbytes, mems, flagged):
        if not mems or not flagged:
            return 0, 0, nbytes
        out, at = [], 0
        for off, ln in sorted(mems):
            if off > at:
                out.append((at, off - at))
            at = max(at, off + ln)
        if at < nbytes:
            out.append((at, nbytes - at))
        first = len(segs) // 2
        for x in out:
            segs.extend(x)
        return first, len(out), sum(ln for _, ln in out)
    w('\nnamespace {')
    w('// comb: its combinational phase\'s evaluation (its Mealy outputs only), edge: its edge without its outputs')
    w('// Mealy in all their bits (foldsim_cpu.py add_eval_variant), or null;')
    w('// pure: its evaluation has no effect outside its state (no DPI call or other side effect)')
    w('// mw: the offset of its memory-write flag (foldsim-mem-write-flag), or -1; seg0, nseg: its snapshot\'s')
    w('// segments in kSnapSeg (nseg 0: the whole state), snap: their bytes; edge_pure: its edge has no effect outside')
    w('// its state but DPI calls without a clock (made when their arguments change, as SV makes them)')
    w('// aeval, acomb: its activity object\'s (--activity: the evaluation of only the regions whose inputs')
    w('// changed, on a state of abytes bytes, its flags at flo..fhi-1), or null')
    w('struct model_t { void (*eval)(void*); void (*comb)(void*); void (*edge)(void*); void (*initial)(void*); '
      'uint32_t bytes; int32_t clk, prev; bool pure; int32_t mw; uint32_t seg0, nseg, snap; bool edge_pure; '
      'void (*aeval)(void*); void (*acomb)(void*); uint32_t abytes, flo, fhi; };')
    w(f'const model_t kModels[{max(1, len(arcs))}] = {{')
    for n in arcs:
        L = layout[n]
        clk = L['ports'][L['clock']][0] if L['clock'] and L['clock'] in L['ports'] else -1
        # The previous value of the clock, which arcilator compares the clock
        # against for a rising edge (named in the state file by a CIRCT with
        # the named posedge state). A module without one has no state the
        # clock updates (main() checked): an evaluation is its edge.
        prev = L['ports'].get(f'{L["clock"]}$prev', (-1,))[0] if clk >= 0 else -1
        var = {v: f'fscpu_u{uid[n]}_{v}' if L.get('variants', {}).get(v) else 'nullptr' for v in ('comb', 'edge')}
        A = L.get('act')
        act = (f'fscpu_u{uid[n]}a_eval, ' + (f'fscpu_u{uid[n]}a_comb' if A.get('comb') else 'nullptr') +
               f', {A["bytes"]}u, {A["flags"][0]}u, {A["flags"][1]}u') if A else 'nullptr, nullptr, 0u, 0u, 0u'
        mwp = L['ports'].get('fscpu_mem_written')
        mw = mwp[0] if mwp and mwp[2] == 'output' else -1
        s0, ns, sb = snap_segments(L['bytes'], L.get('mems'), mw >= 0)
        w(f'  {{fscpu_u{uid[n]}_eval, {var["comb"]}, {var["edge"]}, {L["initial"] or "nullptr"}, {L["bytes"]}u, '
          f'{clk}, {prev}, '
          f'{"true" if L.get("pure") else "false"}, {mw if ns else -1}, {s0}u, {ns}u, {sb}u, '
          f'{"true" if L.get("edge_pure") else "false"}, {act}}},  // {n}')
    w('};')
    # The activity objects' counters (FOLDSIM_CPU_ACTIVITY_STATS), per model
    # that has them: printed by the profile.
    w('struct act_stat_t { uint32_t model, evals, nr, nc; const uint32_t* r; const uint32_t* c; '
      'const char* const* cname; const uint32_t* rid; const char* sym; };')
    st = [(i, n, layout[n]['act']['stats']) for i, n in enumerate(arcs)
          if layout[n].get('act') and layout[n]['act'].get('stats')]
    for i, n, S in st:
        R = S.get('regions', []); C = S.get('changes', [])
        w(f'const uint32_t kActR{i}[] = {{' + ', '.join(f'{x[0]}u, {x[1]}u' for x in R) + (' 0u' if not R else '') + '};')
        w(f'const uint32_t kActC{i}[] = {{' + ', '.join(f'{o}u, {t}u' for o, t, _ in C) + (' 0u' if not C else '') + '};')
        w(f'const char* const kActN{i}[] = {{' + ', '.join(json.dumps(x) for _, _, x in C) + ('nullptr' if not C else '') + '};')
        w(f'const uint32_t kActI{i}[] = {{' + ', '.join(f'{x[2]}u' for x in R) + (' 0u' if not R else '') + '};')
    w(f'const act_stat_t kActStats[{max(1, len(st))}] = {{')
    for i, n, S in st:
        w(f'  {{{i}u, {S["evals"]}u, {len(S.get("regions", []))}u, {len(S.get("changes", []))}u, kActR{i}, kActC{i}, '
          f'kActN{i}, kActI{i}, "{n} {pre_digest(os.path.join(a.out, "units", str(uid[n])))}"}},  // {n}')
    if not st:
        w('  {~0u, 0u, 0u, 0u, nullptr, nullptr, nullptr, nullptr, nullptr},')
    w('};')
    w(f'const uint32_t kNumActStats = {len(st)};')
    w('// mw: the port of its memory-write flag, or -1; seg0, nseg, snap: as a model\'s, within an instance\'s block')
    w('// of block bytes (a strided class: bytes(1); the snapshot is the whole block if they differ)')
    w('struct batch_t { size_t (*bytes)(uint32_t); void (*init)(void*, uint32_t); '
      'void (*tick)(void*, uint32_t, uint32_t); void (*comb)(void*, uint32_t, uint32_t); '
      'uint64_t* (*port)(void*, uint32_t, uint32_t, uint32_t); uint32_t n, granule; bool pure, strided; '
      'bool stateless; int32_t mw; uint32_t seg0, nseg, snap, block; bool edge_pure; };')
    def batch_snap(n):
        bj = layout[n]['batch']
        names = [p['name'] for p in bj['ports']]
        mw = names.index('fscpu_mem_written') if 'fscpu_mem_written' in names else -1
        blk = int(bj.get('block_bytes', 0))
        s0, ns, sb = snap_segments(blk, bj.get('mems'), mw >= 0 and blk > 0 and bj.get('strided'))
        return f'{mw if ns else -1}, {s0}u, {ns}u, {sb}u, {blk}u, {"true" if layout[n].get("edge_pure") else "false"}'
    w(f'const batch_t kBatches[{max(1, len(batches))}] = {{')
    inst = {}
    for b, n in enumerate(batches):
        k = bsym(n)
        members = [u for u, x in enumerate(units) if x['module'] == n]
        for i, u in enumerate(members):
            inst[u] = (b, i)
        w(f'  {{fscpu_b{k}_bytes, fscpu_b{k}_init, fscpu_b{k}_tick, fscpu_b{k}_comb, fscpu_b{k}_port, '
          f'{len(members)}u, {max(1, int(layout[n]["batch"].get("granule", 1)))}u, '
          f'{"true" if layout[n].get("pure") else "false"}, '
          f'{"true" if layout[n]["batch"].get("strided") else "false"}, '
          f'{"false" if layout[n].get("clocked", True) else "true"}, ' + batch_snap(n) + f'}},  // {n}')
    w('};')
    # Per unit: an arcilator model's index (kind 0), or a batched class and the
    # instance's index in it (kind 1).
    model_ix = {n: i for i, n in enumerate(arcs)}
    w(f'const uint32_t kSnapSeg[{max(2, len(segs))}] = {{' + ','.join(map(str, segs or [0, 0])) + '};')
    w('struct unit_t { uint32_t kind, index, inst; };')
    w(f'const char* const kUnitModule[{len(units)}] = {{' + ','.join(json.dumps(x['module']) for x in units) + '};')
    w(f'const unit_t kUnits[{len(units)}] = {{' + ','.join(
        f'{{1,{inst[u][0]},{inst[u][1]}}}' if u in inst else f'{{0,{model_ix[x["module"]]},0}}'
        for u, x in enumerate(units)) + '};')
    w('// per unit, whether it is dead: nothing left to evaluate (no state, no output read once links are forwarded)')
    w(f'const bool kDead[{len(units)}] = {{' + ','.join('true' if u in dead else 'false' for u in range(len(units))) + '};')
    w('// per unit, the end of its subtree: units are numbered depth first, so unit i\'s subtree is i .. kSubEnd[i]-1')
    w(f'const uint32_t kSubEnd[{len(units)}] = {{' + ','.join(str(x['end']) for x in units) + '};')
    w('// src, src_port, dst, dst_port, bits, cmp (the bits of dst\'s items a change makes dirty), and for a bit segment')
    w('// (seg: bits sbit.. of the source\'s port into bits dbit.. of the destination\'s) its offsets; a port of an')
    w('// arcilator instance is its state offset, one of a batched instance its index (batch.json)')
    w('struct link_t { uint32_t src, src_port, dst, dst_port, bits, cmp, sbit, dbit; bool seg; };')
    w(f'const link_t kLinks[{max(1, len(lk))}] = {{')
    for (su, so, du, do, bits, sp, dp, sb, db, seg), c in zip(lk, sched['cmp_link']):
        w(f'  {{{su},{so},{du},{do},{bits},{int(c)},{sb},{db},{"true" if seg else "false"}}},')
    w('};')
    # the constant bits of ports whose other bits are segments: set once
    w('struct const_t { uint32_t unit, port, bit, bits; uint64_t value; };')
    chunks = []
    for (du, do, at, n, val) in consts:
        x = 0
        while x < n:   # within one 64-bit word of the port (a batched port's words are apart), 56 bits at most
            c = min(56, n - x, 64 - (at + x) % 64)
            chunks.append((du, do, at + x, c, (val >> x) & ((1 << c) - 1)))
            x += c
    w(f'const const_t kConsts[{max(1, len(chunks))}] = {{' + ','.join(
        f'{{{du},{do},{at},{n},{val}ull}}' for (du, do, at, n, val) in chunks) + '};')
    w(f'constexpr uint32_t kNumConsts = {len(chunks)};')

    def arr(name, xs):
        w(f'const uint32_t {name}[{max(1, len(xs))}] = {{' + ','.join(map(str, xs)) + '};')
    # per link into an arcilator state: the bytes up to its destination's next
    # input slot (padding a copy may overwrite: arcilator allocates the inputs
    # first, in order, without filling holes), else its own bytes
    room = []
    for (su, so, du, do, bits, sp, dp, sb, db, seg) in lk:
        L = layout[units[du]['module']]
        nb = (bits + 7) // 8
        if seg:
            room.append(0)
            continue
        if 'batch' in L:
            room.append(nb)
            continue
        ins = sorted(off for (off, b, ty) in L['ports'].values() if ty == 'input')
        nxt = next((x for x in ins if x > do), None)
        room.append(max(nb, nxt - do) if nxt is not None else nb)
    w('// per link: the bytes from its destination a copy may write (its own, and padding up to the next input)')
    w(f'const uint32_t kLinkRoom[{max(1, len(lk))}] = {{' + ','.join(map(str, room)) + '};')
    w('// per link: the level its value is final at (-1: from the top\'s inputs, 0: a Moore output)')
    w(f'const int16_t kLinkLevel[{max(1, len(lk))}] = {{' + ','.join(map(str, sched['link_level'])) + '};')
    w('// per link: the combinational item (unit, level) after which it is final, or -1')
    w(f'const int32_t kLinkItem[{max(1, len(lk))}] = {{' + ','.join(map(str, sched['link_item'])) + '};')
    arr('kItemBit', sched['item_bit'])
    w('// the combinational items, in level order: unit, level')
    arr('kItems', [x for it in sched['items'] for x in it])
    w(f'constexpr uint32_t kNumUnits = {len(units)}, kNumLinks = {len(lk)}, '
      f'kNumBatches = {len(batches)}, kNumItems = {len(sched["items"])}, kNumLevels = {sched["levels"]};')
    w(ENGINE_CPP)
    if nspace:
        w(f'}}  // namespace {nspace}')
    if not header:
        return o

    h = []
    h.append('// Generated by foldsim-cpu: the simulator\'s interface and its top\'s ports.')
    h.append('#pragma once\n#include <cstdint>\n')
    h.extend(ENGINE_CLASS)
    h.append('struct fscpu_port_t { const char* name; uint32_t offset, bits; bool input; };')
    h.append(f'static const fscpu_port_t fscpu_top_ports[] = {{')
    for (n, off, bits, ty) in top_ports:
        h.append(f'  {{{json.dumps(n)}, {off}u, {bits}u, {"true" if ty == "input" else "false"}}},')
    h.append('};')
    h.append(f'static const uint32_t fscpu_num_top_ports = {len(top_ports)};')
    h.append(f'static const uint32_t fscpu_num_instances = {len(units)};')
    # Every memory of an arcilator instance by its path: the instances' names
    # from the top and the memory's name in its class, '.' between (a
    # flattened name's '/' too); element i at offset + i * stride of the
    # instance's state, its bits little endian.
    # A netlist's own logic (the instance "logic" of <netlist>_model, made by
    # foldsim-extract-models) is no level of the design: its memories are
    # the netlist's.
    design_path = []
    for u, x in enumerate(units):
        if 'parent' not in x:
            design_path.append('')
            continue
        pu = units[x['parent']]
        name = x['path'][len(pu['path']) + 1:] if pu['path'] else x['path']
        own = name == 'logic' and x['module'] == pu['module'] + '_model'
        design_path.append(design_path[x['parent']] if own else
                           '.'.join(p for p in (design_path[x['parent']], name) if p))
    mems = []
    for u, x in enumerate(units):
        L = layout[x['module']]
        if 'batch' in L or u in dead or x['module'] in header_batched:
            continue
        for (name, off, stride, depth, bits) in L.get('memories', []):
            path = '.'.join(p for p in (design_path[u], name) if p).replace('/', '.')
            mems.append((path, u, off, stride, depth, bits))
    h.append('struct fscpu_memory_t { const char* path; uint32_t unit, offset, stride; uint64_t depth; uint32_t bits; };')
    h.append(f'static const fscpu_memory_t fscpu_memories[{max(1, len(mems))}] = {{')
    for (path, u, off, stride, depth, bits) in mems:
        h.append(f'  {{{json.dumps(path)}, {u}u, {off}u, {stride}u, {depth}ull, {bits}u}},')
    if not mems:
        h.append('  {"", 0u, 0u, 0u, 0ull, 0u},')
    h.append('};')
    h.append(f'static const uint32_t fscpu_num_memories = {len(mems)};')
    for d in a.define:
        k, _, v = d.partition('=')
        h.append(f'#define {k} {v}')
    open(os.path.join(a.out, 'fscpu_engine.h'), 'w').write('\n'.join(h) + '\n')
    return o


if __name__ == '__main__':
    main()
