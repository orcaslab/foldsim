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


def lift_units(a, here, out):
    """--lift-unit: the units given plain-port boundaries before the import
    (foldsim-lift on --srcs, into <out>/lift, pyslang): its lifted source list
    becomes --srcs. Discovery needs none (the import flattens interface ports
    and hw-dedup merges what label parameters split); a unit's `port=`
    promotion (a functional instance ID made an input, so its instances share
    a class) is the lift's alone."""
    if not a.srcs:
        sys.exit('foldsim: --lift-unit needs --srcs (the list foldsim-lift elaborates)')
    lift = os.path.join(here, 'foldsim-lift')
    if not os.path.exists(lift):
        lift = os.path.join(here, 'flow', 'lift_boundaries.py')
    python = a.lift_python or os.environ.get('FOLDSIM_LIFT_PYTHON') or os.environ.get('LIFT_PYTHON') or sys.executable
    lift_dir = out('lift')
    if os.path.isdir(lift_dir):
        shutil.rmtree(lift_dir)
    cmd = [python, lift, '--srcs', a.srcs, '--top', a.top, '--out', lift_dir] + [f'--unit={u}' for u in a.lift_unit]
    if a.max_generate_steps:
        cmd += ['--max-generate-steps', str(a.max_generate_steps)]
    run(cmd)
    a.srcs = os.path.join(lift_dir, 'srcs.f')


def discover_classes(a, here, out, stats):
    """--discover: the classes chosen from the imported design (its modules
    deduplicated by hw-dedup: a module per group of instances of the same
    logic) by foldsim_discover.py, from foldsim-discovery-stats' report.
    They join those of the command line (forced: a name that is no module is
    a definition, each of its modules a class), nested when one holds
    another; <out>/discovery.json says why each group is or is not a class."""
    sys.path.insert(0, here)
    import foldsim_discover
    split = a.discover_split if a.discover_split is not None else bool(getattr(a, 'models_only', False))
    kw = {'exclude': a.discover_exclude, 'split_parts': a.discover_split_parts if split else 0,
          'policy': a.discover_split_policy or os.environ.get('FOLDSIM_SPLIT_POLICY', 'cost')}
    if a.discover_reuse_min:
        kw['reuse_min'] = a.discover_reuse_min
    if a.discover_split_min:
        kw['split_min'] = a.discover_split_min
    path = out('discovery.json')
    classes, nest, design = foldsim_discover.run(stats, a.top, path, **kw)
    named = []
    for c in a.classes:
        named += ['+'.join(design.modules_of(m)[0] if design.modules_of(m) else m for m in c.split('+'))] \
            if '+' in c else (design.modules_of(c) or [c])
    a.classes = list(dict.fromkeys(classes + named))
    if nest:
        a.nest = True
    print(f"foldsim: discovered {len(classes)} classes{', nested' if nest else ''}"
          f"{': ' + ' '.join(classes) if classes else ''} ({path})", flush=True)


FIRRTL_SUFFIXES = ('.fir', '.fir.mlir')


def source_format(fmt, files):
    """The sources' language: --format's, or by the suffix of the one source (auto)."""
    if fmt != 'auto':
        return fmt
    fir = [f for f in files if f.endswith(FIRRTL_SUFFIXES)]
    if fir and len(fir) != len(files):
        sys.exit(f'foldsim: FIRRTL ({fir[0]}) and other sources together: one FIRRTL circuit, or SystemVerilog')
    return 'firrtl' if fir else 'sv'


