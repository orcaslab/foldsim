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

"""foldsim-cpu's class cache: compiled classes shared between builds.

The CPU backend compiles each class (a module foldsim extracted, cut at its
instances of modules) on its own: its cut MLIR is prepared (circt-opt,
foldsim-opt's split of false loops, the unions erased) and the prepared IR
compiled (arcilator, opt, llc) into units/<k>/m.o; a batched class's backend
then builds units/<k>/batch.o. A class's compilation is a function of its
prepared IR, the tools and the options alone, so the same class in another
build (another configuration of the design, another commit, another directory,
another machine with the same tools) compiles to the same object. The cache
keeps those objects under a key of exactly these inputs, so a build compiles
only the classes no earlier build compiled.

    FOLDSIM_CPU_CACHE=<dir>        the cache (off when unset; --cache)
    FOLDSIM_CPU_CACHE_MAX=<size>   its size cap, e.g. 2G (default 5G): past it the
                                   least recently used entries are removed
    FOLDSIM_CPU_CACHE_VERIFY=1     take nothing from the cache: compile every class
                                   and check each entry the cache holds for it
                                   against the fresh result (a mismatch is an error)

Keys. A class's object is kept under the digest of its prepared IR, in a
canonical form: the unit's index in its names (fscpu_u<k>) and the symbols of
the DPI functions it declares (frontend-numbered, @dpi_imul_2832: the import
numbers each scope's declaration) replaced by what they stand for (the unit,
the function's C name). Two classes whose prepared IR differ only in those
names compile to the same object up to the names, which a build that reuses
the object renames to its own (objcopy --redefine-syms on the object, the
same substitution in the text files). The class's own name (its module's,
numbered per specialization by the frontend: VX_cache_bank_1626) is not in
its prepared IR, so one entry serves classes of several names; the files that
carry it (a batched class's batch.json and batch.log) take the reusing
build's. With them: the content digest of every
tool (circt-opt, foldsim-opt, arcilator, opt, llc), not its path, so builds
with the tools installed elsewhere share entries; the target (--march; native
resolved to the host's CPU name and features); the backend's source (its pass
pipelines are its code); --opt. A digest of the cut MLIR (the same names
replaced) is a second name of the entry (an alias), so a build whose cut MLIR
an earlier build prepared takes the object without preparing it.

A batched class's object (or the backend's decline of it) is kept under the
class's key, its instance count, the most instances a block may hold, the
backend's name and source, its C++ compiler's digest and version, the target
and the FOLDSIM_CPU_BATCH* knobs. Only outcomes that are functions of these
inputs are kept: a backend that marks its result batch.nocache (a compiler
killed or out of time or memory, a check that timed out: the machine's load
decided) is not cached, and the next build tries again. A unit whose llc
failed at the target and was retried at x86-64-v3 is not cached either.

The store is a directory any build may share at once, and that a CI job can
save and restore whole (actions/cache): no manifest, every file named by a
digest of its content's inputs:

    o/<kk>/<key>/   an entry: meta.json and its files (the last use: meta.json's mtime)
    a/<kk>/<key>    an alias: the key of an entry, and the names it was stored with
    t/<id>          a tool's content digest, by (real path, size, mtime)
    tmp/            entries being written

An entry is written in tmp/ and renamed into place, so a reader sees all of it
or none; an entry evicted while it is read is a miss; an alias whose entry is
gone is a miss. `fsim cache stats|prune` (or this script) reports on and
trims a store.
"""

import fcntl
import hashlib
import json
import os
import re
import shutil
import struct
import subprocess
import sys
import threading
import time
import uuid

# The entries' format: a change of what an entry holds or how a key is made.
VERSION = 3


def parse_size(s):
    """'5G', '512M', '100000' -> bytes."""
    s = str(s).strip().upper()
    m = re.fullmatch(r'([0-9.]+)\s*([KMGT]?)I?B?', s)
    if not m:
        raise ValueError(f'not a size: {s!r}')
    return int(float(m.group(1)) * (1 << (10 * ' KMGT'.index(m.group(2) or ' '))))


