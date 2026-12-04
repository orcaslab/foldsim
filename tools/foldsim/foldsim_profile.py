#!/usr/bin/env python3
"""Decode a foldsim simulator's profile stream (FOLDSIM_PROFILE, foldsim --profile).

    foldsim_profile.py decode --json <out>/foldsim_sim.json <profile.bin|.hex> [-o profile.csv] [--raw]
    foldsim_profile.py refgen --json <out>/foldsim_sim.json --target <hierarchy> -o ref_dump.svh
    foldsim_profile.py snapshot --json <out>/foldsim_sim.json <profile.bin|.hex> [-o words.txt] [--at F | --sweep K]

The stream is 64-bit words (a .bin file: little endian; a .hex file: a word a line), a record a
sampled row: a header {kind[63:60] = 1, source[59:48], instance[47:28], payload words[27:20],
T[19:0]} and the row's words. `foldsim_sim.json`'s `profile` names each source (a copy of a class),
its instances and its row's fields. A sample at T holds the observers' values after target cycles
0 .. T-1. The observers are narrow and never cleared; decode unwraps them: T and every accumulator
(kinds acc, hist<k>) grow by the difference to the sample before, modulo their width, which is
exact while samples are no further apart than `max_period_log2` allows. With `--value K` (FoldScout's
run-time enable), a field of an observer that value does not have (`values`, a backend's) is left out,
and must be zero in the stream.

decode writes a line a sample, instance and field:
    config,target_cycle,class,copy,instance,path,label,kind,value
(--raw: the sampled bits themselves, not unwrapped, as `refgen`'s reference prints them). --groups: also, after a
row's fields, a line a group (C4: the fields one event was cut into, --profile-toggles-chunk; the JSON field's
`group`) labelled with the group's name, its value the sum of its fields' unwrapped totals (the whole event's count).
Refused by name with --raw (the sampled bits are not totals), and for a group whose fields are not all accumulating
of one kind and one path.
asserts (C9) reports each instance's asserts and assumes from the stream's last sample of it:
    instance,path,label,kind,failures,first[,cycles]
(failures: the failing target cycles before the sample, of `cycles` (--cycles); first: the first failing target cycle, or -
if none; modulo 2^tick_bits once the sample is past that many cycles: then marked `~`).
self (C15, a simulator built with --profile-self) writes the run's host cycles by configuration and copy, a line
each (the last record's totals; copy `(simulator)` the simulator's own):
    config,copy,frames,frame,host_cycles,busy,wait_input,wait_output,idle,bubble,memory,trace,state,ready,absent,
    ii_limited,host_per_target
a copy's state .. ii_limited derived from the schedule (the JSON's `self`), its other host cycles the simulator's
stops (the causes after busy). `--own-frame CONFIG=N,...`: a configuration's frame were its schedule its own (a
key's own schedule, FOLDSCOUT_MULTISCHED), what its busy host cycles would be (`own_busy`, frames x N): a
projection for the choice, not a measurement. FOLDSCOUT_MULTISCHED (--multi-schedule, --key-schedules: the JSON's
`self.schedules`): the record says its schedule (the united simulator's outputs are the selected schedule's), and
the run is accounted with that schedule's frame, copies and configurations (named with ;value=<key> or
;schedule=<n>); a copy only other schedules have is `foreign` throughout (a column of its own: the union may run it
on another schedule's controls, on nothing the run's target reads). A stream of two schedules is refused by
name (the key changes only in the simulator's reset, which restarts the counters: one stream a run).
snapshot (C10, a simulator built with --snapshot-port and --profile) writes the words of one readout sweep of the
stream (records of kind 6, the source `"kind": 6` of the JSON: a header {kind 6, source, [47:28] the record's number
in the sweep, [27:20] its words, [19:0] the frames the simulator had started, low 20 bits} and at most `chunk` words
each, in the sweep's order), a word a line in hex, as `foldsim_snapshot.py readout` takes them: the last sweep, the
K-th (--sweep, from 0) or the one taken at F frames (--at). A sweep that is cut short, out of order or of other
frames between its records is refused.
refgen writes SystemVerilog for a bench of the unfolded target, whose observers are the same
registers: a task `prof_ref_dump(fd, T)` that prints every observer as decode --raw does, and
`prof_ref_zero()` that starts them at zero (as the simulator's reset does).
"""
import argparse
import os
import re
import json
import struct
import sys


