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

"""fsim: a cycle-based RTL simulation engine on Foldsim's CPU backend.

    fsim build --top <module> [-f sources.f] [files...] [-D NAME[=V]] [-I dir] [-y dir]
               [--format auto|sv|firrtl] [--dpi file.cpp] [--cflags FLAGS] --out <dir> [--jobs N]
               [--manifest overrides.toml]
    fsim info <dir>
    fsim cache stats|prune [dir] [--max SIZE] [--unused DURATION] [--used-before EPOCH]

`fsim build` compiles a design into a model library for a C++ harness:
<dir>/<top>_model.h (class <top>Model: one field per port, eval(), final()),
<dir>/libmodel.a and <dir>/fsim.json (the build's stamp and statistics). The
harness compiles with -I<dir> -I<share>/fsim/include (`fsim info --cflags`
prints them) and links libmodel.a with -pthread.

The build: the sources preprocessed (circt-verilog -E, side by side), the
classes discovered on the imported design and extracted (foldsim
--models-only --discover: the import merges the modules equal up to debug
constants, each module a group of instances, discovery picks the classes
among them; each class one module, whatever its number of instances),
compiled by the CPU backend (foldsim_cpu.py: arcilator per class, batched
SIMD classes where they pay), and the model class generated around the engine
(fsim_ports.py). An unchanged build (same stamp) does nothing; with the class
cache on (FOLDSIM_CPU_CACHE), a build of a design another build compiled takes
its model from the cache (docs/fsim.md). pyslang is
needed only for an overrides manifest's lift unit that promotes a parameter
to a port (`port=`, foldsim-lift).

A FIRRTL circuit (Chisel's output: one .fir file, or FIRRTL dialect
.fir.mlir; --format firrtl) is taken as it is: firtool lowers it to the core
dialects, its modules (deduplicated by FIRRTL's own dedup) the groups
discovery picks the classes from, as the Verilog import's.

Sources, as a Verilog simulator takes them: files in order, -f lists (paths
relative to the current directory; -F: to the list's), +incdir+/+define+
in lists, -I include directories, -y library directories (every .v/.sv file
in them is a source, the first of a name winning, and an include directory).

Run-time knobs (environment): FSIM_THREADS (default 1), FSIM_PROFILE,
FSIM_STATS, FSIM_PIN, FSIM_CPUS, FSIM_SKIP, FSIM_SKIP_MAX_BYTES,
FSIM_CALIBRATE (docs/fsim.md; each also as FOLDSIM_CPU_<X>).

Limits: one clock, rising edges only; 2-state; no waveform, no $display;
registers without a reset start at 0.
"""

import argparse
import concurrent.futures as cf
import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.realpath(__file__))
FORMAT = 1


def foldsim_bin():
    """The directory with foldsim and foldsim_cpu.py: fsim's own
    (installed beside them), FOLDSIM_PATH/bin, or the source tree's."""
    for d in (HERE, os.path.join(os.environ.get('FOLDSIM_PATH', ''), 'bin'),
              os.path.join(HERE, '..', 'foldsim')):
        if os.path.exists(os.path.join(d, 'foldsim_cpu.py')):
            return os.path.realpath(d)
    sys.exit('fsim: no Foldsim installation beside fsim or in FOLDSIM_PATH')


def runtime_dir():
    """fsim's runtime headers and sources: <prefix>/share/fsim (installed) or
    the source tree's runtime/."""
    for d in (os.path.join(HERE, '..', 'share', 'fsim'), os.path.join(HERE, 'runtime')):
        if os.path.exists(os.path.join(d, 'fsim_model.h')) or \
                os.path.exists(os.path.join(d, 'include', 'fsim_model.h')):
            return os.path.realpath(d)
    sys.exit('fsim: no runtime (share/fsim) beside fsim')


def runtime_paths():
    d = runtime_dir()
    inc = os.path.join(d, 'include') if os.path.isdir(os.path.join(d, 'include')) else d
    src = os.path.join(d, 'src') if os.path.isdir(os.path.join(d, 'src')) else d
    return inc, src


# ---------------------------------------------------------------- sources

class Sources:
    def __init__(self):
        self.files = []      # explicit, in order
        self.incdirs = []
        self.libdirs = []
        self.defines = []

    def add_list(self, path, rel):
        base = os.path.dirname(os.path.abspath(path)) if rel else os.getcwd()
        toks = []
        for line in open(path):
            line = re.sub(r'//.*', '', line)
            if line.lstrip().startswith('#'):
                continue
            toks += shlex.split(line)
        self.add_args(toks, base)

    def add_args(self, toks, base):
        p = lambda x: x if os.path.isabs(x) else os.path.normpath(os.path.join(base, x))
        i = 0
        while i < len(toks):
            t = toks[i]
            nxt = lambda: toks[i + 1]
            if t.startswith('+incdir+'):
                self.incdirs += [p(x) for x in t[8:].split('+') if x]
            elif t.startswith('+define+'):
                self.defines += [x for x in t[8:].split('+') if x]
            elif t in ('-f', '-F'):
                self.add_list(p(nxt()), t == '-F')
                i += 1
            elif t in ('-I', '-y', '-D'):
                {'-I': self.incdirs, '-y': self.libdirs}.get(t, self.defines).append(
                    nxt() if t == '-D' else p(nxt()))
                i += 1
            elif t.startswith('-I'):
                self.incdirs.append(p(t[2:]))
            elif t.startswith('-y'):
                self.libdirs.append(p(t[2:]))
            elif t.startswith('-D'):
                self.defines.append(t[2:])
            elif t.startswith('-') or t.startswith('+'):
                sys.exit(f'fsim: unknown source option {t}')
            else:
                self.files.append(p(t))
            i += 1

    def resolve(self):
        """[(path, copy name)]: the explicit files, then every .v/.sv of the
        library directories whose name no earlier file has."""
        out, names = [], {}
        for f in self.files:
            if not os.path.isfile(f):
                sys.exit(f'fsim: no source {f}')
            n = os.path.basename(f)
            if n in names and os.path.realpath(names[n]) != os.path.realpath(f):
                sys.exit(f'fsim: two sources named {n}: {names[n]} and {f}')
            if n not in names:
                names[n] = f
                out.append((f, n))
        for d in self.libdirs:
            if not os.path.isdir(d):
                sys.exit(f'fsim: no library directory {d}')
            for n in sorted(os.listdir(d)):
                f = os.path.join(d, n)
                if n.endswith(('.v', '.sv')) and os.path.isfile(f) and n not in names:
                    names[n] = f
                    out.append((f, n))
        return out


PKG_RE = re.compile(r'^\s*package\s+[A-Za-z_]', re.M)


FIRRTL_SUFFIXES = ('.fir', '.fir.mlir')