def firrtl_refusals(a, files, defines, incdirs):
    """What a FIRRTL import cannot take: more than one source (firtool lowers one circuit), and the options
    that work on the Verilog sources or their Moore IR."""
    if len(files) != 1:
        sys.exit(f'foldsim: --format firrtl: one FIRRTL circuit, not {len(files)} sources')
    for opt, on in (('--define/+define+', defines), ('--incdir/+incdir+', incdirs), ('--lift-unit', a.lift_unit),
                    ('--rewrite', a.rewrite), ('--events/--profile', a.profile_events),
                    ('--snapshot', getattr(a, 'snapshot', False) or getattr(a, 'snapshot_port', False)
                     or getattr(a, 'snapshot_restore', False))):
        if on:
            sys.exit(f'foldsim: {opt}: for SystemVerilog sources, not a FIRRTL circuit')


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
        sys.exit(f'--state auto: nothing fits the region (II {ii})'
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


# The regions this installation describes, by name and by the parts they are on: a card's dynamic region (the
# shell's share of each SLR), or the whole of a single-die SoC's programmable logic.
NAMED_REGIONS = {'v80': 'foldsim_v80_slr.json', 'u55c': 'foldsim_u55c_slr.json', 'kv260': 'foldsim_kv260.json'}
REGION_PARTS = [('xcv80-*', 'v80'), ('xcu55c-*', 'u55c'), ('xck26-*', 'kv260')]


def named_region(r):
    """--region's value as a path: a name of NAMED_REGIONS, else the path itself."""
    if r in NAMED_REGIONS:
        return os.path.join(os.path.dirname(os.path.abspath(__file__)), NAMED_REGIONS[r])
    return r


def check_region(a):
    """The region of the SLR rule (--region): a JSON path, or '' when none
    applies (no --static, or a manifest device on a part no region describes).
    `auto`: --slr-region if given, else the region of the manifest's [platform]
    device (REGION_PARTS), else the V80's."""
    if not a.static:
        return ''
    r = a.region
    if r in ('', 'auto'):
        r = a.slr_region
    if r in ('', 'auto'):
        device = foldsim_manifest.get(a.manifest, 'platform.device', a.manifest_var) if a.manifest else None
        r = 'v80'
        if device:
            r = next((n for g, n in REGION_PARTS if fnmatch.fnmatch(str(device), g)), '')
            if not r:
                return ''
    return named_region(r)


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
    ap.add_argument('--format', choices=('auto', 'sv', 'firrtl'), default='auto',
                    help='the sources\' language: sv (SystemVerilog, imported by circt-verilog), firrtl (one '
                         'FIRRTL circuit, .fir or FIRRTL dialect .mlir, lowered by firtool: Chisel\'s output), or '
                         'auto (default): firrtl if the one source ends in .fir or .fir.mlir, else sv')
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
    ap.add_argument('--eager-depth', type=int, default=20,
                    help='fire an output eagerly (its next value once its thread has '
                         'finished) only if that value, the next-state logic and the '
                         "output's own across a target register, is at most this many "
                         'estimated logic levels deep (20, about 11 mapped LUT levels); '
                         '0: every output that depends on no input (foldsim-fame5)')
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
    ap.add_argument('--discover', action='store_true',
                    help='the classes found in the design itself: the import merges modules equal up to the '
                         'constants only prints and assertions read (hw-dedup), each module is a group of '
                         'instances, and foldsim_discover.py chooses the classes among them '
                         '(foldsim-discovery-stats: sizes, state, boundaries); they are folded with those named '
                         'on the command line (a name that is no module: each module of that definition), '
                         'nested when one holds another; <out>/discovery.json says why each group is or is '
                         'not a class')
    ap.add_argument('--discover-exclude', action='append', default=[], metavar='DEFINITION',
                    help='with --discover: never a class of this definition (or module; repeatable)')
    ap.add_argument('--discover-reuse-min', type=int, default=0, metavar='OPS',
                    help="with --discover: a shared class's least size (ops; default foldsim_discover.py's)")
    ap.add_argument('--discover-split', action=argparse.BooleanOptionalAction, default=None,
                    help='with --discover: also cut a unit too large for one compile into classes of one '
                         'instance (default: with --models-only, where they compile in parallel; a folded '
                         'image gains nothing from a class of one instance)')
    ap.add_argument('--discover-split-parts', type=int, default=16, metavar='N',
                    help='with --discover: a unit\'s bound, 1/N of the design (default 16; 0: no split classes)')
    ap.add_argument('--discover-split-min', type=int, default=0, metavar='OPS',
                    help="with --discover: the bound's floor (ops; default foldsim_discover.py's)")
    ap.add_argument('--discover-split-policy', choices=('cost', 'even'), default='',
                    help='with --discover: split classes by cost (default; FOLDSIM_SPLIT_POLICY) or even cuts')
    ap.add_argument('--lift-unit', action='append', default=[], metavar='U[:drop=P,...][;port=P,...][;sets]',
                    help='unit U given plain-port boundaries before the import (foldsim-lift, pyslang; '
                         'repeatable): for a `port=` promotion, which nothing else makes; discovery needs none')
    ap.add_argument('--lift-python', default='', metavar='PYTHON',
                    help='with --lift-unit: a Python with pyslang for foldsim-lift (default FOLDSIM_LIFT_PYTHON, '
                         'else LIFT_PYTHON, else this one)')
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
    ap.add_argument('--models-only', action='store_true',
                    help='with --static: stop once the netlist and its models are cut and optimized '
                         '(<out>/models.mlir), before the fold')
    ap.add_argument('--sim-checks', default='', metavar='REPORT.JSON',
                    help='the Verilog import keeps what Verilator evaluates in a clocked procedure ($display, '
                         '$write, the severity tasks, an immediate assert or assume without an action) as check '
                         'records, a procedure\'s one clocked DPI call fsim_chk_<group> (foldsim-sim-checks, then '
                         'foldsim-sim-checks-calls after the lowering), evaluates the initial procedures\' parameter '
                         'checks, and writes the messages to REPORT.JSON; fsim generates the host side from it. '
                         'Without it they are erased, as for a fold')
    ap.add_argument('--keep-memories', action='store_true',
                    help='with --static: every memory stays, with its writes, whether or not the design reads it '
                         '(foldsim-remove-dead-state keep-memories): the host reads any memory by its path '
                         '(fsim\'s Model::memory, a harness that loads its program and checks its result there)')
    ap.add_argument('--models', default='', metavar='MODELS.MLIR',
                    help='with --static: fold this netlist and its models (as --models-only writes them, '
                         'edited or written by hand) instead of the ones cut from the sources, which still '
                         'name the design (its checks, the snapshot map\'s names): a form of the fold no '
                         'design reaches through the front end, reached in a test')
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
                         'profile-self)')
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
                         'Named regions: `v80`, `u55c` (the card\'s dynamic region), `kv260` (the K26 SOM\'s whole '
                         'programmable logic). Default `auto`: --slr-region if given, else the region of the '
                         'manifest\'s [platform] device (xcv80, xcu55c, xck26 parts), else the V80 compute shell\'s '
                         'region (the static fold\'s target); none for a device on another part')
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
    observers (lifted counters, structural events, the observers' check)."""
    profile_only = ('foldsim-observers', 'foldsim-lift-counters', 'foldsim-profile-structural')
    out = []
    for p in ps:
        # (--lift-counters cut changes the target: its readouts read zero. The target alone is that cut.)
        if p.startswith('foldsim-lift-counters{cut '):
            out.append('foldsim-lift-counters{cut-only}')
            continue
        if p.startswith(profile_only):
            continue
        out.append(p.replace('foldsim-remove-dead-state{keep-memories keep-observers}',
                             'foldsim-remove-dead-state{keep-memories}')
                   .replace('foldsim-remove-dead-state{keep-observers}', 'foldsim-remove-dead-state'))
    return out


def order_free(text):
    """Each module of `text` (foldsim-opt's printed models) as its ports, the sorted digests of its
    operations, each the digest of its text with every operand the digest of what defines it (a register's
    or a memory's: its name -- the printed SSA name, which the printer gives it from its name attribute --
    and type, which ends the recursion through state; an instance's result: the instance's name and the
    result's place; a port: its name), so two modules compare equal whatever order their operations are in;
    and whether a loop of operations is left that neither state nor an instance cuts (a combinational one, or
    through a memory's read port), or two states of one name: such a module's digests do not determine it, and
    the caller refuses it (never taken as the same unchecked). A value read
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
    # (An input a module never reads does not change what an instance of it computes: its operand is no part
    # of the instance, written %unread on either side, and a constant left read by nothing is dropped. The
    # build without --profile may tie such an input to a constant where the profile side, whose observers
    # read it before they were stripped, still passes the parent's value.)
    unread = {}
    for name, header, lines in modules:
        body = '\n'.join(lines)
        unread[name] = {p for p in re.findall(r'\bin (%[\w$.\-]+) :', header)
                        if not re.search(re.escape(p) + r'(?![\w$.\-#])', body)}
    for i, (name, header, lines) in enumerate(modules):
        lines = list(lines)
        for j, line in enumerate(lines):
            inst = re.search(r'hw\.instance "[^"]+" @([\w$.]+)\(', line)
            for p in unread.get(inst.group(1), ()) if inst else ():
                line = re.sub(r'(\(|, )' + re.escape(p[1:]) + r': %[\w$.\-]+(?:#\d+)?:',
                              lambda m: m.group(1) + p[1:] + ': %unread:', line, count=1)
            lines[j] = line
        while True:
            used = collections.Counter(r for line in lines for r in ref.findall(line))
            dead = [j for j, line in enumerate(lines)
                    if re.match(r'\s*(%[\w$.\-]+) = hw\.constant ', line)
                    and used[re.match(r'\s*(%[\w$.\-]+)', line).group(1)] == 1]
            if not dead:
                break
            lines = [line for j, line in enumerate(lines) if j not in dead]
        modules[i] = (name, header, lines)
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


def profile_same(foldsim_opt, profile, plain, profile_file=None, plain_file=None, work=None):
    """FOLDSIM_PROFILE: the profile check's two texts, not the same text: (why, how) -- why they are not the
    same models (None if they are), how they were shown the same. The two built along other ways (the plain
    side with no profiling pass) may hold the same circuits with their operations in another order, which
    the sort keeps: each module's operations compared as a multiset, each with its operands by what they are
    (order_free). A module that differs so, or whose digests do not determine it (a loop no state or
    instance cuts, two states of one name not told apart), refuses."""
    canon = [order_free(t) for t in (profile, plain)]
    loops = sorted({m for side in canon for m, (_, _, cyc) in side.items() if cyc})
    if canon[0] == canon[1] and not loops:
        return None, ', the same circuits with their operations in another order'
    names = sorted(set(canon[0]) | set(canon[1]))
    only = [m for m in names if (m in canon[0]) != (m in canon[1])]
    if only:
        return f'{only[0]}: a module of one side alone', None
    differ = [m for m in names if canon[0][m] != canon[1][m]]
    if differ:
        return f'{", ".join(differ)}: not the same operations', None
    return (f'{", ".join(loops)}: the same text but in another order, and the order-free comparison does not '
            'determine it (a loop no state or instance cuts, or two states of one name not told apart)'), None


def profile_check(a, foldsim_opt, tool, flat, passes, out):
    """FOLDSIM_PROFILE: observers removed = the same models. Exits by name if not."""
    norm = 'builtin.module(hw.module(foldsim-remove-dead-state),canonicalize,foldsim-sort,cse)'
    # (A watched register, foldsim-lift-counters' `reg`, is the target's own under an observer's name:
    # its RTL name again once the observers are stripped.)
    strip = 'foldsim-strip-observers' + (f'{{names={out("profile_events.json")}}}'
                                         if os.path.exists(out('profile_events.json')) else '')
    # (Each side's models made once. The profile side: the build's own models (models.mlir) when they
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
        why, how = profile_same(foldsim_opt, *texts)
        if why is not None:
            sys.exit('foldsim: --profile: the models without their observers are NOT the models of the build '
                     f'without --profile ({why}): compare {out("profile_check_profile.mlir")} and '
                     f'{out("profile_check_plain.mlir")}')
    print(f'foldsim: profile check: observers removed, the models are the build\'s without --profile '
          f'({texts[0].count(chr(10))} lines{how})', file=sys.stderr)
    for name in ('profile', 'plain'):
        os.remove(out(f'profile_check_{name}.mlir'))
    shutil.rmtree(reports, ignore_errors=True)


def main():
    ap = build_parser()
    a = foldsim_manifest.parse_args(ap)
    # A named region (NAMED_REGIONS) other than the V80's, given to --slr-region, is its file: the state and copy
    # policies read --slr-region's file wherever it is not `v80`.
    if a.slr_region in NAMED_REGIONS and a.slr_region != 'v80':
        a.slr_region = named_region(a.slr_region)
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
    # (--keep-memories: a memory no output depends on stays, with what writes it, in every dead-state removal.)
    if getattr(a, 'keep_memories', False):
        keep = dead_state.replace('{', '{keep-memories ') if '{' in dead_state \
            else 'foldsim-remove-dead-state{keep-memories}'
        OPTIMIZE[:] = [f'hw.module({keep})' if p == f'hw.module({dead_state})' else p for p in OPTIMIZE]
        dead_state = keep
    os.makedirs(a.out, exist_ok=True)
    out = lambda f: os.path.join(a.out, f)

    if a.lift_unit:
        lift_units(a, here, out)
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
    fmt = source_format(a.format, files)
    if fmt == 'firrtl':
        firrtl_refusals(a, files, defines, incdirs)
    design = out('design.mlir')
    # hw-dedup (a CIRCT whose import ends with it): modules equal up to the
    # constants only prints and assertions read merged into one, each a
    # group discovery chooses from. Only with --discover: a class named by
    # its module keeps its module otherwise. Not with --profile-prints,
    # whose records keep each instance's message (a merged module would
    # take its messages as string inputs, which the fold does not thread).
    dedup = a.discover and not getattr(a, 'profile_prints', False)
    stats = out('discovery_stats.json')
    stats_pass = f',foldsim-discovery-stats{{report={stats}}}' if a.discover else ''
    if os.path.exists(stats):
        os.remove(stats)  # (an earlier build's)

    def import_dedup_flag():
        """circt-verilog's --dedup as the import wants it: it also governs the import's own merging of
        instance bodies, which --ir-moore performs as well (hw-dedup itself is foldsim-moore-to-hw's
        dedup). None from a circt-verilog without the option, whose import never merges."""
        r = subprocess.run([tool('circt-verilog'), '--help-hidden'], capture_output=True, text=True)
        return [f'--dedup={"true" if dedup else "false"}'] if '--dedup' in r.stdout else []

    def import_design(debuginfo=False):
        """circt-verilog --ir-moore into <out>/design.mlir.moore (foldsim-moore-to-hw lowers it)."""
        run([tool('circt-verilog'), '--ir-moore', f'--top={a.top}', *import_dedup_flag(),
             '--allow-use-before-declare',
             # (The events' cover labels: read at their source locations.)
             *(['--mlir-print-debuginfo'] if debuginfo else []),
             '--allow-hierarchical-const', '--ignore-uninstantiated-modules', '--detect-memories',
             '--preserve-unpacked-ports',
             *([f'-Xslang=--max-generate-steps={a.max_generate_steps}'] if a.max_generate_steps else []),
             *([f'--max-unroll-trip-count={a.max_unroll_trip_count}'] if a.max_unroll_trip_count else []),
             *defines, *incdirs, *files, '-o', design + '.moore'])
    trips = f' max-unroll-trip-count={a.max_unroll_trip_count}' if a.max_unroll_trip_count else ''
    dedup_opt = ' dedup=true' if dedup else ''
    # (Discovery counts a module's boundary by its ports as written: sv-ports.)
    dedup_opt += ' sv-ports=true' if a.discover else ''
    # C10, --snapshot: a register the import makes of a part of a vector (an `always` block per bit) is named after
    # its part, `<signal>__part<lsb>`, not after the vector as its other parts are, and where it is in the vector is
    # in <out>/snapshot_parts.json (foldsim-moore-to-hw{parts-report}).
    snapshot = getattr(a, 'snapshot', False) or getattr(a, 'snapshot_port', False) \
               or getattr(a, 'snapshot_restore', False)
    parts = f' parts-report={out("snapshot_parts.json")}' if snapshot else ''
    if not snapshot and os.path.exists(out('snapshot_parts.json')):
        os.remove(out('snapshot_parts.json'))  # (an earlier build's)
    if fmt == 'firrtl':
        # FIRRTL (Chisel's output): firtool lowers the circuit to the core dialects (hw, comb, seq; prints and
        # assertions as sim and verif ops), its modules kept (no inlining but what the circuit asks for) and
        # deduplicated by FIRRTL's own dedup, so that each module is a group of instances of one logic as the
        # Verilog import's hw-dedup makes them; its memories are seq.firmem. foldsim-firrtl-to-hw then erases
        # what the Verilog import erases (prints, assertions, covers, stops) and emission metadata (OM, Emit),
        # and discovery reports on the result in the same run, as on the Verilog import's. Annotations firtool
        # does not know (a generator's own: register maps, SRAM descriptions) are ignored, as chipyard does.
        # (The input's syntax by its suffix: FIRRTL dialect MLIR for .mlir, else FIRRTL text, whatever the name.)
        run([tool('firtool'), files[0], f'--format={"mlir" if files[0].endswith(".mlir") else "fir"}',
             '--ir-hw', '--lower-to-core', '--disable-annotation-unknown',
             '-o', design + '.firtool'])
        run([foldsim_opt, design + '.firtool', f'--pass-pipeline=builtin.module(foldsim-firrtl-to-hw,foldsim-forward-clocks{stats_pass})',
             '-o', design])
        os.remove(design + '.firtool')
        if not re.search(r'^  hw\.module @' + re.escape(a.top) + r'\(', open(design).read(), re.M):
            mains = re.findall(r'^  hw\.module @([\w$.]+)\(', open(design).read(), re.M)
            sys.exit(f'foldsim: --top {a.top}: not the FIRRTL circuit\'s main module ({", ".join(mains) or "none"})')
    elif not a.profile_events:
        # Covers (verification only) left in the design (a cover in a procedure that also assigns registers
        # keeps that procedure from lowering) are erased in Moore IR (foldsim-profile-covers{drop}), so the
        # design folds as it would without them (C9: asserts, assumes and prints -- $display, $error --
        # alike): the design is imported once, to Moore IR, and lowered by foldsim-moore-to-hw (circt-verilog
        # --ir-hw's pipelines and options: without covers, the same design as its one-step import), which
        # also records the ports as written that discovery counts (sv-ports). Both passes are in every build:
        # a foldsim with or without FOLDSIM_PROFILE folds, and discovers on, the same design.
        # --sim-checks (fsim): the clocked procedures' prints and immediate assertions kept as check records
        # (their messages read at their source locations: the import's debug info), made clocked DPI calls once
        # lowered, and the initial procedures' parameter checks evaluated; everything else erased as without it.
        checks = getattr(a, 'sim_checks', '')
        import_design(debuginfo=bool(checks))
        verif = f'foldsim-sim-checks{{report={checks}}},' if checks else 'foldsim-profile-covers{drop=true},'
        calls = 'foldsim-sim-checks-calls,' if checks else ''
        run([foldsim_opt, design + '.moore', '--pass-pipeline=builtin.module(' + verif +
             f'foldsim-moore-to-hw{{detect-memories=true preserve-unpacked-ports=true{trips}{dedup_opt}{parts}}},'
             f'{calls}foldsim-forward-clocks{stats_pass})', '-o', design])
    else:
        import_design(debuginfo=True)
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
             f'foldsim-moore-to-hw{{detect-memories=true preserve-unpacked-ports=true{trips}{dedup_opt}{parts}}},'
             f'foldsim-forward-clocks{stats_pass},'
             f'foldsim-profile-events-import{{report={out("profile_taps.json")}}})', '-o', design])
    if fmt != 'firrtl':
        os.remove(design + '.moore')
    # (foldsim-opt ends the file with an empty line, circt-verilog does not: the same design, the same text.)
    text = open(design).read()
    if text.endswith('\n\n'):
        with open(design, 'w') as f:
            f.write(text.rstrip('\n') + '\n')

    if a.discover:
        # (The import wrote the report: foldsim-discovery-stats after foldsim-moore-to-hw{sv-ports}, in every
        # path that discovers.)
        if not os.path.exists(stats):
            sys.exit(f'foldsim: --discover: the import wrote no discovery report ({stats})')
        discover_classes(a, here, out, stats)

    # A module declared a black box (a core the synthesis flow provides) stays
    # an instance through flattening; foldsim-fame5 folds it by its contract.
    if 'black_box' in open(design).read():
        run([foldsim_opt, design, '--foldsim-black-boxes', '-o', design + '.tmp'])
        os.replace(design + '.tmp', design)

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
    # A class this configuration has no module of is not an error: one class
    # list serves configurations with and without it, as a --class-at glob
    # with no instance does (and a lift unit with none).
    defined = set(re.findall(r'hw\.module (?:private )?@([\w$.]+)\(', open(design).read()))
    absent = [c for c in a.classes if any(m not in defined for m in c.split('+'))]
    for c in absent:
        print(f'foldsim: class {c}: no module in this design, skipped', file=sys.stderr)
    a.classes = [c for c in a.classes if c not in absent]
    groups = [c.split('+') for c in a.classes if '+' in c]
    if any(len(g) != 2 for g in groups):
        sys.exit('a fused class is two modules, A+B')
    modules = [m for c in a.classes for m in c.split('+')]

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
    # Dead state across the class boundaries (foldsim-remove-dead-ports): a class's output no instance's
    # parent reads, an input its live logic does not read, and the logic and state only they kept, on both
    # sides, to the fixed point. foldsim-remove-dead-state (below and per model) takes a module at a time
    # and keeps every port, so the logic behind a port the other side ignores stays, where the flat design
    # loses it. Memories stay, with what writes them: the host may read any by its path (keep-memories).
    # Not with observers (--profile: read out of band) nor --snapshot (its register map follows these steps).
    # (FOLDSIM_DEAD_PORTS=0: without it, as before.)
    if modules and not getattr(a, 'profile', False) and not snapshot \
            and os.environ.get('FOLDSIM_DEAD_PORTS', '1') != '0':
        run([foldsim_opt, flat + '.pre', NO_OP_DUMP,
             f'--pass-pipeline=builtin.module(foldsim-remove-dead-ports{{top={a.top} keep-memories}})', '-o', flat + '.dp'])
        os.replace(flat + '.dp', flat + '.pre')
    if snapshot:
        os.replace(flat + '.in', out('snapshot_flat.mlir.in'))
    else:
        os.remove(flat + '.in')
    loc_mode = ' mode=auto' if a.localize_read_addresses == 'auto' and a.retime_memory_reads is not None else ''
    loc_bits = f' min-bits={a.retime_memory_reads}' if a.retime_memory_reads is not None else ''
    # One clock: a gated clock's registers, memories and calls on its source clock, enabled by the gate
    # (foldsim-clock-gates; a clock gate is local to its module once the module is flat). Then registers
    # reset asynchronously are stepped a target cycle at a time (the gates first: a gate's enable acts on
    # a synchronous reset, not on an asynchronous one).
    prepare = 'foldsim-clock-gates,hw.module(foldsim-sync-async-resets)'
    run([foldsim_opt, flat + '.pre',
         f'--pass-pipeline=builtin.module({prepare},'
         f'foldsim-localize-read-addresses{{{loc_mode}{loc_bits} verbose}})',
         '-o', flat + '.loc'])
    os.remove(flat + '.pre')
    retime = f' mode=auto min-bits={a.retime_memory_reads}' if a.retime_memory_reads is not None else ''
    run([tool('circt-opt'), flat + '.loc', f'--seq-retime-firmem-reads=report={out("memories.rpt")}' + retime,
         '--canonicalize', '--cse', '-o', flat])
    os.remove(flat + '.loc')
    # (--snapshot: the same steps, for snapshot_bits to follow each register through them.)
    flat_passes = ['symbol-dce', 'hw-flatten-modules', 'symbol-dce', 'canonicalize', 'cse',
                   'foldsim-clock-gates', 'hw.module(foldsim-sync-async-resets)',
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
        # (--split-counters: a counter per child of each named counter; without --lift-counters, nothing else.)
        split = ','.join(x.strip() for x in (getattr(a, 'split_counters', None) or '').split(',') if x.strip())
        passes.insert(0, 'foldsim-lift-counters{' + {'watch': 'watch ', 'cut': 'cut '}.get(a.lift_counters, '')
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
        passes.append(f'foldsim-extract-models{{module={m}{models} netlist absorb-logic={ABSORB_LOGIC}{exclusive}{direct}}}')
        fused = [g for g in groups if set(g) <= children[m]]
        if fused:
            passes.append(f'foldsim-fuse-models{{module={m} groups={",".join("+".join(g) for g in fused)}}}')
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
    if a.eager_depth:
        compose += f' eager-depth={a.eager_depth}'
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
                                     ):
        sys.exit('foldsim: --models with a choice made of the cut models (--copies, --page or --state auto, SLR '
                 'groups): not built')
    if getattr(a, 'domain_merge_lut', 0) and not getattr(a, 'physical_domains', False):
        sys.exit('--domain-merge-lut needs --physical-domains')
    # The SLR check's region (--region): the check runs on every static fold's netlist (--slr-policy).
    region = check_region(a)
    if a.static:
        fold = f'module={a.top} sim=foldsim_sim report={out("schedule.txt")}'
        if a.region_bits:
            fold += f' region-bits={a.region_bits}'
        # (FOLDSIM_PROFILE: the check's plain side starts now, beside the rest.)
        if (getattr(a, 'profile', False) and not getattr(a, 'no_profile_check', False)
                and not a.models_only and not a.schedule_only):
            profile_plain_start(a, foldsim_opt, flat, passes, out)
        if a.models_only:
            # (The netlist and its models, cut and optimized, and nothing of the fold: --models reads them back.)
            make_models(a, foldsim_opt, flat, passes + OPTIMIZE, out('models.mlir'))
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
        if a.slr_groups or region:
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
            snapshot_bits(foldsim_opt, flat, passes + OPTIMIZE, out, a.top,
                          flat_passes)
            if getattr(a, 'spec_groups', ''):
                snapshot_spec(a, out)
        port = []
        if getattr(a, 'snapshot_own_ports', False) and not getattr(a, 'snapshot_port', False):
            sys.exit('foldsim: --snapshot-own-ports needs --snapshot-port')
        if getattr(a, 'snapshot_port', False):
            if a.copies == 'auto':
                sys.exit('foldsim: --snapshot-port with --copies auto: not built yet')
            # (With --profile the words go on the profile stream, kind 6: the kernel's path to the host.)
            stream = f' profile={os.path.abspath(out("profile_sources.json"))}' if getattr(a, 'profile', False) else ''
            own = ' own-ports=true' if getattr(a, 'snapshot_own_ports', False) else ''
            port = [f'foldsim-snapshot-port{{map={os.path.abspath(out("snapshot_map.json"))} '
                    f'layout={os.path.abspath(out("snapshot_port.json"))}{stream}{own}}}']
        if getattr(a, 'snapshot_restore', False):
            if a.copies == 'auto':
                sys.exit('foldsim: --snapshot-restore with --copies auto: not built yet')
            port += [f'foldsim-snapshot-restore{{map={os.path.abspath(out("snapshot_map.json"))} '
                     f'layout={os.path.abspath(out("snapshot_restore.json"))}}}']
        pipeline = passes + OPTIMIZE + [f'foldsim-fold-static{{{fold}}}'] + merge + [SPLIT, replicate] + roms + port + [
                                        'canonicalize', 'foldsim-sort', 'cse']
        if a.copies == 'auto' or a.slr_groups or region:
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
    # Variables (memories, registers) are declared `reg`, as before CIRCT
    # moved them from sv.reg to sv.var: the netlist the FPGA flows and the
    # tools reading it take stays the same.
    run([tool('firtool'), '--format=mlir', sim, '--lowering-options=svVarDeclStyle=reg',
         '--add-vivado-ram-address-conflict-synthesis-bug-workaround', '-o', out('foldsim_sim.sv')])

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
    # FOLDSIM_PROFILE: the profile stream's sources (foldsim-fold-static profile-report), each field with what
    # the passes that made its observer recorded (<out>/profile_events.json, by name), and the longest sampling
    # period (log2) at which no accumulator can wrap twice between two samples: its bits less its largest
    # increment's, the target-cycle counter's at most.
    if getattr(a, 'profile', False) and os.path.exists(out('profile_sources.json')):
        prof = json.load(open(out('profile_sources.json')))
        events = {}
        own = set()
        for d in [out('')]:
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
        # (A lifted register of a struct type that a pass split into a register per field -- named
        # <name>.<field>: each its own field of the row -- is described by the register's record,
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
                 a.out, '--models', out('models.mlir'), '--fold-options', sll_fold, '--foldsim-opt', foldsim_opt,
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
