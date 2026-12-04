#!/usr/bin/env python3
"""Compile a target to a foldsim simulator, with CIRCT and foldsim-opt.

usage: foldsim --srcs <srcs.f> --top <top> --out <dir> [--circt-bin <dir>]
               [--foldsim-bin <dir>] <class> [<class> ...]
       foldsim --manifest <design.toml> --out <dir> [<option> ...]

A target manifest (foldsim_manifest.py) holds a design's whole recipe: its
RTL, classes, environment sinks, memory policy and platform binding; the
command line overrides any of it.

CIRCT (circt-verilog, circt-opt, firtool) comes from --circt-bin or PATH, and
foldsim-opt from --foldsim-bin, the directory of this driver, or PATH.

The target is imported with circt-verilog and flattened, but for the classes:
the modules simulated as models of their own, each class's instances threaded
through one copy (FAME-5). A class may contain others. Each module with class
instances, innermost first, is cut into a netlist of its own logic and the
models (foldsim-extract-models); the target's netlist is then composed into the
simulator (foldsim-compose): one threaded module per class, the rest of the
target as a model of one thread, and a fabric of token channels between them.
A class `A+B` is two modules of the same parent whose instances are paired and
simulated as one model (foldsim-fuse-models): what they exchange combinationally
both ways then takes a thread one host cycle, not a round trip through channels.

Writes <out>/foldsim_sim.sv, the module `foldsim_sim` with a channel per target
port (`<port>_valid`, `_ready`, `_bits`) and a `profile_finish` bit per class;
<out>/foldsim_sim.json, its port list and the classes' thread counts, in the
order of those bits; and <out>/foldsim_sim.vh, their number for the kernel.
With FoldScout's run-time inputs both also describe those (`foldscout` and
FOLDSIM_CFG_*: each input's kind, bits, legal values and default, and the
frame at each combination of counts) for the kernel's configuration
registers and a host.
"""
import argparse
import collections
import fnmatch
import json
import math
import os
import re
import shlex
import shutil
import subprocess
import sys
import time

# Passes each model gets before it is threaded: state no output observes
# (foldsim-remove-dead-state: an unconnected counter and its cone), register constants, shared
# adders and narrowed low bits matter for area once every register of a model
# is replicated per thread. A conditional write of one array element becomes a
# select per element, and sorting lets CSE merge duplicates whose users come
# first in a module body.
# Zero-width values first (beacon-fold-zero-width): an import keeps them where
# a parameter sizes a field to nothing (a one-entry table indexed by a one-bit
# number), and firtool emits neither their compares nor their constants.
OPTIMIZE = ['hw.module(hw-expand-array-writes)', 'hw.module(beacon-fold-zero-width)',
            'hw.module(foldsim-remove-dead-state)',
            'hw.module(seq-reg-const-prop)',
            'hw.module(comb-share-adders)', 'canonicalize', 'hw.module(comb-low-bits-narrowing)',
            'canonicalize', 'foldsim-sort', 'cse']

# The simulator's byte-masked memories as 64-bit columns, one RAM byte lane
# per byte (foldsim-split-masked-memories).
SPLIT = 'hw.module(foldsim-split-masked-memories)'

# Logic of up to this many ops that drives a model's input from other models
# is computed in the model, so the input comes from them directly rather than
# through the parent's model.
ABSORB_LOGIC = 64

# A diagnostic of foldsim-fold-static is on the netlist: without this, MLIR
# prints the whole netlist after it.
NO_OP_DUMP = '--mlir-print-op-on-diagnostic=false'

# The host caches of the virtual memories (--vmem-cache-rows): sized in
# foldsim_storage.py, beside the block-RAM table they are priced by.
sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
from foldsim_storage import VMEM_CACHE_BUDGET, bram36, vmem_cache_rows  # noqa: E402
import foldsim_storage  # noqa: E402
import foldsim_manifest  # noqa: E402


# One argument longer than the kernel lets an argument be (a large design's port lists in a pass pipeline)
# goes to foldsim-opt in a response file, whichever call here runs it. FOLDSIM_LONG_ARGUMENT: the length
# from which it does (default 100,000; smaller for a test on a small design).
_spawn = subprocess.run
LONG_ARG = int(os.environ.get('FOLDSIM_LONG_ARGUMENT', 100000))


def _spawn_long(cmd, *args, **kw):
    _spawn = kw.pop('spawn', globals()['_spawn'])
    if isinstance(cmd, (list, tuple)) and os.path.basename(str(cmd[0])).startswith('foldsim-opt') \
            and any(isinstance(x, str) and len(x) > LONG_ARG for x in cmd):
        import tempfile
        fd, rsp = tempfile.mkstemp(suffix='.args')
        with os.fdopen(fd, 'w') as f:
            f.write('\n'.join('"' + x.replace('\\', '\\\\').replace('"', '\\"') + '"' for x in cmd[1:]) + '\n')
        try:
            return _spawn([cmd[0], '@' + rsp], *args, **kw)
        finally:
            os.remove(rsp)
    return _spawn(cmd, *args, **kw)


subprocess.run = _spawn_long


def run(cmd, check=True, **kw):
    print('+', ' '.join(cmd), file=sys.stderr)
    return subprocess.run(cmd, check=check, text=True, **kw)


def run_why(cmd):
    """A step that may fail: run as run(check=False), its output passed through; and, when it fails, the reason
    the compiler gave (its first `error:` message, without the location) for the caller's refusal, so a
    refusal by name is not hidden behind the step's summary."""
    r = run(cmd, check=False, capture_output=True)
    sys.stdout.write(r.stdout)
    sys.stderr.write(r.stderr)
    if not r.returncode:
        return r, ''
    m = re.search(r'error: (.*)', r.stderr)
    return r, f' ({m.group(1).strip()})' if m else ''


def publish(src, public):
    """The design with only the `public` modules public."""
    s = re.sub(r'hw\.module @', 'hw.module private @', src)
    for m in public:
        s, n = re.subn(r'hw\.module private @' + re.escape(m) + r'\(', f'hw.module @{m}(', s, count=1)
        if not n:
            sys.exit(f'no module {m} in the design')
    return s


INSTANCE = re.compile(r'hw\.instance "([^"]+)"( sym @\S+)? @([\w$.]+)\(')


# `--class-at TAG@inner:GLOB`: innermost matches only (a word every shell
# passes through, unlike a sign).
INNER = 'inner:'
# `--class-at TAG@nest:GLOB`: the class's own instances are searched too, so a
# class may hold classes (an arbiter whose per-output buffers are a class).
NEST = 'nest:'


def count_read_first(text, top, counts, nest=False):
    """FoldScout, a run-time count's form: the models of `--runtime-counts`
    whose shape qualifies have their last instance (in the order of the names,
    a run of digits a number, as the count takes them) read first
    (foldsim-fold-static count-read-first): it is numbered second, so every
    count keeps it, and at a count n it stands for instance n - 1, reading the
    last of the others kept, where the design's instance n - 1 reads instance
    n - 2. What reads the last instance then reads one place at every count:
    the schedule evaluates it first, as in the design built for n alone, and
    the rest of the count runs during the environment's round trip, in the
    model's own copies (no instance more).

    A shape qualifies by the design's structure alone: one model (not models
    in lock step), a module of the design (not a --class-at class), not
    nested (`nest`), every count at least 2 (at 1 the one instance would be
    the first and the last), its instances under one parent, where logic
    other than the model reads the last instance (else nothing waits for it)
    and reads no other instance that some count leaves out (those reads
    would need an instance for every count), and no input of the last
    instance a constant of its own (each unit's number wired in: it would
    have to follow the count). Any other shape keeps the count's one form as
    it is, the reason printed. Returns the qualifying models."""
    lines = text.split('\n')
    span, last = {}, None
    for i, line in enumerate(lines):
        m = re.match(r'  hw\.module (?:private )?@([\w$.]+)\(', line)
        if m:
            span[m.group(1)] = [i, None]
            last = m.group(1)
        elif line == '  }' and last and span[last][1] is None:
            span[last][1] = i
    body = {mod: [(i, m.group(1), m.group(3)) for i in range(s, e) for m in [INSTANCE.search(lines[i])] if m]
            for mod, (s, e) in span.items() if e is not None}

    def paths(mod, path, model, found):
        for i, name, callee in body.get(mod, ()):
            p = f'{path}.{name}' if path else name
            if callee == model:
                found.append((p, mod, path, i))
            else:
                paths(callee, p, model, found)
        return found

    def key(name):
        return [(int(t) + 1, '') if t.isdigit() else (0, t) for t in re.findall(r'\d+|\D+', name)]

    def shape(entry):
        """None where the entry qualifies, else the reason it does not."""
        head, eq, listed = entry.partition('=')
        model, _, least = head.partition(':')
        if nest:
            return 'the counts are nested'
        if '+' in model:
            return 'models counted in lock step'
        if model not in span:
            return 'the model is not a module of the design (a class of --class-at)'
        found = sorted(paths(top, '', model, []), key=lambda f: key(f[0]))
        least = int(least or 1)
        if eq:
            _, _, pairs = listed.partition('@')
            served = [pair.split('=') for pair in pairs.split('/')]
            served = [c for *_, c in served]
        else:
            served = [str(n) for n in range(least, len(found) + 1)]
        if least < 2 or any(not c.isdigit() or int(c) < 2 for c in served):
            return 'a count of 1 is served (the one instance would be the first and the last)'
        if len(found) < 3:
            return 'two instances: nothing moves'
        if any(int(c) > len(found) for c in served) or least > len(found):
            return 'a count of more than its instances (refused as it is)'
        if len({(mod, path) for _, mod, path, _ in found}) != 1:
            return 'its instances are under several parents'
        s, e = span[found[0][1]]
        parent = lines[s:e + 1]
        rows = [i - s for _, _, _, i in found]

        # What each instance gives (its op's results) and whether a line that is not an instance of
        # the model reads it.
        def read_outside(row):
            lhs = parent[row].split('= hw.instance')[0] if '= hw.instance' in parent[row] else ''
            names = [n.split(':')[0] for n in re.findall(r'%[\w.$-]+(?::\d+)?', lhs)]
            if not names:
                return False
            use = re.compile('|'.join(re.escape(n) + r'(?![\w.$-])' for n in names))
            return any(use.search(line) for k, line in enumerate(parent) if k not in rows)
        if not read_outside(rows[-1]):
            return 'nothing outside the model reads the last instance'
        if any(read_outside(row) for row in rows[least - 1:-1]):
            return 'logic outside the model reads instances that a count leaves out'
        consts = dict(re.findall(r'^\s*(%[\w.$#-]+) = hw\.constant (-?\w+)', '\n'.join(parent), re.M))
        ops = [dict(re.findall(r'(\w+): (%[\w.$#-]+):', parent[row][INSTANCE.search(parent[row]).end():]
                               .split(') ->')[0])) for row in rows]
        for name, value in ops[-1].items():
            if value in consts and any(consts.get(o.get(name)) != consts[value] for o in ops[least - 1:]):
                return f"input '{name}' of the last instance is a constant of its own"
        return None

    models = []
    for entry in counts.split(','):
        why = shape(entry)
        if why:
            print(f"foldsim: runtime count {entry.partition('=')[0]}: the last instance is not read first: {why}",
                  file=sys.stderr)
        else:
            models.append(entry.partition('=')[0].partition(':')[0])
    return models


def class_at(text, top, specs):
    """`--class-at TAG@GLOB`: the instances whose path from `top` (instance
    names joined by '.') matches GLOB become a class of their own. The modules
    along their paths that other instances share are copied, so that the
    matched instances alone change module; each parameter set of them (each
    module they were instances of) becomes a module named TAG, or TAG_<k> for
    several, in the order first met. The first GLOB that matches takes an
    instance; a GLOB may match none. A GLOB written `inner:GLOB` takes only an
    innermost match: an instance with a match of any GLOB below it is not
    taken, the walk goes on below it (a tree of arbiters whose size depends on
    the configuration: its slices one class and its root another, or the
    whole tree where it is one arbiter). A GLOB written `nest:GLOB` takes its
    match as a class and goes on searching below it, so that the class holds
    the classes the other GLOBs make of its own instances. Several GLOBs may
    share a TAG. Returns the design and the new modules' names."""
    lines = text.split('\n')
    span, order = {}, []
    for i, line in enumerate(lines):
        m = re.match(r'  hw\.module (?:private )?@([\w$.]+)\(', line)
        if m:
            span[m.group(1)] = [i, None]
            order.append(m.group(1))
        elif line == '  }' and order and span[order[-1]][1] is None:
            span[order[-1]][1] = i
    for tag, _ in specs:
        if tag in span:
            sys.exit(f'--class-at {tag}: a module of the design has that name')
    if top not in span:
        sys.exit(f'--class-at: no module {top}')

    def instances(mod):
        s, e = span[mod]
        return [(i - s, m.group(1), m.group(3)) for i in range(s, e)
                for m in [INSTANCE.search(lines[i])] if m]
    body = {m: instances(m) for m in span}
    # Every instance walked from the top, the search descending only below
    # unmatched instances. What a module's instance needs changed below it is
    # its variant: the (relative line, new callee) pairs of its instance ops,
    # a matched one becoming its tag's class and an unmatched one a variant of
    # its own module. Instances of a module that need the same variant share
    # one module (the instances of a class with several instances, say a
    # crossbar inside each core), so that a module is copied only for another
    # variant or where an instance of it keeps it unchanged.
    variant_id = {}         # (module, changes) -> variant number
    variants = {}           # module -> [changes], in the order first met
    kept = set()            # modules some instance keeps unchanged
    leaves = []             # (tag, leaf module), every matched instance
    sys.setrecursionlimit(max(10000, sys.getrecursionlimit()))

    nested = [g.startswith(NEST) for _, g in specs]
    specs = [(t, g[len(NEST):] if n else g) for (t, g), n in zip(specs, nested)]
    innermost = [g.startswith(INNER) for _, g in specs]
    globs = [(t, g[len(INNER):] if inner else g) for (t, g), inner in zip(specs, innermost)]

    def mod_of(leaf):
        """A leaf is its module, or (module, variant) for a `nest:` class
        whose own instances changed."""
        return leaf[0] if isinstance(leaf, tuple) else leaf

    def match(p):
        return next((k for k, (_, g) in enumerate(globs) if fnmatch.fnmatchcase(p, g)), None)

    def below(mod, path):
        """Whether an instance below `mod` (at `path`) matches a GLOB."""
        for _, name, callee in body.get(mod, ()):
            p = f'{path}.{name}'
            if match(p) is not None or below(callee, p):
                return True
        return False

    def walk(mod, path):
        changes = []
        for rel, name, callee in body[mod]:
            p = f'{path}.{name}' if path else name
            k = match(p)
            if k is not None and innermost[k] and below(callee, p):
                k = None
            tag = globs[k][0] if k is not None else None
            if tag:
                leaf = callee
                if nested[k] and callee in body:
                    v = walk(callee, p)
                    if v is not None:
                        leaf = (callee, v)
                leaves.append((tag, leaf))
                changes.append((rel, ('class', tag, leaf)))
            elif callee in body:
                v = walk(callee, p)
                if v is None:
                    kept.add(callee)
                else:
                    changes.append((rel, ('mod', callee, v)))
        if not changes:
            return None
        key = (mod, tuple(changes))
        if key not in variant_id:
            variant_id[key] = len(variants.setdefault(mod, []))
            variants[mod].append(key[1])
        return variant_id[key]
    walk(top, '')
    # A glob a configuration has no instance for is not an error: one class
    # list serves configurations whose crossbars take different forms.
    for t in dict.fromkeys(t for t, _ in specs):
        if all(tag != t for tag, _ in leaves):
            print(f'class-at {t}: no instance matches {" or ".join(g for u, g in specs if u == t)}',
                  file=sys.stderr)
    # Each parameter set a module of its own, named after the tag.
    groups = {}
    for tag, leaf in leaves:
        groups.setdefault(tag, [])
        if leaf not in groups[tag]:
            groups[tag].append(leaf)
    name = {(t, l): t if len(ls) == 1 else f'{t}_{k}'
            for t, ls in groups.items() for k, l in enumerate(ls)}
    for (tag, leaf), new in name.items():
        if new in span:
            sys.exit(f'--class-at {tag}: a module of the design is named {new}')

    # A variant's module: the module itself when no instance keeps it and it
    # is its first variant, a copy `<module>__at<k>` otherwise, numbered in the
    # order the walk finished them.
    vname, copies = {}, 0
    for (mod, _), v in variant_id.items():
        if v == 0 and mod not in kept:
            vname[(mod, v)] = mod
        else:
            vname[(mod, v)] = f'{mod}__at{copies}'
            copies += 1
    for (mod, _), new in vname.items():
        if new != mod and new in span:
            sys.exit(f'--class-at: a module of the design is named {new}')

    end = max(i for i, line in enumerate(lines) if line == '}')

    def copy(mod, new):
        nonlocal end
        s, e = span[mod]
        text = lines[s:e + 1]
        text[0] = text[0].replace(f'@{mod}(', f'@{new}(', 1)
        span[new] = [end, end + e - s]
        lines[end:end] = text
        end += len(text)

    # Copies first, from the modules as they were; then each variant's
    # instance ops pointed at their new callees.
    for (mod, v), new in vname.items():
        if new != mod:
            copy(mod, new)
    for (tag, leaf), new in name.items():
        copy(mod_of(leaf), new)

    def retarget(mod, rel, new):
        i = span[mod][0] + rel
        m = INSTANCE.search(lines[i])
        lines[i] = lines[i][:m.start(3)] + new + lines[i][m.end(3):]

    for (mod, v), new in vname.items():
        for rel, (kind, a1, a2) in variants[mod][v]:
            retarget(new, rel, name[(a1, a2)] if kind == 'class' else vname[(a1, a2)])
    # A `nest:` class's copy takes its own instances' changes.
    for (tag, leaf), new in name.items():
        if isinstance(leaf, tuple):
            for rel, (kind, a1, a2) in variants[leaf[0]][leaf[1]]:
                retarget(new, rel, name[(a1, a2)] if kind == 'class' else vname[(a1, a2)])
    for (tag, leaf), new in name.items():
        n = sum(1 for t, l in leaves if (t, l) == (tag, leaf))
        print(f'class-at {tag}: {new} ({mod_of(leaf)}) x{n}', file=sys.stderr)
    return '\n'.join(lines), list(name.values())


def class_auto(text, top, classes, min_count, min_ops, deep=False, fused=()):
    """`--class-auto N[:OPS]`: the level's replicated instances as classes. What stays
    in the simulator level (outside every class) and is replicated by the design's
    generate loops (instance paths equal but for their indices, one module) grows
    with the design's size: per port, per bank, per core. Each such group of at
    least N instances, of at least OPS operations (the module and every module
    below it) and with no class below it, becomes a class of its own (an
    `--class-at TAG@GLOB` of its paths, the indices `*`), outermost first: the
    level then holds one copy's logic a group, folded like any class. A group
    holding a member of a fused class (`A+B`, the pair one parent must
    instantiate) is never taken: nesting it would part the pair. Returns
    the specs ([(tag, glob)]) and one line a group for the report.
    With `deep` (the arbiters sized by ports and banks), a group with
    classes below it is taken too, as a `nest:` class holding them: what the
    level keeps of an arbiter whose slices are classes (a cache's per-bank
    request crossbar: N banks x N inputs) folds to one copy as well."""
    lines = text.split('\n')
    span, cur = {}, None
    for i, line in enumerate(lines):
        m = re.match(r'  hw\.module (?:private )?@([\w$.]+)\(', line)
        if m:
            cur = m.group(1)
            span[cur] = [i, None]
        elif line == '  }' and cur:
            span[cur][1] = i
            cur = None
    body = {m: [(mm.group(1), mm.group(3)) for i in range(s, e) for mm in [INSTANCE.search(lines[i])] if mm]
            for m, (s, e) in span.items() if e is not None}
    size, has_class, has_fused = {}, {}, {}
    fused = set(fused)

    def is_class(m):
        return m in classes or re.sub(r'_\d+$', '', m) in classes

    def walk_size(m):
        if m not in size:
            s, e = span[m]
            size[m] = (e - s) + sum(walk_size(c) for _, c in body.get(m, []) if c in body)
            has_class[m] = any(is_class(c) or (c in body and has_class[c]) for _, c in body.get(m, []))
            has_fused[m] = any(c in fused or re.sub(r'_\d+$', '', c) in fused or (c in body and has_fused[c])
                               for _, c in body.get(m, []))
        return size[m]

    groups = {}

    def walk(m, path):
        for name, callee in body.get(m, []):
            if callee not in body or is_class(callee):
                continue
            p = f'{path}.{name}' if path else name
            glob = re.sub(r'(?<=_)\d+(?=\.|$)', '*', p)
            groups.setdefault((glob, callee), []).append(p)
            walk(callee, p)

    walk(top, '')
    found = []
    for (glob, callee), paths in groups.items():
        if '*' in glob and len(paths) >= min_count and walk_size(callee) >= min_ops and \
                (deep or not has_class[callee]) and not has_fused[callee]:
            found.append((glob, callee, len(paths), size[callee]))
    found.sort(key=lambda g: (g[0].count('.'), g[0]))
    specs, report = [], []
    for glob, callee, n, ops in found:
        if any(glob.startswith(g + '.') for g, _, _ in specs):
            continue
        tag = f'auto{len(specs)}'
        nest = has_class[callee]
        specs.append((glob, tag, nest))
        report.append(f'{tag}: {n} x {callee} ({ops} ops) at {glob}{" (nest: holds classes)" if nest else ""}')
    return [(t, (NEST if nest else '') + g) for g, t, nest in specs], report


def instantiated(text, module, names):
    """The modules of `names` the module `module` instantiates."""
    m = re.search(r'hw\.module (?:private )?@' + re.escape(module) + r'\(.*?\n  \}\n', text, re.S)
    return {n for n in re.findall(r'hw\.instance "[^"]*" @(\w+)\(', m.group(0)) if n in names}


def signature(text, module):
    """A module's ports: [(direction, name, width)]."""
    m = re.search(r'hw\.module (?:private )?@' + re.escape(module) + r'\((.*?)\) (?:attributes .*?)?\{',
                  text, re.S)
    ports = []
    for d, n, t in re.findall(r'(in|out) %?(\w+) : ([^,)]+)', m.group(1)):
        w = re.fullmatch(r'i(\d+)', t.strip())
        ports.append((d, n, int(w.group(1)) if w else 0))
    return ports


def read_srcs(path, defines, incdirs, files, base=None, seen=()):
    """Adds the `-D`s, `-I`s and source files of the source list `path` to the
    lists. A list holds, separated by whitespace, `+define+<macro>[=<value>]`
    and `+incdir+<dir>`, each repeatable within one argument, source files, and
    other lists: `-f <list>`, whose paths are as written, and `-F <list>`,
    whose paths are relative to its directory. `//` starts a comment. The
    paths of this list are relative to `base`, if any."""
    resolve = lambda p: os.path.join(base, p) if base else p
    if os.path.realpath(path) in seen:
        sys.exit(f'{path}: source list includes itself')
    seen += (os.path.realpath(path),)
    try:
        text = open(path).read()
    except OSError as e:
        sys.exit(f'source list: {e}')
    tokens = []
    for line in text.split('\n'):
        tokens += line.split('//', 1)[0].split()
    tokens = iter(tokens)
    for token in tokens:
        if token.startswith('+define+'):
            defines += ['-D' + d for d in token[len('+define+'):].split('+') if d]
        elif token.startswith('+incdir+'):
            incdirs += ['-I' + resolve(d) for d in token[len('+incdir+'):].split('+') if d]
        elif token in ('-f', '-F'):
            nested = next(tokens, None)
            if nested is None:
                sys.exit(f'{path}: {token} without a source list')
            nested = resolve(nested)
            read_srcs(nested, defines, incdirs, files,
                      (os.path.dirname(nested) or '.') if token == '-F' else None, seen)
        elif token.startswith(('+', '-')):
            sys.exit(f'{path}: unsupported option {token} in a source list')
        else:
            files.append(resolve(token))


def rewrite_sources(files, rewrites, outdir):
    """The source list with each file a --rewrite names read from a rewritten
    copy in `outdir`."""
    if not rewrites:
        return files
    by = {}
    for r in rewrites:
        if not isinstance(r, dict) or set(r) != {'file', 'from', 'to'}:
            sys.exit(f'--rewrite {r}: not {{"file": F, "from": A, "to": B}}')
        by.setdefault(os.path.realpath(r['file']), []).append(r)
    known = {os.path.realpath(f) for f in files}
    for f in by:
        if f not in known:
            sys.exit(f'--rewrite: {f} is not a source of the design')
    os.makedirs(outdir, exist_ok=True)
    out = []
    for f in files:
        rs = by.get(os.path.realpath(f))
        if rs:
            text = open(f).read()
            for r in rs:
                if r['from'] not in text:
                    sys.exit(f'--rewrite {f}: no {r["from"]!r} in it')
                text = text.replace(r['from'], r['to'])
            f = os.path.join(outdir, os.path.basename(f))
            with open(f, 'w') as g:
                g.write(text)
        out.append(f)
    return out


def check_jobs():
    """(FoldScout, FOLDSCOUT_CHECK_JOBS: the checks of the values, several at a time --
    foldscout_jobs.py.) (spawn, ordered): spawn(cmd) runs one foldsim-opt command with its output
    captured; ordered(fn, items) is [fn(item) for item in items], which it also is one at a time."""
    try:
        import foldscout_jobs
    except ImportError:
        foldscout_jobs = None
    if foldscout_jobs is not None and foldscout_jobs.parallel():
        return (lambda cmd: _spawn_long(cmd, spawn=foldscout_jobs.run)), foldscout_jobs.ordered
    return (lambda cmd: subprocess.run(cmd, text=True, capture_output=True)), lambda fn, items: [fn(x) for x in items]


def check_sizes(a, foldsim_opt, flat, passes, out):
    """--runtime-sizes: every value checked before anything is built from the
    generalized models, as foldscout checks it. The generalized models
    (<out>/models.mlir, written here: what every fold of this run reads)
    with a value's constants bound (foldsim-bind-sizes), brought to the bits
    that value needs (foldsim-narrow-widths), must be the models the design
    elaborates at that value, narrowed alike (foldsim-same-model). The
    elaboration is this design's own models without the generalization at
    its own value, the models given at each other listed value, and, for a
    value of --runtime-sizes-extra (which comes with numbers alone), the
    design elaborated here with --define PARAM=<value> before this run's
    own definitions. The parameter must be a macro this run defines first
    at its own value (--define PARAM=<value>), and not one the source list
    defines, or the value would not be the design's there: refused. Any
    difference refuses the build, with the value and what differs; a
    condition the comparison rests on (a memory's rows rounded up) is
    reported."""
    # (FoldScout, --runtime-sizes-shown: foldscout checked every value on the
    # generalized models it made of the same files, and compares the models
    # written here with those once this run ends, removing the simulator if
    # they are others: the same check of the same models is not made again
    # here. The models are written, nothing else.)
    if getattr(a, 'runtime_sizes_shown', False):
        if make_models(a, foldsim_opt, flat, passes + OPTIMIZE, out('models.mlir'), check=False,
                       extra=[NO_OP_DUMP]).returncode:
            sys.exit('foldsim: --runtime-sizes: the models not generalized: no simulator built')
        print('foldsim: --runtime-sizes: the models generalized; every value\'s check is the caller\'s, which '
              'compares the models built with the models it checked (--runtime-sizes-shown)', file=sys.stderr)
        return
    # (Several parameters, each with its models: each spec checked in turn.)
    for spec in a.runtime_sizes.split(';'):
        check_sizes_of(a, foldsim_opt, flat, passes, out, spec)


def check_sizes_of(a, foldsim_opt, flat, passes, out, spec):
    """check_sizes, for one parameter's spec. Beside a count listed on the
    parameter's input (--runtime-counts MODEL:MIN=PORT@...: foldscout's
    count whose models follow it), a model's ports may have fewer bits and
    other names at a smaller value (--runtime-sizes-ports): the bound model
    is brought to the design's ports there first (foldsim-fit-ports: an
    input read with zeros above the design's bits, an output shown bounded
    by them). Inputs mapped for each instance (--runtime-instance-inputs)
    are no part of this check: the models are compared before the map,
    whose rows foldscout reads off the netlists."""
    m = re.fullmatch(r'([\w$.+]+):(\w+)=(\d+):(.+)', spec)
    models, param, value = m.group(1).split('+'), m.group(2), int(m.group(3))
    files = {int(v): f for v, f in (x.split('=', 1) for x in m.group(4).split(','))}
    extras = sorted({int(x.split(':')[1]) for x in getattr(a, 'runtime_sizes_extra', '').split(',')
                     if x and x.split(':')[0] in models})
    # (Values the caller checked by what they compute -- foldscout's one
    # lane, where the design has no lane cell to compare models with.)
    done = {int(v) for v in getattr(a, 'runtime_sizes_checked', '').split(',') if v}
    extras = [v for v in extras if v not in done]
    renames = [x.split(':', 2) for x in getattr(a, 'runtime_sizes_ports', '').split(',') if x]
    # (Also beside a count on an input of its own, where no constant follows
    # the parameter and the models' ports alone do: the ports named.)
    fits = bool(re.search(r'=\w+@', getattr(a, 'runtime_counts', '') or '')) or bool(renames) \
        or getattr(a, 'runtime_sizes_fit', False)
    mapped = bool(getattr(a, 'runtime_instance_inputs', ''))
    for v in [value] + extras:
        if v in files or (v == value and v in extras):
            sys.exit(f'--runtime-sizes: {param}={v} is given twice')
    # The design this run elaborates is at <value>, and another value is
    # elaborated by a definition before this run's: the first definition of
    # a macro is the one taken, and the source list's come first.
    listed = []
    if a.srcs:
        read_srcs(a.srcs, listed, [], [])
    first = lambda defs: next((d[2:].partition('=')[2] for d in defs if d[2:].partition('=')[0] == param), None)
    # (A source list that defines it at <value> -- sources preprocessed with
    # the configuration, as Vortex's flow writes them -- is this design's
    # value, and does when no other value is elaborated here: every other
    # value's models given.)
    if first(listed) is not None and (extras or first(listed) != str(value)):
        sys.exit(f'foldsim: --runtime-sizes: the source list defines {param}: no other value of it can be '
                 'elaborated: no simulator built')
    if first(listed) is None and first(['-D' + d for d in a.define]) != str(value):
        sys.exit(f'foldsim: --runtime-sizes {param}={value}: the design is not elaborated at {param}={value} '
                 f'(--define {param}={value} first): no simulator built')
    work = out('sizes')
    os.makedirs(work, exist_ok=True)
    at = lambda f: os.path.join(work, f)
    sized = out('models.mlir')
    if run([foldsim_opt, flat, NO_OP_DUMP, f'--pass-pipeline=builtin.module({",".join(passes + OPTIMIZE)})',
            '-o', sized], check=False).returncode:
        sys.exit(f'foldsim: --runtime-sizes: {", ".join(models)} not generalized over {param}: '
                 'no simulator built')
    if mapped or getattr(a, 'sizes_indexed', None):
        # (The generalized models before any input is mapped, their reads
        # one-hot: what is checked.)
        sized = at('sized.mlir')
        run([foldsim_opt, flat, NO_OP_DUMP,
             f'--pass-pipeline=builtin.module({",".join(passes + a.sizes_checked)})', '-o', sized])
    if getattr(a, 'sizes_indexed', None):
        # The models built, with their reads made indexed selects: the
        # models checked (foldscout_function.indexed_reads).
        sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
        import foldscout_function
        differs = foldscout_function.indexed_reads(foldsim_opt, sized, a.sizes_indexed, at('sized_indexed.mlir'),
                                                   at('indexed'))
        if differs:
            sys.exit('foldsim: --runtime-sizes: the models with indexed selects are not the models checked: '
                     + differs[0] + ': no simulator built')
    # This design's models as elaborated: its own value's.
    files[value] = at(f'{param}_{value}.mlir')
    run([foldsim_opt, flat, f'--pass-pipeline=builtin.module({",".join(passes + a.sizes_plain)})',
         '-o', files[value]])
    failed = {}
    # A value without models: the design elaborated at it, as foldscout does.
    for v in extras:
        d = at(f'{param}_{v}')
        # (The first definition of a macro is the one taken: the value's,
        # then this run's own, the manifest's among them.)
        cmd = [sys.executable, os.path.realpath(__file__), '--define', f'{param}={v}',
               *(x for d1 in a.define for x in ('--define', d1)), *sys.argv[1:], '--static', '--models-only',
               '--runtime-sizes', '', '--runtime-sizes-extra', '', '--runtime-sizes-ports', '',
               '--runtime-sizes-checked', '',
               '--runtime-instance-inputs', '', '--out', d]
        print('+', ' '.join(cmd), file=sys.stderr)
        r = subprocess.run(cmd, text=True, capture_output=True)
        if r.returncode:
            failed[v] = [f'the design does not elaborate with --define {param}={v}',
                         *r.stderr.strip().splitlines()[-3:]]
        files[v] = os.path.join(d, 'models.mlir')
    normal = 'canonicalize,foldsim-sort,cse'
    narrow = ','.join(f'foldsim-narrow-widths{{model={mm}}}' for mm in models)
    # (Each value's check reads the generalized models and writes its own files: the values' several
    # at a time, reported in the values' order as one at a time.)
    spawn, ordered = check_jobs()

    def check_value(v):
        """(why `v` is refused or None, whether held by what it computes, the conditions)."""
        fail = None
        ref, bound, conditions = at(f'{param}_{v}_narrowed.mlir'), at(f'{param}_{v}_bound.mlir'), set()
        functional = False
        bind = ','.join(f'foldsim-bind-sizes{{model={mm} value={v}}}' for mm in models)
        same = ','.join(f'foldsim-same-model{{model={mm} with={ref}}}' for mm in models)
        fit = ''
        # (At this design's own value too where ports were widened for the
        # others: --runtime-sizes-widen.)
        if (fits and v != value) or (v == value and getattr(a, 'runtime_sizes_widen', '')):
            for outputs in ('', ' outputs'):
                for mm in models:
                    mine = [x[2] for x in renames if x[0] == mm and x[1] == str(v)]
                    names = ','.join(x for x in mine if '=' in x and not x.endswith('!'))
                    # (PORT=NAME!: an output to an instance the count leaves
                    # out at this value: no port of the design there; PORT
                    # alone: a port absent there, an input nothing may read.)
                    gone = ','.join(x.split('=')[0] for x in mine if x.endswith('!') or '=' not in x)
                    fit += (f'foldsim-fit-ports{{model={mm} with={files[v]}'
                            + (f' ports={names}' if names else '') + (f' left={gone}' if gone else '')
                            + outputs + '},')
                fit += 'canonicalize,'
        pack = (''.join(f'foldsim-pack-arrays{{model={mm} like={sized}}},' for mm in models) + 'canonicalize,'
                if getattr(a, 'runtime_widths', False) else '')
        for src, pipe, dst in ((files[v], f'{pack}{narrow},{normal}', ref),
                               (sized, f'{bind},canonicalize,{fit}{narrow},{normal},{same}', bound)):
            r = spawn([foldsim_opt, src, NO_OP_DUMP, f'--pass-pipeline=builtin.module({pipe})', '-o', dst])
            # (Both elaborations' warnings, as foldscout collects them.)
            conditions.update(re.sub(r'^.*?: warning: (foldsim-[\w-]+: )?', '', l)
                              for l in r.stderr.splitlines() if ': warning: ' in l)
            if not r.returncode and dst == ref:
                # (The value's own models in the form they are compared in --
                # packed, split and narrowed by the rewrites that made the
                # generalized models -- shown the models elaborated, by what
                # they compute: foldscout_function.same_form.)
                import foldscout_function
                times = {}
                differs = foldscout_function.same_form(foldsim_opt, src, ref, models, at(f'{param}_{v}_form'),
                                                       pack.rstrip(','), conditions=conditions, times=times)
                with open(out('check_times.txt'), 'a') as f:
                    f.write(f'form {param}={v}: {times.get("form", 0):.2f} s ('
                            + ', '.join(times.get('form by function', [])) + ')\n')
                if differs:
                    fail = ['the value\'s own models in the form they are compared in (packed, narrowed) are '
                            'not the models elaborated there:'] + differs
                    break
            if r.returncode:
                fail = [re.sub(r'^.*?: (error|note): ', '', l) for l in r.stderr.splitlines()
                             if re.search(r': (error|note): ', l) and 'see current operation' not in l] \
                            or [r.stderr.strip()[-400:] or 'foldsim-opt failed']
                # (--runtime-widths: two forms of one function, as the
                # canonicalizer left them: the same check by what the two
                # compute, foldsim-equiv -- the pipeline up to the first
                # model's foldsim-same-model, every model's after it.)
                if getattr(a, 'runtime_widths', False) and dst == bound and \
                        any('foldsim-same-model' in l for l in fail):
                    import foldscout_function
                    # (Every model's foldsim-same-model left out, not only
                    # the last: one that is not the same by form is
                    # compared by function with the others.)
                    r = spawn([foldsim_opt, src, NO_OP_DUMP,
                               f'--pass-pipeline=builtin.module({pipe[:pipe.index(",foldsim-same-model")]})',
                               '-o', dst])
                    differs = r.returncode or foldscout_function.same_function(
                        foldsim_opt, bound, ref, models, at(f'{param}_{v}_function'), conditions=conditions)
                    if not differs:
                        fail = None
                        functional = True
                        continue
                    if differs is not True and not isinstance(differs, int):
                        fail += ['nor by what it computes: ' + x for x in differs[:4]]
                break
        return fail, functional, conditions

    todo = [v for v in sorted(files, reverse=True) if v not in failed]
    results = dict(zip(todo, ordered(check_value, todo)))
    for v in todo:
        fail, functional, conditions = results[v]
        if fail is not None:
            failed[v] = fail
        else:
            print(f'foldsim: --runtime-sizes: {param}={v}: {", ".join(models)} with the constants of {v} '
                  f'bound: the design\'s at {param}={v}'
                  + (' (elaborated here)' if v in extras else '')
                  + (' (by what it computes: foldsim-equiv)' if functional else ''), file=sys.stderr)
            for c in sorted(conditions):
                print(f'foldsim:     on a condition not checked: {c} (undefined in the design)',
                      file=sys.stderr)
    if failed:
        for v in sorted(failed, reverse=True):
            print(f'foldsim: --runtime-sizes: {param}={v}: refused: the generalized model is not the '
                  'design\'s:', file=sys.stderr)
            for line in failed[v][:8]:
                print('foldsim:     ' + line, file=sys.stderr)
        # Nothing is left to build from, nor an earlier run's simulator.
        for f in ('models.mlir', 'foldsim_sim.sv', 'foldsim_sim.mlir', 'schedule.txt'):
            if os.path.exists(out(f)):
                os.remove(out(f))
        sys.exit(f'foldsim: --runtime-sizes: {param} does not act as a size at '
                 + ', '.join(f'{param}={v}' for v in sorted(failed)) + ': no simulator built')


def rewrite_checked(foldsim_opt, what, before, after, work, out, like=True):
    """(FoldScout) A rewrite of the design that runs before the per-value
    checks -- which compare what it made at one value with what it made at
    another, and so cannot see it -- checked on its own: the design `after`
    it must be the design `before` it, module by module, by text or by what
    each module computes (foldscout_function.same_design). `before` is what
    plain FoldSim elaborates at this value, or a design checked against that
    in turn. Any difference refuses the build."""
    sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
    import foldscout_function
    times = {}
    t0 = time.time()
    # (The same two files shown once a foldscout run: foldscout_function.shown.)
    record, keep = foldscout_function.shown(foldsim_opt, what, (before, after), repr(like),
                                            by=os.path.realpath(__file__))
    if record is not None:
        differs, by_function = [], record['by_function']
    else:
        differs = foldscout_function.same_design(foldsim_opt, before, after, work, like=like, times=times)
        by_function = times.pop('by function', [])
        if not differs:
            keep(dict(by_function=by_function))
    with open(out('check_times.txt'), 'a') as f:
        f.write(f'{what}: {time.time() - t0:.2f} s ('
                + ('shown before' if record is not None else ', '.join(f'{k} {v:.2f}' for k, v in times.items()))
                + (f'; by function: {", ".join(by_function)}' if by_function else '') + ')\n')
    if differs:
        print(f'foldsim: {what}: refused: the design rewritten is not the design before it:', file=sys.stderr)
        for line in differs[:8]:
            print('foldsim:     ' + line, file=sys.stderr)
        for f in ('models.mlir', 'foldsim_sim.sv', 'foldsim_sim.mlir', 'schedule.txt'):
            if os.path.exists(out(f)):
                os.remove(out(f))
        sys.exit(f'foldsim: {what}: the design it made is not the design it was given: no simulator built')
    print(f'foldsim: {what}: the design it made is the design before it, module by module'
          + (f' ({", ".join(by_function)} by what they compute: foldsim-equiv)' if by_function else ''),
          file=sys.stderr)


def snapshot_spec(a, out):
    """--snapshot with spec groups (--axi-spec, --spec-groups): <out>/snapshot_spec.json for the tools that drive
    the simulator and the design apart (foldsim_snapshot.py, foldsim_replay.cpp): each group's select output, its
    valid input and its members (the valid first), and the depth D: a member's token holds 2^D values (value c:
    the fires, valid & select, of the D target cycles before were c's bits, the cycle before in bit 0), the design's
    input one value's width. The simulator's own state at a hold holds none of them (the tokens of later frames
    wait in its input queues, which are not the target's state; the value a frame loads is the one its own fires
    chose): docs/state_and_memory.md "Holding a simulator whose environment speculates"."""
    groups = []
    for g in a.spec_groups.split(','):
        sel, _, members = g.partition('=')
        groups.append({'select': sel, 'valid': members.split(':')[0], 'members': members.split(':')})
    with open(out('snapshot_spec.json'), 'w') as f:
        json.dump({'depth': 2 if a.axi_spec == 2 else 1, 'groups': groups}, f, indent=1)


def snapshot_bits(foldsim_opt, flat, pipeline, out, top, flat_passes):
    """--snapshot: which bits of each register of the design the models keep, and the constant of each bit they
    remove as one (the passes narrow a register under its name, or remove it). The same passes run again on the
    design, each register followed through them (foldsim-track-register-bits: tagged first, then accounted for
    after each pass; `canonicalize` run by it as `canonicalize` runs, with a listener): an analysis, nothing of the
    simulator comes from it, and its output must be the models the simulator is built from, else nothing of it is
    used. <out>/snapshot_bits.json: per model and register its bits in the design, the bits it keeps (in its own
    bits' order), the constants of the bits removed; a register made of a part of a vector (the import's
    `<signal>__part<lsb>`, <out>/snapshot_parts.json) is that part's bits of the vector; under "#gone", the
    registers removed whole with their constants; "#refused": why none of it holds. The run starts from the
    design before it is made flat (<out>/snapshot_flat.mlir.in, `flat_passes` the steps that made <flat> of it):
    a register those steps remove is followed too, and their output must be <flat> for the models to be."""
    report, models, plain = out('snapshot_bits_report.json'), out('snapshot_bits.mlir'), out('snapshot_bits_plain.mlir')
    source = out('snapshot_flat.mlir.in')
    # (--snapshot-restore's hold pass reports the simulator's reads: not this analysis's. It keeps every register
    # as it is -- only their next values and resets are gated -- which the run below verifies after it like any
    # pass: a register it removed, merged or narrowed would be refused by name.)
    pipeline = [re.sub(r' report=[^ }]*', '', p) if p.startswith('foldsim-restore-prime{') else p for p in pipeline]
    track = 'foldsim-track-register-bits'
    tracked = [f'{track}{{step=start}}']
    # (Each tool reads the design its step before printed: the steps that made <flat> and the models' passes
    # are two.)
    for p in flat_passes + ['reparse'] + pipeline:
        if p == 'reparse':
            tracked.append(f'{track}{{step=reparse}}')
            continue
        inner = p
        while re.fullmatch(r'[\w.]+\((.*)\)', inner):
            inner = re.fullmatch(r'[\w.]+\((.*)\)', inner).group(1)
        name = inner if ',' in inner else re.match(r'[^{]*', inner).group(0)
        tracked.append(f'{track}{{step=canonicalize}}' if p == 'canonicalize' else p)
        tracked.append(f'{track}{{step=after pass={name}}}' if ',' not in name else f'{track}{{step=after}}')
    tracked.append(f'{track}{{step=end report={report}}}')
    run([foldsim_opt, source, '--mlir-print-op-on-diagnostic=false',
         '--pass-pipeline=builtin.module(' + ','.join(tracked) + ')', '-o', models])
    run([foldsim_opt, flat, '--mlir-print-op-on-diagnostic=false',
         '--pass-pipeline=builtin.module(' + ','.join(pipeline) + ')', '-o', plain])
    same = open(models).read() == open(plain).read()
    # (Kept when they differ, to be looked at.)
    for f in (models, plain, source, out('snapshot_memories.rpt')) if same else (out('snapshot_memories.rpt'),):
        if os.path.exists(f):
            os.remove(f)
    info = {}
    if not same:
        info['#refused'] = 'the passes followed register by register made other models than the simulator\'s'
        with open(out('snapshot_bits.json'), 'w') as f:
            json.dump(info, f)
        return
    rep = json.load(open(report))
    tracks = rep['tracks']
    parts, imported = {}, {}
    if os.path.exists(out('snapshot_parts.json')):
        imported = json.load(open(out('snapshot_parts.json')))
        for module, regs in imported.items():
            for local, d in regs.items() if module != '#removed' else ():
                parts.setdefault(local, set()).add((d['signal'], d['lsb'], d['bits']))

    def entry(name, t):
        e = {'bits': t['width'], 'reset': t['reset'], 'kept': t['kept'],
             'consts': sorted([int(b), v] for b, v in t['gone'].items() if v in '01')}
        if t['unknown']:
            e['unknown'] = t['unknown']
        # (A part of a vector: its bits are the vector's from lsb; the name the design has is the vector's.)
        prefix, _, local = name.rpartition('/')
        m = re.fullmatch(r'(.*)__part(\d+)(_\d+)?', local)
        if m and local in parts:
            got = [p for p in parts[local] if p[0] == m.group(1) and p[1] == int(m.group(2))]
            if len(got) != 1 or m.group(3) or got[0][2] != t['width']:
                e['unknown'] = e.get('unknown') or 'a part of a vector that more than one register holds'
            else:
                e['design'] = {'name': (prefix + '/' if prefix else '') + m.group(1), 'lsb': int(m.group(2))}
        return e
    for module, regs in rep['registers'].items():
        info[module] = {name: entry(name, tracks[i]) for name, i in regs.items()}
    gone = {}
    for t in tracks:
        if t['live'] or t['merged'] or not (t['unknown'] or any(v in '01' for v in t['gone'].values())):
            continue
        gone.setdefault(t['at_module'], {})[t['at_name']] = entry(t['at_name'], t)
    # Registers the import itself removed (its canonicalizer, as constants), at every instance of their module in
    # the design: by their whole name in it.
    removed = imported.get('#removed', {})
    if removed:
        calls, module = {}, None
        for line in open(out('design.mlir')):
            m = re.match(r'\s*hw\.module (?:private )?@([^\s(<]+)', line)
            if m:
                module = m.group(1)
                calls.setdefault(module, [])
            for inst, callee in re.findall(r'hw\.instance "([^"]+)"(?: sym @\S+)? @([^\s(<]+)\(', line):
                calls[module].append((inst, callee))
        paths, stack = {}, [(top, [])]
        while stack:
            m, path = stack.pop()
            paths.setdefault(m, []).append(path)
            stack += [(callee, path + [inst]) for inst, callee in calls.get(m, [])]
        flat = gone.setdefault('#design', {})
        for module, regs in removed.items():
            for name, d in regs.items():
                for path in paths.get(module, [None]):
                    full = '/'.join((path or [module + ':']) + [name])
                    e = {'bits': d['bits'], 'kept': [], 'consts': [], 'design': {'name': '/'.join((path or []) + [d['signal']]),
                                                                              'lsb': d['lsb']}}
                    if path is None:
                        e['unknown'] = 'its module is not in the design as the import named it'
                    elif d.get('unknown'):
                        e['unknown'] = d['unknown'] + ' (in the import)'
                    else:
                        e['consts'] = [[i, d['value'][d['bits'] - 1 - i]] for i in range(d['bits'])]
                    flat[full] = e
    info['#gone'] = gone
    with open(out('snapshot_bits.json'), 'w') as f:
        json.dump(info, f)


def steps_checked(a, foldsim_opt, flat, pipeline, out):
    """(FoldScout) The rewrites of the netlist and its models that run once
    the models are cut and before the per-value checks read them -- wiring
    moved into a model (foldsim-model-wiring), the selected value of an
    enable tied in the netlist (foldsim-tie-selector) -- checked each on its
    own: the design right after the step must be the design right before
    it. Both with every model inlined in its module again (and the class
    that gives the selected value in the modules that read it), then module
    by module, by text or by what each module computes with its instances
    open (foldscout_function.same_design): a module instantiated many times
    is compared once. The per-value checks compare what such a step made at
    one value with what it made at another, and so cannot see a mistake of
    it. Any difference refuses the build."""
    steps = [(i, re.match(r'(foldsim-[\w-]+)', p).group(1)) for i, p in enumerate(pipeline)
             if p.startswith(('foldsim-model-wiring{', 'foldsim-tie-selector{'))]
    # (An option of the cut itself, the models' outputs taken whole
    # (foldsim-extract-models whole-inputs): the design cut with it against
    # the design cut without it, likewise.)
    whole = r' whole-inputs=[^ }]*'
    cut = [i for i, p in enumerate(pipeline) if p.startswith(('foldsim-extract-models{', 'foldsim-fuse-models{'))]
    if any(re.search(whole, p) for p in pipeline):
        steps.insert(0, (cut[-1] + 1, 'whole-inputs'))
    if not steps:
        return
    sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
    import foldscout_function
    work = out('steps')
    os.makedirs(work, exist_ok=True)
    at, src = 0, flat
    for i, what in steps:
        t0 = time.time()
        before, after = (os.path.join(work, f'{what}_{x}.mlir') for x in ('before', 'after'))
        todo = ((pipeline[at:i], src, before), (pipeline[i:i + 1], before, after))
        if what == 'whole-inputs':
            todo = (([re.sub(whole, '', p) for p in pipeline[:i]], flat, before), (pipeline[:i], flat, after))
        for pipe, x, y in todo:
            if pipe:
                run([foldsim_opt, x, NO_OP_DUMP, f'--pass-pipeline=builtin.module({",".join(pipe)})', '-o', y])
            else:
                shutil.copyfile(x, y)
        # (An array read at an index that can pass its length is undefined
        # in the design: zeros in both, said as a condition, as the form's
        # check has it -- foldsim-pad-array-reads.)
        conditions, padded, inlined = set(), [], []
        for f in (before, after):
            padded.append(f[:-len('.mlir')] + '_padded.mlir')
            r = run([foldsim_opt, f, NO_OP_DUMP, '--pass-pipeline=builtin.module(foldsim-pad-array-reads)',
                     '-o', padded[-1]], capture_output=True)
            conditions.update(re.sub(r'^.*?: warning: (foldsim-[\w-]+: )?', '', l)
                              for l in r.stderr.splitlines() if ': warning: ' in l)
        # (The outputs taken whole: the cut without it reads a class's
        # constant bits as constants, which holds of the class, not of any
        # module in its instance's place -- the two as one module each,
        # every module inlined in the top: foldscout_function.same_function.)
        # (The same two designs shown once a foldscout run: foldscout_function.shown.)
        record, keep = foldscout_function.shown(foldsim_opt, 'step ' + what, padded, a.top,
                                                by=os.path.realpath(__file__))
        for f in padded if what != 'whole-inputs' and record is None else ():
            with open(f + '.in', 'w') as g:
                g.write(re.sub(r'hw\.module @(foldscout_sel_)', r'hw.module private @\1', open(f).read()))
            inlined.append(f[:-len('.mlir')] + '_inlined.mlir')
            run([foldsim_opt, f + '.in', NO_OP_DUMP,
                 '--pass-pipeline=builtin.module(symbol-dce,hw-flatten-modules,symbol-dce)', '-o', inlined[-1]])
            os.remove(f + '.in')
        times, whole = {}, what == 'whole-inputs'
        if record is not None:
            differs, whole = [], record['whole']
            conditions.update(record['conditions'])
            times['by function'] = record['by_function']
        elif not whole:
            differs = foldscout_function.same_design(foldsim_opt, inlined[0], inlined[1], os.path.join(work, what),
                                                     like=False, times=times, ordered=True)
            # (A step that moves wiring across a module's ports -- into the
            # model of the module that reads it -- leaves no module the one
            # it was: the two as one module each, likewise.)
            whole = bool(differs)
        if whole and record is None:
            differs = foldscout_function.same_function(foldsim_opt, padded[1], padded[0], [a.top],
                                                       os.path.join(work, what + '_whole'), conditions=conditions,
                                                       inside=('logic',), ordered=True)
            times['by function'] = [a.top]
        by_function = times.pop('by function', [])
        if record is None and not differs:
            keep(dict(whole=whole, conditions=sorted(conditions), by_function=by_function))
        with open(out('check_times.txt'), 'a') as f:
            f.write(f'{what}: {time.time() - t0:.2f} s ('
                    + ('shown before' if record is not None else ', '.join(f'{k} {v:.2f}' for k, v in times.items()))
                    + (f'; by function: {", ".join(by_function)}' if by_function else '') + ')\n')
        if differs:
            print(f'foldsim: {what}: refused: the design it made is not the design before it:', file=sys.stderr)
            for line in differs[:8]:
                print('foldsim:     ' + line, file=sys.stderr)
            for f in ('models.mlir', 'foldsim_sim.sv', 'foldsim_sim.mlir', 'schedule.txt'):
                if os.path.exists(out(f)):
                    os.remove(out(f))
            sys.exit(f'foldsim: {what}: the design it made is not the design it was given: no simulator built')
        print(f'foldsim: {what}: the design it made is the design before it, '
              + ('module by module with the models inlined' if not whole else 'every module inlined in the top')
              + (f' ({", ".join(by_function)} by what they compute: foldsim-equiv)' if by_function else ''),
              file=sys.stderr)
        for c in sorted(conditions):
            print(f'foldsim:     on a condition not checked: {c} (undefined in the design)', file=sys.stderr)
        at, src = (i, after) if what == 'whole-inputs' else (i + 1, after)


def starts_checked(a, foldsim_opt, sim_input, pipeline, out):
    """(FoldScout) The rewrite of the models that runs AFTER the per-value
    checks, inside foldsim-fold-static before anything is scheduled -- an
    early output whose first value follows a run-time key written XOR that
    value and read XORed back by the key (RuntimeStarts.cpp) -- checked on
    its own. The step is run alone on the models the fold is given
    (foldsim-keyed-starts); then both designs, before and after it, are
    written with every run-time input listed by a key read from its table
    and the key an input of the top (foldsim-read-keys), every module
    inlined, and the one after must compute what the one before does
    (foldscout_function.same_function: foldsim-equiv). The keys are free
    inputs, so that is the design at every combination of keys; the
    per-value checks showed the design before the step, bound at a value,
    to be that value's own. Any difference refuses the build.

    Returns the fold's input and the pipeline from the fold on (the models
    written first where the pipeline made them on the way). What the fold
    makes of the models -- the schedule, the links' first frame -- is no
    design of the same cycle and is not shown here (foldscout_gate.py runs
    it against the RTL at every value)."""
    fold_at = next((i for i, step in enumerate(pipeline) if step.startswith('foldsim-fold-static{')), None)
    listed = getattr(a, 'runtime_inputs', '') or ''
    if fold_at is None or not (listed or getattr(a, 'runtime_sizes', '') or getattr(a, 'runtime_enables', '')
                               or getattr(a, 'runtime_instance_inputs', '')):
        return sim_input, pipeline
    work = out('steps')
    os.makedirs(work, exist_ok=True)
    if fold_at:
        models = os.path.join(work, 'fold_models.mlir')
        run([foldsim_opt, sim_input, NO_OP_DUMP, f'--pass-pipeline=builtin.module({",".join(pipeline[:fold_at])})',
             '-o', models])
        sim_input, pipeline = models, pipeline[fold_at:]
    if not listed and 'foldsim.runtime_inputs' not in open(sim_input).read():
        return sim_input, pipeline
    t0 = time.time()
    inputs = f'{{inputs={listed}}}' if listed else ''
    after = os.path.join(work, 'keyed-starts_after.mlir')
    def refused(why):
        for f in ('models.mlir', 'foldsim_sim.sv', 'foldsim_sim.mlir', 'schedule.txt'):
            if os.path.exists(out(f)):
                os.remove(out(f))
        sys.exit(f'foldsim: keyed-starts: {why}: no simulator built')
    r = run([foldsim_opt, sim_input, NO_OP_DUMP, f'--pass-pipeline=builtin.module(foldsim-keyed-starts{inputs})',
             '-o', after], check=False, capture_output=True)
    n = re.search(r'foldsim-keyed-starts: (\d+) outputs rewritten', r.stderr)
    if r.returncode or not n:
        sys.stderr.write(r.stderr)
        refused('the step did not run alone')
    if not int(n.group(1)):
        return sim_input, pipeline
    sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
    import foldscout_function
    conditions, keyed = set(), []
    for f in (sim_input, after):
        keyed.append(os.path.join(work, 'keyed-starts_' + ('before' if f == sim_input else 'after') + '_keys.mlir'))
        r = run([foldsim_opt, f, NO_OP_DUMP,
                 f'--pass-pipeline=builtin.module(foldsim-pad-array-reads,foldsim-read-keys{inputs})',
                 '-o', keyed[-1]], check=False, capture_output=True)
        # (Two tables of one port with other keys: the fold refuses that itself, by name.)
        if r.returncode and 'lists other keys than another' in r.stderr:
            return sim_input, pipeline
        if r.returncode:
            sys.stderr.write(r.stderr)
            refused('the design is not written by its keys (foldsim-read-keys), so the step is not shown')
        conditions.update(re.sub(r'^.*?: warning: (foldsim-[\w-]+: )?', '', l)
                          for l in r.stderr.splitlines() if ': warning: ' in l)
    differs = foldscout_function.same_function(foldsim_opt, keyed[1], keyed[0], [a.top],
                                               os.path.join(work, 'keyed-starts'), conditions=conditions,
                                               ordered=True)
    with open(out('check_times.txt'), 'a') as f:
        f.write(f'keyed-starts: {time.time() - t0:.2f} s ({n.group(1)} outputs; by function: {a.top})\n')
    if differs:
        print('foldsim: keyed-starts: refused: the design it made is not the design before it at every key:',
              file=sys.stderr)
        for line in differs[:8]:
            print('foldsim:     ' + line, file=sys.stderr)
        refused('the design it made is not the design it was given')
    print(f'foldsim: keyed-starts: {n.group(1)} outputs written XOR their first value: the design it made is the '
          f'design before it at every key, every module inlined in the top ({a.top} by what it computes: '
          'foldsim-equiv)', file=sys.stderr)
    for c in sorted(conditions):
        print(f'foldsim:     on a condition not checked: {c} (undefined in the design)', file=sys.stderr)
    return sim_input, pipeline


# The normal form two designs are compared in (FoldScout's check of an enable):
# what nothing reads gone, the ops in the order a walk from the outputs finds
# them.
ENABLE_NORMAL = ('canonicalize,hw.module(foldsim-remove-dead-state),canonicalize,cse,foldsim-sort,'
                 'foldsim-canonical-order')


def module_texts(text):
    """{name: text} of an MLIR file's hw.modules (and its other ops by line)."""
    mods, name, body = {}, None, []
    for line in text.splitlines():
        m = re.match(r'  hw\.module (?:private )?@([\w$.]+)\(', line)
        if m and name is None:
            name, body = m.group(1), [line]
        elif name is not None:
            body.append(line)
            if line == '  }':
                mods[name], name = body, None
        elif line.startswith('  ') and line.strip():
            mods.setdefault('<top-level>', []).append(line)
    return mods


def unite_enables(a, foldsim_opt, flat, out):
    """--runtime-enables: this design (flat but for its classes, at its own
    value) united with every other value's (foldsim-union-alternatives),
    then every value checked before anything is built from it: the united
    design with that value selected (foldsim-bind-alternative) must print as
    the design elaborated at that value does, both in the same normal form
    (ENABLE_NORMAL, inner symbols dropped). The parameter must be a macro
    this run defines at its own value. Any difference refuses the build,
    with the value, the module and the first lines that differ. Returns the
    modules of the united design besides the top (its classes: every value's,
    and the selector foldscout_sel_<PARAM>), and adds the selector's
    run-time input (param_<PARAM>, a key a value) to --runtime-inputs."""
    m = re.fullmatch(r'(\w+)=(\d+):(\d+=[^,]+(?:,\d+=[^,]+)*)', a.runtime_enables)
    if not m:
        sys.exit(f'--runtime-enables {a.runtime_enables}: not PARAM=VALUE:V=FLAT.MLIR,...')
    if not a.static:
        sys.exit('--runtime-enables needs --static')
    # A united instance whose input differs between values reads a select of each value's drives, by the
    # selector class's late output: with --stage-levels the instance's class is a staged reader that selects
    # between late links, which FoldSim's staged read registers time wrongly (a completed build whose values
    # differ at one value of the enable; the same on plain RTL of that shape). Refused until that is exact.
    # (FOLDSIM_ENABLES_STAGED: built all the same, for a test that the values then differ.)
    if (getattr(a, 'stage_levels', 0) or getattr(a, 'stage_levels_class', '')) and not os.environ.get('FOLDSIM_ENABLES_STAGED'):
        sys.exit('foldsim: --runtime-enables with --stage-levels: refused: a staged class that selects between '
                 'late links (an enable\'s select of each value\'s drives) reads a stale value; exact without '
                 '--stage-levels: no simulator built')
    param, value = m.group(1), int(m.group(2))
    files = {}
    # (A file may name this run's own definitions, {NAME}: foldscout's designs at the counts elaborated here.)
    defs = dict(d.partition('=')[::2] for d in a.define)
    for x in m.group(3).split(','):
        v, f = x.split('=', 1)
        try:
            f = re.sub(r'\{(\w+)\}', lambda n: defs[n.group(1)], f)
        except KeyError as e:
            sys.exit(f'--runtime-enables: {f} names {e}, which this run does not define')
        if int(v) in files or int(v) == value:
            sys.exit(f'--runtime-enables: {param}={v} is given twice')
        files[int(v)] = f
    listed = []
    if a.srcs:
        read_srcs(a.srcs, listed, [], [])
    first = lambda defs: next((d[2:].partition('=')[2] for d in defs if d[2:].partition('=')[0] == param), None)
    # (Sources preprocessed with the configuration define it themselves: the
    # driver that wrote them elaborated this value, and the others' designs
    # are given.)
    # (Several parameters as one enable, <A>__<B>...: the value is a combination's number, which
    # foldscout gives; each parameter must be one this run defines.)
    parts = param.split('__') if '__' in param else [param]
    if len(parts) > 1:
        missing = [p for p in parts if not any(d.partition('=')[0] == p for d in a.define)
                   and not any(d[2:].partition('=')[0] == p for d in listed)]
        if missing:
            sys.exit(f'foldsim: --runtime-enables {param}: {", ".join(missing)} not defined here: no simulator built')
    elif first(listed) is None and first(['-D' + d for d in a.define]) != str(value):
        sys.exit(f'foldsim: --runtime-enables {param}={value}: the design is not elaborated at '
                 f'{param}={value} (--define {param}={value} first): no simulator built')
    work = out('enables')
    os.makedirs(work, exist_ok=True)
    at = lambda f: os.path.join(work, f)
    own = at(f'{param}_{value}.mlir')
    with open(own, 'w') as f:
        f.write(open(flat).read())
    files[value] = own
    # (FOLDSCOUT_PR: the class's backends are one interface -- the same ports, names, directions and
    # widths at every value -- or no region of one static part can hold each of them.)
    if getattr(a, 'reconfigurable', ''):
        # Backends whose outputs are the same but whose inputs differ: each given the inputs the others have and it
        # lacks, unread, driven with zeros at its instances (foldsim-pad-inputs): one interface, the static part
        # driving every backend's inputs. (The union's check at each value is then against that value's design so
        # padded: the same circuit, an input more that nothing reads.)
        for v in sorted(files):
            others = ','.join(files[w] for w in sorted(files) if w != v)
            padded = at(f'{param}_{v}_padded.mlir')
            r = run([foldsim_opt, files[v], NO_OP_DUMP, '--pass-pipeline=builtin.module(foldsim-pad-inputs{'
                     f'module={a.reconfigurable} like={others}}})', '-o', padded], check=False,
                    capture_output=True)
            if r.returncode:
                why = [l.split('error: ', 1)[-1] for l in r.stderr.splitlines() if 'error' in l][:2]
                sys.exit(f'foldsim: --reconfigurable {a.reconfigurable}: refused: the backend at {param}={v}: '
                         + '; '.join(why or ['foldsim-pad-inputs failed']))
            for line in r.stderr.splitlines():
                if line.startswith('foldsim-pad-inputs: '):
                    print(f'foldsim: --reconfigurable: {param}={v}: {line[len("foldsim-pad-inputs: "):]}', file=sys.stderr)
            files[v] = padded
        own = files[value]
        sigs = {}
        for v, f in sorted(files.items()):
            m = re.search(r'^  hw\.module (?:private )?@' + re.escape(a.reconfigurable) + r'\((.*?)\)(?: attributes \{.*\})? \{$',
                          open(f).read(), re.M)
            if not m:
                sys.exit(f'foldsim: --reconfigurable {a.reconfigurable}: no class {a.reconfigurable} at {param}={v} '
                         '(each value must have the class, in one of its backends)')
            sigs[v] = [p.strip() for p in m.group(1).split(', ')]
        base = sigs[value]
        name = lambda p: re.sub(r'^(in|out|inout) %?', '', p).split(' :')[0]
        for v, sig in sorted(sigs.items()):
            if sorted(sig) != sorted(base):
                mine, theirs = {name(p): p for p in base}, {name(p): p for p in sig}
                diff = ([f'{mine[n]} only at {param}={value}' for n in mine if n not in theirs] +
                        [f'{theirs[n]} only at {param}={v}' for n in theirs if n not in mine] +
                        [f'{mine[n]} at {param}={value}, {theirs[n]} at {param}={v}' for n in mine
                         if n in theirs and mine[n] != theirs[n]])
                sys.exit(f'foldsim: --reconfigurable {a.reconfigurable}: refused: the backend at {param}={v} is not the '
                         f'interface of the one at {param}={value}: ' + ('; '.join(diff[:6]) or 'the ports in another order'))
    variants = ','.join(f'{v}={f}' for v, f in files.items() if v != value)
    # (Checked as the pass makes it, each value's logic over the state they share apart; the
    # canonicalizer then makes one of what the values compute alike, a rewrite the check need not
    # see: its forms depend on what else reads a value, so the united text would differ from each
    # value's own where nothing it computes does.)
    united = at('united.mlir')
    # (FoldScout, beside a count: what the union made at the count's largest value, made here too.)
    follow = ''
    if getattr(a, 'runtime_enables_follow', ''):
        made = json.load(open(a.runtime_enables_follow)).get('modules', [])
        names = [m['split'] for m in made if 'split' in m] + [m['module'] for m in made if m.get('united')]
        if names:
            follow = ' follow=' + ','.join(names)
        # (And the state the values kept apart there, kept apart here: the pass reads the report.)
        if any(m.get('apart') for m in made):
            follow += ' follow-state=' + os.path.abspath(a.runtime_enables_follow)
    r = run([foldsim_opt, own, NO_OP_DUMP,
             f'--pass-pipeline=builtin.module(foldsim-union-alternatives{{param={param} value={value} '
             f'variants={variants} top={a.top} report={out("enables.json")}{follow}}})', '-o', united],
            check=False)
    if r.returncode:
        sys.exit(f'foldsim: --runtime-enables: the values of {param} not united: no simulator built')
    # (Each value's check reads the united design and writes its own files: several at a time.)
    spawn, ordered = check_jobs()

    def check_value(v):
        """Why the united design with `v` selected is not the design at `v`, if so."""
        mine, ref = at(f'{param}_{v}_selected.mlir'), at(f'{param}_{v}_normal.mlir')
        bind = f'foldsim-bind-alternative{{param={param} value={v} strip-syms}}'
        for src, dst in ((files[v], ref), (united, mine)):
            r = spawn([foldsim_opt, src, NO_OP_DUMP,
                       f'--pass-pipeline=builtin.module({bind},{ENABLE_NORMAL},{bind},{ENABLE_NORMAL})',
                       '-o', dst])
            if r.returncode:
                return [l for l in r.stderr.strip().splitlines() if 'error' in l][:4] or ['foldsim-opt failed']
        # (A constant is named for its value and has no operands: where the canonical order puts it
        # is no part of the circuit. Constants compared as a set, the rest line by line.)
        def placed(mods):
            out = {}
            for name, lines in mods.items():
                consts = sorted(l for l in lines if re.match(r'\s+%c[\w-]* = hw\.constant ', l))
                out[name] = [l for l in lines if not re.match(r'\s+%c[\w-]* = hw\.constant ', l)] + consts
            return out
        want, got = placed(module_texts(open(ref).read())), placed(module_texts(open(mine).read()))
        diffs = []
        for name in sorted(set(want) | set(got)):
            if name not in got:
                diffs.append(f'{name}: not in the united design at {param}={v}')
            elif name not in want:
                diffs.append(f'{name}: in the united design at {param}={v}, not in the design there')
            elif want[name] != got[name]:
                line = next((i for i, (x, y) in enumerate(zip(want[name], got[name])) if x != y),
                            min(len(want[name]), len(got[name])))
                diffs.append(f'{name}: differs at line {line + 1}: '
                             f'`{(want[name] + [""])[line].strip()[:120]}` in the design, '
                             f'`{(got[name] + [""])[line].strip()[:120]}` united')
        return diffs

    todo = sorted(files)
    failed = {}
    # (The same designs united and checked once a foldscout run -- at a point, again where foldscout
    # decides more of the models there, and in the build: foldscout_function.shown.)
    sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
    import foldscout_function
    given = [files[v] for v in todo]
    record, keep = foldscout_function.shown(foldsim_opt, 'union-alternatives', [united] + given, f'{param} {todo}',
                                            by=os.path.realpath(__file__))
    for v, diffs in zip(todo, ordered(check_value, todo) if record is None else [[]] * len(todo)):
        if diffs:
            failed[v] = diffs
        else:
            print(f'foldsim: --runtime-enables: {param}={v}: the united design with {v} selected is the design '
                  f'elaborated at {param}={v}', file=sys.stderr)
    if failed:
        for v in sorted(failed):
            print(f'foldsim: --runtime-enables: {param}={v}: refused: the united design is not the design\'s:',
                  file=sys.stderr)
            for line in failed[v][:8]:
                print('foldsim:     ' + line, file=sys.stderr)
        for f in ('models.mlir', 'foldsim_sim.sv', 'foldsim_sim.mlir', 'schedule.txt'):
            if os.path.exists(out(f)):
                os.remove(out(f))
        sys.exit(f'foldsim: --runtime-enables: {param} at ' + ', '.join(f'{param}={v}' for v in sorted(failed))
                 + ': no simulator built')
    if record is None:
        keep({})
    united_shown = record is not None
    # (In order of what each op reads first: cse merges an op of two values once its operands are
    # merged, so a cone the values compute alike over their shared state is one only when visited
    # after what it reads.)
    # (Then the selects moved to where the values differ, foldsim-share-alternatives: a cone the values
    # compute alike but for one operand is one cone over that operand's select. The same kind of rewrite:
    # sound of any select, after the check.)
    run([foldsim_opt, united, NO_OP_DUMP,
         '--pass-pipeline=builtin.module(canonicalize,foldsim-sort,cse,canonicalize,foldsim-sort,cse,canonicalize,'
         f'foldsim-share-alternatives{{param={param}}},canonicalize,foldsim-sort,cse,canonicalize)', '-o', flat])
    # What is built, and what every later check takes for the design, is the united design after these
    # rewrites: each value checked again on it. With the value selected it must be the design elaborated at
    # that value, module by module: by its text where the canonicalizer leaves it the same, else by what the
    # module computes (foldsim-equiv, its instances open).

    def check_shared(v):
        import foldscout_function
        mine, ref = at(f'{param}_{v}_shared.mlir'), at(f'{param}_{v}_normal.mlir')
        bind = f'foldsim-bind-alternative{{param={param} value={v} strip-syms}}'
        # (The design at the value in its normal form: the check above wrote it, where it ran.)
        for src, dst in ((flat, mine), *([(files[v], ref)] if united_shown else [])):
            r = spawn([foldsim_opt, src, NO_OP_DUMP,
                       f'--pass-pipeline=builtin.module({bind},{ENABLE_NORMAL},{bind},{ENABLE_NORMAL})', '-o', dst])
            if r.returncode:
                return [l for l in r.stderr.strip().splitlines() if 'error' in l][:4] or ['foldsim-opt failed'], []
        want, got = module_texts(open(ref).read()), module_texts(open(mine).read())
        names = [n for n in want if n != '<top-level>']
        gone = [f'{n}: not in the united design at {param}={v}' for n in names if n not in got] \
            + [f'{n}: in the united design at {param}={v}, not in the design there' for n in got
               if n not in want]
        if gone:
            return gone, []
        constants = lambda lines: sorted(l for l in lines if re.match(r'\s+%c[\w-]* = hw\.constant ', l))
        rest = lambda lines: [l for l in lines if not re.match(r'\s+%c[\w-]* = hw\.constant ', l)]
        differ = [n for n in names if rest(want[n]) != rest(got[n]) or constants(want[n]) != constants(got[n])]
        if not differ:
            return [], []
        work = at(f'{param}_{v}_function')
        os.makedirs(work, exist_ok=True)
        opened = []
        for src, name in ((mine, 'shared_open.mlir'), (ref, 'design_open.mlir')):
            dst = os.path.join(work, name)
            r = spawn([foldsim_opt, src, NO_OP_DUMP, '--pass-pipeline=builtin.module(foldsim-open-instances)',
                       '-o', dst])
            if r.returncode:
                return [r.stderr.strip()[-300:] or 'foldsim-open-instances failed'], []
            opened.append(dst)
        return foldscout_function.same_function(foldsim_opt, opened[0], opened[1], differ, work, fields=True), differ

    t0 = time.time()
    by_function = {}
    record, keep = foldscout_function.shown(foldsim_opt, 'share-alternatives', [flat] + given, f'{param} {todo}',
                                            by=os.path.realpath(__file__))
    if record is not None:
        by_function = {int(v): d for v, d in record['by_function'].items()}
    for v, (diffs, differ) in zip(todo, ordered(check_shared, todo) if record is None else ()):
        if diffs:
            failed[v] = diffs
        elif differ:
            by_function[v] = differ
    if record is None and not failed:
        keep(dict(by_function=by_function))
    with open(out('check_times.txt'), 'a') as f:
        f.write(f'share-alternatives: {time.time() - t0:.2f} s (' + ('shown before; ' if record is not None else '')
                + '; '.join(f'{param}={v} by function: {", ".join(d)}' for v, d in by_function.items()) + ')\n')
    if failed:
        for v in sorted(failed):
            print(f'foldsim: --runtime-enables: {param}={v}: refused: the united design with what the values '
                  'compute alike built once (foldsim-share-alternatives) is not the design\'s:', file=sys.stderr)
            for line in failed[v][:8]:
                print('foldsim:     ' + line, file=sys.stderr)
        for f in ('models.mlir', 'foldsim_sim.sv', 'foldsim_sim.mlir', 'schedule.txt'):
            if os.path.exists(out(f)):
                os.remove(out(f))
        sys.exit(f'foldsim: --runtime-enables: {param} at ' + ', '.join(f'{param}={v}' for v in sorted(failed))
                 + ': no simulator built')
    print(f'foldsim: --runtime-enables: {param}: what the values compute alike built once: with each value '
          'selected still the design elaborated there'
          + (' (' + '; '.join(f'{param}={v}: {", ".join(d)} by what they compute' for v, d in by_function.items())
             + ')' if by_function else ''), file=sys.stderr)
    # (FOLDSIM_PROFILE: an observer of a united module that some values' designs have and others lack is held
    # at zero while one that lacks it is selected -- its field reports nothing there, and a backend's region
    # (--reconfigurable) keeps its own observers alone; foldsim-observer-values. Every check above strips
    # observers, so none changes.)
    if getattr(a, 'profile', False):
        # (Written beside and moved over it: foldsim-opt reads its input mapped, and writing over it in place
        # truncates what it reads -- a bus error on a large design.)
        r = run([foldsim_opt, flat, NO_OP_DUMP, '--pass-pipeline=builtin.module(foldsim-observer-values{'
                 f'param={param} values={",".join(f"{v}={files[v]}" for v in sorted(files))} '
                 f'report={out("observer_values.json")}}})', '-o', flat + '.held'], check=False, capture_output=True)
        if not r.returncode:
            os.replace(flat + '.held', flat)
        if r.returncode:
            sys.exit('foldsim: --profile: ' + (r.stderr.strip().splitlines() or ['foldsim-observer-values failed'])[-1])
        for line in r.stderr.splitlines():
            if line.startswith('foldsim-observer-values: '):
                print('foldsim: --profile: ' + line[len('foldsim-observer-values: '):], file=sys.stderr)
    keys = sorted(files)
    # (FOLDSCOUT_PR --reserve-values: values of no backend yet, keys of the table and the guard all the same,
    # so a later backend's region fits this static part: --static-part.)
    keys = sorted(set(keys) | set(reserved_values(a)))
    table = '/'.join(f'{k}={k}' for k in keys)
    # (The top's own logic reads it from the selector class; once the models are cut the selector
    # is taken out and that input listed as the top model's own run-time input: foldsim-tie-selector.)
    # (Before a size's generalization, where --runtime-sizes added one: the generalized model then
    # keeps the selected value's input beside the size's, and foldsim-bind-sizes binds the size's alone.
    # The plain models the size is checked against are tied likewise, and so are the generalized
    # models checked (sizes_checked: the built models' pipeline before their reads are indexed).)
    reserve = ','.join(map(str, reserved_values(a)))
    tie = [f'foldsim-tie-selector{{param={param}' + (f' reserve={reserve}' if reserve else '') + '}',
           'canonicalize', 'foldsim-sort', 'cse']
    plain = getattr(a, 'sizes_plain', None)
    if plain is not None:
        OPTIMIZE[len(plain):len(plain)] = tie
        checked = getattr(a, 'sizes_checked', None)
        if checked is not None:
            checked[len(plain):len(plain)] = tie
        plain.extend(tie)
    else:
        OPTIMIZE.extend(tie)
    entries = []
    # (Each united class takes the selected value on its input foldscout_<PARAM>, tied to this
    # value's in every instance: the same simulator input feeds it.)
    # (A class that holds classes is a netlist once cut: its own logic, the model <class>_model, reads
    # the input.)
    for mod in json.load(open(out('enables.json')))['modules']:
        if mod.get('united') and mod['module'] != a.top:
            model = mod['module'] + ('_model' if mod.get('instances') else '')
            entries.append(f'{model}:foldscout_{param}=param_{param}@{table}')
    a.runtime_inputs = ','.join(x for x in (getattr(a, 'runtime_inputs', ''), *entries) if x)
    # (The fold leaves out the positions of an unselected value's instances: the port that selects.)
    a.runtime_enable_port = f'param_{param}'
    # (FOLDSCOUT_MULTISCHED --multi-schedule: the fold once a value of these.)
    a.enable_values = (param, value, keys)
    text = open(flat).read()
    return [n for n in re.findall(r'^  hw\.module (?:private )?@([\w$.]+)\(', text, re.M) if n != a.top]


def reserved_values(a):
    """FOLDSCOUT_PR --reserve-values V,..: the values of the enable a later backend may take."""
    got = getattr(a, 'reserve_values', '') or ''
    try:
        return sorted({int(v) for v in got.split(',') if v.strip()})
    except ValueError:
        sys.exit(f'foldsim: --reserve-values {got}: a list of integers')


def reconfig_regions(a, foldsim_opt, tool, sim, out):
    """FOLDSCOUT_PR --reconfigurable CLASS: the union's simulator cut at the class's copy modules
    (foldsim-reconfig-region; <CLASS>_static, and <CLASS>_copy<j>_static with --copies): <out>/foldsim_sim.sv
    the static part (the copies external), and each value's region, the copies alone with their select fixed
    and what the other values compute taken out. Every region has the static part's ports for each copy
    (checked here) and the union's timing; each value's exactness is the union's (--runtime-enables checked
    it before the build)."""
    m = re.fullmatch(r'(\w+)=(\d+):(\d+=[^,]+(?:,\d+=[^,]+)*)', a.runtime_enables)
    param = m.group(1)
    values = sorted({int(m.group(2))} | {int(e.split('=', 1)[0]) for e in m.group(3).split(',')})
    cls = a.reconfigurable
    select, port = f'foldscout_{param}', f'param_{param}'
    sim_text = open(sim).read()
    copies = re.findall(r'^  hw\.module (?:private )?@(' + re.escape(cls) + r'(?:_copy\d+)?_static)\(', sim_text, re.M)
    if not copies:
        sys.exit(f'foldsim: --reconfigurable {cls}: no copy module {cls}_static in the simulator')
    cut = lambda mod, keep: f'foldsim-reconfig-region{{module={mod} input={select} port={port} keep={keep}}}'
    static_mlir = out('foldsim_sim_static.mlir')
    run([foldsim_opt, sim, NO_OP_DUMP, f'--pass-pipeline=builtin.module({",".join(cut(c, "static") for c in copies)})',
         '-o', static_mlir])
    run([tool('firtool'), '--format=mlir', static_mlir,
         '--add-vivado-ram-address-conflict-synthesis-bug-workaround', '-o', out('foldsim_sim.sv')])
    # Each copy instance a hierarchy of its own through synthesis and implementation, its ports kept: the cell
    # a reconfigurable partition becomes (the DFX flow's child RP), whatever a backend leaves unread or constant.
    text = open(out('foldsim_sim.sv')).read()
    text, kept = re.subn(r'^(\s*)((?:' + '|'.join(map(re.escape, copies)) + r') \w+ \()', r'\1(* keep_hierarchy = "yes", '
                         r'dont_touch = "true" *)\n\1\2', text, flags=re.M)
    open(out('foldsim_sim.sv'), 'w').write(text)
    # --static-part: this build's static part must be the earlier one's, bit for bit (then every region of
    # either build fits it: each region is exact against its own union, cut from one static netlist).
    old_part = getattr(a, 'static_part', '')
    if old_part:
        # (Compared without the locators firtool writes, the files' paths, which differ from build to build.)
        netlist = lambda f: ([re.sub(r'\s*// \S+\.mlir:\d+:\d+.*$', '', l) for l in open(f).read().splitlines()]
                             if os.path.exists(f) else [])
        mine, theirs = netlist(out('foldsim_sim.sv')), netlist(os.path.join(old_part, 'foldsim_sim.sv'))
        if mine != theirs:
            import difflib
            diff = [l for l in difflib.unified_diff(theirs, mine, 'old', 'new', n=0, lineterm='')
                    if l[:1] in '+-' and l[:3] not in ('+++', '---')]
            # (Nothing of this build left to be taken for a region of the old static part.)
            for f in ('foldsim_sim.sv', 'reconfig.json'):
                if os.path.exists(out(f)):
                    os.remove(out(f))
            shutil.rmtree(out('regions'), ignore_errors=True)
            sys.exit(f'foldsim: --static-part {old_part}: refused: this build\'s static part is not that one '
                     f'({len(diff)} lines differ, first: {diff[:1]}): the new backend changes what stays on the FPGA '
                     f'(its schedule, the logic that follows the value outside {cls}, or its observers beyond the old '
                     'row: --profile-spare): rebuild the static part')
    def sig(text, mod):
        m = re.search(r'hw\.module(?:\.extern)?(?: private)? @' + re.escape(mod) + r'\((.*?)\)(?: attributes|\s*\{|\n)',
                      text)
        return m.group(1) if m else None
    static_text = open(static_mlir).read()
    regions = []
    for v in values:
        d = out(os.path.join('regions', cls, f'{param}_{v}'))
        os.makedirs(d, exist_ok=True)
        files, modules, regs, mems = [], [], 0, 0
        for c in copies:
            rm = os.path.join(d, f'{c}.mlir')
            run([foldsim_opt, sim, NO_OP_DUMP, '--pass-pipeline=builtin.module(' + cut(c, 'region').replace('}', f' value={v}}}')
                 + ',hw.module(canonicalize,foldsim-remove-dead-state,canonicalize),cse)', '-o', rm])
            got, want = sig(open(rm).read(), c), sig(static_text, c)
            if got != want:
                sys.exit(f'foldsim: --reconfigurable {cls}: the region of {param}={v} has other ports than the '
                         f'static part\'s {c}:\n  {got}\n  {want}')
            sv = os.path.join(d, f'{c}.sv')
            run([tool('firtool'), '--format=mlir', rm,
                 '--add-vivado-ram-address-conflict-synthesis-bug-workaround', '-o', sv])
            # The region's own modules (its memories) prefixed by the copy's name: one name space with the
            # static part, whatever region is loaded beside it.
            text = open(sv).read()
            own = [n for n in re.findall(r'^module (\w+)\(', text, re.M) if n != c]
            for n in own:
                text = re.sub(r'\b' + re.escape(n) + r'\b', f'{c}__{n}', text)
            open(sv, 'w').write(text)
            mlir = open(rm).read()
            files.append(os.path.relpath(sv, out('')))
            modules += [c] + [f'{c}__{n}' for n in own]
            regs += len(re.findall(r'= seq\.firreg ', mlir))
            mems += len(re.findall(r'= seq\.firmem ', mlir))
        regions.append({'value': v, 'sv': files, 'modules': modules, 'registers': regs, 'memories': mems})
    instances = {c: re.findall(r'hw\.instance "([^"]+)"(?: sym @\S+)? @' + re.escape(c) + r'\(', static_text)
                 for c in copies}
    with open(out('reconfig.json'), 'w') as f:
        json.dump({'class': cls, 'copies': instances, 'param': param, 'port': port,
                   'guard': f'{port}_unlisted', 'static': 'foldsim_sim.sv', 'regions': regions,
                   'reserved': reserved_values(a),
                   # (A region's profile stream is decoded with the JSON of the build that made it: two later builds
                   # against one static part each lay out their own new observers in its spare.)
                   **({'profile_json': os.path.abspath(out('foldsim_sim.json'))} if getattr(a, 'profile', False) else {}),
                   **({'static_part': os.path.abspath(old_part)} if old_part else {})}, f, indent=1)
    print(f'foldsim: --reconfigurable {cls}: the static part in {out("foldsim_sim.sv")} (copies '
          f'{", ".join(f"{c} x{len(i)}" for c, i in instances.items())}), a region a value of {param}: ' +
          ', '.join(f'{r["value"]} ({r["registers"]} registers, {r["memories"]} memories)' for r in regions),
          file=sys.stderr)


def schedule_profile(step, out, n, path=None):
    """FOLDSCOUT_MULTISCHED with --profile: the fold `step` of schedule `n` writes its profile sources to a file of
    its own (`path`, by default <out>/profile_sources_s<n>.json; united by unite_schedule_profiles), and with
    --profile-self numbers
    its self record (profile-schedule=<n>: the record's `schedule` field, the selected schedule's in the united
    simulator)."""
    if ' profile-report=' not in step:
        return step
    path = path or out(f'profile_sources_s{n}.json')
    step = re.sub(r' profile-report=\S+?(?=[ }])', f' profile-report={path}', step)
    if re.search(r' profile-self(?=[ }])', step):
        step = step[:-1] + f' profile-schedule={n}}}'
    return step


def unite_schedule_profiles(a, out, schedules, port, paths=None, merged=False):
    """FOLDSCOUT_MULTISCHED with --profile: the schedules' profile sources (schedule_profile's files) as the united
    simulator's <out>/profile_sources.json. Its outputs are the selected schedule's simulator's (foldsim-union-
    schedules), so a run's stream is that schedule's: the observers' sources must be one for every schedule (the
    stream does not say whose an observer's row is), else refused by name. The self record (--profile-self) says
    its schedule (`schedule`), so each schedule's own accounting is kept: `self.schedules`, a schedule each
    ({schedule, port, keys, others, ii, copies, configs}: `others`, the schedule of every key no other lists), each
    configuration named as its schedule's run (the enable's value=<key>, or schedule=<n> of a group of keys).
    `schedules`: [(n, keys, others, name part)]; `paths`: schedule -> its file. `merged`: the observers' sources
    are <out>/profile_sources.json already (--multi-schedule: the longest value's, merged by presence in main),
    so only the self record is united here."""
    texts = {}
    for n, _, _, _ in schedules:
        path = paths[n] if paths else out(f'profile_sources_s{n}.json')
        if not os.path.exists(path):
            sys.exit(f'foldsim: --profile with several schedules: schedule {n} wrote no profile sources')
        texts[n] = json.load(open(path))
    first = schedules[0][0]
    if merged:
        base = {k: v for k, v in json.load(open(out('profile_sources.json'))).items() if k != 'self'}
    else:
        base = {k: v for k, v in texts[first].items() if k != 'self'}
    for n, _, _, _ in ([] if merged else schedules[1:]):
        mine = {k: v for k, v in texts[n].items() if k != 'self'}
        if mine != base:
            what = sorted(k for k in set(mine) | set(base) if mine.get(k) != base.get(k))
            sys.exit(f'foldsim: --profile with several schedules ({port}): the schedules\' observers differ (schedule '
                     f'{first} and {n}: {", ".join(what)}): not supported (a run\'s stream is the selected '
                     'schedule\'s, and its rows do not say whose; one set of sources is decoded)')
    prof = dict(base)
    if 'self' in texts[first]:
        common = ('id', 'kind', 'words', 'fields', 'width', 'values')
        head = {k: texts[first]['self'][k] for k in common if k in texts[first]['self']}
        prof['self'] = dict(head, port=port, schedules=[])
        for n, keys, others, part in schedules:
            me = texts[n].get('self')
            if me is None or {k: me[k] for k in common if k in me} != head or me.get('schedule') != n:
                sys.exit(f'foldsim: --profile-self with several schedules ({port}): schedule {n}\'s self record is '
                         'not of the others\' layout: not supported')
            configs = []
            for c in me['configs']:
                name = c['name'] if part in c['name'].split(';') else \
                    (part if c['name'] == '-' else f'{c["name"]};{part}')
                configs.append(dict(c, name=name))
            prof['self']['schedules'].append({'schedule': n, 'keys': [int(k) for k in keys], 'others': others,
                                              'ii': me['ii'], 'copies': me['copies'], 'configs': configs})
    with open(out('profile_sources.json'), 'w') as f:
        json.dump(prof, f)


def multi_schedule(a, foldsim_opt, sim_input, pipeline, sim, out):
    """FOLDSCOUT_MULTISCHED --multi-schedule: the simulator of a run-time enable
    with each value scheduled on its own. The models are made once; the fold
    (and what follows it in `pipeline`) runs once a value of the enable, with
    enable-schedule=<key>: that value's instances alone, each model's late
    outputs as the model bound at that value computes them, so that value's
    own frame (<out>/schedule_<PARAM>_<KEY>.txt). foldsim-union-schedules
    then unites the values' simulators (the copies one where the values'
    agree; each value's sequencer and links; the outputs the selected
    value's, by param_<PARAM>). schedule.txt: each value's frame, then each
    value's report."""
    param, value, keys = a.enable_values
    fold_at = next(i for i, step in enumerate(pipeline) if step.startswith('foldsim-fold-static{'))
    if fold_at:
        models = out('models_enables.mlir')
        run([foldsim_opt, sim_input, NO_OP_DUMP, f'--pass-pipeline=builtin.module({",".join(pipeline[:fold_at])})',
             '-o', models])
        sim_input, pipeline = models, pipeline[fold_at:]
    fold = pipeline[0]
    # (The state planner's report and its refold are the one-schedule build's: not asked for here.)
    fold = re.sub(r' state-scratch-report=\S+?(?=[ }])', '', fold)
    files, frames, reports, unforwarded, steps = {}, {}, {}, set(), {}
    for k in keys:
        rep = out(f'schedule_{param}_{k}.txt')
        step = re.sub(r' report=\S+?(?=[ }])', f' report={rep}', fold)
        if ' report=' not in step:
            step = step[:-1] + f' report={rep}}}'
        step = step[:-1] + f' enable-schedule={k}}}'
        # (FOLDSIM_PROFILE: each value's own profile report, merged below: the instances each value has.)
        step = schedule_profile(step, out, k, out(f'profile_sources_{param}_{k}.json'))
        # (A fixed design's value: its instances, all of them, with no count.)
        if str(k) in getattr(a, 'enable_fixed', '').split(','):
            step = re.sub(r' (runtime-counts|count-read-first)=\S+?(?=[ }])', '', step)
        files[k] = out(f'foldsim_sim_{param}_{k}.mlir')
        r, why = run_why([foldsim_opt, sim_input, NO_OP_DUMP,
                          f'--pass-pipeline=builtin.module({",".join([step] + pipeline[1:])})', '-o', files[k]])
        if r.returncode:
            # (A read forwarded past a wire may be one the fold refuses -- a counted instance reading a
            # later one, which the instance between them made a read of its own: the value folded as the
            # netlist has it.)
            step = step[:-1] + ' enable-schedule-forward=false}'
            unforwarded.add(k)
            print(f'foldsim: --multi-schedule: {param}={k}: not scheduled with reads forwarded past wires: '
                  'folded without', file=sys.stderr)
            r, why = run_why([foldsim_opt, sim_input, NO_OP_DUMP,
                              f'--pass-pipeline=builtin.module({",".join([step] + pipeline[1:])})', '-o', files[k]])
        if r.returncode:
            sys.exit(f'foldsim: --multi-schedule: {param}={k} not scheduled{why}: no simulator built')
        steps[k] = step
        reports[k] = open(rep).read()
        ii = re.search(r'II = (\d+)', reports[k])
        frames[k] = int(ii.group(1)) if ii else 0
        # (Reads forwarded past an instance that is a wire at the value change which producer each
        # reader waits for, which can place otherwise: the value folded again without, the shorter kept;
        # at the same frame, without -- the netlist as the other values have it, whose state and links
        # the united simulator then shares more of.)
        if re.search(r'^enable-schedule: \d+ outputs that are wires', reports[k], re.M):
            alt = out(f'foldsim_sim_{param}_{k}.noforward.mlir')
            arep = rep + '.noforward'
            astep = step.replace(f' report={rep}', f' report={arep}')[:-1] + ' enable-schedule-forward=false}'
            # (--profile: its sources to a file of their own, the kept fold's taken.)
            prof = out(f'profile_sources_{param}_{k}.json')
            astep = astep.replace(f' profile-report={prof}', f' profile-report={prof}.noforward')
            r = run([foldsim_opt, sim_input, NO_OP_DUMP,
                     f'--pass-pipeline=builtin.module({",".join([astep] + pipeline[1:])})', '-o', alt], check=False)
            aii = re.search(r'II = (\d+)', open(arep).read()) if not r.returncode and os.path.exists(arep) else None
            if aii and int(aii.group(1)) <= frames[k]:
                print(f'foldsim: --multi-schedule: {param}={k}: II {aii.group(1)} without reads forwarded past '
                      f'wires (with: {frames[k]}): kept', file=sys.stderr)
                os.replace(alt, files[k])
                os.replace(arep, rep)
                if os.path.exists(prof + '.noforward'):
                    os.replace(prof + '.noforward', prof)
                steps[k] = astep.replace(f' report={arep}', f' report={rep}').replace(
                    f' profile-report={prof}.noforward', f' profile-report={prof}')
                unforwarded.add(k)
                reports[k] = open(rep).read()
                frames[k] = int(aii.group(1))
            else:
                for f in (alt, arep, prof + '.noforward'):
                    if os.path.exists(f):
                        os.remove(f)
    # (One sequencer: a value whose frame takes a narrower position counter than the longest value's is
    # folded again with the longest's width, so that the values' positions are one register and their
    # tables are read alike in the united simulator; its frame is unchanged.)
    most = max(frames.values())
    for k in keys:
        if frames[k] and frames[k].bit_length() < most.bit_length():
            step = steps[k][:-1] + f' enable-schedule-frame={most}}}'
            run([foldsim_opt, sim_input, NO_OP_DUMP,
                 f'--pass-pipeline=builtin.module({",".join([step] + pipeline[1:])})', '-o', files[k]])
    variants = ','.join(f'{k}={files[k]}' for k in keys if k != value)
    r, why = run_why([foldsim_opt, files[value], NO_OP_DUMP,
                      f'--pass-pipeline=builtin.module(foldsim-union-schedules{{param={param} value={value} '
                      f'variants={variants} port=param_{param} report={out("schedules.json")}}},'
                      f'canonicalize,foldsim-sort,cse)', '-o', sim])
    if r.returncode:
        sys.exit(f'foldsim: --multi-schedule: the values\' simulators of {param} not united{why}: no simulator built')
    # (FOLDSIM_PROFILE: the base profile report, the value's with the most instances; the others' merged by
    # presence where the JSON is written.)
    reps = {k: out(f'profile_sources_{param}_{k}.json') for k in keys}
    reps = {k: f for k, f in reps.items() if os.path.exists(f)}
    if reps:
        size = lambda f: sum(len(s.get('instances', [])) for s in json.load(open(f))['sources'])
        shutil.copyfile(max(reps.values(), key=size), out('profile_sources.json'))
    # The modes of the union's timing (flow/v80/key_modes.tcl): a mode a united value, the simulator's register
    # of the selected schedule at it.
    with open(out('schedules.json')) as f:
        united = json.load(f).get('values', [])
    if getattr(a, 'profile', False):
        unite_schedule_profiles(a, out, [(k, [k], False, f'value={k}') for k in keys], f'param_{param}',
                                {k: out(f'profile_sources_{param}_{k}.json') for k in keys}, merged=True)
    with open(out('foldsim_modes.txt'), 'w') as f:
        f.write('# Generated by foldsim (--multi-schedule). Do not edit. Read by flow/v80/key_modes.tcl.\n')
        for k in united:
            f.write(f'mode param_{param} = {k}\nselect foldscout_schedule_{param} {k}\nkey param_{param} {k}\n')
    most = max(frames.values())
    # (The SLR check refolds the longest value's schedule: schedule.txt's II.)
    longest = next(k for k in keys if frames[k] == most)
    a.multi_schedule_longest = f' enable-schedule={longest}' + (' enable-schedule-forward=false'
                                                                 if longest in unforwarded else '')
    with open(out('schedule.txt'), 'w') as f:
        f.write(f'foldsim-fold-static: II = {most}\n')
        f.write(f'separate schedules (FOLDSCOUT_MULTISCHED) param_{param}: '
                + ', '.join(f'{k}: II {frames[k]}' for k in keys) + '\n')
        for k in keys:
            f.write(f'\n== param_{param} = {k}\n{reports[k]}')
    print(f'foldsim: --multi-schedule: param_{param}: '
          + ', '.join(f'{k}: II {frames[k]}' for k in keys), file=sys.stderr)


def key_schedules(a, foldsim_opt, sim_input, pipeline, sim, out):
    """FOLDSCOUT_MULTISCHED --key-schedules: a schedule a group of a run-time
    port's keys, beside the one schedule of every key. The models are made
    once. The fold runs once with no group (every key's schedule, exact at
    every key) and once a group with schedule-keys=<port>=<keys>: each model's
    late outputs as its run-time inputs' values over the group's keys make
    them, a count listed on the port at the group's counts alone
    (<out>/schedule_keys_<G>.txt; 0: every key's). The instances a group's
    counts leave out stay in its design, so that its copies are every key's,
    and are laid out of its frame, which is that of its instances alone (the
    fold's, at positions every count leaves out). A group whose schedule is
    not shorter at its counts than every key's is left out: its keys keep
    that one. Every fold builds a class's copy for the least state gap and
    the shortest frame of any of the schedules, so that the copy is one
    module in all of them and foldsim-union-schedules keeps it one; the
    simulators are united as --multi-schedule unites an enable's values', the
    group selected by the first port's key (no input is added)."""
    groups = [[]]
    for text in a.key_schedules.split('|'):
        ports = []
        for part in text.strip().split(';'):
            port, _, keys = part.strip().partition('=')
            if not re.fullmatch(r'\w+', port) or not re.fullmatch(r'\d+(/\d+)*', keys):
                sys.exit(f'foldsim: --key-schedules: \'{part}\' is not <port>=<key>/<key>...')
            ports.append((port, keys.split('/')))
        groups.append(ports)
    port = groups[1][0][0]
    select = {}
    for g, ports in enumerate(groups):
        if not g:
            continue
        if ports[0][0] != port:
            sys.exit(f'foldsim: --key-schedules: every group lists the keys of {port} first (the port that selects)')
        for k in ports[0][1]:
            if k in select:
                sys.exit(f'foldsim: --key-schedules: {port} = {k} is in two groups')
            select[k] = g
    fold_at = next(i for i, step in enumerate(pipeline) if step.startswith('foldsim-fold-static{'))
    if fold_at:
        models = out('models_keys.mlir')
        run([foldsim_opt, sim_input, NO_OP_DUMP, f'--pass-pipeline=builtin.module({",".join(pipeline[:fold_at])})',
             '-o', models])
        sim_input, pipeline = models, pipeline[fold_at:]
    fold = re.sub(r' state-scratch-report=\S+?(?=[ }])', '', pipeline[0])
    keyed = lambda g: (' schedule-keys=' + ','.join(f'{p}={"/".join(ks)}' for p, ks in groups[g])) \
        if groups[g] else ''
    name = lambda g: f'{port} = {"/".join(groups[g][0][1])}' if g else 'every key'

    def step_of(g, more):
        rep = out(f'schedule_keys_{g}.txt')
        step = re.sub(r' report=\S+?(?=[ }])', f' report={rep}', fold)
        if ' report=' not in step:
            step = step[:-1] + f' report={rep}}}'
        return rep, schedule_profile(step[:-1] + keyed(g) + more + '}', out, g)
    # The counts the port's keys list (a count listed on the port that selects), for the groups' frames.
    counts = {}
    m = re.search(r'runtime-counts=\S*?=' + re.escape(port) + r'@([\d=/]+)', fold)
    if m:
        counts = dict(row.split('=') for row in m.group(1).split('/'))

    def frames_at(text, keys):
        """The schedule's frames at the counts of `keys` (every line of each count), or its II."""
        at = sorted({counts[k] for k in keys if k in counts}, key=int)
        lines = [int(f) for c in at for f in re.findall(rf'count {c}: frame (\d+)', text)]
        ii = re.search(r'II = (\d+)', text)
        return lines or [int(ii.group(1)) if ii else 0]
    # Each schedule first, without a simulator: the groups kept, and the copies' shape.
    gaps, shortest, texts = {}, 0, {}
    shorter = lambda x, y: len(x) == len(y) and all(p <= q for p, q in zip(x, y)) and sum(x) < sum(y)

    def scheduled(g):
        rep, step = step_of(g, ' schedule-only')
        r, why = run_why([foldsim_opt, sim_input, NO_OP_DUMP, f'--pass-pipeline=builtin.module({step})', '-o',
                          os.devnull])
        if r.returncode:
            sys.exit(f'foldsim: --key-schedules: {name(g)} not scheduled{why}: no simulator built')
        return open(rep).read()
    for g in range(len(groups)):
        texts[g] = scheduled(g)
    kept = [0]
    for g in range(1, len(groups)):
        own, every = frames_at(texts[g], groups[g][0][1]), frames_at(texts[0], groups[g][0][1])
        if shorter(own, every):
            kept.append(g)
        else:
            print(f'foldsim: --key-schedules: {name(g)}: its own schedule is not shorter at its keys '
                  f'({"/".join(map(str, own))} against {"/".join(map(str, every))}): every key\'s kept there',
                  file=sys.stderr)
            os.remove(out(f'schedule_keys_{g}.txt'))
    if len(kept) < 2:
        print('foldsim: --key-schedules: no group\'s own schedule is shorter: one schedule', file=sys.stderr)
        os.replace(out('schedule_keys_0.txt'), out('schedule.txt'))
        run([foldsim_opt, sim_input, NO_OP_DUMP, f'--pass-pipeline=builtin.module({",".join(pipeline)})', '-o', sim])
        return
    for g in kept:
        for cls, gap in re.findall(r'^  (\S+) x\d+ .*?state gap (-?\d+)', texts[g], re.M):
            gaps[cls] = min(gaps.get(cls, int(gap)), int(gap))
        for n in re.findall(r'(?:II =|: frame) (\d+)', texts[g]):
            shortest = min(shortest or int(n), int(n))
    # (A ring where every kept schedule passes the copy's instances in a ring order.)
    rings = None
    for g in kept:
        m = re.search(r'^  copy rings:(.*)$', texts[g], re.M)
        mine = set(m.group(1).split()) if m else set()
        rings = mine if rings is None else rings & mine
    shape = (' copy-state-gaps=' + ','.join(f'{n}:{g}' for n, g in sorted(gaps.items())) if gaps else '') \
        + (' copy-rings=' + ','.join(sorted(rings)) if gaps and rings else '') + f' copy-frame={shortest}'
    files, frames, reports, steps = {}, {}, {}, {}
    for g in kept:
        rep, step = step_of(g, shape)
        files[g] = out(f'foldsim_sim_keys_{g}.mlir')
        r, why = run_why([foldsim_opt, sim_input, NO_OP_DUMP,
                          f'--pass-pipeline=builtin.module({",".join([step] + pipeline[1:])})', '-o', files[g]])
        if r.returncode:
            sys.exit(f'foldsim: --key-schedules: {name(g)} not built with the copies of every schedule{why}: '
                     'no simulator built')
        steps[g] = step
        reports[g] = open(rep).read()
        ii = re.search(r'II = (\d+)', reports[g])
        frames[g] = int(ii.group(1)) if ii else 0
    # (One sequencer: the position counter as wide as the longest schedule's, as --multi-schedule.)
    most = max(frames.values())
    for g in frames:
        if frames[g] and frames[g].bit_length() < most.bit_length():
            step = steps[g][:-1] + f' enable-schedule-frame={most}}}'
            run([foldsim_opt, sim_input, NO_OP_DUMP,
                 f'--pass-pipeline=builtin.module({",".join([step] + pipeline[1:])})', '-o', files[g]])
    variants = ','.join(f'{g}={files[g]}' for g in kept if g)
    table = '/'.join(f'{k}={g if g in kept else 0}' for k, g in select.items())
    r, why = run_why([foldsim_opt, files[0], NO_OP_DUMP,
                      f'--pass-pipeline=builtin.module(foldsim-union-schedules{{param=KEYS_{port} value=0 '
                      f'variants={variants} port={port} select={table} report={out("schedules.json")}}},'
                      f'canonicalize,foldsim-sort,cse)', '-o', sim])
    if r.returncode:
        sys.exit(f'foldsim: --key-schedules: the schedules\' simulators of {port} not united{why}: no simulator built')
    if getattr(a, 'profile', False):
        # (Every schedule's keys: a kept group's own; every key's (0) those of the groups not kept, and any key
        # no group lists.)
        for g in range(1, len(groups)):
            if g not in kept and os.path.exists(out(f'profile_sources_s{g}.json')):
                os.remove(out(f'profile_sources_s{g}.json'))
        unite_schedule_profiles(a, out, [(g, groups[g][0][1] if g else [k for k, h in select.items() if h not in kept],
                                          not g, f'schedule={g}') for g in kept], port)
    # The modes of the union's timing (flow/v80/key_modes.tcl): the value the simulator's register of the selected
    # schedule holds, and the keys each kept schedule serves. Every other key's are known where the port lists its
    # keys as a count's; else that mode names none.
    with open(out('foldsim_modes.txt'), 'w') as f:
        f.write('# Generated by foldsim (--key-schedules). Do not edit. Read by flow/v80/key_modes.tcl.\n')
        own = {k for g in kept if g for k in groups[g][0][1]}
        for g in kept:
            f.write(f'mode {name(g)}\n')
            f.write(f'select foldscout_schedule_KEYS_{port} {g}\n')
            if g:
                for p, ks in groups[g]:
                    f.write(f'key {p} {" ".join(ks)}\n')
            elif counts:
                f.write(f'key {port} {" ".join(k for k in sorted(set(counts) | set(select), key=int) if k not in own)}\n')
    # (The SLR check refolds every key's schedule: the copies are its.)
    a.multi_schedule_longest = shape
    # (A group's frame: the longest any of its counts runs -- its fold's II also holds the positions of the
    # instances its counts leave out, which no count runs.)
    runs = {g: max(frames_at(reports[g], groups[g][0][1])) if g else frames[g] for g in kept}
    with open(out('schedule.txt'), 'w') as f:
        f.write(f'foldsim-fold-static: II = {max(runs.values())}\n')
        f.write('separate schedules (FOLDSCOUT_MULTISCHED, a group of keys each) '
                + ', '.join(f'{name(g)}: II {runs[g]}' for g in kept) + '\n')
        for g in kept:
            f.write(f'\n== {name(g)}\n{reports[g]}')
    print('foldsim: --key-schedules: ' + ', '.join(f'{name(g)}: II {runs[g]}' for g in kept), file=sys.stderr)


def frame_options(a):
    """The fold-static options of the frame: the earlier one restored, or
    consecutive frames overlapped, if asked."""
    fold = ''
    if a.two_cycle_links:
        fold += ' one-cycle-links=false'
    if a.serial_frames:
        fold += ' overlap-frames=false'
    if a.modulo:
        fold += ' modulo'
    if getattr(a, 'min_ii', 0):
        fold += f' min-ii={a.min_ii}'
    if getattr(a, 'affine_slots', False):
        fold += ' affine-slots'
    if getattr(a, 'affine_auto', False):
        fold += ' affine-auto'
    if getattr(a, 'affine_auto_segments', None):
        fold += f' affine-auto-segments={a.affine_auto_segments}'
    if getattr(a, 'affine_stride', None):
        fold += f' affine-stride={a.affine_stride}'
    if getattr(a, 'affine_auto_bits', None) is not None:
        fold += f' affine-auto-bits={a.affine_auto_bits}'
    if getattr(a, 'slot_segments', 0):
        fold += f' slot-segments={a.slot_segments}'
    if getattr(a, 'slot_column_affine', False):
        fold += ' slot-column-affine'
    if getattr(a, 'slot_table_compose', False):
        fold += ' slot-table-compose'
    if getattr(a, 'pp_sync_banks', 0):
        fold += f' pp-sync-banks={a.pp_sync_banks}'
    if getattr(a, 'slot_ahead', 0):
        fold += f' slot-ahead={a.slot_ahead}'
    if getattr(a, 'modulo_linear', None) is not None:
        fold += f' modulo-linear={a.modulo_linear}'
    if getattr(a, 'ready_choice', ''):
        fold += f' ready-choice={a.ready_choice}'
    if a.interleave_copies:
        fold += ' interleave-copies'
    if getattr(a, 'csf_ready_copies', ''):
        fold += f' csf-ready-copies={a.csf_ready_copies}'
    if getattr(a, 'csf_ready_cones', False):
        fold += ' csf-ready-cones'
    if getattr(a, 'spec_groups', ''):
        fold += f' spec-groups={a.spec_groups}'
        if a.axi_spec == 2:
            fold += ' spec-depth=2'
    if a.env_sinks:
        fold += f' env-sinks={a.env_sinks}'
    if a.zero_latency_links:
        fold += ' zero-latency-links'
    if a.zero_latency_chains:
        fold += ' zero-latency-chains'
    if a.short_lead:
        fold += ' short-lead'
    if a.bubbles:
        fold += ' bubbles'
    if getattr(a, 'profile', False):
        fold += f' profile profile-report={os.path.join(a.out, "profile_sources.json")}'
        # (FOLDSCOUT_PR spare lanes: the class's row ends in zero bits for a later backend's observers; a later
        # build against that static part keeps its row, new fields in the spare.)
        if getattr(a, 'profile_spare', ''):
            fold += f' profile-spare={a.reconfigurable}:{a.profile_spare}'
        if getattr(a, 'static_part', ''):
            fold += f' profile-layout={os.path.abspath(os.path.join(a.static_part, "profile_sources.json"))}'
        # (FOLDSCOUT_PR pin cut: the class's tap valid, instance and target cycle kept in the static part.)
        if getattr(a, 'profile_static_tick', False):
            fold += f' profile-static-tick={a.reconfigurable}'
        if getattr(a, 'profile_self', False):
            fold += f' profile-self profile-tick-bits={getattr(a, "profile_tick_bits", 16)}'
        # (C2 cost cut (c): the classes whose observers are kept in one row an instance.)
        if getattr(a, 'profile_row_store', None):
            fold += f' profile-row-store={",".join(a.profile_row_store)}'
        # (C2 cost cut (b): the rows read out of the stores at a sample, the simulator held.)
        if getattr(a, 'profile_row_read', False):
            fold += ' profile-row-read'
        if getattr(a, 'profile_stall', False):
            if not a.bubbles:
                sys.exit('foldsim: --profile-stall needs --bubbles (the simulator holds itself by bubbles)')
            fold += ' profile-stall'
        if getattr(a, 'hold_at', False):
            if not a.bubbles:
                sys.exit('foldsim: --hold-at needs --bubbles (the simulator holds itself by bubbles)')
            fold += ' hold-at'
        if getattr(a, 'profile_assert_stop', False) and not a.bubbles:
            sys.exit('foldsim: --profile-assert-stop needs --bubbles (the simulator holds itself by bubbles)')
        if getattr(a, 'trace_depth', None) is not None:
            d = a.trace_depth
            if d < 2 or d & (d - 1):
                sys.exit('foldsim: --trace-depth is a power of two, at least 2')
            fold += f' trace-depth={d}'
        if getattr(a, 'trace_compact', False):
            fold += ' trace-compact'
            if a.trace_batch is not None:
                if not 1 <= a.trace_batch <= 255:
                    sys.exit('foldsim: --trace-batch is 1 to 255')
                fold += f' trace-batch={a.trace_batch}'
            if a.trace_delta_bits is not None:
                if a.trace_delta_bits < 1:
                    sys.exit('foldsim: --trace-delta-bits is at least 1')
                fold += f' trace-delta-bits={a.trace_delta_bits}'
        elif getattr(a, 'trace_batch', None) is not None or getattr(a, 'trace_delta_bits', None) is not None:
            sys.exit('foldsim: --trace-batch and --trace-delta-bits go with --trace-compact')
    if getattr(a, 'runtime_counts', ''):
        fold += f' runtime-counts={a.runtime_counts}'
    if getattr(a, 'count_read_first', None):
        fold += f' count-read-first={",".join(a.count_read_first)}'
    if getattr(a, 'runtime_latencies', ''):
        fold += f' runtime-latencies={a.runtime_latencies}'
    if getattr(a, 'runtime_chains', ''):
        fold += f' runtime-chains={a.runtime_chains}'
    if getattr(a, 'runtime_inputs', ''):
        fold += f' runtime-inputs={a.runtime_inputs}'
    if getattr(a, 'runtime_enable_port', ''):
        fold += f' runtime-enable={a.runtime_enable_port}'
    if getattr(a, 'ready_ahead', False):
        fold += ' ready-ahead'
    if getattr(a, 'advance_partials', False):
        fold += ' advance-partials'
        if getattr(a, 'advance_partials_at', None):
            fold += f' advance-partials-at={a.advance_partials_at}'
        if getattr(a, 'advance_partials_plain', False):
            fold += ' advance-partials-cofactor=false'
        if getattr(a, 'advance_partials_terms', None):
            fold += f' advance-partials-terms={a.advance_partials_terms}'
    if getattr(a, 'go_partials', False):
        fold += ' go-partials'
    if getattr(a, 'room_ahead_and_groups', False):
        fold += ' room-ahead-and-groups'
    if getattr(a, 'ring_cands_home', False):
        fold += ' ring-cands-home'
    if getattr(a, 'lookahead_step_regs', False):
        fold += ' lookahead-step-regs'
    if getattr(a, 'pp_write_reg', False):
        fold += ' pp-write-reg'
    if getattr(a, 'last_ahead', False):
        fold += ' last-ahead'
    if getattr(a, 'link_live_last', False):
        fold += ' link-live-last'
    if getattr(a, 'link_live_defer', False):
        fold += ' link-live-defer'
    if getattr(a, 'ready_ahead_split', False):
        fold += ' ready-ahead-split'
    if getattr(a, 'end_ahead', False):
        fold += ' end-ahead'
    if getattr(a, 'ring_landed_split', False):
        fold += ' ring-landed-split'
    if getattr(a, 'ready_ahead_terms', False):
        fold += ' ready-ahead-terms'
        if getattr(a, 'ready_ahead_terms_per', 1) != 1:
            fold += f' ready-ahead-terms-per={a.ready_ahead_terms_per}'
    if getattr(a, 'room_ahead', False):
        fold += ' room-ahead'
        if getattr(a, 'room_regions', False):
            fold += ' room-regions'
        if getattr(a, 'room_ahead_and', False):
            if getattr(a, 'room_regions', False):
                sys.exit('foldsim: --room-ahead-and is not with --room-regions')
            fold += ' room-ahead-and'
    elif getattr(a, 'room_ahead_and', False):
        sys.exit('foldsim: --room-ahead-and needs --room-ahead (fold-static room-ahead-and)')
    elif getattr(a, 'room_regions', False):
        sys.exit('foldsim: --room-regions needs --room-ahead (fold-static room-regions)')
    if getattr(a, 'virtual_memories', None):
        if re.search(r'[\s{}]', a.virtual_memories):
            sys.exit('--virtual-memories: a regex without spaces or braces')
        fold += f' virtual-memories={a.virtual_memories}'
        if getattr(a, 'vmem_controller', 'vmem') == 's28':
            fold += ' vmem-s28'
        if getattr(a, 'vmem_merge_lanes', False):
            fold += ' vmem-merge-lanes'
        if getattr(a, 'vmem_skip_held_reads', False):
            fold += ' vmem-skip-held-reads'
    if getattr(a, 'vmem_auto_bits', 0):
        fold += f' vmem-auto-bits={a.vmem_auto_bits}'
    if getattr(a, 'vmem_auto_instance_bits', 0):
        fold += f' vmem-auto-instance-bits={a.vmem_auto_instance_bits}'
    if getattr(a, 'vmem_cost', False):
        fold += ' vmem-cost'
    if getattr(a, 'vmem_rings', 0):
        fold += f' vmem-rings={a.vmem_rings} vmem-ring-entries={a.vmem_ring_entries}'
    if getattr(a, 'fold_store_rings', 0):
        fold += f' fold-store-rings={a.fold_store_rings}'
    if getattr(a, 'vmem_rings', 0) or getattr(a, 'fold_store_rings', 0):
        if getattr(a, 'vmem_ring_flight', 32) != 32:
            fold += f' vmem-ring-flight={a.vmem_ring_flight}'
        if a.vmem_ring_image_each:
            fold += ' vmem-ring-image-each=true'
        if getattr(a, 'vmem_ring_class_control', False):
            fold += ' vmem-ring-class-control=true'
    if a.unstaged_env:
        fold += ' staged-env=false'
    if getattr(a, 'announced_env', False):
        fold += ' announced-env'
    if getattr(a, 'register_state_entries', None) is not None:
        fold += f' register-state-entries={a.register_state_entries}'
    if getattr(a, 'ready_levels', 'auto') != 'auto':
        fold += f' ready-levels={a.ready_levels}'
    if getattr(a, 'forward_after_levels', None) is not None:
        fold += f' forward-after-levels={a.forward_after_levels}'
    if getattr(a, 'no_share_link_writes', False):
        fold += ' share-link-writes=false'
    if getattr(a, 'zero_chain_hops', None):
        fold += f' zero-chain-hops={a.zero_chain_hops}'
    if getattr(a, 'zero_chain_levels', None):
        fold += f' zero-chain-levels={a.zero_chain_levels}'
    if getattr(a, 'page', '') and a.page != 'auto':
        fold += f' page={page_option(a.page)}'
    if getattr(a, 'no_page_masks', False):
        fold += ' page-masks=false'
    if getattr(a, 'page_memory_bits', None) is not None:
        fold += f' page-memory-bits={a.page_memory_bits}'
    if getattr(a, 'page_memories', None):
        if re.search(r'[\s{}]', a.page_memories):
            sys.exit('--page-memories: a regex without spaces or braces')
        fold += f' page-memories={a.page_memories}'
    if getattr(a, 'page_rows', None):
        if re.search(r'[\s{}]', a.page_rows):
            sys.exit('--page-rows: a regex without spaces or braces')
        fold += f' page-rows={a.page_rows}'
    if getattr(a, 'page_hbm_window', None):
        fold += f' page-hbm-window={a.page_hbm_window}'
    if getattr(a, 'page_hbm_column_bits', None):
        fold += f' page-hbm-column-bits={a.page_hbm_column_bits}'
    if getattr(a, 'page_engines', None):
        fold += f' page-engines={4096 if a.page_engines == "auto" else int(a.page_engines)}'
    if getattr(a, 'compact_links', False):
        fold += ' compact-links'
    if getattr(a, 'share_links', False):
        fold += ' share-links'
    fold += f" drop-dead-inputs={'true' if getattr(a, 'drop_dead_inputs', True) else 'false'}"
    if getattr(a, 'staged_links', False):
        fold += ' staged-links'
        if getattr(a, 'staged_link_memories', False):
            fold += ' staged-link-memories'
        fold += f" staged-link-direct={'true' if getattr(a, 'staged_link_direct', True) else 'false'}"
    if getattr(a, 'link_block_depth', 0):
        fold += f' link-block-depth={a.link_block_depth}'
    if getattr(a, 'link_ultra_depth', 0):
        fold += f' link-ultra-depth={a.link_ultra_depth}'
    if getattr(a, 'link_hbm_lead', 0):
        fold += f' link-hbm-lead={a.link_hbm_lead}'
    if getattr(a, 'hbm_round_trip', 0):
        fold += f' hbm-round-trip={a.hbm_round_trip}'
    if getattr(a, 'page_engines_pp', False):
        fold += ' page-engines-pp'
    if getattr(a, 'vmem_on_engines', False):
        fold += ' vmem-on-engines'
    if getattr(a, 'vmem_stagger', 0):
        fold += f' vmem-stagger={a.vmem_stagger}'
    if getattr(a, 'vport_engines', False):
        fold += ' vport-engines'
        if a.vport_fence_shift != 4:
            fold += f' vport-fence-shift={a.vport_fence_shift}'
        if a.vport_hz:
            fold += f' vport-hz={a.vport_hz}'
        if a.vport_share:
            fold += f' vport-share={a.vport_share}'
        if a.vport_copy:
            fold += ' vport-copy'
        if a.vport_write_beats:
            fold += ' vport-write-beats'
        if a.vmem_fold_on_engines:
            fold += ' vmem-fold-on-engines'
    if getattr(a, 'vmem_slr_groups', ''):
        fold += ' vmem-slr-groups=' + ','.join(f'{c}:{g}' for c, g in vmem_slr_map(a.vmem_slr_groups))
    if getattr(a, 'port_plan_out', None):
        fold += f' port-plan-out={os.path.abspath(a.port_plan_out)}'
    # C10 (FOLDSIM_PROFILE): where the simulator keeps the target's state, for foldsim_snapshot.py.
    if getattr(a, 'snapshot', False) or getattr(a, 'snapshot_port', False) or getattr(a, 'snapshot_restore', False):
        fold += f' snapshot-map={os.path.abspath(os.path.join(a.out, "snapshot_map.json"))}'
    if getattr(a, 'vmem_ready_reads', False):
        fold += ' vmem-ready-reads'
    if getattr(a, 'vmem_members_out', None):
        fold += f' vmem-members-out={os.path.abspath(a.vmem_members_out)}'
    if getattr(a, 'pp_beat_bits', 0):
        fold += f' pp-beat-bits={a.pp_beat_bits}'
    for opt in ('stream_masters', 'stream_master_bits', 'stream_move_bits', 'pp_chunk_min_columns', 'stream_stripe',
                'pp_chunk_columns'):
        if getattr(a, opt, 0):
            fold += f" {opt.replace('_', '-')}={getattr(a, opt)}"
    if getattr(a, 'link_hbm_beat_bits', 0):
        fold += f' link-hbm-beat-bits={a.link_hbm_beat_bits}'
    if getattr(a, 'pp_dirty_writeback', False):
        fold += ' pp-dirty-writeback'
    if getattr(a, 'pp_idle_skip', False):
        fold += ' pp-idle-skip'
    if getattr(a, 'link_pending_counts', False):
        fold += ' link-pending-counts'
    if getattr(a, 'link_engines', False):
        fold += ' link-engines'
    if getattr(a, 'vmem_fixed', False):
        fold += ' vmem-fixed'
    if getattr(a, 'vmem_min_frame', 0):
        fold += f' vmem-min-frame={a.vmem_min_frame}'
    if getattr(a, 'vmem_sir_engine', False):
        fold += ' vmem-sir-engine'
    if getattr(a, 'vmem_link_engine', False):
        fold += ' vmem-link-engine'
    if getattr(a, 'vmem_link_engines', 0):
        fold += f' vmem-link-engines={a.vmem_link_engines}'
    if getattr(a, 'link_engine_span', 0):
        fold += f' link-engine-span={a.link_engine_span}'
    if getattr(a, 'link_hbm_beat_rows', False):
        fold += ' link-hbm-beat-rows'
    if getattr(a, 'link_landing_block', 0):
        fold += f' link-landing-block={a.link_landing_block}'
    if getattr(a, 'link_hbm_row_bits', 0):
        fold += f' link-hbm-row-bits={a.link_hbm_row_bits}'
    if getattr(a, 'link_hbm_min_lead', 0):
        fold += f' link-hbm-min-lead={a.link_hbm_min_lead}'
    if getattr(a, 'link_hbm_shift', 0):
        fold += f' link-hbm-shift={a.link_hbm_shift}'
    if getattr(a, 'page_write_gate', False):
        fold += ' page-write-gate'
        if getattr(a, 'page_write_gate_pages', ''):
            fold += f' page-write-gate-pages={a.page_write_gate_pages}'
    if getattr(a, 'read_buffer_bits', 0):
        fold += f' read-buffer-bits={a.read_buffer_bits}'
    fold += f' fold-store-ram={getattr(a, "fold_store_ram", 32768)}'
    if getattr(a, 'fold_store_hbm', 0):
        fold += f' fold-store-hbm={a.fold_store_hbm}'
    if getattr(a, 'fold_store_stream', False):
        fold += ' fold-store-stream'
    if getattr(a, 'fold_stage_levels', 0):
        fold += f' fold-stage-levels={a.fold_stage_levels}'
    if getattr(a, 'fold_stage_levels_class', ''):
        fold += f' fold-stage-levels-class={a.fold_stage_levels_class}'
    if getattr(a, 'fold_store_style', 'auto') != 'auto':
        fold += f' fold-store-style={a.fold_store_style}'
    if getattr(a, 'link_hbm_fit_slots', False):
        fold += ' link-hbm-fit-slots'
    if getattr(a, 'fold_ports', ''):
        fold += f' fold-ports={a.fold_ports}'
        if a.fold_ports_reset != 'reset':
            fold += f' fold-ports-reset={a.fold_ports_reset}'
        if getattr(a, 'fold_ports_rows', False):
            fold += ' fold-ports-rows'
    if getattr(a, 'link_kinds', ''):
        fold += f' link-kinds={a.link_kinds}'
    if getattr(a, 'link_kind_cost', False):
        # The device's URAM288, RAMB36 and LUTs at the fill target (the region's,
        # at --state-scratch-fill), unless given.
        dev = getattr(a, 'link_kind_device', '')
        if not dev:
            dev = ','.join(str(x) for x in region_kind_capacity(check_region(a),
                                                                getattr(a, 'state_scratch_fill', 0.85)))
        fold += f' link-kind-cost link-kind-device={dev}'
        if getattr(a, 'link_kind_others', ''):
            fold += f' link-kind-others={a.link_kind_others}'
        # With SLR groups (a region): each group's budget, the region's g-th
        # SLR's at the fill target; and what the rest takes of each, if given.
        if getattr(a, 'slr_groups', False) and getattr(a, 'slr_region', ''):
            fold += ' link-kind-groups=' + ';'.join(
                ','.join(str(x) for x in caps) for caps in region_group_capacity(
                    a.slr_region, getattr(a, 'state_scratch_fill', 0.85)))
            if getattr(a, 'link_kind_group_others', ''):
                fold += f' link-kind-group-others={a.link_kind_group_others}'
    if getattr(a, 'slr_kept', None):
        fold += f' slr-kept={a.slr_kept}'
    if getattr(a, 'slr_link_rams', False):
        fold += ' slr-link-rams'
    if getattr(a, 'slr_group_vmem', False):
        fold += ' slr-group-vmem'
    if getattr(a, 'link_reader_ram_report', False):
        fold += ' link-reader-ram-report'
    if getattr(a, 'slr_groups', False) and (getattr(a, 'vmem_engines', '') in ('local', 'auto')
                                            or (getattr(a, 'vmem_group', None) or '').startswith('slr')):
        # (The flow pins each virtual memory's controller in its memory's group: its ports' nets are the group's.)
        fold += ' slr-vmem-ports-local'
    if getattr(a, 'slr_group_ports', False):
        fold += ' slr-group-ports'
    if getattr(a, 'slr_env_home', False):
        fold += ' slr-env-home'
    if getattr(a, 'slr_env_valid_reg', False):
        fold += ' slr-env-valid-reg'
    if getattr(a, 'slr_env_in_home', False):
        fold += ' slr-env-in-home'
    if getattr(a, 'slr_group_outputs', False):
        fold += ' slr-group-outputs'
    if getattr(a, 'ports_room_ahead', False):
        fold += ' ports-room-ahead'
    if getattr(a, 'slr_cross_select', False):
        fold += ' slr-cross-select'
    if getattr(a, 'slr_cross_select_no_deeper', False):
        fold += ' slr-cross-select-no-deeper'
    if getattr(a, 'slr_cross_cofactor', None):
        fold += f' slr-cross-cofactor={a.slr_cross_cofactor}'
    if getattr(a, 'slr_cross_cofactor_outputs', False):
        fold += ' slr-cross-cofactor-outputs'
    if getattr(a, 'slr_hop_registers', False):
        fold += ' slr-hop-registers'
    if getattr(a, 'slr_serial_receive', False):
        fold += ' slr-serial-receive'
    if getattr(a, 'slr_group_control', False):
        fold += ' slr-group-control'
    if getattr(a, 'slr_group_reset', False):
        fold += ' slr-group-reset'
    if getattr(a, 'slr_group_local', 0):
        fold += f' slr-group-local={a.slr_group_local}'
    if getattr(a, 'slr_group_own', 0):
        fold += f' slr-group-own={a.slr_group_own}'
    if getattr(a, 'slr_group_home', False):
        fold += ' slr-group-home'
    if getattr(a, 'slr_group_cut', False):
        fold += ' slr-group-cut'
    if getattr(a, 'slr_group_env', False):
        fold += ' slr-group-env'
    if getattr(a, 'physical_domains', False):
        fold += ' physical-domains'
    if getattr(a, 'slr_adjacent', False):
        fold += ' slr-adjacent'
    if getattr(a, 'registered_links', ''):
        fold += f' registered-links={a.registered_links}'
    if getattr(a, 'split_latency', ''):
        fold += f' split-latency={a.split_latency}'
    if getattr(a, 'split_latency_file', ''):
        fold += f' split-latency-file={os.path.abspath(a.split_latency_file)}'
    if getattr(a, 'stage_levels', 0):
        fold += f' stage-levels={a.stage_levels}'
    if getattr(a, 'stage_levels_class', ''):
        fold += f' stage-levels-class={a.stage_levels_class}'
    if getattr(a, 'stage_srl_style', ''):
        fold += f' stage-srl-style={a.stage_srl_style}'
    if getattr(a, 'stage_levels_mapped', ''):
        fold += f' stage-levels-mapped={a.stage_levels_mapped}'
    if getattr(a, 'multicycle', ''):
        fold += f' multicycle={a.multicycle}'
    if getattr(a, 'pass_split', ''):
        fold += f' pass-split={a.pass_split}'
    if getattr(a, 'state_in_ram', ''):
        fold += f' state-in-ram={a.state_in_ram}'
        if getattr(a, 'state_in_ram_read_bits', 0):
            fold += f' state-in-ram-read-bits={a.state_in_ram_read_bits}'
        if getattr(a, 'state_in_ram_h', 0):
            fold += f' state-in-ram-h={a.state_in_ram_h}'
        if getattr(a, 'state_in_ram_zero_links', False):
            fold += ' state-in-ram-zero-links'
        if getattr(a, 'state_in_ram_pp', False):
            fold += ' state-in-ram-pp'
        if getattr(a, 'state_in_ram_pp_replicas', 0):
            fold += f' state-in-ram-pp-replicas={a.state_in_ram_pp_replicas}'
        if getattr(a, 'state_in_ram_pp_no_pack', False):
            fold += ' state-in-ram-pp-pack=false'
        if getattr(a, 'state_in_ram_pp_fanout', 0):
            fold += f' state-in-ram-pp-fanout={a.state_in_ram_pp_fanout}'
    scratch = getattr(a, 'state_scratch_bits', 'auto')
    if scratch == 'auto':
        # The device's on-chip RAM at the placer's fill: the fold pass takes
        # the other memories it places off it (state-scratch-device-bits).
        uram, bram = (region_ram_bits(check_region(a), getattr(a, 'state_scratch_fill', 0.85))
                      if getattr(a, 'static', False) else (0, 0))
        if getattr(a, 'state_scratch_device', ''):
            uram, bram = (int(x) for x in a.state_scratch_device.split(','))
        if uram or bram:
            fold += f' state-scratch-device-bits={uram} state-scratch-device-block-bits={bram}'
    elif scratch is not None:
        fold += f' state-scratch-bits={int(scratch)}'
    if getattr(a, 'state_stream_window', 0):
        fold += f' state-stream-window={a.state_stream_window}'
    if getattr(a, 'state_scratch_reserve', ''):
        block, _, ultra = str(a.state_scratch_reserve).partition(',')
        fold += f' state-scratch-reserve={int(block)}'
        if ultra:
            fold += f' state-scratch-reserve-ultra={int(ultra)}'
    if getattr(a, 'state_scratch_whole', False):
        fold += ' state-scratch-partial=false'
    if getattr(a, 'state_scratch_fixed', False):
        fold += ' state-scratch-fixed'
    if getattr(a, 'state_scratch_fixed_pages', False):
        fold += ' state-scratch-fixed-pp=false'
    elif getattr(a, 'state_scratch_fixed', False) and getattr(a, 'state_in_ram_pp', False) \
            and not getattr(a, 'state_in_ram', ''):
        fold += ' state-in-ram-pp'
    if getattr(a, 'csf_single_bank', False):
        fold += ' csf-single-bank'
    if getattr(a, 'csf_mailbox_hbm_chains', False):
        fold += ' csf-mailbox-hbm-chains'
    if getattr(a, 'csf_mailbox_hbm_split', False):
        fold += ' csf-mailbox-hbm-split'
    if getattr(a, 'csf_mailbox_hbm_share', False):
        fold += ' csf-mailbox-hbm-share'
    if getattr(a, 'link_rings', 0):
        fold += f' link-rings={a.link_rings}'
    if getattr(a, 'link_uniform_rows', False):
        fold += ' link-uniform-rows'
    if getattr(a, 'csf_mailbox_builder', False):
        fold += ' csf-mailbox-builder'
    if getattr(a, 'csf_mailbox_hbm', False):
        fold += ' csf-mailbox-hbm'
    if getattr(a, 'csf_mailbox_hbm_row_bits', 0):
        fold += f' csf-mailbox-hbm-row-bits={a.csf_mailbox_hbm_row_bits}'
    if getattr(a, 'csf_mailbox_hbm_lead', 0):
        fold += f' csf-mailbox-hbm-lead={a.csf_mailbox_hbm_lead}'
    if getattr(a, 'csf_mailbox_hbm_budget', 0):
        fold += f' csf-mailbox-hbm-budget={a.csf_mailbox_hbm_budget}'
    if getattr(a, 'csf_mailboxes', False):
        fold += ' csf-mailboxes'
        if getattr(a, 'csf_mailbox_latency', 1) != 1:
            fold += f' csf-mailbox-latency={a.csf_mailbox_latency}'
    return fold


def page_option(spec):
    """fold-static's `page` of --page: a count pages every model's copies,
    else <model>:<p>,... as given."""
    if spec == 'auto':
        return spec
    if re.fullmatch(r'\d+', spec):
        return f'*:{spec}'
    if not re.fullmatch(r'[\w$*]+:\d+(,[\w$*]+:\d+)*', spec):
        sys.exit(f"--page: '{spec}' is not <p> or <model>:<p>,...")
    return spec


# An AXI4 port's inputs the endpoint offers for either fire of R in the
# cycle before (the kernel's memory endpoint with FOLDSIM_MEM_SPEC), and at
# depth 2, by the fires of the two cycles before, also AW's and W's ready.
AXI_SPEC_INPUTS = ('rvalid', 'rdata', 'rid', 'rresp', 'rlast', 'arready')
AXI_SPEC2_INPUTS = AXI_SPEC_INPUTS + ('awready', 'wready')


def axi_spec_groups(top, design_text, depth):
    """The fold-static spec groups of every AXI4 port of the top: each port's
    R ready selects its offered values, R valid first."""
    m = re.search(r'hw\.module @' + re.escape(top) + r'\((.*?)\)\s*(attributes|\{)', design_text, re.S)
    if not m:
        sys.exit(f'--axi-spec: no module {top}')
    ports = re.findall(r'\b(in|out)\s+%?"?([A-Za-z0-9_$]+)"?\s*:', m.group(1))
    ins = {n for d, n in ports if d == 'in'}
    outs = {n for d, n in ports if d == 'out'}
    groups = []
    for o in sorted(outs):
        if not o.endswith('rready'):
            continue
        prefix = o[:-len('rready')]
        members = [prefix + n for n in (AXI_SPEC2_INPUTS if depth == 2 else AXI_SPEC_INPUTS)]
        if all(n in ins for n in members):
            groups.append(o + '=' + ':'.join(members))
    if not groups:
        sys.exit('--axi-spec: no AXI4 port on the top')
    return ','.join(groups)


# The V80 builds that calibrate --copies auto by default (foldsim_degree.py
# calibrate): area, placement capacity and the period fit. Area factors fitted
# on another estimator than the one in use (foldsim_degree.ESTIMATOR: the IR cost model by default,
# Beacon's area with --degree-estimator beacon-area) are not used.
DEGREE_CALIBRATION = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                  'foldsim_v80.json')


def memory_registers(a, flat, out):
    """The foldsim-memories-to-registers pass of --memory-registers, or None
    when no memory is kept as registers: `auto` (the default with --storage
    auto), the memories cheaper as registers for every copy of their module's
    instances (foldsim_storage.memory_as_registers); `off` (the default
    otherwise), none; else a regex, the memories that can be registers whose
    name or <module>:<name> it finds. The choice goes to
    <out>/memory_registers.txt."""
    mode = a.memory_registers or ('auto' if a.storage == 'auto' else 'off')
    if mode == 'off':
        return None
    rx = None if mode == 'auto' else re.compile(mode)
    mems, instances = foldsim_storage.memory_ports(flat, a.top)
    chosen, lines = [], []
    for m in mems:
        key = f"{m['module']}:{m['name']}"
        shape = (f"{m['depth']}x{m['width']} reads {m['reads']} ({m['const_reads']} constant) "
                 f"writes {m['wports']}, {instances[m['module']]} instances")
        why = foldsim_storage.register_ineligible(m)
        if why:
            if rx is not None and (rx.search(m['name']) or rx.search(key)):
                lines.append(f'  memory {key}: {shape}; cannot be registers: {why}')
                print(f'foldsim: --memory-registers {mode}: {key} cannot be registers: {why}',
                      file=sys.stderr)
            continue
        if rx is None:
            # (Static, no copies asked for: each module's instances in one
            # copy, the only shape to price.)
            take, rows = foldsim_storage.memory_as_registers(
                m, instances[m['module']], one_copy=bool(a.static) and not a.copies)
            price = '; LUT sites as memory / registers: ' + ', '.join(
                f'{t} instances {mem:.0f} / {reg:.0f}' for t, mem, reg in rows)
        else:
            take, price = bool(rx.search(m['name']) or rx.search(key)), ''
        if take:
            chosen.append(key)
            lines.append(f'  registers {key}: {shape}{price}')
    if not chosen:
        print(f'foldsim: --memory-registers {mode}: no memory kept as registers', file=sys.stderr)
        return None
    with open(out('memory_registers.txt'), 'w') as f:
        f.write(f'--memory-registers {mode}: {len(chosen)} of {len(mems)} memories kept as '
                'registers (foldsim-memories-to-registers)\n' + '\n'.join(lines) + '\n')
    print(f'foldsim: --memory-registers {mode}: {len(chosen)} of {len(mems)} memories kept as '
          f'registers; see {out("memory_registers.txt")}', file=sys.stderr)
    return f'foldsim-memories-to-registers{{memories={",".join(chosen)}}}'


def choose_copies(a, foldsim_opt, flat, passes, out):
    """The fold degree of each class: every choice (or, past
    --degree-max-points, a search) scheduled, priced and the fastest within
    the LUT budget kept (foldsim_degree.py)."""
    import foldsim_degree
    models = out('models.mlir')
    make_models(a, foldsim_opt, flat, passes + OPTIMIZE, models)
    fold = f'module={a.top} sim=foldsim_sim'
    if a.nest:
        fold += ' nest'
    fold += frame_options(a)
    work = out('degree')
    os.makedirs(work, exist_ok=True)
    base = os.path.join(work, 'schedule_base.txt')
    # The schedules compared go to <out>/degree, not to the log.
    r = subprocess.run([foldsim_opt, models, NO_OP_DUMP, f'--pass-pipeline=builtin.module('
                        f'foldsim-fold-static{{{fold} report={base} schedule-only}})',
                        '-o', os.devnull], capture_output=True, text=True)
    if r.returncode:
        sys.exit(r.stderr)
    path = a.degree_calibration or DEGREE_CALIBRATION
    cal = json.load(open(path)) if path != 'none' and os.path.exists(path) else None
    result = foldsim_degree.evaluate(models, open(base).read(), fold, foldsim_opt, work, cal,
                                     a.jobs, a.lut_budget, max_points=a.degree_max_points,
                                     store='auto' if a.storage == 'auto' else 'fixed',
                                     route=a.routability, slr_groups=a.slr_groups,
                                     vmem=(a.vmem_cache_rows, a.vmem_cache_budget)
                                     if a.vmem_cache_rows is not None else None)
    with open(out('degree.txt'), 'w') as f:
        f.write(foldsim_degree.table(result) + '\n')
    with open(out('degree.json'), 'w') as f:
        json.dump(result, f, indent=1, default=str)
    if not result['pick']:
        routes = ' and routes' if a.routability else ''
        sys.exit(f'--copies auto: no choice that places{routes} within {a.lut_budget or "any"} '
                 f'LUTs; see {out("degree.txt")}')
    pick = result['pick']
    calibration = os.path.basename(path) if cal else 'uncalibrated'
    if cal and not result.get('area_calibrated', True):
        calibration += ': LUTs at the estimator scale'
    timing = (f", {pick['mhz']} MHz, {pick['ns']} ns per cycle" if 'ns' in pick else '')
    rules = pick.get('storage', '')
    print(f"foldsim: copies {pick['copies']}: II {pick['ii']}, about {pick['luts']} LUTs"
          f"{timing} ({calibration})"
          + (f"; storage: {len(rules.split(','))} rules" if rules else ''), file=sys.stderr)
    return ('' if pick['copies'] == '-' else pick['copies']), rules


def choose_pages(a, foldsim_opt, flat, passes, out, fold):
    """--page auto: the paging that fits the V80 region at the shortest
    frame (foldsim_degree.choose_pages), priced on a schedule of the fold
    without paging; the `page` option, '' for none."""
    import foldsim_degree
    models = out('models.mlir')
    if not os.path.exists(models):
        make_models(a, foldsim_opt, flat, passes + OPTIMIZE, models)
    base = out('schedule_page_base.txt')
    plain = fold.replace(f' report={out("schedule.txt")}', '')
    r = subprocess.run([foldsim_opt, models, NO_OP_DUMP, f'--pass-pipeline=builtin.module('
                        f'foldsim-fold-static{{{plain} report={base} schedule-only}})',
                        '-o', os.devnull], capture_output=True, text=True)
    if r.returncode:
        sys.exit(r.stderr)
    text = open(base).read()
    ii, classes, _ = foldsim_degree.parse_schedule(text)
    path = a.degree_calibration or DEGREE_CALIBRATION
    cal = json.load(open(path)) if path != 'none' and os.path.exists(path) else None
    names = sorted({re.sub(r'_copy\d+$', '', c) for c in classes})
    est = foldsim_degree.class_estimates(models, names)
    m = re.search(r'virtual-memories=(\S+)', fold)
    # (`auto` names no memory: the fold picks by size.)
    est = foldsim_degree.split_virtual(est, m.group(1) if m and m.group(1) != 'auto' else '')
    entries = a.register_state_entries if a.register_state_entries is not None else 2
    spec, frame, res = foldsim_degree.choose_pages(
        cal, est, classes, foldsim_degree.parse_classes(text), ii,
        store='auto' if a.storage == 'auto' else 'fixed', route=a.routability, entries=entries)
    if spec is None:
        sys.exit(f'--page auto: no paging fits the V80 region (unpaged II {ii}); '
                 f'see {base}')
    off = res.get('offchip', [])
    print(f"foldsim: page {spec or 'none'}: II at least {frame} (unpaged {ii}), about "
          f"{res['luts']} LUTs, {res['bram']} RAMB36"
          + (f", {res['uram']} URAM" if 'uram' in res else '')
          + (f", {res['page_ports']} page ports" if 'page_ports' in res else '')
          + (f"; off chip: {', '.join(off)}, {res['hbm_bytes']} bytes a frame" if off else ''),
          file=sys.stderr)
    return spec, [f'{m}:pages=hbm' for m in off]


# The state-home policy's calibration to synthesized LUTs by default
# (foldsim_degree.STATE_CAL: fitted on the 8-SM y8b image's post-synthesis
# hierarchy, foldsim_degree.py state-fit).
STATE_CALIBRATION = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'calibrations',
                                 'state-v80-s26b-20261115.json')


# The SLR check's by-part scales of the region json (netlist_scales.copy, placed_per_synthesized.lut), set by state_policy.
REGION_SCALES = {}


def state_measured(path, cal):
    """Per class (model) logic and LUTRAM factors of a generation of the same
    recipe (--state-measured <its out dir>): its copies as counted in its
    foldsim_sim.mlir (foldsim_degree.count_copies, times the calibration's
    count_to_synth) against what its --state auto priced them at (its
    state.json, with the factors it used)."""
    import foldsim_degree
    prev = json.load(open(os.path.join(path, 'state.json')))
    counted = foldsim_degree.count_copies(os.path.join(path, 'foldsim_sim.mlir'))
    k = (cal or {}).get('count_to_synth', 1.0)
    kl = kr = k
    # With the SLR check's by-part scales (its region's netlist_scales and placed per synthesized),
    # the copies as the check counts them, so that the closed loop agrees with the check that judges the image.
    region = REGION_SCALES.get('copy')
    if region:
        kl, kr = region['logic'] * REGION_SCALES.get('placed', 1.0), region['lutram'] * REGION_SCALES.get('placed', 1.0)
    sums = {}
    for key, v in prev['copies'].items():
        c = key.rpartition('#')[0]
        if c not in counted:
            continue
        model = re.sub(r'_copy\d+$', '', c)
        x = sums.setdefault(model, [0.0, 0.0, 0.0, 0.0])
        x[0] += (counted[c]['lut'] - counted[c]['lutram']) * kl
        x[1] += counted[c]['lutram'] * kr
        x[2] += v['logic'] + v['store_lut']
        x[3] += v['store_lutram']
    out = {}
    for model, (ml, mr, pl, pr) in sums.items():
        fl, fr = prev['factors'].get(model, (1.0, 1.0))
        out[model] = dict(logic=round(fl * ml / pl, 3) if pl > 0 else fl,
                          lutram=round(fr * mr / pr, 3) if pr > 0 and mr > 0 else fr)
    return out


def state_policy(a, out):
    """The state-home policy of --state auto (foldsim_degree.state_policy):
    the calibration to synthesized LUTs, each copy's budget within the
    smallest SLR it may sit in, on chip before HBM; the --storage rules given
    kept as they are (GIVEN); a generation's measure (--state-measured).
    Returns a line for the log."""
    import foldsim_degree
    calp = '' if a.state_calibration == 'none' else (a.state_calibration or STATE_CALIBRATION)
    budget = None if a.state_copy_budget in ('', '0', 'off', 'none') else a.state_copy_budget
    region = a.slr_region if a.slr_region not in ('',) else 'v80'
    rf = None if a.state_region_budget in ('', '0', 'off', 'none') else float(a.state_region_budget)
    ram = None if a.state_ram_budget in ('', '0', 'off', 'none') else float(a.state_ram_budget)
    cap = foldsim_degree.state_policy(calp, budget, region, rf, ram)
    if a.state_home == 'onchip':
        foldsim_degree.storage.ONCHIP_ONLY = True
    foldsim_degree.storage.POLISH_TIE = a.state_tie
    if a.state_home == 'hybrid':
        foldsim_degree.HYBRID_ROW_BITS = a.hybrid_row_bits
    # The HBM the card measured: --hbm-calibration, else the one the region
    # names (its `hbm_calibration`, a file of calibrations/: the asl9 shell's
    # region names its card run). Only a region without a measurement keeps
    # the policy's assumed 640 B a host cycle and 64-cycle round trip -- about
    # 3x the measured every-SLR-busy rate (11-15: the planner
    # priced HBM traffic at 128 GB/s against 42.9 measured), and says so.
    hcal = a.hbm_calibration
    if not hcal and region not in ('', 'v80') and os.path.isfile(region):
        named = json.load(open(region)).get('hbm_calibration')
        if named:
            hcal = named if os.path.isabs(named) else os.path.join(os.path.dirname(os.path.abspath(__file__)), 'calibrations', named)
    if not hcal and a.state_home == 'hybrid':
        print('foldsim: state auto: no measured HBM (--hbm-calibration, or a region that names one): the policy '
              f'assumes {foldsim_degree.storage.HBM_BYTES_PER_CYCLE} B a host cycle', file=sys.stderr)
    if hcal:
        # The HBM the card measured (calibrations/hbm-*.json): the policy's
        # rate (every SLR's ports at once, `busy`, or `alone`) in bytes a host
        # cycle, and its round trip (the loaded latency when busy) in cycles.
        hc = json.load(open(hcal))
        clk = hc.get('clock_hz', 200e6)
        mode = a.hbm_mode
        rate = sum(x[mode]['read_gbs'] for x in hc['slrs'].values()) * 1e9 / clk
        lat = max(x['loaded_latency_ns' if mode == 'busy' else 'latency_ns'] for x in hc['slrs'].values())
        foldsim_degree.storage.HBM_BYTES_PER_CYCLE = round(rate, 1)
        foldsim_degree.storage.HBM_ROUND_TRIP = math.ceil(lat * 1e-9 * clk)
    if a.state_measured:
        try:
            rj = json.load(open(a.slr_region if a.slr_region not in ('', 'v80') else
                                os.path.join(os.path.dirname(os.path.abspath(__file__)), 'foldsim_v80_slr.json')))
            if rj.get('netlist_scales', {}).get('copy'):
                REGION_SCALES.update(copy=rj['netlist_scales']['copy'],
                                     placed=rj.get('placed_per_synthesized', {}).get('lut', 1.0))
        except (OSError, ValueError):
            pass
        if not foldsim_degree.STATE_CAL:
            sys.exit('--state-measured needs a --state-calibration')
        foldsim_degree.STATE_CAL['classes'] = state_measured(a.state_measured, foldsim_degree.STATE_CAL)
        # The simulator level as that generation's SLR check counted it (its sll.json: the level and the kernel beside
        # it, less the kernel): the level's own logic (the groups' replicated control, the environment's stages,
        # the folded bundles' tokens) the class estimates cannot see.
        sj = os.path.join(a.state_measured, 'sll', 'sll.json')
        if os.path.exists(sj):
            j = json.load(open(sj))
            lv = (j.get('top') or {}).get('lut', 0.0) - (j.get('top_kernel') or {}).get('lut', 0.0)
            if lv > 0:
                foldsim_degree.STATE_CAL['level_measured'] = lv
    if a.storage and a.storage != 'auto':
        foldsim_degree.GIVEN = foldsim_degree.given_rules(a.storage)
    return ('calibration ' + (os.path.basename(calp) if calp else 'none')
            + (f", copy budget {cap['lut']:.0f} LUTs (x{cap['frac']:g} of {cap['name']})" if cap else '')
            + (f", region {cap['region_lut']:.0f} LUTs (x{cap['region_frac']:g})" if cap and cap.get('region_lut') else '')
            + (f", region RAM x{cap['region_ram']:g}" if cap and cap.get('region_ram') else '')
            + (f", measured {a.state_measured}" if a.state_measured else '')
            + (f" (level {foldsim_degree.STATE_CAL['level_measured']:.0f} LUTs)" if foldsim_degree.STATE_CAL and foldsim_degree.STATE_CAL.get('level_measured') else '')
            + (', state on chip only' if a.state_home == 'onchip' else ''))


def state_budget_check(a, sim, out):
    """After the fold, each copy as counted in the netlist (synthesized:
    count_to_synth) against the policy's budget: the copies past it, and the
    measure to choose again with (--state-measured)."""
    import foldsim_degree
    cap, cal = foldsim_degree.COPY_CAP, foldsim_degree.STATE_CAL or {}
    if not cap:
        return
    k = cal.get('count_to_synth', 1.0)
    counted = foldsim_degree.count_copies(sim)
    rows = sorted(((c, v['lut'] * k, v['lutram'] * k) for c, v in counted.items()), key=lambda r: -r[1])
    over = [r for r in rows if r[1] > cap['lut'] or r[2] > cap['lutram']]
    with open(out('state_budget.txt'), 'w') as f:
        f.write(f"copy budget {cap['lut']:.0f} LUTs, {cap['lutram']:.0f} LUTRAM (x{cap['frac']:g} of "
                f"{cap['name']}); counted x {k}\n")
        for c, lut, lr in rows:
            f.write(f"{c:48s} {lut:10.0f} {lr:10.0f} {100 * lut / cap['lut']:6.1f} %"
                    + ('  OVER' if (c, lut, lr) in over else '') + '\n')
    largest = rows[0] if rows else ('none', 0, 0)
    print(f"foldsim: state budget: largest copy {largest[0]} {largest[1]:.0f} LUTs "
          f"({100 * largest[1] / cap['lut']:.0f} % of the budget, counted x {k})"
          + (f"; {len(over)} past it ({', '.join(r[0] for r in over)}): choose again with "
             f"--state-measured {os.path.dirname(sim)}" if over else '')
          + f"; see {out('state_budget.txt')}", file=sys.stderr)


def env_output_slots(text):
    """A schedule report's environment outputs and their slots in the frame
    (`output <name> @<slot>`; one registered into the next frame, `(next)`,
    excluded): what the environment's loop (the kernel's memory endpoint,
    the control) waits for every frame."""
    return {m[0]: int(m[1]) for m in re.findall(r'^  output (\S+) @(\d+)$', text, re.M)}


def link_pages_hold(a, foldsim_opt, out, fold, rules, named):
    """The policy's paged link kinds (`<kind>:<p>`, pairs the recipe does not
    name) where the built schedule holds them: a page spaces both models'
    passes p apart, which may stretch the frame or move the passes after them
    (the environment's outputs among them) later in it. Its frame cost is
    the schedule's, not spacing x passes (link_ii): the fold is scheduled with
    the kinds as chosen and with those pages unpaged; where the pages make
    the II longer or any environment output later, they are unpaged, each
    reported. Returns the rules."""
    paged = [r for r in rules if len(r.split(':')) == 4 and ':'.join(r.split(':')[:2]) not in named]
    if not paged:
        return rules
    plain = [r.rpartition(':')[0] if r in paged else r for r in rules]
    models = out('models.mlir')
    base = re.sub(r' report=\S+', '', fold).replace(' schedule-only', '')
    base = re.sub(r' link-kinds=\S+', '', base)
    got = {}
    for tag, rs in (('paged', rules), ('unpaged', plain)):
        rep = out(f'schedule_link_pages_{tag}.txt')
        r = subprocess.run([foldsim_opt, models, NO_OP_DUMP, f'--pass-pipeline=builtin.module('
                            f'foldsim-fold-static{{{base} link-kinds={",".join(rs)} report={rep} schedule-only}})',
                            '-o', os.devnull], capture_output=True, text=True)
        if r.returncode:
            sys.exit(r.stderr)
        text = open(rep).read()
        got[tag] = (int(re.search(r'II = (\d+)', text).group(1)), env_output_slots(text))
    (iip, op), (iiu, ou) = got['paged'], got['unpaged']
    later = sorted(((op[o] - ou[o], o, ou[o], op[o]) for o in op if o in ou and op[o] > ou[o]), reverse=True)
    if iip <= iiu and not later:
        print(f"foldsim: state auto: {len(paged)} paged link kinds hold in the schedule (II {iip}, no "
              f"environment output later)", file=sys.stderr)
        return rules
    why = (f'II {iiu} -> {iip}' if iip > iiu else '') + ('; ' if iip > iiu and later else '') + \
        (f'{len(later)} environment outputs later, the most {later[0][1]} @{later[0][2]} -> @{later[0][3]}'
         if later else '')
    print(f"foldsim: state auto: {len(paged)} paged link kinds unpaged ({why}: the schedule does not hold "
          f"their pages): {','.join(paged)}", file=sys.stderr)
    return plain


def choose_state(a, foldsim_opt, flat, passes, out, fold):
    """--state auto: where each class's state lives (foldsim_degree.choose_state:
    on chip, paged on chip, or in HBM, priced against the V80 region, its
    routing and H), on a schedule of the fold as given. Returns the fold
    with the choice: its `page`, `page-rows`, the virtual memories it moved
    and the storage rules (pages=hbm among them); the choice is written to
    <out>/state.txt."""
    import foldsim_degree
    policy = state_policy(a, out)
    models = out('models.mlir')
    if not os.path.exists(models):
        make_models(a, foldsim_opt, flat, passes + OPTIMIZE, models)
    base = out('schedule_state_base.txt')
    plain = re.sub(r' report=\S+', '', fold).replace(' schedule-only', '')
    r = subprocess.run([foldsim_opt, models, NO_OP_DUMP, f'--pass-pipeline=builtin.module('
                        f'foldsim-fold-static{{{plain} report={base} schedule-only}})',
                        '-o', os.devnull], capture_output=True, text=True)
    if r.returncode:
        sys.exit(r.stderr)
    text = open(base).read()
    ii, classes, _ = foldsim_degree.parse_schedule(text)
    if foldsim_degree.STATE_CAL is not None:
        # The kernel's memory endpoints: one a m_axi_mem port, or one folded
        # (--fold-ports) priced as the calibration's folded share.
        foldsim_degree.STATE_CAL['ports'] = (foldsim_degree.STATE_CAL.get('kernel_port_folded', 1.0)
                                             if getattr(a, 'fold_ports', '') else
                                             foldsim_degree.kernel_mem_ports(text))
        # A folded endpoint's ways (the memory ports it folds): the calibration's per-way kernel term.
        foldsim_degree.STATE_CAL['fold_ways'] = (foldsim_degree.kernel_mem_ports(text)
                                                 if getattr(a, 'fold_ports', '') else None)
    path = a.degree_calibration or DEGREE_CALIBRATION
    cal = json.load(open(path)) if path != 'none' and os.path.exists(path) else None
    names = sorted({re.sub(r'_copy\d+$', '', c) for c in classes})
    m = re.search(r' virtual-memories=(\S+)', fold)
    pattern = m.group(1) if m and m.group(1) != 'auto' else ''   # (`auto` names no memory: the fold picks by size)
    est = foldsim_degree.split_virtual(foldsim_degree.class_estimates(models, names), pattern)
    entries = a.register_state_entries if a.register_state_entries is not None else 2
    weights = json.load(open(a.vmem_weights)) if a.vmem_weights else None
    vmem = (a.vmem_cache_rows, a.vmem_cache_budget) if a.vmem_cache_rows is not None else None
    links = foldsim_degree.parse_links(text)
    # Paged link kinds (`<kind>:<p>`) only where foldsim-fold-static builds a
    # paged link: with SLR groups or --short-lead it pages none (linkPaged),
    # so a page would price RAM it never saves and space the models' passes
    # (11-17: the 4-SM l2fs_1 -> l2req block:8 +8 host cycles a
    # frame, e8h's recipe's pages +52).
    link_pages = not (getattr(a, 'slr_groups', False) or getattr(a, 'short_lead', False))
    if not link_pages:
        print(f"foldsim: state auto: no paged link kinds ({'--slr-groups' if getattr(a, 'slr_groups', False) else '--short-lead'}"
              f" builds no paged link)", file=sys.stderr)
    res = foldsim_degree.choose_state(cal, est, classes, foldsim_degree.parse_classes(text), ii,
                                      route=a.routability, entries=entries, vmem=vmem,
                                      pattern=pattern, weights=weights,
                                      row_bytes_min=a.vmem_row_bytes_min, link_pages=link_pages)
    if res is None:
        last = foldsim_degree.LAST_REFUSAL
        over = sorted({p.partition('@')[2] for p in last.get('over', []) if '#' in p})
        if 'lut@region' in last.get('over', []):
            over.append('the region')
        if over:
            # The copies whose own logic leaves no room in their budget, with
            # every store moved.
            # (each with the resources past its cap: lut, uram, bram...)
            res_of = {}
            for p in last.get('over', []):
                if '#' in p:
                    res_of.setdefault(p.partition('@')[2], []).append(p.partition('@')[0])
            over = [f"{c} ({'/'.join(res_of.get(c, []))} past its cap; {last['copies'].get(c, {}).get('total', 0):.0f} LUTs, "
                    f"{last['copies'].get(c, {}).get('uram', 0)} URAM, {last['copies'].get(c, {}).get('bram', 0)} RAMB36 "
                    f"at the schedule's frame)" if c in last['copies'] else c for c in over]
        sys.exit(f'--state auto: nothing fits the V80 region (II {ii})'
                 + (f" with the links' {links['lutram']:.0f} LUTRAM LUTs, {links['bram']} RAMB36, "
                    f"{links['uram']} URAM288" if links else '') + f' ({policy})'
                 + (f"; past their copy budget: {', '.join(over)}" if over else '') + f'; see {base}')
    cap = foldsim_degree.COPY_CAP
    over = (res['res'].get('copy_cap') or {}).get('over', [])
    with open(out('state.txt'), 'w') as f:
        f.write(f'II {ii} (schedule); policy: {policy}\n' + foldsim_degree.state_table(res, classes, est) + '\n')
        if cap:
            f.write(f"copies (synthesized LUTs, the budget {cap['lut']:.0f}):\n")
            for key, v in sorted(res['res']['copies'].items(), key=lambda kv: -kv[1]['total']):
                f.write(f"  {key:48s} {v['total']:9.0f} ({v['logic']:.0f} logic, {v['store_lut']:.0f} store LUTs, "
                        f"{v['store_lutram']:.0f} LUTRAM, {v['bram']} RAMB36, {v['uram']} URAM) "
                        f"{100 * v['total'] / cap['lut']:5.1f} %\n")
            if over:
                f.write('past their caps: ' + ', '.join(over) + '\n')
    # The outcome per copy and the factors it was priced with (for --state-measured).
    json.dump(dict(copies=res['res']['copies'], copy_cap=cap,
                   factors={re.sub(r'_copy\d+$', '', c): foldsim_degree.state_factors(c) for c in classes}),
              open(out('state.json'), 'w'), indent=1)
    if over:
        sys.exit(f'--state auto: copies past the per-copy budget ({policy}): {", ".join(over)}; '
                 f'see {out("state.txt")}')
    # The virtual memories' host caches at the budget the choice was priced
    # with (it halves the caches where they would make the choice miss).
    used = res['res'].get('vmem_cache_budget')
    if used is not None and vmem and used != a.vmem_cache_budget:
        print(f'foldsim: state auto: the virtual memories\' host caches within {used} RAMB36 '
              f'(of --vmem-cache-budget {a.vmem_cache_budget}): more would miss the region or the router',
              file=sys.stderr)
        a.vmem_cache_budget = used
    h = res['h']
    print(f"foldsim: state auto: frame {res['frame']} (II {ii}), H at most {h['h']}; page "
          f"{len(res['page'].split(',')) if res['page'] else 0} models, {len(res['rows_new'])} "
          f"larger memories as rows, {len(res['moved'])} memories and "
          f"{len(res['pages_offchip'])} models' pages to HBM ({h['hbm_bytes']} bytes a frame); "
          f"{res['res']['luts']} LUTs, {res['res']['bram']} RAMB36, "
          f"{round(res['res'].get('uram', 0))} URAM288; see {out('state.txt')}", file=sys.stderr)
    # The recipe is authoritative (11-17): the policy fills only what the recipe leaves
    # open (page, page-rows, link-kinds, virtual-memories, storage), and every change it makes is reported.
    changes = []
    if res['page']:
        m = re.search(r' page=(\S+)', fold)
        given = m.group(1) if m else ''
        if given and given != 'auto':
            # The recipe's page rules keep their models; '*:<p>' names every model.
            named = {r.rpartition(':')[0] for r in given.split(',')}
            add = [r for r in res['page'].split(',') if '*' not in named and r.rpartition(':')[0] not in named]
            dropped = [r for r in res['page'].split(',') if r not in add and r not in given.split(',')]
            if dropped:
                changes.append(f"page: kept the recipe's {given} (policy: {','.join(dropped)})")
            if add:
                fold = fold.replace(m.group(0), f" page={given},{','.join(add)}")
                changes.append(f"page: + {','.join(add)}")
        else:
            fold = re.sub(r' page=\S+', '', fold) + f" page={res['page']}"
            changes.append(f"page: {res['page']}")
    if res['rows']:
        m = re.search(r' page-rows=(\S+)', fold)
        if m:
            # Rows of either pattern: the recipe's stay rows.
            if res['rows'] != m.group(1):
                fold = fold.replace(m.group(0), f" page-rows={foldsim_degree.join_patterns(m.group(1), res['rows'])}")
                changes.append(f"page-rows: the recipe's {m.group(1)} + {res['rows']}")
        else:
            fold += f" page-rows={res['rows']}"
            changes.append(f"page-rows: {res['rows']}")
    if res.get('link_kinds'):
        # The policy's kinds for the pairs the recipe left open; a pair the
        # recipe names (--link-kinds P:R:KIND) keeps the recipe's kind: the
        # policy does not price a kind's latency in the frame (a block-RAM link
        # read in a chain costs host cycles every frame), the recipe's author
        # may have.
        user = {':'.join(r.split(':')[:2]): r for r in (a.link_kinds or '').split(',') if r.count(':') >= 2}
        rules, kept = [], []
        for r in res['link_kinds'].split(','):
            pr = ':'.join(r.split(':')[:2])
            if pr in user:
                if user[pr] != r:
                    kept.append(f'{user[pr]} (policy: {r})')
                rules.append(user.pop(pr))
            else:
                rules.append(r)
        rules += user.values()
        if kept:
            print(f"foldsim: state auto: --link-kinds kept for {len(kept)} pairs the recipe names: "
                  f"{', '.join(kept)}", file=sys.stderr)
        named = {':'.join(r.split(':')[:2]) for r in (a.link_kinds or '').split(',') if r.count(':') >= 2}
        rules = link_pages_hold(a, foldsim_opt, out, fold, rules, named)
        policy = [r for r in rules if ':'.join(r.split(':')[:2]) not in named and r.split(':')[2] != 'distributed']
        if policy:
            changes.append(f"link-kinds: {len(policy)} pairs the recipe leaves open off distributed: {','.join(policy)}")
        fold = re.sub(r' link-kinds=\S+', '', fold) + f" link-kinds={','.join(rules)}"
    if res['pattern'] and res['pattern'] != pattern:
        if m := re.search(r' virtual-memories=(\S+)', fold):
            fold = fold.replace(m.group(0), f" virtual-memories={res['pattern']}")
        else:
            fold += f" virtual-memories={res['pattern']}"
            if a.vmem_merge_lanes:
                fold += ' vmem-merge-lanes'
            if a.vmem_skip_held_reads:
                fold += ' vmem-skip-held-reads'
        # (join_patterns: the recipe's pattern stays one of the alternatives.)
        changes.append(f"virtual-memories: {'the recipe' + chr(39) + 's ' + pattern + ' + ' if pattern else ''}"
                       f"{len(res['moved'])} memories moved ({res['pattern']})")
    if res['storage']:
        m = re.search(r' storage=(\S+)', fold)
        rules = res['storage']
        if m:
            # The given rules stay the only ones for their stores (the
            # compiler takes one rule a store).
            given = {r.rpartition('=')[0] for r in m.group(1).split(',')}
            rules = ','.join(r for r in rules.split(',') if r.rpartition('=')[0] not in given)
            kept = [r for r in res['storage'].split(',') if r.rpartition('=')[0] in given and r not in m.group(1).split(',')]
            if kept:
                changes.append(f"storage: kept the recipe's rules for {len(kept)} stores (policy: {','.join(kept)})")
        if rules:
            fold = (fold.replace(m.group(0), f" storage={m.group(1)},{rules}") if m
                    else fold + f" storage={rules}")
            changes.append(f"storage: + {rules}")
    for c in changes:
        print(f"foldsim: state auto: changed: {c}", file=sys.stderr)
    with open(out('state.txt'), 'a') as f:
        f.write('changes to the recipe (the recipe wins; the policy fills what it leaves open):\n'
                + ''.join(f'  {c}\n' for c in changes or ['none']))
    return fold


def domain_merge(a, foldsim_opt, flat, passes, fold, out):
    """--domain-merge-lut N (with --physical-domains): the fold-static
    domain-merge option, the classes whose copy is priced below N LUTs, each
    with its price. The price is the per-copy LUT price of --state auto
    (state.json `total`: logic, store LUTs and LUTRAM, as synthesized),
    else the calibrated LUT sites of copy_sites on a schedule without the
    merge. A class's largest copy decides."""
    import foldsim_degree
    price = {}
    sj = out('state.json')
    if a.state == 'auto' and os.path.exists(sj):
        for key, v in json.load(open(sj)).get('copies', {}).items():
            c = key.rpartition('#')[0] or key
            price[c] = max(price.get(c, 0), round(v['total']))
        src = 'the --state auto copy prices (state.json)'
    else:
        models = out('models.mlir')
        if not os.path.exists(models):
            make_models(a, foldsim_opt, flat, passes + OPTIMIZE, models)
        base = out('schedule_domain_merge.txt')
        plain = fold.replace(f' report={out("schedule.txt")}', '')
        r = subprocess.run([foldsim_opt, models, f'--pass-pipeline=builtin.module('
                            f'foldsim-fold-static{{{plain} report={base} schedule-only}})',
                            '-o', os.devnull], capture_output=True, text=True)
        if r.returncode:
            sys.exit(r.stderr)
        text = open(base).read()
        ii, classes, _ = foldsim_degree.parse_schedule(text)
        info = foldsim_degree.parse_classes(text)
        path = a.degree_calibration or DEGREE_CALIBRATION
        cal = json.load(open(path)) if path != 'none' and os.path.exists(path) else None
        entries = a.register_state_entries if a.register_state_entries is not None else 2
        of = {c: re.sub(r'_copy\d+$', '', c) for c in classes}
        est = foldsim_degree.class_estimates(models, sorted(set(of.values())))
        for c, n in classes.items():
            v = round(foldsim_degree.copy_sites(cal, est[of[c]], of[c], n, entries, info.get(c), ii))
            price[c] = max(price.get(c, 0), v)
        src = 'calibrated copy LUT sites (copy_sites)'
    merged = sorted((c for c, v in price.items() if v < a.domain_merge_lut), key=lambda c: price[c])
    print(f'foldsim: domain merge below {a.domain_merge_lut} LUTs ({src}): {len(merged)} of {len(price)} classes'
          + (': ' + ', '.join(f'{c} ({price[c]})' for c in merged) if merged else ''), file=sys.stderr)
    return f" domain-merge={','.join(f'{c}:{price[c]}' for c in merged)}" if merged else ''


def slr_options(a, foldsim_opt, models, fold, out):
    """The fold-static options of --slr-groups: each copy's LUT sites, from a
    schedule without groups (the copies and their instances) and the V80
    calibration (foldsim_degree.copy_sites), and a group's capacity."""
    import foldsim_degree
    base = out('schedule_slr_base.txt')
    plain = fold.replace(f' report={out("schedule.txt")}', '')
    r = subprocess.run([foldsim_opt, models, f'--pass-pipeline=builtin.module('
                        f'foldsim-fold-static{{{plain} report={base} schedule-only}})',
                        '-o', os.devnull], capture_output=True, text=True)
    if r.returncode:
        sys.exit(r.stderr)
    text = open(base).read()
    ii, classes, _ = foldsim_degree.parse_schedule(text)
    info = foldsim_degree.parse_classes(text)
    path = a.degree_calibration or DEGREE_CALIBRATION
    cal = json.load(open(path)) if path != 'none' and os.path.exists(path) else None
    entries = a.register_state_entries if a.register_state_entries is not None else 2
    of = {c: re.sub(r'_copy\d+$', '', c) for c in classes}
    est = foldsim_degree.class_estimates(models, sorted(set(of.values())))
    # Each copy's state as that schedule keeps it (paged copies in page RAMs).
    # State-in-RAM classes (--state-in-ram globs on the model name) keep their
    # registers in RAM rows; memories homed in HBM by size keep no store.
    sir_globs = [x.split(':')[0] for x in (getattr(a, 'state_in_ram', '') or '').split(',') if x]
    def is_sir(c):
        return any(fnmatch.fnmatchcase(of[c], g) for g in sir_globs)
    auto = (getattr(a, 'vmem_auto_bits', 0) or 0, getattr(a, 'vmem_auto_instance_bits', 0) or 0)
    sites = {c: round(foldsim_degree.copy_sites(cal, foldsim_degree.offchip_memories(est[of[c]], n, *auto), of[c], n,
                                                entries, info.get(c), ii, sir=is_sir(c)))
             for c, n in classes.items()}
    if a.slr_sites:
        # Measured: each copy's LUTs in a generated netlist of the same recipe
        # (foldsim_sll_check.py's netlist resources, JSON {copy: {lut: ..}}),
        # in LUT sites (the region's sites_per_lut).
        rj = a.slr_region if a.slr_region not in ('', 'v80') else os.path.join(
            os.path.dirname(os.path.abspath(__file__)), 'foldsim_v80_slr.json')
        spl = json.load(open(rj))['sites_per_lut']
        measured = json.load(open(a.slr_sites))
        # An SLL check's sll.json of the same recipe: its copies, and its
        # simulator level with the kernel (`top`), which the floorplan puts
        # beside the level's group (--slr-level).
        level_sites = 0
        rams = {}
        kernel = {}
        if isinstance(measured.get('copies'), dict):
            top = measured.get('top', {})
            # The SLL check's own placement of them: the level beside its
            # group (the floorplan pins it), the kernel beside the simulator
            # (`top_kernel`, not pinned) spread over the SLRs by their
            # capacity, as foldsim_sll_check.spread charges them.
            kernel = measured.get('top_kernel') or {}
            level_sites = round(max(0.0, top.get('lut', 0) - kernel.get('lut', 0)) * spl)
            # Its block and ultra RAM too (tenths of a URAM288 / RAMB36):
            # each group within its SLR's RAM at the region's margin.
            level_rams = (round(10 * max(0.0, top.get('uram', 0) - kernel.get('uram', 0))),
                          round(10 * max(0.0, top.get('bram', 0) - kernel.get('bram', 0))))
            measured = measured['copies']
            rams = {c: (round(10 * m.get('uram', 0)), round(10 * m.get('bram', 0)), round(m.get('lutram', 0)))
                    for c, m in measured.items()}
            # (--vmem-controller s28: the site file's kernel holds its recipe's own virtual-memory controllers; the
            # kernel here is that recipe's rest (host control, memory endpoints: foldsim_sll_check.kernel_resources on
            # the site file's netlist) and the region controllers, one an SLR in that SLR (s28_regions below).)
            if getattr(a, 'vmem_controller', 'vmem') == 's28' and kernel:
                kernel = s28_kernel_rest(a, rj, kernel)
        for c in sites:
            if c in measured:
                sites[c] = round(measured[c]['lut'] * spl)
        print(f'foldsim: copy sites measured from {a.slr_sites} ({sum(c in measured for c in sites)} of {len(sites)})',
              file=sys.stderr)
        if rams:
            # An SLL check's copies hold the links read into them and their resident state RAMs (its netlist
            # resources charge a link to its reader), and its level and kernel are reserved below: fold-static's own
            # charge of them (slr-charge-links, slr-level-reserve) would count them twice.
            if getattr(a, 'slr_charge_links', False):
                a.slr_charge_links = False
                print(f'foldsim: --slr-charge-links left out: the links and resident state are in {a.slr_sites}\'s '
                      'copies', file=sys.stderr)
            if getattr(a, 'slr_level_reserve', ''):
                sys.exit(f'foldsim: --slr-level-reserve with --slr-sites {a.slr_sites}: the level and the kernel are '
                         "that SLL check's (measured)")
    if a.slr_region:
        # Unequal SLRs: group g is the region's g-th SLR, each with its own
        # capacity (its LUTs, with margin, in LUT sites); the floorplan names it.
        # No boundary may carry more link bits than its SLLs, with margin.
        caps = slr_region_capacities(a.slr_region, a.slr_fill)
        # The level and the kernel beside group G (--slr-level) take their
        # room from G's SLR: measured (an sll.json as --slr-sites), else none.
        level = slr_level_group(getattr(a, 'slr_level', None), a.slr_region, len(caps))
        if a.slr_sites and level is not None and level_sites:
            n, c = caps[level]
            caps[level] = (n, max(0, c - level_sites))
            print(f'foldsim: SLR group {level} ({n}) keeps {level_sites} LUT sites for the simulator level'
                  + ('' if kernel else ' and the kernel') + f' (measured, {a.slr_sites})', file=sys.stderr)
        if a.slr_sites and kernel:
            r3 = json.load(open(a.slr_region if a.slr_region != 'v80' else rj))
            tot = sum(x['luts'] for x in r3['slrs'])
            # --slr-kernel-slr SLR[:LUTS]: LUTS of the kernel (default all of it) pinned in that SLR (the folded
            # memory endpoint beside the target's memory ports there), the rest spread.
            pin_n, pin_l = None, 0.0
            pin = getattr(a, 'slr_kernel_slr', '')
            if not pin and getattr(a, 'mem_endpoint_slr', ''):
                # (--mem-endpoint-slr: the kernel but its host-control residue is the folded memory endpoint there.)
                base = json.load(open(a.slr_region if a.slr_region != 'v80' else rj)).get('kernel', {}).get('base_lut', 0)
                pin = f'{a.mem_endpoint_slr}:{max(0.0, kernel.get("lut", 0) - base)}'
            if pin:
                pin_n, _, pl_ = pin.partition(':')
                pin_l = min(float(pl_) if pl_ else kernel.get('lut', 0), kernel.get('lut', 0))
            for g, slr in enumerate(r3['slrs'][:len(caps)]):
                n, c = caps[g]
                share = (kernel.get('lut', 0) - pin_l) * slr['luts'] / tot + (pin_l if n == pin_n else 0.0)
                caps[g] = (n, max(0, c - round(share * spl)))
            print(f"foldsim: the kernel beside the simulator ({kernel.get('lut', 0):.0f} LUTs, measured) spread over "
                  'the SLRs by their LUTs' + (f', {pin_l:.0f} of them in {pin_n} (--slr-kernel-slr)' if pin_n else ''),
                  file=sys.stderr)
        s28r = s28_regions(a, a.slr_region if a.slr_region not in ('', 'v80') else None, len(caps)) \
            if getattr(a, 'vmem_controller', 'vmem') == 's28' else []
        for g, (lut_, _) in enumerate(s28r):
            n, c = caps[g]
            caps[g] = (n, max(0, c - round(lut_ * json.load(open(
                a.slr_region if a.slr_region not in ('', 'v80') else os.path.join(
                    os.path.dirname(os.path.abspath(__file__)), 'foldsim_v80_slr.json')))['sites_per_lut'])))
        if s28r:
            print('foldsim: S28 region controllers (one an SLR, in it): '
                  + ', '.join(f'{caps[g][0]} {lut_:.0f} LUTs / {b:.1f} RAMB36' for g, (lut_, b) in enumerate(s28r)),
                  file=sys.stderr)
        caps_more = None
        # --slr-charge-links / --slr-level-reserve / --slr-vmem-charge: every group judged in every resource (LUT sites,
        # URAM288 and RAMB36 in tenths, LUTs of distributed RAM), its SLR's at the region's margins, with what the
        # group holds besides its copies charged by fold-static (slr-charge-links: the links its classes read and
        # their resident state RAMs; the level's reserve off the level's group; each virtual memory's controller).
        charge = getattr(a, 'slr_charge_links', False) or getattr(a, 'slr_level_reserve', '') \
            or getattr(a, 'slr_vmem_charge', '') or getattr(a, 'slr_glue_measured', '')
        if charge and not (a.slr_sites and rams):
            rj2 = a.slr_region if a.slr_region != 'v80' else os.path.join(
                os.path.dirname(os.path.abspath(__file__)), 'foldsim_v80_slr.json')
            r2 = json.load(open(rj2))
            rf = a.slr_ram_fill or r2['margin']
            caps_more = [[round(10 * rf * slr['uram']), round(10 * rf * slr['ramb36']),
                          round(slr.get('margin', r2['margin']) * slr['lutram_luts'])] for slr in r2['slrs']]
            rams = {}
        if a.slr_sites and rams:
            rj2 = a.slr_region if a.slr_region != 'v80' else rj
            r2 = json.load(open(rj2))
            rf = a.slr_ram_fill or r2['margin']
            caps_more = [[round(10 * rf * slr['uram']), round(10 * rf * slr['ramb36'])]
                         + ([round(slr.get('margin', r2['margin']) * slr['lutram_luts'])] if charge else [])
                         for slr in r2['slrs']]
            if level is not None:
                caps_more[level] = [max(0, x - y) for x, y in zip(caps_more[level], level_rams + (0,))]
            if kernel:
                for g, slr in enumerate(r2['slrs'][:len(caps_more)]):
                    for j, (key, tkey) in enumerate((('uram', 'uram'), ('bram', 'ramb36'), ('lutram', 'lutram_luts'))
                                                    [:len(caps_more[g])]):
                        tot = sum(x[tkey] for x in r2['slrs']) or 1
                        caps_more[g][j] = max(0, caps_more[g][j] - round((1 if j == 2 else 10) * kernel.get(key, 0)
                                                                         * slr[tkey] / tot))
            for g, (_, b) in enumerate(s28r[:len(caps_more)]):
                caps_more[g][1] = max(0, caps_more[g][1] - round(10 * b))
        if caps_more:
            print('foldsim: SLR groups\' URAM288 / RAMB36 (tenths) ' + ('/ LUTs of distributed RAM ' if charge else '')
                  + 'at most ' + ', '.join(f'{n} ' + '/'.join(str(x) for x in m) for (n, _), m in zip(caps, caps_more)),
                  file=sys.stderr)
        print(f'foldsim: {len(caps)} SLR groups of at most '
              + ', '.join(f'{n} {c}' for n, c in caps) + ' LUT sites; copies: '
              + ', '.join(f'{c} {s}' for c, s in sites.items()), file=sys.stderr)
        if caps_more:
            kinds = len(caps_more[0])
            opts = (f' slr-groups={len(caps)} slr-capacities='
                    + ','.join(f'{c}/' + '/'.join(str(x) for x in m) for (_, c), m in zip(caps, caps_more)) + ' slr-sites='
                    + ','.join(f'{c}:{s}/' + '/'.join(str(x) for x in rams.get(c, (0, 0, 0))[:kinds])
                               for c, s in sites.items())
                    + (' slr-resources=uram10,bram10,lutram' if kinds == 3 else ''))
            spl_ = json.load(open(a.slr_region if a.slr_region not in ('', 'v80') else os.path.join(
                os.path.dirname(os.path.abspath(__file__)), 'foldsim_v80_slr.json')))['sites_per_lut']
            def vec(spec):
                # lut:N,lutram:N,bram:N,uram:N (LUTs, RAMB36, URAM288) -> sites/uram10/bram10/lutram
                d = dict(kv.split(':') for kv in spec.split(',') if kv)
                f = lambda k: float(d.get(k, 0))
                return f'{round(f("lut") * spl_)}/{round(10 * f("uram"))}/{round(10 * f("bram"))}/{round(f("lutram"))}'
            if getattr(a, 'slr_charge_links', False):
                opts += f' slr-charge-links slr-sites-per-lut={round(1000 * spl_)}'
            if getattr(a, 'slr_level_reserve', ''):
                opts += f' slr-level-reserve={vec(a.slr_level_reserve)}'
            if getattr(a, 'slr_vmem_charge', ''):
                opts += f' slr-vmem-charge={vec(a.slr_vmem_charge)}'
            if getattr(a, 'slr_glue_measured', ''):
                opts += f' slr-glue-measured={os.path.abspath(a.slr_glue_measured)}' + (
                    '' if getattr(a, 'slr_charge_links', False) else f' slr-sites-per-lut={round(1000 * spl_)}')
        else:
            opts = (f' slr-groups={len(caps)} slr-capacities={",".join(str(c) for _, c in caps)} slr-sites='
                    + ','.join(f'{c}:{s}' for c, s in sites.items()))
        opts += (''
                + f' slr-sll-budget={slr_region_sll_budget(a.slr_region)}')
        # The level's group (--slr-level): a fixed end of the bits between the
        # classes and the level (the environment, its controllers, the frame
        # control), priced over the boundaries to it (and --slr-adjacent's end).
        if level is not None:
            opts += f' slr-level-group={level}'
    else:
        capacity = a.slr_capacity or round(foldsim_degree.PLACE_MARGIN *
                                           foldsim_degree.PLACE_SITES / a.slr_count)
        print(f'foldsim: {a.slr_count} SLR groups of at most {capacity} LUT sites; copies: '
              + ', '.join(f'{c} {s}' for c, s in sites.items()), file=sys.stderr)
        opts = (f' slr-groups={a.slr_count} slr-capacity={capacity} slr-sites='
                + ','.join(f'{c}:{s}' for c, s in sites.items()))
        level = slr_level_group(getattr(a, 'slr_level', None), None, a.slr_count)
        if level is not None:
            opts += f' slr-level-group={level}'
    if a.slr_assign:
        opts += f' slr-assign={a.slr_assign}'
    if a.slr_serialize:
        opts += f' slr-serialize={a.slr_serialize}'
    # The level ports the build measures (the SLL model's supplement for a later
    # build: --slr-sll-measured), and those of earlier builds.
    opts += f' slr-sll-export={out("foldsim_sll_ports.json")}'
    if getattr(a, 'slr_sll_measured', None):
        opts += ' slr-sll-measured=' + ','.join(os.path.abspath(p) for p in a.slr_sll_measured)
    return opts


def s28_kernel_rest(a, region_path, kernel):
    """--vmem-controller s28 with an sll.json as --slr-sites: the kernel of the site file's recipe less its own
    virtual-memory controllers (its host control and memory endpoints, as foldsim_sll_check.kernel_resources prices them
    on the site file's netlist, <gen>/sll/sll.json's <gen>), the S28 region controllers being priced apart, per SLR
    (s28_regions). Without that netlist: the region's host-control residue (`kernel.base_lut`) only."""
    import foldsim_sll_check
    region = json.load(open(region_path))
    gdir = os.path.dirname(os.path.dirname(os.path.abspath(a.slr_sites)))
    if os.path.exists(os.path.join(gdir, 'foldsim_sim.json')) and 'ctl_lut_scale' in region.get('kernel', {}):
        kr = foldsim_sll_check.kernel_resources(gdir, region)
        parts = kr.get('parts', {})
        rest = sum(v for k, v in parts.items() if k == 'base' or 'endpoint' in k and 'RAMB36' not in k)
        rest_bram = parts.get('endpoint RAMB36', 0.0)
        what = ', '.join(f'{k} {v:.0f}' for k, v in parts.items() if k == 'base' or 'endpoint' in k)
    else:
        rest, rest_bram = region.get('kernel', {}).get('base_lut', 0.0), 0.0
        what = f'base {rest:.0f} (no netlist beside {a.slr_sites})'
    print(f"foldsim: --vmem-controller s28: the kernel is the site file's less its controllers ({kernel.get('lut', 0):.0f} "
          f"-> {rest:.0f} LUTs, {kernel.get('bram', 0):.1f} -> {rest_bram:.1f} RAMB36: {what}) and the S28 region "
          'controllers', file=sys.stderr)
    return dict(lut=rest, lutram=0.0, ff=kernel.get('ff', 0.0), uram=0.0, bram=rest_bram)


def s28_regions(a, region_path, groups):
    """--vmem-controller s28: the region controllers the fit books, one an SLR group in that group's SLR: [(LUT, RAMB36)]
    (foldsim_degree.s28_region_fit), SLR2's of --s28-slr2-masters masters (the flow's binding, default 8), the others' 4."""
    import foldsim_degree
    if region_path is None:
        region_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'foldsim_v80_slr.json')
    names = [s['name'] for s in json.load(open(region_path))['slrs']][:groups]
    return [foldsim_degree.s28_region_fit(getattr(a, 's28_slr2_masters', 8) if n == 'SLR2' else 4) for n in names]


def slr_region_capacities(path, fill=None):
    """[(SLR name, LUT sites)] of a dynamic region's SLRs (--slr-region): each
    SLR's LUTs times the margin a group may fill (the SLR's own `margin` if it
    has one, e.g. an SLR whose copies route only at a lower fill, else the
    region's), in foldsim_degree's LUT sites (sites_per_lut, calibrated on a
    placed build)."""
    if path == 'v80':
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'foldsim_v80_slr.json')
    region = json.load(open(path))
    return [(slr['name'], round((fill if fill else slr.get('margin', region['margin'])) * slr['luts']
                                * region['sites_per_lut']))
            for slr in region['slrs']]


def slr_region_sll_budget(path):
    """The most link bits an SLR boundary of the region may carry: its SLLs
    (super long lines; the V80: 18,870 a boundary) times the region's
    sll_margin (Vivado refuses a partition past the SLLs; leave room for the
    shell's own crossings and the placer)."""
    if path == 'v80':
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'foldsim_v80_slr.json')
    region = json.load(open(path))
    return int(region.get('sll_margin', 1.0) * region.get('sll_per_boundary', 0))


def scratch_as_built(a, foldsim_opt, sim_input, pipeline, sim, out):
    """The state scratch as built (foldsim_scratch_built.py): the netlist's
    block and ultra RAM by kind, the scratch's and the others', against the
    planner's (its state_scratch.json). Where the netlist is past a kind's
    fill, or the planner missed a kind's built RAM by more than 5 % of its
    device, the fold runs once more with the others as built
    (state-scratch-built-others), so that its planner subtracts them and not
    an estimate (no reserve). The table, both times,
    in <out>/state_scratch.txt. Returns the pipeline built last."""
    import foldsim_scratch_built as sb
    lines = []

    def look(tag):
        b = sb.built(sim)
        p = json.load(open(out('state_scratch.json')))
        rows = sb.table(b, p)
        lines.append(f'{tag}:')
        lines.extend(rows)
        for row in rows:
            print(f'foldsim: {row}', file=sys.stderr)
        return b, p
    b, p = look('first fold')
    # Refolded where the netlist is past a kind's fill, or the planner missed
    # a kind's built RAM by more than 5 % of its device (either way), so that
    # the planner's figures are the netlist's.
    built_bits = {k: (b['scratch'][k] + b['other'][k]) * bits
                  for k, bits in (('uram', sb.URAM_BITS), ('bram', sb.BRAM_BITS))}
    over = [k for k in built_bits if built_bits[k] > p[k]['device']]
    room = [k for k in built_bits if abs(p[k]['planned'] - built_bits[k]) > 0.05 * p[k]['device']]
    miss = over + [k for k in room if k not in over]
    if miss and not getattr(a, 'state_scratch_no_rebuild', False) and not p.get('as_built'):
        # The others as built, and what the planner's own pricing missed of
        # what it placed (its rows built larger than planned: more columns as
        # packed), so that the refold leaves room for it.
        eff = {}
        for k, bits in (('uram', sb.URAM_BITS), ('bram', sb.BRAM_BITS)):
            short = max(0, b['scratch'][k] * bits - p.get('placed', {}).get(k, b['scratch'][k] * bits))
            eff[k] = int(b['other'][k] * bits + short)
        others = f"{eff['uram']},{eff['bram']}"
        why = ('past the fill in ' + ', '.join(over)) if over else \
            ('the planner missed the built ' + ', '.join(room) + ' by more than 5 % of the device')
        print(f'foldsim: state scratch: {why}: refolding with the others as built ({others} bits)',
              file=sys.stderr)
        pipeline = [re.sub(r'(foldsim-fold-static\{[^}]*)\}',
                           lambda m: m.group(1) + f' state-scratch-built-others={others}}}', step, count=1)
                    if step.startswith('foldsim-fold-static{') else step for step in pipeline]
        run([foldsim_opt, sim_input, NO_OP_DUMP, f'--pass-pipeline=builtin.module({",".join(pipeline)})',
             '-o', sim])
        look('as built (refolded)')
    with open(out('state_scratch.txt'), 'w') as f:
        f.write('\n'.join(lines) + '\n')
    return pipeline


def link_kinds_as_built(a, foldsim_opt, sim_input, pipeline, sim):
    """--link-kind-cost without --link-kind-others: the fold runs once more
    with what the rest of the simulator took as built (foldsim_link_kinds.py:
    its URAM288, RAMB36 and logic and LUTRAM LUTs less its links'), so that
    links are priced against the room left, not the whole device. Returns the
    pipeline built last."""
    import foldsim_link_kinds as lk
    (u, b, l), links, total = lk.others(sim)
    others = f'{u:.0f},{b:.0f},{l:.0f}'
    print(f'foldsim: link-kind-cost: the rest as built {others} (links {links["uram"]:.0f} URAM288, '
          f'{links["bram"]:.1f} RAMB36, {links["lutram"]:,.0f} LUTRAM LUTs): refolding with link-kind-others',
          file=sys.stderr)
    add = f' link-kind-others={others}'
    # With SLR groups: each group's rest too (its own module, foldsim_sim_slr<g>),
    # the budgets the plan places each group's links against.
    if getattr(a, 'slr_groups', False) and not getattr(a, 'link_kind_group_others', ''):
        gs = lk.groups(sim)
        if gs:
            group_others = ';'.join(f'{x["others"][0]:.0f},{x["others"][1]:.0f},{x["others"][2]:.0f}'
                                    for x in gs)
            print(f'foldsim: link-kind-cost: the rest as built per group {group_others}', file=sys.stderr)
            add += f' link-kind-group-others={group_others}'
    pipeline = [re.sub(r'(foldsim-fold-static\{[^}]*)\}',
                       lambda m: m.group(1) + add + '}', step, count=1)
                if step.startswith('foldsim-fold-static{') else step for step in pipeline]
    run([foldsim_opt, sim_input, NO_OP_DUMP, f'--pass-pipeline=builtin.module({",".join(pipeline)})',
         '-o', sim])
    return pipeline


def region_ram_bits(path, target=None):
    """A region's ultra and block RAM bits at a fill target (`target`, a
    share of each kind: --state-scratch-fill), never past the fit check's own
    limits (foldsim_sll_check.py: the region JSON's placement `fill` of uram
    and bram); (0, 0) without a region."""
    if not path:
        return 0, 0
    region = json.load(open(path))
    fill = region.get('placement', {}).get('fill', {})
    fu, fb = fill.get('uram', 1.0), fill.get('bram', 1.0)
    if target is not None:
        fu, fb = min(fu, target), min(fb, target)
    uram = sum(s.get('uram', 0) for s in region.get('slrs', [])) * 288 * 1024
    bram = sum(s.get('ramb36', 0) for s in region.get('slrs', [])) * 36 * 1024
    return int(uram * fu), int(bram * fb)


def region_kind_capacity(path, target=0.85):
    """A region's URAM288, RAMB36 and LUTs at a fill target (--link-kind-cost's
    budget), never past the fit check's own limits; the V80's without a region."""
    region = json.load(open(path or v80_region()))
    fill = region.get('placement', {}).get('fill', {})
    total = lambda k: sum(s.get(k, 0) for s in region.get('slrs', []))
    return (int(total('uram') * min(fill.get('uram', 1.0), target)),
            int(total('ramb36') * min(fill.get('bram', 1.0), target)),
            int(total('luts') * min(region.get('placement', {}).get('region_fill', {}).get('lut', 1.0), target)))


def region_group_capacity(path, target=0.85):
    """Each SLR's URAM288, RAMB36 and LUTs at a fill target, in the region's
    order (SLR group g is its g-th SLR)."""
    region = json.load(open(v80_region() if path in ('', 'v80', 'auto') else path))
    fill = region.get('placement', {}).get('fill', {})
    return [(int(s.get('uram', 0) * min(fill.get('uram', 1.0), target)),
             int(s.get('ramb36', 0) * min(fill.get('bram', 1.0), target)),
             int(s.get('luts', 0) * min(fill.get('lut', 1.0), target)))
            for s in region.get('slrs', [])]


def v80_region():
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), 'foldsim_v80_slr.json')


def check_region(a):
    """The region of the SLR rule (--region): a JSON path, or '' when none
    applies (no --static, or a manifest device other than the V80's)."""
    if not a.static:
        return ''
    r = a.region
    if r in ('', 'auto'):
        r = a.slr_region
    if r in ('', 'auto'):
        device = foldsim_manifest.get(a.manifest, 'platform.device', a.manifest_var) if a.manifest else None
        if device and not fnmatch.fnmatch(str(device), 'xcv80-*'):
            return ''
        r = 'v80'
    return v80_region() if r == 'v80' else r


# The SLR check's physical refusals (guide policy: they fail): the design past
# the placement fill, the memories past the region's, SLLs past a boundary, no
# assignment even with copies cut.
PHYSICAL = re.compile(r'past the placement fill|past the region\'s at the placement fill|SLLs projected over .* past '
                      r'its|no assignment of the copies within|does not fit the room the other copies leave')
STRADDLE = re.compile(r'fits no SLR whole|no assignment of the copies|does not fit the room the other copies leave')


def slr_guide(a, out, verdict):
    """--slr-policy guide (default): a class copy crossing an SLR boundary is a
    guide, not a failure: a warning naming each straddling copy, its resources,
    the SLRs it spreads over, the projected SLLs per boundary and the suggested
    assignment of the others (<out>/sll/sll.json). foldsim_sim.sv is kept."""
    j = json.load(open(out('sll/sll.json'))) if os.path.exists(out('sll/sll.json')) else {}
    copies, caps, cuts = j.get('copies', {}), j.get('caps', []), list(j.get('cuts') or [])
    if a.allow_slr_straddle:
        print('foldsim: warning: --allow-slr-straddle is no longer needed (--slr-policy guide: a straddle is a '
              'guide, not a failure); ignored', file=sys.stderr)
    if not cuts:
        return
    res = ('lut', 'lutram', 'ff', 'uram', 'bram')
    fmt = lambda r, x: f'{x:,.1f}' if r in ('uram', 'bram') else f'{x:,.0f}'
    names = [s['name'] for s in caps]
    lines = [f'foldsim: GUIDE: SLR straddle (a guide, --slr-policy guide): {verdict}']
    for c in cuts:
        sh = (j.get('shares') or {}).get(c) or {}
        spread = ''
        if sh.get('lut'):
            spread = ' over ' + '/'.join(f'{n} {100 * x:.0f} %' for n, x in zip(names, sh['lut']) if x > 0.005)
        lines.append(f'  GUIDE: {c} straddles{spread}: ' + ', '.join(f'{r} {fmt(r, copies[c][r])}' for r in res
                                                                    if c in copies))
    for b, sl in enumerate(j.get('slls') or []):
        if b + 1 < len(names):
            lines.append(f'  GUIDE: boundary {names[b]}-{names[b + 1]}: {sum(sl):,.0f} SLLs projected '
                         f'(links {sl[0]:,.0f}, cut copies {sl[1]:,.0f}, simulator level and kernel {sl[2]:,.0f})')
    for g, cs in enumerate(j.get('assignment') or []):
        if g < len(names):
            lines.append(f'  GUIDE: suggested {names[g]}: ' + ' '.join(x for x in cs if x not in cuts))
    lines.append(f'  report: {out("sll")}/sll.txt')
    print('\n'.join(lines), file=sys.stderr)


def slr_rule(a, out, verdict, rc):
    """--slr-policy strict, the hard SLR rule on the check's verdict and JSON
    (<out>/sll/sll.json): no class copy may cross an SLR boundary. Exits with an
    error naming each straddling copy, its resources and each SLR's capacity,
    unless --allow-slr-straddle gives the reason."""
    if rc == 2 or verdict is None:
        sys.exit('foldsim: error: SLR rule: the SLR check failed, so no copy is proven to fit an SLR whole '
                 f'(report {out("sll")}); --allow-slr-straddle does not cover a failed check')
    j = json.load(open(out('sll/sll.json'))) if os.path.exists(out('sll/sll.json')) else {}
    copies, caps = j.get('copies', {}), j.get('caps', [])
    over = list(j.get('over', []))
    cuts = [c for c in j.get('cuts', []) if c not in over]
    if not (over or cuts or STRADDLE.search(verdict)):
        return
    res = ('lut', 'lutram', 'ff', 'uram', 'bram')
    fmt = lambda r, x: f'{x:,.1f}' if r in ('uram', 'bram') else f'{x:,.0f}'
    lines = [f'SLR rule: no class copy may cross an SLR boundary; this netlist: {verdict}']
    for c in over + cuts:
        why = 'fits no SLR whole' if c in over else 'is left out of every assignment of whole copies to the SLRs'
        sh = (j.get('shares') or {}).get(c)
        if sh and c in cuts:
            # The resource it is cut most in.
            r = max((r for r in res if r in sh), key=lambda r: 1 - max(sh[r]))
            why += (' (the check spreads it: ' + ', '.join(f'{s["name"]} {100 * x:.0f} %' for s, x in zip(caps, sh[r]))
                    + f' of its {r})')
        lines.append(f'  {c} {why}: ' + ', '.join(f'{r} {fmt(r, copies[c][r])}' for r in res if c in copies))
    if caps:
        lines.append(f'  SLR capacities (logic x margin {j.get("margin", 1.0)}, memories whole):')
        lines += [f'    {s["name"]}: ' + ', '.join(f'{r} {fmt(r, s[r])}' for r in res) for s in caps]
    lines.append(f'  report: {out("sll")}/sll.txt')
    if a.allow_slr_straddle:
        import getpass
        import time
        note = dict(reason=a.allow_slr_straddle, time=time.strftime('%F %T'), user=getpass.getuser(),
                    straddle=over + cuts, verdict=verdict)
        json.dump(note, open(out('SLR_STRADDLE_APPROVED'), 'w'), indent=1)
        info = json.load(open(out('foldsim_sim.json')))
        info['slr_straddle_approved'] = note
        with open(out('foldsim_sim.json'), 'w') as f:
            json.dump(info, f, indent=1)
        bar = '!' * 78
        print('\n'.join([bar, f'foldsim: WARNING: SLR STRADDLE APPROVED: {a.allow_slr_straddle}'] + lines
                        + [f'  recorded in {out("SLR_STRADDLE_APPROVED")} and foldsim_sim.json', bar]),
              file=sys.stderr)
        return
    if os.path.exists(out('foldsim_sim.sv')):
        os.replace(out('foldsim_sim.sv'), out('foldsim_sim.sv.slr-refused'))
    sys.exit('\n'.join(['foldsim: error: ' + lines[0]] + lines[1:]
                       + ['  foldsim_sim.sv renamed foldsim_sim.sv.slr-refused; change the recipe (copies, paging, '
                          'storage) so every copy fits an SLR whole, or override with '
                          '--allow-slr-straddle=<who, when, why>']))


def slr_split(a, foldsim_opt, sim, out):
    """--slr-split: each matching copy's <copy>_static module split into parts at its registers (the partition by
    foldsim_slr_split.py --apply-map, the split by the foldsim-slr-split pass, the simulator rewritten in place).
    [(instance name, SLR)] of the parts."""
    import fnmatch
    text = open(sim).read()
    statics = re.findall(r'hw\.module(?: private)? @(\S+?)_static\(', text)
    plan = []
    for spec in a.slr_split:
        f = spec.split(':')
        if len(f) < 2 or not f[1].isdigit() or int(f[1]) < 2:
            sys.exit(f'--slr-split: {spec!r} is not GLOB:PARTS[:SLR,...] with PARTS >= 2')
        glob, k = f[0], int(f[1])
        slrs = f[2].split(',') if len(f) > 2 and f[2] else ['SLR2', 'SLR1', 'SLR0']
        if len(slrs) < k:
            sys.exit(f'--slr-split: {spec!r} names fewer SLRs than parts')
        copies = [c for c in statics if fnmatch.fnmatchcase(c, glob)]
        if not copies:
            sys.exit(f'--slr-split: no class copy matches {glob!r}')
        for c in copies:
            mp = out(f'slr_split_{c}.map')
            run([a.slr_split_python, os.path.join(os.path.dirname(os.path.realpath(__file__)), 'foldsim_slr_split.py'), sim, '--copy', c, '--parts', str(k),
                 '--slrs', ','.join(slrs[:k]), '--chunk', '0', '--apply-map', mp, '--out', out('slr_split')]
                + shlex.split(a.slr_split_options.replace('+', ' ')))
            run([foldsim_opt, sim, NO_OP_DUMP, '--pass-pipeline=builtin.module(foldsim-slr-split{'
                 f'module={c}_static map={mp} parts={k} {a.slr_split_pass.replace(",", " ")}}})', '-o', sim + '.split'])
            os.replace(sim + '.split', sim)
            plan += [(f'fs_split_{c}_static_p{p}', slrs[p]) for p in range(k)]
    return plan


def write_slr_split(plan, path):
    """--slr-split: each part of a split copy assigned to its SLR (the flow holds it there with a pblock with
    FOLDSIM_SLR_PBLOCKS=1)."""
    with open(path, 'a' if os.path.exists(path) else 'w') as f:
        if f.tell() == 0:
            f.write('# Generated by foldsim. Do not edit.\n')
        for inst, slr in plan:
            f.write(f'set c [get_cells -quiet -hierarchical {inst}]\n'
                    f'if {{[llength $c] == 1}} {{ set_property USER_SLR_ASSIGNMENT {slr} $c }}\n')


def slr_level_group(spec, region, groups):
    """--slr-level: the SLR group (index) the simulator level goes with. auto: the
    group of the region's SLR with the most HBM NoC ports (its noc section: the
    virtual-memory controllers' masters and the kernel meet the memory there), else
    group 0; or a group index; none: the level left to the placer."""
    if spec in (None, '', 'none'):
        return None
    if spec != 'auto':
        g = int(spec)
        if not 0 <= g < groups:
            sys.exit(f'--slr-level: group {g} of {groups}')
        return g
    if region:
        path = region if region != 'v80' else os.path.join(
            os.path.dirname(os.path.abspath(__file__)), 'foldsim_v80_slr.json')
        r = json.load(open(path))
        order = [slr['name'] for slr in r['slrs']]
        tags = r.get('noc', {}).get('masters_to')
        hbm = collections.Counter(p['slr'] for p in r.get('noc', {}).get('ports', [])
                                  if 'HBM' in p.get('targets', []) and (not tags or p.get('tag') in tags))
        if hbm:
            best = max(order, key=lambda n: (hbm.get(n, 0), -order.index(n)))
            if order.index(best) < groups:
                return order.index(best)
    return 0


def write_slr_level(path, group, names=None):
    """--slr-level: appends to the floorplan the simulator level -- the simulator's
    cells outside its SLR groups: the frame decision, the token channels'
    queues, the readiness registers -- and the environment beside it (the
    simulator's sibling `env`, the shell's token engine its channels meet) in
    group `group`'s SLR. Left to the placer, the level lands where room is
    (FSD 1,024 nodes, 11-12: SLR0, its groups in SLR2/SLR1, the env split over
    both): every control and token path then crosses the device."""
    where = names[group] if names else f'fs_slr{group}'
    with open(path, 'a') as f:
        f.write(f'# The simulator level and its environment with group {group} (--slr-level).\n'
                f'set g [get_cells -quiet -hierarchical foldsim_slr{group}]\n'
                f'if {{[llength $g] == 1}} {{\n'
                f'  set sim [get_property PARENT $g]\n'
                f'  set c [get_cells -quiet -filter {{NAME !~ "*/foldsim_slr*"}} $sim/*]\n'
                f'  if {{[llength $c] > 0}} {{ set_property USER_SLR_ASSIGNMENT {where} $c }}\n'
                f'  set e [get_cells -quiet [get_property PARENT [get_cells $sim]]/env]\n'
                f'  if {{[llength $e] == 1}} {{ set_property USER_SLR_ASSIGNMENT {where} $e }}\n'
                f'}}\n')


def write_slr_memory_ports(path, region, names, groups, level):
    """<out>/foldsim_sp.txt: each SLR group's HBM ports -- the region's NoC ports
    to HBM in the group's SLR, by their linker tag (the region JSON's noc ports
    with a `tag`, e.g. the asl9 shell's MEM_SLR0_0) -- and the level's (--slr-level:
    the simulator level and its environment, with the kernel's memory endpoints
    beside them). A region's device-memory masters bind to its own SLR's ports
    (`sp=<kernel>.<master>:<tag>`): no memory traffic crosses an SLR boundary on
    SLL wires. Not written when the region names no tags."""
    rpath = region if region != 'v80' else os.path.join(
        os.path.dirname(os.path.abspath(__file__)), 'foldsim_v80_slr.json')
    ports = [p for p in json.load(open(rpath)).get('noc', {}).get('ports', [])
             if 'HBM' in p.get('targets', []) and p.get('tag')]
    if not ports:
        return
    tags = {}
    for p in ports:
        tags.setdefault(p['slr'], [])
        if p['tag'] not in tags[p['slr']]:
            tags[p['slr']].append(p['tag'])
    with open(path, 'w') as f:
        f.write('# Generated by foldsim: the HBM ports (linker tags) of each SLR group\'s SLR; '
                'a group\'s memory masters bind to its own SLR\'s ports.\n')
        for g in range(groups):
            f.write(f'group {g} {names[g]} {" ".join(tags.get(names[g], [])) or "-"}\n')
        if level is not None:
            f.write(f'level {names[level]} {" ".join(tags.get(names[level], [])) or "-"}\n')


def write_slr_groups(sv, path, names=None):
    # A group split over an SLR boundary pays a crossing on paths wholly inside
    # it, and Vivado otherwise places by area alone. A group name, not an SLR,
    # leaves the choice of SLR to the placer; each group (its copies and the
    # links read into it) is one instance of the simulator.
    body = sv[sv.index('module foldsim_sim('):]
    body = body[:body.index('endmodule')]
    groups = re.findall(r'^\s+\w+ (foldsim_slr\d+) \(', body, re.M)
    with open(path, 'w') as f:
        f.write('# Generated by foldsim. Do not edit.\n')
        for g in groups:
            # With --slr-region, group g was sized for the region's g-th SLR:
            # assigned to it by name, not left to the placer.
            where = names[int(g[len('foldsim_slr'):])] if names else f'fs_{g[len("foldsim_"):]}'
            f.write(f'set c [get_cells -quiet -hierarchical {g}]\n'
                    f'if {{[llength $c] == 1}} {{ set_property USER_SLR_ASSIGNMENT {where} $c }}\n')


def domain_tree(sv):
    """--physical-domains: the simulator's domain tree from its Verilog: [{'class', 'path' (instance path below
    foldsim_sim), 'parent' (the enclosing domain's class or None), 'module' (the enclosing module: foldsim_sim or an SLR
    group's foldsim_sim_slr<g>), 'group' (g or None), 'copies' (the class copies it instantiates)}], parents first."""
    mods = {}
    for m in re.finditer(r'^module (\w+)\((.*?)^endmodule', sv, re.M | re.S):
        mods[m.group(1)] = m.group(2)
    def insts(name):
        return re.findall(r'^\s+(\w+) (\w+) \(', mods.get(name, ''), re.M)
    out = []
    def walk(module, prefix, parent, top, group):
        for mt, inst in insts(module):
            if mt.startswith('foldsim_sim_dom_'):
                cls = mt[len('foldsim_sim_dom_'):]
                copies = [i[:-len('_copy')] for t, i in insts(mt) if i.endswith('_copy')]
                out.append({'class': cls, 'path': prefix + inst, 'parent': parent, 'module': top, 'group': group,
                            'copies': copies})
                walk(mt, prefix + inst + '/', cls, top, group)
    walk('foldsim_sim', '', None, 'foldsim_sim', None)
    for mt, inst in insts('foldsim_sim'):
        m = re.match(r'foldsim_slr(\d+)$', inst)
        if m:
            walk(mt, inst + '/', None, mt, int(m.group(1)))
    return out


def domain_affinity(doms, schedule, names):
    """{domain path: its classes' link wires to the SLR groups on higher SLRs minus those on lower ones} from the
    schedule report (`slr<g> (... sites): <classes>`, and the registered links `<A> -> <B>: ... on <w> wires`), the
    groups' SLRs by the region's names (SLR<n>): a domain holds its class and its descendant domains' classes."""
    grp = {}
    for m in re.finditer(r'^\s+slr(\d+) \(\d+ sites\): (.*)$', schedule, re.M):
        for c in m.group(2).split():
            grp[c] = int(m.group(1))
    def slr_index(g):
        m = re.match(r'SLR(\d+)$', names[g]) if names and g is not None and g < len(names) else None
        return int(m.group(1)) if m else g
    wires = collections.Counter()
    # (serialized links name their wires, `..., <k> host cycles on <w> wires`; others are their bits)
    for m in re.finditer(r'^\s+(\S+) -> (\S+): \d+ links, (\d+) bits(?:, \d+ host cycles? on (\d+) wires)?$',
                         schedule, re.M):
        wires[(m.group(1), m.group(2))] += int(m.group(4) or m.group(3))
    out = {}
    for d in doms:
        mine = {x['class'] for x in doms if x['path'] == d['path'] or x['path'].startswith(d['path'] + '/')}
        a = 0
        for (p, q), w in wires.items():
            for x, y in ((p, q), (q, p)):
                if x in mine and y not in mine and x in grp and y in grp and grp[x] != grp[y]:
                    a += w if slr_index(grp[y]) > slr_index(grp[x]) else -w
        out[d['path']] = a
    return out


def domain_adapters(info):
    """{class: [kernel cell regex]}: the virtual-memory controllers (adapters, static ports) of each class's memories, the
    kernel's instances write_vmem_engines names (a group's g_vg<g>..., else a memory's vmem_<k>/vport_<k>): they join
    their class's domain pblock (--domain-pblocks), so a memory's adapter sits with the logic it serves."""
    out = collections.OrderedDict()
    if info.get('vmem_groups'):
        for g, x in enumerate(info['vmem_groups']):
            out.setdefault(x['class'], []).append(f'.*/g_vg{g}[./](g_vp[./])?(vmem|group|vport)$')
    else:
        for k, v in enumerate(info.get('vmem') or []):
            out.setdefault(v['class'], []).append(f'.*/(vmem|vport)_{k}$')
    return out


def write_domain_pblocks(doms, names, path, default_slr='SLR1', axis='y', affinity=None, adapters=None):
    """--domain-pblocks: the data of flow/v80/domain_pblocks.tcl, fs_domain_roots: for each SLR group (its SLR by
    the region's names, else default_slr for a simulator without groups), its root domains in the class tree's order
    (the Tcl stripes them side by side, a single one's children inside it, and every domain's children again inside
    its own stripe)."""
    by = collections.OrderedDict()
    for d in doms:
        if d['parent'] is None:
            by.setdefault(d['group'], []).append(d)
    lines = []
    for g, roots in by.items():
        level = roots
        slr = names[g] if (names and g is not None) else default_slr
        lines.append(f'  {slr} {{{" ".join(d["path"] for d in level)}}}')
    with open(path, 'w') as f:
        f.write('# Generated by foldsim (--domain-pblocks). Do not edit. Read by flow/v80/domain_pblocks.tcl.\n'
                'set fs_domain_roots {\n' + '\n'.join(lines) + '\n}\n'
                f'set fs_domain_axis {axis}\n'
                'set fs_domain_affinity {\n' + ''.join(f'  {p} {v}\n' for p, v in (affinity or {}).items()) + '}\n'
                'set fs_domain_adapters {\n' + ''.join(f'  {c} {{{" ".join("{" + r + "}" for r in rs)}}}\n'
                                                     for c, rs in (adapters or {}).items()) + '}\n')
    return len(lines)


# An AXI4 device-memory master's wires (512-bit data, 64-bit address, 8-bit
# IDs) where the region gives none (its noc section's master_bits).
VMEM_MASTER_BITS = 1290


def vmem_engine_groups(sv):
    """{virtual memory k: its SLR group's instance (foldsim_slr<n>)}: the group
    whose ports carry memory k's (foldsim_sim's vm<k>_* wired to it)."""
    body = sv[sv.index('module foldsim_sim('):]
    body = body[:body.index('endmodule')]
    out = {}
    for m in re.finditer(r'^\s+\w+ (foldsim_slr\d+) \((.*?)\);', body, re.M | re.S):
        for k in re.findall(r'\(vm(\d+)_rd_valid\)', m.group(2)):
            out[int(k)] = m.group(1)
    return out


def s28_layout(vmems, meta, names=None):
    """--vmem-controller s28: the regions of the simulator's S28 memory tree (fold-static vmem-s28's foldsim.s28:
    `region:<g>:<inputs>:<classes>`, `in:<g>:<j>:<root>:<class mask>`, `mem:<k>:<g>:<cls>:<mem>`) and their
    memories' rows in the kernel's vmem space: region by region (group order), each memory's rows 4 KiB aligned as
    the controllers' layout has them (row r of instance i at ((r * INSTANCES + i) << log2 ROW_BYTES)). A region's
    entries (E_*) are its memories, its LIN_BASE and BYTES their extent (the zero fill's). The region's SLR: its
    group's, by name (the compiler's group g is the region JSON's g-th SLR: group 0 = SLR2 on the V80)."""
    regions, ins, mems = {}, {}, []
    words = (16, 12, 4)  # (a netlist from before `words:`: A2's fixed fields; before its third field, MEM_W 4)
    for e in meta:
        f = e.split(':')
        if f[0] == 'words':
            words = (int(f[1]), int(f[2]), int(f[3]) if len(f) > 3 else 4)
        elif f[0] == 'region':
            regions[int(f[1])] = {'group': int(f[1]), 'slr': names[int(f[1])] if names else '', 'classes': int(f[3]),
                                  'inputs': [], 'entries': []}
        elif f[0] == 'in':
            ins.setdefault(int(f[1]), []).append({'index': int(f[2]), 'root': f[3], 'class_mask': int(f[4], 16)})
        elif f[0] == 'mem':
            mems.append({'vm': int(f[1]), 'group': int(f[2]), 'cls': int(f[3]), 'mem': int(f[4]),
                         'lanes': int(f[5]) if len(f) > 5 else 1})
    offset = 0
    out = []
    # (The regions over more PCs first in lin, SLR2's (its masters over all 32 PCs) before SLR0 / SLR1's (16): a
    # PC's share of a region is its lin range over the region's PCs, so the shares of regions on common PCs never
    # meet; vmem_ports.py's binding checks it.)
    for g in sorted(regions, key=lambda g: (regions[g]['slr'] in ('SLR0', 'SLR1'), g)):
        r = regions[g]
        r['inputs'] = sorted(ins.get(g, []), key=lambda x: x['index'])
        r['lin_base'] = offset
        for m in sorted((m for m in mems if m['group'] == g), key=lambda m: (m['cls'], m['mem'])):
            v = vmems[m['vm']]
            # A page column's lanes: K instances an HBM row (lane = inst mod K), INSTANCES / K rows of K lanes.
            k = m['lanes']
            if k > 1:
                db = (v['data_width'] + 7) // 8
                v['row_bytes'] = max(64, 1 << (k * db - 1).bit_length())
                v['bytes'] = (-(-v['instances'] // k) << v['row_width']) * v['row_bytes']
            rb = v['row_bytes']
            if rb & (rb - 1) or not 64 <= rb <= 4096:
                sys.exit(f'foldsim: --vmem-controller s28: {v["port"]} rows of {rb} bytes (64 to 4096, a power of two)')
            r['entries'].append({'vm': m['vm'], 'cls': m['cls'], 'mem': m['mem'], 'instances': -(-v['instances'] // k),
                                 'rb': rb.bit_length() - 1, 'off': offset, 'lanes': k,
                                 'dw': k * ((v['data_width'] + 7) // 8 * 8) if k > 1 else v['data_width']})
            v.update(base=offset, s28_region=g)
            offset += -(-v['bytes'] // 4096) * 4096
        r['bytes'] = offset - r['lin_base']
        out.append(r)
    # The words' memory, instance and row fields (the most memories a class has, the design's widest memory's):
    # request 587 + MEM_W + INST_W + ROW_W bits, response 522 + MEM_W + INST_W (foldsim_vmem_s28.vh).
    return {'regions': out, 'bytes': offset, 'inst_w': words[0], 'row_w': words[1], 'mem_w': words[2],
            'req_w': 587 + words[2] + words[0] + words[1], 'rsp_w': 522 + words[2] + words[0]}


def write_s28_vh(f, s28):
    """foldsim_sim.vh for --vmem-controller s28: the kernel's region controllers (one per region, `s28_region_<r>`,
    region r the compiler's group) and the simulator's buses each serves (`f(r, j)`: s28r<r>_<j>_*). The binding
    (masters, PC map, sp tags) is the flow's (vmem_ports.py)."""
    f.write('`define FOLDSIM_S28\n')
    f.write(f'`define FOLDSIM_S28_REGIONS {len(s28["regions"])}\n')
    f.write(f'`define FOLDSIM_S28_INST_W {s28["inst_w"]}\n`define FOLDSIM_S28_ROW_W {s28["row_w"]}\n')
    f.write(f'`define FOLDSIM_S28_MEM_W {s28["mem_w"]}\n')
    f.write(f'`define FOLDSIM_S28_REQ_W {s28["req_w"]}\n`define FOLDSIM_S28_RSP_W {s28["rsp_w"]}\n')
    f.write('`define FOLDSIM_S28_REPEAT(f,s) ' + ' `s '.join(f'`f({r["group"]})' for r in s28['regions']) + '\n')
    arr = lambda vals, fmt=str: "'{" + ', '.join(fmt(v) for v in vals) + '}'
    hex64 = lambda v: "64'h%x" % v
    for r in s28['regions']:
        p = f'`define FOLDSIM_S28_R{r["group"]}_'
        f.write(f'{p}SLR_NAME "{r["slr"]}"\n')
        if r['slr'].startswith('SLR'):
            f.write(f'{p}SLR {r["slr"][3:]}\n')
        f.write(f'{p}NIN {len(r["inputs"])}\n')
        f.write(f'{p}IN_REPEAT(f,s) ' + ' `s '.join(f'`f({r["group"]}, {x["index"]})' for x in r['inputs']) + '\n')
        f.write(f'{p}ICLSM {arr([x["class_mask"] for x in r["inputs"]], hex64)}\n')
        f.write(f'{p}NE {len(r["entries"])}\n')
        for key, d in (('E_CLS', 'cls'), ('E_MEM', 'mem'), ('E_INST', 'instances'), ('E_RB', 'rb'), ('E_DW', 'dw'),
                       ('E_LANES', 'lanes')):
            f.write(f'{p}{key} {arr([e[d] for e in r["entries"]])}\n')
        f.write(f'{p}E_OFF {arr([e["off"] for e in r["entries"]], hex64)}\n')
        f.write(f'{p}E_VM {arr([e["vm"] for e in r["entries"]])}\n')
        f.write(f"{p}LIN_BASE 64'h{r['lin_base']:x}\n")
        f.write(f"{p}BYTES 64'h{r['bytes']:x}\n")
        f.write(f'{p}MAX_RB {max(e["rb"] for e in r["entries"])}\n')
    f.write(f"`define FOLDSIM_VMEM_BYTES 64'h{s28['bytes']:x}\n")


def write_s28_regions(s28, path):
    """Appends to the floorplan (write_slr_groups) each S28 region controller (the kernel's s28_region_<r>) in its
    group's SLR: the region's buses meet it there, and its masters are that SLR's own HBM ports."""
    with open(path, 'a') as f:
        f.write('# S28 region controllers with their groups (--vmem-controller s28).\n')
        for r in s28['regions']:
            where = r['slr'] or f'fs_slr{r["group"]}'
            f.write(f'set c [get_cells -quiet -hierarchical s28_region_{r["group"]}]\n'
                    f'if {{[llength $c] == 1}} {{ set_property USER_SLR_ASSIGNMENT {where} $c }}\n')


def write_vmem_engines(sv, info, path, mode, master_bits, names=None):
    """Appends to the floorplan (write_slr_groups) the virtual-memory
    controllers placed with their class copy (--vmem-engines local, or auto
    where the ports are wider than the controller's device-memory master):
    each in its copy's SLR group, so that only its master crosses to the
    memory NoC ports rather than its ports (foldsim_sll_check.py
    vmem_slls). The kernel's instances: foldsim_afu's vmem_<k> (a memory's
    own controller) or g_vg<g>.vmem / g_vg<g>.group (group g's). Returns
    [(controller, group)]."""
    if mode not in ('local', 'auto') or not info.get('vmem'):
        return []
    at = vmem_engine_groups(sv)
    # A memory whose ports the simulator merges before they leave (vmem groups: a group's
    # members ORed onto one port) is not wired to one SLR group's port: its class copy's
    # group, from the schedule report's `slr<g> (<sites> sites): <classes>` lines.
    of_class = {}
    sched = os.path.join(os.path.dirname(path), 'schedule.txt')
    if os.path.exists(sched):
        for m in re.finditer(r'^\s+slr(\d+) \(\d+ sites\): (.*)$', open(sched).read(), re.M):
            for c in m.group(2).split():
                of_class.setdefault(c, f'foldsim_slr{m.group(1)}')
    for k, v in enumerate(info['vmem']):
        if k not in at and v.get('class') in of_class:
            at[k] = of_class[v['class']]
    bits = lambda v: 2 * v['data_width'] + v['row_width'] + v['inst_width']
    if info.get('vmem_groups'):
        ctrls = [(f'.*/g_vg{g}[./](g_vp[./])?(vmem|group|vport)$', x['members'],
                  sum(bits(info['vmem'][k]) for k in x['members']))
                 for g, x in enumerate(info['vmem_groups'])]
    else:
        ctrls = [(f'.*/(vmem|vport)_{k}$', [k], bits(v)) for k, v in enumerate(info['vmem'])]
    placed = []
    with open(path, 'a') as f:
        f.write(f'# Virtual-memory controllers with their class copy (--vmem-engines {mode}).\n')
        for cell, members, port_bits in ctrls:
            port = info['vmem'][members[0]].get('port', f'vm{members[0]}')
            group = at.get(int(port[len('vm'):]))
            if group is None or (mode == 'auto' and port_bits <= master_bits):
                continue
            where = names[int(group[len('foldsim_slr'):])] if names else f'fs_{group[len("foldsim_"):]}'
            f.write(f'set c [get_cells -quiet -hierarchical -regexp {{{cell}}}]\n'
                    f'if {{[llength $c] == 1}} {{ set_property USER_SLR_ASSIGNMENT {where} $c }}\n')
            placed.append((cell, group))
    return placed


def write_multicycle_xdc(entries, path, splits=()):
    """Each multicycle copy's paths from its capture registers to its end
    registers, M host cycles (setup M, hold M - 1). The compiler checks that
    these are all the paths out of the one and into the other; the flow
    checks it again on the implemented netlist (multicycle_check.tcl)."""
    with open(path, 'w') as f:
        f.write('# Generated by foldsim. Do not edit.\n')
        for e in entries:
            m, p = e['cycles'], e['prefix']
            if m < 2:
                continue
            f.write(f'# {p}: {e["capture_bits"]} capture bits, {e["end_bits"]} end bits, {m} host cycles\n'
                    f'set_multicycle_path {m} -setup '
                    f'-from [get_cells -hierarchical -filter {{IS_SEQUENTIAL && NAME =~ "*{p}cap*"}}] '
                    f'-to [get_cells -hierarchical -filter {{IS_SEQUENTIAL && NAME =~ "*{p}end*"}}]\n'
                    f'set_multicycle_path {m - 1} -hold '
                    f'-from [get_cells -hierarchical -filter {{IS_SEQUENTIAL && NAME =~ "*{p}cap*"}}] '
                    f'-to [get_cells -hierarchical -filter {{IS_SEQUENTIAL && NAME =~ "*{p}end*"}}]\n')
        # Pass splitting: a pass of `span` host cycles from the captures and the pass counters to
        # the holds (the holds' paths to the deferred writes stay single-cycle).
        for e in splits:
            m, p = e['span'], e['prefix']
            if m < 2:
                continue
            pairs = [(f'*{p}cap*', f'*{p}hold*'), (f'*{p}pass*', f'*{p}hold*'), (f'*{p}sub*', f'*{p}hold*')]
            f.write(f'# {p}: {e["passes"]} passes of {m} host cycles, {e["hold_bits"]} hold bits\n')
            for a_, b_ in pairs:
                for kind, n in (('setup', m), ('hold', m - 1)):
                    f.write(f'set_multicycle_path {n} -{kind} '
                            f'-from [get_cells -hierarchical -filter {{IS_SEQUENTIAL && NAME =~ "{a_}"}}] '
                            f'-to [get_cells -hierarchical -filter {{IS_SEQUENTIAL && NAME =~ "{b_}"}}]\n')


def vmem_partition(vmems, sets, choice, weights):
    """The memories of each set (a class copy's memories that may share a
    controller) split into controllers. `copy`: a set each; N: at most N
    memories each, in port order; `auto[:M]` (v7): M controllers in all
    (default 32, at least one a set) given out one at a time to the set whose
    controllers carry the most expected accesses each, and each set's
    memories spread over its controllers largest load first, each to the
    least loaded (LPT). A memory's load: its instances (a state pass issues at
    most one entry a frame each) times its weight: its accesses per instance
    as measured (`weights`, by port or memory name, so a profile of one fold
    carries to another of the same classes), else 1."""
    if not choice.startswith('auto'):
        cap = None if choice == 'copy' else int(choice)
        return [ms[i:i + (cap or len(ms))] for ms in sets for i in range(0, len(ms), cap or len(ms))]
    budget = int(choice.split(':')[1]) if ':' in choice else 32
    weights = weights or {}
    load = lambda k: vmems[k]['instances'] * float(weights.get(vmems[k]['port'], weights.get(vmems[k]['memory'], 1.0)))
    count = [1] * len(sets)
    total = [sum(load(k) for k in ms) for ms in sets]
    for _ in range(budget - len(sets)):
        open_ = [i for i, ms in enumerate(sets) if count[i] < len(ms) and total[i] > 0]
        if not open_:
            break
        i = max(open_, key=lambda i: total[i] / count[i])
        count[i] += 1
    out = []
    for ms, n in zip(sets, count):
        bins = [[0.0, []] for _ in range(n)]
        for k in sorted(ms, key=lambda k: (-load(k), k)):
            b = min(bins, key=lambda b: b[0])
            b[0] += load(k)
            b[1].append(k)
        out += [sorted(b[1]) for b in bins if b[1]]
    return out


def vmem_known_zero(rows, budget):
    """A controller's known-zero bits (v7): on, with a bit per block of
    2^shift image rows, the smallest block that keeps the bits within
    `budget`; off with a budget of 0. `rows`: the image's rows (2^AW x
    instances)."""
    if budget <= 0:
        return 0, 0
    shift = 0
    while -(-rows // (1 << shift)) > budget:
        shift += 1
    return 1, shift


def vmem_slr_map(spec):
    """[(class, group)] of --vmem-slr-groups: a JSON file whose `assignment`
    lists the classes of each SLR group in order (foldsim_sll_check.py
    --json), or `<class>:<group>,...`."""
    if os.path.isfile(spec):
        groups = json.load(open(spec)).get('assignment') or []
        return [(c, g) for g, names in enumerate(groups) for c in names]
    out = []
    for x in spec.split(','):
        c, _, g = x.rpartition(':')
        if not c or not g.isdigit():
            sys.exit(f'--vmem-slr-groups: {x!r} is not <class>:<group>')
        out.append((c, int(g)))
    return out


# `vmem-sir-engine` / `vmem-link-engine`: the simulator's fixed engines
# (foldsim_vmem_engine, its ve<k>_* ports), foldsim.vengines entries
# D:L:FENCE:BW:ROWS[:GROUP] in ve<k>_ order. GROUP: the engine's SLR group (the
# compiler's, the index of the region's `slrs` and of --vmem-slr-groups'
# groups); absent or -1 without SLR groups.
VENGINE_FIELDS = ('D', 'L', 'FENCE', 'BW', 'ROWS', 'GROUP')


def vengines_of(sim_text):
    """[{D, L, FENCE, BW, ROWS, GROUP}] of the simulator's foldsim.vengines (GROUP -1 where absent)."""
    ves = re.search(r'foldsim\.vengines = \[(.*?)\]', sim_text)
    out = []
    for entry in re.findall(r'"([^"]*)"', ves.group(1)) if ves else []:
        xs = [int(x) for x in entry.split(':')]
        if len(xs) not in (5, 6):
            sys.exit(f'foldsim: foldsim.vengines entry {entry!r} is not D:L:FENCE:BW:ROWS[:GROUP]')
        out.append(dict(zip(VENGINE_FIELDS, xs + [-1] * (6 - len(xs)))))
    return out


def vengine_layout(engines, grouped):
    """Each engine's region in the kernel's vmem space, after the virtual
    memories' and the static ports' (where those are on the vmem masters):
    ROWS beats of 64 bytes, a power of two of at least 4 KiB (ABW: the
    engine's beat address bits, log2 of the region's beats), aligned to its
    size (the engine puts its beat under base's upper bits: no adder). The
    engines' part starts at the first ALIGN boundary (the largest region) at
    or after the parts before it, the kernel rounding up (VMEM_BASE is 4 KiB
    aligned): the part reserves ALIGN - 4 KiB for that, then the regions,
    largest first, so each is aligned once the part is. Sets ABW, BASE (the
    region's offset in the part) and SLR (GROUP under --vmem-slr-groups,
    `grouped`, else -1) of each; returns (ALIGN, the part's bytes)."""
    for e in engines:
        e['ABW'] = max(6, (max(1, e['ROWS']) - 1).bit_length())
        if e['ABW'] > e['BW']:
            sys.exit(f'foldsim: a fixed engine of {e["ROWS"]} rows passes its {e["BW"]}-bit beat port')
        e['SLR'] = e['GROUP'] if grouped and e['GROUP'] >= 0 else -1
    if not engines:
        return 0, 0
    align = max(1 << (e['ABW'] + 6) for e in engines)
    off = 0
    for e in sorted(engines, key=lambda e: -e['ABW']):
        e['BASE'] = off
        off += 1 << (e['ABW'] + 6)
    return align, align - 4096 + off


def write_vengines_vh(f, engines, align, region):
    """foldsim_sim.vh's fixed engines: FOLDSIM_VENGINES, each engine's
    FOLDSIM_VENGINE<k>_{D,L,FENCE,BW,ROWS,ABW,BASE,SLR} and the part's
    FOLDSIM_VENGINE_ALIGN and FOLDSIM_VENGINE_REGION_BYTES (vengine_layout)."""
    if not engines:
        return
    f.write(f'`define FOLDSIM_VENGINES {len(engines)}\n')
    for k, e in enumerate(engines):
        for key in ('D', 'L', 'FENCE', 'BW', 'ROWS', 'ABW'):
            f.write(f'`define FOLDSIM_VENGINE{k}_{key} {e[key]}\n')
        f.write(f"`define FOLDSIM_VENGINE{k}_BASE 64'h{e['BASE']:x}\n")
        f.write(f'`define FOLDSIM_VENGINE{k}_SLR {e["SLR"]}\n')
    f.write(f"`define FOLDSIM_VENGINE_ALIGN 64'h{align:x}\n")
    f.write(f"`define FOLDSIM_VENGINE_REGION_BYTES 64'h{region:x}\n")


def schedule_slr_pairs(sched):
    """[(class, group)] of the fold's own SLR groups, from its schedule report's `  slr<g> (<n> sites): <classes>`
    lines (none without --slr-groups)."""
    out = []
    for m in re.finditer(r'^\s+slr(\d+) \(\d+ sites\): (.*)$', sched, re.M):
        out += [(c, int(m.group(1))) for c in m.group(2).split()]
    return out


def page_engine_slr(sched, pairs):
    """{`__pages<k>`: SLR group} of the schedule's page engines under --vmem-slr-groups (`pairs`): the group most of
    its members name (see vmem_slr_of); a static port vp<k> of vport-engines is page engine k."""
    of = dict(pairs)
    engines = {}
    for m in re.finditer(r'^\s+page engine (\d+) \d+ bits, tag \d+, row \d+: (.*)$', sched, re.M):
        votes = {}
        for x in m.group(2).split():
            cls = x[5:].split('>', 1)[-1].split('(')[0] if x.startswith('link:') else x.split(':', 1)[0]
            if cls in of:
                votes[of[cls]] = votes.get(of[cls], 0) + 1
        if len(votes) > 1:
            print(f'foldsim: warning: --vmem-slr-groups: page engine {m.group(1)} carries the members of groups '
                  f'{sorted(votes)}', file=sys.stderr)
        engines[f'__pages{m.group(1)}'] = max(votes, key=lambda g: (votes[g], -g)) if votes else -1
    return engines


def vmem_outstanding(info, sched, round_trip):
    """--hbm-round-trip: the reads a controller keeps in flight (foldsim_vmem OUTSTANDING, the kernel's
    VMEM_OUTSTANDING; foldsim_vmem_stripe's read order), by Little's law: its reads a host cycle (the busiest page
    engine's reads a frame / II, the schedule's `page engine traffic`; at least 1/4) times the round trip and a
    margin of 1/4, a power of two of 128 to 4,096. A constant of the round trip and the engines' rate, never of the
    instance count: info['vmem_outstanding'], FOLDSIM_VMEM_OUTSTANDING."""
    m = re.search(r'II = (\d+)', sched)
    ii = int(m.group(1)) if m else 0
    reads = [int(x) for x in re.findall(r'^\s+page engine traffic \d+: reads (\d+)', sched, re.M)]
    rate = max([r / ii for r in reads] + [0.25]) if ii else 1.0
    need = rate * round_trip * 1.25
    n = 128
    while n < need and n < 4096:
        n *= 2
    info['vmem_outstanding'] = n
    print(f'foldsim: --hbm-round-trip {round_trip}: {n} reads in flight a controller (Little: {rate:.2f} reads a '
          f'host cycle x {round_trip}, + 1/4)', file=sys.stderr)


def stream_master_of(info, sched, k, move_bits=32, stripe=1):
    """--stream-masters K: each controller's master (info's vmem_groups, else vmem: `master`), the heaviest first
    on the least loaded master (longest processing time). A controller's weight is its bits a frame: a page engine
    (class `__pages<e>`), the schedule's `page engine traffic <e>: reads R writes W` times its row (at least
    `move_bits`); any other, one row a frame (they are light: the class memories' traffic is the target's)."""
    traffic = {f'__pages{m.group(1)}': int(m.group(2)) + int(m.group(3))
               for m in re.finditer(r'^\s+page engine traffic (\d+): reads (\d+) writes (\d+)', sched, re.M)}
    ctrls = info.get('vmem_groups') or info['vmem']
    weight = [max(8 * c['row_bytes'], move_bits) * traffic.get(c['class'], 1) for c in ctrls]
    load = [0] * k
    s = max(1, min(stripe, k))
    for i in sorted(range(len(ctrls)), key=lambda i: -weight[i]):
        # (--stream-stripe S: the S least loaded masters, the controller's bits split over them.)
        js = sorted(range(k), key=lambda j: (load[j], j))[:s]
        ctrls[i]['master'] = js[0]
        if s > 1:
            ctrls[i]['masters'] = js
        for j in js:
            load[j] += -(-weight[i] // s)
    info['stream_masters'] = {'k': k, 'stripe': s, 'bits': load}
    print(f'foldsim: --stream-masters {k}: {len(ctrls)} controllers, bits a frame on the busiest master '
          f'{max(load)} (mean {sum(load) // k})', file=sys.stderr)


def vmem_slr_of(info, sched, pairs):
    """Each controller's SLR group under --vmem-slr-groups (`pairs`, [(class,
    group)]), in the kernel's controller order (info['vmem_groups'], else
    info['vmem']): a class's own controller, its class's group; a page engine
    (class `__pages<k>`), its members' (the schedule's `page engine <k> ...:`
    line: a column or PP row chunk `<class>:<name>`, a link stream
    `link:<producer>><reader>` its reader's, as fold-static vmem-slr-groups
    places them), the one most of them name; -1 where none is named."""
    of = dict(pairs)
    engines = page_engine_slr(sched, pairs)
    ctrls = info.get('vmem_groups') or info.get('vmem') or []
    # (A pool, --vmem-group slr: the group it was made for.)
    return [c.get('slr_group', -1) if c.get('pool') else engines.get(c['class'], of.get(c['class'], -1)) for c in ctrls]


def vmem_groups(vmems, choice, weights=None, kz_bits=0):
    """The kernel's controllers for --vmem-group (VMEM_INTERFACE.md, v6, v7): a
    class copy's virtual memories with the same instances, row size (bytes in
    device memory) and read-during-write order may share one: all of them
    (`copy`), at most N in port order, or as `auto[:M]` spreads them
    (vmem_partition). Within a controller's image, member m's
    rows follow the larger members': row r of instance i is the controller's
    row GROW_m + r, so each member keeps its own image (the layout of a
    controller of its own) at a byte offset of the controller's region. The
    members are placed largest first, so GROW_m is a multiple of 2^AW_m and
    GROW_m + r is GROW_m | r. Regions 4 KiB aligned; each memory's `base` is
    its image's offset in the vmem space. Updates `vmems` in place."""
    keys = {}
    for k, v in enumerate(vmems):
        # foldsim_vmem_group keeps one instance for a member's read and write
        # of a host cycle: an off-chip page column (a read of one instance's
        # page and a write of another's in one host cycle) has a controller
        # of its own, as has a memory with tagged requests (its tags are its own).
        keys.setdefault((v['class'], v['instances'], v['inst_width'], v['row_bytes'],
                         v['read_first'], k if v.get('pages') or v.get('tag_width') else -1), []).append(k)
    groups, offset = [], 0
    for ks in vmem_partition(vmems, list(keys.values()), choice, weights):
        first = vmems[ks[0]]
        grow = 0
        for k in sorted(ks, key=lambda k: -vmems[k]['row_width']):
            vmems[k]['group_row'] = grow
            grow += 1 << vmems[k]['row_width']
        # The controller's rows are whole bytes (a member's data is
        # zero-extended to them).
        dw = -(-max(vmems[k]['data_width'] for k in ks) // 8) * 8
        if len(ks) > 1 and any(vmems[k].get('tag_width') for k in ks):
            raise SystemExit('foldsim: a virtual memory with tagged requests shares a controller')
        g = {'members': ks, 'size': len(ks), 'class': first['class'],
             'inst_width': first['inst_width'], 'instances': first['instances'],
             'rows': grow, 'row_width': max(1, (grow - 1).bit_length()), 'data_width': dw,
             'mask_width': dw // 8 if any(vmems[k]['mask_width'] > 1 for k in ks) else 1,
             'read_first': first['read_first'], 'row_bytes': first['row_bytes'],
             'base': offset, 'bytes': grow * first['instances'] * first['row_bytes']}
        g['known_zero'], g['kz_shift'] = vmem_known_zero((1 << g['row_width']) * g['instances'], kz_bits)
        if first.get('tag_width'):
            g['tag_width'] = first['tag_width']
        # An HBM link stream's controller: no known-zero bits (as ungrouped).
        if first['class'].startswith(('__link', '__pages')):
            g['known_zero'], g['kz_shift'] = 0, 0
        for j, k in enumerate(ks):
            vmems[k].update(group=len(groups), group_member=j,
                            base=offset + vmems[k]['group_row'] * first['instances'] * first['row_bytes'])
        groups.append(g)
        offset += -(-g['bytes'] // 4096) * 4096
    return groups


def vmem_entries(vmems, sched):
    """Each virtual memory's entries a frame to its controller, from the schedule report: a class's memory its class's
    instances (a state pass a frame each, its read and write one entry); a tagged one (a vmem-rings image) twice its
    class's (the answers' writes and the prefetches); a page engine (`__pages<k>`) the larger of its reads and writes a
    frame (`page engine traffic`: a read and a write of a host cycle are one entry)."""
    inst = {m.group(1): int(m.group(2)) for m in re.finditer(r'^  (\S+) x(\d+)\b', sched, re.M)}
    traffic = {f'__pages{m.group(1)}': max(int(m.group(2)), int(m.group(3)))
               for m in re.finditer(r'page engine traffic (\d+): reads (\d+) writes (\d+)', sched)}
    out = []
    for v in vmems:
        n = inst.get(v['class'], v.get('instances', 1))
        out.append(traffic[v['class']] if v['class'] in traffic else (2 * n if v.get('tag_width') else n))
    return out


def vmem_pools(vmems, slrs, kz_bits=0, per=1, weights=None, entries=None, balance=False):
    """--vmem-group slr: the kernel's controllers, one per SLR group and read-during-write order
    (foldsim_vmem_pool: a request queue and per-member row descriptors in front of one controller), its members the
    virtual memories of every class in that group (`slrs`: each memory's group, -1 where none), whatever their
    instances, rows, data and mask widths, tags (a vmem-rings image's) and pages (an off-chip page column, whose read
    and write of a host cycle are two instances'). Member m's row r of instance i is the controller's row
    pool_base_m | (i << row_width_m) | r: a block of 2^(instance bits - tag bits + row bits) rows, the blocks placed
    largest first (so aligned); the controller's rows are the widest member's bytes. A pool of one memory is that
    memory's own controller. `per` (slr:K): at most K pools per SLR group and order, the memories given out largest
    load first to the least loaded (LPT; a memory's load its entries a frame, `entries` (vmem_entries), else its
    instances, times its row's 512-bit beats, times its weight, `weights` by port or memory name, else 1): a pool issues one entry a host cycle, so K pools take K times its members' traffic. Regions 4 KiB
    aligned; each memory's `base` is its block's offset in the vmem space. Updates `vmems` in place."""
    keys = {}
    for k, v in enumerate(vmems):
        keys.setdefault((slrs[k], v['read_first']), []).append(k)
    weights = weights or {}
    # (A memory's load is in AXI beats: each of its entries moves its own row's beats, ceil(data bits / 512) -- the
    # kernel's pool sends a member's request as its own burst -- and a controller's one master moves a beat a host
    # cycle, so beats, not entries, are what a pool's traffic costs.)
    beats = lambda k: max(1, -(-(-(-vmems[k]['data_width'] // 8) * 8) // 512))
    load = lambda k: (entries[k] if entries else vmems[k]['instances']) * beats(k) * float(
        weights.get(vmems[k]['port'], weights.get(vmems[k]['memory'], 1.0)))
    # (balance, slr:K~ / pool:K~: K pools for the busiest group and order, each other ceil(K x its load / the
    # busiest's): a lightly used order keeps one master, a busy one gets its share of K.)
    kload = {key: sum(load(k) for k in ks) for key, ks in keys.items()}
    top = max(kload.values(), default=0.0) or 1.0
    npools = lambda key: max(1, math.ceil(per * kload[key] / top - 1e-9)) if balance else per
    parts = {}
    for key, ks in keys.items():
        bins = [[0.0, []] for _ in range(min(npools(key), len(ks)))]
        for k in sorted(ks, key=lambda k: (-load(k), k)):
            b = min(bins, key=lambda b: b[0])
            b[0] += load(k)
            b[1].append(k)
        for i, (_, b) in enumerate(bins):
            parts[key + (i,)] = sorted(b)
    groups, offset = [], 0
    for (slr, rf, _), ks in sorted(parts.items(), key=lambda kv: kv[1][0]):
        if len(ks) == 1:
            v = vmems[ks[0]]
            dw = -(-v['data_width'] // 8) * 8
            g = {'members': ks, 'size': 1, 'class': v['class'], 'inst_width': v['inst_width'],
                 'instances': v['instances'], 'rows': 1 << v['row_width'], 'row_width': v['row_width'],
                 'data_width': dw, 'mask_width': dw // 8 if v['mask_width'] > 1 else 1, 'read_first': rf,
                 'row_bytes': v['row_bytes'], 'base': offset,
                 'bytes': (1 << v['row_width']) * v['instances'] * v['row_bytes'],
                 'known_zero': v['known_zero'], 'kz_shift': v['kz_shift']}
            if v.get('tag_width'):
                g['tag_width'] = v['tag_width']
            v.update(group=len(groups), group_member=0, group_row=0, base=offset)
        else:
            block = {k: vmems[k]['inst_width'] - vmems[k].get('tag_width', 0) + vmems[k]['row_width'] for k in ks}
            pbase, at = {}, 0
            for k in sorted(ks, key=lambda k: (-block[k], k)):
                pbase[k] = at
                at += 1 << block[k]
            rows = at
            dw = -(-max(vmems[k]['data_width'] for k in ks) // 8) * 8
            rb = max(vmems[k]['row_bytes'] for k in ks)
            g = {'members': ks, 'size': len(ks), 'class': 'pool', 'pool': True, 'slr_group': slr,
                 'classes': sorted({vmems[k]['class'] for k in ks}),
                 'inst_width': max(vmems[k]['inst_width'] for k in ks), 'instances': 1, 'rows': rows,
                 'row_width': max(1, (rows - 1).bit_length()), 'data_width': dw,
                 'mask_width': dw // 8 if any(vmems[k]['mask_width'] > 1 for k in ks) else 1, 'read_first': rf,
                 'row_bytes': rb, 'base': offset, 'bytes': rows * rb}
            g['known_zero'], g['kz_shift'] = vmem_known_zero(rows, kz_bits)
            for j, k in enumerate(ks):
                vmems[k].update(group=len(groups), group_member=j, group_row=0, pool_base=pbase[k],
                                base=offset + pbase[k] * rb)
        # (Its traffic, the beats a frame of its members by the estimate above: the kernel flow gives a controller
        # on direct HBM ports its lanes by it, foldsim_flow.py kernel-vh.)
        g['load_beats'] = round(sum(load(k) for k in ks), 3)
        # (Each member's requests and beats a request: rows rotate over the lanes, so a narrow member's beats spread.)
        g['load_members'] = [[round(load(k) / beats(k), 3), beats(k)] for k in ks]
        groups.append(g)
        offset += -(-g['bytes'] // 4096) * 4096
    return groups


def build_parser():
    # (`@FILE`: arguments read from FILE, one a line -- lists longer than one argument may be.)
    ap = argparse.ArgumentParser(description=__doc__.split('\n')[0], fromfile_prefix_chars='@')
    ap.add_argument('--manifest', default='', metavar='FILE',
                    help="the design's target manifest (foldsim_manifest.py): its options are "
                         "the defaults, each overridden by the command line's")
    ap.add_argument('--manifest-var', action='append', default=[], metavar='VAR=VALUE',
                    help="a ${VAR} of the manifest's strings (else the environment's)")
    ap.add_argument('--manifest-dump', action='store_true',
                    help='print the options, the manifest applied, as JSON and exit')
    ap.add_argument('--srcs', default='',
                    help='source list: +define+, +incdir+, -f/-F lists and files')
    ap.add_argument('--src', action='append', default=[], metavar='FILE',
                    help='a source file after the list\'s')
    ap.add_argument('--incdir', action='append', default=[], metavar='DIR',
                    help='an include directory after the list\'s')
    ap.add_argument('--define', action='append', default=[], metavar='MACRO[=VALUE]',
                    help='a define after the list\'s')
    ap.add_argument('--rewrite', action='append', default=[], type=json.loads,
                    metavar='{"file": F, "from": A, "to": B}',
                    help='before the import, the source F read from a copy (<out>/rewritten) with '
                         'every A replaced by B (A must occur): a construct the importer does not '
                         'lower, written as one it does, the design itself unchanged')
    # FOLDSIM_PROFILE, C1 (foldsim_events.py): events named in a tap file, and those the RTL marks itself.
    ap.add_argument('--events', default='', metavar='FILE',
                    help='FOLDSIM_PROFILE: count the events of the tap file FILE (TOML, foldsim_events.py) and those '
                         'of the RTL (nets and registers with the SV attribute foldsim_event, one-cycle covers) '
                         'out of band, folded with their classes (<out>/profile_events.json)')
    ap.add_argument('--profile-width', type=int, default=16, metavar='W',
                    help='FOLDSIM_PROFILE: the bits of an event\'s accumulator when the event names none (1 to '
                         '64; default 16): exact while the host samples it before it wraps twice')
    ap.add_argument('--profile-structural', default='', metavar='LIST',
                    help='FOLDSIM_PROFILE (C4): events every model has, no annotation: comma-separated of active '
                         '(cycles the instance\'s state changes), toggles (state bits that change, summed), '
                         'memports (per memory, ports that read / write a cycle), links (per output, cycles it '
                         'changes); on every model (foldsim-profile-structural)')
    ap.add_argument('--profile-trigger-window', type=int, default=8, metavar='W',
                    help='FOLDSIM_PROFILE (C7): a global trigger\'s window of target cycles (a power of two, 2 to 64): '
                         'how far an instance may run ahead of the slowest before its read of the gate is late '
                         '(counted, <trigger>_late)')
    ap.add_argument('--profile-trigger-latency', type=int, default=2, metavar='L',
                    help='FOLDSIM_PROFILE (C7): a global trigger counts in cycle T by the conditions of every instance '
                         'up to cycle T - L (default 2: the instances of a copy overlap a frame); an instance that '
                         'gets there first counts it in <trigger>_late')
    ap.add_argument('--profile-assert-stop', action='store_true',
                    help='FOLDSIM_PROFILE (C9): an assert or assume failing in any instance holds the simulator by '
                         'bubbles (needs --bubbles; its output prof_assert, sticky, and prof_hold) so that the host '
                         'can read its state; off: asserts are counted (failures, first failing target cycle) only')
    ap.add_argument('--profile-prints', action='store_true',
                    help='FOLDSIM_PROFILE (C9): each $display / $write / $fwrite in a procedure clocked on one posedge '
                         'a print record on the trace stream (C6: the arguments, at the target cycles the print runs '
                         'in; foldsim_trace.py prints formats the text); off: prints are dropped, as without --profile')
    ap.add_argument('--profile-toggles-chunk', type=int, default=0, metavar='N',
                    help='FOLDSIM_PROFILE (C4): toggles as one counter a chunk of N state bits (the host sums them: '
                         'foldsim_profile.py decode --groups): a popcount over N bits each instead of all, for models '
                         'whose single popcount deepens the logic; 0 (default): one counter')
    ap.add_argument('--top', default='')
    ap.add_argument('--out', default='')
    ap.add_argument('--circt-bin', default='')
    ap.add_argument('--foldsim-bin', default='')
    ap.add_argument('--max-unroll-trip-count', type=int, default=0, metavar='N',
                    help="circt-verilog's limit on the iterations of a process's loop it unrolls "
                         '(--max-unroll-trip-count); 0: its default (1024)')
    ap.add_argument('--max-generate-steps', type=int, default=0, metavar='N',
                    help="circt-verilog's (slang's) generate-loop step limit, which counts the "
                         'blocks of a loop times those of the loops around it; 0: its default')
    ap.add_argument('--region-loads', type=int, default=0,
                    help="split each threaded model's state into regions of at most this "
                         'many loads, each with its own thread index and edge (foldsim-fame5)')
    ap.add_argument('--registered-state', action='store_true',
                    help='read the thread state a host cycle ahead into registers and commit '
                         "a single thread's state by select (foldsim-fame5)")
    ap.add_argument('--commit-select', action='store_true',
                    help="commit a single thread's state by select (foldsim-fame5)")
    ap.add_argument('--state-stages', type=int, default=1,
                    help='with --registered-state: host cycles from a thread\'s edge to its '
                         'state\'s write in models of three threads or more (foldsim-fame5)')
    ap.add_argument('--staged-ram-writes', action='store_true',
                    help='with regions: write registered-read memories a host cycle late '
                         'too, forwarding to their reads (foldsim-fame5)')
    ap.add_argument('--pipeline-multipliers', action='store_true',
                    help='with --state-stages 2: state computed by a multiplier takes its '
                         'first stage at its inputs (foldsim-fame5)')
    ap.add_argument('--compact-staging', action='store_true',
                    help='with regions: staging located at its state, staged write '
                         'enables without preset (foldsim-fame5)')
    ap.add_argument('--fold-pipelines', action='store_true',
                    help='simulate fixed-latency pipelines by an unthreaded copy and a '
                         'per-thread store of their results (foldsim-fame5)')
    ap.add_argument('--idle-slots', action='store_true',
                    help='with --registered-state, picked in turn: idle host cycles in the '
                         'turns of models with too few threads, rather than forwarding '
                         'their writes to the read ahead (foldsim-fame5)')
    ap.add_argument('--pipeline-depth', type=int, default=0,
                    help='with --registered-state and --state-stages 2: split state cones '
                         'deeper than this many logic levels over two host cycles '
                         '(foldsim-fame5)')
    ap.add_argument('--memory-loads', type=int, default=0,
                    help='split token memories of more than this many loads by bits, '
                         'each piece with write registers of its own (foldsim-compose)')
    ap.add_argument('--channel-depth', type=int, default=2,
                    help='slots per producer thread of each channel (foldsim-compose)')
    ap.add_argument('--staged-tokens', action='store_true',
                    help='write each token into its slot a host cycle after it is taken, '
                         'forwarded to its readers until then (foldsim-compose)')
    ap.add_argument('--schedule', choices=('ready', 'in-turn'),
                    help='how each threaded model picks its next thread: the next whose '
                         'inputs are all there, or the next in turn (foldsim-compose). '
                         'Default: in turn with --registered-state, whose look-ahead pick '
                         'is a host cycle staler, ready otherwise')
    ap.add_argument('--domains', action='store_true',
                    help='emit the simulator as a tree of domains, one module per class '
                         'nested as the class tree (foldsim-compose)')
    ap.add_argument('--class-at', action='append', default=[], metavar='TAG@GLOB',
                    help='the instances whose path (instance names joined by ".") matches GLOB '
                         'are a class: one module per parameter set, TAG or TAG_<k>; repeatable, '
                         'the first match takes an instance; `inner:GLOB` only an instance with no '
                         'match below it; `nest:GLOB` a class whose own instances are searched too '
                         '(a class holding classes). A class `A+B` may name them')
    ap.add_argument('--class-auto', default='', metavar='N[:OPS[:deep]]',
                    help='the level\'s replicated instances as classes: each group of at least N instances '
                         'a generate loop makes of one module outside every class (paths equal but for their '
                         'indices), of at least OPS operations (default 40) with no class below it, becomes a '
                         'class autoK (an --class-at of its paths), outermost first; one report line a group. '
                         ':deep takes groups holding classes too (as nest: classes, which hold them)')
    ap.add_argument('--absorb-exclusive', default='', metavar='CLASS,...',
                    help="for these classes (globs), a model input whose logic in the parent is "
                         "over the absorb limit takes the part of it that reaches that input "
                         "alone, the rest as inputs: a per-port select in front of a per-port "
                         "class is then one copy in the class (foldsim-extract-models "
                         "absorb-exclusive)")
    ap.add_argument('--direct-outputs', action='store_true',
                    help='an output of a module that only wires out its classes\' outputs, its inputs and constants (a '
                         'port bundle of a child passed straight out of the top) is wired so in the netlist, not passed '
                         'through the module\'s own model (foldsim-extract-models direct-outputs)')
    ap.add_argument('--outline-scopes', default='', metavar='MODULE:PREFIX=NAME,...',
                    help='a generate loop of a flat module (its registers named PREFIX<i>.): each iteration, with the '
                         'logic that feeds it alone, an instance of a new module NAME, folded as a class '
                         '(foldsim-outline-scopes; the iterations must be the same logic)')
    ap.add_argument('--split-array-registers', default='', metavar='MODULE,...',
                    help='in these modules, an array register read only at constant indices becomes a register '
                         'per element (foldsim-split-array-registers), so that --absorb-registers can move one '
                         'element\'s state with the logic that reads it alone (a switch\'s per-output snapshot)')
    ap.add_argument('--absorb-registers', action='store_true',
                    help="with --absorb-exclusive: the logic a model input alone reads may pass "
                         "through registers (a per-port pipeline register and the select in front "
                         "of it), which move into the model as its state (foldsim-extract-models "
                         "absorb-registers)")
    ap.add_argument('--absorb-register-logic', type=int, default=0, metavar='N',
                    help='with --absorb-registers: the most ops a model input\'s logic through '
                         'registers may take (default: the absorb limit, %d)' % ABSORB_LOGIC)
    ap.add_argument('--nest', action='store_true',
                    help="fold nested classes recursively: each class's threads numbered so "
                         "that a thread and its parent's are current together (foldsim-compose); with "
                         "--static, instances numbered by their parents' and the slot tables "
                         "driven by a sequencer tree along the class tree (foldsim-fold-static)")
    ap.add_argument('--nest-skew', type=int, default=-1,
                    help='with --nest: host cycles a thread is current after its parent\'s '
                         '(default: a hop of the channels between them)')
    ap.add_argument('--commit-enable', action='store_true',
                    help='with --registered-state and --commit-select: one-thread models take '
                         'every other host cycle and commit by clock enable, without a select '
                         'per bit (foldsim-compose)')
    ap.add_argument('--block-state-depth', type=int, default=0,
                    help='with --registered-state: thread state of models of at least this '
                         'many threads asks for block RAM (foldsim-compose)')
    ap.add_argument('--banked-tokens', action='store_true',
                    help="keep slots read per thread from several producers in memories "
                         "(foldsim-compose)")
    ap.add_argument('--nest-control', choices=('local', 'wired', 'counters'), default='local',
                    help="with --nest: the control tree's turns counted by each class from the "
                         "position the tree plans (local), brought by the parents' controllers "
                         "(wired), or each class's own counter on a rotated numbering "
                         "(counters) (foldsim-compose)")
    ap.add_argument('--nest-offsets', default='',
                    help='with --nest: <model>:<cycles>,...: models current this many host '
                         'cycles after the nested order (foldsim-compose)')
    ap.add_argument('--two-cycle-links', action='store_true',
                    help='with --static: no forwarding into link reads (a reader two host cycles after its producer)')
    ap.add_argument('--serial-frames', action='store_true',
                    help='with --static: decide the next frame only after every output of this one is pushed')
    ap.add_argument('--min-ii', type=int, default=0, metavar='N',
                    help='with --static --modulo: the shortest frame in host cycles (foldsim-fold-static '
                         'min-ii); positions past the schedule\'s own stay idle, a longer prefetch distance')
    ap.add_argument('--affine-auto-bits', type=int, default=None, metavar='BITS',
                    help='with --affine-auto: only classes whose undecoded slot rows hold at least BITS bits '
                         '(foldsim-fold-static affine-auto-bits, default 262144)')
    ap.add_argument('--affine-auto-segments', type=int, default=None, metavar='K',
                    help='with --affine-auto: classes whose own slot rows need more than K segments are made '
                         'affine (foldsim-fold-static affine-auto-segments; default: --slot-segments)')
    ap.add_argument('--affine-stride', choices=['pow2', 'exact'], default=None,
                    help='with --affine-slots / --affine-auto: each group\'s stride rounded up to a power of two '
                         '(pow2, the default) or exact (its resource\'s group count or its spacing; runs of '
                         'other strides decode with the position counters) (foldsim-fold-static affine-stride)')
    ap.add_argument('--affine-auto', action='store_true',
                    help='with --static --modulo --slot-segments: only the classes whose slot rows do not decode '
                         'placed affine, the frame scheduled again (foldsim-fold-static affine-auto)')
    ap.add_argument('--affine-slots', action='store_true',
                    help='with --static --modulo: each copy\'s passes of a kind placed as one affine run over its '
                         'instances (foldsim-fold-static affine-slots): slot tables of a segment a pass')
    ap.add_argument('--slot-table-compose', action='store_true',
                    help='with --slot-segments: a table read at a position table\'s value that does not decode is '
                         'read through the inner table\'s position (composed rows) (foldsim-fold-static '
                         'slot-table-compose)')
    ap.add_argument('--pp-sync-banks', type=int, default=0, metavar='ROWS',
                    help='with --state-in-ram-pp: a combinational read of a memory of more than ROWS threaded rows '
                         'is banked and registered from its registers\' next values (same data; Beacon) '
                         '(foldsim-fold-static pp-sync-banks)')
    ap.add_argument('--slot-ahead', type=int, default=0, metavar='K',
                    help='with --slot-segments: position tables read through a class\'s pass sequence, and '
                         'position tables decoded in K segments or more, from registers beside the position '
                         'registers loaded a host cycle ahead (same values; Beacon) (foldsim-fold-static '
                         'slot-ahead)')
    ap.add_argument('--slot-column-affine', action='store_true',
                    help='with --slot-segments: instance tables the segments do not decode cut into column-affine '
                         'pieces (a period\'s rows plus a few slopes times the quotient, by a constant division) '
                         '(foldsim-fold-static slot-column-affine)')
    ap.add_argument('--slot-segments', type=int, default=0, metavar='K',
                    help='with --static: slot tables of at most K affine segments as decoders of the position or '
                         'instance (a size independent of II and N), not constant arrays (foldsim-fold-static '
                         'slot-segments)')
    ap.add_argument('--csf-ready-copies', default='', metavar='MODEL:K,...',
                    help='with --static and --csf-ready-cones: each model\'s ready cone (its late outputs of '
                         'logic alone) as a model of its own, MODEL_rc, of K copies (the ready lanes) '
                         '(foldsim-fold-static csf-ready-copies)')
    ap.add_argument('--csf-ready-cones', action='store_true',
                    help='with --csf-ready-copies: build the lanes (foldsim-fold-static csf-ready-cones); '
                         'without it csf-ready-copies is schedule only')
    ap.add_argument('--ready-choice', default='', metavar='[split:]CLASS,...',
                    help='with --static: the classes that get a ready pass, given instead of searched '
                         '(foldsim-fold-static ready-choice; "split:" first when ready outputs are split by '
                         'level): a schedule found before, rebuilt without the search. '
                         'ready_choice.py <schedule.txt> prints it from a report')
    ap.add_argument('--modulo', action='store_true',
                    help='with --static: overlap consecutive frames, a slot past the frame running in '
                         'the next frame\'s, when that frame is shorter')
    ap.add_argument('--modulo-linear', type=int, metavar='N',
                    help='with --modulo: the periods tried one at a time from the lower bound before '
                         'the search skips ahead (foldsim-fold-static modulo-linear; default 16)')
    ap.add_argument('--spec-groups', default='', metavar='OUT=VALID:IN:...,...',
                    help='with --static: inputs the environment offers for either value of a one-bit select '
                         'output (foldsim-fold-static spec-groups; --axi-spec derives them for AXI4 ports)')
    ap.add_argument('--axi-spec', nargs='?', type=int, const=1, default=0, choices=(1, 2),
                    metavar='DEPTH',
                    help="with --static: each AXI4 port's R and AR ready are offered by the "
                         "memory endpoint for either fire of R in the cycle before, and taken "
                         "with the simulator's own R fire (the kernel's FOLDSIM_MEM_SPEC); "
                         "--axi-spec=2: for the fires of the two cycles before, AW's and W's "
                         "ready too")
    ap.add_argument('--env-sinks', default='',
                    help='with --static: outputs of the top no endpoint token depends on, comma '
                         'separated: they close no round trip through the environment')
    ap.add_argument('--interleave-copies', action='store_true',
                    help='with --static: a copy takes every k-th instance, not a contiguous range')
    ap.add_argument('--short-lead', action='store_true',
                    help='with --static: decide a frame three host cycles before its first slot, '
                         'not four (the slot tables read the decided position combinationally)')
    ap.add_argument('--ready-ahead', action='store_true',
                    help='with --static and virtual memories: the pending-read bits the frame decision waits '
                         'on read a host cycle ahead into registers (the decision an AND of registers), each '
                         'class\'s bubble register kept apart; the same values (fold-static ready-ahead)')
    ap.add_argument('--room-ahead-and-groups', action='store_true',
                    help='with --room-ahead-and and SLR groups: a room register a group (vroom_and_s<g>) of the '
                         'controllers whose answers it reads, built there; the same values '
                         '(fold-static room-ahead-and-groups)')
    ap.add_argument('--ring-cands-home', action='store_true',
                    help='with shared vmem ring images and SLR groups: each image grant candidate register in its '
                         'ring\'s group; the same values (fold-static ring-cands-home)')
    ap.add_argument('--lookahead-step-regs', action='store_true',
                    help='each lookahead register\'s step within the frame from a lookahead register of its own, not '
                         'a table of the position: a readiness term\'s lead starts at registers (fold-static '
                         'lookahead-step-regs)')
    ap.add_argument('--last-ahead', action='store_true',
                    help='with vmem rings and lookahead tables: a ring skip term\'s frame-last compare from a register '
                         '(its next a select of constants and a lookahead register): a readiness term\'s lead no '
                         'longer starts at the position\'s increment; the same values (fold-static last-ahead)')
    ap.add_argument('--link-live-last', action='store_true',
                    help='a link read of several sources, one read this host cycle (from an instance output): the '
                         'choice an AND-OR by registered compares, not the select tree; the same values (fold-static '
                         'link-live-last)')
    ap.add_argument('--link-live-defer', action='store_true',
                    help='a link read of several sources: each source\'s write scheduled a host cycle further ahead '
                         'of the read than forwarding needs (same SLR group), so none is forwarded from an instance '
                         'output into the select; the schedule may move, the same values (fold-static '
                         'link-live-defer)')
    ap.add_argument('--end-ahead', action='store_true',
                    help='the lookahead registers\' frame end from a register of its own, not the position\'s '
                         'compares; the same values (fold-static end-ahead)')
    ap.add_argument('--ring-landed-split', action='store_true',
                    help='with vmem ring class control: a readiness term per ring (its landed bit at the entry), '
                         'not the rings\' landed bits ANDed; the same values (fold-static ring-landed-split)')
    ap.add_argument('--pp-write-reg', action='store_true',
                    help='state-in-ram-pp: on-chip column writes registered a host cycle (needs II >= 4; fold-static '
                         'pp-write-reg)')
    ap.add_argument('--ready-ahead-terms', action='store_true',
                    help='with --static and virtual memories: each readiness term of the frame decision whose '
                         'logic reads only registers (a vmem ring use\'s landed bit, a pending term) computed a '
                         'host cycle ahead into a register in the SLR group it is built in, so what crosses into '
                         'other groups\' decision is a register; the same values (fold-static ready-ahead-terms)')
    ap.add_argument('--ready-ahead-split', action='store_true',
                    help='with --ready-ahead-terms: each term register split by the decision\'s late values (advance, go) '
                         'into a register a cofactor, read as a select by the late values registered: no term '
                         'register\'s next reads them; the same values (fold-static ready-ahead-split)')
    ap.add_argument('--ready-ahead-terms-per', type=int, default=1,
                    help='with --ready-ahead-terms: at most this many terms of one group a register (ANDed)')
    ap.add_argument('--go-partials', action='store_true',
                    help='the frame\'s start (go: every input token and output room), with or without virtual memories, '
                         'retimed into partials alike, a register a source group (foldsim-fold-static '
                         'go-partials; the same values): 11-19, the folded outputs\' room terms of '
                         'v16kjGsPA crossed SLR1 into every group\'s go through 4 + 6-8 LUT levels')
    ap.add_argument('--advance-partials', action='store_true',
                    help='with --static: the frame decision\'s AND retimed over its terms\' registers: the '
                         'terms of each source SLR group a host cycle ahead, ANDed into one register there '
                         '(the partial), replicated into each group that reads it; every group\'s advance '
                         'one AND of its own registers. Exact (no host cycle moves); the pending terms need '
                         '--ready-ahead to be registers (fold-static advance-partials)')
    ap.add_argument('--advance-partials-at', choices=['source', 'reader'],
                    help='with --advance-partials and SLR groups: the replica of a partial another group reads '
                         'beside the partial (source, default) or in the reading group (reader)')
    ap.add_argument('--advance-partials-terms', type=int, metavar='N',
                    help='with --advance-partials: at most N terms a partial (a group\'s terms over as many '
                         'partials as that takes; default one partial a group)')
    ap.add_argument('--advance-partials-plain', action='store_true',
                    help='with --advance-partials: a partial\'s next value the plain AND of its terms, not a '
                         'select by advance and go of their cofactors\' ANDs')
    ap.add_argument('--room-ahead', action='store_true',
                    help='with --static and virtual memories: each controller\'s room term of the frame decision '
                         'registered (free a host cycle before, two entries more); exact, may add host cycles '
                         'near a full controller (fold-static room-ahead)')
    ap.add_argument('--room-ahead-and', action='store_true',
                    help='with --room-ahead: the controllers\' room compares ANDed and registered once (vroom_and), '
                         'not a register each: the same values, the decision one register past them '
                         '(fold-static room-ahead-and)')
    ap.add_argument('--room-regions', action='store_true',
                    help='with --room-ahead: each controller\'s free count through two register stages, as an '
                         'environment input under --slr-group-env (the first in the level, kept whole; the second '
                         'replicated into each SLR group that reads it), the room compare after them; the term then '
                         'asks for six entries more (fold-static room-regions)')
    ap.add_argument('--runtime-latencies', default='', metavar='MODEL:K:MIN,...',
                    help='with --static: folded pipelines (fold<K> of MODEL) whose latency is a run-time '
                         'input of the simulator (latency_<model>_fold<K>), from MIN to the design\'s '
                         '(foldsim-fold-static runtime-latencies)')
    ap.add_argument('--runtime-chains', default='', metavar='MODEL:C:MIN,...',
                    help='with --static: reset shift chains (group C of MODEL) whose depth is a run-time '
                         'input of the simulator (latency_<model>_chain<C>), from MIN to the design\'s '
                         '(foldsim-fold-static runtime-chains)')
    ap.add_argument('--runtime-inputs', default='', metavar='MODEL:INPUT[=PORT][@KEY=VALUE/...],...',
                    help='with --static: model inputs tied to a constant in the design that an input PORT of '
                         'the simulator feeds instead, held from before the target\'s reset: its value, or '
                         'with a list the key (a parameter\'s value) whose listed value the input takes '
                         '(foldsim-fold-static runtime-inputs)')
    ap.add_argument('--runtime-sizes', default='', metavar='MODEL[+MODEL...]:PARAM=VALUE:V=MODELS.MLIR,...',
                    help='with --static: MODEL as one model for several values of the size parameter PARAM '
                         '(a depth, a number of entries): this design\'s (at VALUE, as --define sets it) and '
                         'those of the other values V, each from the models `--models-only` wrote at it. The '
                         'constants that follow the parameter become run-time inputs, fed from the '
                         'simulator\'s input param_<PARAM> (foldsim-generalize-sizes; <out>/sizes_<MODEL>.json). '
                         'Every value is checked before anything is scheduled or built: the generalized model '
                         'with its constants bound must be the model the design elaborates there, or the build '
                         'is refused with what differs (<out>/sizes)')
    ap.add_argument('--runtime-sizes-extra', default='', metavar='MODEL:V:INPUT=NUMBER,...',
                    help='with --runtime-sizes: more values V of the parameter, each with the number every '
                         'run-time input of MODEL takes there (foldsim-generalize-sizes extra): values without '
                         'an elaboration of the same logic to generalize from. Each is checked against the '
                         'design elaborated here with --define PARAM=V')
    ap.add_argument('--runtime-sizes-checked', default='', metavar='V,...',
                    help='with --runtime-sizes-extra: values its caller checked otherwise (foldscout: a '
                         "count's point with one lane, checked by what it computes), not elaborated here")
    ap.add_argument('--runtime-sizes-shown', action='store_true', help=argparse.SUPPRESS)
    ap.add_argument('--runtime-widths', action='store_true',
                    help='with --runtime-sizes: the models generalized with run-time widths '
                         '(foldsim-generalize-sizes select: arrays packed into words, values of another '
                         'shape at a place in classes selected by a run-time flag); each value checked '
                         'against its own models packed alike')
    ap.add_argument('--runtime-sizes-ports', default='', metavar='MODEL:V:PORT=NAME,...',
                    help='with --runtime-sizes: ports of MODEL that have another name in the models of '
                         'value V (foldsim-generalize-sizes ports): the model of a netlist that holds '
                         'counted instances names its ports for them, which a count moves. PORT=NAME!: '
                         'an output to an instance that the count leaves out at V (no port of the design '
                         'there: taken as NAME for the one model, and not compared at V). PORT alone (with '
                         '--runtime-widths): a port the models of V do not have (a lane\'s port that the count '
                         'leaves out there): gated off at V, and refused where the model bound at V reads it')
    ap.add_argument('--runtime-sizes-fit', action='store_true',
                    help='with --runtime-sizes and --runtime-widths: the models\' ports have other bits at '
                         'another value (a size alone, no count beside it): the check of each value brings '
                         'the bound model to the ports of that value\'s design (foldsim-fit-ports)')
    ap.add_argument('--runtime-sizes-widen', default='', metavar='MODULE:PORT=BITS,...',
                    help='with --runtime-sizes and --runtime-widths: ports that have more bits at another '
                         'value than at this one, the largest (a width that falls as the parameter grows), '
                         'and the most bits of each: every port on its link is given them '
                         '(foldsim-widen-ports) before the models are generalized, so that the one simulator '
                         'has the widest link. foldscout passes it, from each value\'s design.')
    ap.add_argument('--runtime-instance-inputs', default='', metavar='MODEL:INPUT=PORT:CONSTANT@KEY=VALUE/...,...',
                    help='inputs of MODEL that the netlist ties to a constant of each instance, and to another '
                         'at another value of a parameter (foldsim-map-input): the instances tied to CONSTANT '
                         'read VALUE at the parameter\'s value KEY, which the simulator\'s input PORT carries. '
                         'One entry a constant; the same keys in every entry, the built value\'s first. '
                         'foldscout passes it, having checked each value on the design elaborated there.')
    ap.add_argument('--runtime-enables', default='', metavar='PARAM=VALUE:V=FLAT.MLIR,...',
                    help='with --static: the design at every listed value of the enable PARAM (a parameter '
                         'that flips a generate condition: a unit present or absent, another body, other '
                         'ports) in one simulator, the value a run-time input param_<PARAM>: this design (at '
                         'VALUE, as --define sets it) and those of the other values V, each the flat.mlir a '
                         'run of the same options with --alternative-of PARAM wrote at it. Modules the same '
                         'at every value stay one; the others are built for every value, the selected one\'s '
                         'outputs read (foldsim-union-alternatives; <out>/enables.json). Every value is '
                         'checked before anything is scheduled or built: the united design at that value '
                         'must be the design elaborated there, or the build is refused with what differs '
                         '(<out>/enables)')
    ap.add_argument('--runtime-enables-follow', default='', metavar='ENABLES.JSON',
                    help='FoldScout, with --runtime-enables beside a count: the union report (enables.json) of '
                         'the count\'s largest value; each module united there is united here, each split there '
                         'split so here, so that the united design at every value of the count is the largest\'s '
                         'with instances left out (foldscout passes it)')
    ap.add_argument('--multi-schedule', action='store_true',
                    help='FOLDSCOUT_MULTISCHED (separate schedules for run-time enables; a foldsim built with cmake '
                         '-DFOLDSCOUT_MULTISCHED=ON): with --runtime-enables, each value of the enable scheduled on '
                         'its own, its own frame, in the one simulator: the fold once a value '
                         '(foldsim-fold-static enable-schedule), from the same united models, then the '
                         'values\' simulators united (foldsim-union-schedules): the copies one, each value\'s '
                         'sequencer and links, the selected value\'s outputs (<out>/schedule_<PARAM>_<V>.txt)')
    ap.add_argument('--reserve-values', default='', metavar='V,..',
                    help='FOLDSCOUT_PR, with --reconfigurable: values of the enable no backend has yet, listed in '
                         'the static part\'s key table and guard all the same, so that a backend made later for one '
                         'of them is built as a region of THIS static part (--static-part); the simulator holds no '
                         'frame at such a value until a region of it is loaded (the guard)')
    ap.add_argument('--static-part', default='', metavar='OUT',
                    help='FOLDSCOUT_PR, with --reconfigurable: the output directory of an earlier build whose static '
                         'part stays on the FPGA; this build (its values and --reserve-values making the same key '
                         'table) is refused unless its static part is that one, bit for bit; then each of its '
                         'regions fits the old static part, beside the regions built with it')
    ap.add_argument('--reconfigurable', default='', metavar='CLASS',
                    help='FOLDSCOUT_PR (a class\'s backends as reconfigurable regions; a foldsim built with '
                         'cmake -DFOLDSCOUT_PR=ON): with --runtime-enables whose values are implementations '
                         'of the class CLASS of one interface (its backends: --class-backends, or one module of '
                         'other bodies), the simulator is built once as the union, then cut at the class\'s copy: '
                         '<out>/foldsim_sim.sv is the part that stays on the FPGA for every backend (the copy '
                         'module external), <out>/regions/<CLASS>/<PARAM>_<V>/<CLASS>_static.sv the copy of each '
                         'backend alone (the union\'s with the value fixed), all of the same ports and timing '
                         '(<out>/reconfig.json). While the loaded region is not the backend param_<PARAM> holds, '
                         'no frame starts and param_<PARAM>_unlisted is high')
    ap.add_argument('--class-backends', default='', metavar='CLASS=MODULE,...',
                    help='FoldScout, with --runtime-enables (and --alternative-of): the modules MODULE are '
                         'implementations of the class CLASS (the same ports and widths), elaborated in its '
                         'place at some values of the enable: each is renamed CLASS before the union, so the '
                         'values\' bodies are one class; a module whose ports differ from CLASS\'s is refused '
                         'by name')
    ap.add_argument('--key-schedules', default='', metavar='PORT=K/K..[;PORT=K/..]|...',
                    help='FOLDSCOUT_MULTISCHED (a build switch, cmake -DFOLDSCOUT_MULTISCHED=ON: a shorter frame at some keys for the logic of one '
                         'more sequencer and set of links a group): a schedule of its own for each group of a '
                         'run-time port\'s keys given (groups apart by |; a group lists the keys of the port that '
                         'selects first, then of any other port whose keys go with them). Each group is folded with '
                         'foldsim-fold-static schedule-keys -- late outputs as the group\'s keys make them, a count '
                         'listed on the port at the group\'s counts alone, the instances they leave out kept in their '
                         'copies and laid out of the frame -- and the groups\' simulators are united '
                         '(foldsim-union-schedules select), the group taken from the port\'s key')
    ap.add_argument('--enable-fixed', default='', metavar='K,...',
                    help='FoldScout, with --runtime-enables and --multi-schedule: the keys of the enable whose '
                         'design is a fixed one (foldscout\'s alternatives of a count, <NAME>_ALT): their schedules '
                         'take no run-time count -- every instance of the value is its design\'s')
    ap.add_argument('--alternative-of', default='', metavar='PARAM',
                    help='this run elaborates one value of the enable PARAM (--runtime-enables): a class '
                         'that the design does not have at this value is left out of it')
    ap.add_argument('--models-only', action='store_true',
                    help='with --static: stop once the netlist and its models are cut and optimized '
                         '(<out>/models.mlir), before the fold (foldsim_scout.py compares a design\'s '
                         'models at two values of a parameter)')
    ap.add_argument('--models', default='', metavar='MODELS.MLIR',
                    help='with --static: fold this netlist and its models (as --models-only writes them, '
                         'edited or written by hand) instead of the ones cut from the sources, which still '
                         'name the design (its checks, the snapshot map\'s names): a form of the fold no '
                         'design reaches through the front end, reached in a test')
    ap.add_argument('--runtime-counts', default='', metavar='MODEL:MIN[=PORT@KEY=COUNT/...],...',
                    help='with --static: models whose instance count is a run-time input of the '
                         'simulator (count_<model>), from MIN to the design\'s instances of it; the '
                         'simulator then matches the design built with that many; or, listed, the '
                         'count for each key that the simulator\'s input PORT carries (a parameter\'s '
                         'value, as the run-time inputs of --runtime-sizes follow it). Copies of the model '
                         '(--copies) are taken; with --nest, the count of a model under a class of '
                         'several instances is of each parent\'s children (foldsim-fold-static '
                         'runtime-counts)')
    ap.add_argument('--profile', action='store_true',
                    help='with --static (FOLDSIM_PROFILE): build the observers\' taps and their drain. '
                         'Observers (counters of events and other state the target cannot read: registers '
                         'named foldsim_obs_<kind>__<label>, which an events file, structural events or '
                         'lifted counters make) are folded with their class; the simulator samples every '
                         'instance at the target cycles its inputs prof_mask / prof_phase / prof_enable '
                         'name and moves the rows onto a stream of 64-bit words (prof_valid / prof_ready / '
                         'prof_bits) that never holds the target back; <out>/foldsim_sim.json `profile` '
                         'lists the sources (foldsim_profile.py decodes the stream)')
    ap.add_argument('--lift-counters', choices=['dead', 'watch', 'cut'],
                    help='with --profile: the design\'s own counters, found by structure (a register whose next '
                         'value is itself plus or minus something, under its reset, clear and enable), are '
                         'read out of band. A dead one (nothing of the target reads it; it is removed '
                         'otherwise) is kept as an observer of kind cnt (`dead`). With `watch`, also every live one '
                         'whose value the target only selects (a counter read through a status register): '
                         'it stays the target\'s register and is sampled in place, at no state of its own. '
                         'With `cut`, such a counter\'s readout is cut instead (the target reads zero there: a '
                         'trade-off of the user\'s) and the counter is lifted as a dead one, so it leaves the '
                         'links; refused by name when a count depends on a readout '
                         '(foldsim-lift-counters)')
    ap.add_argument('--split-counters', metavar='MODULE.REG[:instead],...',
                    help='with --profile: each named counter whose increment sums events of several child '
                         'instances (a perf counter adding each core\'s or bank\'s event bit) gets a counter per '
                         'child as well (`:instead`: in its place, the counter itself not lifted): an observer of '
                         'kind cnt labelled <reg>_<child>, in the module, counting exactly that child\'s share '
                         '(the counter\'s reset, clear and enable; its width, wrapping as it does). A term is a '
                         'child\'s when its logic reads the ports of that one instance (a child that is a class, '
                         'so its ports are kept). Refused by name where the split is not exact: no counter of '
                         'that shape (set or loaded with a value other than zero, written by software, '
                         'saturating or wrapping at a bound of its own, counting down), a term of no child, a '
                         'term two children share, a term through a memory (foldsim-lift-counters split). '
                         'refgen\'s reference of a child\'s counter: --split-ref')
    ap.add_argument('--profile-stall', action='store_true',
                    help='with --profile and --bubbles: an exact profile whatever the stream\'s rate. The '
                         'simulator never drops a row: its output prof_hold asks for bubbles while a sample '
                         'queue is nearly full, and the kernel (or bench) holds `advance` low while it is '
                         'high. The target is slowed by exactly the bubbles the profile needs; without the '
                         'switch it is never slowed and full queues drop rows (counted)')
    ap.add_argument('--hold-at', action='store_true',
                    help='with --profile and --bubbles (C10): the simulator holds itself after a target cycle the '
                         'host sets (inputs hold_at_enable, hold_at_cycle; outputs hold_at_held, hold_at_frames: the '
                         'frames started), by prof_hold (the kernel holds `advance` low while it is high), raised '
                         'only at a frame\'s boundary: held, exactly that many target cycles have been taken. The '
                         'kernel\'s registers PROF_HOLD_* (foldsim_regs.h). Without it the simulator is unchanged')
    ap.add_argument('--profile-ring', action='store_true',
                    help='with --profile: the kernel also writes the profile stream (counter rows, trace '
                         'records) to a ring in device memory, on a master of its own, for the host to read by '
                         'DMA (registers PROF_RING_*, foldsim_prof.h); without it the host pops words by MMIO '
                         'only. The simulator is the same')
    ap.add_argument('--trace-depth', type=int, metavar='N',
                    help='with --profile, for a design that marks trace records (C6): the entries each '
                         'record\'s queue of a copy holds (a power of two; default 64). Without '
                         '--profile-stall a full queue drops the record, and the next entry of that source says '
                         'so (foldsim_trace.py refuses to date records after a loss)')
    ap.add_argument('--profile-spare', default='', metavar='BITS',
                    help='FOLDSCOUT_PR spare lanes, with --profile, --reconfigurable CLASS and --reserve-values: the '
                         'class\'s row of observers ends in BITS zero bits (the JSON\'s spare): a backend made later '
                         '(--static-part) keeps every field of this row where it is and puts observers of its own '
                         'there (refused by name beyond them; decode a region\'s stream with the JSON of the build '
                         'that made it: two later builds against one static part each lay out their own observers in '
                         'the spare). Costs BITS more on the cut between the static part '
                         'and the region, in each drain queue entry and in the stream')
    ap.add_argument('--profile-static-tick', action='store_true',
                    help='FOLDSCOUT_PR pin cut, with --profile and --reconfigurable CLASS: the class\'s profile tap '
                         'gives its row alone; the state pass\'s valid, its instance and each instance\'s target '
                         'cycle (obs_valid, obs_inst, obs_tick) are kept in the static part, which sees the passes '
                         '(the copy\'s state3/inst3), so they no longer cross the cut (1 + log2(instances) + 16 '
                         'pins less with the default tick). The stream is the same. The static part keeps a store of '
                         'the target cycles, an entry an instance; every region and the static part are built with it '
                         'or all without (--static-part refuses a mix by name). Refused by name for a class whose '
                         'state passes are not the slot\'s (paged, PP, rings, pass split, idle skip)')
    ap.add_argument('--profile-row-store', action='append', metavar='GLOB[:block|ultra]',
                    help='with --profile: the classes (globs on the model\'s name) whose observers are kept in one '
                         'row an instance of one memory, block RAM unless ultra is given, written whole at each '
                         'state pass, instead of a store each (for a class of many instances: one RAM row in place '
                         'of a distributed-RAM store per observer). Needs the class\'s state gap of 4 (refused by '
                         'name otherwise). Repeatable')
    ap.add_argument('--profile-row-read', action='store_true',
                    help='with --profile and --bubbles: no queue of each copy\'s sampled rows (its memory saved). At each '
                         'sampled frame\'s boundary the simulator holds itself (prof_hold) while every instance\'s row is '
                         'read out of the observers\' own stores into a queue of two entries: about threads x (1 + the '
                         'row\'s 64-bit words) host cycles of hold a sample, plus the passes in flight. The frame is '
                         'unchanged; off by default')
    ap.add_argument('--trace-compact', action='store_true',
                    help='with --profile, for a design that marks trace records (C6c): a source\'s records in '
                         'batches (stream kind 7), bit-packed after one header that holds the first one\'s target '
                         'cycle and instance, each later one\'s a difference to the one before (--trace-delta-bits); '
                         'a batch ends at a loss, a difference that does not fit, an empty queue or --trace-batch '
                         'records. A source whose record has more than 61 bits keeps the full form (kind 2). '
                         'Lossless: foldsim_trace.py decodes either to the same records. Without it the stream is '
                         'v1\'s')
    ap.add_argument('--trace-batch', type=int, metavar='N',
                    help='with --trace-compact: the most records a batch (1 to 255; default 16): longer batches '
                         'spend fewer header bits, shorter ones give the other sources the stream sooner')
    ap.add_argument('--trace-delta-bits', type=int, metavar='D',
                    help='with --trace-compact: the bits of a record\'s difference to the one before (signed, '
                         'in units of an instance of a target cycle; default 8): fewer pack tighter, more start '
                         'fewer batches')
    ap.add_argument('--profile-self', action='store_true',
                    help='with --profile: the simulator\'s own host cycles by cause (a position of a frame, '
                         'idle for an input\'s token or for an output\'s room, a bubble), one more record '
                         'of the profile stream at the start of each sampled frame (foldsim-fold-static '
                         'profile-self). With --multi-schedule or --key-schedules (FOLDSCOUT_MULTISCHED) the '
                         'record says its schedule and each schedule is accounted with its own frame, copies and '
                         'configurations (the JSON\'s profile.self.schedules); a run\'s stream is one key\'s')
    ap.add_argument('--no-profile-check', action='store_true', help=argparse.SUPPRESS)
    ap.add_argument('--profile-tick-bits', type=int, default=16, metavar='N',
                    help='with --profile: the bits of each model\'s target-cycle counter (1 to 20): two '
                         'samples are at most 2^N target cycles apart (default 16)')
    ap.add_argument('--bubbles', action='store_true',
                    help='with --static: an input `advance`; a host cycle it is low puts an idle '
                         'slot in the frame (for slots that wait on data, e.g. memories off-chip)')
    ap.add_argument('--virtual-memories', metavar='REGEX',
                    help='with --static: keep the registered-read memories whose names (or '
                         '<class model>:<name>) match outside the simulator, behind the kernel\'s '
                         'foldsim_vmem controllers (HBM); a slot whose read is not back waits in a bubble')
    ap.add_argument('--vmem-cache-rows', metavar='N|auto',
                    help="with --virtual-memories: each memory's host-cache lines in the kernel "
                         "(foldsim_sim.vh FOLDSIM_VMEM_<k>_CACHE_ROWS): N (0: none, else a power "
                         "of two), or `auto`: a sixteenth of the memory's rows, at least 256, "
                         "within --vmem-cache-budget; never more than the memory's rows. "
                         "Absent: the kernel's default (FOLDSIM_VMEM_CACHE_ROWS)")
    ap.add_argument('--vmem-merge-lanes', action='store_true',
                    help='with --virtual-memories: the arrays a front end split from one target RAM '
                         '(byte lanes, ways: the same read address and enable, the same write '
                         'address) are one virtual memory, each lane its own bytes of the row')
    ap.add_argument('--vmem-auto-instance-bits', type=int, default=0, metavar='N',
                    help='as --vmem-auto-bits, by one instance\'s image (rows x width) at least N bits: the same '
                         'memories are virtual at every instance count (foldsim-fold-static vmem-auto-instance-bits)')
    ap.add_argument('--vmem-cost', action='store_true',
                    help='a memory the virtual-memory rules pick (pattern or size) stays on chip where its '
                         'threaded image there costs fewer LUTs than as a virtual memory (foldsim-fold-static '
                         'vmem-cost; each choice reported)')
    ap.add_argument('--vmem-auto-bits', type=int, default=0, metavar='N',
                    help='with --static: every registered-read target memory (one read port, at most one write '
                         'port) whose threaded image is at least N bits is a virtual memory too, whatever storage '
                         'rule names it (foldsim-fold-static vmem-auto-bits; 0: none by size)')
    ap.add_argument('--fold-store-rings', type=int, default=0, metavar='LEAD',
                    help="with --fold-store-stream and without --vmem-rings: the streamed folded stores' read "
                         "buffers alone as rings of this lead (a fixed ring and table of reads in flight, not a "
                         "buffer row and pending bit per instance; foldsim-fold-static fold-store-rings; 0: none)")
    ap.add_argument('--vmem-rings', type=int, default=0, metavar='LEAD',
                    help="with virtual memories: each one's per-instance read buffer as a fixed ring, refilled "
                         "from an image of the answers in HBM LEAD positions before each instance's first use "
                         "(foldsim-fold-static vmem-rings; 0: none)")
    ap.add_argument('--vmem-ring-entries', type=int, default=1024, metavar='N',
                    help='with --vmem-rings: the most entries a ring may take (default 1024)')
    ap.add_argument('--vmem-ring-flight', type=int, default=32, metavar='N',
                    help='with --vmem-rings: entries of each ring\'s reads-in-flight table and answer queue (a power of two '
                         '>= 8, default 32); 0: per ring by its read rate, 8 to 32 (foldsim-fold-static vmem-ring-flight)')
    ap.add_argument('--vmem-ring-class-control', action='store_true',
                    help='with --vmem-rings: a class\'s rings whose reads issue together share one reads-in-flight '
                         'table (a bit per ring an entry) and one prefetch queue, in place of one of each per ring '
                         '(foldsim-fold-static vmem-ring-class-control)')
    ap.add_argument('--vmem-ring-image-each', action='store_true',
                    help='with --vmem-rings: each ring its own image and controller (default: a class\'s rings '
                         'share one image, the ring in the tag: one controller a class; foldsim-fold-static '
                         'vmem-ring-image-each)')
    ap.add_argument('--vmem-skip-held-reads', action='store_true',
                    help='with --virtual-memories: a read whose address register holds (a registered '
                         'read address with its enable low) is not issued unless its row was written '
                         'since the instance last read it; the instance keeps its read data (exact). '
                         "Its requests leave a host cycle after the pass, from registers (room 12)")
    ap.add_argument('--balance-mux', metavar='MIN_CHAIN', type=int, default=0,
                    help='every model\'s linear priority mux chains of at least MIN_CHAIN conditions '
                         '(an if/else-if ladder, a loop that keeps the last match; 16 is comb-balance-mux\'s '
                         'own default) rebalanced into trees of logarithmic depth before folding (circt '
                         'comb-balance-mux). Exact; for a module whose ladders grow with the design (a '
                         'select over every port of a shared cache). 0: none')
    ap.add_argument('--compress-adds', metavar='MIN_ADDENDS', type=int, default=0,
                    help='every model\'s sums of at least MIN_ADDENDS addends (a tree of additions, '
                         'zero-extended ones that cannot wrap included: a population count over many '
                         'inputs) as a compressor tree of full adders and one final addition, before '
                         'folding (foldsim-compress-add-trees, CIRCT\'s datapath compressor). Exact; 0: none')
    ap.add_argument('--prefix-negate', metavar='MIN_BITS', type=int, default=0,
                    help='negations of at least MIN_BITS bits (x & -x, the lowest set bit of a '
                         'priority select) as a logarithmic prefix OR instead of a carry chain, before '
                         'folding (foldsim-lower-wide-negation). Exact; 0: none')
    ap.add_argument('--localize-read-addresses', choices=('hinted', 'auto'), default='hinted',
                    help='copy a memory read\'s address registers out of a kept class instance (foldsim-localize-'
                         'read-addresses) for memories that ask for block RAM (hinted, the default), or also for '
                         'the unhinted ones --retime-memory-reads converts (auto)')
    ap.add_argument('--retime-memory-reads', metavar='MIN_BITS', type=int,
                    help="memories of at least MIN_BITS bits without a ram_style hint, read "
                         'asynchronously at an address that is a function of registers alone (a '
                         "queue's head, a buffer's tail), read through a register instead: a target "
                         'cycle early, at the address\'s next value, reading new data (circt-opt '
                         'seq-retime-firmem-reads mode=auto). Exact; such a memory may then be '
                         'virtual (--virtual-memories) or in block RAM')
    ap.add_argument('--narrow-shifts', type=int, default=17, metavar='MIN_WIDTH',
                    help='before folding: a shift of at least MIN_WIDTH bits by a non-constant amount takes the '
                         "amount's low ceil(log2 width) bits and an OR of the rest (out of range), so a pass "
                         'split carries those bits, not the whole amount (foldsim-narrow-shift-amounts; exact; '
                         '0: none)')
    ap.add_argument('--vmem-group', metavar='copy|slr[:K[~]]|pool[:K[~]]|N|auto[:M]',
                    help="with --virtual-memories: one kernel controller (foldsim_vmem_group) for a "
                         "class copy's virtual memories of the same row size and read-during-write "
                         "order (copy), or for at most N of them, or (auto) M controllers in all "
                         "(default 32) spread by expected accesses (--vmem-weights, else instances); "
                         "or (slr[:K], with --slr-groups) one controller (K, the memories balanced by expected "
                         "accesses) per SLR group and read-during-write order for the memories of every class "
                         "in it (foldsim_vmem_pool: a request queue and per-member row descriptors, any "
                         "instances, rows, widths, tags and pages); or (pool[:K]) the same pools without SLR "
                         "groups: K per read-during-write order for every memory of the design; with ~ "
                         "(slr:K~, pool:K~) K for the busiest group and order and for each other its share of "
                         "the busiest's beats, rounded up (a lightly used order keeps one controller); "
                         "each memory keeps its own region within the controller's, and the "
                         "simulator's ports are unchanged. Absent: a controller per memory")
    ap.add_argument('--vmem-weights', metavar='JSON',
                    help='with --vmem-group auto, slr or pool: each memory\'s expected accesses per instance (a JSON '
                         'object by port vm<k> or memory name, e.g. from a profiling run; default 1)')
    ap.add_argument('--vmem-row-bytes-min', type=int, default=1, metavar='BYTES',
                    help='with --virtual-memories: a row takes its bytes rounded up to a power of two '
                         'in device memory, at least this many (default %(default)s: rows below 64 '
                         'bytes share lines; 64: the v6 layout)')
    ap.add_argument('--vmem-known-zero-bits', type=int, default=1 << 16, metavar='N',
                    help="with --virtual-memories: each controller's known-zero bits at most (a bit per "
                         "block of rows, the smallest block within N; default %(default)s); 0: none")
    ap.add_argument('--vmem-controller', choices=('vmem', 'vport', 's28'), default='vmem',
                    help="the kernel's controller of each virtual memory (group, page engine): foldsim_vmem "
                         "(default), or vport: a static port in its place (shell foldsim_vport_ctl: one AXI id, "
                         "in-order, counter fences instead of hazard tables and write buffers, a zero fill of "
                         "the image after a reset instead of known-zero bits; FOLDSIM_VMEM_VPORT and each "
                         "image's bytes in foldsim_sim.vh), or s28 (the s28 region controllers): the controller side built "
                         "into the simulator per SLR group (fold-static vmem-s28: a type adapter per memory, a "
                         "local switch per class, a central switch per domain root) and one region controller "
                         "per group in the kernel, pinned to the group's SLR, on that SLR's own HBM ports "
                         "(FOLDSIM_S28_* in foldsim_sim.vh; rows of at least 64 bytes)")
    ap.add_argument('--vmem-forward', type=int, choices=(0, 1), default=1,
                    help="with virtual memories (or page engines, link streams): whether a read is "
                         "answered from its controller's write buffer (1, default) or waits for the "
                         "write's B and reads memory (0: the kernel's foldsim_vmem FORWARD 0, the "
                         'buffer with one read port; for folds whose static order puts a row\'s read '
                         'long after its write)')
    ap.add_argument('--vmem-cache-budget', type=float, default=VMEM_CACHE_BUDGET, metavar='RAMB36',
                    help='with --vmem-cache-rows auto: the block RAM all the host caches\' lines may '
                         'take, in RAMB36 (default %(default)g, 5%% of the V80 dynamic region\'s)')
    ap.add_argument('--forward-after-levels', type=int, metavar='N',
                    help='with --static: a link read forwarded past the read register where the '
                         "reader's logic behind it stays below N levels (default 8; 0: into the "
                         'read register) (foldsim-fold-static)')
    ap.add_argument('--zero-chain-levels', type=int, default=0, metavar='L',
                    help='with --zero-latency-chains: the most estimated levels a chain of zero-latency links may '
                         'reach into a reader\'s state; the first link past it is registered (foldsim-fold-static '
                         'zero-chain-levels)')
    ap.add_argument('--zero-chain-hops', type=int, metavar='N',
                    help="with --zero-latency-chains: at most N links taken in their producers' host "
                         'cycle on a combinational path; a link past them is taken a host cycle later '
                         '(default: no bound) (foldsim-fold-static)')
    ap.add_argument('--compact-links', action='store_true',
                    help="with --static: a link keeps only the producer instances its reader takes (a "
                         "per-lane port read by its own lane's instances, say), not an entry for every "
                         'instance (foldsim-fold-static)')
    ap.add_argument('--link-block-depth', type=int, default=0, metavar='N',
                    help='with --static: a link memory at least N deep that is its reader input\'s only '
                         'source and never forwarded is a block RAM, its output register the read '
                         'register (foldsim-fold-static; 0: none)')
    ap.add_argument('--link-ultra-depth', type=int, default=0, metavar='N',
                    help='as --link-block-depth, in ultra RAM (foldsim-fold-static; 0: none)')
    ap.add_argument('--hbm-round-trip', type=int, default=0, metavar='N',
                    help='with --static: the HBM round trip in host cycles that every off-chip read is issued ahead '
                         'of its use by (the card\'s loaded latency, ~700 at 200 MHz with every port busy): streamed '
                         'state rows prefetch that far ahead (landing windows sized by the streamed instances\' '
                         'spacing, constant in the instance count), link and mailbox streams request that far ahead, '
                         'and a link whose room is shorter stays on chip (foldsim-fold-static hbm-round-trip; 0: the '
                         'built-in leads)')
    ap.add_argument('--link-hbm-lead', type=int, default=0, metavar='N',
                    help='with --static and hbm link kinds: the most positions a stream row\'s request '
                         'precedes its landing, the memory\'s round trip in host cycles and a margin '
                         '(foldsim-fold-static; 0: its default, 48)')
    ap.add_argument('--pp-beat-bits', type=int, default=0, metavar='N',
                    help='with --page-engines-pp: streamed PP rows as beats of at most N bits, '
                         'drained from a row buffer (foldsim-fold-static pp-beat-bits)')
    ap.add_argument('--pp-dirty-writeback', action='store_true',
                    help='state-in-ram-pp rows streamed from HBM: a pass writes only the bytes of its row that changed, '
                         'none where none did (foldsim-fold-static pp-dirty-writeback)')
    ap.add_argument('--pp-idle-skip', action='store_true',
                    help='with --pp-dirty-writeback: a streamed PP instance whose rows and producers\' rows did not '
                         'change in the frame before skips its prefetch, pass and writes (foldsim-fold-static '
                         'pp-idle-skip)')
    ap.add_argument('--link-engines', action='store_true',
                    help='the HBM link streams of a reader class share one fixed stream engine (one page engine, '
                         'one request sequencer, one landing ring sized by the round trip and its rate); needs '
                         '--page-engines (foldsim-fold-static link-engines)')
    ap.add_argument('--vmem-fixed', action='store_true',
                    help='the fixed virtual-memory shell: engines, rings and windows sized by the device and the class '
                         'list, never by N (foldsim-fold-static vmem-fixed); with --page-engines and --link-engines')
    ap.add_argument('--vmem-sir-engine', action='store_true',
                    help="a PP class's packed stores (a row an instance) as a member of a fixed engine "
                         '(foldsim_vmem_engine, ports ve<k>_*): forwarded through its ring or streamed from HBM, '
                         'no storage indexed by the instance (foldsim-fold-static vmem-sir-engine)')
    ap.add_argument('--vmem-link-engine', action='store_true',
                    help="a late link's reads (read in the frame they are written) as the member of a fixed engine "
                         '(foldsim_vmem_engine, ports ve<k>_*): forwarded through its ring or streamed from HBM, '
                         'no memory an entry a producer instance (foldsim-fold-static vmem-link-engine)')
    ap.add_argument('--vmem-link-engines', type=int, default=0, metavar='E',
                    help='with --vmem-link-engine: the link engines, a device constant (0: the pass default, 4)')
    ap.add_argument('--link-engine-span', type=int, default=0, metavar='S',
                    help='with --link-engines: the most landings a pass one link engine makes (0: no limit): a '
                         "reader's streams split over engines landing side by side, so a pass holds the reader's "
                         'link port S + 2 positions, not all its streams\' landings (foldsim-fold-static '
                         'link-engine-span)')
    ap.add_argument('--vmem-min-frame', type=int, default=0, metavar='HC',
                    help='with --vmem-fixed: the shortest frame (0: twice the stream lead + 64)')
    ap.add_argument('--link-pending-counts', action='store_true',
                    help='with --link-hbm-beat-bits: a pending bit a landing slot, its beats counted in distributed '
                         'RAM, not a pending bit a beat in flops (foldsim-fold-static link-pending-counts)')
    ap.add_argument('--stream-masters', type=int, default=0, metavar='K',
                    help='the device-memory masters the HBM state streams spread over (foldsim-fold-static '
                         'stream-masters; 0: its default, 8). With K, each controller also gets a master '
                         '(foldsim_sim.json `master`, foldsim_sim.vh FOLDSIM_VMEM_[G]<k>_MASTER): the heaviest '
                         'first on the least loaded, by its bits a frame (the schedule\'s page engine traffic)')
    ap.add_argument('--stream-master-bits', type=int, default=0, metavar='B',
                    help="a master's usable HBM bits a host cycle, read and write together (foldsim-fold-static "
                         'stream-master-bits; 0: its default, 1,024)')
    ap.add_argument('--stream-move-bits', type=int, default=0, metavar='B',
                    help='the fewest bits a row transfer moves on a master, its beat (foldsim-fold-static '
                         'stream-move-bits; 0: its default, 32)')
    ap.add_argument('--stream-stripe', type=int, default=0, metavar='S',
                    help="with --stream-masters: each controller's rows interleaved over S masters by row index "
                         '(foldsim-fold-static stream-stripe; the kernel binds the controller through '
                         'foldsim_vmem_stripe): foldsim_sim.json `masters` of each controller')
    ap.add_argument('--pp-chunk-columns', type=int, default=0, metavar='N',
                    help="a streamed PP class's row chunks: at most N 72-bit columns each (foldsim-fold-static "
                         'pp-chunk-columns; 0: its default, 56)')
    ap.add_argument('--pp-chunk-min-columns', type=int, default=0, metavar='N',
                    help="a spread PP class's chunks: at least N 72-bit columns each (foldsim-fold-static "
                         'pp-chunk-min-columns; 0: its default, 7)')
    ap.add_argument('--vmem-stagger', type=int, default=0, metavar='D',
                    help='with --vmem-on-engines: a target RAM\'s requests may leave up to D positions after its '
                         'pass (held in registers) so a copy\'s memories share engines at successive positions '
                         '(foldsim-fold-static vmem-stagger; 0: at the pass)')
    ap.add_argument('--vport-engines', action='store_true',
                    help='with --page-engines: each page engine a static port (foldsim_vport, vp<p>_* simulator '
                         'ports, FOLDSIM_VPORT<p>_* in foldsim_sim.vh; foldsim-fold-static vport-engines)')
    ap.add_argument('--vport-copy', action='store_true',
                    help='with --vport-engines and --vmem-rings: ring answers copied into their images by the port '
                         '(foldsim-fold-static vport-copy)')
    ap.add_argument('--vport-copy-queue', type=int, default=32, metavar='Q',
                    help='the queue of a static port that copies images (--vport-copy): Q entries (a power of two, '
                         '32 or more; default 32, the other ports\' and the compiler\'s rooms). Its image writes hold '
                         'a queue entry a round trip: a deeper queue streams them faster (FOLDSIM_VPORT<p>_QUEUE)')
    ap.add_argument('--vmem-fold-on-engines', action='store_true',
                    help='with --vmem-on-engines and --fold-store-stream: streamed folded stores on page engines '
                         '(their issues\' positions) instead of controllers of their own (foldsim-fold-static '
                         'vmem-fold-on-engines)')
    ap.add_argument('--vmem-slr-groups', default='', metavar='JSON|SPEC',
                    help='with --page-engines: the SLR group of each class, so that a page engine carries one '
                         'group\'s members only (foldsim-fold-static vmem-slr-groups): a JSON whose `assignment` '
                         'lists the classes of each SLR in the region\'s order (foldsim_sll_check.py --json), or '
                         '<class>:<group>,...')
    ap.add_argument('--vport-write-beats', action='store_true',
                    help='with --vport-engines, --vmem-on-engines, --vmem-stagger and --vport-hz: target RAM rows '
                         'wider than a 512-bit beat written beat by beat at successive positions (one-beat port '
                         'write rows; foldsim-fold-static vport-write-beats)')
    ap.add_argument('--vport-share', type=int, default=0, metavar='PCT',
                    help='with --vport-engines and --vmem-on-engines: a target RAM on the port (positions free, its '
                         'beats within PCT %% of a frame) whose row grows least, not the first of wide-enough rows '
                         '(foldsim-fold-static vport-share; 0: first fit)')
    ap.add_argument('--vport-hz', type=int, default=0, metavar='N',
                    help='with --vport-engines: read after write by a 2^N-entry table of write numbers a port '
                         '(by a hash of the row) instead of fence classes (0)')
    ap.add_argument('--vport-fence-shift', type=int, default=4, metavar='FS',
                    help='with --vport-engines: the ports\' fence sample interval\'s log2 (0: every read waits for '
                         'every earlier write)')
    ap.add_argument('--snapshot-port', action='store_true',
                    help='with --static (a build with FOLDSIM_PROFILE): --snapshot, and the simulator gains a sweep '
                         'engine that reads every store of target state out as 64-bit words (snap_start, '
                         'snap_valid/ready/bits, snap_done; the order in <out>/snapshot_port.json), to be run while '
                         'the simulator is held between frames (foldsim-snapshot-port). Costs area: off, the '
                         'simulator is unchanged')
    ap.add_argument('--snapshot-own-ports', action='store_true',
                    help='with --snapshot-port: each memory is read through a read port of its own (no select on the '
                         'address of its first read port, which is otherwise the readout\'s cost on the simulator\'s '
                         'read paths; a second read port costs area: a LUT RAM is duplicated)')
    ap.add_argument('--snapshot-restore', action='store_true',
                    help='with --static (a build with FOLDSIM_PROFILE): --snapshot, the design gains a hold input '
                         '`restore_prime` (foldsim-restore-prime: at 1, a target cycle in which every register and '
                         'memory keeps its value) and the simulator a write engine that restores every store of '
                         'target state from 64-bit words (restore_start, restore_valid/ready/bits, restore_done; the '
                         'order in <out>/snapshot_restore.json, the readout\'s) while it is held; the host then runs '
                         'one cycle with restore_prime at 1 and discards its outputs (foldsim_snapshot.py restore). '
                         'Costs area and a 1-bit input channel: off, the simulator is unchanged')
    ap.add_argument('--snapshot', action='store_true',
                    help='with --static (a build with FOLDSIM_PROFILE): also write <out>/snapshot_map.json, where the '
                         'simulator keeps each register and memory of the design, so that a held simulator\'s state '
                         'is read as the design\'s and replayed in Verilator (foldsim_snapshot.py); the simulator '
                         'is the same with it but for names: a register the import makes of a part of a vector (an '
                         '`always` block per bit) is named after its part, <signal>__part<lsb>')
    ap.add_argument('--vmem-ready-reads', action='store_true',
                    help='a virtual memory no ready pass reads is waited for by the state pass alone and needs its '
                         'answer by the next state pass (foldsim-fold-static vmem-ready-reads; exact): 11-20')
    ap.add_argument('--vmem-members-out', metavar='JSON',
                    help='report only: every HBM member (class virtual memories, state-row columns, page columns, '
                         'folded stores, link streams) as a member record, the input of a device-constant engine '
                         'placement (foldsim-fold-static vmem-members-out; VMEM/SPLIT.md): 11-20')
    ap.add_argument('--port-plan-out', metavar='JSON',
                    help='report only: every HBM member\'s request positions (page engine members as placed, class '
                         'virtual memories\' state passes and issues) in this JSON file, a static-port placement '
                         'model\'s input (foldsim-fold-static port-plan-out)')
    ap.add_argument('--vmem-on-engines', action='store_true',
                    help='with --page-engines and --virtual-memories: the target RAMs ride the engines (static '
                         'ports) at their own positions, no controller or member queue per memory '
                         '(foldsim-fold-static vmem-on-engines)')
    ap.add_argument('--page-engines-pp', action='store_true',
                    help='with --page-engines and --state-in-ram-pp streamed rows: PP row chunks ride the engines '
                         '(foldsim-fold-static page-engines-pp)')
    ap.add_argument('--link-hbm-beat-bits', type=int, default=0, metavar='N',
                    help='with --static and hbm link kinds: a stream row wider than N bits moves as beats of '
                         'a controller N bits wide where the positions allow (foldsim-fold-static '
                         'link-hbm-beat-bits; 0: whole rows)')
    ap.add_argument('--link-landing-block', type=int, default=0, metavar='R',
                    help='HBM link streams\' landing memories in block RAM (a registered read a host cycle '
                         'ahead) where their distributed RAM costs at least R LUTs a RAMB36 (foldsim-fold-static '
                         'link-landing-block)')
    ap.add_argument('--link-hbm-beat-rows', action='store_true',
                    help='with --link-hbm-beat-bits: a stream of beats lands in rows of a beat (a landing '
                         'memory slots x beats deep and a beat wide), read beat by beat into its members\' '
                         'registers (foldsim-fold-static link-hbm-beat-rows)')
    ap.add_argument('--link-hbm-row-bits', type=int, default=0, metavar='N',
                    help='with --static and hbm link kinds: the most bits of a stream row, its controller\'s '
                         'data width (8 to 4096; foldsim-fold-static; 0: its default, 512). A wider word is cut '
                         'into rows a host cycle each, which spaces the producer\'s and reader\'s passes')
    ap.add_argument('--link-hbm-min-lead', type=int, default=0, metavar='N',
                    help='with --static and hbm link kinds: the least positions from a row\'s write to its '
                         'landing for a link to be streamed; less stays an on-chip link (foldsim-fold-static; '
                         '0: the decision lead + 6). The memory\'s round trip: no landing waits for it')
    ap.add_argument('--link-hbm-shift', type=int, default=0, metavar='N',
                    help='with --static, hbm link kinds and --page-engines: the most positions a stream\'s '
                         'request moves earlier, or its write later, so that streams whose requests or writes '
                         'fall at the same positions share an engine (within the room from the row\'s write to '
                         'its request; foldsim-fold-static; 0: none)')
    ap.add_argument('--read-buffer-bits', type=int, default=0, metavar='N',
                    help="with --static: a threaded memory's per-instance read-register buffer of at least N bits "
                         'read synchronously (a block RAM, read first) instead of combinationally (LUTs); 0: none '
                         '(foldsim-fold-static read-buffer-bits)')
    ap.add_argument('--fold-store-hbm', type=int, default=0, metavar='N',
                    help='with --static: folded pipelines\' stores of at least N bits (depth 2 or more) kept in HBM '
                         'as virtual memories, a row read a frame ahead and written from a landing buffer at each '
                         'state pass (foldsim-fold-static fold-store-hbm; a storage rule <model>:fold<k>_store=hbm '
                         'names one, another kind keeps one on chip); 0: none by size')
    ap.add_argument('--fold-store-stream', action='store_true',
                    help="with --static: every folded pipeline's store of depth 2 or more streams from HBM "
                         '(not the state scratch), its writes and reads from a landing ring of a fixed number of '
                         'entries, the reads answered into the vmem ring with --vmem-rings (foldsim-fold-static '
                         'fold-store-stream)')
    ap.add_argument('--fold-store-ram', type=int, default=32768, metavar='N',
                    help="with --static: folded pipelines' result stores of at least N bits read through a "
                         'register, a host cycle or two ahead, in block or ultra RAM (their slot counters '
                         'the copy\'s own; a write landing in between forwarded unless the schedule shows '
                         'none can). Exact; default 32768; 0: read combinationally, LUTs (foldsim-fold-static fold-store-ram)')
    ap.add_argument('--fold-stage-levels-class', default='', metavar='CLASS:N|CLASS:off,...',
                    help='with --static: per class over --fold-stage-levels (globs on the model name; the last '
                         'matching spec wins; a spec of no class is an error; foldsim-fold-static '
                         'fold-stage-levels-class)')
    ap.add_argument('--fold-stage-levels', type=int, default=0, metavar='N',
                    help="with --static: folded pipelines' layer logic cut by host-clock stage registers at N "
                         'estimated levels (as --stage-levels counts them); results land later in the store, '
                         'checked against the schedule (foldsim-fold-static fold-stage-levels; 0: none)')
    ap.add_argument('--fold-store-style', choices=('auto', 'ultra', 'block'), default='auto',
                    help='with --fold-store-ram: the stores\' RAM style (auto: ultra where it takes fewer than half as '
                         'many primitives as block RAM, else block); a --storage rule <model>:fold<k>_store=<kind> takes precedence')
    ap.add_argument('--page-write-gate-pages', metavar='MODEL:N,...', default='',
                    help='with --page-write-gate: per model, gate only the first N pages of each column; the rest '
                         'through the page select (foldsim-fold-static page-write-gate-pages)')
    ap.add_argument('--page-write-gate', action='store_true',
                    help='with --static and --page-engines: off-chip pages written back through a gated '
                         'register a page (loaded the host cycle before its write, else held at zero) and an OR '
                         'of the pages, instead of a p:1 select by the page index: about (p - 1) / 5 LUTs a '
                         'page bit instead of (p - 1) / 3, at a register a paged bit (foldsim-fold-static '
                         'page-write-gate)')
    ap.add_argument('--link-hbm-fit-slots', action='store_true',
                    help='with --static, hbm link kinds and --page-engines: each stream takes the fewest landing '
                         'slots its requests need (a power of two, at least 8; foldsim-fold-static)')
    ap.add_argument('--fold-ports', default='', metavar='REGEX',
                    help='with --static: netlist port bundles folded into two record streams (req_* / rsp_*), '
                         'the regex\'s first capture the bundle index, its second the field, e.g. '
                         '\'m_axi_mem_([0-9]+)_(.*)\' (POSIX extended), or without a group a prefix: '
                         'm_axi_mem_ for m_axi_mem_<bundle>_<field> (foldsim-fold-static; foldsim_sim.vh FOLDSIM_PORTS_*)')
    ap.add_argument('--fold-ports-rows', action='store_true',
                    help='with --fold-ports: the bundles\' response tokens as rows of one memory (bundle, frame), read '
                         'at the reading instance\'s bundle; a held bit per bundle and one counter instead of token, '
                         'frame and previous-frame registers per bundle and field (foldsim-fold-static fold-ports-rows)')
    ap.add_argument('--index-class-inputs', action='store_true',
                    help='a class\'s array input that the class reads only at indices it computes (a crossbar '
                         'arbiter\'s data_in[grant]) becomes an index output and an element input per read; the '
                         'simulator reads that element in the evaluation\'s host cycle (with --fold-ports-rows: one '
                         'rows read per index), not the whole array per instance (foldsim-index-class-inputs)')
    ap.add_argument('--index-class-links', action='store_true',
                    help='with --index-class-inputs: also arrays of other classes\' outputs (a crossbar arbiter fed by '
                         'models): each element read from its producer\'s link in the evaluation\'s host cycle at the '
                         'producer instance the index names (foldsim-index-class-inputs inputs-only=false)')
    ap.add_argument('--index-max-producers', type=int, default=1, metavar='N',
                    help='with --index-class-links: arrays of the outputs of at most N instances (default 1: a '
                         'multi-instance producer\'s elements are read from an uncompacted link, costlier than the '
                         'read registers saved)')
    ap.add_argument('--index-min-elements', type=int, default=4, metavar='N',
                    help='with --index-class-inputs: arrays of at least N elements')
    ap.add_argument('--fold-ports-reset', default='reset', metavar='INPUT',
                    help='with --fold-ports: the netlist input whose frame token rides on each request record')
    ap.add_argument('--link-kind-cost', action='store_true',
                    help='with --static: each link memory that may be block or ultra RAM takes the kind (block, '
                         'ultra or distributed RAM) by primitive cost against the remaining device budget per kind '
                         '(foldsim-fold-static link-kind-cost), not by --link-block-depth / --link-ultra-depth')
    ap.add_argument('--link-kind-device', default='', metavar='URAM,RAMB36,LUTS',
                    help='with --link-kind-cost: the budget per kind (default: the region\'s at --state-scratch-fill)')
    ap.add_argument('--link-kind-others', default='', metavar='URAM,RAMB36,LUTS',
                    help='with --link-kind-cost: what the rest of the simulator takes of each (foldsim_link_kinds.py '
                         '<gen dir>); default: as built by a first fold, refolded with it')
    ap.add_argument('--link-kind-group-others', default='', metavar='U,B,L;...',
                    help='with --link-kind-cost and --slr-groups: what the rest takes of each group\'s '
                         '(foldsim_link_kinds.py <gen dir> --groups, from a first build)')
    ap.add_argument('--slr-kept', type=int, default=None, metavar='K',
                    help='with --slr-groups: the assignments (fewest link bits between groups) scheduled to choose '
                         'the shortest frame, stopping at one at the modulo lower bound (foldsim-fold-static '
                         'slr-kept; default 8)')
    ap.add_argument('--slr-cross-select-no-deeper', action='store_true',
                    help='with --slr-cross-select: a select registered a host cycle ahead only where its lead is no '
                         'deeper than the select (foldsim-fold-static slr-cross-select-no-deeper)')
    ap.add_argument('--slr-serial-receive', action='store_true',
                    help='with --slr-serialize: each chunk of a serialized link taken into a register in the reader\'s '
                         'group first, so the crossing route ends at one load; the link one host cycle longer '
                         '(foldsim-fold-static slr-serial-receive)')
    ap.add_argument('--slr-hop-registers', action='store_true',
                    help='with --slr-groups: a link between groups k > 1 SLRs apart is registered once per SLR '
                         'boundary, k host cycles (foldsim-fold-static slr-hop-registers); else one register whose '
                         'route crosses every boundary between')
    ap.add_argument('--slr-group-ports', action='store_true',
                    help='with --slr-groups and --fold-ports: the folded port bundles\' outputs, queues and request '
                         'record memories built in the group of the bundles\' producers, so only the folded record '
                         'leaves that group (foldsim-fold-static slr-group-ports; the same logic): v16kjGs 11-19, '
                         '16 x 512-bit memory write data crossed SLR1|SLR2 unfolded')
    ap.add_argument('--slr-cross-cofactor', type=int, metavar='K',
                    help='with --slr-groups: a register input reading at most K one-bit values of another SLR '
                         'partition through logic is expanded over them (a select by those bits of the cofactors; '
                         'foldsim-fold-static slr-cross-cofactor; the same function): 11-19, the decision '
                         'partials\' replicas reached the level\'s and the groups\' controls through 4 LUT levels')
    ap.add_argument('--slr-cross-select', action='store_true',
                    help='with --slr-groups: a select of crossing data (a link read forwarding the crossing write) '
                         'registered a host cycle ahead (foldsim-fold-static slr-cross-select): 11-19, the '
                         'forwarding compare put the crossing chunk 2 LUT levels before the read register')
    ap.add_argument('--slr-cross-cofactor-outputs', action='store_true',
                    help='with --slr-cross-cofactor: the frame decision partials expanded over their partition '
                         'instances\' one-bit outputs too, the deepest first (foldsim-fold-static '
                         'slr-cross-cofactor-outputs; the same function): 11-20, vpart 12 levels')
    ap.add_argument('--ports-room-ahead', action='store_true',
                    help='each output\'s room term of the frame start registered from the host cycle before '
                         '(foldsim-fold-static ports-room-ahead; exact, host cycles move only near a full queue): '
                         '11-20, the folded ports\' room leads put go\'s partials at 13-15 levels')
    ap.add_argument('--slr-group-outputs', action='store_true',
                    help='with --slr-groups: an unfolded output one group produces built in that group (its link '
                         'reads, queue and dues; foldsim-fold-static slr-group-outputs; the same logic): 11-19, '
                         'the env-sink outputs busy / dcr_rsp met the target model\'s outputs in the level across SLR1|SLR2')
    ap.add_argument('--slr-env-in-home', action='store_true',
                    help='with --slr-group-env and --slr-group-own: an input channel\'s first stage register read by '
                         'one SLR group alone is in that group, not the level (foldsim-fold-static slr-env-in-home): '
                         '11-23, v16k\'s folded memory response (endpoint in SLR0, reader in SLR1) went through '
                         'the level\'s first stage in SLR2')
    ap.add_argument('--slr-env-valid-reg', action='store_true',
                    help='with --slr-group-env: an output channel\'s presented valid a register (its next the valid a '
                         'host cycle ahead): the channel leaves its group from registers alone (fold-static '
                         'slr-env-valid-reg)')
    ap.add_argument('--slr-env-home', action='store_true',
                    help='with --slr-group-env: an output channel one SLR group computes (a folded record, with '
                         '--slr-group-ports) gets its elastic buffer in that group (foldsim-fold-static slr-env-home; '
                         'the same netlist): 11-19, v16kjGsPA\'s request record reached the level\'s buffer '
                         'through 9 LUT levels across SLR1|SLR2')
    ap.add_argument('--slr-group-vmem', action='store_true',
                    help='with --slr-groups and virtual memories: each virtual memory\'s ring (its read buffer, the '
                         'answers\' landing and their control) built in its class\'s SLR group, as --slr-link-rams '
                         'for links (foldsim-fold-static slr-group-vmem); its ports cross to that group')
    ap.add_argument('--slr-link-rams', action='store_true',
                    help='with --slr-groups: links may be block or ultra RAM too, in their reader\'s group '
                         '(foldsim-fold-static slr-link-rams); else every link of a grouped fold is distributed '
                         'RAM or registers')
    ap.add_argument('--slr-sll-measured', action='append', default=[], metavar='JSON',
                    help='with --slr-groups: foldsim_sll_ports.json of an earlier build of the design (repeatable; a '
                         'later one wins for the classes it measured): its measured ports between the level and the '
                         'classes that the SLL model has no items for (the virtual memories\' ports, read rings, '
                         'environment frames) join the model the group search and its budget use')
    ap.add_argument('--slr-level', default=None, metavar='auto|G|none',
                    help='with --slr-groups: the floorplan puts the simulator level (its cells outside the groups) '
                         'and the shell environment beside it with group G (auto: the group of the region\'s SLR '
                         'with the most HBM NoC ports, else 0; default none: left to the placer)')
    ap.add_argument('--slr-group-control', action='store_true',
                    help='with --slr-groups: each class\'s sequencer, bubble register, slot tables and their register '
                         'chains built in its class\'s group (foldsim-fold-static slr-group-control); the same netlist '
                         'but for the hierarchy: only the frame decision and a parent\'s sequencer cross into a group')
    ap.add_argument('--slr-group-local', type=int, default=0, metavar='OPS',
                    help='with --slr-groups: each group computes the level\'s combinational values it reads (the frame '
                         'decision, a frame input\'s select) from their registers, cloning cones of up to OPS ops '
                         '(foldsim-fold-static slr-group-local): no logic before a crossing into a group; same values')
    ap.add_argument('--slr-group-own', type=int, default=0, metavar='OPS',
                    help='with --slr-groups: each group owns the level\'s control it reads -- a level register a group '
                         'reads, directly or through logic, replicated into the group with its next-value cone, back '
                         'through the registers it reads, up to OPS ops a closure (foldsim-fold-static slr-group-own): '
                         'no level register fans out over the groups; the same values in the same host cycles')
    ap.add_argument('--slr-group-home', action='store_true',
                    help='with --slr-group-own: a level register whose next value reads one group\'s instance outputs '
                         '(through logic) alone is moved into that group, not replicated; the level and the other '
                         'groups read it there (foldsim-fold-static slr-group-home): a virtual memory\'s pending bit '
                         'read ahead sits beside its copy, the same values in every host cycle')
    ap.add_argument('--table-roms', type=int, default=0, metavar='BITS',
                    help='with --static: the simulator level\'s constant tables read at one register index (or its '
                         'replicas) as one block ROM of at least BITS bits, read at the index\'s next value and '
                         'registered (foldsim-table-roms): a block RAM instead of LUT selects; exact. 0: off')
    ap.add_argument('--table-roms-min-depth', type=int, default=512, metavar='N',
                    help='with --table-roms: the fewest entries a merged table has')
    ap.add_argument('--slr-group-cut', action='store_true',
                    help='with --slr-group-own and --slr-group-reset: a value a group reads whose closure is past '
                         '--slr-group-own\'s limit is computed by the level two host cycles ahead (its next-value logic '
                         'applied twice), registered, and registered again in each reading group (foldsim-fold-static '
                         'slr-group-cut): one cone, every crossing registered at both ends, the same values in every '
                         'host cycle')
    ap.add_argument('--domain-pblock-axis', choices=('x', 'y'), default='y',
                    help='--domain-pblocks: y (default) stacks each SLR\'s domains in row bands ordered by where their '
                         'SLR crossings go (a domain whose links cross to the SLR above at the top); x: full-height '
                         'column stripes')
    ap.add_argument('--domain-pblocks', action='store_true',
                    help='with --physical-domains: <out>/foldsim_domain_pblocks.tcl, each SLR group\'s root domains in '
                         'side-by-side full-height column stripes of its SLR sized by their measured demand (soft '
                         'pblocks, flow/v80/domain_pblocks.tcl with FOLDSIM_DOMAIN_PBLOCKS)')
    ap.add_argument('--slr-adjacent', action='store_true',
                    help='with --slr-groups and an SLR region: no link between groups more than one SLR apart '
                         '(foldsim-fold-static slr-adjacent)')
    ap.add_argument('--physical-domains', action='store_true',
                    help='emit the simulator as a tree of modules mirroring the class tree (foldsim-fold-static '
                         'physical-domains): a class\'s domain fs_dom_<class> holds its copies, its controls, the links '
                         'read into it and its child classes\' domains; each domain is a placement unit')
    ap.add_argument('--domain-merge-lut', type=int, default=0, metavar='N',
                    help='with --physical-domains: a class whose copy is priced below N LUTs (the per-copy price of '
                         '--state auto, else the calibrated copy LUT sites) gets no domain of its own: its copy, '
                         'controls, incoming links and memories join its nearest domain ancestor\'s module, its '
                         'child classes\' domains nest there (foldsim-fold-static domain-merge). 0: off')
    ap.add_argument('--slr-group-env', action='store_true',
                    help='with --slr-groups and --slr-group-own: each environment channel enters through one '
                         'register stage in the level and one per group behind a one-token elastic buffer, the '
                         'reset through one level register (foldsim-fold-static slr-group-env): no input port '
                         'loads more than one SLR; the same tokens, host cycles move')
    ap.add_argument('--slr-group-reset', action='store_true',
                    help='with --slr-groups: the simulator\'s reset registered in each group and in the level '
                         '(foldsim-fold-static slr-group-reset); one host cycle more after reset, no value moves')
    ap.add_argument('--link-reader-ram-report', action='store_true',
                    help='report the links as reader-indexed RAMs would take them (foldsim-fold-static '
                         'link-reader-ram-report): write collisions and writes late for their reads')
    ap.add_argument('--link-kinds', default='', metavar='P:R:KIND,...',
                    help='with --static: the RAM (distributed, block or ultra) of the links from model P '
                         'to model R that --link-block-depth\'s rules let block or ultra RAM hold, '
                         'whatever their depth (--state auto chooses them; foldsim-fold-static)')
    ap.add_argument('--stage-levels-mapped', default='', metavar='TARGET',
                    help='with --stage-levels: size each class\'s stages from the depth of its logic mapped to '
                         'the Beacon TARGET\'s cells (versal for the V80), not from the estimate alone: a class '
                         'whose mapped depth fits --stage-levels is not staged (foldsim-fold-static '
                         'stage-levels-mapped)')
    ap.add_argument('--stage-srl-style', default='', metavar='STYLE',
                    help='with --static and --stage-levels: the srl_style attribute of every stage register (register: '
                         'flops, no SRLs; their stage_live enable then reaches flop CE pins, not the SLICEM write enable '
                         'shared with LUT RAMs) (foldsim-fold-static stage-srl-style)')
    ap.add_argument('--stage-levels-class', default='', metavar='CLASS:N|CLASS:off,...',
                    help='with --static: per class over --stage-levels (globs on the model name; the last '
                         'matching spec wins): stage that class at N levels, or not at all (off); a spec that '
                         'matches no class is an error (foldsim-fold-static stage-levels-class)')
    ap.add_argument('--stage-levels', type=int, default=0, metavar='N',
                    help='with --static: a class whose state cone is deeper than N estimated logic '
                         'levels (no black box or folded pipeline) evaluates over several host '
                         'cycles, its logic cut into segments of at most N levels by stage '
                         'registers that step with the frame; each pass reads its state and '
                         'inputs the stages before its slot, so late outputs take the stages as '
                         'latency (foldsim-fold-static; 0: none)')
    ap.add_argument('--multicycle', default='', metavar='CLASS[:M],...',
                    help='with --stage-levels: these classes (globs) staged without stage registers: '
                         'one evaluation at a time over M host cycles (the cone over the levels a '
                         'host cycle, or M as given), from capture registers taken at the read to end registers '
                         'taken before the state pass; the schedule spaces their state passes M '
                         'apart. <out>/foldsim_multicycle.xdc gives the flow the M-cycle paths, '
                         'foldsim_sim.json lists them (foldsim-fold-static)')
    ap.add_argument('--state-in-ram', default='', metavar='CLASS[:MIN_BITS[:P|auto]],...',
                    help='with --static: state in RAM (SiR) for these classes (globs on the model name): the '
                         'written register bits of an instance (at least MIN_BITS, default 1) kept in a RAM of a '
                         'row an instance times P plus a pass, in 72-bit columns with a mask lane a write enable. '
                         'P = 1 (default): read in place two host cycles ahead, written a host cycle after the '
                         'state pass (state gap 4); P > 1: built as on-chip pages with masks (capture registers, '
                         'a P:1 write select). Style by --storage MODEL:sir=block|ultra, else block while the '
                         'rows fit 512 x 72, ultra otherwise (foldsim-fold-static state-in-ram)')
    ap.add_argument('--state-in-ram-read-bits', type=int, default=0, metavar='N',
                    help='with --state-in-ram: P = ceil(bits / N) for a class whose spec gives no P '
                         '(foldsim-fold-static state-in-ram-read-bits; 0: P = 1)')
    ap.add_argument('--state-in-ram-zero-links', action='store_true',
                    help='with --state-in-ram and --zero-latency-links: links into a P > 1 class may be taken '
                         'in their producer\'s host cycle (default: from read registers, so that no producer '
                         'logic chains into its last-pass evaluation; foldsim-fold-static state-in-ram-zero-links)')
    ap.add_argument('--state-in-ram-pp', action='store_true',
                    help='with --state-in-ram: classes of P > 1 in the CSF pass-partitioned form: rows read '
                         'in place at their pass and written from the logic, staged with P stages, no capture '
                         'or write-back buffer (foldsim-fold-static state-in-ram-pp)')
    ap.add_argument('--state-scratch-bits', default='auto', metavar='N|auto',
                    help='with --static: the constant shell\'s on-chip state scratch in bits (folded pipelines\' '
                         'HBM-eligible stores first, then state rows: whole classes, largest first, while they '
                         'fit; then a class\'s instances); the rest streams from HBM (foldsim-fold-static '
                         'state-scratch-bits). auto (default): the region\'s block and ultra RAM at the placer\'s '
                         'fill, less the other memories the fold places on chip and state-scratch-reserve '
                         '(foldsim-fold-static state-scratch-device-bits); 250,000,000 without a region')
    ap.add_argument('--state-scratch-fill', type=float, default=0.85, metavar='F',
                    help='with --state-scratch-bits auto: the share of the region\'s ultra and block RAM the '
                         'simulator may fill (default 0.85, for routing; never past the fit check\'s own limits)')
    ap.add_argument('--state-scratch-no-rebuild', action='store_true',
                    help='with --state-scratch-bits auto: no as-built rerun (the other memories measured on the '
                         'first netlist; by default the fold reruns once when the planner missed them by more '
                         'than 5 %% of a kind\'s device)')
    ap.add_argument('--state-scratch-device', default='', metavar='URAM,BRAM',
                    help='with --state-scratch-bits auto: the ultra and block RAM bits the scratch is taken from, '
                         'in place of the region\'s at the placer\'s fill (a smaller device, or a test)')
    ap.add_argument('--state-scratch-reserve', default='', metavar='BLOCK[,ULTRA]',
                    help='with --state-scratch-bits auto: block (and ultra) RAM bits kept from the scratch for what '
                         'the fold places after it (links, rings, read buffers, the shell; foldsim-fold-static '
                         'state-scratch-reserve / state-scratch-reserve-ultra; default 45,000,000 and 10,000,000)')
    ap.add_argument('--state-scratch-whole', action='store_true',
                    help='with --state-scratch-bits: a PP class past the scratch streams whole (default: the '
                         'instances the rest of the scratch holds stay resident; foldsim-fold-static '
                         'state-scratch-partial=false)')
    ap.add_argument('--state-scratch-fixed', action='store_true',
                    help='with --state-scratch-bits: the scratch as a fixed allocation, the same RAM at every '
                         'instance count: each PP or paged class takes its rows\' share of it in instances (its '
                         'resident RAMs that deep, under-filled at small counts); a PP class streams the rest '
                         '(at least one instance in 16), a paged class streams whole past its share; a storage '
                         'rule\'s on-chip page kind names the RAM, no longer keeps the pages on chip past the '
                         'share (foldsim-fold-static state-scratch-fixed)')
    ap.add_argument('--state-scratch-fixed-pages', action='store_true',
                    help='with --state-scratch-fixed and --state-in-ram-pp: paged classes stay paged (default: every '
                         'paged class of several instances is state in RAM, PP with P its pages, so that the fixed '
                         'scratch streams part of it; foldsim-fold-static state-scratch-fixed-pp=false)')
    ap.add_argument('--state-stream-window', type=int, default=0, metavar='N',
                    help='with --state-scratch-bits: a streamed PP class\'s landing window, in instance slots '
                         '(foldsim-fold-static state-stream-window; 0: a RAMB36 deep, 512 / P)')
    ap.add_argument('--state-in-ram-pp-replicas', type=int, default=0, metavar='N',
                    help='with --state-in-ram-pp: each column\'s output register replicated per subtree (the first '
                         'N path components) of the registers it holds (foldsim-fold-static state-in-ram-pp-replicas; '
                         '0: off)')
    ap.add_argument('--state-in-ram-pp-no-pack', action='store_true',
                    help='with --state-in-ram-pp: the registers a class\'s rows leave out keep a store each '
                         '(default: packed into 72-bit columns of an instance\'s row each; foldsim-fold-static '
                         'state-in-ram-pp-pack)')
    ap.add_argument('--state-in-ram-pp-fanout', type=int, default=0, metavar='N',
                    help='with --state-in-ram-pp: the most RAM primitives a combinationally read memory\'s '
                         'registered address copy drives (foldsim-fold-static state-in-ram-pp-fanout; 0: 96)')
    ap.add_argument('--csf-mailbox-hbm-row-bits', type=int, default=0, metavar='N',
                    help='with --csf-mailbox-hbm: the most bits of a mailbox stream\'s row (foldsim-fold-static '
                         'csf-mailbox-hbm-row-bits; 0: its default, 4096)')
    ap.add_argument('--csf-mailbox-hbm-lead', type=int, default=0, metavar='N',
                    help='with --csf-mailbox-hbm: the most positions a mailbox stream\'s request precedes its landing '
                         '(foldsim-fold-static csf-mailbox-hbm-lead; 0: its default, 112)')
    ap.add_argument('--csf-mailbox-hbm-budget', type=int, default=0, metavar='BITS',
                    help='with --csf-mailbox-hbm: the link bits the device keeps on chip (a device constant): links '
                         'stay on chip, smallest first, while they fit; only the rest stream through HBM mailboxes '
                         '(foldsim-fold-static csf-mailbox-hbm-budget; 0: every offered link streams)')
    ap.add_argument('--csf-mailbox-hbm', action='store_true',
                    help='constant-shell fold: reader-indexed link mailboxes in HBM, as HBM link streams of reader '
                         'rows (foldsim-fold-static csf-mailbox-hbm)')
    ap.add_argument('--csf-mailbox-builder', action='store_true',
                    help='constant-shell fold: the links of a producer class to a reader class as lanes of one '
                         'reader-indexed mailbox, a row per reader instance (foldsim-fold-static csf-mailbox-builder)')
    ap.add_argument('--csf-single-bank', action='store_true',
                    help='constant-shell fold: an early link read before its producer\'s next write keeps one '
                         'bank, the others two, as the schedule decides (foldsim-fold-static csf-single-bank)')
    ap.add_argument('--csf-mailbox-hbm-chains', action='store_true',
                    help='with --csf-mailbox-hbm: early chain links (a ring of siblings\' registered outputs) stream '
                         'through HBM too; zero-latency chains stay on chip (foldsim-fold-static csf-mailbox-hbm-chains)')
    ap.add_argument('--csf-mailbox-hbm-split', action='store_true',
                    help='with --csf-mailbox-hbm: a stream sliced by reader whose reader page is wider than a row is '
                         'split into streams of a row each (foldsim-fold-static csf-mailbox-hbm-split)')
    ap.add_argument('--csf-mailbox-hbm-share', action='store_true',
                    help='with --csf-mailbox-hbm: the sources of a reader input that are members of one stream at one '
                         'offset share one set of read registers (foldsim-fold-static csf-mailbox-hbm-share)')
    ap.add_argument('--link-rings', type=int, default=0, metavar='K',
                    help='constant-shell fold: a link memory whose entries are each live for a short window of the '
                         'frame keeps at most K entries (a power of two), the entry index mod K, where the schedule '
                         'shows no other entry of that address written in any read\'s window; early links drop their '
                         'banks (foldsim-fold-static link-rings)')
    ap.add_argument('--link-uniform-rows', action='store_true',
                    help='a link source\'s read table gives the reader instances that do not take it their own '
                         'producer instance\'s entry, so the sources of a reader input read at one table and their '
                         'memories merge under --csf-merge-links (foldsim-fold-static link-uniform-rows)')
    ap.add_argument('--csf-merge-links', type=int, default=0, metavar='BITS',
                    help='constant-shell fold: link memories of equal ports (a producer and reader class '
                         'pair) merged side by side into mailboxes of at most BITS bits '
                         '(foldsim-merge-memories; 0: off)')
    ap.add_argument('--csf-mailboxes', action='store_true',
                    help='constant-shell fold, schedule only: links as reader-owned RAM mailboxes '
                         '(foldsim-fold-static csf-mailboxes)')
    ap.add_argument('--csf-mailbox-latency', type=int, default=1, metavar='N',
                    help='with --csf-mailboxes: the host cycles a mailbox read takes past a register link\'s')
    ap.add_argument('--state-in-ram-h', type=int, default=0, metavar='N',
                    help='with --state-in-ram and P auto: the most host cycles a copy\'s passes take '
                         '(instances x P; foldsim-fold-static state-in-ram-h; 0: no bound)')
    ap.add_argument('--pass-split', default='', metavar='CLASS:P,...',
                    help='these classes (globs; CLASS:P[:S]): the isomorphic fanout-free cones (lanes) of '
                         'the logic only registers\' next values use run on ceil(R/P) shared lanes, one '
                         'replica a pass of S host cycles after the state pass, from its leaves captured '
                         'there; those registers are written (P + 1) x S host cycles after it. '
                         'foldsim_multicycle.xdc gives the flow the passes\' paths (foldsim-fold-static)')
    ap.add_argument('--staged-links', action='store_true',
                    help="with --static: an early link of one producer instance in two registers, "
                         'copied at a fixed position of the frame, where the schedule allows '
                         '(foldsim-fold-static)')
    ap.add_argument('--staged-link-memories', action='store_true',
                    help="with --staged-links: the staged links of one producer port to one reader class "
                         "keep their first registers as one distributed-RAM memory, each link's second "
                         "register loaded from it at its own copy position (foldsim-fold-static)")
    ap.add_argument('--staged-link-direct', action=argparse.BooleanOptionalAction, default=True,
                    help="with --staged-links: a reader of one instance reads a staged link's second register "
                         'in place, with no read register of its own (the copy a host cycle later in the frame): '
                         'two flops a link bit instead of three (foldsim-fold-static staged-link-direct)')
    ap.add_argument('--drop-dead-inputs', action=argparse.BooleanOptionalAction, default=True,
                    help='with --static: a model input its body never reads takes no link (no storage, no read '
                         'register) (foldsim-fold-static drop-dead-inputs)')
    ap.add_argument('--share-links', action='store_true',
                    help='with --static: outputs of a model driven by the same value (a bus broadcast '
                         'to several children) share one link (foldsim-fold-static)')
    ap.add_argument('--registered-links', default='', metavar='CLASS,...',
                    help='with --zero-latency-links: classes (globs) whose links a reader always takes '
                         "from its read register, never in their producer's host cycle: a class whose "
                         "late outputs end a deep path (foldsim-fold-static)")
    ap.add_argument('--no-share-link-writes', action='store_true',
                    help="with --static: write each reader's link from the producer's bits in the "
                         'pass, not a host cycle late from one register of them (foldsim-fold-static)')
    ap.add_argument('--page', default='', metavar='P|MODEL:P,...',
                    help='with --static: paged register state (foldsim-fold-static page), or auto: the '
                         'paging that fits the V80 region at the shortest frame (foldsim_degree.py '
                         'choose_pages). A '
                         "copy of several instances keeps its registers in a page RAM per "
                         'region and moves an instance\'s state in and out P host cycles at a '
                         'time, double-buffered; a count pages every model, else per model')
    ap.add_argument('--page-memory-bits', type=int, metavar='N',
                    help='with --page: memories read combinationally of at most N bits page as '
                         'rows with the registers (foldsim-fold-static page-memory-bits; default '
                         '4096, 0: registers only)')
    ap.add_argument('--state', choices=('auto',),
                    help="with --static: where each class's state lives, priced "
                         '(foldsim_degree.py choose_state): on chip (flops, distributed, block or '
                         'ultra RAM), paged on chip (--page, larger memories as rows: --page-rows), '
                         'or in HBM (virtual memories, pages off chip), the least state off chip '
                         'that lets the fold place and route on the V80 region at the shortest '
                         'frame, H projected; the choice in <out>/state.txt')
    ap.add_argument('--state-copy-budget', default='0.75', metavar='FRAC[:SLR]',
                    help="with --state auto: the state-home policy's budget per class copy: its LUTs "
                         '(its logic, its stores\' LUTs and LUTRAM, synthesized: --state-calibration) at most '
                         'FRAC of the smallest SLR it may sit in (or the SLR named) of --slr-region (the V80\'s '
                         'by default), its block and ultra RAM within the region\'s margin of it; a copy over '
                         'moves stores to block or ultra RAM first (registered reads), then to HBM; default '
                         '0.75, 0: none')
    ap.add_argument('--state-tie', type=float, default=0.0, metavar='F',
                    help='with --state auto: the polished storage choices whose peak pool use is within F '
                         '(a fraction, e.g. 0.005) of the best are ties, broken by the least summed use on chip, '
                         'so that a cost change far below the calibration error never flips the plan '
                         '(default 0: off, the least peak alone; 0.005 recommended): 11-20')
    ap.add_argument('--state-home', choices=('any', 'onchip', 'hybrid'), default='any',
                    help="with --state auto: onchip: the policy never moves state off chip (no virtual memories or "
                         "pages in HBM chosen; the HBM tier's relief is not admissible), e.g. the rule that up to 16 "
                         "SMs the state lives in block / ultra RAM; any (default): on chip first, then HBM; "
                         "hybrid: records on chip -- every register store in ultra RAM where "
                         'it can (read in instance order), pages and memories below --hybrid-row-bits on chip -- and '
                         'every memory of at least --hybrid-row-bits an instance that HBM can hold (a registered read) '
                         'as a virtual memory, its rows read from HBM on demand')
    ap.add_argument('--hbm-calibration', default='', metavar='JSON',
                    help="with --state auto: the HBM the card measured (e.g. calibrations/hbm-asl9-20261114.json) "
                         "in place of the policy's assumed 640 B a host cycle and 64-cycle round trip: the sum of "
                         "the SLRs' read rates and the longest round trip, in the mode --hbm-mode names")
    ap.add_argument('--hbm-mode', choices=('busy', 'alone'), default='busy',
                    help="with --hbm-calibration: every SLR's ports moving at once (busy: the loaded round trip) "
                         "or one SLR's (alone: the unloaded one)")
    ap.add_argument('--hybrid-row-bits', type=int, default=4096, metavar='BITS',
                    help='with --state-home hybrid: the memories of at least BITS an instance go to HBM (default '
                         '4096: R26, the RAMs of at most 4 kbit stream with the flip-flops)')
    ap.add_argument('--state-region-budget', default='0.65', metavar='FRAC',
                    help="with --state auto and a copy budget: the whole region's LUTs (copies, level, kernel; "
                         'LUTRAM a LUT each, synthesized) at most FRAC of the region\'s, the state moved into block '
                         'and ultra RAM (then HBM) until it is: headroom under the per-SLR share for whole copies on '
                         'unequal SLRs (8 SMs split at 76 %% left a copy without an SLR); default 0.65, 0: none')
    ap.add_argument('--state-ram-budget', default='', metavar='FRAC',
                    help="with --state auto and a copy budget: the whole region's block and ultra RAM (stores, "
                         'links, kernel) at most FRAC of the region\'s (default: the region\'s margin), the '
                         'stores and links that use RAM least well moved to LUTRAM (or HBM) until it is: RAM '
                         'headroom for whole copies on unequal SLRs, as --state-region-budget is for LUTs')
    ap.add_argument('--state-calibration', default='', metavar='JSON|none',
                    help="with --state auto: the area model's calibration to synthesized LUTs (copies' logic "
                         'and LUTRAM, the level, the kernel beside the simulator: foldsim_degree.py state-fit; '
                         'default calibrations/state-v80-s26b-20261115.json: the 11-14 fit, per-class scales)')
    ap.add_argument('--state-measured', default='', metavar='DIR',
                    help='with --state auto: per class factors from a generation of the same recipe (its out '
                         'dir: state.json and foldsim_sim.mlir), its copies as counted against as priced')
    ap.add_argument('--page-rows', metavar='REGEX',
                    help='with --page: the memories (<model>:<name>) that page as rows whatever '
                         'their size, as --state auto chooses them (foldsim-fold-static page-rows)')
    ap.add_argument('--page-memories', metavar='REGEX',
                    help='with --page: only the memories this regex finds page as rows '
                         '(foldsim-fold-static page-memories)')
    ap.add_argument('--page-hbm-window', type=int, metavar='K',
                    help='with pages off chip: an on-chip window of at most K instances\' pages per '
                         'copy, prefetched K state passes ahead (foldsim-fold-static page-hbm-window)')
    ap.add_argument('--page-hbm-column-bits', type=int, metavar='N',
                    help='with --page and --storage <model>:pages=hbm: the most bits of a page word '
                         'in one virtual memory row (foldsim-fold-static page-hbm-column-bits; '
                         'default 4096)')
    ap.add_argument('--page-engines', metavar='N|auto',
                    help='with pages off chip: the page columns carried by at most N shared engines '
                         '(HBM page streams: one virtual memory of tagged requests each, columns of '
                         'copies whose page traffic falls in other positions sharing one), instead of '
                         'a controller per column; auto: as few as the positions allow '
                         '(foldsim-fold-static page-engines)')
    ap.add_argument('--no-page-masks', action='store_true',
                    help='with --page: a dense page word, a register under an enable writing its old '
                         'value where the enable is low, instead of byte write masks by enable '
                         '(foldsim-fold-static page-masks=false)')
    ap.add_argument('--register-state-entries', type=int, metavar='N',
                    help='with --static: per-instance state of copies with at most N instances in flops, '
                         'deeper in distributed RAM (default 2; 0: always distributed RAM)')
    ap.add_argument('--ready-levels', choices=('off', 'auto', 'always', 'rank'), default='auto',
                    help='with --static: split a model\'s ready outputs into ready passes by '
                         'level where one ready pass per model leaves the frame with a cycle '
                         '(auto), never (off), for every choice of ready passes (always), or '
                         'for every choice a pass per rank, never merged (rank: a test)')
    ap.add_argument('--unstaged-env', action='store_true',
                    help="with --static: the endpoints take a token in the host cycle it is offered "
                         "(the kernel's memory endpoints unstaged)")
    ap.add_argument('--announced-env', action='store_true',
                    help="with --static: every input channel has a <name>_soon beside its valid, on which an "
                         "endpoint says a host cycle ahead that it offers the channel's next token (the kernel's "
                         "memory endpoints do in the host cycle they finish a target cycle); the frame starts on "
                         "it, so the environment's round trip is a host cycle shorter. An endpoint that leaves "
                         "_soon low is still exact (foldsim-fold-static announced-env)")
    ap.add_argument('--split-struct-ports', action='store_true',
                    help='(FoldScout) every port of struct type of a class, input or output, one port per leaf '
                         'field by name, before the models are cut (foldsim-split-wired-outputs structs): a '
                         'record between two models is a port a field, each its own width\'s, where a word\'s '
                         'fields move with the widths of the others')
    ap.add_argument('--split-wired-outputs', default='', metavar='MODULE:PORT,...',
                    help='(FoldScout) these output ports, each put together by wiring from several values (a '
                         'word of a class\'s results, an array of packed structs), one port per field, before the '
                         'models are cut (foldsim-split-wired-outputs): fields whose widths follow a parameter '
                         'at different rates move in the word, and each field alone is its width\'s')
    ap.add_argument('--model-wiring-reader', action='store_true',
                    help='with --model-wiring: the wiring made in the reader where the instance is the only '
                         'one of its module (foldsim-model-wiring reader): producer to reader, no pass of the '
                         'holder\'s model between')
    ap.add_argument('--whole-inputs', default='', metavar='INSTANCE_PORT,...',
                    help='(FoldScout) these outputs of the classes\' instances (<instance>_<port>, as the '
                         'parent\'s model names its input for them) are taken whole by the parent\'s model, '
                         'the bits that are constants in the class with them (foldsim-extract-models '
                         'whole-inputs): which bits are constants follows a parameter, and an input per run of '
                         'the others would be other ports at another value')
    ap.add_argument('--model-wiring', default='', metavar='MODULE:CLASS:PORT,...',
                    help='FoldScout: in MODULE, the input PORT of every instance of CLASS is made in '
                         'MODULE\'s model, not wired in its netlist (foldsim-model-wiring): wiring that '
                         'follows a parameter, which the size path then generalizes')
    ap.add_argument('--widen-ports', default='', metavar='MODULE:PORT=BITS,...',
                    help='FoldScout: the port PORT of MODULE, with the whole link it is on, is an integer of '
                         'BITS bits, the design\'s bits its low ones (foldsim-widen-ports): a port that has '
                         'more bits at a smaller value of a parameter than at the largest')
    ap.add_argument('--lane-scan', action='store_true',
                    help='fold the top\'s per-child glue: the instances of each class with at least '
                         '--lane-scan-min instances in the top (or of --lane-scan-modules) are lanes; '
                         'their per-lane logic becomes a lane cell class <top>_lane_<module>, the reductions '
                         'across them zero-latency scans through its instances (foldsim-lane-scan; needs '
                         '--zero-latency-links --zero-latency-chains)')
    ap.add_argument('--lane-scan-modules', default='', metavar='M,...',
                    help='with --lane-scan: the lane modules (default: every module with enough instances)')
    ap.add_argument('--lane-scan-min', type=int, default=4, metavar='N',
                    help='with --lane-scan: the fewest instances that make lanes (default %(default)s)')
    ap.add_argument('--relay-broadcasts', action='store_true',
                    help='FoldScout: an output of one instance that every instance of a class reads (a '
                         "chain's end read back by every lane) passes through the parent's model, so "
                         'that under a run-time count the parent reads the last instance kept and no '
                         'instance reads one left out (foldsim-extract-models relay-broadcasts)')
    ap.add_argument('--zero-latency-chains', action='store_true',
                    help='with --zero-latency-links: every late link, chaining across models within '
                         'a host cycle as the native design does within a cycle')
    ap.add_argument('--zero-latency-links', action='store_true',
                    help='with --static: a reader may take a shallow late link in its '
                         'producer\'s own host cycle')
    ap.add_argument('--copies', default='',
                    help='<model>:<count>,...: models simulated by several threaded copies '
                         '(foldsim-compose, foldsim-fold-static); with --static, `auto`: '
                         'the fastest choice within --lut-budget (foldsim_degree.py), '
                         'reported in <out>/degree.txt')
    ap.add_argument('--lut-budget', type=int, default=0,
                    help='with --copies auto: the most LUTs the simulator may take (0: any)')
    ap.add_argument('--degree-calibration', default='',
                    help='with --copies auto: builds that calibrate the estimate '
                         '(foldsim_degree.py calibrate); the V80\'s, foldsim_v80.json, '
                         'by default, `none` for none')
    ap.add_argument('--degree-estimator', default='foldsim_cost.py', choices=('foldsim_cost.py', 'beacon-area'),
                    help='the area model of --copies / --page / --state auto: the IR cost model (default: '
                         'the calibrations fitted on it) or Beacon\'s area (beacon-estimate-area)')
    ap.add_argument('--degree-max-points', type=int, default=256,
                    help='with --copies auto: schedule every choice up to this many, '
                         'else search them (foldsim_degree.py evaluate)')
    ap.add_argument('--routability', action=argparse.BooleanOptionalAction, default=True,
                    help='with --copies auto: the pick must also route (the V80 routability '
                         'term, foldsim_storage.py: load and the SLRs it spreads over, fewer '
                         'with --slr-groups when a choice has fewer copies than SLRs)')
    ap.add_argument('--storage', default='',
                    help='with --static: the storage of folded state stores, as '
                         '<model>:<store>=<kind>,... (foldsim-fold-static storage; kind a Vivado '
                         'ram_style: registers, distributed, block, ultra); with --copies auto, '
                         '`auto`: a kind per store chosen with the fold degree against the V80 '
                         'region (foldsim_storage.py), else the default rules')
    ap.add_argument('--memory-registers', default='', metavar='auto|off|REGEX',
                    help='memories kept as registers, a register an entry (foldsim-memories-to-'
                         'registers): `auto`, those cheaper so for every copy of their instances '
                         '(foldsim_storage.py: an associative table read at every entry); `off`, '
                         'none; else those whose name or <module>:<name> the regex finds. '
                         'Default: auto with --storage auto, else off. The choice in '
                         '<out>/memory_registers.txt')
    ap.add_argument('--slr-split', action='append', default=[], metavar='GLOB:PARTS[:SLR,...]',
                    help='with --static: each class copy matching GLOB (its <copy>_static module) split into PARTS '
                         'modules at its registers (foldsim_slr_split.py --apply-map: a min-cut of the copy\'s '
                         'netlist that a combinational memory read never crosses; then the foldsim-slr-split pass, '
                         'which copies the little logic a part reads from another into it): no register added, no '
                         'cycle changed. Each part <prefix><copy>_static_p<k> is assigned to the SLR named in order '
                         '(default SLR2,SLR1,SLR0) in <out>/foldsim_floorplan.tcl. Repeatable')
    ap.add_argument('--slr-split-pass', default='',
                    help='foldsim-slr-split options for --slr-split, comma-separated, e.g. crossing=txrx,latency=2,slack=8 (a send and '
                         'a receive register on every crossing, the copy retimed around them, its outputs latency late: '
                         'give the fold the same --split-latency)')
    ap.add_argument('--split-latency', default='', metavar='GLOB:N,...',
                    help='with --static: the classes\' results N host cycles later (fold-static split-latency): the '
                         'schedule and the links\' writes; for a copy split with --slr-split-pass crossing=txrx latency=N')
    ap.add_argument('--split-latency-file', default='', metavar='FILE',
                    help='with --static: per class output its own split-latency (fold-static split-latency-file: '
                         'lines <class> <output> <n>, as foldsim-slr-split crossing=txrx lags= writes them)')
    ap.add_argument('--slr-split-python', default=sys.executable,
                    help='the Python that runs foldsim_slr_split.py (it needs the mtkahypar module)')
    ap.add_argument('--slr-split-options', default='--variants p --imbalance 0.15',
                    help='foldsim_slr_split.py options for --slr-split (the partition; "+" separates them too)')
    ap.add_argument('--slr-groups', action='store_true',
                    help='with --static: the copies in --slr-count groups, each in an SLR '
                         '(Vivado picks which): within --slr-capacity, the shortest frame, '
                         'then the fewest link bits between groups; a link between groups '
                         'registered on both sides and a host cycle later. '
                         '<out>/foldsim_floorplan.tcl assigns each group, for an '
                         'implementation flow to source after synthesis')
    ap.add_argument('--slr-count', type=int, default=3,
                    help='with --slr-groups: the most SLR groups (the V80: 3 SLRs)')
    ap.add_argument('--slr-fill', type=float, default=0, metavar='FRAC',
                    help="with --slr-groups and --slr-region: the fraction of each SLR's LUTs a group may fill "
                         "(default the region's margin), e.g. a fit rule's per-SLR LUT limit")
    ap.add_argument('--slr-charge-links', action='store_true',
                    help='with --slr-groups and --slr-region: each SLR group judged in every resource (LUT sites, '
                         'URAM288, RAMB36, distributed RAM) with what it holds besides its class copies: the on-chip '
                         'storage of the links its classes read and their resident state RAMs (fold-static '
                         'slr-charge-links), --slr-level-reserve and --slr-vmem-charge')
    ap.add_argument('--slr-level-reserve', default='', metavar='lut:N,lutram:N,bram:N,uram:N',
                    help="with --slr-groups, --slr-region and --slr-level: the level's own logic and RAM (beyond the "
                         "links and controllers charged to the classes), taken from its group's SLR first")
    ap.add_argument('--slr-vmem-charge', default='', metavar='lut:N,lutram:N,bram:N,uram:N',
                    help='with --slr-groups and --slr-region: what each virtual memory takes in its class\'s group '
                         '(its ring or read buffer and request glue with --slr-group-vmem), per memory the fold makes '
                         'virtual')
    ap.add_argument('--slr-glue-measured', default='', metavar='JSON',
                    help='with --slr-groups and --slr-region: an earlier build\'s SLR group modules\' own logic per '
                         'class (foldsim_slr_glue.py <gen> --region R -o JSON: link selects, serializers, sequencers, '
                         'crossing registers, rings), each class charged its own in its group (fold-static '
                         'slr-glue-measured)')
    ap.add_argument('--slr-ram-fill', type=float, default=0, metavar='FRAC',
                    help="with --slr-groups and an sll.json as --slr-sites: the fraction of each SLR's URAM288 and "
                         "RAMB36 a group may fill (default the region's margin)")
    ap.add_argument('--slr-capacity', type=int, default=0,
                    help="with --slr-groups: a group's most LUT sites (foldsim_degree.py's "
                         "estimate; default: the V80 dynamic region's, with margin, over "
                         "--slr-count)")
    ap.add_argument('--slr-region', default='', metavar='JSON',
                    help='with --slr-groups: the dynamic region\'s SLRs, unequal (JSON: per SLR its name '
                         'and LUTs, the margin a group may fill and LUT sites per placed LUT; the V80 '
                         'compute shell\'s: foldsim_v80_slr.json, or `v80`): one group per SLR, each '
                         'within its own SLR\'s capacity and assigned to that SLR by name in '
                         '<out>/foldsim_floorplan.tcl; replaces --slr-count and --slr-capacity')
    ap.add_argument('--sll-check', action='store_true',
                    help='with --static and a region (--region or --slr-region): also fail on the SLR check\'s '
                         'refusals other than a straddle (the design past the region\'s placement fill, the SLLs '
                         'projected past a boundary), which are otherwise warnings; with --slr-groups the groups '
                         'also keep the boundary budget (sll_per_boundary x sll_margin) in link bits')
    ap.add_argument('--vmem-engines', choices=('placer', 'auto', 'nmu', 'local', 'flat'), default='placer',
                    help='where the kernel\'s virtual-memory controllers go, for the SLR check '
                         '(foldsim_sll_check.py --vmem-engines) and the floorplan: placer (default), left to the '
                         'placer, the check\'s fitted term; nmu, with the memory NoC ports (the region\'s noc '
                         'section); local, each with its class copy (with --slr-groups, in its SLR group in '
                         '<out>/foldsim_floorplan.tcl), its device-memory master crossing to the NoC ports; auto, '
                         'local where the ports are wider than the master')
    ap.add_argument('--region', default='auto', metavar='JSON',
                    help='with --static: the dynamic region the simulator is placed in (JSON, per SLR its LUTs, '
                         'LUTRAM, URAM and RAMB36 and the margin: foldsim_v80_slr.json, or `v80`). After the fold the '
                         'driver checks the netlist (foldsim_sll_check.py: each copy\'s LUT, LUTRAM, FF, URAM and '
                         'RAMB36 counted on foldsim_sim.mlir, an assignment of whole copies to the SLRs, the SLLs '
                         'each boundary takes; report in <out>/sll/sll.txt): a copy crossing an SLR boundary is a '
                         'GUIDE warning (--slr-policy guide, the default), the design past the placement fill, the '
                         'memories past the region\'s or SLLs past a boundary fail; --slr-policy strict keeps the '
                         '11-08 hard rule (a straddle fails, foldsim_sim.sv renamed foldsim_sim.sv.slr-refused). '
                         'Default `auto`: --slr-region if given, else the V80 compute shell\'s region (the static '
                         'fold\'s target) unless the manifest\'s [platform] device is not an xcv80 part')
    ap.add_argument('--allow-slr-straddle', default='', metavar='REASON',
                    help='with --slr-policy strict, the only override of the SLR rule: the compilation finishes with '
                         'a straddling copy, the reason recorded in <out>/SLR_STRADDLE_APPROVED and foldsim_sim.json '
                         '(slr_straddle_approved); with guide (the default) accepted and ignored (no longer needed)')
    ap.add_argument('--slr-policy', choices=('guide', 'strict'), default='guide',
                    help='with a region (--region): guide (default, 11-08): a class copy crossing an SLR boundary is a '
                         'warning (GUIDE lines: each straddling copy, its resources and SLRs, the projected SLLs per '
                         'boundary, the suggested assignment), foldsim_sim.sv kept; the SLR check\'s physical refusals '
                         '(the design past the placement fill, memories past the region\'s, SLLs past a boundary) '
                         'fail. strict: the 11-08 hard rule (a straddle fails, foldsim_sim.sv renamed '
                         'foldsim_sim.sv.slr-refused, only --allow-slr-straddle overrides it; the other refusals '
                         'fail with --sll-check, else warn)')
    ap.add_argument('--s28-slr2-masters', type=int, default=8, metavar='N',
                    help="with --vmem-controller s28 and --slr-region: the SLR2 region controller's masters the fit "
                         "prices (the flow's binding, vmem_ports.py --s28-slr2-masters; default 8)")
    ap.add_argument('--slr-sites', default='', metavar='JSON',
                    help="with --slr-groups: each copy's LUTs measured on a generated netlist of the same recipe "
                         '(JSON {copy: {"lut": n}}, foldsim_sll_check.py netlist resources) instead of the '
                         "estimate, in LUT sites (the region's sites_per_lut)")
    ap.add_argument('--slr-serialize', default='', metavar='[GLOB:]K,...',
                    help='with --slr-groups: the links between groups of the given classes (globs) carried '
                         'over K host cycles on a K-th of the wires (SLLs), K alone for every class; the '
                         "reader takes them K host cycles later and the producer's passes of a kind are kept "
                         'K apart (foldsim-fold-static slr-serialize); auto[:KMAX] (default 8): each class the '
                         'largest K <= KMAX with K x instances <= the ungrouped modulo lower bound')
    ap.add_argument('--mem-endpoint-slr', default='', metavar='SLR',
                    help='with --slr-groups and --slr-region: the folded memory endpoint (the kernel\'s mem_fold_ep and '
                         'its PC demux mem_pcdemux) pinned in this SLR, beside the target model, on that SLR\'s own HBM '
                         'ports: no target-memory path crosses an SLR (FOLDSIM_MEM_ENDPOINT_SLR in foldsim_sim.vh: the '
                         'flow binds the endpoint\'s 4 masters to MEM_<SLR>_0..3 through the PC demux); the fit model '
                         'counts the kernel but its host control there (as --slr-kernel-slr)')
    ap.add_argument('--slr-kernel-slr', default='', metavar='SLR[:LUTS]',
                    help='with --slr-groups, --slr-region and --slr-sites: LUTS of the measured kernel (default all) '
                         'in that SLR (e.g. the folded memory endpoint beside the target memory ports of SLR1), the '
                         'rest spread over the SLRs by their LUTs')
    ap.add_argument('--slr-assign', default='',
                    help='with --slr-groups: <class>:<group>,...: classes pinned to a group '
                         '(copy j > 0 of a class is <class>_copy<j>)')
    ap.add_argument('--jobs', type=int, default=4,
                    help='with --copies auto: schedules compared at once')
    ap.add_argument('--relay', default='',
                    help='models, or <model>:<model> pairs, whose channels get a relay stage, '
                         'comma-separated (foldsim-compose)')
    ap.add_argument('--static', action='store_true',
                    help='a statically scheduled simulator: every target cycle a frame of '
                         'host cycles fixed at compile time (foldsim-fold-static); the '
                         'options of the token fabric do not apply')
    ap.add_argument('--schedule-only', action='store_true',
                    help='with --static: stop once the schedule is chosen, written to '
                         '<out>/schedule.txt (the --copies given, or one copy per class '
                         'for none or auto); no simulator')
    ap.add_argument('--region-bits', type=int, default=0,
                    help="with --static: the most state bits a region's copy of the slot "
                         'controls drives (foldsim-fold-static)')
    ap.add_argument('--control-fanout', type=int, default=96,
                    help='with --static: the most loads (LUT pins per bit) a copy of the slot '
                         'controls drives; one over it is replicated, the replicas loaded in '
                         'lockstep (foldsim-replicate-controls); 0: none replicated')
    ap.add_argument('--fanout', type=int, default=0,
                    help='with --static: every other register (copies\' state, read selects) of more loads '
                         'than this is replicated the same way, each replica at most this many '
                         '(foldsim-replicate-controls fanout); 0: none')
    ap.add_argument('--fanout-logic', action='store_true',
                    help='with --fanout: one-LUT logic between such a register and its loads (a reset or '
                         'enable decoded from a few flops) copied with each replica')
    ap.add_argument('classes', nargs='*',
                    help='none: the whole target one model of one thread, unthreaded')
    return ap


# FoldScout's run-time inputs of the simulator, as the kernel's configuration
# registers number their kinds (shell/rtl/foldsim_regs.vh FOLDSIM_CFG_KIND_*).
FOLDSCOUT_KINDS = ('count', 'latency', 'chain', 'size', 'input')


def foldscout_inputs(sim_text, ports, schedule):
    """foldsim_sim.json's `foldscout` from the simulator's `foldsim.runtime` and
    `foldsim.runtime_frames` (foldsim-fold-static): each run-time input of the
    simulator in port order -- its name, bits, kind, what it feeds, its legal
    values (least and most; a size's listed keys) and its reset default (the
    design as elaborated, the built maximum) -- and the frame (host cycles a
    target cycle) at the built maximum and at each combination of counts.
    None without run-time inputs."""
    rt = re.search(r'foldsim\.runtime = \[(.*?)\]', sim_text)
    if not rt:
        return None
    width = {p['name']: p['width'] for p in ports if p['dir'] == 'in'}
    order = [p['name'] for p in ports]
    inputs = []
    for e in re.findall(r'"([^"]*)"', rt.group(1)):
        kind, name, what, least, most, init, *values = e.split(':')
        if name not in width:
            sys.exit(f'foldsim: the run-time input {name} is no input of the simulator')
        if width[name] > 32:
            sys.exit(f'foldsim: the run-time input {name} has {width[name]} bits: the kernel\'s configuration '
                     'registers take at most 32')
        x = {'name': name, 'width': width[name], 'kind': kind, 'of': what.split('+'),
             'min': int(least), 'max': int(most), 'default': int(init)}
        if values:
            x['values'] = sorted(int(v) for v in values[0].split('/'))
        inputs.append(x)
    inputs.sort(key=lambda x: order.index(x['name']))
    ii = re.search(r'II = (\d+)', open(schedule).read()) if os.path.exists(schedule) else None
    out = {'inputs': inputs, 'frame': int(ii.group(1)) if ii else None, 'frames': []}
    counted = [x['of'][0] for x in inputs if x['kind'] == 'count']
    # (The fold lists the counts in its own order, the models' as given.)
    fr = re.search(r'foldsim\.runtime_frames = \[(.*?)\]', sim_text)
    # (Every counted model, those counted by another's input or listed on a
    # parameter's among them.)
    names = re.search(r'foldsim\.runtime_counted = \[(.*?)\]', sim_text)
    models = re.findall(r'"([^"]*)"', names.group(1)) if names else counted
    for e in re.findall(r'"([^"]*)"', fr.group(1)) if fr else []:
        counts, frame = e.split(':')
        by = dict(zip(models, (int(n) for n in counts.split(','))))
        out['frames'].append({'counts': by, 'frame': int(frame)})
    return out


# FOLDSIM_PROFILE: the models this run wrote from its netlist, by path: the netlist's digest, the
# pipeline and the models' digest. The profile check takes the build's own models when they are still what
# that pipeline made of that netlist (both digests), instead of making them again; any other content (a later
# writer of the same file) is not taken.
MODELS_MADE = {}
# (And the plain side of the check, started once the pipeline is known: its process, the netlist's digest,
# the pipeline and its output.)
PLAIN_RUN = {}


def file_digest(path):
    import hashlib
    h = hashlib.sha256()
    with open(path, 'rb') as f:
        for b in iter(lambda: f.read(1 << 20), b''):
            h.update(b)
    return h.hexdigest()


def make_models(a, foldsim_opt, flat, pipeline, path, check=True, extra=()):
    """The models of `flat` by `pipeline` into `path` (run's result); under --profile, noted (MODELS_MADE)."""
    r = run([foldsim_opt, flat, *extra, f'--pass-pipeline=builtin.module({",".join(pipeline)})', '-o', path],
            check=check)
    if getattr(a, 'profile', False) and not r.returncode:
        MODELS_MADE[os.path.abspath(path)] = (file_digest(flat), tuple(pipeline), file_digest(path))
    return r


def check_reports(ps, d):
    """FOLDSIM_PROFILE: the check's own runs of a pipeline write its passes' reports (`report=`) into d, not
    over the build's (the plain side's would otherwise be left as the build's)."""
    seen = {}

    def to(m):
        f = seen.setdefault(m.group(2), os.path.join(d, f'{len(seen)}_{os.path.basename(m.group(2))}'))
        return m.group(1) + f
    return [re.sub(r'(\breport=)([^ },]+)', to, p) for p in ps]


def plain_pipeline(passes, d):
    return check_reports(plain_passes(passes) + plain_passes(OPTIMIZE), d)


def profile_plain_start(a, foldsim_opt, flat, passes, out):
    """FOLDSIM_PROFILE: the plain side of the check (the models as the build without --profile makes
    them) started now, beside the rest of the build, which it does not read or write; profile_check takes it
    when the netlist is still the one it read."""
    d = out('profile_check_reports')
    # (A pipeline plain_passes refuses -- a value's plain models missing -- is not started: the check
    # refuses it in its place, after the build's own refusals.)
    try:
        pipeline = plain_pipeline(passes, d)
    except SystemExit:
        return
    shutil.rmtree(d, ignore_errors=True)
    os.makedirs(d)
    path = out('profile_check_plain.mlir')
    cmd = [foldsim_opt, flat, NO_OP_DUMP, f'--pass-pipeline=builtin.module({",".join(pipeline)})', '-o', path]
    print('+', ' '.join(cmd), '&', file=sys.stderr)
    proc = subprocess.Popen(cmd, text=True)
    PLAIN_RUN.update(proc=proc, flat=file_digest(flat), pipeline=tuple(pipeline), path=path, cmd=cmd)

    # (Not taken -- the build ended before its check, or has none: stopped and its files removed.)
    def drop():
        if 'proc' in PLAIN_RUN:
            if proc.poll() is None:
                proc.kill()
            proc.wait()
            for f in (path, d):
                shutil.rmtree(f, ignore_errors=True) if os.path.isdir(f) else (
                    os.path.exists(f) and os.remove(f))
    import atexit
    atexit.register(drop)


def plain_passes(ps):
    """FOLDSIM_PROFILE: a pipeline as the build without --profile runs it: no pass that makes or keeps
    observers (lifted counters, structural events, the observers' check), and each value's models a
    size is generalized over the value's plain models (models_plain.mlir beside its models.mlir, which a
    --models-only --profile run writes)."""
    profile_only = ('foldsim-observers', 'foldsim-lift-counters', 'foldsim-profile-structural')
    out = []
    for p in ps:
        # (--lift-counters cut changes the target: its readouts read zero. The target alone is that cut.)
        if p.startswith('foldsim-lift-counters{cut '):
            out.append('foldsim-lift-counters{cut-only}')
            continue
        if p.startswith(profile_only):
            continue
        p = p.replace('foldsim-remove-dead-state{keep-observers}', 'foldsim-remove-dead-state')
        if p.startswith('foldsim-generalize-sizes{'):
            def own(m):
                f = os.path.join(os.path.dirname(m.group(2)), 'models_plain.mlir')
                if not os.path.exists(f):
                    sys.exit(f'foldsim: --profile: the plain models of {m.group(2)} ({f}, written by its '
                             '--models-only --profile run) are missing: the build\'s check needs them')
                return m.group(1) + f
            p = re.sub(r'((?:variants=|,)\d+=)([^,} ]*models\.mlir)', own, p)
        out.append(p)
    return out


def order_free(text):
    """Each module of `text` (foldsim-opt's printed models) as its ports, the sorted digests of its
    operations, each the digest of its text with every operand the digest of what defines it (a register's
    or a memory's: its name -- the printed SSA name, which the printer gives it from its name attribute --
    and type, which ends the recursion through state; an instance's result: the instance's name and the
    result's place; a port: its name), so two modules compare equal whatever order their operations are in;
    and whether a loop of operations is left that neither state nor an instance cuts (a combinational one, or
    through a memory's read port), or two states of one name: such a module's digests do not determine it, and
    the caller checks it by what it computes instead (never taken as the same unchecked). A value read
    by several operations is shared, not a loop."""
    import collections, hashlib
    ref = re.compile(r'%[\w$.\-]+(?:#\d+)?')
    lhs = re.compile(r'\s*((?:%[\w$.\-]+(?:, )?)+) = (.*)')
    mods, modules, at = {}, [], None
    for line in text.splitlines():
        h = re.match(r'  hw\.module (?:private )?@([\w$.]+)(.*)', line)
        if h:
            at = (h.group(1), h.group(2), [])
            modules.append(at)
        elif line == '  }':
            at = None
        elif at:
            at[2].append(line)
    for name, header, lines in modules:
        defs, ops, keys = {}, [], {}
        cyclic = [False]
        STATE = re.compile(r'seq\.(firreg|firmem|compreg)(?![.\w])')
        NAME = re.compile(r'name (?:= )?"([^"]*)"')
        for line in lines:
            d = lhs.match(line)
            body = d.group(2) if d else line.strip()
            if d and STATE.match(body):
                # (A register or memory by its name: the attribute, or the SSA name the printer gave it from it
                # when it elided the attribute -- one name either way, whichever of two states of one name kept
                # it; the attribute is left out of the operation's text, which has the name so.)
                x = ref.findall(d.group(1))[0]
                named = NAME.search(body)
                keys[x] = (named.group(1) if named else x[1:].split('#')[0]) + ' : ' + body.rsplit(' : ', 1)[-1]
                body = re.sub(r' \{\}', '', NAME.sub('', body, count=1).replace('{, ', '{').replace(', }', '}')
                              .replace('  ', ' '))
                body = f'[{keys[x]}] ' + body
            if d:
                for k, n in enumerate(ref.findall(d.group(1))):
                    defs[n] = (body, k)
            ops.append(body)
        states = dict(keys)
        # (A read port of a memory that reads a cycle late (read latency 1 or more) is state too: its value is
        # what the memory held at the address of a cycle before, so it cuts a loop as a register does. By its
        # memory, told apart from the memory's other read ports by what it reads, as two states of one name.
        # One that reads at once is logic: a loop through it is a loop.)
        for x, (b, _) in defs.items():
            port = re.match(r'seq\.firmem\.read_port (%[\w$.\-]+)\[', b)
            mem = port and defs.get(port.group(1))
            late = mem and re.match(r'\[[^\]]*\] seq\.firmem (\d+), ', mem[0])
            if late and int(late.group(1)) > 0:
                states[x] = 'read ' + states[port.group(1)] + ' : ' + b.rsplit(' : ', 1)[-1]

        def digests(color):
            """Every value's digest, each state's by `color` (what tells it apart), and the operations'."""
            digest, path = {x: 'S' + c for x, c in color.items()}, set()

            def of(v):
                # (Iteratively, a model's logic being deep: depth first, `path` the operations whose operands
                # are being digested. An operand met again while on the path closes a loop; one met again
                # elsewhere -- a value read by two operations of one cone -- is no loop, only shared.)
                stack = [(v, False)]
                while stack:
                    x, done = stack.pop()
                    if done:
                        path.discard(x)
                        body, k = defs[x]
                        text = ref.sub(lambda o: digest.get(o.group(0), o.group(0)), body)
                        digest[x] = 'O' + hashlib.sha1(f'{text}#{k}'.encode()).hexdigest()
                        continue
                    if x in digest or x not in defs:
                        continue
                    if x in path:
                        # (A loop no state or instance cuts: the module is checked by what it computes.)
                        cyclic[0] = True
                        continue
                    body, k = defs[x]
                    inst = re.match(r'hw\.instance "([^"]+)"', body)
                    if inst:
                        # (An instance's result by the instance's name and the result's place: the instance's
                        # own operation, with its operands, is compared as every other.)
                        digest[x] = 'I' + hashlib.sha1(f'{inst.group(1)}#{k}'.encode()).hexdigest()
                        continue
                    path.add(x)
                    stack.append((x, True))
                    stack.extend((o, False) for o in ref.findall(body) if o in defs and o not in digest and o != x)

            out = []
            for body in ops:
                for o in ref.findall(body):
                    of(o)
                out.append(hashlib.sha1(ref.sub(lambda o: digest.get(o.group(0), o.group(0)), body)
                                        .encode()).hexdigest())
            return digest, out

        # A state by its name and type. Two states of one name (an array's elements, split, keep its name)
        # are told apart by what they take next: each state's color refined by the digest of its own
        # operation under the colors so far, until the colors part the states no further. Then a state
        # whose color another state of the module shares is not told apart -- what reads the one could read
        # the other unseen -- and the module's digests do not determine it: checked by what it computes, as
        # one with a loop. (Two circuits the same but for their order part their states alike: the colors
        # are order-free.)
        color = {x: hashlib.sha1(k.encode()).hexdigest() for x, k in states.items()}
        digest, out = digests(color)
        parts = len(set(color.values()))
        while parts < len(color):
            color = {x: hashlib.sha1((c + '|' + ref.sub(lambda o: digest.get(o.group(0), o.group(0)),
                                                       defs[x][0])).encode()).hexdigest()
                     for x, c in color.items()}
            digest, out = digests(color)
            if len(set(color.values())) == parts:
                break
            parts = len(set(color.values()))
        # (Read ports left alike are one read -- one memory, the same address and enable at the same clock: one
        # value, whichever is read. Registers left alike are not told apart.)
        shared = collections.Counter(color.values())
        if any(shared[c] > 1 and not states[x].startswith('read ') for x, c in color.items()):
            cyclic[0] = True
        mods[name] = (header, sorted(out), cyclic[0])
    return mods


def size_variant_dirs(passes):
    """The directories of the values a pipeline's foldsim-generalize-sizes generalizes over (each value's
    X/models.mlir, X/models_plain.mlir), in order, each once."""
    dirs = []
    for p in passes:
        if p.startswith('foldsim-generalize-sizes{'):
            for f in re.findall(r'(?:variants=|,)\d+=([^,} ]*models(?:_plain)?\.mlir)', p):
                if os.path.dirname(f) not in dirs:
                    dirs.append(os.path.dirname(f))
    return dirs


def profile_same(foldsim_opt, profile, plain, profile_file, plain_file, work):
    """FOLDSIM_PROFILE: the profile check's two texts, not the same text: (why, how) -- why they are not the
    same models (None if they are), how they were shown the same. The two built along other ways (the plain
    side with no profiling pass) may hold the same circuits with their operations in another order, which
    the sort keeps: each module's operations compared as a multiset, each with its operands by what they are
    (order_free). A module that differs so may still be one function in two forms: the canonicalizer's
    rewrites do not meet at one form from every order (an extract of a mux of constants pushed through on
    one side, kept whole on the other). Such a module is checked by what it computes (foldscout_function's
    same_function: foldsim-equiv, its inputs and its registers' states the same by name, each output and
    next value the same at every assignment, a solver deciding); one not shown the same refuses."""
    canon = [order_free(t) for t in (profile, plain)]
    # (A module with a loop no state or instance cuts, or with two states of one name, is not determined by
    # its digests: checked by what it computes, as one that differs.)
    loops = [m for side in canon for m, (_, _, cyc) in side.items() if cyc]
    if canon[0] == canon[1] and not loops:
        return None, ', the same circuits with their operations in another order'
    names = sorted(set(canon[0]) | set(canon[1]))
    only = [m for m in names if (m in canon[0]) != (m in canon[1])]
    if only:
        return f'{only[0]}: a module of one side alone', None
    differ = [m for m in names if canon[0][m] != canon[1][m] or m in loops]
    sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
    import foldscout_function
    conditions = set()
    why = foldscout_function.same_function(foldsim_opt, profile_file, plain_file, differ, work,
                                           conditions=conditions)
    if why:
        return f'{", ".join(differ)}: not the same operations, nor shown to compute the same: ' + \
            '; '.join(why[:5]), None
    # (The two sides are one design with and without profiling: what the plain side computes is not
    # undefined anywhere the profile side defines it, so a condition the solver could not check -- a
    # memory's rows only one side has -- is a difference, not a gap in the design: refused.)
    if conditions:
        return (f'{", ".join(differ)}: shown to compute the same only on a condition not checked: '
                + '; '.join(sorted(conditions)[:5])), None
    shutil.rmtree(work, ignore_errors=True)
    return None, (f', {", ".join(differ)} in another form of the same function, shown by what '
                  'it computes (foldsim-equiv)')


def profile_check(a, foldsim_opt, tool, flat, passes, out):
    """FOLDSIM_PROFILE: observers removed = the same models. Exits by name if not."""
    norm = 'builtin.module(hw.module(foldsim-remove-dead-state),canonicalize,foldsim-sort,cse)'
    # (A watched register, foldsim-lift-counters' `reg`, is the target's own under an observer's name:
    # its RTL name again once the observers are stripped.)
    strip = 'foldsim-strip-observers' + (f'{{names={out("profile_events.json")}}}'
                                         if os.path.exists(out('profile_events.json')) else '')
    # (each side's models made once. The profile side: the build's own models (models.mlir) when they
    # are still what passes + OPTIMIZE made of this netlist, its observers stripped -- the models the
    # simulator is built from; else made here. The plain side: started beside the build
    # (profile_plain_start) when the netlist is still the one it read; else made here. Either way the
    # same pipeline of the same netlist, and the reports of the check's own runs kept apart.)
    reports = out('profile_check_reports')
    os.makedirs(reports, exist_ok=True)
    flat_digest = file_digest(flat)
    built = out('models.mlir')
    made = MODELS_MADE.get(os.path.abspath(built))
    reuse = (made is not None and made[:2] == (flat_digest, tuple(passes + OPTIMIZE))
             and made[2] == file_digest(built))
    plain = plain_pipeline(passes, reports)
    texts = []
    for name, src, pipeline in (('profile', built, [strip]) if reuse else
                                ('profile', flat, check_reports(passes + OPTIMIZE, reports) + [strip]),
                                ('plain', flat, plain)):
        models = out(f'profile_check_{name}.mlir')
        if name == 'plain' and PLAIN_RUN:
            proc = PLAIN_RUN.pop('proc')
            rc = proc.wait()
            if PLAIN_RUN['flat'] != flat_digest or PLAIN_RUN['pipeline'] != tuple(plain):
                src = flat
            elif rc:
                raise subprocess.CalledProcessError(rc, PLAIN_RUN['cmd'])
            else:
                src = None
        if src is not None:
            run([foldsim_opt, src, NO_OP_DUMP, f'--pass-pipeline=builtin.module({",".join(pipeline)})',
                 '-o', models])
        run([tool('circt-opt'), models, '--symbol-dce', '--hw-flatten-modules', '--symbol-dce',
             '-o', models + '.flat'])
        run([foldsim_opt, models + '.flat', NO_OP_DUMP, f'--pass-pipeline={norm}', '-o', models])
        os.remove(models + '.flat')
        texts.append(open(models).read())
    how = ''
    if texts[0] != texts[1]:
        why, how = profile_same(foldsim_opt, *texts, out('profile_check_profile.mlir'),
                                out('profile_check_plain.mlir'), out('profile_check_equiv'))
        if why is not None:
            sys.exit('foldsim: --profile: the models without their observers are NOT the models of the build '
                     f'without --profile ({why}): compare {out("profile_check_profile.mlir")} and '
                     f'{out("profile_check_plain.mlir")}')
    print(f'foldsim: profile check: observers removed, the models are the build\'s without --profile '
          f'({texts[0].count(chr(10))} lines{how})', file=sys.stderr)
    for name in ('profile', 'plain'):
        os.remove(out(f'profile_check_{name}.mlir'))
    shutil.rmtree(reports, ignore_errors=True)


def write_foldscout_vh(f, scout):
    """foldsim_sim.vh's FOLDSIM_CFG_*: the run-time inputs for the kernel's
    configuration registers (shell/rtl/foldsim_cfg.sv) -- each input's name,
    bits, kind, legal values and default, the same packed by input (input i
    at bits [i*W +: W], W the field's width) for the block's parameters, the
    simulator's ports bound to the block's values (FOLDSIM_CFG_SIM_PORTS(v):
    input i at v[32*i +: bits]) -- and the frames."""
    xs = scout['inputs']
    if len(xs) > 64:
        sys.exit(f'foldsim: {len(xs)} run-time inputs: the configuration registers take at most 64')
    listed = [v for x in xs for v in x.get('values', [])]
    if len(listed) > 256:
        sys.exit(f'foldsim: {len(listed)} listed values of run-time inputs: the configuration registers list '
                 'at most 256')
    f.write('// FoldScout\'s run-time inputs of the simulator (foldsim_sim.json `foldscout`), in port order,\n'
            '// for the kernel\'s configuration registers (foldsim_cfg.sv). Kinds: 0 count, 1 latency, 2 chain,\n'
            '// 3 size (a key: one of the values listed), 4 input; MIN..MAX the legal values (a size: also\n'
            '// listed), DEFAULT the design as elaborated (the built maximum).\n')
    f.write(f'`define FOLDSIM_CFG_COUNT {len(xs)}\n')
    voff = []
    for i, x in enumerate(xs):
        voff.append(sum(len(y.get('values', [])) for y in xs[:i]))
        f.write(f'`define FOLDSIM_CFG_{i}_NAME "{x["name"]}"\n')
        for key, v in (('W', x['width']), ('KIND', FOLDSCOUT_KINDS.index(x['kind'])), ('MIN', x['min']),
                       ('MAX', x['max']), ('DEFAULT', x['default']), ('NVALUES', len(x.get('values', [])))):
            f.write(f'`define FOLDSIM_CFG_{i}_{key} {v}\n')
        if x.get('values'):
            f.write(f'`define FOLDSIM_CFG_{i}_VALUES {", ".join(str(v) for v in x["values"])}\n')
    packed = lambda w, vs: '{' + ', '.join(f"{w}'d{v}" for v in reversed(vs)) + '}'
    f.write(f'`define FOLDSIM_CFG_WIDTH {packed(8, [x["width"] for x in xs])}\n')
    f.write(f'`define FOLDSIM_CFG_KIND {packed(4, [FOLDSCOUT_KINDS.index(x["kind"]) for x in xs])}\n')
    for key in ('min', 'max', 'default'):
        f.write(f'`define FOLDSIM_CFG_{key.upper()} {packed(32, [x[key] for x in xs])}\n')
    f.write(f'`define FOLDSIM_CFG_NVALUES {packed(8, [len(x.get("values", [])) for x in xs])}\n')
    f.write(f'`define FOLDSIM_CFG_VOFF {packed(8, voff)}\n')
    f.write(f'`define FOLDSIM_CFG_NV_TOTAL {len(listed)}\n')
    f.write(f'`define FOLDSIM_CFG_VALUES {packed(32, listed or [0])}\n')
    f.write('`define FOLDSIM_CFG_SIM_PORTS(v) '
            + ' '.join(f'.{x["name"]} (v[{32 * i} +: {x["width"]}]),' for i, x in enumerate(xs)) + '\n')
    # The frames: at the built maximum, and at each combination of counts (in
    # foldsim_sim.json's order), so that a host can predict a configuration's speed.
    if scout['frame']:
        f.write(f'`define FOLDSIM_CFG_FRAME {scout["frame"]}\n')
    if scout['frames']:
        f.write(f'`define FOLDSIM_CFG_FRAMES {len(scout["frames"])}\n')
        for k, fr in enumerate(scout['frames']):
            f.write(f'`define FOLDSIM_CFG_FRAME_{k} {fr["frame"]}  // '
                    + ', '.join(f'{m} {n}' for m, n in fr['counts'].items()) + '\n')


def main():
    ap = build_parser()
    a = foldsim_manifest.parse_args(ap)
    if a.vport_copy_queue < 32 or a.vport_copy_queue & (a.vport_copy_queue - 1):
        ap.error(f'--vport-copy-queue {a.vport_copy_queue}: a power of two, 32 or more')
    # (An SLR's name, as the floorplan and the flow take it: a bare number reached the floorplan as
    # USER_SLR_ASSIGNMENT 0 and the flow's binding, which reads SLR<n>, ignored it -- 11-23.)
    if getattr(a, 'mem_endpoint_slr', '') and not re.fullmatch(r'SLR\d+', a.mem_endpoint_slr):
        ap.error(f'--mem-endpoint-slr {a.mem_endpoint_slr}: an SLR name (SLR0, SLR1, ...)')
    if a.degree_estimator != 'foldsim_cost.py':
        sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
        import foldsim_degree
        foldsim_degree.set_estimator(a.degree_estimator)
    for opt, v in (('--srcs or --src', a.srcs or a.src), ('--top', a.top), ('--out', a.out)):
        if not v:
            ap.error(f'{opt} is required (on the command line or in the manifest)')
    tool = lambda t: os.path.join(a.circt_bin, t) if a.circt_bin else t
    here = os.path.dirname(os.path.realpath(__file__))
    foldsim_bin = a.foldsim_bin or (here if os.path.exists(os.path.join(here, 'foldsim-opt')) else '')
    foldsim_opt = os.path.join(foldsim_bin, 'foldsim-opt') if foldsim_bin else 'foldsim-opt'
    # FoldScout's options: refused by name before anything is elaborated if this foldsim-opt is
    # built without it (cmake -DFOLDSCOUT_ENABLE=ON), whose passes and fold options then refuse.
    scout = [f'--{o.replace("_", "-")}' for o in ('runtime_counts', 'runtime_latencies', 'runtime_chains',
                                                   'runtime_inputs', 'runtime_sizes', 'runtime_sizes_extra',
                                                   'runtime_sizes_ports', 'runtime_widths', 'runtime_instance_inputs',
                                                   'runtime_enables', 'runtime_enables_follow', 'alternative_of', 'enable_fixed',
                                                   'reconfigurable', 'reserve_values', 'static_part', 'profile_spare',
                                                   'profile_static_tick', 'class_backends',
                                                   'widen_ports', 'runtime_sizes_widen', 'runtime_sizes_fit')
             if getattr(a, o, '')]
    if scout:
        try:
            r = subprocess.run([foldsim_opt, '-', NO_OP_DUMP, '--pass-pipeline=builtin.module(foldsim-canonical-order)',
                                '-o', os.devnull], input='module {}\n', text=True, capture_output=True)
        except OSError:
            r = None
        if r and "FoldScout's" in r.stderr:
            sys.exit(f'foldsim: {", ".join(scout)}: FoldScout\'s, which this foldsim is built without '
                     '(cmake -DFOLDSCOUT_ENABLE=ON)')
    # (Options foldsim gained after FoldScout was built, which FoldScout has not been tested with:
    # refused by name with its options, at any value but the default.)
    if scout:
        untested = [f'--{o.replace("_", "-")}' for o in (
            'class_auto', 'go_partials', 'pp_dirty_writeback', 'pp_idle_skip', 'link_engines',
            'link_pending_counts', 'stream_masters', 'stream_master_bits', 'stream_move_bits',
            'stream_stripe', 'pp_chunk_columns', 'pp_chunk_min_columns', 'slr_cross_cofactor',
            'slr_cross_select', 'slr_group_outputs', 'slr_env_home', 'slr_sll_measured',
            'csf_mailbox_hbm_budget')
            if getattr(a, o, None) not in (None, ap.get_default(o))]
        if untested:
            sys.exit(f'foldsim: {", ".join(scout)} with {", ".join(untested)}: not supported '
                     '(not tested with FoldScout)')
    # FOLDSCOUT_MULTISCHED's option likewise (cmake -DFOLDSCOUT_MULTISCHED=ON, an extension of FoldScout).
    if getattr(a, 'multi_schedule', False) or getattr(a, 'key_schedules', ''):
        try:
            r = subprocess.run([foldsim_opt, '-', NO_OP_DUMP, '--pass-pipeline=builtin.module(foldsim-union-schedules)',
                                '-o', os.devnull], input='module {}\n', text=True, capture_output=True)
        except OSError:
            r = None
        if r and "FOLDSCOUT_MULTISCHED's" in r.stderr:
            if not getattr(a, 'multi_schedule', False):
                sys.exit('foldsim: --key-schedules: FOLDSCOUT_MULTISCHED\'s (separate schedules), '
                         'which this foldsim is built without (cmake -DFOLDSCOUT_MULTISCHED=ON)')
            sys.exit('foldsim: --multi-schedule: FOLDSCOUT_MULTISCHED\'s (separate schedules for run-time enables), '
                     'which this foldsim is built without (cmake -DFOLDSCOUT_MULTISCHED=ON)')
        # (Without --runtime-enables it changes nothing: foldscout passes it to each value's own runs.
        # With run-time counts, latencies, chains, sizes or widths each value's fold carries them as a
        # fold without the enable does -- its count tables, its frame at each combination --, and the
        # values' simulators are united with each value's tables beside its sequencer.)
    # FOLDSCOUT_PR's option likewise (cmake -DFOLDSCOUT_PR=ON, an extension of FoldScout).
    if getattr(a, 'reconfigurable', ''):
        try:
            r = subprocess.run([foldsim_opt, '-', NO_OP_DUMP, '--pass-pipeline=builtin.module(foldsim-reconfig-region)',
                                '-o', os.devnull], input='module {}\n', text=True, capture_output=True)
        except OSError:
            r = None
        if r and "FOLDSCOUT_PR's" in r.stderr:
            sys.exit('foldsim: --reconfigurable: FOLDSCOUT_PR\'s (a class\'s backends as reconfigurable '
                     'regions), which this foldsim is built without (cmake -DFOLDSCOUT_PR=ON)')
        if not getattr(a, 'runtime_enables', '') or not a.static:
            sys.exit('foldsim: --reconfigurable needs --static and --runtime-enables (the backends, the values '
                     'of an enable)')
        if a.reconfigurable not in a.classes:
            sys.exit(f'foldsim: --reconfigurable {a.reconfigurable}: not one of the classes')
        if getattr(a, 'multi_schedule', False):
            sys.exit('foldsim: --reconfigurable with --multi-schedule: not supported (not tested together)')
    if getattr(a, 'profile_spare', ''):
        if not re.fullmatch(r'[1-9]\d*', a.profile_spare):
            sys.exit(f'foldsim: --profile-spare {a.profile_spare}: a number of bits')
        if not getattr(a, 'profile', False) or not getattr(a, 'reconfigurable', ''):
            sys.exit('foldsim: --profile-spare needs --profile and --reconfigurable (FOLDSCOUT_PR)')
        if getattr(a, 'static_part', ''):
            sys.exit('foldsim: --profile-spare with --static-part: the spare is the static part\'s (its build\'s '
                     '--profile-spare)')
    if getattr(a, 'profile_static_tick', False) and (not getattr(a, 'profile', False) or
                                                     not getattr(a, 'reconfigurable', '')):
        sys.exit('foldsim: --profile-static-tick needs --profile and --reconfigurable (FOLDSCOUT_PR)')
    if getattr(a, 'static_part', '') and getattr(a, 'profile', False) and \
            not os.path.exists(os.path.join(a.static_part, 'profile_sources.json')):
        sys.exit(f'foldsim: --static-part {a.static_part}: built without --profile; this build with it would not be '
                 'its static part')
    for o in ('reserve_values', 'static_part'):
        if getattr(a, o, '') and not getattr(a, 'reconfigurable', ''):
            sys.exit(f'foldsim: --{o.replace("_", "-")} needs --reconfigurable (FOLDSCOUT_PR)')
    if getattr(a, 'reconfigurable', ''):
        listed = re.findall(r'(?:^\w+=|:|,)(\d+)', a.runtime_enables)
        both = sorted(set(map(int, listed)) & set(reserved_values(a)))
        if both:
            sys.exit(f'foldsim: --reserve-values: {",".join(map(str, both))} already a value of --runtime-enables')
        if getattr(a, 'static_part', '') and os.path.exists(a.out) and os.path.samefile(a.static_part, a.out):
            sys.exit(f'foldsim: --static-part {a.static_part} is this build\'s --out: the static part to keep would be '
                     'overwritten before it is compared; build into another directory')
        if getattr(a, 'static_part', '') and not os.path.exists(os.path.join(a.static_part, 'reconfig.json')):
            sys.exit(f'foldsim: --static-part {a.static_part}: no reconfig.json there (the output of a --reconfigurable build)')
    if getattr(a, 'runtime_sizes_extra', '') and not getattr(a, 'runtime_sizes', ''):
        sys.exit('--runtime-sizes-extra needs --runtime-sizes')
    # A model generalized over a size parameter (FoldScout): once the models are cut and optimized,
    # before anything reads them.
    if getattr(a, 'runtime_sizes', ''):
        # (Several parameters, each with its models: the specs separated by `;`.)
        sizes = [re.fullmatch(r'([\w$.+]+):(\w+)=(\d+):(\d+=[^,]+(?:,\d+=[^,]+)*)', spec)
                 for spec in a.runtime_sizes.split(';')]
        if not all(sizes):
            sys.exit(f'--runtime-sizes {a.runtime_sizes}: not MODEL[+MODEL...]:PARAM=VALUE:V=FILE,...')
        if not a.static:
            sys.exit('--runtime-sizes needs --static')
        os.makedirs(a.out, exist_ok=True)
        extras = [x.split(':', 1) for x in getattr(a, 'runtime_sizes_extra', '').split(',') if x]
        renames = [x.split(':', 1) for x in getattr(a, 'runtime_sizes_ports', '').split(',') if x]
        a.sizes_plain = list(OPTIMIZE)
        # (Ports of more bits at another value than at this one, the largest: the most, along
        # their links, before the models are generalized over them.)
        if getattr(a, 'runtime_sizes_widen', ''):
            OPTIMIZE.extend([f'foldsim-widen-ports{{ports={a.runtime_sizes_widen}}}',
                             'canonicalize', 'foldsim-sort', 'cse'])
        for m, model in [(m, model) for m in sizes for model in m.group(1).split('+')]:
            extra = ','.join(x[1] for x in extras if x[0] == model)
            ports = ','.join(x[1].rstrip('!') for x in renames if x[0] == model and '=' in x[1])
            # (MODEL:V:PORT, no name: a port the model at V does not have.)
            absent = ','.join(x[1] for x in renames if x[0] == model and '=' not in x[1])
            OPTIMIZE.append(f'foldsim-generalize-sizes{{model={model} param={m.group(2)} value={m.group(3)} '
                            f'variants={m.group(4)}' + (f' extra={extra}' if extra else '')
                            + (f' ports={ports}' if ports else '')
                            + (f' absent={absent}' if absent else '')
                            # (Words whose fields move with the parameter kept spread,
                            # `layout`, as foldscout checked the models; FOLDSCOUT_LAYOUT=0:
                            # low-packed.)
                            + (' select=true' + (' layout=true' if os.environ.get('FOLDSCOUT_LAYOUT', '1') != '0'
                                                 else '')
                               if getattr(a, 'runtime_widths', False) else '')
                            + ' indexed-reads=false'
                            + f' report={os.path.join(a.out, f"sizes_{model}.json")}}}')
        OPTIMIZE.extend(['canonicalize', 'foldsim-sort', 'cse'])
        # (The models checked: their reads by a run-time index one-hot; made
        # indexed selects after, the two shown the same models by the check.)
        a.sizes_checked = list(OPTIMIZE)
        a.sizes_indexed = [model for m in sizes for model in m.group(1).split("+")]
        OPTIMIZE.extend([f'foldsim-indexed-reads{{model={model}}}' for model in a.sizes_indexed]
                        + ['canonicalize', 'foldsim-sort', 'cse'])
    if getattr(a, 'runtime_instance_inputs', ''):
        mapped = collections.OrderedDict()
        for spec in a.runtime_instance_inputs.split(','):
            m = re.fullmatch(r'([\w$.]+):([\w$.]+)=(\w+):(\d+@\d+=\d+(?:/\d+=\d+)*)', spec)
            if not m:
                sys.exit(f'--runtime-instance-inputs {spec}: not MODEL:INPUT=PORT:CONSTANT@KEY=VALUE/...')
            mapped.setdefault(m.group(1, 2, 3), []).append(m.group(4))
        if not a.static:
            sys.exit('--runtime-instance-inputs needs --static')
        for (model, name, port), rows in mapped.items():
            OPTIMIZE.append(f'foldsim-map-input{{model={model} input={name} port={port} '
                            f'values={",".join(rows)}}}')
        OPTIMIZE.extend(['canonicalize', 'foldsim-sort', 'cse'])
    dead_state = 'foldsim-remove-dead-state'
    # FOLDSIM_PROFILE's options: refused by name if this foldsim-opt is built without it
    # (cmake -DFOLDSIM_PROFILE=ON). With them, each model's observers are checked (the target reads
    # none) and given their target cycle once the model is otherwise as it is folded.
    # (--events and --profile-structural make observers: they imply --profile.)
    # (The options as given, for the refusal by name below: --profile, else those that imply it.)
    profile_opts = ['--profile'] if getattr(a, 'profile', False) else []
    profile_opts += [o for o, on in (('--events', getattr(a, 'events', '')),
                                     ('--profile-structural', getattr(a, 'profile_structural', '')),
                                     ('--trace-depth', getattr(a, 'trace_depth', None) is not None),
                                     ('--profile-ring', getattr(a, 'profile_ring', False)),
                                     ('--hold-at', getattr(a, 'hold_at', False)),
                                     ('--trace-compact', getattr(a, 'trace_compact', False))) if on]
    if profile_opts:
        a.profile = True
    if not 1 <= getattr(a, 'profile_width', 16) <= 64:
        sys.exit('foldsim: --profile-width is 1 to 64')
    # (C15 under FOLDSCOUT_MULTISCHED, --profile-self with --multi-schedule or --key-schedules: each schedule's fold
    # builds its own self record, numbered (profile-schedule); the united simulator's outputs are the selected
    # schedule's, so its record is that schedule's, decoded with that schedule's accounting (unite_schedule_profiles).)
    if getattr(a, 'hold_at', False) and (getattr(a, 'multi_schedule', False) or getattr(a, 'key_schedules', '')):
        # (C10: the hold is at one sequencer's frame boundary; a schedule a key has its own.)
        sys.exit('foldsim: --hold-at with --multi-schedule or --key-schedules: not supported (a schedule a key '
                 'has its own sequencer; the hold at one frame boundary is not built for them)')
    without_profile = []

    def built_without_profile():
        # (foldsim-opt built without FOLDSIM_PROFILE refuses its passes by name; asked once.)
        if not without_profile:
            try:
                r = subprocess.run([foldsim_opt, '-', NO_OP_DUMP, '--pass-pipeline=builtin.module(foldsim-observers)',
                                    '-o', os.devnull], input='module {}\n', text=True, capture_output=True)
                without_profile.append("FOLDSIM_PROFILE's" in r.stderr)
            except OSError:
                without_profile.append(False)
        return without_profile[0]
    # C10: --snapshot's import (foldsim-moore-to-hw{parts-report}) is FOLDSIM_PROFILE's: refused by name before it.
    snap_opts = [o for o, k in (('--snapshot', 'snapshot'), ('--snapshot-port', 'snapshot_port'),
                                ('--snapshot-restore', 'snapshot_restore')) if getattr(a, k, False)]
    if snap_opts and built_without_profile():
        sys.exit(f'foldsim: {", ".join(snap_opts)}: FOLDSIM_PROFILE\'s (the snapshot of the target), which this '
                 'foldsim is built without (cmake -DFOLDSIM_PROFILE=ON)')
    if getattr(a, 'profile', False):
        if not a.static:
            sys.exit('foldsim: --profile needs --static')
        if built_without_profile():
            sys.exit(f'foldsim: {", ".join(profile_opts)}: FOLDSIM_PROFILE\'s (profiling of the target), which this '
                     'foldsim is built without (cmake -DFOLDSIM_PROFILE=ON)')
        # (Observers are dead state to the target: kept only when asked for.)
        dead_state = 'foldsim-remove-dead-state{keep-observers}'
        OPTIMIZE[:] = [f'hw.module({dead_state})' if p == 'hw.module(foldsim-remove-dead-state)' else p
                       for p in OPTIMIZE]
        if a.profile_structural:
            # C4: the structural events of every model (its metadata written afresh at each run of the models).
            if a.profile_toggles_chunk < 0:
                sys.exit('foldsim: --profile-toggles-chunk: 0 or more state bits')
            OPTIMIZE.append(f'foldsim-profile-structural{{events={a.profile_structural} width={a.profile_width} '
                            f'toggles-chunk={a.profile_toggles_chunk} '
                            f'report={os.path.join(a.out, "profile_structural.json")}}}')
            if os.path.exists(os.path.join(a.out, 'profile_structural.json')):
                os.remove(os.path.join(a.out, 'profile_structural.json'))
        OPTIMIZE.append(f'foldsim-observers{{tick-bits={a.profile_tick_bits}}}')
    os.makedirs(a.out, exist_ok=True)
    out = lambda f: os.path.join(a.out, f)

    defines, incdirs, files = [], [], []
    if a.srcs:
        read_srcs(a.srcs, defines, incdirs, files)
    defines += ['-D' + d for d in a.define]
    incdirs += ['-I' + d for d in a.incdir]
    files += a.src
    files = rewrite_sources(files, a.rewrite, out('rewritten'))
    # FOLDSIM_PROFILE: the events (C1). Off (no --events / --profile): nothing here runs, the output unchanged.
    a.profile_events = bool(a.events) or bool(getattr(a, 'profile', False))
    if a.profile_events:
        if os.path.exists(out('profile_events.json')):
            os.remove(out('profile_events.json'))
        if a.events:
            sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
            try:
                import foldsim_events
            except ImportError:
                sys.exit('foldsim: --events is FOLDSIM_PROFILE\'s, which this foldsim is built without '
                         '(cmake -DFOLDSIM_PROFILE=ON)')
            files = foldsim_events.inject(files, foldsim_events.read(a.events), out('events_src'))
    design = out('design.mlir')

    def import_design(moore, debuginfo=False):
        run([tool('circt-verilog'), '--ir-moore' if moore else '--ir-hw', f'--top={a.top}',
             '--allow-use-before-declare',
             # (The events' cover labels: read at their source locations.)
             *(['--mlir-print-debuginfo'] if debuginfo else []),
             '--allow-hierarchical-const', '--ignore-uninstantiated-modules', '--detect-memories',
             '--preserve-unpacked-ports',
             *([f'-Xslang=--max-generate-steps={a.max_generate_steps}'] if a.max_generate_steps else []),
             *([f'--max-unroll-trip-count={a.max_unroll_trip_count}'] if a.max_unroll_trip_count else []),
             *defines, *incdirs, *files, '-o', design + '.moore' if moore else design])
    trips = f' max-unroll-trip-count={a.max_unroll_trip_count}' if a.max_unroll_trip_count else ''
    two_step = a.profile_events
    # C10, --snapshot: a register the import makes of a part of a vector (an `always` block per bit) is named after
    # its part, `<signal>__part<lsb>`, not after the vector as its other parts are, and where it is in the vector is
    # in <out>/snapshot_parts.json (foldsim-moore-to-hw{parts-report}): so the import is in two steps.
    snapshot = getattr(a, 'snapshot', False) or getattr(a, 'snapshot_port', False) \
               or getattr(a, 'snapshot_restore', False)
    parts = f' parts-report={out("snapshot_parts.json")}' if snapshot else ''
    if not snapshot and os.path.exists(out('snapshot_parts.json')):
        os.remove(out('snapshot_parts.json'))  # (an earlier build's)
    if not two_step and snapshot:
        import_design(True)
        run([foldsim_opt, design + '.moore', '--pass-pipeline=builtin.module('
             'foldsim-profile-covers{drop=true},'
             f'foldsim-moore-to-hw{{detect-memories=true preserve-unpacked-ports=true{trips}{parts}}})', '-o', design])
        os.remove(design + '.moore')
        two_step = True
    elif not two_step:
        import_design(False)
        # Covers (verification only) left in the design (a cover in a procedure that also assigns registers
        # keeps that procedure from lowering): imported again in two steps, the covers erased in Moore IR
        # (foldsim-profile-covers{drop}), so the design folds as it would without them. A design without
        # covers keeps its one-step import. (C9: asserts, assumes and prints -- $display, $error -- alike.)
        # (Both passes are FOLDSIM_PROFILE's: a foldsim built without it cannot read what the import leaves of
        # them, and refuses the design by name.)
        text = open(design).read()
        if ('verif.' in text or 'sim.proc.print' in text) and built_without_profile():
            sys.exit('foldsim: the design has covers, asserts or prints ($display, $error), which only a foldsim '
                     'built with FOLDSIM_PROFILE folds (cmake -DFOLDSIM_PROFILE=ON); without them, it folds here')
        if 'verif.' in text or 'sim.proc.print' in text:
            import_design(True)
            run([foldsim_opt, design + '.moore', '--pass-pipeline=builtin.module('
                 'foldsim-profile-covers{drop=true},'
                 f'foldsim-moore-to-hw{{detect-memories=true preserve-unpacked-ports=true{trips}}})', '-o', design])
            os.remove(design + '.moore')
            two_step = True
    else:
        import_design(True, debuginfo=True)
        # FOLDSIM_PROFILE, C1: imported to Moore IR, a clocked procedure's covers made counters there
        # (foldsim-profile-covers), lowered as circt-verilog --ir-hw lowers (foldsim-moore-to-hw: the same
        # pipelines and options), then the events made taps (foldsim-profile-events-import); the design
        # printed without its locations.
        width = a.profile_width
        prints = f' prints=true prints-report={out("profile_prints.json")}' if a.profile_prints else ''
        if not a.profile_prints and os.path.exists(out('profile_prints.json')):
            os.remove(out('profile_prints.json'))  # (an earlier build's)
        run([foldsim_opt, design + '.moore', '--pass-pipeline=builtin.module('
             f'foldsim-profile-covers{{width={width}{prints}}},'
             f'foldsim-moore-to-hw{{detect-memories=true preserve-unpacked-ports=true{trips}{parts}}},'
             f'foldsim-profile-events-import{{report={out("profile_taps.json")}}})', '-o', design])
        os.remove(design + '.moore')
    if two_step:
        # (foldsim-opt ends the file with an empty line, circt-verilog does not: the same design, the same text.)
        text = open(design).read()
        if text.endswith('\n\n'):
            with open(design, 'w') as f:
                f.write(text.rstrip('\n') + '\n')

    # A module declared a black box (a core the synthesis flow provides) stays
    # an instance through flattening; foldsim-fame5 folds it by its contract.
    if 'black_box' in open(design).read():
        run([foldsim_opt, design, '--foldsim-black-boxes', '-o', design + '.tmp'])
        os.replace(design + '.tmp', design)

    # FoldScout, --class-backends CLASS=MODULE,...: each backend module elaborated here stands for the class
    # (renamed CLASS, its instances too), so every value's body of the class is one class to the union.
    if getattr(a, 'class_backends', ''):
        cls, sep, mods = a.class_backends.partition('=')
        if not sep or not re.fullmatch(r'[\w$.]+', cls) or not all(re.fullmatch(r'[\w$.]+', m) for m in mods.split(',')):
            sys.exit(f'--class-backends {a.class_backends}: not CLASS=MODULE,...')
        text = open(design).read()
        here = set(re.findall(r'^  hw\.module (?:private )?@([\w$.]+)\(', text, re.M))
        found = [m for m in mods.split(',') if m in here]
        if found and cls in here:
            sys.exit(f'foldsim: --class-backends: {cls} and its backend {found[0]} both elaborated here: a backend '
                     'replaces the class, it is not beside it')
        if len(found) > 1:
            sys.exit(f'foldsim: --class-backends: backends {", ".join(found)} of {cls} both elaborated here')
        if found:
            m = found[0]
            text = re.sub(r'(hw\.module (?:private )?@)' + re.escape(m) + r'\(', r'\g<1>' + cls + '(', text)
            text = re.sub(r'(hw\.instance "[^"]+"(?: sym @\S+)? @)' + re.escape(m) + r'\(', r'\g<1>' + cls + '(', text)
            with open(design, 'w') as f:
                f.write(text)
            print(f'foldsim: --class-backends: {m} elaborated here, as {cls}', file=sys.stderr)
    # FoldScout: a counted model's last instance read first where the shape
    # qualifies (before --class-at: a class of it is no module of the design).
    a.count_read_first = []
    if getattr(a, 'runtime_counts', '') and a.static:
        a.count_read_first = count_read_first(open(design).read(), a.top, a.runtime_counts, a.nest)
    if a.class_at:
        specs = []
        for spec in a.class_at:
            tag, sep, glob = spec.partition('@')
            if not sep or not re.fullmatch(r'[A-Za-z_]\w*', tag) or not glob:
                sys.exit(f'--class-at {spec}: not TAG@GLOB')
            specs.append((tag, glob))
        text, new = class_at(open(design).read(), a.top, specs)
        with open(design, 'w') as f:
            f.write(text)
        named = {m for c in a.classes for m in c.split('+')}
        a.classes = a.classes + [n for n in new if n not in named]
    if getattr(a, 'class_auto', ''):
        n, _, rest = a.class_auto.partition(':')
        ops, _, mode = rest.partition(':')
        if not n.isdigit() or int(n) < 2 or (ops and not ops.isdigit()) or mode not in ('', 'deep'):
            sys.exit(f'--class-auto {a.class_auto}: not N[:OPS[:deep]] (N >= 2)')
        text = open(design).read()
        specs, report = class_auto(text, a.top, {m for c in a.classes for m in c.split('+')},
                                   int(n), int(ops or 40), deep=mode == 'deep',
                                   fused={m for c in a.classes if '+' in c for m in c.split('+')})
        for line in report:
            print(f'foldsim: class-auto: {line}', file=sys.stderr)
        if specs:
            text, new = class_at(text, a.top, specs)
            with open(design, 'w') as f:
                f.write(text)
            a.classes = a.classes + new
    # A class named twice (in the list and by another option's argument) is
    # one class.
    a.classes = list(dict.fromkeys(a.classes))
    groups = [c.split('+') for c in a.classes if '+' in c]
    if any(len(g) != 2 for g in groups):
        sys.exit('a fused class is two modules, A+B')
    modules = [m for c in a.classes for m in c.split('+')]
    # (FoldScout, one value of an enable: a class the design has not at this
    # value is left out of it; the united design has it from another value.)
    if getattr(a, 'alternative_of', '') or getattr(a, 'runtime_enables', ''):
        here = set(re.findall(r'^  hw\.module (?:private )?@([\w$.]+)\(', open(design).read(), re.M))
        absent = [m for m in modules if m not in here]
        if absent:
            print(f'foldsim: {", ".join(absent)}: not in the design at this value (left out)', file=sys.stderr)
            a.classes = [c for c in a.classes if not set(c.split('+')) & set(absent)]
            modules = [m for m in modules if m not in absent]

    # Registers reset asynchronously are stepped a target cycle at a time.
    if 'reset async' in open(design).read():
        run([foldsim_opt, design, '--pass-pipeline=builtin.module(hw.module(foldsim-sync-async-resets))',
             '-o', design + '.tmp'])
        os.replace(design + '.tmp', design)

    # Flat but for the classes.
    flat = out('flat.mlir')
    with open(flat + '.in', 'w') as f:
        f.write(publish(open(design).read(), [a.top] + modules))
    # A RAM that asks for block RAM reads synchronously once its wrapper is
    # flattened into the module that registers its address.
    # A memory whose address registers sit in a class kept as an instance (a
    # deeper fold) gets a copy of them beside it first (foldsim-localize-read-
    # addresses): the class boundary stays. Memories that ask for block RAM
    # always (else the retime fails); unhinted ones (mode auto) only with
    # --localize-read-addresses auto, which may convert more of them.
    run([tool('circt-opt'), flat + '.in', '--symbol-dce', '--hw-flatten-modules', '--symbol-dce',
         '--canonicalize', '--cse', '-o', flat + '.pre'])
    snapshot = getattr(a, 'snapshot', False) or getattr(a, 'snapshot_port', False) \
        or getattr(a, 'snapshot_restore', False)
    if snapshot:
        os.replace(flat + '.in', out('snapshot_flat.mlir.in'))
    else:
        os.remove(flat + '.in')
    loc_mode = ' mode=auto' if a.localize_read_addresses == 'auto' and a.retime_memory_reads is not None else ''
    loc_bits = f' min-bits={a.retime_memory_reads}' if a.retime_memory_reads is not None else ''
    run([foldsim_opt, flat + '.pre',
         f'--pass-pipeline=builtin.module(foldsim-localize-read-addresses{{{loc_mode}{loc_bits} verbose}})',
         '-o', flat + '.loc'])
    os.remove(flat + '.pre')
    retime = f' mode=auto min-bits={a.retime_memory_reads}' if a.retime_memory_reads is not None else ''
    run([tool('circt-opt'), flat + '.loc', f'--seq-retime-firmem-reads=report={out("memories.rpt")}' + retime,
         '--canonicalize', '--cse', '-o', flat])
    os.remove(flat + '.loc')
    # (--snapshot: the same steps, for snapshot_bits to follow each register through them.)
    flat_passes = ['symbol-dce', 'hw-flatten-modules', 'symbol-dce', 'canonicalize', 'cse',
                   f'foldsim-localize-read-addresses{{{loc_mode}{loc_bits}}}',
                   f'seq-retime-firmem-reads{{report={out("snapshot_memories.rpt")}{retime}}}', 'canonicalize', 'cse']
    if a.profile_events:
        # Each tap, now in its class's module or the top, the observer of its kind (foldsim-profile-events).
        width = a.profile_width
        run([foldsim_opt, flat, '--pass-pipeline=builtin.module(foldsim-profile-events'
             f'{{width={width} tick-bits={a.profile_tick_bits} trigger-window={a.profile_trigger_window} '
             f'trigger-latency={a.profile_trigger_latency} '
             + ('assert-stop=true ' if a.profile_assert_stop else '') +
             f'report={out("profile_events.json")}}})',
             '-o', flat + '.ev'])
        os.replace(flat + '.ev', flat)
        # (snapshot_bits follows the registers through it too, its report not written again.)
        flat_passes.append(f'foldsim-profile-events{{width={width} tick-bits={a.profile_tick_bits} '
                           f'trigger-window={a.profile_trigger_window} trigger-latency={a.profile_trigger_latency}'
                           + (' assert-stop=true' if a.profile_assert_stop else '') + '}')
    # The top's per-child glue folded: lanes, a lane cell class, scans.
    if a.lane_scan:
        lanes = f' lanes={a.lane_scan_modules}' if a.lane_scan_modules else ''
        r = run([foldsim_opt, flat, f'--pass-pipeline=builtin.module(foldsim-lane-scan{{module={a.top}{lanes}'
                 f' min-lanes={a.lane_scan_min}}},hw.module({dead_state}),canonicalize,cse)',
                 '-o', flat + '.ls'], check=False, capture_output=True)
        sys.stderr.write(r.stderr)
        if r.returncode:
            sys.exit('foldsim: lane-scan failed')
        os.replace(flat + '.ls', flat)
        flat_passes += [f'foldsim-lane-scan{{module={a.top}{lanes} min-lanes={a.lane_scan_min}}}',
                        f'hw.module({dead_state})', 'canonicalize', 'cse']
        with open(out('lane_scan.txt'), 'w') as f:
            f.write(r.stderr)
        for cell in re.findall(r'^lane-scan: cell (\S+)$', r.stderr, re.M):
            modules.append(cell)
            a.classes.append(cell)
    # A flat module's generate loops outlined: each iteration's registers and the logic that feeds them alone an
    # instance of one module, a class of its own (foldsim-outline-scopes).
    if getattr(a, 'outline_scopes', ''):
        specs = [x for x in a.outline_scopes.split(',') if x]
        r = run([foldsim_opt, flat, '--pass-pipeline=builtin.module(foldsim-outline-scopes{scopes='
                 + ','.join(specs) + '},canonicalize,cse)', '-o', flat + '.os'], check=False, capture_output=True)
        sys.stderr.write(r.stderr)
        if r.returncode:
            sys.exit('foldsim: outline-scopes failed')
        os.replace(flat + '.os', flat)
        for cell in re.findall(r'^outline-scopes: cell (\S+) ', r.stderr, re.M):
            modules.append(cell)
            a.classes.append(cell)
    # (FoldScout: outputs put together by wiring whose fields move between values, a port a field. Before
    # the run-time enable's union: every value's design is split alike, as --alternative-of's is.)
    if getattr(a, 'split_wired_outputs', '') or getattr(a, 'split_struct_ports', False):
        spec = ' '.join(([f'ports={a.split_wired_outputs}'] if getattr(a, 'split_wired_outputs', '') else [])
                        + ([f'structs={",".join(modules)}'] if getattr(a, 'split_struct_ports', False) else []))
        r = run([foldsim_opt, flat, '--pass-pipeline=builtin.module(foldsim-split-wired-outputs'
                 f'{{{spec}}},canonicalize,cse)', '-o', flat + '.swo'],
                check=False, capture_output=True)
        sys.stderr.write(r.stderr)
        if r.returncode:
            sys.exit('foldsim: split-wired-outputs failed')
        # (It runs before every per-value check, which see it on both sides: the design with its ports
        # cut shown the design before the cut, here.)
        rewrite_checked(foldsim_opt, 'split-wired-outputs', flat, flat + '.swo', out('split'), out)
        os.replace(flat + '.swo', flat)
    # FoldScout's run-time enable: every value's design united, each value checked.
    if getattr(a, 'runtime_enables', ''):
        added = unite_enables(a, foldsim_opt, flat, out)
        modules += [m for m in added if m not in modules]
        a.classes = a.classes + [m for m in added if m not in a.classes]
    text = open(flat).read()

    # Each module with class instances, innermost first, becomes a netlist.
    classes = set(modules)
    children = {m: instantiated(text, m, classes) for m in [a.top] + modules}
    order, seen = [], set()

    def visit(m):
        if m in seen:
            return
        seen.add(m)
        for c in sorted(children[m]):
            visit(c)
        if children[m]:
            order.append(m)
    visit(a.top)
    unused = classes - seen
    if unused and getattr(a, 'alternative_of', ''):
        print(f'foldsim: {", ".join(sorted(unused))}: not instantiated at this value (left out)', file=sys.stderr)
        a.classes = [c for c in a.classes if not set(c.split('+')) & unused]
        modules = [m for m in modules if m not in unused]
        classes -= unused
        unused = set()
    if unused:
        sys.exit(f'classes not in {a.top}: {" ".join(sorted(unused))}')
    # Without classes, the target is a netlist of its own logic alone.
    if not order:
        order = [a.top]
    # State no output observes goes before the models are cut (their ports then
    # carry only what is read) and again in each model (OPTIMIZE).
    passes = [f'hw.module({dead_state})']
    if getattr(a, 'profile_row_store', None) and not getattr(a, 'profile', False):
        sys.exit('foldsim: --profile-row-store needs --profile')
    if getattr(a, 'profile_row_read', False) and not (getattr(a, 'profile', False) and a.bubbles):
        sys.exit('foldsim: --profile-row-read needs --profile and --bubbles (the simulator holds itself by bubbles)')
    if getattr(a, 'lift_counters', None) or getattr(a, 'split_counters', None):
        if not getattr(a, 'profile', False):
            sys.exit('foldsim: ' + ('--lift-counters' if getattr(a, 'lift_counters', None) else '--split-counters')
                     + ' needs --profile')
        # (Under a run-time enable: foldsim-observer-values' report, so a counter of only some values is held at
        # zero at the others as an observer is, and a watched one refused.)
        held = out('observer_values.json')
        # (--split-counters: a counter per child of each named counter; without --lift-counters, nothing else.)
        split = ','.join(x.strip() for x in (getattr(a, 'split_counters', None) or '').split(',') if x.strip())
        passes.insert(0, 'foldsim-lift-counters{' + {'watch': 'watch ', 'cut': 'cut '}.get(a.lift_counters, '')
                      + (f'values={held} ' if getattr(a, 'runtime_enable_port', '') and os.path.exists(held) else '')
                      + (f'split={split} ' if split else '')
                      + ('split-only ' if not getattr(a, 'lift_counters', None) else '')
                      + f'report={out("profile_events.json")}}}')
    # C10 restore: the design's hold input (a target cycle that keeps every register and memory), before the
    # models are cut: every model then has it, and the simulator computes what it keeps between frames from a
    # restored state in a cycle with it at 1.
    if getattr(a, 'snapshot_restore', False):
        if not a.static:
            sys.exit('foldsim: --snapshot-restore needs --static')
        passes.insert(passes.index(f'hw.module({dead_state})'), f'foldsim-restore-prime{{top={a.top} '
                                                                       f'report={os.path.abspath(out("restore_prime.json"))}}}')
    # Array registers read only by constant index in these modules: a register per element (absorb-registers can
    # then move one element's state into the model of the logic that reads it alone).
    if getattr(a, 'split_array_registers', ''):
        passes.append(f'hw.module(foldsim-split-array-registers{{modules={a.split_array_registers}}})')
        passes += ['canonicalize', 'cse']
    registers = memory_registers(a, flat, out)
    if registers:
        passes.append(registers)
    for m in order:
        models = f' models={",".join(sorted(children[m]))}' if children[m] else ''
        exclusive = f' absorb-exclusive={a.absorb_exclusive}' if a.absorb_exclusive else ''
        if a.absorb_exclusive and a.absorb_registers:
            exclusive += ' absorb-registers'
            if a.absorb_register_logic:
                exclusive += f' absorb-register-logic={a.absorb_register_logic}'
        direct = ' direct-outputs' if getattr(a, 'direct_outputs', False) else ''
        if getattr(a, 'relay_broadcasts', False):
            direct += ' relay-broadcasts'
        # (FoldScout: models' outputs taken whole, their constant bits with them.)
        if getattr(a, 'whole_inputs', ''):
            direct += f' whole-inputs={a.whole_inputs}'
        passes.append(f'foldsim-extract-models{{module={m}{models} netlist absorb-logic={ABSORB_LOGIC}{exclusive}{direct}}}')
        fused = [g for g in groups if set(g) <= children[m]]
        if fused:
            passes.append(f'foldsim-fuse-models{{module={m} groups={",".join("+".join(g) for g in fused)}}}')
    # (FoldScout: instance inputs whose wiring follows a parameter, made in their module's model.)
    if getattr(a, 'model_wiring', ''):
        passes.append(f'foldsim-model-wiring{{inputs={a.model_wiring}'
                      + (' reader' if getattr(a, 'model_wiring_reader', False) else '') + '}')
    # (FoldScout: links that have more bits at a smaller value of a parameter, at the most bits.)
    if getattr(a, 'widen_ports', ''):
        passes.append(f'foldsim-widen-ports{{ports={a.widen_ports}}}')
    for g in groups:
        if not any(set(g) <= children[m] for m in order):
            sys.exit(f'{"+".join(g)}: not instantiated by the same module')
    # Depth the design's own structure gives a select over many inputs, in every
    # model before it is folded (exact rewrites; the RTL is unchanged).
    if a.prefix_negate:
        passes.append(f'hw.module(foldsim-lower-wide-negation{{min-width={a.prefix_negate}}})')
    if a.narrow_shifts:
        passes.append(f'hw.module(foldsim-narrow-shift-amounts{{min-width={a.narrow_shifts}}})')
    if a.balance_mux:
        passes.append(f'hw.module(comb-balance-mux{{mux-chain-threshold={a.balance_mux}}})')
    if a.compress_adds:
        passes.append(f'hw.module(foldsim-compress-add-trees{{min-operands={a.compress_adds}}})')
    if getattr(a, 'index_class_inputs', False):
        links = (f' inputs-only=false max-producers={a.index_max_producers}'
                 if getattr(a, 'index_class_links', False) else '')
        passes.append(f'foldsim-index-class-inputs{{module={a.top} min-elements={a.index_min_elements}{links} verbose}}')
    compose = f'module={a.top} sim=foldsim_sim'
    # With registered state the next thread is picked a host cycle earlier, from
    # inputs a cycle older: on classes of 16 threads that costs 37.5 % more host
    # cycles than picking in turn, and on s2w4i2 picking in turn costs nothing.
    schedule = a.schedule or ('in-turn' if a.registered_state else 'ready')
    if schedule == 'in-turn':
        compose += ' ready-schedule=false'
    if a.region_loads:
        compose += f' region-loads={a.region_loads}'
    if a.registered_state:
        compose += ' registered-state'
    if a.commit_select:
        compose += ' commit-select'
    if a.state_stages > 1:
        compose += f' state-stages={a.state_stages}'
    if a.staged_ram_writes:
        compose += ' staged-ram-writes'
    if a.pipeline_multipliers:
        compose += ' pipeline-multipliers'
    if a.compact_staging:
        compose += ' compact-staging'
    if a.fold_pipelines:
        compose += ' fold-pipelines'
    if a.idle_slots:
        compose += ' idle-slots'
    if a.pipeline_depth:
        compose += f' pipeline-depth={a.pipeline_depth}'
    if a.memory_loads:
        compose += f' memory-loads={a.memory_loads}'
    if a.channel_depth != 2:
        compose += f' channel-depth={a.channel_depth}'
    if a.domains:
        compose += ' domains'
    if a.copies:
        compose += f' copies={a.copies}'
    if a.commit_enable:
        compose += ' commit-enable'
    if a.block_state_depth:
        compose += f' block-state-depth={a.block_state_depth}'
    if a.banked_tokens:
        compose += ' banked-tokens'
    if a.nest:
        compose += ' nest'
        if a.nest_skew >= 0:
            compose += f' nest-skew={a.nest_skew}'
        if a.nest_control != 'local':
            compose += f' nest-control={a.nest_control}'
        if a.nest_offsets:
            compose += f' nest-offsets={a.nest_offsets}'
    if a.relay:
        compose += f' relay={a.relay}'
    if a.staged_tokens:
        compose += ' staged-tokens'
    sim_input = flat
    if a.axi_spec:
        if not a.static:
            sys.exit('--axi-spec needs --static')
        a.spec_groups = axi_spec_groups(a.top, open(flat).read(), a.axi_spec)
    if getattr(a, 'snapshot_restore', False) and getattr(a, 'spec_groups', ''):
        # (C10: a held simulator's state is exact with spec groups -- the values a frame loads are the ones its own
        # fires chose -- but a restored one starts from its reset's fires: the first D frames after the restore
        # would load the values offered for no fire in the D cycles before, whatever the run's were.)
        sys.exit('foldsim: --snapshot-restore with spec groups (--axi-spec, --spec-groups): not supported (a '
                 'restored simulator chooses the offered values of its first D frames by its reset\'s fires, not '
                 'by the fires of the run it was snapshotted from: their select history is not restored)')
    if a.copies == 'auto' and not a.static:
        sys.exit('--copies auto needs --static')
    if a.vmem_cache_rows is not None:
        if not a.virtual_memories and a.state != 'auto' and not getattr(a, 'vmem_auto_bits', 0) and not getattr(a, 'vmem_auto_instance_bits', 0):
            sys.exit('--vmem-cache-rows needs --virtual-memories (or --state auto, --vmem-auto-bits)')
        if a.vmem_cache_rows != 'auto' and not a.vmem_cache_rows.isdigit():
            sys.exit('--vmem-cache-rows: auto, 0 or a power of two of at least 2')
        vmem_cache_rows([], a.vmem_cache_rows, a.vmem_cache_budget)
    if a.state and not a.static:
        sys.exit('--state needs --static')
    if a.state and a.page == 'auto':
        sys.exit('--state auto chooses the pages: no --page auto with it')
    if a.page and not a.static:
        sys.exit('--page needs --static')
    if a.vmem_group is not None:
        if not a.virtual_memories and a.state != 'auto' and not getattr(a, 'vmem_auto_bits', 0) and not getattr(a, 'vmem_auto_instance_bits', 0):
            sys.exit('--vmem-group needs --virtual-memories (or --state auto, --vmem-auto-bits)')
        if not (a.vmem_group == 'copy' or (a.vmem_group.isdigit() and int(a.vmem_group) >= 1)
                or re.fullmatch(r'(auto|slr|pool)(:[1-9][0-9]*)?', a.vmem_group)
                or re.fullmatch(r'(slr|pool):[1-9][0-9]*~', a.vmem_group)):
            sys.exit('--vmem-group: copy, slr[:K[~]], pool[:K[~]], the memories per controller (at least 1), or auto[:M]')
        if a.vmem_group.startswith('slr') and not a.slr_groups:
            sys.exit('--vmem-group slr needs --slr-groups')
        if a.vmem_group.startswith(('slr', 'pool')) and a.vmem_cache_rows not in (None, '0'):
            sys.exit('--vmem-group slr/pool: no host cache (--vmem-cache-rows)')
    if a.vmem_weights and not (a.vmem_group or '').startswith(('auto', 'slr', 'pool')):
        sys.exit('--vmem-weights needs --vmem-group auto, slr or pool')
    m = a.vmem_row_bytes_min
    if m < 1 or m & (m - 1):
        sys.exit('--vmem-row-bytes-min: a power of two')
    if a.vmem_controller == 's28':
        # the s28 region controllers: class memories alone; the region controllers replace the controller groups,
        # their host caches and their placement (s28 pins each region to its group's SLR itself).
        if not a.virtual_memories:
            sys.exit('--vmem-controller s28 needs --virtual-memories')
        for bad, why in ((a.vmem_group is not None, '--vmem-group'), (a.vmem_cache_rows not in (None, '0'), '--vmem-cache-rows'),
                         (a.vmem_engines != 'placer', '--vmem-engines'),
                         (getattr(a, 'page_engines', 0), '--page-engines'), (getattr(a, 'vmem_rings', 0), '--vmem-rings'),
                         (getattr(a, 'vmem_slr_groups', ''), '--vmem-slr-groups')):
            if bad:
                sys.exit(f'--vmem-controller s28: {why} does not apply (the region controllers group, place '
                         'and bind the memories)')
        a.vmem_row_bytes_min = max(a.vmem_row_bytes_min, 64)
    if a.vmem_controller == 'vport' and a.vmem_row_bytes_min < 64:
        # A static port moves whole 64-byte beats: rows of at least a beat.
        a.vmem_row_bytes_min = 64
    if a.vmem_known_zero_bits != 0 and a.vmem_known_zero_bits < 16:
        sys.exit('--vmem-known-zero-bits: 0 (none) or at least 16')
    if a.storage and not a.static:
        sys.exit('--storage needs --static')
    if a.schedule_only and not a.static:
        sys.exit('--schedule-only needs --static')
    if getattr(a, 'models', '') and not a.static:
        sys.exit('--models needs --static')
    # (Not where a choice is made of the cut models before the fold: those would not be the fold's.)
    if getattr(a, 'models', '') and (a.copies == 'auto' or a.slr_groups or a.page == 'auto' or a.state == 'auto'
                                     or getattr(a, 'runtime_sizes', '') or getattr(a, 'runtime_instance_inputs', '')
                                     or getattr(a, 'key_schedules', '') or getattr(a, 'multi_schedule', False)):
        sys.exit('foldsim: --models with a choice made of the cut models (--copies, --page or --state auto, SLR '
                 'groups, run-time sizes or instance inputs, several schedules): not built')
    if getattr(a, 'domain_merge_lut', 0) and not getattr(a, 'physical_domains', False):
        sys.exit('--domain-merge-lut needs --physical-domains')
    # The SLR check's region (--region): the check runs on every static fold's netlist (--slr-policy).
    region = check_region(a)
    if a.static:
        fold = f'module={a.top} sim=foldsim_sim report={out("schedule.txt")}'
        if a.region_bits:
            fold += f' region-bits={a.region_bits}'
        # (--runtime-sizes: every value checked before a schedule, a choice
        # of copies or a simulator is made of the generalized models.)
        # (FOLDSIM_PROFILE: the check's plain side starts now, beside the rest.)
        if (getattr(a, 'profile', False) and not getattr(a, 'no_profile_check', False)
                and not getattr(a, 'models_only', False) and not a.schedule_only):
            profile_plain_start(a, foldsim_opt, flat, passes, out)
        # (FoldScout's own steps among these, each shown the design before it.)
        steps_checked(a, foldsim_opt, flat, passes + list(getattr(a, 'sizes_plain', None) or OPTIMIZE), out)
        if getattr(a, 'runtime_sizes', ''):
            check_sizes(a, foldsim_opt, flat, passes, out)
        if getattr(a, 'models_only', False):
            # (foldsim_scout.py: the netlist and its models at one value of a
            # parameter, compared with the same at another: nothing
            # of the fold is asked for.)
            make_models(a, foldsim_opt, flat, passes + OPTIMIZE, out('models.mlir'))
            # (FOLDSIM_PROFILE: and the models as the build without --profile has them, for the check of a
            # build whose sizes are generalized over these models: plain_passes.)
            if getattr(a, 'profile', False) and not getattr(a, 'no_profile_check', False):
                run([foldsim_opt, flat, NO_OP_DUMP,
                     f'--pass-pipeline=builtin.module({",".join(plain_passes(passes) + plain_passes(OPTIMIZE))})',
                     '-o', out('models_plain.mlir')])
            return
        if a.schedule_only:
            models = out('models.mlir')
            make_models(a, foldsim_opt, flat, passes + OPTIMIZE, models)
            if a.copies and a.copies != 'auto':
                fold += f' copies={a.copies}'
            # Storage rules that change the schedule (pages kept off chip) apply here too.
            if a.storage and a.storage != 'auto':
                fold += f' storage={a.storage}'
            if a.nest:
                fold += ' nest'
            fold += frame_options(a)
            if a.state == 'auto':
                fold = choose_state(a, foldsim_opt, flat, passes, out, fold)
            fold += ' schedule-only'
            r = run([foldsim_opt, models, NO_OP_DUMP,
                     f'--pass-pipeline=builtin.module(foldsim-fold-static{{{fold}}})', '-o', os.devnull],
                    check=False)
            sys.exit(r.returncode and 'foldsim: no schedule')
        copies, rules = a.copies, a.storage
        if a.storage == 'auto' and copies != 'auto':
            sys.exit('--storage auto needs --copies auto')
        if copies == 'auto':
            copies, chosen = choose_copies(a, foldsim_opt, flat, passes, out)
            if a.storage == 'auto':
                rules = chosen
        if copies:
            fold += f' copies={copies}'
        if rules:
            fold += f' storage={rules}'
        if a.nest:
            fold += ' nest'
        fold += frame_options(a)
        if a.page == 'auto':
            spec, hbm = choose_pages(a, foldsim_opt, flat, passes, out, fold)
            if spec:
                fold += f' page={spec}'
            if hbm:
                m = re.search(r' storage=(\S+)', fold)
                fold = (fold.replace(m.group(0), f' storage={m.group(1)},{",".join(hbm)}') if m
                        else fold + f' storage={",".join(hbm)}')
        if a.state == 'auto':
            fold = choose_state(a, foldsim_opt, flat, passes, out, fold)
        if getattr(a, 'physical_domains', False) and getattr(a, 'domain_merge_lut', 0) > 0:
            fold += domain_merge(a, foldsim_opt, flat, passes, fold, out)
        # (--runtime-sizes: the simulator is built from <out>/models.mlir, the generalized models
        # check_sizes wrote and checked, which foldscout checks against the ones it validated;
        # --runtime-instance-inputs: from the models with the inputs mapped, likewise.)
        sized = bool(getattr(a, 'runtime_sizes', '') or getattr(a, 'runtime_instance_inputs', ''))
        if a.slr_groups or region or sized:
            if a.copies != 'auto':
                make_models(a, foldsim_opt, flat, passes + OPTIMIZE, out('models.mlir'))
            if a.slr_groups:
                fold += slr_options(a, foldsim_opt, out('models.mlir'), fold, out)
        sll_fold = fold
        # (The fold's own planner report, not the SLR check's refold's.)
        if 'state-scratch-device-bits=' in fold:
            fold += f' state-scratch-report={out("state_scratch.json")}'
            if os.path.exists(out('state_scratch.json')):
                os.remove(out('state_scratch.json'))
        rc = f'loads={a.control_fanout}'
        if a.fanout:
            rc += f' fanout={a.fanout}' + (' fanout-logic' if a.fanout_logic else '')
        replicate = f'hw.module(foldsim-replicate-controls{{{rc}}})'
        merge = ([f'hw.module(foldsim-merge-memories{{max-bits={a.csf_merge_links}}})']
                 if getattr(a, 'csf_merge_links', 0) else [])
        roms = ([f'hw.module(foldsim-table-roms{{min-depth={a.table_roms_min_depth} min-bits={a.table_roms}}})']
                if getattr(a, 'table_roms', 0) else [])
        if getattr(a, 'snapshot', False) or getattr(a, 'snapshot_port', False) or getattr(a, 'snapshot_restore', False):
            snapshot_bits(foldsim_opt, flat, passes + list(getattr(a, 'sizes_plain', None) or OPTIMIZE), out, a.top,
                          flat_passes)
            if getattr(a, 'spec_groups', ''):
                snapshot_spec(a, out)
        port = []
        if getattr(a, 'snapshot_own_ports', False) and not getattr(a, 'snapshot_port', False):
            sys.exit('foldsim: --snapshot-own-ports needs --snapshot-port')
        if getattr(a, 'snapshot_port', False):
            if a.copies == 'auto' or getattr(a, 'key_schedules', '') or getattr(a, 'multi_schedule', False):
                sys.exit('foldsim: --snapshot-port with --copies auto or several schedules: not built yet')
            # (With --profile the words go on the profile stream, kind 6: the kernel's path to the host.)
            stream = f' profile={os.path.abspath(out("profile_sources.json"))}' if getattr(a, 'profile', False) else ''
            own = ' own-ports=true' if getattr(a, 'snapshot_own_ports', False) else ''
            port = [f'foldsim-snapshot-port{{map={os.path.abspath(out("snapshot_map.json"))} '
                    f'layout={os.path.abspath(out("snapshot_port.json"))}{stream}{own}}}']
        if getattr(a, 'snapshot_restore', False):
            if a.copies == 'auto' or getattr(a, 'key_schedules', '') or getattr(a, 'multi_schedule', False):
                sys.exit('foldsim: --snapshot-restore with --copies auto or several schedules: not built yet')
            port += [f'foldsim-snapshot-restore{{map={os.path.abspath(out("snapshot_map.json"))} '
                     f'layout={os.path.abspath(out("snapshot_restore.json"))}}}']
        pipeline = passes + OPTIMIZE + [f'foldsim-fold-static{{{fold}}}'] + merge + [SPLIT, replicate] + roms + port + [
                                        'canonicalize', 'foldsim-sort', 'cse']
        if a.copies == 'auto' or a.slr_groups or region or sized:
            sim_input = out('models.mlir')
            pipeline = pipeline[len(passes) + len(OPTIMIZE):]
        if getattr(a, 'models', ''):
            shutil.copyfile(a.models, out('models.mlir'))
            if sim_input != out('models.mlir'):
                sim_input = out('models.mlir')
                pipeline = pipeline[len(passes) + len(OPTIMIZE):]
    else:
        pipeline = passes + OPTIMIZE + [f'foldsim-compose{{{compose}}}', SPLIT,
                                        'canonicalize', 'foldsim-sort', 'cse']
    sim = out('foldsim_sim.mlir')
    # (FoldScout: the fold's own rewrite of the models, which runs after the per-value checks, shown the
    # design before it at every key.)
    if a.static:
        sim_input, pipeline = starts_checked(a, foldsim_opt, sim_input, pipeline, out)
    if getattr(a, 'key_schedules', '') and a.static:
        if getattr(a, 'multi_schedule', False):
            sys.exit('foldsim: --key-schedules with --multi-schedule: one of them')
        key_schedules(a, foldsim_opt, sim_input, pipeline, sim, out)
    elif getattr(a, 'multi_schedule', False) and a.static:
        multi_schedule(a, foldsim_opt, sim_input, pipeline, sim, out)
    else:
        run([foldsim_opt, sim_input, NO_OP_DUMP, f'--pass-pipeline=builtin.module({",".join(pipeline)})',
             '-o', sim])
    if a.static and os.path.exists(out('state_scratch.json')):
        pipeline = scratch_as_built(a, foldsim_opt, sim_input, pipeline, sim, out)
    if a.static and getattr(a, 'link_kind_cost', False) and not getattr(a, 'link_kind_others', ''):
        pipeline = link_kinds_as_built(a, foldsim_opt, sim_input, pipeline, sim)
    split_plan = []
    if a.slr_split:
        if not a.static:
            sys.exit('--slr-split needs --static')
        split_plan = slr_split(a, foldsim_opt, sim, out)
    sim_text = open(sim).read()
    if a.static and a.state == 'auto':
        state_budget_check(a, sim, out)
    # A RAM with a registered read states its read-under-write behavior to
    # Vivado, which otherwise leaves a read colliding with a write undefined.
    run([tool('firtool'), '--format=mlir', sim,
         '--add-vivado-ram-address-conflict-synthesis-bug-workaround', '-o', out('foldsim_sim.sv')])
    if getattr(a, 'reconfigurable', ''):
        reconfig_regions(a, foldsim_opt, tool, sim, out)

    if a.sll_check and not region:
        sys.exit('--sll-check needs --static and a region (--region or --slr-region)')
    if a.slr_groups:
        if not a.static:
            sys.exit('--slr-groups needs --static')
        names = [n for n, _ in slr_region_capacities(a.slr_region)] if a.slr_region else None
        write_slr_groups(open(out('foldsim_sim.sv')).read(), out('foldsim_floorplan.tcl'), names)
        sv_text = open(out('foldsim_sim.sv')).read()
        ngroups = len(set(re.findall(r'^\s+\w+ (foldsim_slr\d+) \(', sv_text, re.M)))
        level = slr_level_group(getattr(a, 'slr_level', None), a.slr_region, ngroups)
        if level is not None and ngroups:
            write_slr_level(out('foldsim_floorplan.tcl'), level, names)
            print(f'foldsim: the simulator level and its environment with SLR group {level}'
                  + (f' ({names[level]})' if names else ''), file=sys.stderr)
        if names and ngroups:
            write_slr_memory_ports(out('foldsim_sp.txt'), a.slr_region, names, ngroups, level)
    if split_plan:
        write_slr_split(split_plan, out('foldsim_floorplan.tcl'))
    if getattr(a, 'physical_domains', False):
        doms = domain_tree(open(out('foldsim_sim.sv')).read())
        with open(out('foldsim_domains.json'), 'w') as f:
            json.dump({'domains': doms}, f, indent=1)
        print(f'foldsim: physical domains: {len(doms)} ({sum(d["parent"] is None for d in doms)} roots) in '
              f'{out("foldsim_domains.json")}', file=sys.stderr)
        if getattr(a, 'domain_pblocks', False):
            names = [n for n, _ in slr_region_capacities(a.slr_region)] if a.slr_region else None
            aff = domain_affinity(doms, open(out('schedule.txt')).read(), names) \
                if os.path.exists(out('schedule.txt')) else {}
            info_j = json.load(open(out('foldsim_sim.json'))) if os.path.exists(out('foldsim_sim.json')) else {}
            k = write_domain_pblocks(doms, names, out('foldsim_domain_pblocks.tcl'),
                                     axis=getattr(a, 'domain_pblock_axis', 'y'), affinity=aff,
                                     adapters=domain_adapters(info_j))
            # (the floorplan the flows source carries them: the data, then the Tcl that applies it)
            if k and os.path.exists(out('foldsim_floorplan.tcl')):
                tcl = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'flow', 'v80', 'domain_pblocks.tcl')
                with open(out('foldsim_floorplan.tcl'), 'a') as f:
                    f.write('# Physical domains as nested soft pblocks (--domain-pblocks).\n')
                    f.write(open(out('foldsim_domain_pblocks.tcl')).read())
                    f.write(open(tcl).read())
            print(f'foldsim: domain pblocks: {k} SLR groups striped ({out("foldsim_domain_pblocks.tcl")})', file=sys.stderr)

    threads = re.search(r'foldsim\.threads = \[(.*?)\]', sim_text).group(1)
    info = {
        'top': a.top,
        'threads': dict(t.strip('"').split('=') for t in re.findall(r'"[^"]*"', threads)),
        'ports': [{'dir': d, 'name': n, 'width': w} for d, n, w in signature(sim_text, 'foldsim_sim')],
    }
    for name, n in info['threads'].items():
        info['threads'][name] = int(n)
    # Static ports (fold-static vport-engines), in the simulator's vp<p>_ order:
    # each its FOLDSIM_VPORT<p>_* parameters (VBa/STATUS 5 item 9).
    vps = re.search(r'foldsim\.vports = \[(.*?)\]', sim_text)
    info['vports'] = []
    for entry in re.findall(r'"([^"]*)"', vps.group(1)) if vps else []:
        info['vports'].append(dict(zip(('DW', 'MW', 'TW', 'OW', 'LMAX', 'COPY', 'NEED_IN', 'HZ', 'BYTES', 'ZERO', 'FS', 'KS'),
                                       (int(x) for x in entry.split(':')))))
        # (--vport-copy-queue: a port with images (COPY) gets a queue of that many entries, a device constant;
        # the others the kernel's 32. The compiler's rooms assume 32: a deeper queue only adds room.)
        q_ = info['vports'][-1]
        q_['QUEUE'] = getattr(a, 'vport_copy_queue', 32) if q_.get('COPY') else 32
    # `vmem-sir-engine` / `vmem-link-engine`: the fixed engines (foldsim_vmem_engine), in
    # the simulator's ve<k>_ order: D, L, FENCE, BW, the rows (beats) and the SLR group
    # of each; their regions after the ports' (vengine_layout, below).
    info['vengines'] = vengines_of(sim_text)
    # Each port's region where the kernel binds the ports to its device-memory
    # masters (no direct HBM channels): after the virtual memories' regions in
    # the kernel's vmem space, at FOLDSIM_VPORT<p>_BASE of the ports' part,
    # 4 KiB aligned; FOLDSIM_VPORT_REGION_BYTES in all.
    info['vport_bases'], off = [], 0
    for q in info['vports']:
        info['vport_bases'].append(off)
        off += -(-q['BYTES'] // 4096) * 4096
    info['vport_region_bytes'] = off
    # Virtual memories, in the simulator's vm<k>_ port order.
    vmems = re.search(r'foldsim\.vmems = \[(.*?)\]', sim_text)
    info['vmem'] = []
    for k, entry in enumerate(re.findall(r'"([^"]*)"', vmems.group(1)) if vmems else []):
        # An optional ninth field: the tag bits at the top of the instance
        # port (an HBM link stream's landing tags; foldsim_vmem TAGW): the
        # controller's instance index is the port's other bits.
        # A tenth, `pages`: an off-chip page column, whose read and write of a
        # host cycle may be of two instances (never in a group).
        name, cls, iw, aw, dw, mw, rf, insts, *tag = entry.split(':')
        info['vmem'].append({'port': f'vm{k}', 'memory': name, 'class': cls, 'inst_width': int(iw),
                             'row_width': int(aw), 'data_width': int(dw), 'mask_width': int(mw),
                             'read_first': rf == '1', 'instances': int(insts)})
        if tag and int(tag[0]):
            info['vmem'][-1]['tag_width'] = int(tag[0])
        if len(tag) > 1 and tag[1] == 'pages':
            info['vmem'][-1]['pages'] = True
    # Each memory's region in the kernel's vmem space (VMEM_INTERFACE.md):
    # row r of instance i at ((r * INSTANCES + i) << log2(ROW_BYTES)), a row
    # its bytes rounded up to a power of two, at least --vmem-row-bytes-min
    # (v7; 64 in v6); regions 4 KiB aligned. A controller of its own has
    # known-zero bits within --vmem-known-zero-bits.
    offset = 0
    for v in info['vmem']:
        row_bytes = max(a.vmem_row_bytes_min, 1 << ((v['data_width'] + 7) // 8 - 1).bit_length())
        size = (v['instances'] << v['row_width']) * row_bytes
        v.update(row_bytes=row_bytes, base=offset, bytes=size)
        v['known_zero'], v['kz_shift'] = vmem_known_zero((1 << v['row_width']) * v['instances'],
                                                         a.vmem_known_zero_bits)
        # An HBM link stream's rows: each written before it is read but in
        # the first frames, whose reads the runtime's cleared image answers;
        # no known-zero bits (a bit a row would be block RAM).
        if v['class'].startswith(('__link', '__pages')):
            v['known_zero'], v['kz_shift'] = 0, 0
        offset += -(-size // 4096) * 4096
    info['vmem_bytes'] = offset
    if getattr(a, 'vmem_controller', 'vmem') == 's28':
        s28 = re.search(r'foldsim\.s28 = \[(.*?)\]', sim_text)
        if not s28 or not info['vmem']:
            sys.exit('foldsim: --vmem-controller s28: the simulator has no S28 memory tree (foldsim.s28)')
        snames = [n for n, _ in slr_region_capacities(a.slr_region)] if a.slr_region else None
        info['s28'] = s28_layout(info['vmem'], re.findall(r'"([^"]*)"', s28.group(1)), snames)
        info['vmem_bytes'] = info['s28']['bytes']
        print('foldsim: vmem s28: ' + '; '.join(
            f'region {r["group"]} ({r["slr"] or "-"}): {len(r["inputs"])} central switches, {len(r["entries"])} memories, '
            f'{r["bytes"]} bytes' for r in info['s28']['regions']), file=sys.stderr)
    if a.vmem_group is not None and info['vmem']:
        weights = json.load(open(a.vmem_weights)) if a.vmem_weights else None
        if a.vmem_group.split(':')[0] in ('slr', 'pool'):
            # Each memory's SLR group, as the controllers' (vmem_slr_of): the fold's own groups, or
            # --vmem-slr-groups'; pool: none (-1), every memory in the pools of its read-during-write order.
            sched_p = open(out('schedule.txt')).read() if os.path.exists(out('schedule.txt')) else ''
            pairs_p = (vmem_slr_map(a.vmem_slr_groups) if getattr(a, 'vmem_slr_groups', '')
                       else schedule_slr_pairs(sched_p))
            slrs_p = (vmem_slr_of({'vmem': info['vmem']}, sched_p, pairs_p) if a.vmem_group.startswith('slr')
                      else [-1] * len(info['vmem']))
            info['vmem_groups'] = vmem_pools(info['vmem'], slrs_p,
                                             a.vmem_known_zero_bits,
                                             int(a.vmem_group.split(':')[1].rstrip('~')) if ':' in a.vmem_group else 1,
                                             weights, vmem_entries(info['vmem'], sched_p), a.vmem_group.endswith('~'))
            if not a.vmem_group.startswith('slr'):
                for g in info['vmem_groups']:
                    g.pop('slr_group', None)
            print(f'foldsim: --vmem-group {a.vmem_group.split(":")[0]}: ' + ', '.join(
                f'g{i} {g["size"]} memories' + (f' of {len(g["classes"])} classes' if g.get('pool') else '')
                for i, g in enumerate(info['vmem_groups'])), file=sys.stderr)
        else:
            info['vmem_groups'] = vmem_groups(info['vmem'], a.vmem_group, weights, a.vmem_known_zero_bits)
        info['vmem_bytes'] = sum(-(-g['bytes'] // 4096) * 4096 for g in info['vmem_groups'])
        if a.vmem_cache_rows is not None:
            pseudo = [{'instances': g['instances'] * g['rows'], 'row_width': 0, 'class': g['class'],
                       'data_width': g['data_width']} for g in info['vmem_groups']]
            for g, n in zip(info['vmem_groups'], vmem_cache_rows(pseudo, a.vmem_cache_rows,
                                                                 a.vmem_cache_budget)):
                g['cache_rows'] = n
        print('foldsim: vmem controllers: ' + ', '.join(
            f'g{i} {"+".join(info["vmem"][k]["port"] for k in g["members"])}'
            + (f' {g["cache_rows"]} lines' if 'cache_rows' in g else '')
            for i, g in enumerate(info['vmem_groups'])), file=sys.stderr)
    elif a.vmem_cache_rows is not None and info['vmem']:
        for v, n in zip(info['vmem'], vmem_cache_rows(info['vmem'], a.vmem_cache_rows,
                                                      a.vmem_cache_budget)):
            v['cache_rows'] = n
        print('foldsim: vmem host caches: ' + ', '.join(
            f'{v["port"]} {v["cache_rows"]} lines ({bram36(v["cache_rows"], v["data_width"]) if v["cache_rows"] else 0:g} RAMB36)'
            for v in info['vmem']), file=sys.stderr)
    # Multicycle copies: their capture-to-end paths, M host cycles, as the
    # flow's timing constraints (foldsim_multicycle.xdc, empty without any).
    mc = re.search(r'foldsim\.multicycle = \[(.*?)\]', sim_text)
    info['multicycle'] = []
    for entry in re.findall(r'"([^"]*)"', mc.group(1)) if mc else []:
        prefix, cycles, caps, ends = entry.split(':')
        info['multicycle'].append({'prefix': prefix, 'cycles': int(cycles),
                                   'capture_bits': int(caps), 'end_bits': int(ends)})
    ps = re.search(r'foldsim\.pass_split = \[(.*?)\]', sim_text)
    splits = []
    for e in re.findall(r'"([^"]*)"', ps.group(1)) if ps else []:
        prefix, span, npasses, hold = e.rsplit(':', 3)
        splits.append({'prefix': prefix, 'span': int(span), 'passes': int(npasses), 'hold_bits': int(hold)})
    if splits:
        info['pass_split'] = splits
    write_multicycle_xdc(info['multicycle'], out('foldsim_multicycle.xdc'), splits)
    if info.get('vmem'):
        info['vmem_forward'] = a.vmem_forward
    # Folded port bundles: the records' layouts (foldsim.ports).
    pf = re.search(r'foldsim\.ports = \[(.*?)\]', sim_text)
    if pf:
        entries = re.findall(r'"([^"]*)"', pf.group(1))
        _, n, cw = entries[0].split(':')
        info['port_bundles'] = {'count': int(n), 'chan_width': int(cw), 'req': [], 'rsp': []}
        for e in entries[1:]:
            kind, name, lo, w = e.split(':')
            info['port_bundles'][kind.lower()].append({'name': name, 'lo': int(lo), 'width': int(w)})
    if a.slr_groups and info.get('s28') and os.path.exists(out('foldsim_floorplan.tcl')):
        write_s28_regions(info['s28'], out('foldsim_floorplan.tcl'))
        print(f'foldsim: vmem s28: {len(info["s28"]["regions"])} region controllers pinned to their groups\' SLRs '
              f'in foldsim_floorplan.tcl', file=sys.stderr)
    if a.slr_groups and getattr(a, 'mem_endpoint_slr', '') and os.path.exists(out('foldsim_floorplan.tcl')):
        with open(out('foldsim_floorplan.tcl'), 'a') as f:
            f.write(f'# The folded memory endpoint and its PC demux beside the target model (--mem-endpoint-slr).\n')
            for cell in ('mem_fold_ep', 'mem_pcdemux'):
                f.write(f'set c [get_cells -quiet -hierarchical {cell}]\n'
                        f'if {{[llength $c] == 1}} {{ set_property USER_SLR_ASSIGNMENT {a.mem_endpoint_slr} $c }}\n')
    if a.slr_groups and a.vmem_engines in ('local', 'auto'):
        noc = json.load(open(region)).get('noc', {}) if region else {}
        placed = write_vmem_engines(open(out('foldsim_sim.sv')).read(), info, out('foldsim_floorplan.tcl'),
                                    a.vmem_engines, noc.get('master_bits', VMEM_MASTER_BITS), names)
        info['vmem_engines'] = {'mode': a.vmem_engines, 'local': [c for c, _ in placed]}
        print(f'foldsim: --vmem-engines {a.vmem_engines}: {len(placed)} controllers with their copies '
              f'in foldsim_floorplan.tcl', file=sys.stderr)
    # The fixed engines' regions and SLR groups (FOLDSIM_VENGINE<k>_SLR: the
    # engine's GROUP under --vmem-slr-groups, the numbering of the memories'
    # and ports' groups and of FOLDSIM_VMEM_SLR_NAMES; else -1).
    # (Without --vmem-slr-groups, under --slr-groups: the fold's own groups, as the schedule report lists
    # them, which the fold's page engines already follow -- X64 11-20.)
    sched_text = open(out('schedule.txt')).read() if os.path.exists(out('schedule.txt')) else ''
    slr_pairs = (vmem_slr_map(a.vmem_slr_groups) if getattr(a, 'vmem_slr_groups', '')
                 else schedule_slr_pairs(sched_text))
    info['vengine_align'], info['vengine_region_bytes'] = vengine_layout(
        info['vengines'], bool(slr_pairs))
    if slr_pairs and (info.get('vmem') or info.get('vports') or info['vengines']):
        # Each controller's SLR group (foldsim_sim.vh FOLDSIM_VMEM_[G]<k>_SLR), the
        # kernel's masters by SLR and its floorplan (flow/v80/vmem_ports.py); a
        # static port's (FOLDSIM_VPORT<p>_SLR) its page engine's.
        sched = sched_text
        for c, g in zip(info.get('vmem_groups') or info.get('vmem') or [], vmem_slr_of(info, sched, slr_pairs)):
            c['slr_group'] = g
        engines = page_engine_slr(sched, slr_pairs)
        info['vport_slr'] = [engines.get(f'__pages{p_}', -1) for p_ in range(len(info.get('vports') or []))]
        if region:
            info['vmem_slr_names'] = [s_['name'] for s_ in json.load(open(region)).get('slrs', [])]
    if getattr(a, 'hbm_round_trip', 0) and info.get('vmem'):
        sched = open(out('schedule.txt')).read() if os.path.exists(out('schedule.txt')) else ''
        vmem_outstanding(info, sched, a.hbm_round_trip)
    if getattr(a, 'stream_masters', 0) and info.get('vmem'):
        sched = open(out('schedule.txt')).read() if os.path.exists(out('schedule.txt')) else ''
        stream_master_of(info, sched, a.stream_masters, getattr(a, 'stream_move_bits', 0) or 32,
                         getattr(a, 'stream_stripe', 0) or 1)
    scout = foldscout_inputs(sim_text, info['ports'], out('schedule.txt'))
    if scout:
        info['foldscout'] = scout
    # FOLDSIM_PROFILE: the profile stream's sources (foldsim-fold-static profile-report), each field with what
    # the passes that made its observer recorded (<out>/profile_events.json, by name), and the longest sampling
    # period (log2) at which no accumulator can wrap twice between two samples: its bits less its largest
    # increment's, the target-cycle counter's at most.
    if getattr(a, 'profile', False) and os.path.exists(out('profile_sources.json')):
        prof = json.load(open(out('profile_sources.json')))
        # (FOLDSCOUT_MULTISCHED --multi-schedule: each value's fold wrote its own report, of that value's
        # instances alone; the base is the longest value's. An instance some values lack is present at the
        # others only (as a single schedule's `present` says). Its row index is its place in the base's list:
        # a value's list must be the base's first instances, or the rows of the values would not agree.)
        if getattr(a, 'multi_schedule', False) and getattr(a, 'enable_values', None):
            param, _, keys = a.enable_values
            by_key = {k: json.load(open(out(f'profile_sources_{param}_{k}.json'))) for k in keys
                      if os.path.exists(out(f'profile_sources_{param}_{k}.json'))}
            for src in prof['sources']:
                if src.get('kind') not in (1, 2) or 'present' in src:
                    continue
                have = []
                for k, rep in sorted(by_key.items()):
                    mine = next((t for t in rep['sources'] if t.get('class') == src.get('class')
                                 and t.get('copy') == src.get('copy') and t.get('kind') == src.get('kind')
                                 and t.get('record') == src.get('record')), None)
                    insts = mine['instances'] if mine else []
                    if insts != src['instances'][:len(insts)]:
                        sys.exit(f'foldsim: --profile with --multi-schedule: {src.get("class")}: the instances of '
                                 f'{param}={k} ({", ".join(insts)}) are not the first of the longest value\'s '
                                 f'({", ".join(src["instances"])}): rows of the values would not agree; not '
                                 'supported yet')
                    have.append((k, len(insts)))
                if any(n < len(src['instances']) for _, n in have):
                    src['present'] = [{'counts': [], 'values': [k for k, n in have if n > i]}
                                      for i in range(len(src['instances']))]
        if getattr(a, 'profile_spare', '') and not any(src.get('spare') for src in prof['sources']
                                                       if src.get('class') == a.reconfigurable):
            sys.exit(f'foldsim: --profile-spare: {a.reconfigurable} has no observer in any backend, so no row of its '
                     'own to keep a spare in: not supported (give one backend an observer)')
        events = {}
        # (Under run-time sizes the models are generalized over each value's (foldsim-generalize-sizes'
        # variants): an observer of another value's design -- a counter in a generate branch the largest value
        # does not take -- is in that value's reports alone. This build's own first, then each value's.)
        variants, own = size_variant_dirs(passes + OPTIMIZE), set()
        for d in [out('')] + variants:
            for f in ('profile_events.json', 'profile_structural.json'):  # (C1 / C5, and C4's)
                if os.path.exists(os.path.join(d, f)):
                    # (By module and name: two classes may hold observers of one name. A root model is
                    # `<module>_model`.)
                    for e in json.load(open(os.path.join(d, f))):
                        if d == out(''):
                            own.add(e['name'])
                        events.setdefault(e['name'], e)
                        events.setdefault((e.get('module'), e['name']), e)
        period = prof['tick_bits']

        def event_of(cls, name):
            return (events.get((cls, name)) or events.get((cls.removesuffix('_model'), name))
                    or events.get(name, {}))
        # (A lifted register of a struct type that a pass split into a register per field -- foldsim-generalize-
        # sizes names them <name>.<field>: each its own field of the row -- is described by the register's record,
        # the field by the record's counting field of that path.)
        for src in prof['sources']:
            for fld in src['fields']:
                m = re.fullmatch(r'(.*foldsim_obs_[a-z0-9]+__[A-Za-z0-9_]+)\.([A-Za-z0-9_.]+)', fld['name'])
                if m and not event_of(src['class'], fld['name']) and 'fields' in event_of(src['class'], m[1]):
                    fld['split_from'], fld['split_field'] = m[1], m[2]
        for src in prof['sources']:
            for fld in src['fields']:
                cls = src['class']
                e = event_of(cls, fld.get('split_from', fld['name']))
                fld['max_inc'] = int(e.get('max_inc', 1))
                # (C9: an assert's observers: the assert, assert or assume, and count / fired / first. C4: the
                # group of a chunked event, --profile-toggles-chunk: decode --groups sums its fields.)
                for k in ('desc', 'source', 'bounds', 'rtl', 'rtl_lsb', 'assert', 'assert_kind', 'role', 'group',
                          'split_of', 'child', 'split_lsb'):
                    if k in e:
                        fld[k] = e[k]
                if fld['kind'] == 'acc' or fld['kind'].startswith('hist'):
                    period = min(period, (((1 << fld['width']) - 1) // max(1, fld['max_inc'])).bit_length() - 1)
        prof['max_period_log2'] = max(0, period)
        # (C9: a print record's message, for the host: <out>/profile_prints.json, by module and record.)
        if os.path.exists(out('profile_prints.json')):
            prints = {(p_['module'], p_['record']): p_ for p_ in json.load(open(out('profile_prints.json')))}
            for t in prof.get('traces', []):
                # (Records are numbered across the design: a module flattened into the top's model, e.g.
                # Kern_model's `core`, is found by its record alone.)
                p_ = prints.get((t['class'], t['record'])) or prints.get((t['class'].removesuffix('_model'),
                                                                          t['record'])) or \
                    next((q for (m, r), q in prints.items() if r == t['record']), None)
                if p_:
                    t['print'] = {k: p_[k] for k in ('task', 'src', 'pieces', 'fields')}
        # (FoldScout's run-time enable: the input of the selected value, for --value, whether or not the value
        # leaves an instance out; and each field of an observer some values have, those values -- the field is
        # zero, and not the RTL's, at the others: foldsim-observer-values.)
        if getattr(a, 'runtime_enable_port', '') and 'value_input' not in prof:
            prof['value_input'] = a.runtime_enable_port
        if getattr(a, 'runtime_enable_port', '') and os.path.exists(out('observer_values.json')):
            # (Each value's report under run-time sizes too, the values of one name united: a field is left
            # out only at an enable value no size's design has it at.)
            held, regs = {}, {}
            for d in [out('')] + variants:
                if not os.path.exists(os.path.join(d, 'observer_values.json')):
                    continue
                report = json.load(open(os.path.join(d, 'observer_values.json')))
                for into, of in ((held, report['modules']), (regs, report.get('registers', {}))):
                    for m, names in of.items():
                        for n, vs in names.items():
                            into.setdefault(m, {})[n] = sorted(set(into.get(m, {}).get(n, [])) | set(vs))
            for src in prof['sources']:
                mine = held.get(src['class']) or held.get(src['class'].removesuffix('_model')) or {}
                for fld in src['fields']:
                    if fld['name'] in mine:
                        fld['values'] = mine[fld['name']]
                        continue
                    # (A lifted counter of a register only some values' designs have: the RTL's at those values
                    # alone. A dead one (cnt) is held at zero at the others by foldsim-lift-counters{values}, as
                    # an observer is; a watched one (reg) is the target's own register, not held: at the others its
                    # body runs on the selected body's inputs and nothing reads it, so the field is left out there.)
                    e = event_of(src['class'], fld.get('split_from', fld['name']))
                    if e.get('source') == 'lifted' and e.get('rtl') in regs.get(e.get('module'), {}):
                        fld['values'] = regs[e['module']][e['rtl']]
                        fld['held'] = e.get('kind') == 'cnt'
                    # (A child's counter of such a counter: held at zero at the others as the counter's would be.)
                    elif e.get('source') == 'split' and e.get('split_of') in regs.get(e.get('module'), {}):
                        fld['values'] = regs[e['module']][e['split_of']]
                        fld['held'] = True
        # A lifted counter no source holds was lost on the way (a pass that rebuilt its register).
        held = {fld.get('split_from', fld['name']) for src in prof['sources'] for fld in src['fields']}
        gone = sorted({e['rtl'] if e.get('source') == 'lifted' else f"{e['split_of']} ({e['child']}'s)"
                       for n, e in events.items()
                       if isinstance(n, str) and n in own and e.get('source') in ('lifted', 'split')
                       and n not in held})
        if gone:
            sys.exit('foldsim: --lift-counters/--split-counters: not in any model\'s sample row (its register did '
                     'not keep its name through the passes): ' + ', '.join(gone))
        # (A lifted register of a struct type: a field of the profile for each of its counting fields, at its
        # bits of the register's -- a packed struct's, the first field highest -- and of the RTL's.)
        for src in prof['sources']:
            split = []
            for fld in src['fields']:
                cls = src['class']
                e = event_of(cls, fld.get('split_from', fld['name']))
                if e.get('source') != 'lifted' or 'fields' not in e:
                    split.append(fld)
                    continue
                if 'split_from' in fld:
                    # (A field's own register: the record's counting field of its path; one that does not count,
                    # sampled, is no field of the profile, as in the whole register.)
                    m = next((m for m in e['fields'] if m['field'] == fld['split_field']), None)
                    path = fld.pop('split_field')
                    del fld['split_from']
                    if m is None:
                        if any(x['field'].startswith(path + '.') for x in e['fields']):
                            sys.exit(f'foldsim: --lift-counters: {e["rtl"]}: its field {path}, a struct of counting '
                                     'fields, is one register of the row: not supported')
                        continue
                    if m['width'] != fld['width']:
                        sys.exit(f'foldsim: --lift-counters: {e["rtl"]}.{path}: {fld["width"]} bits in the row, '
                                 f'{m["width"]} in the register')
                    split.append(dict(fld, label=f'{e["label"]}.{path}', rtl=e['rtl'], rtl_field=path,
                                      rtl_lsb=e.get('rtl_lsb', 0) + m['lsb'], source='lifted',
                                      desc=f'the design\'s counter {e["rtl"]}.{path}'))
                    continue
                if sum(m['width'] for m in e['fields']) > fld['width'] or \
                        any(m['lsb'] + m['width'] > fld['width'] for m in e['fields']):
                    sys.exit(f'foldsim: --lift-counters: {e["rtl"]}: its fields are not within its sampled bits '
                             f'({fld["width"]})')
                for m in e['fields']:
                    sub = dict(fld, name=f'{fld["name"]}.{m["field"]}', label=f'{fld["label"]}.{m["field"]}',
                               lsb=fld['lsb'] + m['lsb'], width=m['width'], rtl_field=m['field'],
                               rtl_lsb=fld.get('rtl_lsb', 0) + m['lsb'],
                               desc=f'the design\'s counter {e["rtl"]}.{m["field"]}')
                    split.append(sub)
            src['fields'] = split
        # The one check of a profile build: the models with their observers removed are the models of the
        # build without --profile (the target is the target; what the observers cost is ports and state
        # beside it). Both flattened, since an observer that reads another model's signal adds a port.
        if not getattr(a, 'no_profile_check', False):
            profile_check(a, foldsim_opt, tool, flat, passes, out)
        # (C10, --snapshot-port with --profile: the readout's words are a source of the stream, kind 6: records of
        # at most `chunk` words, [47:28] the record's number in the sweep, T the frames started; the order of the
        # words is snapshot_port.json's.)
        if getattr(a, 'snapshot_port', False) and os.path.exists(out('snapshot_port.json')):
            layout = json.load(open(out('snapshot_port.json')))
            if 'stream' in layout:
                st = layout['stream']
                prof['sources'].append({'id': st['id'], 'kind': 6, 'what': 'snapshot', 'words': layout['words'],
                                        'chunk': st['chunk'], 'frames': st['frames'],
                                        'layout': 'snapshot_port.json', 'instances': [], 'fields': []})
        info['profile'] = prof
    with open(out('foldsim_sim.json'), 'w') as f:
        json.dump(info, f, indent=1)
    # The kernel's view of it: how many classes report their finishes, bit c
    # of `profile_finish` for the c-th class of the JSON's `threads`; and
    # whether it takes idle slots (an `advance` input).
    with open(out('foldsim_sim.vh'), 'w') as f:
        f.write('// Generated by foldsim. Do not edit.\n'
                f'`define FOLDSIM_NUM_CLASSES {len(info["threads"])}\n')
        if any(p['name'] == 'advance' for p in info['ports']):
            f.write('`define FOLDSIM_ADVANCE\n')
        # (--announced-env: each input channel has a `_soon`.)
        names = {p['name'] for p in info['ports']}
        if any(p['name'].endswith('_soon') and p['name'][:-5] + '_valid' in names for p in info['ports']):
            f.write('`define FOLDSIM_ANNOUNCED\n')
        if 'port_bundles' in info:
            pf = info['port_bundles']
            f.write(f'`define FOLDSIM_PORTS {pf["count"]}\n')
            f.write(f'`define FOLDSIM_PORTS_CW {pf["chan_width"]}\n')
            for kind in ('req', 'rsp'):
                total = sum(x['width'] for x in pf[kind])
                f.write(f'`define FOLDSIM_PORTS_{kind.upper()}_W {total}\n')
                for x in pf[kind]:
                    f.write(f'`define FOLDSIM_PORTS_{kind.upper()}_{x["name"].upper()}_LO {x["lo"]}\n')
                    f.write(f'`define FOLDSIM_PORTS_{kind.upper()}_{x["name"].upper()}_W {x["width"]}\n')
        if info.get('vports'):
            f.write(f'`define FOLDSIM_VPORTS {len(info["vports"])}\n')
            for p, q in enumerate(info['vports']):
                for k, v in q.items():
                    f.write(f'`define FOLDSIM_VPORT{p}_{k} {v}\n')
                f.write(f'`define FOLDSIM_VPORT{p}_BASE 64\'h{info["vport_bases"][p]:x}\n')
            f.write(f'`define FOLDSIM_VPORT_REGION_BYTES 64\'h{info["vport_region_bytes"]:x}\n')
            for p_, g in enumerate(info.get('vport_slr') or []):
                f.write(f'`define FOLDSIM_VPORT{p_}_SLR {g}\n')
            if info.get('vport_slr') and info.get('vmem_slr_names') and not info['vmem']:
                f.write(f'`define FOLDSIM_VMEM_SLR_NAMES "{" ".join(info["vmem_slr_names"])}"\n')
        write_vengines_vh(f, info['vengines'], info['vengine_align'], info['vengine_region_bytes'])
        if (info['vengines'] and info.get('vmem_slr_names') and not info['vmem']
                and not (info.get('vports') and info.get('vport_slr'))):
            f.write(f'`define FOLDSIM_VMEM_SLR_NAMES "{" ".join(info["vmem_slr_names"])}"\n')
        if getattr(a, 'mem_endpoint_slr', ''):
            f.write(f'`define FOLDSIM_MEM_ENDPOINT_SLR "{a.mem_endpoint_slr}"\n')
        if info.get('s28'):
            write_s28_vh(f, info['s28'])
        elif info['vmem']:
            f.write(f'`define FOLDSIM_VMEM_COUNT {len(info["vmem"])}\n')
            if not a.vmem_forward:
                f.write('`define FOLDSIM_VMEM_FORWARD 0\n')
            # Tagged requests (TAGW, the port's top bits): every memory's
            # TAGW then (0 but the tagged), and every group's.
            tags = any(v.get('tag_width') for v in info['vmem'])
            if tags:
                f.write('`define FOLDSIM_VMEM_TAGS\n')
            pools = any(g.get('pool') for g in info.get('vmem_groups') or [])
            if pools:
                f.write('`define FOLDSIM_VMEM_POOLS\n')
            for k, v in enumerate(info['vmem']):
                for key, d in (('IW', 'inst_width'), ('AW', 'row_width'), ('DW', 'data_width'),
                               ('MW', 'mask_width'), ('INSTANCES', 'instances')):
                    f.write(f'`define FOLDSIM_VMEM_{k}_{key} {v[d]}\n')
                f.write(f'`define FOLDSIM_VMEM_{k}_RDWRF {int(v["read_first"])}\n')
                if tags:
                    f.write(f'`define FOLDSIM_VMEM_{k}_TAGW {v.get("tag_width", 0)}\n')
                f.write(f'`define FOLDSIM_VMEM_{k}_BASE 64\'h{v["base"]:x}\n')
                f.write(f'`define FOLDSIM_VMEM_{k}_ROW_BYTES {v["row_bytes"]}\n')
                if 'vmem_groups' not in info:
                    f.write(f'`define FOLDSIM_VMEM_{k}_KNOWN_ZERO {v["known_zero"]}\n')
                    f.write(f'`define FOLDSIM_VMEM_{k}_KZ_SHIFT {v["kz_shift"]}\n')
                if 'cache_rows' in v:
                    f.write(f'`define FOLDSIM_VMEM_{k}_CACHE_ROWS {v["cache_rows"]}\n')
                if 'group' in v:
                    f.write(f'`define FOLDSIM_VMEM_{k}_GROUP {v["group"]}\n')
                    f.write(f'`define FOLDSIM_VMEM_{k}_GROW {v["group_row"]}\n')
                if pools:
                    # (--vmem-group slr: the member's block in its pool's rows and its own tag bits.)
                    f.write(f'`define FOLDSIM_VMEM_{k}_PBASE {v.get("pool_base", 0)}\n')
                    f.write(f'`define FOLDSIM_VMEM_{k}_PTW {v.get("tag_width", 0)}\n')
            if 'vmem_groups' in info:
                f.write(f'`define FOLDSIM_VMEM_GROUPS {len(info["vmem_groups"])}\n')
                for g, v in enumerate(info['vmem_groups']):
                    for key, d in (('N', 'size'), ('IW', 'inst_width'), ('AW', 'row_width'),
                                   ('DW', 'data_width'), ('MW', 'mask_width'),
                                   ('INSTANCES', 'instances')):
                        f.write(f'`define FOLDSIM_VMEM_G{g}_{key} {v[d]}\n')
                    f.write(f'`define FOLDSIM_VMEM_G{g}_RDWRF {int(v["read_first"])}\n')
                    if pools:
                        f.write(f'`define FOLDSIM_VMEM_G{g}_POOL {int(bool(v.get("pool")))}\n')
                    if tags:
                        f.write(f'`define FOLDSIM_VMEM_G{g}_TAGW {v.get("tag_width", 0)}\n')
                    f.write(f'`define FOLDSIM_VMEM_G{g}_BASE 64\'h{v["base"]:x}\n')
                    f.write(f'`define FOLDSIM_VMEM_G{g}_ROW_BYTES {v["row_bytes"]}\n')
                    f.write(f'`define FOLDSIM_VMEM_G{g}_KNOWN_ZERO {v["known_zero"]}\n')
                    f.write(f'`define FOLDSIM_VMEM_G{g}_KZ_SHIFT {v["kz_shift"]}\n')
                    if 'cache_rows' in v:
                        f.write(f'`define FOLDSIM_VMEM_G{g}_CACHE_ROWS {v["cache_rows"]}\n')
            ctrls = info.get('vmem_groups') or info['vmem']
            if 'vmem_outstanding' in info:
                f.write(f'`define FOLDSIM_VMEM_OUTSTANDING {info["vmem_outstanding"]}\n')
            if 'master' in ctrls[0]:
                key = 'G' if 'vmem_groups' in info else ''
                f.write(f'`define FOLDSIM_VMEM_STREAM_MASTERS {info["stream_masters"]["k"]}\n')
                f.write(f'`define FOLDSIM_VMEM_STREAM_STRIPE {info["stream_masters"].get("stripe", 1)}\n')
                for k, c in enumerate(ctrls):
                    f.write(f'`define FOLDSIM_VMEM_{key}{k}_MASTER {c["master"]}\n')
                    if 'masters' in c:
                        f.write(f'`define FOLDSIM_VMEM_{key}{k}_MASTERS ' + ', '.join(str(j) for j in c['masters']) + '\n')
            if 'slr_group' in ctrls[0]:
                key = 'G' if 'vmem_groups' in info else ''
                for k, c in enumerate(ctrls):
                    f.write(f'`define FOLDSIM_VMEM_{key}{k}_SLR {c["slr_group"]}\n')
                if info.get('vmem_slr_names'):
                    f.write(f'`define FOLDSIM_VMEM_SLR_NAMES "{" ".join(info["vmem_slr_names"])}"\n')
            if getattr(a, 'vmem_controller', 'vmem') == 'vport':
                f.write('`define FOLDSIM_VMEM_VPORT\n')
                for k, v in enumerate(info['vmem']):
                    f.write(f'`define FOLDSIM_VMEM_{k}_BYTES 64\'h{v["bytes"]:x}\n')
                for g, v in enumerate(info.get('vmem_groups', [])):
                    f.write(f'`define FOLDSIM_VMEM_G{g}_BYTES 64\'h{v["bytes"]:x}\n')
            f.write(f'`define FOLDSIM_VMEM_BYTES 64\'h{info["vmem_bytes"]:x}\n')
        if scout:
            write_foldscout_vh(f, scout)
        # (FOLDSIM_PROFILE, --profile: the simulator's prof_* ports, prof_mask and prof_phase this many bits; the
        # kernel's profile registers, shell/rtl/foldsim_prof.sv.)
        if info.get('profile'):
            f.write(f'`define FOLDSIM_PROF_TICK_BITS {info["profile"]["tick_bits"]}\n')
            # (--profile-stall: the simulator's prof_hold, which the kernel ANDs into its `advance`.)
            if any(p['name'] == 'prof_hold' for p in info['ports']):
                f.write('`define FOLDSIM_PROF_HOLD\n')
            # (C10, --hold-at: the simulator's hold_at_* ports, the kernel's PROF_HOLD_* registers.)
            if any(p['name'] == 'hold_at_enable' for p in info['ports']):
                f.write('`define FOLDSIM_PROF_HOLD_AT\n')
            # (C10, --snapshot-port: the readout's start and done, PROF_SNAP_CTRL; its words on the stream.)
            if any(p['name'] == 'snap_start' for p in info['ports']):
                f.write('`define FOLDSIM_PROF_SNAP\n')
            # (C7, a host window: the simulator's input prof_hin, this many bits, and prof_hin_late: the kernel's
            # PROF_HIN_* registers. C9, --profile-assert-stop: its sticky prof_assert, PROF_ASSERT.)
            hin = [p for p in info['ports'] if p['name'] == 'prof_hin']
            if hin:
                if hin[0]['width'] > 32 * 32:
                    raise SystemExit(f'foldsim: profile: host values of {hin[0]["width"]} bits: the kernel\'s '
                                     'PROF_HIN registers hold 32 words (1024 bits)')
                f.write(f'`define FOLDSIM_PROF_HIN_BITS {hin[0]["width"]}\n')
            if any(p['name'] == 'prof_assert' for p in info['ports']):
                f.write('`define FOLDSIM_PROF_ASSERT\n')
            # (C6, trace records: the simulator's trace_enable, PROF_CTRL bit 1.)
            if any(p['name'] == 'trace_enable' for p in info['ports']):
                f.write('`define FOLDSIM_PROF_TRACE\n')
            # (C6, --profile-ring: the kernel writes the stream to a ring in device memory on a master of its
            # own: foldsim_prof_ring.sv; the flow counts the master, flow/v80/vmem_ports.py.)
            if getattr(a, 'profile_ring', False):
                f.write('`define FOLDSIM_PROF_RING\n')
    print(f'foldsim: {", ".join(f"{k} x{v}" for k, v in info["threads"].items())}', file=sys.stderr)
    if region:
        # The per-copy SLR / SLL check on the netlist just generated (its
        # stage registers, read buffers and simulator level counted; schedule
        # estimates said "fits" where placement failed): <out>/sll/sll.txt.
        # --slr-policy guide (default): a copy crossing an SLR boundary is a
        # GUIDE warning (slr_guide); the check's physical refusals fail.
        # strict: the 11-08 hard rule (slr_rule; only --allow-slr-straddle
        # overrides it); the check's other refusals fail with --sll-check,
        # else warn.
        os.makedirs(out('sll'), exist_ok=True)
        r = run([sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), 'foldsim_sll_check.py'),
                 a.out, '--models', out('models.mlir'), '--fold-options',
                 sll_fold + getattr(a, 'multi_schedule_longest', ''),
                 '--foldsim-opt', foldsim_opt,
                 '--slr-region', region, '--out', out('sll'), '--json', out('sll/sll.json'),
                 '--slr-policy', a.slr_policy, '--vmem-engines', a.vmem_engines],
                check=False, capture_output=True)
        line = next((l for l in reversed(r.stdout.splitlines()) if re.search(r': (OK|WARN|REFUSE):', l)), None)
        print(f'foldsim: SLL check: {line or "failed: " + (r.stderr or r.stdout)[-2000:]}', file=sys.stderr)
        verdict = line.split(': ', 1)[1] if line else None
        if a.slr_policy == 'guide':
            # A straddle is a guide; a failed check, the design past the placement fill, the memories past the
            # region's and SLLs past a boundary are physical failures (r16c: Place 30-5425): they fail.
            if r.returncode == 2 or verdict is None:
                sys.exit(f'foldsim: error: the SLR check failed (report {out("sll")})')
            slr_guide(a, out, verdict)
            if r.returncode and PHYSICAL.search(verdict):
                sys.exit(f'foldsim: error: the SLR check refuses this netlist: {verdict} (report {out("sll")}/sll.txt; '
                         'a placement past the fill or SLLs past a boundary fails as placed)')
            if r.returncode:
                # Not a physical refusal (a refold that does not reproduce the generation's II, ...): as before.
                if a.sll_check:
                    sys.exit(f'foldsim: --sll-check refuses this netlist (report {out("sll")}/sll.txt)')
                print(f'foldsim: WARNING: the SLL check refuses this netlist (report {out("sll")}/sll.txt; '
                      '--sll-check fails on it)', file=sys.stderr)
            return
        slr_rule(a, out, verdict, r.returncode)
        if r.returncode and not STRADDLE.search(verdict):
            if a.sll_check:
                sys.exit(f'foldsim: --sll-check refuses this netlist (report {out("sll")}/sll.txt)')
            print(f'foldsim: WARNING: the SLL check refuses this netlist (report {out("sll")}/sll.txt; '
                  '--sll-check fails on it)', file=sys.stderr)


if __name__ == '__main__':
    main()