def parse_duration(s):
    """'90', '30m', '12h', '7d' -> seconds."""
    m = re.fullmatch(r'([0-9.]+)\s*([smhd]?)', str(s).strip().lower())
    if not m:
        raise ValueError(f'not a duration: {s!r}')
    return float(m.group(1)) * {'': 1, 's': 1, 'm': 60, 'h': 3600, 'd': 86400}[m.group(2)]


def sha(*parts):
    h = hashlib.sha256()
    for p in parts:
        h.update(p.encode() if isinstance(p, str) else p)
        h.update(b'\0')
    return h.hexdigest()


def file_sha(path):
    h = hashlib.sha256()
    with open(path, 'rb') as fh:
        for b in iter(lambda: fh.read(1 << 20), b''):
            h.update(b)
    return h.hexdigest()


# -- canonical names ------------------------------------------------------------
# (after a letter or digit no name: arcilator's arcRuntimeModel_fscpu_u<k> is one)
UNIT_RE = r'(?<![A-Za-z0-9])fscpu_([ub])%d(?!\d)'
DPI_DECL_RE = re.compile(r'^\s*sim\.func\.dpi (?:private )?@("[^"]*"|[\w$.]+)\((.*)$', re.M)


def renamer(k):
    """The pattern of unit k's names (fscpu_u<k>, a batched class's fscpu_b<k>)."""
    return re.compile(UNIT_RE % k)


def canonical(text, k):
    """text (a unit's MLIR) in canonical form: its unit index k and the symbols
    of the DPI functions it declares replaced by placeholders; and the names
    the placeholders stand for here ({placeholder: symbol}).

    A DPI function's placeholder is its C name (verilogName; the symbol when
    it has none), so a class is the same whatever number the import gave the
    declaration. The substitution is a bijection on the text (each symbol one
    C name, and no placeholder can occur in MLIR: '@<' is not a symbol), so
    two texts with one canonical form differ in those names only. A text
    that declares one C name under two symbols keeps its symbols."""
    t = renamer(k).sub(r'fscpu_\1@', text)
    decls = {}
    for m in DPI_DECL_RE.finditer(t):
        vm = re.search(r'verilogName = "([^"]+)"', m.group(2))
        decls[m.group(1)] = vm.group(1) if vm else m.group(1).strip('"')
    names = {}
    if decls and len(set(decls.values())) == len(decls):
        names = {f'<dpi:{c}>': s for s, c in decls.items()}
        pat = re.compile('@(' + '|'.join(re.escape(s) for s in sorted(decls, key=len, reverse=True))
                         + r')(?![\w$."])')
        t = pat.sub(lambda m: f'@<dpi:{decls[m.group(1)]}>', t)
    return t, names


def rename_mangled(s, k0, k):
    """A C++ (Itanium) mangled symbol of unit k0 for unit k: each source name
    in it that is one of the unit's (fscpu_u<k0>..., fscpu_b<k0>...: a
    batched class's local block functions) renamed, with the length that
    precedes it in the mangling."""
    out, i = [], 0
    for m in re.finditer(r'(\d+)(fscpu_[ub])%d(?!\d)' % k0, s):
        n = int(m.group(1))
        name = s[m.start(2):m.start(2) + n]
        if m.start() < i or len(name) != n or not name.startswith(m.group(2) + str(k0)):
            continue
        new = m.group(2) + str(k) + name[len(m.group(2) + str(k0)):]
        out.append(s[i:m.start()] + f'{len(new)}{new}')
        i = m.start(2) + n
    return ''.join(out) + s[i:]


def symbol_renames(old, new):
    """{old: new} of the MLIR symbols of a unit with names `old` for a unit
    with names `new` (both {placeholder: MLIR symbol}). None when a
    placeholder of `old` has no name in `new`."""
    pairs = {}
    for p, o in old.items():
        n = new.get(p)
        if n is None:
            return None
        o, n = o.strip('"'), n.strip('"')
        if o != n:
            pairs[o] = n
    return pairs


# -- records with a report in them ---------------------------------------------------
# A unit's record of its activity object (act.json) holds, beside what the object
# is, the time it took and the arcilator's path as this build found it: the
# build's report, not its output, which verify mode does not compare.
REPORTS = {'act.json': ('seconds', 'arcilator')}


def without_reports(path):
    j = json.load(open(path))
    for k in REPORTS[os.path.basename(path)]:
        j.pop(k, None)
    return j