def read_words(path):
    if path.endswith('.hex'):
        return [int(l, 16) for l in open(path) if l.strip()]
    data = open(path, 'rb').read()
    if len(data) % 8:
        sys.exit(f'{path}: not a whole number of 64-bit words')
    return [w for (w,) in struct.iter_unpack('<Q', data)]


def records(words, prof=None):
    """(kind, source, instance, T, payload words) of each record. (C6c: a batch of trace records, kind 7, is
    one record here, its words after the first its payload: its length is from the JSON's trace sources.)"""
    i = 0
    while i < len(words):
        h = words[i]
        n = (h >> 20) & 0xff
        # (A trace record's count is 7 bits: its top bit says entries of its source were lost before it.)
        if h >> 60 == 2:
            n &= 0x7f
        if h >> 60 == 7:
            if prof is None:
                sys.exit(f'profile stream: a batch of trace records (kind 7) at word {i}, read without the JSON')
            sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
            import foldsim_trace
            n = foldsim_trace.record_words(prof, words, i) - 1
        if i + 1 + n > len(words):
            sys.exit(f'profile stream: a record of {n} words at word {i} runs past the end')
        yield h >> 60, (h >> 48) & 0xfff, (h >> 28) & 0xfffff, h & 0xfffff, words[i + 1:i + 1 + n]
        i += 1 + n