def source_format(fmt, srcs):
    """The sources' language: --format's, or firrtl if the sources are one
    FIRRTL circuit (.fir, .fir.mlir), else sv."""
    if fmt != 'auto':
        return fmt
    fir = [f for f in srcs.files if f.endswith(FIRRTL_SUFFIXES)]
    if fir and (len(fir) != len(srcs.files) or srcs.libdirs):
        sys.exit(f'fsim: FIRRTL ({fir[0]}) and other sources together: one FIRRTL circuit, or SystemVerilog')
    return 'firrtl' if fir else 'sv'


def preprocess(a, srcs, work, log):
    """Each source preprocessed into <work>/srcs, side by side; the list
    <work>/srcs.f, packages first. The copies' `line directives keep each
    token's source file and line (the import's locations: the checks'
    messages)."""
    d = os.path.join(work, 'srcs')
    if os.path.isdir(d):
        shutil.rmtree(d)
    os.makedirs(d)
    files = srcs.resolve()
    cv = tool(a.circt_bin, 'circt-verilog')
    incs = srcs.incdirs + srcs.libdirs
    args = [f'-D{x}' for x in srcs.defines] + [f'-I{x}' for x in incs]

    def one(item):
        f, n = item
        p = subprocess.run([cv, '-E', '--line-directives'] + args + [f, '-o', os.path.join(d, n)], capture_output=True, text=True)
        return n, p.returncode, p.stderr
    errs = []
    with cf.ThreadPoolExecutor(a.jobs) as ex:
        for n, rc, err in ex.map(one, files):
            if rc:
                errs.append(f'{n}: {err.strip()[:2000]}')
    if errs:
        log.write('\n'.join(errs) + '\n')
        sys.exit('fsim: the preprocessor failed:\n' + '\n'.join(errs[:5]))
    copies = [os.path.join(d, n) for (_, n) in files]
    strip_modports(copies)
    pkgs = [c for c in copies if PKG_RE.search(open(c, errors='replace').read())]
    lst = [f'+define+{x}' for x in srcs.defines] + [f'+incdir+{x}' for x in incs] + pkgs + \
          [c for c in copies if c not in pkgs]
    open(os.path.join(work, 'srcs.f'), 'w').write('\n'.join(lst) + '\n')
    return copies


IFACE_RE = re.compile(r'^\s*interface\s+(?:automatic\s+|static\s+)?(\w+)(.*?)^\s*endinterface\b', re.M | re.S)
MODPORT_RE = re.compile(r'\bmodport\b(.*?);', re.S)


def modport_names(stmt):
    """The modports one `modport a (...), b (...);` statement declares."""
    names, depth, i = [], 0, 0
    while i < len(stmt):
        c = stmt[i]
        if c == '(':
            depth += 1
        elif c == ')':
            depth -= 1
        elif depth == 0:
            m = re.match(r'\s*,?\s*(\w+)\s*\(', stmt[i:])
            if m:
                names.append(m.group(1))
                i += m.end() - 1
                continue
        i += 1
    return names


def strip_modports(copies):
    """An interface port's modport qualifier (`I.m port`) dropped, the port a
    generic interface port of type I. A modport only restricts access, so a
    legal design simulates the same without it; CIRCT's import otherwise
    leaves an interface signal driven through a modport across the hierarchy
    as an LLHD signal, which the backend cannot compile."""
    texts = {c: open(c, errors='replace').read() for c in copies}
    mods = {}
    for t in texts.values():
        for m in IFACE_RE.finditer(t):
            for st in MODPORT_RE.finditer(m.group(2)):
                mods.setdefault(m.group(1), set()).update(modport_names(st.group(1)))
    if not mods:
        return 0
    pat = re.compile(r'\b(' + '|'.join(map(re.escape, sorted(mods))) + r')\s*\.\s*(\w+)\b')
    n = 0
    for c, t in texts.items():
        def sub(m):
            nonlocal n
            if m.group(2) in mods[m.group(1)]:
                n += 1
                return m.group(1)
            return m.group(0)
        u = pat.sub(sub, t)
        if u != t:
            open(c, 'w').write(u)
    return n


# ---------------------------------------------------------------- helpers

def tool(dirname, name):
    if dirname:
        return os.path.join(dirname, name)
    found = shutil.which(name)
    if not found:
        sys.exit(f'fsim: {name} not found (--circt-bin or CIRCT_BIN)')
    return found


def run(cmd, log, env=None, step=''):
    log.write(f'$ {" ".join(shlex.quote(c) for c in cmd)}\n')
    log.flush()
    p = subprocess.run(cmd, stdout=log, stderr=subprocess.STDOUT, env=env)
    if p.returncode:
        log.flush()
        sys.exit(f'fsim: {step or os.path.basename(cmd[0])} failed (rc {p.returncode}); see {log.name}')


def load_manifest(path):
    """The overrides fsim takes from a manifest (Foldsim's format): [classes]
    modules (classes forced: a module, or a definition, each of its modules),
    exclude (definitions never a discovered class), discover (false: the
    manifest's classes and lift units only), nest, and discovery's thresholds
    reuse_min, split_parts and split_min (sizes in ops of the imported design)
    and its split_policy,
    [lift] units (a unit with a `port=` promotion, a functional parameter
    made an input so that its instances share a class, is lifted before the
    import by foldsim-lift; any other unit needs nothing: lift_plan), [rtl]
    max_generate_steps and max_unroll_trip_count. Other sections are a
    Foldsim target's and ignored."""
    if not path:
        return {}
    import tomllib
    m = tomllib.load(open(path, 'rb'))
    cls, lift, rtl = m.get('classes', {}), m.get('lift', {}), m.get('rtl', {})
    return {'classes': list(cls.get('modules', [])), 'nest': bool(cls.get('nest', False)),
            'exclude': list(cls.get('exclude', [])), 'discover': bool(cls.get('discover', True)),
            'thresholds': {k: cls[k] for k in ('reuse_min', 'split_parts', 'split_min', 'split_policy') if k in cls},
            'lift': list(lift.get('units', [])),
            'max_generate_steps': int(rtl.get('max_generate_steps', 0) or 0),
            'max_unroll_trip_count': int(rtl.get('max_unroll_trip_count', 0) or 0)}