# -- ELF objects compared up to layout --------------------------------------------
def elf_signature(path):
    """An ELF64 relocatable object's content up to the layout of its string
    tables: every section's name, type, flags and bytes (symbol, string and
    relocation tables excepted), the symbols (name, type, binding, section,
    value, size) and the relocations (section, offset, type, symbol, addend).
    Two objects with one signature are the same code and data under the same
    names (what objcopy --redefine-syms changes besides the names)."""
    b = open(path, 'rb').read()
    if b[:4] != b'\x7fELF' or b[4] != 2 or b[5] != 1:
        return sha(b)
    shoff, = struct.unpack_from('<Q', b, 0x28)
    shentsize, shnum, shstrndx = struct.unpack_from('<HHH', b, 0x3A)
    secs = [struct.unpack_from('<IIQQQQIIQQ', b, shoff + i * shentsize) for i in range(shnum)]

    def cstr(off):
        return b[off:b.index(b'\0', off)].decode(errors='replace')
    names = [cstr(secs[shstrndx][4] + s[0]) for s in secs]
    out, syms = [], []
    for i, s in enumerate(secs):
        if s[1] == 2:   # SHT_SYMTAB
            st = secs[s[6]][4]
            for off in range(s[4], s[4] + s[5], 24):
                nm, info, other, shndx, value, size = struct.unpack_from('<IBBHQQ', b, off)
                syms.append((cstr(st + nm), info, other, names[shndx] if 0 < shndx < shnum else shndx, value, size))
    for i, s in enumerate(secs):
        if s[1] in (2, 3):   # symbol and string tables: their layout is the names'
            continue
        if s[1] == 4:   # SHT_RELA
            rel = []
            for off in range(s[4], s[4] + s[5], 24):
                r_off, r_info, addend = struct.unpack_from('<QQq', b, off)
                si = r_info >> 32
                rel.append((r_off, r_info & 0xffffffff, syms[si][0] if si < len(syms) else si, addend))
            out.append(('rela', names[i], names[s[7]] if s[7] < shnum else s[7], rel))
            continue
        body = b[s[4]:s[4] + s[5]] if s[1] != 8 else b''   # SHT_NOBITS: no bytes
        out.append(('sec', names[i], s[1], s[2], s[8], s[5], hashlib.sha256(body).hexdigest()))
    return sha(json.dumps([out, syms]))


# -- the host -----------------------------------------------------------------------
def host_features():
    """The host CPU's features as the kernel reports them (cpuid, as masked by
    the hypervisor and the kernel): -march=native's features, sorted."""
    try:
        for line in open('/proc/cpuinfo'):
            if line.startswith(('flags', 'Features')):
                return ' '.join(sorted(line.split(':', 1)[1].split()))
    except OSError:
        pass
    import platform
    return platform.machine() + ' ' + platform.processor()