def snapshots(prof, words):
    """C10: the readout sweeps of the stream (kind 6), whole: [(frames started mod 2^20, words)], in order."""
    src = next((s for s in prof['sources'] if s.get('kind') == 6), None)
    if src is None:
        sys.exit('snapshot: no readout on this stream (a simulator built without --snapshot-port and --profile)')
    total, chunk = src['words'], src['chunk']
    out, cur, at = [], None, None
    for kind, sid, number, tick, payload in records(words, prof):
        if kind != 6 or sid != src['id']:
            continue
        if number == 0 and cur:
            sys.exit(f'snapshot: a sweep ends after {len(cur)} of its {total} words (another starts)')
        if cur is None:
            if number != 0:
                sys.exit(f'snapshot: a sweep begins at its record {number}, not 0 (the stream was cut)')
            cur, at = [], tick
        if number != (len(cur) // chunk) & 0xfffff or len(payload) != min(chunk, total - len(cur)):
            sys.exit(f'snapshot: record {number} of {len(payload)} words after {len(cur)} words of the sweep '
                     f'(records of {chunk}, {total} in all)')
        if tick != at:
            sys.exit(f'snapshot: a sweep\'s records of {at} and {tick} frames')
        cur += payload
        if len(cur) == total:
            out.append((at, cur))
            cur = None
    if cur is not None:
        sys.exit(f'snapshot: the stream ends within a sweep ({len(cur)} of its {total} words)')
    return out


def accumulates(kind):
    return kind == 'acc' or kind.startswith('hist')


def configuration(prof, counts, value):
    """FoldScout: `--counts M=n,...` and `--value K` as a run's configuration: ({model: count}, value or
    None), checked against what the sources' rules name."""
    cfg = {}
    for item in filter(None, (counts or '').split(',')):
        model, _, n = item.partition('=')
        if not n.isdigit():
            sys.exit(f'--counts {item}: not MODEL=COUNT')
        cfg[model] = int(n)
    named = {m for s in prof['sources'] for r in s.get('present', []) for m, _ in r['counts']}
    if set(cfg) - named:
        sys.exit(f'--counts: no run-time count of {", ".join(sorted(set(cfg) - named))} in this simulator')
    if cfg and named - set(cfg):
        sys.exit(f'--counts: the count of {", ".join(sorted(named - set(cfg)))} is missing')
    if value is not None and 'value_input' not in prof:
        sys.exit('--value: no run-time value in this simulator')
    return cfg, value


def present(src, inst, cfg):
    """Whether the run's configuration has instance `inst` of the source: an instance a count or the
    selected value leaves out has no state pass, so no row. Without a configuration: every instance."""
    counts, value = cfg
    rule = src['present'][inst] if 'present' in src else None
    if rule is None:
        return True
    if counts and any(counts[m] < least for m, least in rule['counts']):
        return False
    return value is None or 'values' not in rule or value in rule['values']


def has_field(f, cfg):
    """Whether the run's selected value has field `f`: an observer some values of a run-time enable have
    (a backend's, `values`) is zero, and no field of the RTL, at the others; a lifted register of those values'
    bodies alone (`"held": false`) is no field of the RTL there either, and is left out whatever it holds."""
    value = cfg[1]
    return value is None or 'values' not in f or value in f['values']


class SelfAccounting:
    """C15: the simulator's self records, unwrapped, and the host cycles they imply. A record at the start of frame
    T holds the host cycles so far by cause (32-bit counters, unwrapped here), and with run-time counts or a selected
    value the configuration of the frames before it: a frame of a changed configuration is always sampled, so every
    frame between two records is of the later record's configuration (`changes` finds a lost one: refused by name).
    Each copy's host cycles are derived, not counted: a frame of configuration C is `frame` host cycles of every copy,
    of which the JSON's `configs[C].copies` says how many are its state passes, ready passes alone, passes of
    instances C leaves out (absent) and positions with none of its passes (ii_limited: the frame is longer than its
    own work); every host cycle a position does not move (the record's other causes) is idle for every copy."""
    COPY = ('state', 'ready', 'absent', 'ii_limited')

    def __init__(self, prof):
        self.me = prof['self']
        self.tick_mask = (1 << prof['tick_bits']) - 1
        self.values = set(self.me.get('values', []))
        self.causes = [f for f in self.me['fields'] if f not in self.values and f != 'changes']
        self.configs = {c['index']: c for c in self.me.get('configs', [])} or {0: {'index': 0, 'name': '-'}}
        self.copies = self.me.get('copies', [])
        # (FOLDSCOUT_MULTISCHED: a schedule each of the united simulator's, each with its own frame, copies and
        # configurations; the record's `schedule` field says whose the run is -- see schedule().)
        self.schedules = {s['schedule']: s for s in self.me.get('schedules', [])}
        self.schedule = None
        if self.schedules:
            self.COPY = SelfAccounting.COPY + ('foreign',)
        # (Overlapped frames: a configuration's `tails`, each copy's passes in slots past the frame -- the frame
        # before's -- of its state, ready and absent ones. The run's first frame has no frame before: none of them
        # runs there, so in that frame alone they are `fill`, the positions the overlap leaves empty.)
        self.overlapped = any('tails' in c for c in self.configs.values()) or \
            any('tails' in c for s in self.schedules.values() for c in s['configs'])
        if self.overlapped:
            self.COPY = self.COPY + ('fill',)
        self.first = None
        self.last = {}
        self.T = None
        self.total = {f: 0 for f in self.causes}
        self.total['T'] = 0
        self.per = {}
        self.split = False

    def add(self, tick, payload):
        me, w = self.me, self.me['width']
        row = sum(x << (64 * k) for k, x in enumerate(payload))
        m = (1 << w) - 1
        raw = {label: (row >> (k * w)) & m for k, label in enumerate(me['fields'])}
        T = tick if self.T is None else self.T + (((tick - self.T) & self.tick_mask) or (self.tick_mask + 1))
        rec = {'T': T}
        for label, v in raw.items():
            if label in self.values:
                continue
            last = self.last.get(label, 0)
            rec[label] = last + ((v - last) & m)
        if self.schedules:
            self.use_schedule(raw['schedule'], T)
        forced, of = ((raw['config'] >> 31) & 1, raw['config'] & 0x7fffffff) if 'config' in raw else (0, 0)
        if 'changes' in rec and rec['changes'] - self.last.get('changes', 0) != forced:
            sys.exit(f'profile stream: the self record of a changed configuration before T {T} was lost: the '
                     'frames between the records before and after it are of two configurations (per-configuration '
                     'accounting not exact; --profile-stall loses no record)')
        if of not in self.configs:
            sys.exit(f'profile stream: a self record of configuration index {of}, which the JSON does not list')
        # (The run's first frame is of the first record past it: the frames between two records are the later's.)
        if self.first is None and T > 0:
            self.first = of
        part = self.per.setdefault(of, dict({f: 0 for f in self.causes}, T=0))
        part['T'] += T - (self.T if self.T is not None else 0)
        for f in self.causes:
            part[f] += rec[f] - self.last.get(f, 0)
        self.last = {f: rec[f] for f in rec if f != 'T'}
        self.T = T
        self.total = dict(rec)
        rec['of'], rec['forced'] = of, forced
        return rec

    def use_schedule(self, n, T):
        """FOLDSCOUT_MULTISCHED: the run's schedule, from its first record (the united simulator's outputs are the
        selected schedule's simulator's: its record, its frame, its copies' passes). Every copy of every schedule is
        accounted: one the run's schedule has none of is `foreign` at every position of its frames -- the union may
        drive it by another schedule's controls (it passes, on no instance of the run's target: nothing it computes
        is read at the run's key), so none of it is the run's state, ready, absent or ii_limited. A run is of
        one schedule: the key that selects it changes only in the simulator's reset, which restarts the counters,
        so a stream of two is refused by name (decode each run's stream on its own)."""
        if self.schedule is not None:
            if n != self.schedule:
                sys.exit(f'profile stream: a self record of schedule {n} at T {T} after records of schedule '
                         f'{self.schedule}: a run is of one schedule (its key changes only in the simulator\'s reset, '
                         'which restarts the counters): decode each run\'s stream on its own')
            return
        if n not in self.schedules:
            sys.exit(f'profile stream: a self record of schedule {n}, which the JSON does not list')
        me = self.schedules[n]
        self.schedule = n
        self.configs = {c['index']: c for c in me['configs']}
        mine = {c['copy']: k for k, c in enumerate(me['copies'])}
        self.copies, self.copy_of = [], {}
        for s in self.me['schedules']:
            for cp in s['copies']:
                if cp['copy'] not in self.copy_of:
                    self.copy_of[cp['copy']] = mine.get(cp['copy'])
                    self.copies.append(cp)
        # (A copy of other schedules' alone: foreign at every position of the run's frames.)
        for c in self.configs.values():
            row = c.get('copies') or []
            c['copies_all'] = [row[self.copy_of[cp['copy']]] + [0] if self.copy_of[cp['copy']] is not None
                               else [0, 0, 0, 0, c['frame']] for cp in self.copies]
            if 'tails' in c:
                c['tails_all'] = [c['tails'][self.copy_of[cp['copy']]] if self.copy_of[cp['copy']] is not None
                                  else [0, 0, 0] for cp in self.copies]

    def copy_counts(self, frames_of):
        """{copy: {state, ready, absent, ii_limited}} for `frames_of` {config index: frames}."""
        out = {}
        for k, cp in enumerate(self.copies):
            n = dict.fromkeys(self.COPY, 0)
            for of, frames in frames_of.items():
                row = self.configs[of].get('copies_all', self.configs[of].get('copies'))
                if row:
                    for label, x in zip(self.COPY, row[k]):
                        n[label] += frames * x
                # (The run's first frame: its passes of slots past the frame did not run.)
                tails = self.configs[of].get('tails_all', self.configs[of].get('tails'))
                if tails and of == self.first and frames:
                    for label, x in zip(('state', 'ready', 'absent'), tails[k]):
                        n[label] -= x
                        n['fill'] += x
            out[cp['copy']] = n
        return out

    def copy_rows(self, part, of=None):
        """A copy's rows: (class, copy, instance, path, label, kind, value); `part` the record's totals (of every
        configuration, or of `of` alone)."""
        frames = {of: part['T']} if of is not None else {k: p['T'] for k, p in self.per.items()}
        rows = []
        counts = self.copy_counts(frames)
        for cp in self.copies:
            n = counts[cp['copy']]
            for label in self.COPY:
                rows.append((cp['class'], cp['copy'], '-', '(self)/' + cp['copy'], label, 'self', n[label]))
            # (Every other host cycle of the simulator is idle for the copy: the position did not move.)
            rows.append((cp['class'], cp['copy'], '-', '(self)/' + cp['copy'], 'stopped', 'self',
                         part['host_cycles'] - part['busy']))
        return rows



def decode(prof, words, raw=False, config='-', cfg=({}, None), groups=False):
    """The stream's samples: (config, T, class, copy, instance, path, label, kind, value)."""
    tick_mask = (1 << prof['tick_bits']) - 1
    sources = {s['id']: s for s in prof['sources']}
    time, total = {}, {}
    me = prof.get('self')
    acct = None
    for kind, sid, inst, tick, payload in records(words, prof):
        if kind == 5 and me and sid == me['id']:
            # The simulator's own host cycles by cause, counted up to the start of frame T; and (C15 v2)
            # each copy's, derived from the schedule and the frames of each configuration.
            if raw:
                row = sum(w << (64 * k) for k, w in enumerate(payload))
                m = (1 << me['width']) - 1
                for k, label in enumerate(me['fields']):
                    yield (config, tick, '(simulator)', '-', '-', '', label, 'self', (row >> (k * me['width'])) & m)
                continue
            if acct is None:
                acct = SelfAccounting(prof)
            rec = acct.add(tick, payload)
            for label in me['fields']:
                if label not in acct.values:
                    yield (config, rec['T'], '(simulator)', '-', '-', '', label, 'self', rec[label])
            for row in acct.copy_rows(acct.total):
                yield (config, rec['T']) + row
            # (By configuration, once the run has had several (a count or a value changed in it): the frames of
            # each so far as its target cycles. A run of one configuration has its rows under the run's name.)
            if len(acct.per) > 1:
                # (The record's configuration; at the first change, the one before it too.)
                for of in ([rec['of']] if len(acct.per) > 2 or acct.split else list(acct.per)):
                    name = acct.configs[of]['name']
                    part = acct.per[of]
                    for label in acct.causes:
                        yield (name, part['T'], '(simulator)', '-', '-', '', label, 'self', part[label])
                    for row in acct.copy_rows(part, of):
                        yield (name, part['T']) + row
                acct.split = True
            continue
        if kind != 1:
            continue
        src = sources.get(sid)
        if src is None or inst >= len(src['instances']):
            sys.exit(f'profile stream: a row of source {sid}, instance {inst}: not in the JSON')
        if not present(src, inst, cfg):
            sys.exit(f'profile stream: a row of {src["copy"]} instance {src["instances"][inst]}, which '
                     f'the configuration ({config}) does not have')
        row = sum(w << (64 * k) for k, w in enumerate(payload))
        key = (sid, inst)
        # A first sample is at T itself; a later one the difference on, a whole period if none.
        t = time.get(key)
        t = tick if t is None else t + (((tick - t) & tick_mask) or (tick_mask + 1))
        time[key] = t
        # (FOLDSCOUT_PR spare lanes: the row's bits no field of this JSON has are zero, or the region loaded is
        # one built later, whose fields only its build's JSON lists.)
        spare = src.get('spare')
        if spare and (row >> spare['lsb']) & ((1 << spare['width']) - 1):
            sys.exit(f'profile stream: {src["copy"]} instance {src["instances"][inst]}: its row\'s spare bits '
                     f'({spare["lsb"]}..{spare["lsb"] + spare["width"] - 1}) are not zero at T {tick}: the region '
                     'loaded has observers this JSON does not list (a backend built later with --static-part: '
                     'decode with its build\'s JSON)')
        sums = {}
        for f in src['fields']:
            m = (1 << f['width']) - 1
            v = (row >> f['lsb']) & m
            if not has_field(f, cfg):
                # (Not held at zero: a lifted register of the values' bodies alone, whose bits at the others are a
                # body nothing reads -- left out, as an absent instance.)
                if v and f.get('held', True):
                    sys.exit(f'profile stream: {src["copy"]} instance {src["instances"][inst]}: field {f["name"]} '
                             f'is {v} at T {tick}, but the configuration ({config}) does not have it (held at zero)')
                continue
            if not raw:
                if accumulates(f['kind']):
                    last = total.get(key + (f['name'],), 0)
                    v = last + ((v - last) & m)
                    total[key + (f['name'],)] = v
                elif f['kind'] == 'min':
                    v ^= m
            yield (config, tick if raw else t, src['class'], src['copy'], src['instances'][inst],
                   f['path'], f['label'], f['kind'], v)
            if groups and f.get('group'):
                g = sums.setdefault(f['group'], [f['path'], f['kind'], 0])
                if g[0] != f['path'] or g[1] != f['kind'] or not accumulates(f['kind']):
                    sys.exit(f'profile: --groups: group {f["group"]} of {src["copy"]}: its fields are not all '
                             f'accumulating of one kind and one path ({f["label"]}: {f["kind"]} at "{f["path"]}")')
                g[2] += v
        for name, (path, kind, v) in sums.items():
            yield (config, t, src['class'], src['copy'], src['instances'][inst], path, name, kind, v)


def self_table(prof, words, own=''):
    """`self`: the run's host cycles by configuration and copy (the last record's totals)."""
    if 'self' not in prof:
        sys.exit('self: no self record in this simulator (built without --profile-self)')
    acct = SelfAccounting(prof)
    for kind, sid, inst, tick, payload in records(words, prof):
        if kind == 5 and sid == acct.me['id']:
            acct.add(tick, payload)
    if acct.T is None:
        sys.exit('self: no self record in the stream')
    owns = {}
    for item in filter(None, own.split(',')):
        name, _, n = item.rpartition('=')
        if not n.isdigit() or not name:
            sys.exit(f'--own-frame {item}: not CONFIG=N')
        owns[name] = int(n)
    stops = ['wait_input', 'wait_output', 'idle', 'bubble', 'memory', 'trace']
    cols = ['config', 'copy', 'frames', 'frame', 'host_cycles', 'busy'] + stops + list(acct.COPY) + \
        ['host_per_target'] + (['own_frame', 'own_busy'] if owns else [])
    lines = [','.join(cols)]
    for of, part in sorted(acct.per.items()):
        cfg = acct.configs[of]
        name, frames = cfg['name'], part['T']
        base = {'config': name, 'frames': frames, 'frame': cfg.get('frame', ''), 'host_cycles': part['host_cycles'],
                'busy': part['busy'], 'host_per_target': f'{part["host_cycles"] / frames:.4f}' if frames else ''}
        base.update({k: part.get(k, 0) for k in stops})
        if owns:
            base['own_frame'] = owns.get(name, '')
            base['own_busy'] = frames * owns[name] if name in owns else ''
        rows = [dict(base, copy='(simulator)')]
        for cp, n in acct.copy_counts({of: frames}).items():
            rows.append(dict(base, copy=cp, **n))
        for row in rows:
            lines.append(','.join(str(row.get(c, '')) for c in cols))
    return '\n'.join(lines) + '\n'


def refgen(prof, target, cfg=({}, None), config='-', renames=(), split_ref='{counter}__{child}'):
    lines = ['// Generated by foldsim_profile.py refgen: the unfolded target\'s observers, printed as',
             '// `foldsim_profile.py decode --raw` prints the simulator\'s.']
    refs = []
    for src in prof['sources']:
        for k, inst in enumerate(src['instances']):
            if not present(src, k, cfg):
                continue
            # The root model's own instance is the target itself.
            base = target if src['class'].endswith('_model') and len(src['instances']) == 1 and inst == 'logic' \
                else target + '.' + inst.replace('/', '.')
            for f in src['fields']:
                if not has_field(f, cfg):
                    continue
                # (A lifted counter is the design's register of another name. A child's counter of a split
                # one, --split-counters, is no register of the design: the reference's own count of the child's
                # events beside the counter, named by --split-ref, the child's instance name made a name.)
                if 'split_of' in f:
                    path, _, counter = f['split_of'].rpartition('/')
                    scope, _, leaf = f['child'].rpartition('.')
                    name = split_ref.format(counter=counter, child=re.sub(r'\W', '_', f['child']), scope=scope,
                                            leaf=leaf)
                    ref = base + '.' + ((path + '/') if path else '').replace('/', '.') + \
                        re.sub(r'\.\.+', '.', name).strip('.')
                else:
                    ref = base + '.' + f.get('rtl', f['name']).replace('/', '.')
                # (--rename: the RTL's spelling of a path, where the netlist's differs: g_0 for g[0].)
                for pattern, repl in renames:
                    ref = re.sub(pattern, repl, ref)
                # (A part of a packed register the import split: its bits of the RTL's register.)
                # (By shift and mask: a select would index a packed array's elements.)
                lsb = f.get('rtl_lsb', f.get('split_lsb'))
                if lsb is not None:
                    ref = f'(({ref} >> {lsb}) & {f["width"]}\'h{(1 << f["width"]) - 1:x})'
                refs.append((src, inst, f, ref))
    lines.append('task automatic prof_ref_zero();')
    done = set()
    for whole in dict.fromkeys(ref[2:].split(' >> ', 1)[0] if 'rtl_lsb' in f or 'split_lsb' in f else ref
                               for src, inst, f, ref in refs):
        lines.append(f'  {whole} = 0;')
    for src, inst, f, ref in refs:
        tick = ref[:ref.rindex('.') + 1] + 'foldsim_obs_tick__t'
        done.add(tick)
    lines.append('endtask')
    lines.append('task automatic prof_ref_dump(int fd, longint t);')
    for src, inst, f, ref in refs:
        lines.append(f'  $fdisplay(fd, "{config},%0d,{src["class"]},{src["copy"]},{inst},{f["path"]},{f["label"]},'
                     f'{f["kind"]},%0d", t, {ref});')
    lines.append('endtask')
    return '\n'.join(lines) + '\n'


def asserts(prof, words, config='-', cfg=({}, None)):
    """C9: (instance, path, label, kind, failures, first, cycles) of each assert of each instance, at its last
    sample (cycles: the target cycles it covers)."""
    roles = {}
    for src in prof['sources']:
        for f in src['fields']:
            if f.get('source') == 'assert' and 'role' in f:
                roles[(src['class'], f['label'])] = (f['assert'], f['assert_kind'], f['role'])
    tick_bits = prof['tick_bits']
    last = {}
    for rec in decode(prof, words, False, config, cfg):
        _, t, cls, _, inst, path, label, kind, value = rec
        m = roles.get((cls, label))
        if m is None:
            continue
        name, akind, role = m
        key = (inst, path, name)
        cur = last.setdefault(key, {'kind': akind, 't': -1})
        if t >= cur['t']:
            if t > cur['t']:
                cur.update(t=t, count=None, fired=None, first=None)
            cur[role] = value
    out = []
    for (inst, path, name), v in sorted(last.items()):
        first = '-'
        if v.get('fired'):
            first = str(v['first']) if v['t'] <= (1 << tick_bits) else f'~{v["first"]}'
        out.append((inst, path, name, v['kind'], v.get('count'), first, v['t']))
    return out


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest='cmd', required=True)
    d = sub.add_parser('decode')
    d.add_argument('--json', required=True)
    d.add_argument('stream')
    d.add_argument('-o', '--out', default='-')
    d.add_argument('--raw', action='store_true')
    d.add_argument('--config', default='-')
    d.add_argument('--sort', action='store_true', help='order the lines (a comparison with a reference)')
    d.add_argument('--groups', action='store_true',
                   help='also a line a group of chunked fields (e.g. toggles_0.. -> toggles), their sum')
    s = sub.add_parser('asserts')
    s.add_argument('--json', required=True)
    s.add_argument('stream')
    s.add_argument('-o', '--out', default='-')
    s.add_argument('--config', default='-')
    s.add_argument('--cycles', action='store_true', help='a last column: the target cycles the sample covers')
    sp = sub.add_parser('self')
    sp.add_argument('--json', required=True)
    sp.add_argument('stream')
    sp.add_argument('-o', '--out', default='-')
    sp.add_argument('--own-frame', default='', metavar='CONFIG=N,...')
    sn = sub.add_parser('snapshot')
    sn.add_argument('--json', required=True)
    sn.add_argument('stream')
    sn.add_argument('-o', '--out', default='-')
    which = sn.add_mutually_exclusive_group()
    which.add_argument('--at', type=int, help='the sweep taken at this many frames started')
    which.add_argument('--sweep', type=int, help='the K-th sweep of the stream (from 0)')
    r = sub.add_parser('refgen')
    r.add_argument('--json', required=True)
    r.add_argument('--target', required=True)
    r.add_argument('-o', '--out', default='-')
    r.add_argument('--config', default='-')
    r.add_argument('--rename', action='append', default=[], metavar='REGEX=REPLACEMENT',
                   help='rewrite each reference path (the RTL\'s spelling of a generate block: g_(\\d+)=g[\\1])')
    r.add_argument('--split-ref', default='{counter}__{child}', metavar='FORMAT',
                   help='--split-counters: the reference register of a child\'s counter, beside the counter in '
                        'its module (the bench\'s own count of the child\'s events): {counter} the counter\'s RTL '
                        'name, {child} the child instance\'s name, made a name; {scope} and {leaf} the instance\'s '
                        'name before and after its last `.` (a generate block\'s scope: \'{scope}.{counter}_{leaf}\', '
                        'with --rename)')
    for p in (d, r, s):
        p.add_argument('--counts', default='', metavar='MODEL=N,...',
                       help='FoldScout: the run-time instance counts of the run (rows of the instances they '
                            'leave out are an error; refgen leaves them out)')
        p.add_argument('--value', type=int, default=None, help='FoldScout: the selected value (key) of the run')
    a = ap.parse_args()
    prof = json.load(open(a.json)).get('profile')
    if not prof:
        sys.exit(f'{a.json}: no `profile` (a simulator built without --profile)')
    out = sys.stdout if a.out == '-' else open(a.out, 'w')
    if a.cmd == 'self':
        out.write(self_table(prof, read_words(a.stream), a.own_frame))
        return
    if a.cmd == 'snapshot':
        sweeps = snapshots(prof, read_words(a.stream))
        if not sweeps:
            sys.exit('snapshot: no whole sweep on the stream')
        if a.at is not None:
            k = next((k for k, (t, _) in enumerate(sweeps) if t == a.at & 0xfffff), None)
            if k is None:
                sys.exit(f'snapshot: no sweep at {a.at} frames (sweeps at ' +
                         ', '.join(str(t) for t, _ in sweeps) + ')')
        else:
            k = len(sweeps) - 1 if a.sweep is None else a.sweep
            if not 0 <= k < len(sweeps):
                sys.exit(f'snapshot: sweep {k} of {len(sweeps)}')
        t, ws = sweeps[k]
        out.write(''.join(f'{w:016x}\n' for w in ws))
        print(f'snapshot: sweep {k} of {len(sweeps)}: {len(ws)} words, at {t} frames (mod 2^20)', file=sys.stderr)
        return
    cfg = configuration(prof, a.counts, a.value)
    if a.config == '-' and (cfg[0] or cfg[1] is not None):
        a.config = ';'.join([f'{m}={n}' for m, n in sorted(cfg[0].items())]
                            + ([f'value={cfg[1]}'] if cfg[1] is not None else []))
    if a.cmd == 'refgen':
        out.write(refgen(prof, a.target, cfg, a.config, [r.split('=', 1) for r in a.rename], a.split_ref))
        return
    if a.cmd == 'asserts':
        out.write('instance,path,label,kind,failures,first' + (',cycles' if a.cycles else '') + '\n')
        for rec in asserts(prof, read_words(a.stream), a.config, cfg):
            out.write(','.join(str(x) for x in rec[:None if a.cycles else -1]) + '\n')
        return
    if a.groups and a.raw:
        sys.exit('profile: --groups with --raw: the sampled bits are not totals (decode without --raw)')
    lines = [','.join(str(x) for x in rec)
             for rec in decode(prof, read_words(a.stream), a.raw, a.config, cfg, a.groups)]
    if a.sort:
        lines.sort()
    else:
        out.write('config,target_cycle,class,copy,instance,path,label,kind,value\n')
    out.write('\n'.join(lines) + ('\n' if lines else ''))


if __name__ == '__main__':
    main()
