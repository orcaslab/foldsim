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
and one target cycle is

  1. the clock low: every instance evaluated, then any whose inputs a link
     changed again, until no link changes (combinational paths that cross
     instances settle in as many rounds as they cross);
  2. the clock high: every instance evaluated once, its registers taking the
     settled inputs;
  3. every link copied, the new outputs for the next cycle.

The environment reads and writes the top's ports between the steps
(fscpu_engine.h): its inputs before 1, its outputs after 1.

Outputs in <dir>: units/<k>/ (each module's cut MLIR, arcilator's state file
and object; a units/<k> of an earlier run that this one has no module for is
removed, so units/*/m.o is this engine's objects), engine.cpp, fscpu_engine.h
(the top's ports), engine.json.
"""

import argparse
import concurrent.futures as cf
import json
import os
import re
import shutil
import subprocess
import sys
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


def parse_modules(text):
    mods, externs = {}, []
    for line in text.split('\n'):
        if line.startswith('  hw.module.extern '):
            externs.append(line)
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
    return mods, externs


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


def default_circt_bin():
    """FOLDSIM_CPU_CIRCT_BIN, else the installation's libexec/foldsim_cpu (the tools of
    the CIRCT foldsim was built on), else '' (PATH)."""
    if os.environ.get('FOLDSIM_CPU_CIRCT_BIN'):
        return os.environ['FOLDSIM_CPU_CIRCT_BIN']
    own = os.path.normpath(os.path.join(os.path.dirname(os.path.realpath(__file__)),
                                        '..', 'libexec', 'foldsim_cpu'))
    return own if os.path.isfile(os.path.join(own, 'arcilator')) else ''


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--models', required=True)
    ap.add_argument('--top', required=True)
    ap.add_argument('--out', required=True)
    ap.add_argument('--circt-bin', default=default_circt_bin())
    ap.add_argument('--jobs', type=int, default=os.cpu_count())
    ap.add_argument('--opt', default='-O3')
    ap.add_argument('--march', default='native')
    ap.add_argument('--define', action='append', default=[], metavar='NAME=VALUE',
                    help='a constant of the build for the host, written into fscpu_engine.h')
    a = ap.parse_args()

    tool = lambda t: os.path.join(a.circt_bin, t) if a.circt_bin else t
    os.makedirs(a.out, exist_ok=True)
    t0 = time.time()
    text = open(a.models).read()
    mods, externs = parse_modules(text)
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
            for cport, oname in rec['in'].items():
                links.append((u, oname, c, cport))
            for cport, iname in rec['out'].items():
                links.append((c, cport, u, iname))
            for cport, val in rec['clock']:
                if val != '%' + clock_of(mods[n]):
                    sys.exit(f'foldsim-cpu: {n}: instance {rec["name"]} takes clock {val}, not the module\'s own')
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

    # Each module once: cut MLIR -> arcilator -> object.
    def compile_one(n):
        k = uid[n]
        d = os.path.join(a.out, 'units', str(k))
        os.makedirs(d, exist_ok=True)
        ports, body, _ = cuts[n]
        mp = os.path.join(d, 'm.mlir')
        src = ('module {\n' + '\n'.join(externs) + '\n'
               f'  hw.module @fscpu_u{k}(' + ', '.join(port_text(p) for p in ports) + ')'
               + mods[n].header_tail + '\n' + '\n'.join(body) + '\n  }\n}\n')
        old = open(mp).read() if os.path.exists(mp) else None
        if old != src or not os.path.exists(os.path.join(d, 'm.o')):
            open(mp, 'w').write(src)
            steps = [[tool('circt-opt'), mp, '--pass-pipeline=builtin.module(hw-aggregate-ports-to-int,'
                      'hw.module(hw-aggregate-to-comb),canonicalize,cse)', '-o', f'{d}/pre.mlir'],
                     'erase-unions',
                     [tool('arcilator'), f'{d}/pre.mlir', '--no-runtime', '--no-generate-driver',
                      f'--state-file={d}/state.json', '-o', f'{d}/m.ll'],
                     [tool('opt'), a.opt, f'{d}/m.ll', '-o', f'{d}/m.bc'],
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
                p = subprocess.run(s, capture_output=True, text=True)
                if p.returncode and s[0] == tool('llc') and a.march != 'x86-64-v3':
                    # llc's AVX-512 lowering of some wide-integer shifts asserts; AVX2 code then
                    s = [x if not x.startswith('-mcpu=') else '-mcpu=x86-64-v3' for x in s]
                    p = subprocess.run(s, capture_output=True, text=True)
                if p.returncode:
                    return n, f'{os.path.basename(s[0])}: ' + p.stderr.strip()[:2000], time.time() - t
            os.replace(f'{d}/m.o.tmp', f'{d}/m.o')
            for f in ('m.ll', 'm.bc'):
                os.remove(os.path.join(d, f))
            return n, None, time.time() - t
        return n, None, 0.0

    errors = []
    t1 = time.time()
    with cf.ThreadPoolExecutor(a.jobs) as ex:
        for n, err, dt in ex.map(compile_one, order):
            print(f'  {n:50} x{counts[n]:<5} {dt:7.1f} s' + (f'  ERROR {err.splitlines()[0][:200]}' if err else ''),
                  flush=True)
            if err:
                errors.append((n, err))
    if errors:
        for n, err in errors:
            sys.stderr.write(f'\nfoldsim-cpu: {n} did not compile:\n{err}\n')
        sys.exit(1)
    print(f'foldsim-cpu: compiled in {time.time() - t1:.1f} s', flush=True)

    # State layouts.
    layout = {}
    for n in order:
        st = json.load(open(os.path.join(a.out, 'units', str(uid[n]), 'state.json')))[0]
        ports = {s['name']: (s['offset'], s['numBits'], s['type']) for s in st['states']}
        layout[n] = {'bytes': st['numStateBytes'], 'ports': ports, 'initial': st.get('initialFnSym', ''),
                     'clock': clock_of(mods[n])}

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
        lk.append((su, s[0], du, dq[0], (s[1] + 7) // 8))
    lk.sort()
    print(f'foldsim-cpu: {len(lk)} links ({dropped} into unused inputs dropped)', flush=True)

    # The top's ports, for the environment.
    top = layout[a.top]
    top_ports = [(n, off, bits, ty) for n, (off, bits, ty) in sorted(top['ports'].items(), key=lambda x: x[1][0])]

    emit_engine(a, order, uid, units, layout, lk, top_ports)
    json.dump({'modules': {n: {'unit': uid[n], 'instances': counts[n], 'state_bytes': layout[n]['bytes']}
                           for n in order},
               'instances': len(units), 'links': len(lk)},
              open(os.path.join(a.out, 'engine.json'), 'w'), indent=1)
    print(f'foldsim-cpu: done in {time.time() - t0:.1f} s', flush=True)


def emit_engine(a, order, uid, units, layout, lk, top_ports):
    o = []
    w = o.append
    w('// Generated by foldsim-cpu: the target as compiled modules, their instances\' state and links.')
    w('#include "fscpu_engine.h"')
    w('#include <cstdint>\n#include <cstdlib>\n#include <cstring>\n#include <vector>\n')
    for n in order:
        w(f'extern "C" void fscpu_u{uid[n]}_eval(void*);')
        if layout[n]['initial']:
            w(f'extern "C" void {layout[n]["initial"]}(void*);')
    w('\nnamespace {')
    w('struct model_t { void (*eval)(void*); void (*initial)(void*); uint32_t bytes; int32_t clk; };')
    w('const model_t kModels[] = {')
    for n in order:
        L = layout[n]
        clk = L['ports'][L['clock']][0] if L['clock'] and L['clock'] in L['ports'] else -1
        w(f'  {{fscpu_u{uid[n]}_eval, {L["initial"] or "nullptr"}, {L["bytes"]}u, {clk}}},  // {n}')
    w('};')
    w(f'const uint32_t kUnitModel[{len(units)}] = {{' + ','.join(str(uid[u['module']]) for u in units) + '};')
    w('struct link_t { uint32_t src, src_off, dst, dst_off, bytes; };')
    w(f'const link_t kLinks[{max(1, len(lk))}] = {{')
    for (su, so, du, do, nb) in lk:
        w(f'  {{{su},{so},{du},{do},{nb}}},')
    w('};')
    w(f'constexpr uint32_t kNumUnits = {len(units)}, kNumLinks = {len(lk)};')
    w('} // namespace\n')
    w(r'''
struct fscpu_engine::impl_t {
  std::vector<uint8_t*> st;
  std::vector<uint32_t> link_begin;  // per unit, its first outgoing link
  std::vector<uint8_t> dirty;
  uint8_t* arena = nullptr;
};

fscpu_engine::fscpu_engine() : impl_(new impl_t) {
  auto& m = *impl_;
  size_t total = 0;
  std::vector<size_t> off(kNumUnits);
  for (uint32_t u = 0; u < kNumUnits; ++u) {
    off[u] = total;
    total += (kModels[kUnitModel[u]].bytes + 63) / 64 * 64;
  }
  m.arena = static_cast<uint8_t*>(aligned_alloc(64, total ? total : 64));
  memset(m.arena, 0, total);
  m.st.resize(kNumUnits);
  for (uint32_t u = 0; u < kNumUnits; ++u)
    m.st[u] = m.arena + off[u];
  m.link_begin.assign(kNumUnits + 1, kNumLinks);
  for (uint32_t l = kNumLinks; l-- > 0;)
    m.link_begin[kLinks[l].src] = l;
  for (uint32_t u = kNumUnits; u-- > 0;)
    if (m.link_begin[u] > m.link_begin[u + 1]) m.link_begin[u] = m.link_begin[u + 1];
  m.dirty.assign(kNumUnits, 1);
  for (uint32_t u = 0; u < kNumUnits; ++u)
    if (kModels[kUnitModel[u]].initial) kModels[kUnitModel[u]].initial(m.st[u]);
  for (uint32_t l = 0; l < kNumLinks; ++l)
    memcpy(m.st[kLinks[l].dst] + kLinks[l].dst_off, m.st[kLinks[l].src] + kLinks[l].src_off, kLinks[l].bytes);
}

fscpu_engine::~fscpu_engine() {
  free(impl_->arena);
  delete impl_;
}

uint8_t* fscpu_engine::top() { return impl_->st[0]; }

// The clock low: every instance once, then those a link changed, to a fixed point.
uint32_t fscpu_engine::settle() {
  auto& m = *impl_;
  uint32_t evals = 0;
  for (uint32_t u = 0; u < kNumUnits; ++u) {
    const auto& md = kModels[kUnitModel[u]];
    if (md.clk >= 0) m.st[u][md.clk] = 0;
    m.dirty[u] = 1;
  }
  bool again = true;
  while (again) {
    again = false;
    for (uint32_t u = 0; u < kNumUnits; ++u) {
      if (!m.dirty[u]) continue;
      m.dirty[u] = 0;
      kModels[kUnitModel[u]].eval(m.st[u]);
      ++evals;
      for (uint32_t l = m.link_begin[u], e = m.link_begin[u + 1]; l < e; ++l) {
        const auto& k = kLinks[l];
        uint8_t* d = m.st[k.dst] + k.dst_off;
        const uint8_t* s = m.st[u] + k.src_off;
        if (memcmp(d, s, k.bytes) != 0) {
          memcpy(d, s, k.bytes);
          m.dirty[k.dst] = 1;
          if (k.dst <= u) again = true;
        }
      }
    }
  }
  return evals;
}

// The clock high: every instance once, then every link.
void fscpu_engine::edge() {
  auto& m = *impl_;
  for (uint32_t u = 0; u < kNumUnits; ++u) {
    const auto& md = kModels[kUnitModel[u]];
    if (md.clk >= 0) m.st[u][md.clk] = 1;
    md.eval(m.st[u]);
  }
  for (uint32_t l = 0; l < kNumLinks; ++l)
    memcpy(m.st[kLinks[l].dst] + kLinks[l].dst_off, m.st[kLinks[l].src] + kLinks[l].src_off, kLinks[l].bytes);
}
''')
    open(os.path.join(a.out, 'engine.cpp'), 'w').write('\n'.join(o))

    h = []
    h.append('// Generated by foldsim-cpu: the simulator\'s interface and its top\'s ports.')
    h.append('#pragma once\n#include <cstdint>\n')
    h.append('class fscpu_engine {\npublic:\n  fscpu_engine();\n  ~fscpu_engine();')
    h.append('  uint8_t* top();         // the top instance\'s state: its ports at fscpu_top_ports\' offsets')
    h.append('  uint32_t settle();      // the clock low, settled; returns the evaluations it took')
    h.append('  void edge();            // the clock high')
    h.append('private:\n  struct impl_t;\n  impl_t* impl_;\n};\n')
    h.append('struct fscpu_port_t { const char* name; uint32_t offset, bits; bool input; };')
    h.append(f'static const fscpu_port_t fscpu_top_ports[] = {{')
    for (n, off, bits, ty) in top_ports:
        h.append(f'  {{{json.dumps(n)}, {off}u, {bits}u, {"true" if ty == "input" else "false"}}},')
    h.append('};')
    h.append(f'static const uint32_t fscpu_num_top_ports = {len(top_ports)};')
    h.append(f'static const uint32_t fscpu_num_instances = {len(units)};')
    for d in a.define:
        k, _, v = d.partition('=')
        h.append(f'#define {k} {v}')
    open(os.path.join(a.out, 'fscpu_engine.h'), 'w').write('\n'.join(h) + '\n')


if __name__ == '__main__':
    main()