class ClassCache:
    def __init__(self, root, cap, tool, opt, march, foldsim_opt='foldsim-opt', verify=False, options=None):
        """tool None: the store alone (entries, aliases, tool digests), for
        entries whose keys a caller makes itself (fsim's models and objects)."""
        self.root = os.path.abspath(root)
        self.cap = cap
        self.verify = verify
        self.hits = self.misses = self.canon_hits = self.unkept = self.verified = 0
        self.mismatches = []
        self.saved = 0.0
        self.lock = threading.Lock()   # the counters, updated by the compile threads
        self._cxx = None
        self._digests = {}
        for d in ('o', 'a', 't', 'tmp'):
            os.makedirs(os.path.join(self.root, d), exist_ok=True)
        self.objcopy = shutil.which('llvm-objcopy') or shutil.which('objcopy') or 'objcopy'
        self.nm = shutil.which('llvm-nm') or shutil.which('nm') or 'nm'
        if tool is None:
            self.llc, self.target, self.base = 'llc', march, None
            return
        tools = {t: tool(t) for t in ('circt-opt', 'arcilator', 'opt', 'llc')}
        tools['foldsim-opt'] = foldsim_opt
        self.llc = tools['llc']
        here = os.path.dirname(os.path.realpath(__file__))
        self.target = self.resolve(march)
        self.base = json.dumps({'version': VERSION, 'tools': {t: self.tool_digest(p) for t, p in tools.items()},
                                'opt': opt, 'target': self.target, 'options': options or {},
                                'backend': file_sha(os.path.join(here, 'foldsim_cpu.py'))}, sort_keys=True)

    # -- identities -------------------------------------------------------------
    def tool_digest(self, path):
        """The sha256 of a tool's file (found on PATH if not a path), kept in
        t/ under its real path, size and mtime: computed once per install."""
        p = shutil.which(path) or path
        try:
            p = os.path.realpath(p)
            st = os.stat(p)
        except OSError:
            return f'absent:{os.path.basename(path)}'
        ident = sha(p, str(st.st_size), str(st.st_mtime_ns))[:40]
        if ident in self._digests:
            return self._digests[ident]
        f = os.path.join(self.root, 't', ident)
        try:
            d = open(f).read().strip()
            os.utime(f)
        except OSError:
            d = ''
        if not re.fullmatch(r'[0-9a-f]{64}', d):
            d = file_sha(p)
            self._write(f, d + '\n')
        self._digests[ident] = d
        return d

    def resolve(self, march):
        """The target a -mcpu/-march value compiles for: native resolved to the
        host's CPU name (llc's) and its features; any other value as is."""
        if march != 'native':
            return march
        try:
            v = subprocess.run([self.llc, '--version'], capture_output=True, text=True).stdout
        except OSError:
            v = ''
        m = re.search(r'Host CPU:\s*(\S+)', v)
        return f'native={m.group(1) if m else "?"}:{sha(host_features())[:16]}'

    def cxx_identity(self, backend):
        with self.lock:
            if self._cxx is None:
                self._cxx = 'none'
                if hasattr(backend, 'cxx'):
                    try:
                        c = backend.cxx()
                        v = subprocess.run([c, '--version'], capture_output=True, text=True).stdout
                        self._cxx = self.tool_digest(c) + ' ' + (v.splitlines() or [''])[0]
                    except Exception:  # no compiler: the backend declines, and that is what is kept
                        pass
            return self._cxx

    # -- keys -------------------------------------------------------------------
    def cut_key(self, src, k, extra=''):
        """The alias key of a cut MLIR (unit k; extra: what else its
        preparation depends on): (key, names)."""
        t, names = canonical(src, k)
        return 'c' + sha(self.base, 'cut', extra, t), names

    def class_key(self, pre, k):
        """The key of a prepared IR (unit k): (key, names)."""
        t, names = canonical(pre, k)
        return sha(self.base, 'pre', t), names

    def batch_key(self, ckey, backend, instances, lanes_max):
        """A batched class's key: its class's, the backend's name and source,
        its C++ compiler, the FOLDSIM_CPU_BATCH* knobs, and the instance count
        and block cap, as the backend's cache_inputs() sees them if it has
        one (what it makes of them: two counts it builds alike share)."""
        env = sorted((k, v) for k, v in os.environ.items() if k.startswith('FOLDSIM_CPU_BATCH'))
        src = getattr(backend, '__file__', '') or ''
        inputs = backend.cache_inputs(instances, lanes_max) if hasattr(backend, 'cache_inputs') else \
            {'instances': instances, 'lanes_max': lanes_max}
        s = json.dumps({'class': ckey, 'backend': backend.__name__, 'src': file_sha(src) if src else '',
                        'inputs': inputs, 'env': env, 'target': self.target,
                        'cxx': self.cxx_identity(backend)}, sort_keys=True)
        return 'b' + sha(s)

    def derived_key(self, tag, ckey, inputs):
        """The key of an object compiled from a class's prepared IR (key
        ckey) with more inputs (a dict): a unit's activity object, a batched
        class's several-thread form."""
        return tag + sha(self.base, tag, ckey, json.dumps(inputs, sort_keys=True))

    def _entry(self, key):
        return os.path.join(self.root, 'o', key[:2], key)

    def _alias(self, key):
        return os.path.join(self.root, 'a', key[1:3], key)

    def _write(self, path, text):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = os.path.join(self.root, 'tmp', uuid.uuid4().hex)
        try:
            with open(tmp, 'w') as fh:
                fh.write(text)
            os.replace(tmp, path)
        except OSError:
            if os.path.exists(tmp):
                os.remove(tmp)

    # -- reading ------------------------------------------------------------------
    def resolve_alias(self, akey, names):
        """The entry key and names an alias (a cut MLIR's key) stands for: the
        prepared IR's names as the build that wrote the alias had them, its
        DPI symbols in this build's spelling (the cut MLIR's, the same
        functions). None if there is no alias."""
        try:
            a = json.load(open(self._alias(akey)))
            key, anames = a['key'], a['names']
        except (OSError, ValueError, KeyError):
            return None
        return key, {p: names.get(p, v) for p, v in anames.items()}

    def fetch(self, key, d, k, names, local=None, final=True, name=None):
        """The entry's files into unit directory d (unit k, names `names`,
        class `name`), renamed to them: its meta (a dict), or None on a miss. local: files
        this build already has that the entry's must equal once renamed (a
        prepared IR); a difference is a miss (and reported). final: a miss
        counts (not when another lookup follows)."""
        if self.verify:
            with self.lock:
                self.misses += final
            return None
        e = self._entry(key)
        done = []
        try:
            meta = json.load(open(os.path.join(e, 'meta.json')))
            for f in meta['files']:
                dst = os.path.join(d, f)
                tmp = dst + '.cache'
                os.makedirs(os.path.dirname(dst), exist_ok=True)   # (a file of a subdirectory: mt/)
                self._copy_renamed(os.path.join(e, f), tmp, meta['k'], k, meta.get('names', {}), names,
                                   meta.get('name'), name)
                if local and f in local and open(tmp).read() != local[f]:
                    os.remove(tmp)
                    with self.lock:
                        self.mismatches.append(f'{key[:16]} {f}: differs from this build\'s once renamed')
                    raise ValueError('mismatch')
                done.append((tmp, dst))
            for tmp, dst in done:
                os.replace(tmp, dst)
            os.utime(os.path.join(e, 'meta.json'))   # recently used
        except (OSError, ValueError, KeyError, TypeError, subprocess.CalledProcessError):
            for tmp, _ in done:
                if os.path.exists(tmp):
                    os.remove(tmp)
            with self.lock:
                self.misses += final
            return None
        with self.lock:
            self.hits += 1
            self.saved += meta.get('seconds', 0.0)
        return meta

    def _copy_renamed(self, src, dst, k0, k, names0, names, name0=None, name=None):
        pairs = symbol_renames(names0, names)
        if pairs is None:
            raise KeyError('names')
        other = bool(name0 and name and name0 != name)   # the class's name (text files only)
        if k0 == k and not pairs and (not other or src.endswith('.o')):
            shutil.copyfile(src, dst)
        elif src.endswith('.o'):
            self._rename_object(src, dst, k0, k, pairs)
        else:
            text = renamer(k0).sub(lambda m: f'fscpu_{m.group(1)}{k}', open(src).read())
            if pairs:
                pat = re.compile(r'@("?)(' + '|'.join(re.escape(s) for s in sorted(pairs, key=len, reverse=True))
                                 + r')("?)(?![\w$."])')
                text = pat.sub(lambda m: f'@{m.group(1)}{pairs[m.group(2)]}{m.group(3)}', text)
            if other:
                text = re.sub(r'(?<![\w$])' + re.escape(name0) + r'(?![\w$])', lambda m: name, text)
            open(dst, 'w').write(text)

    def _rename_object(self, src, dst, k0, k, pairs):
        out = subprocess.run([self.nm, '-P', src], capture_output=True, text=True, check=True).stdout
        pat = renamer(k0)
        ren = {}
        # an object names a DPI function by its C name; only the wrapper arcilator
        # makes for it is named after its MLIR symbol (<symbol>_wrapper)
        wrappers = {o + '_wrapper': n + '_wrapper' for o, n in pairs.items()}
        for s in {line.split()[0] for line in out.splitlines() if line.strip()}:
            n = wrappers.get(s, s)
            if k0 != k:
                n = rename_mangled(n, k0, k) if n.startswith('_Z') else \
                    pat.sub(lambda m: f'fscpu_{m.group(1)}{k}', n)
            if n != s:
                ren[s] = n
        if not ren:
            shutil.copyfile(src, dst)
            return
        syms = dst + '.syms'
        open(syms, 'w').write(''.join(f'{a} {b}\n' for a, b in sorted(ren.items())))
        try:
            subprocess.run([self.objcopy, f'--redefine-syms={syms}', src, dst], capture_output=True, check=True)
        finally:
            os.remove(syms)

    # -- writing ------------------------------------------------------------------
    def store(self, key, d, k, names, files, seconds, aliases=(), **meta):
        """Unit directory d's files (unit k, names `names`) as entry key,
        atomically: written aside, then renamed into place (an entry already
        there stays); each alias names it. In verify mode, an entry already
        there is checked against these files instead."""
        e = self._entry(key)
        if os.path.isdir(e):
            if self.verify:
                self.check(key, d, k, names, files, meta.get('name'))
        else:
            tmp = os.path.join(self.root, 'tmp', f'{key}.{uuid.uuid4().hex}')
            try:
                os.makedirs(tmp)
                for f in files:
                    os.makedirs(os.path.dirname(os.path.join(tmp, f)), exist_ok=True)
                    shutil.copyfile(os.path.join(d, f), os.path.join(tmp, f))
                json.dump(dict(meta, k=k, names=names, files=list(files), seconds=round(seconds, 3),
                               created=time.time()), open(os.path.join(tmp, 'meta.json'), 'w'))
                os.makedirs(os.path.dirname(e), exist_ok=True)
                os.rename(tmp, e)
            except OSError:
                pass   # another build stored it first, or the disk is full: the build goes on uncached
            finally:
                if os.path.isdir(tmp):
                    shutil.rmtree(tmp, ignore_errors=True)
        for a in aliases:
            self.alias(a, key, names)

    def alias(self, akey, key, names):
        """akey (a cut MLIR's key) as a name of entry key. In verify mode, an
        alias already there for another entry is a mismatch: one cut MLIR
        prepared to two classes."""
        p = self._alias(akey)
        try:
            old = json.load(open(p)).get('key')
        except (OSError, ValueError, AttributeError):
            old = None
        if old == key:
            return
        if old and self.verify:
            with self.lock:
                self.mismatches.append(f'alias {akey[:16]}: names {old[:16]}, this build prepared {key[:16]}')
        self._write(p, json.dumps({'key': key, 'names': names}))

    def not_kept(self, why):
        with self.lock:
            self.unkept += 1

    def check(self, key, d, k, names, files, name=None):
        """Verify mode: the entry, renamed to this unit, against the files just
        compiled here (objects up to their string tables, text exactly). A log
        (batch.log: the backend's report, with the time it took) is kept for
        its reader but is no output: it is not compared. A decline against a
        result still differs, in the files."""
        e = self._entry(key)
        tmpd = os.path.join(self.root, 'tmp', f'verify.{uuid.uuid4().hex}')
        os.makedirs(tmpd)
        stored, bad = '?', []
        try:
            meta = json.load(open(os.path.join(e, 'meta.json')))
            stored = meta.get('name', '?')
            if sorted(meta['files']) != sorted(files):
                bad.append(f'files {sorted(meta["files"])} vs {sorted(files)}')
            for f in files if not bad else ():
                if f.endswith('.log'):
                    continue
                t = os.path.join(tmpd, f)
                os.makedirs(os.path.dirname(t), exist_ok=True)
                self._copy_renamed(os.path.join(e, f), t, meta['k'], k, meta.get('names', {}), names,
                                   meta.get('name'), name)
                mine = os.path.join(d, f)
                if f.endswith('.o'):
                    same = elf_signature(t) == elf_signature(mine)
                elif f in REPORTS:
                    same = without_reports(t) == without_reports(mine)
                else:
                    same = open(t, 'rb').read() == open(mine, 'rb').read()
                if not same:
                    bad.append(f)
        except (OSError, ValueError, KeyError, subprocess.CalledProcessError) as ex:
            bad.append(f'unreadable ({ex})')
        finally:
            shutil.rmtree(tmpd, ignore_errors=True)
        with self.lock:
            if bad:
                self.mismatches.append(f'{key[:16]} ({stored}): ' + ', '.join(bad))
            else:
                self.verified += 1

    # -- size ---------------------------------------------------------------------
    def evict(self):
        """Past the cap: the least recently used entries removed down to 90 %
        of it (and aliases whose entry is gone, writes abandoned an hour ago)."""
        return prune(self.root, max_bytes=self.cap, target=0.9, aliases=False)['removed']