def lift_plan(units, classes):
    """(lifted units, classes, units left out) of a manifest's [lift] units
    and [classes] modules. The import flattens interface ports and hw-dedup
    merges what label parameters (drop=) and parameter sets (sets) split, so
    a unit is lifted only for a `port=` promotion, which nothing on the
    imported design makes. Any other unit is left out, and a class named
    after its wrapper (U__lift, U__lift_<set>) is the definition U: each of
    its modules a class."""
    def name(u):
        return u.split(';')[0].split(':')[0].strip()
    lifted = [u for u in units if any(p.strip().startswith('port=') for p in u.split(';')[1:])]
    left = [name(u) for u in units if u not in lifted]
    if not left:
        return lifted, list(classes), []
    wrapper = re.compile(r'(' + '|'.join(map(re.escape, left)) + r')__lift(?:_\w+)?')
    def unwrap(m):
        w = wrapper.fullmatch(m)
        return w.group(1) if w else m
    return lifted, list(dict.fromkeys('+'.join(unwrap(m) for m in c.split('+')) for c in classes)), left


def file_digest(paths):
    h = hashlib.sha256()
    for p in paths:
        h.update(p.encode())
        h.update(b'\0')
        with open(p, 'rb') as f:
            h.update(hashlib.sha256(f.read()).digest())
    return h.hexdigest()


def tool_identity(paths):
    """Each tool by path, size and modification time: a rebuilt tool changes the stamp."""
    out = []
    for p in paths:
        try:
            st = os.stat(p)
            out.append(f'{p}:{st.st_size}:{int(st.st_mtime)}')
        except OSError:
            out.append(f'{p}:absent')
    return out


# ---------------------------------------------------------------- the model cache

# A build with the class cache on (FOLDSIM_CPU_CACHE) also keeps its model there:
# the library, the model's header and its description, under a digest of what the
# model is a function of, so that a later build of the same design (another
# directory, another checkout, a fresh CI runner with the cache restored) takes
# it whole. Two names: the sources as they are (each file's content, and the
# files they include, found as the preprocessor finds them), looked up before
# the preprocessor runs; and the sources as preprocessed, looked up after it
# (a source whose includes are not all known by name: an include of a macro).
# With them: the options that change the model, the content digest of every
# tool, the C++ compiler, the target (native: the host's CPU features) and the
# build-time knobs of the environment.
MODEL_FILES = ('libmodel.a', 'model.h', 'model.json')
INCLUDE_RE = re.compile(rb'`include\s*(?:"([^"\n]+)"|<([^>\n]+)>|(`?\w+))')
# Environment knobs that change no build: the run-time ones (read by the model
# as FSIM_<X> or FOLDSIM_CPU_<X>), the cache's own, and the tools' paths (the
# tools are in the key by content).
RUNTIME_KNOBS = {'THREADS', 'PROFILE', 'STATS', 'PIN', 'CPUS', 'SKIP', 'SKIP_CALLS', 'SKIP_MAX_BYTES',
                 'CALIBRATE', 'LAZY', 'ORDER', 'PARTITION', 'PARTITION_FRAC', 'PARTITION_TOL',
                 'SNAP_MEMORIES', 'ACTIVITY', 'CACHE', 'CACHE_MAX', 'CACHE_VERIFY', 'CIRCT_BIN'}
PATH_KNOBS = {'FOLDSIM_PATH', 'FOLDSIM_BIN', 'FOLDSIM_OPT'}


def include_closure(files, incdirs):
    """[(including file's name, spelling, included file)] of every `include of
    the files, transitively, each resolved as the preprocessor does (the
    including file's directory, then the include directories in order); None
    if one names a macro or no file is found (the includes are then unknown).
    An include under a conditional counts: the closure is a superset."""
    out, seen, stack = [], set(), list(reversed(files))
    while stack:
        f = stack.pop()
        if f in seen:
            continue
        seen.add(f)
        try:
            text = open(f, 'rb').read()
        except OSError:
            return None
        found = []
        for m in INCLUDE_RE.finditer(text):
            if m.group(3) is not None:
                return None
            name = (m.group(1) or m.group(2)).decode(errors='replace')
            for d in [os.path.dirname(f)] + incdirs:
                c = os.path.join(d, name)
                if os.path.isfile(c):
                    out.append((os.path.basename(f), name, c))
                    found.append(c)
                    break
            else:
                return None
        stack += reversed(found)
    return out


def content_digest(named):
    """The digest of [(name, path)]: each name and its file's content."""
    h = hashlib.sha256()
    for n, p in named:
        h.update(n.encode() + b'\0')
        with open(p, 'rb') as f:
            h.update(hashlib.sha256(f.read()).digest())
    return h.hexdigest()