# -- the store as a whole -------------------------------------------------------------
def scan(root):
    """[(last use, bytes, path, meta)] of a store's entries."""
    out = []
    base = os.path.join(root, 'o')
    for sub in sorted(os.listdir(base)) if os.path.isdir(base) else ():
        for key in os.listdir(os.path.join(base, sub)):
            e = os.path.join(base, sub, key)
            try:
                size = sum(os.path.getsize(os.path.join(e, f)) for f in os.listdir(e))
                mp = os.path.join(e, 'meta.json')
                used = os.path.getmtime(mp)
                meta = json.load(open(mp))
            except (OSError, ValueError):
                continue
            out.append((used, size, e, meta))
    return out


def prune(root, max_bytes=None, unused_for=None, used_before=None, target=1.0, aliases=True):
    """Trims a store: entries last used before `used_before` (seconds since the
    epoch) or more than `unused_for` seconds ago, then the least recently used
    down to target x max_bytes; then aliases whose entry is gone (when an
    entry went, or `aliases`) and abandoned writes. One trim at a time (a
    lock); an entry is renamed out of place before it is deleted, so a
    reader never sees part of one."""
    root = os.path.abspath(root)
    os.makedirs(os.path.join(root, 'tmp'), exist_ok=True)
    now = time.time()
    with open(os.path.join(root, 'lock'), 'w') as lk:
        fcntl.flock(lk, fcntl.LOCK_EX)
        entries = sorted(scan(root), key=lambda x: x[0])   # the least recently used first
        total = sum(x[1] for x in entries)
        cut = max(used_before or 0, now - unused_for if unused_for is not None else 0)
        removed = freed = 0
        keep = set()
        for used, size, e, meta in entries:
            if used >= cut and (max_bytes is None or total <= target * max_bytes):
                keep.add(os.path.basename(e))
                continue
            gone = os.path.join(root, 'tmp', f'evict.{uuid.uuid4().hex}')
            try:
                os.rename(e, gone)
            except OSError:
                keep.add(os.path.basename(e))
                continue
            shutil.rmtree(gone, ignore_errors=True)
            total -= size
            freed += size
            removed += 1
        dropped = 0
        abase = os.path.join(root, 'a')
        if (removed or aliases) and os.path.isdir(abase):
            for sub in os.listdir(abase):
                for f in os.listdir(os.path.join(abase, sub)):
                    p = os.path.join(abase, sub, f)
                    try:
                        if json.load(open(p))['key'] in keep:
                            continue
                    except (OSError, ValueError, KeyError, TypeError):
                        pass
                    try:
                        os.remove(p)
                        dropped += 1
                    except OSError:
                        pass
        tdir = os.path.join(root, 'tmp')
        for f in os.listdir(tdir):
            p = os.path.join(tdir, f)
            try:
                if f.startswith('evict.') or now - os.path.getmtime(p) > 3600:
                    shutil.rmtree(p) if os.path.isdir(p) else os.remove(p)
            except OSError:
                pass
        return {'removed': removed, 'freed': freed, 'aliases': dropped, 'entries': len(keep), 'bytes': total}


def stats(root):
    entries = scan(root)
    now = time.time()
    kind = lambda x: x[3].get('kind', 'batch' if os.path.basename(x[2]).startswith('b') else 'class')
    units = [x for x in entries if kind(x) == 'class']
    batch = [x for x in entries if kind(x) == 'batch']
    n_alias = 0
    abase = os.path.join(root, 'a')
    for sub in os.listdir(abase) if os.path.isdir(abase) else ():
        n_alias += len(os.listdir(os.path.join(abase, sub)))
    return {'root': os.path.abspath(root), 'entries': len(entries), 'bytes': sum(x[1] for x in entries),
            'classes': len(units), 'batched': sum(1 for x in batch if not x[3].get('declined')),
            'declined': sum(1 for x in batch if x[3].get('declined')), 'aliases': n_alias,
            'models': sum(1 for x in entries if kind(x) == 'model'),
            'objects': sum(1 for x in entries if kind(x) == 'object'),
            'compile_s': round(sum(x[3].get('seconds', 0.0) for x in entries), 1),
            'used_last_hour': sum(1 for x in entries if now - x[0] < 3600),
            'oldest_use_days': round((now - min(x[0] for x in entries)) / 86400, 2) if entries else 0.0,
            'tools': len(os.listdir(os.path.join(root, 't'))) if os.path.isdir(os.path.join(root, 't')) else 0}