def gen_checks(report, out_cpp):
    """The host side of the check records (foldsim-sim-checks' report): one C
    function per group (the records of one clocked procedure),
    fsim_chk_<group>(64-bit words), whose words hold, per record in source
    order, a word that is nonzero when the record fires and then its
    arguments; it hands each firing record's message pieces and arguments to
    fsim::checks::fire (fsim_checks.h), in order. A group name the report
    gives twice (one procedure in two modules the import's dedup merged, or
    two parameter sets of a module) has one function: the first entry's text.
    The initial procedures' records that fire (their arguments' values in the
    report), one per instance, go to fsim_checks_initial(), which the model
    calls at its first evaluation. Returns a one-line summary."""
    rep = json.load(open(report))
    seen, out = set(), ['// generated by fsim from the import\'s check records (foldsim-sim-checks)',
                        '#include "fsim_checks.h"', '']
    tasks, nrec = {}, 0
    none = '{nullptr, -1, 0, 0, -1, false, false, false, false, false}'

    def cstr(t):
        return '"' + ''.join(c if c.isprintable() and c not in '"\\?' else '\\%03o' % ord(c)
                             for c in t.encode('latin-1', 'replace').decode('latin-1')) + '"'

    def record(r, scope):
        """Record r's tables (r<k>, its pieces p<k>, its arguments' word
        offsets o<k>); returns k."""
        nonlocal nrec
        k = nrec
        nrec += 1
        tasks[r['task']] = tasks.get(r['task'], 0) + 1
        offs, n = [], 0
        for w in r['widths']:
            offs.append(n)
            n += (w + 63) // 64
        offs.append(n)
        pieces = []
        for p in r['pieces']:
            if 'lit' in p:
                pieces.append(f'{{{cstr(p["lit"])}, -1, 0, 0, -1, false, false, false, false, false}}')
                continue
            b = lambda key: 'true' if p.get(key) else 'false'
            pieces.append('{nullptr, %d, %s, %d, %d, %s, %s, %s, %s, %s}' % (
                p.get('arg', -1), repr(p.get('fmt', 'd')), p.get('bits', 64), p.get('width', -1),
                b('left'), b('zero'), b('signed'), b('time'), b('hier')))
        out.append(f'static const fsim::checks::Piece p{k}[] = {{{", ".join(pieces) or none}}};')
        out.append(f'static const int o{k}[] = {{{", ".join(map(str, offs))}}};')
        out.append(f'static const fsim::checks::Record r{k} = {{{cstr(r["task"])}, {cstr(r["file"])}, '
                   f'{cstr(os.path.basename(r["file"]))}, {r["line"]}, {cstr(scope)}, p{k}, {len(r["pieces"])}, '
                   f'o{k}, {len(r["widths"])}}};')
        return k

    for g in rep.get('groups', []):
        name = g['group']
        if name in seen:
            continue
        seen.add(name)
        calls, n = [], 0
        for r in g['records']:
            k = record(r, g['module'])
            calls.append(f'if (w[{n}]) fsim::checks::fire(r{k}, w + {n + 1});')
            n += 1 + sum((w + 63) // 64 for w in r['widths'])
        params = ', '.join(f'uint64_t w{i}' for i in range(n))
        out.append(f'extern "C" void fsim_chk_{name}({params}) {{\n'
                   f'  const uint64_t w[] = {{{", ".join(f"w{i}" for i in range(n))}}};\n  '
                   + '\n  '.join(calls) + '\n}')
    inits = []
    for r in rep.get('initial', []):
        k = record(r, r.get('scope', r['module']))
        out.append(f'static const uint64_t w{k}[] = {{{", ".join(f"0x{w}ull" for w in r["words"]) or "0"}}};')
        inits.append(f'  fsim::checks::fire(r{k}, w{k});')
    out.append('extern "C" void fsim_checks_initial() {' + ('\n' + '\n'.join(inits) + '\n' if inits else '') + '}')
    with open(out_cpp + '.tmp', 'w') as f:
        f.write('\n'.join(out) + '\n')
    os.replace(out_cpp + '.tmp', out_cpp)
    dropped = rep.get('dropped', {})
    s = f'checks: {nrec} records in {len(seen)} procedures' + (f' and {len(inits)} at the start' if inits else '') + ' (' + ', '.join(f'{v} {k}' for k, v in sorted(tasks.items())) + ')'
    if dropped:
        s += '; not evaluated: ' + ', '.join(f'{v} {k}' for k, v in sorted(dropped.items()))
    if rep.get('unsupported_pieces'):
        s += f'; {rep["unsupported_pieces"]} message pieces printed as ?'
    return s


def build_knobs():
    """The environment's FOLDSIM_* and FSIM_* variables a build reads (all but
    RUNTIME_KNOBS and PATH_KNOBS); a variable naming a file, with its digest."""
    out = []
    for k, v in sorted(os.environ.items()):
        pre = next((x for x in ('FSIM_', 'FOLDSIM_CPU_', 'FOLDSIM_') if k.startswith(x)), None)
        if pre is None or k in PATH_KNOBS or k[len(pre):] in RUNTIME_KNOBS:
            continue
        out.append((k, v, content_digest([('', v)]) if os.path.isfile(v) else ''))
    return out


def open_store():
    """The class cache's store (FOLDSIM_CPU_CACHE), or None."""
    root = os.environ.get('FOLDSIM_CPU_CACHE', '')
    if not root:
        return None
    sys.path.insert(0, foldsim_bin())
    import foldsim_cpu_cache as fcc
    return fcc.ClassCache(root, fcc.parse_size(os.environ.get('FOLDSIM_CPU_CACHE_MAX') or '5G'), None, '', '',
                          verify=os.environ.get('FOLDSIM_CPU_CACHE_VERIFY', '0') not in ('', '0'))


def cxx_identity(store, cxx):
    """A C++ compiler's content digest and version line."""
    exe = shutil.which(cxx[0]) or cxx[0]
    try:
        v = subprocess.run(cxx + ['--version'], capture_output=True, text=True).stdout.splitlines()[:1]
    except OSError:
        v = []
    return [store.tool_digest(exe) if store else exe] + cxx[1:] + v


def batch_cxx_identity(store):
    """The batched backend's C++ compiler (foldsim_cpu_kernels.cxx()), as cxx_identity."""
    sys.path.insert(0, foldsim_bin())
    try:
        import foldsim_cpu_kernels
        return cxx_identity(store, [foldsim_cpu_kernels.cxx()])
    except Exception:   # no compiler: the backend batches nothing, and that is the model
        return ['none']


def target_identity(march):
    if march != 'native':
        return march
    sys.path.insert(0, foldsim_bin())
    import foldsim_cpu_cache as fcc
    return 'native:' + hashlib.sha256(fcc.host_features().encode()).hexdigest()[:16]


def restore_model(store, key, out, top, inc_dir, what, t_start):
    """The model of entry `key` into out (its header as <top>_model.h, its
    description as fsim.json with this directory's paths): its description,
    or None on a miss."""
    stage = os.path.join(out, 'work', 'cached')
    if os.path.isdir(stage):
        shutil.rmtree(stage)
    os.makedirs(stage)
    try:
        if store.fetch(key, stage, 0, {}) is None:
            return None
        info = json.load(open(os.path.join(stage, 'model.json')))
        lib = os.path.join(out, 'libmodel.a')
        os.replace(os.path.join(stage, 'libmodel.a'), lib)
        os.replace(os.path.join(stage, 'model.h'), os.path.join(out, f'{top}_model.h'))
    finally:
        shutil.rmtree(stage, ignore_errors=True)
    info.update(cflags=[f'-I{out}', f'-I{inc_dir}'], ldflags=[lib, '-pthread'], cache=what,
                times_s={'total': round(time.time() - t_start, 2)})
    return info


def store_model(store, key, out, info, seconds):
    """This build's model as entry key (in verify mode: checked against it)."""
    stage = os.path.join(out, 'work', 'cached')
    if os.path.isdir(stage):
        shutil.rmtree(stage)
    os.makedirs(stage)
    try:
        shutil.copyfile(os.path.join(out, 'libmodel.a'), os.path.join(stage, 'libmodel.a'))
        shutil.copyfile(os.path.join(out, info['header']), os.path.join(stage, 'model.h'))
        portable = {k: v for k, v in info.items()
                    if k not in ('stamp', 'raw_stamp', 'cflags', 'ldflags', 'times_s', 'inputs', 'manifest', 'cache')}
        open(os.path.join(stage, 'model.json'), 'w').write(json.dumps(portable, indent=1, sort_keys=True) + '\n')
        store.store(key, stage, 0, {}, MODEL_FILES, seconds, kind='model', name=info['top'])
    finally:
        shutil.rmtree(stage, ignore_errors=True)


def cached_compile(store, base, src, obj, cxx_id):
    """Compiles src to obj (the command base + [-c src -o obj]) unless the
    store has the object of the same preprocessed source, compiler and flags
    (the flags but -I: the preprocessed text is what they found): (command,
    returncode, output, taken from the store)."""
    cmd = base + ['-c', src, '-o', obj]
    key = None
    if store:
        pre = subprocess.run(base + ['-E', '-P', src], capture_output=True)
        if pre.returncode == 0:
            flags = [f for f in base[1:] if not f.startswith('-I')]
            key = 'X' + hashlib.sha256(json.dumps([cxx_id, flags]).encode() + b'\0' + pre.stdout).hexdigest()
            d = os.path.dirname(obj)
            n = os.path.basename(obj)
            stage = os.path.join(d, f'.{n}.cached')
            os.makedirs(stage, exist_ok=True)
            try:
                if not store.verify and store.fetch(key, stage, 0, {}) is not None:
                    os.replace(os.path.join(stage, 'obj.o'), obj)
                    return cmd, 0, '', True
            finally:
                shutil.rmtree(stage, ignore_errors=True)
    t = time.time()
    p = subprocess.run(cmd, capture_output=True, text=True)
    if key and p.returncode == 0:
        stage = os.path.join(os.path.dirname(obj), f'.{os.path.basename(obj)}.store')
        os.makedirs(stage, exist_ok=True)
        try:
            shutil.copyfile(obj, os.path.join(stage, 'obj.o'))
            store.store(key, stage, 0, {}, ('obj.o',), time.time() - t, kind='object', name=os.path.basename(src))
        finally:
            shutil.rmtree(stage, ignore_errors=True)
    return cmd, p.returncode, p.stdout + p.stderr, False


def finish_restored(info, jpath, raw_stamp, stamp, out):
    """A model taken from the cache: its fsim.json, and the build's report."""
    info.update(raw_stamp=raw_stamp, stamp=stamp)
    open(jpath + '.tmp', 'w').write(json.dumps(info, indent=1) + '\n')
    os.replace(jpath + '.tmp', jpath)
    print(f'fsim: {info["top"]}: {len(info["classes"])} classes, {info["instances"]} instances, '
          f'{sum(1 for c in info["classes"].values() if c["batched"])} batched; the model from the cache '
          f'(by its {"preprocessed " if info["cache"] == "preprocessed" else ""}sources) in {info["times_s"]["total"]:.1f} s ({out})', flush=True)


# ---------------------------------------------------------------- build

def build(a):
    t_start = time.time()
    out = os.path.abspath(a.out)
    work = os.path.join(out, 'work')
    os.makedirs(work, exist_ok=True)
    fb = foldsim_bin()
    inc_dir, src_dir = runtime_paths()
    srcs = Sources()
    for f in a.f:
        srcs.add_list(f, False)
    for f in a.F:
        srcs.add_list(f, True)
    srcs.add_args([f'-D{x}' for x in a.D] + [f'-I{x}' for x in a.I] + [f'-y{x}' for x in a.y] + a.files,
                  os.getcwd())
    man = load_manifest(a.manifest)
    # Discovery picks the classes unless the manifest or the command line
    # turns it off; the manifest's tool limits win over the command line's.
    discover = a.discover and man.get('discover', True)
    limits = {k: man.get(k) or getattr(a, k) for k in ('max_generate_steps', 'max_unroll_trip_count')}
    log = open(os.path.join(work, 'build.log'), 'w')
    times = {}

    def lap(name, t):
        times[name] = round(time.time() - t, 2)
        print(f'fsim: {name} {times[name]:.1f} s', flush=True)

    # FIRRTL (Chisel's output): one circuit, lowered by firtool in the
    # extraction (foldsim --format firrtl); nothing to preprocess.
    fmt = source_format(a.format, srcs)
    files = srcs.resolve()
    if fmt == 'firrtl' and (len(files) != 1 or srcs.defines or srcs.incdirs):
        sys.exit('fsim: --format firrtl: one FIRRTL circuit, no defines or include directories')

    # The clocked procedures' prints and immediate assertions, evaluated as Verilator does (a Verilog design; a
    # FIRRTL circuit's are erased by the extraction, as for a fold).
    checks = bool(a.checks) and fmt != 'firrtl'
    # What the model is a function of besides its sources: the overrides, the
    # options that change the model and the tools (every script of the
    # Foldsim installation, its binaries, the backend's tools, the runtime).
    cpu_circt = a.cpu_circt_bin or ''
    backend_bin = cpu_circt or os.environ.get('FOLDSIM_CPU_CIRCT_BIN', '') or \
        os.path.normpath(os.path.join(fb, '..', 'libexec', 'foldsim_cpu'))
    tools = [os.path.join(fb, x) for x in ('foldsim', 'foldsim-opt')] + \
            sorted(os.path.join(fb, x) for x in os.listdir(fb) if x.endswith('.py')) + \
            ([os.path.join(fb, 'foldsim-lift')] if lift_plan(man.get('lift', []), [])[0] else []) + \
            [os.path.join(HERE, x) for x in ('fsim', 'fsim.py', 'fsim_ports.py') if os.path.exists(os.path.join(HERE, x))] + \
            [os.path.join(inc_dir, 'fsim_model.h'), os.path.join(inc_dir, 'fsim_checks.h'),
             os.path.join(src_dir, 'fsim_runtime.cpp'),
             tool(a.circt_bin, 'firtool' if fmt == 'firrtl' else 'circt-verilog')] + \
            [os.path.join(backend_bin, x) for x in ('circt-opt', 'arcilator', 'opt', 'llc')
             if os.path.exists(os.path.join(backend_bin, x))]
    options = {'format': FORMAT, 'language': fmt, 'top': a.top, 'manifest': man, 'discover': discover,
               'limits': limits, 'dpi': content_digest([(os.path.basename(x), os.path.abspath(x)) for x in a.dpi]),
               'cflags': a.cflags, 'opt': a.opt, 'batch_min': a.batch_min, 'activity': a.activity,
               'checks': checks}
    cxx = shlex.split(a.cxx)

    # The sources as they are: each file and the files it includes (None if
    # an include is not known by name), with the defines.
    incs = srcs.incdirs + srcs.libdirs
    closure = [] if fmt == 'firrtl' else include_closure([f for f, _ in files], incs)
    raw = None if closure is None else \
        content_digest([(n, f) for f, n in files] + [(f'{i}|{n}', f) for i, n, f in closure]) + \
        json.dumps(srcs.defines)
    jpath = os.path.join(out, 'fsim.json')
    lib = os.path.join(out, 'libmodel.a')
    try:
        old = json.load(open(jpath)) if not a.force and os.path.exists(lib) else {}
    except (OSError, ValueError):
        old = {}
    # the environment's build knobs (FOLDSIM_CPU_*, ...: the backend reads them) are part of every stamp
    knobs = build_knobs()
    local = json.dumps([options, a.march, a.cxx, cpu_circt, tool_identity(tools), knobs], sort_keys=True)
    raw_stamp = hashlib.sha256((local + raw).encode()).hexdigest() if raw else ''
    if raw_stamp and old.get('raw_stamp') == raw_stamp:
        print(f'fsim: {a.top}: up to date ({out})', flush=True)
        return

    # The model cache (the class cache's store): the model of these sources,
    # by their digest as they are, then (after the preprocessor) as preprocessed.
    store = open_store()
    rkey = None
    if store:
        mbase = json.dumps({'options': options, 'tools': [store.tool_digest(x) for x in tools],
                            'cxx': cxx_identity(store, cxx), 'batch_cxx': batch_cxx_identity(store),
                            'target': target_identity(a.march), 'knobs': knobs}, sort_keys=True)
        model_key = lambda tag, digest: tag + hashlib.sha256((mbase + '\0' + digest).encode()).hexdigest()
        rkey = model_key('R', raw) if raw else None
        hit = store.resolve_alias(rkey, {}) if rkey and not store.verify else None
        info = restore_model(store, hit[0], out, a.top, inc_dir, 'sources', t_start) if hit else None
        if info:
            return finish_restored(info, jpath, raw_stamp, '', out)

    t = time.time()
    if fmt == 'firrtl':
        copies = [f for (f, _) in files]
    else:
        copies = preprocess(a, srcs, work, log)
    lap('preprocess', t)

    # The stamp: the sources as preprocessed (every include and define resolved).
    stamp_in = {'format': FORMAT, 'language': fmt, 'top': a.top, 'sources': file_digest(copies),
                'manifest': man, 'discover': discover, 'limits': limits, 'dpi': [os.path.abspath(x) for x in a.dpi],
                'dpi_digest': file_digest([os.path.abspath(x) for x in a.dpi]) if a.dpi else '',
                'cflags': a.cflags, 'cxx': a.cxx, 'opt': a.opt, 'march': a.march, 'batch_min': a.batch_min,
                'activity': a.activity, 'checks': checks,
                'cpu_circt_bin': cpu_circt, 'tools': tool_identity(tools), 'knobs': knobs}
    stamp = hashlib.sha256(json.dumps(stamp_in, sort_keys=True).encode()).hexdigest()
    if old.get('stamp') == stamp:
        print(f'fsim: {a.top}: up to date ({out})', flush=True)
        return
    pkey = None
    if store:
        pkey = model_key('M', content_digest([(os.path.basename(c), c) for c in copies]))
        info = restore_model(store, pkey, out, a.top, inc_dir, 'preprocessed', t_start) if not store.verify else None
        if info:
            if rkey:
                store.alias(rkey, pkey, {})
            return finish_restored(info, jpath, raw_stamp, stamp, out)

    srcs_f = os.path.join(work, 'srcs.f')
    # The classes: those discovery finds on the imported design
    # (foldsim --discover, docs/fsim.md 2.1), and the manifest's (forced).
    lift_units, classes, left_out = lift_plan(man.get('lift', []), man.get('classes', []))
    if left_out:
        print(f'fsim: lift units {", ".join(left_out)}: nothing to lift (no port= promotion); '
              'their classes are their modules', flush=True)

    t = time.time()
    gen = os.path.join(work, 'gen')
    cmd = [os.path.join(fb, 'foldsim')] + (['--format', 'firrtl', '--src', copies[0]] if fmt == 'firrtl' else
                                           ['--srcs', srcs_f]) + \
          ['--top', a.top, '--out', gen, '--static', '--models-only', '--keep-memories']
    if a.circt_bin:
        cmd += ['--circt-bin', a.circt_bin]
    checks_json = os.path.join(work, 'checks.json')
    if os.path.exists(checks_json):
        os.remove(checks_json)   # (an earlier build's)
    if checks:
        cmd += ['--sim-checks', checks_json]
    if man.get('nest'):
        cmd += ['--nest']
    for k, v in limits.items():
        cmd += [f'--{k.replace("_", "-")}', str(v)]
    if lift_units:
        cmd += [f'--lift-unit={u}' for u in lift_units] + ['--lift-python', a.lift_python]
    if discover:
        cmd += ['--discover'] + [f'--discover-exclude={x}' for x in man.get('exclude', [])]
        for k, v in man.get('thresholds', {}).items():
            cmd += [f'--discover-{k.replace("_", "-")}', str(v)]
    cmd += classes
    run(cmd, log, step='foldsim (class extraction)')
    disc = json.load(open(os.path.join(gen, 'discovery.json'))) if discover else {}
    lap('extract', t)

    # The range direction of the top's unpacked array ports (the IR keeps only
    # their element count), asked of the import (fsim_ports.py ranges: a probe
    # bound into the top, its parameters each port's $left and $right),
    # beside the backend.
    sys.path.insert(0, HERE)
    os.environ.setdefault('FOLDSIM_BIN', fb)
    import fsim_ports
    arrays = [p[1] for p in fsim_ports.top_ports(os.path.join(gen, 'models.mlir'), a.top)
              if p[2] == 'array' and p[3] > 1]
    ranges_job = None
    ranges = {}
    if arrays and fmt == 'firrtl':
        # (A FIRRTL vector has no declared range: its element i is the array's
        # element i, as a descending SV range's.)
        ranges = {p: 'desc' for p in arrays}
    elif arrays:
        rcmd = [sys.executable, os.path.join(HERE, 'fsim_ports.py'), 'ranges',
                '--circt-verilog', tool(a.circt_bin, 'circt-verilog'), '--srcs', srcs_f, '--top', a.top,
                '--work', work, '--max-generate-steps', str(limits['max_generate_steps'])] + arrays
        ranges_job = subprocess.Popen(rcmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)

    t = time.time()
    cpu = os.path.join(work, 'cpu')
    cmd = [sys.executable, os.path.join(fb, 'foldsim_cpu.py'), '--models', os.path.join(gen, 'models.mlir'),
           '--top', a.top, '--out', cpu, '--jobs', str(a.jobs), f'--opt={a.opt}', f'--march={a.march}',
           '--batch-min', str(a.batch_min), '--activity', str(a.activity)]
    if cpu_circt:
        cmd += ['--circt-bin', cpu_circt]
    run(cmd, log, step='foldsim_cpu.py (CPU backend)')
    lap('compile', t)

    t = time.time()
    eng = json.load(open(os.path.join(cpu, 'engine.json')))
    top_unit = eng['modules'][a.top]['unit']
    if ranges_job:
        rout, rerr = ranges_job.communicate()
        log.write(f'$ (port ranges) {rerr}')
        if ranges_job.returncode:
            sys.exit(f'fsim: the top\'s port ranges failed: {rerr.strip()[-1000:]}')
        ranges = json.loads(rout)
    hdr = os.path.join(out, f'{a.top}_model.h')
    mcpp = os.path.join(work, f'{a.top}_model.cpp')
    pinfo = fsim_ports.generate(os.path.join(gen, 'models.mlir'), os.path.join(cpu, 'units', str(top_unit), 'state.json'),
                                a.top, hdr + '.tmp', mcpp, header_name=os.path.basename(hdr), ranges=ranges,
                                checks=checks)
    os.replace(hdr + '.tmp', hdr)
    # The engine's header, beside the model's (the model's source includes it).
    shutil.copy(os.path.join(cpu, 'fscpu_engine.h'), os.path.join(work, 'fscpu_engine.h'))

    obj = os.path.join(work, 'obj')
    if os.path.isdir(obj):
        shutil.rmtree(obj)
    os.makedirs(obj)
    cxx_id = cxx_identity(store, cxx) if store else None
    # The engine and the adapter run every cycle: the same optimization level and target as the
    # model's own code (--opt, --march).
    base = cxx + ['-std=c++17', a.opt or '-O2', '-fPIC', '-pthread', '-DNDEBUG', f'-I{out}', f'-I{work}', f'-I{cpu}',
                  f'-I{inc_dir}'] + ([f'-march={a.march}'] if a.march else [])
    jobs = [(os.path.join(cpu, 'engine.cpp'), 'engine.o', []), (mcpp, 'model.o', []),
            (os.path.join(src_dir, 'fsim_runtime.cpp'), 'fsim_runtime.o', [])]
    if checks:
        ccpp = os.path.join(work, 'fsim_checks.cpp')
        print(f'fsim: {gen_checks(checks_json, ccpp)}', flush=True)
        jobs.append((ccpp, 'checks.o', []))
    for k, f in enumerate(a.dpi):
        jobs.append((os.path.abspath(f), f'dpi{k}_{os.path.splitext(os.path.basename(f))[0]}.o', shlex.split(a.cflags)))

    def cc(j):
        src, o, extra = j
        return cached_compile(store, base + extra, src, os.path.join(obj, o), cxx_id)
    with cf.ThreadPoolExecutor(a.jobs) as ex:
        for cmd, rc, txt, kept in ex.map(cc, jobs):
            log.write(f'$ {" ".join(shlex.quote(c) for c in cmd)}{"  (object from the cache)" if kept else ""}\n{txt}')
            if rc:
                log.flush()
                sys.exit(f'fsim: {os.path.basename(cmd[-3])} did not compile; see {log.name}')
    # The classes' objects, each under a name of its own in the archive; the
    # activity objects (ma.o, --activity) after all the others, so that the
    # code an instance runs with its plain object stays as close together as
    # without them (interleaved, the c1 sgemm rtlsim run lost 10 % with every
    # instance on its plain object).
    members = [os.path.join(obj, j[1]) for j in jobs]
    for second in (False, True):
        for k in sorted(os.listdir(os.path.join(cpu, 'units')), key=int):
            for f in sorted(os.listdir(os.path.join(cpu, 'units', k))):
                if f.endswith('.o') and (f == 'ma.o') == second:
                    dst = os.path.join(obj, f'u{k}_{f}')
                    os.link(os.path.join(cpu, 'units', k, f), dst)
                    members.append(dst)
    if os.path.exists(lib + '.tmp'):
        os.remove(lib + '.tmp')
    run([os.environ.get('AR', 'ar'), 'rcs', lib + '.tmp'] + members, log, step='ar')
    os.replace(lib + '.tmp', lib)
    lap('link', t)

    info = {
        'format': FORMAT, 'stamp': stamp, 'top': a.top, 'class': pinfo['class'],
        'header': os.path.basename(hdr), 'library': os.path.basename(lib),
        'cflags': [f'-I{out}', f'-I{inc_dir}'], 'ldflags': [lib, '-pthread'],
        'ports': {k: pinfo[k] for k in ('ports', 'inputs', 'outputs', 'clock')},
        'classes': {n: {'instances': m['instances'], 'unit': m['unit'], 'state_bytes': m['state_bytes'],
                        'batched': os.path.exists(os.path.join(cpu, 'units', str(m['unit']), 'batch.o'))}
                    for n, m in eng['modules'].items()},
        'instances': eng['instances'], 'copies_per_cycle': eng['links'], 'levels': eng['levels'],
        'compared_links': eng.get('compared_links', 0),
        'manifest': os.path.abspath(a.manifest) if a.manifest else '',
        'discovery': {'on': discover, 'classes': disc.get('classes', []), 'nest': disc.get('nest', False),
                      'units': lift_units,
                      'forced': [c for c in classes if c not in disc.get('classes', [])]},
        'sources': len(copies), 'times_s': dict(times, total=round(time.time() - t_start, 2)),
        'inputs': stamp_in, 'raw_stamp': raw_stamp,
    }
    open(jpath + '.tmp', 'w').write(json.dumps(info, indent=1) + '\n')
    os.replace(jpath + '.tmp', jpath)
    if store:
        store_model(store, pkey, out, info, time.time() - t_start)
        if rkey:
            store.alias(rkey, pkey, {})
        store.evict()
        if store.mismatches:
            sys.exit('fsim: the model cache\'s entries differ from this build (FOLDSIM_CPU_CACHE_VERIFY):\n' +
                     '\n'.join(store.mismatches))
    print(f'fsim: {a.top}: {len(eng["modules"])} classes, {eng["instances"]} instances, '
          f'{sum(1 for c in info["classes"].values() if c["batched"])} batched; built in '
          f'{info["times_s"]["total"]:.1f} s ({out})', flush=True)


# ---------------------------------------------------------------- info

def info(a):
    j = json.load(open(os.path.join(a.dir, 'fsim.json')))
    if a.cflags:
        print(' '.join(j['cflags']))
        return
    if a.ldflags:
        print(' '.join(j['ldflags']))
        return
    print(f'top {j["top"]}: class {j["class"]} in {j["header"]}, library {j["library"]}')
    p = j['ports']
    print(f'ports: {p["ports"]} ({p["inputs"]} inputs, {p["outputs"]} outputs, clock {p["clock"]})')
    print(f'instances {j["instances"]}, copies per cycle {j["copies_per_cycle"]}, combinational levels '
          f'{j["levels"]}, compared links {j["compared_links"]}')
    d = j.get('discovery', {})
    disc, forced = set(d.get('classes', [])), set(d.get('forced', []))
    print(f'classes: {len(disc)} discovered' + (f', {len(forced)} forced by the manifest' if forced else '')
          + ('' if d.get('on', False) else ' (discovery off)') + (', nested' if d.get('nest') else '')
          + (f'; lift units: {", ".join(d["units"])}' if d.get('units') else ''))

    def origin(n):
        base = n[:-len('_model')] if n.endswith('_model') else n
        o = 'discovered' if base in disc else 'manifest' if base in forced else 'top' if base == j['top'] else ''
        return o + (' (logic)' if base != n and o else '')
    print(f'{"class":52} {"inst":>6} {"state B":>9}  batched  origin')
    for n, c in sorted(j['classes'].items(), key=lambda x: x[1]['unit']):
        print(f'{n:52} {c["instances"]:6} {c["state_bytes"]:9}  {"yes" if c["batched"] else "no ":7}  {origin(n)}')
    print('build (s): ' + ', '.join(f'{k} {v}' for k, v in j['times_s'].items()))
    print(f'sources {j["sources"]}, manifest {j["manifest"] or "(none)"}, stamp {j["stamp"][:16]}')


def cache_cli(argv):
    """`fsim cache stats|prune ...`: the CPU backend's class cache (foldsim_cpu_cache.py)."""
    sys.path.insert(0, foldsim_bin())
    import foldsim_cpu_cache
    foldsim_cpu_cache.cli(argv, prog='fsim cache')


def main():
    if sys.argv[1:2] == ['cache']:   # its own arguments (stats, prune and theirs): foldsim_cpu_cache.cli
        return cache_cli(sys.argv[2:])
    ap = argparse.ArgumentParser(prog='fsim', description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest='cmd', required=True)
    b = sub.add_parser('build', help='compile a design into a model library')
    b.add_argument('--top', required=True)
    b.add_argument('--out', required=True)
    b.add_argument('-f', action='append', default=[], metavar='LIST', help='a source list (paths relative to the cwd)')
    b.add_argument('-F', action='append', default=[], metavar='LIST', help='a source list (paths relative to it)')
    b.add_argument('-D', action='append', default=[], metavar='NAME[=V]')
    b.add_argument('-I', action='append', default=[], metavar='DIR', help='an include directory')
    b.add_argument('-y', action='append', default=[], metavar='DIR',
                   help='a library directory: its .v/.sv files are sources; also an include directory')
    b.add_argument('--dpi', action='append', default=[], metavar='FILE',
                   help='C/C++ source of DPI functions, compiled into the library (with --cflags)')
    b.add_argument('--cflags', default='', help='compiler flags for the --dpi sources')
    b.add_argument('--jobs', type=int, default=len(os.sched_getaffinity(0)))
    b.add_argument('--manifest', default='', help='overrides of the classes discovery picks: forced and excluded '
                   'classes, discovery\'s thresholds, lift units, tool limits (Foldsim manifest format)')
    b.add_argument('--circt-bin', default=os.environ.get('CIRCT_BIN', ''),
                   help='circt-verilog and the import\'s tools (default CIRCT_BIN, else PATH)')
    b.add_argument('--cpu-circt-bin', default=os.environ.get('FSIM_CIRCT_BIN', os.environ.get('FOLDSIM_CPU_CIRCT_BIN', '')),
                   help='circt-opt, arcilator, opt and llc of the backend (default FSIM_CIRCT_BIN or '
                        'FOLDSIM_CPU_CIRCT_BIN, else the Foldsim installation\'s)')
    b.add_argument('--lift-python', default=os.environ.get('LIFT_PYTHON', 'python3'),
                   help='a python with pyslang, for a manifest\'s lift unit with a port= promotion '
                        '(default LIFT_PYTHON); nothing else needs one')
    b.add_argument('--cxx', default=os.environ.get('CXX', 'c++'))
    b.add_argument('--opt', default='-O3')
    b.add_argument('--march', default=os.environ.get('FOLDSIM_CPU_MARCH') or 'native',
                   help='the classes\' target CPU (default FOLDSIM_CPU_MARCH, else native; e.g. x86-64-v3 for a '
                        'class cache that machines of several CPUs share)')
    b.add_argument('--batch-min', type=int, default=int(os.environ.get('FSIM_BATCH_MIN', '2')),
                   help='batch every class of at least this many instances where the backend takes it '
                        '(default 2: multi-instance classes; 1: every class; 0: none)')
    b.add_argument('--activity', type=int, metavar='N',
                   default=int(os.environ.get('FSIM_ACTIVITY_REGION') or os.environ.get('FOLDSIM_CPU_ACTIVITY_REGION') or 150),
                   help='activity-driven evaluation inside each class (cpu_backend.md 2.4): its logic in regions '
                        'of about N operations, each evaluated only if a value it reads changed; 0: off '
                        '(default FSIM_ACTIVITY_REGION, else 150; off with a warning if the arcilator has no '
                        '--activity; the run-time FSIM_ACTIVITY picks the objects an instance runs)')
    b.add_argument('--no-checks', dest='checks', action='store_false',
                   default=os.environ.get('FSIM_CHECKS', '1') != '0',
                   help='erase the clocked procedures\' prints and immediate assertions instead of evaluating them '
                        '(default: evaluated as Verilator does, docs/fsim.md 2.2; FSIM_CHECKS=0 is the same)')
    b.add_argument('--no-discover', dest='discover', action='store_false',
                   default=os.environ.get('FSIM_DISCOVER', '1') != '0',
                   help='no class discovery: the manifest\'s classes and lift units only (FSIM_DISCOVER=0)')
    b.add_argument('--max-generate-steps', type=int, default=4194304, metavar='N',
                   help='slang\'s bound on the blocks a generate loop makes (default 4194304; the manifest\'s '
                        '[rtl] max_generate_steps wins)')
    b.add_argument('--max-unroll-trip-count', type=int, default=8192, metavar='N',
                   help='the import\'s bound on a loop\'s iterations it unrolls (default 8192; the manifest\'s '
                        '[rtl] max_unroll_trip_count wins)')
    b.add_argument('--format', choices=('auto', 'sv', 'firrtl'), default='auto',
                   help='the sources\' language: sv (SystemVerilog), firrtl (one FIRRTL circuit, .fir or FIRRTL '
                        'dialect .mlir: Chisel\'s output, lowered by firtool), or auto (default): firrtl if the '
                        'sources are one .fir or .fir.mlir file, else sv')
    b.add_argument('--force', action='store_true', help='rebuild even if the stamp is unchanged')
    b.add_argument('files', nargs='*')
    c = sub.add_parser('cache', help='the class cache (FOLDSIM_CPU_CACHE): stats, prune (fsim cache -h)')
    c.add_argument('args', nargs=argparse.REMAINDER)
    i = sub.add_parser('info', help='a built model: classes, instances, build times, schedule')
    i.add_argument('dir')
    i.add_argument('--cflags', action='store_true', help='print the harness\'s compile flags')
    i.add_argument('--ldflags', action='store_true', help='print the harness\'s link flags')
    a = ap.parse_args()
    if a.cmd == 'build':
        build(a)
    elif a.cmd == 'cache':
        cache_cli(a.args)
    else:
        info(a)


if __name__ == '__main__':
    main()