def human(n):
    for u in ('B', 'K', 'M', 'G', 'T'):
        if n < 1024 or u == 'T':
            return f'{n:.1f}{u}' if u != 'B' else f'{n}B'
        n /= 1024


def cli(argv, prog='foldsim_cpu_cache.py'):
    """`stats [DIR]` and `prune [DIR] [--max SIZE] [--unused DURATION]
    [--used-before EPOCH]`; DIR defaults to FOLDSIM_CPU_CACHE."""
    import argparse
    ap = argparse.ArgumentParser(prog=prog, description='the CPU backend\'s class cache (FOLDSIM_CPU_CACHE)')
    sub = ap.add_subparsers(dest='cmd', required=True)
    s = sub.add_parser('stats', help='entries, size, aliases, last use')
    s.add_argument('dir', nargs='?', default=os.environ.get('FOLDSIM_CPU_CACHE', ''))
    s.add_argument('--json', action='store_true')
    p = sub.add_parser('prune', help='remove entries: by size (least recently used first) and by last use')
    p.add_argument('dir', nargs='?', default=os.environ.get('FOLDSIM_CPU_CACHE', ''))
    p.add_argument('--max', default=None, help='the size to trim to, e.g. 2G (default: FOLDSIM_CPU_CACHE_MAX if set)')
    p.add_argument('--unused', default=None, metavar='DURATION',
                   help='remove entries not used for this long (90, 30m, 12h, 7d)')
    p.add_argument('--used-before', type=float, default=None, metavar='EPOCH',
                   help='remove entries last used before this time (seconds since the epoch): a CI job keeps '
                        'what its builds used by passing its start time')
    a = ap.parse_args(argv)
    if not a.dir:
        sys.exit(f'{prog}: no cache directory (an argument or FOLDSIM_CPU_CACHE)')
    if not os.path.isdir(os.path.join(a.dir, 'o')):
        sys.exit(f'{prog}: {a.dir}: not a class cache')
    if a.cmd == 'stats':
        st = stats(a.dir)
        if a.json:
            print(json.dumps(st, indent=1))
        else:
            print(f'{st["root"]}: {st["entries"]} entries, {human(st["bytes"])} ({st["classes"]} classes, '
                  f'{st["batched"]} batched objects, {st["declined"]} declines'
                  + (f', {st["models"]} models, {st["objects"]} objects' if st['models'] or st['objects'] else '')
                  + f'); {st["aliases"]} aliases; '
                  f'{st["compile_s"]} s of compilation; {st["used_last_hour"]} used in the last hour, '
                  f'the oldest last used {st["oldest_use_days"]} days ago; {st["tools"]} tool digests')
        return
    mx = a.max or os.environ.get('FOLDSIM_CPU_CACHE_MAX')
    r = prune(a.dir, max_bytes=parse_size(mx) if mx else None,
              unused_for=parse_duration(a.unused) if a.unused else None, used_before=a.used_before)
    print(f'{os.path.abspath(a.dir)}: {r["removed"]} entries removed ({human(r["freed"])}), {r["aliases"]} aliases; '
          f'{r["entries"]} entries, {human(r["bytes"])} left')


def open_cache(root, tool, opt, march, foldsim_opt='foldsim-opt', options=None):
    """The cache at root (FOLDSIM_CPU_CACHE when root is empty), or None.
    options: the backend's options that change what it compiles (in every key)."""
    root = root or os.environ.get('FOLDSIM_CPU_CACHE', '')
    if not root:
        return None
    return ClassCache(root, parse_size(os.environ.get('FOLDSIM_CPU_CACHE_MAX') or '5G'), tool, opt, march,
                      foldsim_opt, verify=os.environ.get('FOLDSIM_CPU_CACHE_VERIFY', '0') not in ('', '0'),
                      options=options)


if __name__ == '__main__':
    cli(sys.argv[1:])
