#!/usr/bin/env python3
"""State snapshot and replay (C10): a simulator's state at a target cycle, as the design's own.

A static simulator keeps the target's state in memories it addresses itself: a class's registers a row an
instance, its memories a row an entry and instance, a single model's registers as they are. So the state after
F target cycles is read from a simulator that has taken F frames and holds (no input token of cycle F offered):
nothing is added to the design for it (no scan chain). This tool maps that state to the design's register and
memory names and loads it into the unfolded design in Verilator, which then replays a window of target cycles
with every signal visible (a waveform), from the same stimulus; the window's outputs are compared with the
simulator's own, which is what shows a snapshot faithful.

usage: foldsim_snapshot.py build ref|sim --sim-json <foldsim_sim.json> --out <objdir> [--clock clk] <sources...>
           the replay harness (foldsim_replay.cpp) on the unfolded design (ref: top and ports from the JSON) or on
           the simulator (sim), with Verilator; <objdir>/replay is the binary
       foldsim_snapshot.py map --gen <dir of the generation> --sim-list <file> [--ref-list <file>] -o <map.json>
           where each register and memory of the design is in the simulator (the fold's snapshot_map.json, of
           `foldsim --snapshot`, with the names of both as Verilator has them: <binary> +list=<file>), and under
           which name the unfolded design has it; a store this version cannot read exactly is refused by name
       foldsim_snapshot.py convert --map <map.json> <simulator dump> -o <state file>
           a simulator's dump (taken by the harness at +pause=<F>) as the design's state after F cycles
       foldsim_snapshot.py compare <state file> <reference dump> [--not-defined <file>]
           the state against the unfolded design's own dump at the same cycle (every element of the first; those
           named in --not-defined, replay --state-unknown's, are not compared and counted as refused)
       foldsim_snapshot.py check --gen <dir> --work <dir> --at <F>[,<F>...] --window <K> --cycles <T> [--seed S]
                                 [--stall P] [--bubble P] [--reset NAME:N[:low]] <sources...>
           the whole round trip on a random stimulus, for each F: the simulator (stalls and bubbles at random)
           held after F target cycles and its state read; that state against the unfolded design's own at F
           (STATE-MATCH); the unfolded design, every register and memory first at random, loaded with it and
           run K cycles: its outputs against the simulator's of those cycles (REPLAY-MATCH) and its state after
           them against the design's own run's (END-MATCH); the design's own run starts from 0 but for the
           bits the compiler removed, which it starts with the compiler's constants (an initial value is x)
           --hold-at: the simulator holds itself at F (a build with --hold-at: hold_at_cycle, its prof_hold ANDed into
           `advance`) while every input token is offered, and must have started exactly F frames (HELD-MATCH); a
           readout on the profile stream (--snapshot-port with --profile) is decoded from the stream's kind-6
           records (foldsim_profile.py snapshot)
       foldsim_snapshot.py stim --sim-json <foldsim_sim.json> --cycles <T> [--set NAME=VALUE[:FROM[:TO]]]... [--rle] -o <hex>
           a stimulus of every input 0 but those set (a kernel's run whose inputs the host knows: its reset, its start);
           --rle: a line `<hex>*<n>` a run of n equal cycles
       foldsim_snapshot.py replay --gen <dir> --work <dir> --stim <hex> --words <stream> --at <F> --window <K>
                                  [--next <stream>] <sources...>
           a snapshot taken elsewhere -- a kernel's readout on its profile stream (a .bin or a word a line; the sweep
           at F frames, foldsim_profile.py snapshot) -- against the design run on the stimulus: its state at F
           (STATE-MATCH), the replay of F..F+K from it (REPLAY-MATCH, end: STATE-MATCH) and, with --next (the stream
           with the simulator's readout at F+K), the replay's state against the simulator's own (SIM-STATE-MATCH);
           --vcd <file>: the replay's waveform; --times <file>: its steps' wall times (the stimulus may be --rle)
       foldsim_snapshot.py restore --map <map.json> --layout <snapshot_restore.json> --sim-list <file> <state file>
                           -o <words>
           a state (the design's names: a snapshot, or a design's own state) as the words of the simulator's
           restore engine (foldsim --snapshot-restore), in its layout's order: the inverse of the readout and
           convert. The host writes them into a held simulator (restore_start, restore_valid/ready/bits,
           restore_done) and runs one target cycle with restore_prime at 1, its outputs discarded (the
           simulator then computes what it keeps between frames from the restored state); its next cycle is
           the state's. What the state does not give is refused by name.
           check --restore: that round trip at each F (RESTORE-MATCH: the outputs of F..T-1 are the unbroken
           run's; end: its state after T cycles is the unbroken run's and the design's own)
       foldsim_snapshot.py ports --sim-json <foldsim_sim.json> --trace <trace.csv> --records IN,OUT --from <A> --to <B>
                           --stim <hex> --expect <trace>
           a run's own stimulus from the simulator's trace records of the target's ports (a kernel built with a tap
           file's [[trace]] on the top: record IN with a field a top input, record OUT a field a top output,
           decoded by foldsim_trace.py decode): the inputs of cycles A..B-1 as the harness's stimulus (run-length;
           with A > 0 its cycles before A one run of zeros, which a replay from a snapshot at A does not read),
           and the outputs of those cycles as the harness's +trace has them (--expect). Every cycle of A..B-1
           must have both records, once each, else refused by name. --fill NAME=N: the cycles before A too, as a
           shell gave them before the trace was set: the inputs of cycle A, NAME (the target's reset) 1 in the
           first N (FoldSim's control endpoint: RESET_CYCLES from the kernel's reset); checked by STATE-MATCH only
           replay --expect <trace>: the replay's outputs (and the reference's) against these (OUTPUTS-MATCH);
           replay --state-unknown: the design's state at cycle 0 of the stimulus is not known (a kernel's reset is
           not the target's power-up: a register the design does not reset keeps what the kernel's earlier run left
           in it; and a trace opened late leaves the cycles before it to a fill). The design is run again on the
           same stimulus from other states at cycle 0 (--witnesses N, default 2: every register and memory at
           random, a seed each). An element whose value at F (or at F + K) differs between the design from its
           reset and a witness depends on the state at cycle 0, which the stimulus does not give: the reference has
           no value of its own for it. It is refused by name (NOT-DEFINED, with both values), every other element
           compared exactly. The witness is the proof (the same inputs every cycle, another value); an element no
           witness moves is compared, so a miss can fail a check but never pass a wrong one
           replay --window-only: no reference run from the reset (the stimulus may hold cycles A.. only): the
           replay's outputs against --expect, its end state against --next (SIM-STATE-MATCH)
       foldsim_snapshot.py args ref|sim --sim-json <foldsim_sim.json> [--clock clk]
           the harness's +top/+ins/+outs/+clock arguments

State files: `R <name> <hex>` a register, `M <name> <index> <hex>` a memory word.
"""
import argparse
import json
import os
import re
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))


def spec_of(sim_json):
    """The spec groups of a build (<out>/snapshot_spec.json, written with the snapshot switches), or None."""
    p = os.path.join(os.path.dirname(os.path.abspath(sim_json)), 'snapshot_spec.json')
    return json.load(open(p)) if os.path.exists(p) else None


def spec_arg(spec):
    """+spec for the simulator's harness: <D>;<select>=<valid>:<member>:...;..."""
    return '+spec=' + ';'.join([str(spec['depth'])] + [g['select'] + '=' + ':'.join(g['members'])
                                                       for g in spec['groups']])


def channels(sim_json, design=False):
    """The simulator's token channels (name, width); with `design`, each width the design's port's: a spec group's
    member's token holds 2^D of its values."""
    j = json.load(open(sim_json))
    width = {p['name']: p['width'] for p in j['ports']}
    spec = spec_of(sim_json) if design else None
    if spec:
        for g in spec['groups']:
            for m in g['members']:
                width[m + '_bits'] >>= spec['depth']
    ins, outs = [], []
    for p in j['ports']:
        n = p['name']
        # (The readout's, the restore's and the profile stream's own handshakes are no channel of the target;
        # restore_prime, --snapshot-restore's hold input, is the harness's own channel: +prime.)
        if n.endswith('_valid') and n not in ('snap_valid', 'prof_valid', 'restore_valid', 'restore_prime_valid') \
                and n[:-6] + '_ready' in width and n[:-6] + '_bits' in width:
            (ins if p['dir'] == 'in' else outs).append((n[:-6], width[n[:-6] + '_bits']))
    return j, ins, outs


def harness_args(kind, sim_json, clock):
    j, ins, outs = channels(sim_json, design=kind != 'sim')
    spec = lambda ps: ','.join(f'{n}:{w}' for n, w in ps)
    a = [f'+top={"foldsim_sim" if kind == "sim" else j["top"]}', f'+ins={spec(ins)}', f'+outs={spec(outs)}']
    if kind == 'sim' and any(p['name'] == 'restore_prime_valid' for p in j['ports']):
        a.append('+prime=restore_prime')
    if kind == 'sim' and spec_of(sim_json):
        a.append(spec_arg(spec_of(sim_json)))
    return a + (['+sim=1'] if kind == 'sim' else [f'+clock={clock}'])


def build(kind, sim_json, out, clock, sources, verilator, defines=()):
    j, ins, outs = channels(sim_json, design=kind != 'sim')
    if kind == 'sim':
        top = 'foldsim_sim'
        ports = [(p['name'], max(p['width'], 1)) for p in j['ports'] if p['name'] != 'profile_finish']
        layout = os.path.join(os.path.dirname(sim_json), 'snapshot_port.json')
        # (A readout on the profile stream has no snap_valid / snap_ready / snap_bits of its own.)
        if os.path.exists(layout) and 'stream' not in json.load(open(layout)):
            ports += [p for p in (('snap_start', 1), ('snap_ready', 1), ('snap_valid', 1), ('snap_bits', 64),
                                  ('snap_done', 1)) if p not in ports]
        if os.path.exists(os.path.join(os.path.dirname(sim_json), 'snapshot_restore.json')):
            ports += [p for p in (('restore_start', 1), ('restore_valid', 1), ('restore_bits', 64),
                                  ('restore_ready', 1), ('restore_done', 1)) if p not in ports]
    else:
        top = j['top']
        ports = ins + outs + [(clock, 1)]
    x = ''.join(f'X({n},{w})' for n, w in ports)
    src = os.path.join(HERE, 'foldsim_replay.cpp')
    cmd = [verilator, '--cc', '--exe', '--build', '-j', '4', '--vpi', '--public-flat-rw', '--trace', '-Wno-fatal',
           '-Wno-lint', '--x-initial', 'unique', '--top-module', top, '-Mdir', out, *(f'-D{d}' for d in defines),
           '-CFLAGS', f'-DVTOP=V{top} -DVTOP_H=\\"V{top}.h\\" \'-DREPLAY_PORTS(X)={x}\'', *sources, src, '-o', 'replay']
    env = {k: v for k, v in os.environ.items() if k != 'VERILATOR_ROOT'}
    r = subprocess.run(cmd, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    open(out + '.log', 'w').write(r.stdout)
    if r.returncode:
        sys.exit(f'foldsim_snapshot: Verilator failed ({out}.log): '
                 + ' '.join(l for l in r.stdout.splitlines() if 'rror' in l)[:400])


def sanitized(name):
    """A name as firtool writes the module of a memory of it (the SSA name's characters)."""
    return re.sub(r'[^A-Za-z0-9_$]', lambda m: '_' if m.group() == '.' else '%02X' % ord(m.group()), name)


def normal(name):
    """A hierarchical name with its separators and indices alike: g[0].u.r, g_0.u/r and g_0_u_r agree."""
    return re.sub(r'[^A-Za-z0-9$]+', '_', name).strip('_')


def read_list(path):
    """name -> ('R', bits) or ('M', bits, left, right) of a harness's +list."""
    out = {}
    for line in open(path):
        f = line.split()
        out[f[1]] = ('R', int(f[2])) if f[0] == 'R' else ('M', int(f[2]), int(f[3]), int(f[4]))
    return out


# A store of the fold that this version reads from a held simulator, and why not the others. (Read: a register
# of its own or a ring; `memory`, a row an instance; `shared`, one register every instance has, as no instance
# writes it; `state-in-ram` and `paged`, a register's runs of bits in the words of rows or pages, by the fold's
# layout (`pieces`); `virtual`, a memory's words in device memory, a row an address and instance; `pp-rows`,
# a register's runs in the PP columns pp_col<c> at {instance, row}. A folded pipeline's store in device memory
# (fold-store-hbm, fold-store-stream) is read from its rows {instance, slot} with the writes not sent yet.)
REFUSED_FORMS = {
    'pp-streamed': 'rows of state streamed from device memory through a landing window (state-in-ram-pp under '
                   'a state scratch): not mapped',
}
# A folded pipeline this version does not replay, and why.
REFUSED_PIPELINES = (
    ('last_layer_stored', 'its last layer is in its store (a black box\'s)'),
    ('boxes', 'a black box in it'),
    ('ahead', 'its store is read ahead of its slot'),
    ('runtime', 'a latency set at run time'),
)


def runs_of(bits):
    """Sorted bit numbers as runs (lsb, count)."""
    out = []
    for b in sorted(bits):
        if out and out[-1][0] + out[-1][1] == b:
            out[-1][1] += 1
        else:
            out.append([b, 1])
    return out


def make_map(gen, sim_list, ref_list, classify=None, inputs=()):
    """The fold's snapshot_map.json (foldsim --snapshot) joined with the simulator's and the design's
    names as Verilator has them. `inputs`: the simulator's run-time inputs as the run held them
    (INPUT=HEX; the others at their reset default): with run-time counts (FoldScout), the instances the
    counts leave out are not in the design built at them, and not in the snapshot."""
    fold = json.load(open(os.path.join(gen, 'snapshot_map.json')))
    info = json.load(open(os.path.join(gen, 'foldsim_sim.json')))
    kept_bits = os.path.join(gen, 'snapshot_bits.json')
    kept_bits = json.load(open(kept_bits)) if os.path.exists(kept_bits) else {}
    # (--snapshot-restore: foldsim-restore-prime's report of each memory's registered read, by module: `reread`
    # where its address is logic of registers' next values -- the model's own registers.)
    reads = os.path.join(gen, 'restore_prime.json')
    reads = json.load(open(reads)) if os.path.exists(reads) else {}
    sim = read_list(sim_list)
    ref = read_list(ref_list) if ref_list else None
    ref_by = {}
    for n in ref or ():
        ref_by.setdefault(normal(n), []).append(n)
    entries, refused, unnamed, queues, unknown, sync = [], [], [], [], [], []
    held = {k: int(v, 16) for k, v in (x.split('=', 1) for x in inputs)}
    # Observers (--profile: foldsim_obs_<kind>__<label>) are read like any state where the design has them (its
    # own counters); those the profile build adds (a tick, events, structural events) are not the design's:
    # profiling state, not target state, left out by name.
    excluded = []
    # (--lift-counters' report: each observer it made of a design's register, with that register's name.)
    lifted = {}
    import_parts = {}
    if os.path.exists(os.path.join(gen, 'snapshot_parts.json')):
        import_parts = json.load(open(os.path.join(gen, 'snapshot_parts.json')))
    if os.path.exists(os.path.join(gen, 'profile_events.json')):
        for x in json.load(open(os.path.join(gen, 'profile_events.json'))):
            if x.get('source') in ('lifted', 'lifted-aux') and x.get('rtl'):
                lifted[(x.get('module'), x['name'])] = x
    # Run-time sizes (FoldScout, foldsim-generalize-sizes: <gen>/sizes_<model>.json): a model built at the
    # largest value; at the run's value (its port's, or the design's as elaborated) an element has the low
    # bits of the model's word (`moved`: its bits and depth by value) -- the masks -- and its first entries.
    # An element whose bits the generalization lays out otherwise (`layouts`) is refused by name.
    sized = {}
    for fn in sorted(os.listdir(gen)):
        if not (fn.startswith('sizes_') and fn.endswith('.json')):
            continue
        sz = json.load(open(os.path.join(gen, fn)))
        value = held.get(sz['port'], max(sz['values']) if sz.get('values') else None)
        mine = sized.setdefault(sz['model'], {})
        if value not in sz.get('values', []):
            mine[None] = f'{sz["param"]} = {value} at the run is none of the values the simulator was built for'
            continue
        for x in sz.get('moved', []):
            kind = 'register' if 'register' in x else 'memory'
            mine[(kind, x[kind])] = (x['bits'][str(value)], x.get('depth', {}).get(str(value)))
        for x in sz.get('layouts', []):
            for kind in ('register', 'memory'):
                if kind in x:
                    mine[(kind, x[kind])] = f'its bits at {sz["param"]} = {value} are laid out otherwise than the ' \
                                            'low bits of the model\'s (a layout of the generalization)'
    observer = re.compile(r'(^|[./])foldsim_obs_[a-z0-9]+__[A-Za-z0-9_]+$')
    # Each run-time count at the run's inputs (an input of its own, or the count a key's port lists for
    # the key it holds; at reset the built maximum).
    counts = []
    for rc in fold.get('counts', []):
        if rc['input'] not in held:
            counts.append(rc['max'])
        elif rc['table'] is None:
            counts.append(held[rc['input']])
        else:
            listed = dict(rc['table'])
            counts.append(listed.get(held[rc['input']]))
            if counts[-1] is None:
                refused.append((rc['model'], rc['input'], 'count', f'the key {held[rc["input"]]} is not listed'))
        if counts[-1] is not None and not rc['min'] <= counts[-1] <= rc['max']:
            refused.append((rc['model'], rc['input'], 'count', f'{counts[-1]} is not a count from {rc["min"]} to {rc["max"]}'))
    if fold.get('runtime_enable'):
        refused.append(('', 'runtime-enable', 'input', 'a run-time enable (the instances its selected key keeps) is '
                        'not in the map'))
    active = lambda c, t: not c.get('counted') or all(
        counts[k] is not None and counts[k] > r for k, r in c['counted'][t])
    observers = []

    def ref_name(path, name):
        if ref is None:
            return None
        got = ref_by.get(normal('.'.join(path + [name])), [])
        if not got and 'foldsim_obs_' in name.rsplit('/', 1)[-1]:
            # (A profile's own register -- an observer the tools made, its target-cycle count -- is no state
            # of the target, which never reads one: left out of the snapshot. An observer the design itself
            # names is its register like any other.)
            observers.append('/'.join(path + [name]))
            return None
        if len(got) != 1:
            unnamed.append(('/'.join(path + [name]), 'no such name in the design' if not got else
                            'several: ' + ', '.join(got)))
            return None
        return got[0]

    def ref_bits(name, lsb, count):
        """Bits [lsb, lsb + count) of a register of the design, as Verilator has it: runs (name, index or
        -1, lsb, count, shift) -- an unpacked array kept as one register has element 0 in the low bits."""
        shape = ref[name]
        if shape[0] == 'R':
            return [(name, -1, lsb, count, 0)]
        eb, left, right = shape[1], shape[2], shape[3]
        out, at = [], lsb
        while at < lsb + count:
            k = at // eb
            n = min(lsb + count, (k + 1) * eb) - at
            out.append((name, right - k if left < right else right + k, at % eb, n, at - lsb))
            at += n
        return out

    # (Under SLR groups a copy is an instance of its group's module.)
    scopes = {}
    for n in sim:
        parts = n.split('.')
        for i, part in enumerate(parts[:-1]):
            scopes.setdefault(part, '.'.join(parts[:i + 1]))
    if kept_bits.get('#refused'):
        refused.append(('*', 'the bits of the registers', 'register', kept_bits['#refused']))
    models = {c['model'] for c in fold['classes']}
    for module, regs in kept_bits.get('#gone', {}).items():
        # (Removed before the models were cut: by its name in the design.)
        if module not in models:
            for name, g in sorted(regs.items()):
                if g.get('unknown'):
                    refused.append(('*', name, 'register', 'removed by the compiler before the models were cut, its '
                                    'bits not known: ' + g['unknown']))
                elif ref is not None:
                    lsb = g.get('design', {}).get('lsb', 0)
                    entries.append({'model': '*', 'instance': '', 'name': name, 'kind': 'K', 'bits': 0,
                                    'consts': [(lsb + b, v) for b, v in g['consts']],
                                    'ref': ref_name([], g.get('design', {}).get('name', name))})
    for c in fold['classes']:
        cls, n, rows = c['class'], c['threads'], c['entries']
        stores = {(x['kind'], x['name']): x for x in c['stores']}
        # The virtual memories of the class (device memory): its rows by port, as the simulator's dump has them
        # (__vm<k>: row r of instance i at i << row_width | r).
        vm_port = {v['memory']: (k, v) for k, v in enumerate(info.get('vmem') or []) if v['class'] == cls}
        why = None
        if any(slot >= fold['frame'] for slot in c['state_slots']):
            why = 'a state pass in the next frame (--modulo): its instance is a target cycle behind in a held simulator'
        scope = scopes.get(c['instance'])
        # A ring of registers: held between frames, its k-th register is the instance of the k-th state pass.
        turn = {t: k for k, t in enumerate(sorted(range(n), key=lambda t: c['state_slots'][t]))}

        def words(name, bits, depth=None):
            """A memory of the simulator, whole or in parts of its word (the low bits first; _p<i>: parts of a
            wide word; _c<i>: the 64-bit columns of a byte-masked one): its parts and its rows."""
            whole = f'{scope}.{name}.Memory'
            rows_of = lambda m: abs(m[2] - m[3]) + 1
            if sim.get(whole, ('',))[:2] == ('M', bits) and depth in (None, rows_of(sim[whole])):
                return [[whole, bits]], rows_of(sim[whole])
            for sep in ('_p', '_c'):
                parts, got, d = [], 0, depth
                while got < bits:
                    pn = f'{scope}.{name[:-4]}{sep}{len(parts)}_ext.Memory'
                    part = sim.get(pn)
                    if not part or part[0] != 'M' or d not in (None, rows_of(part)):
                        break
                    d = rows_of(part)
                    parts.append([pn, part[1]])
                    got += part[1]
                if got == bits and parts:
                    return parts, d
            return None

        def memory(name, bits, depth, occ=0):
            """A memory of the simulator of `depth` rows: banks of its rows (_b<k>, in address order; one bank:
            the memory itself), each whole or in parts of its word.
            (occ: the k-th of several stores of one name, as firtool numbers them.)"""
            if occ:
                got = words(f'{sanitized(name)}_ext_{occ - 1}', bits, depth)
                return [[got[0], depth]] if got and got[0][0][1] == bits else None
            got = words(f'{sanitized(name)}_ext', bits, depth)
            if got:
                return [[got[0], depth]]
            banks, total = [], 0
            while total < depth:
                got = words(f'{sanitized(name)}_b{len(banks)}_ext', bits)
                if not got:
                    return None
                banks.append([got[0], got[1]])
                total += got[1]
            # (Every bank but the last is full: its rows are the addresses after the bank before.)
            return banks if banks and total - banks[-1][1] < depth else None

        def device(store, key):
            """Row `key` of a virtual memory of the class: (its dump name, the port's row bits), or None."""
            got = vm_port.get(store)
            if got is None or f'__vm{got[0]}' not in sim:
                return None
            return f'__vm{got[0]}', got[1]

        def pieces(x, t):
            """A register in rows (state-in-ram) or pages: each run of its bits in a word of a store, at the
            instance's row (pages: its row {instance, page}; off chip, the virtual memory's {instance, page})."""
            out = []
            for p in x['pieces']:
                row = t * x['pages'] + p['page'] if 'page' in p else t
                if x.get('offchip'):
                    dev = device(p['store'], row)
                    if dev is None:
                        return None
                    src = {'vm': dev[0], 'key': row << dev[1]['row_width']}
                    if 'pending' in p:
                        # (A state pass's pages written in the next frame: until then its instance's value is
                        # in the write-back register, where its enable, if any, is set.)
                        held = [f'{scope}.{sanitized(r)}' for r in
                                (p['pending'], p['pending_inst'], x['writeback'])
                                + ((x['writeback_enable'],) if x.get('writeback_enable') else ())]
                        if any(sim.get(r, ('',))[0] != 'R' for r in held):
                            return None
                        src.update(pending=held[0], pending_inst=held[1], writeback=held[2],
                                   wen=held[3] if len(held) > 3 else None, inst=t)
                else:
                    banks = memory(p['store'], p['width'], p['rows'])
                    if banks is None:
                        return None
                    src = {'memory': banks, 'row': row}
                out.append(dict(src, lsb=p['lsb'], bits=p['bits'], at=p['at']))
            return {'pieces': out}

        def locate(kind, name, form, bits, t, depth=None, occ=0, store=None):
            # (`sim`: the register's own name in the simulator where the design's is a port of its copy.)
            reg = f'{scope}.{sanitized((store or {}).get("sim", name))}'
            if kind == 'register' and form == 'register' and sim.get(reg + (f'_{occ - 1}' if occ else '')) == ('R', bits):
                return {'register': reg + (f'_{occ - 1}' if occ else '')}
            if kind == 'register' and form == 'shared' and not occ and sim.get(reg) == ('R', bits):
                # (No instance writes it: the one register is every instance's.)
                return {'register': reg}
            if store and 'pieces' in store and not occ:
                return pieces(store, t)
            if kind == 'memory' and form == 'virtual' and not occ:
                dev = device(store['store'], 0)
                if dev is None or store['ring'] or store['fold']:
                    return None
                lanes = store['lanes'] if store['lane_bits'] else 0
                return {'vm': dev[0], 'inst': t, 'aw': dev[1]['row_width'], 'at': store['at'],
                        'lane_bits': store['lane_bits'], 'lanes': lanes,
                        'pad': store['data_width'] // lanes if lanes else 0}
            if occ and not (kind == 'register' and form == 'memory' and memory(name, bits, rows, occ)):
                return None
            if occ:
                return {'memory': memory(name, bits, rows, occ), 'row': t}
            if kind == 'register' and form == 'ring' \
                    and sim.get(f'{reg}_ring{turn[t]}') == ('R', bits):
                return {'register': f'{reg}_ring{turn[t]}'}
            if kind == 'register' and form == 'memory' and memory(name, bits, rows):
                return {'memory': memory(name, bits, rows), 'row': t}
            if kind == 'memory' and memory(name, bits, depth * rows):
                # (the instance is the address's low digits)
                return {'memory': memory(name, bits, depth * rows), 'row': t, 'stride': rows}
            return None

        # Folded pipelines: of a register's bits the simulator keeps the last layer's (else the bits in none).
        pipes = c.get('pipelines', [])
        folded, kept = {}, {}
        for p in pipes:
            for r in p['registers']:
                for l in r['layers']:
                    folded.setdefault(r['name'], set()).update(range(l['lsb'], l['lsb'] + l['bits']))
            if not p['last_layer_stored']:
                for wr in p['word']:
                    kept.setdefault(wr['register'], set()).update(range(wr['lsb'], wr['lsb'] + wr['bits']))
        names = [(st['kind'], st['name']) for st in c['state']]
        seen = {}
        design_bit = {}  # a narrowed register's bits in the design, by its bit in the model
        design_name = {}  # the design's name of a register (a part of a vector: the vector's)
        for st in c['state']:
            kind, name = st['kind'], st['name']
            store = stores.get((kind, name))
            occ = seen.get((kind, name), 0)
            seen[(kind, name)] = occ + 1
            if kind == 'register' and name in folded and not kept.get(name) \
                    and not set(range(st['bits'])) - folded[name]:
                # Layers the simulator does not keep by instance: unknown until the pipeline has run through.
                unknown.append((cls, name))
                continue
            known = kept_bits.get(c.get('copy_of', c['model']), {}).get(name) if kind == 'register' else None
            if kind != 'other' and names.count((kind, name)) > 1:
                refused.append((cls, name, kind, 'several of one name in the model: which bits each holds is not '
                                'known'))
                continue
            narrowed, consts = None, []
            if known:
                # The bits of the design's register the model keeps, in the model's bits' order, and the constants
                # of those the compiler removed as constants (snapshot_bits.json: the passes followed register by
                # register); a part of a vector (the import's <signal>__part<lsb>) is that vector's bits from lsb.
                if known.get('unknown'):
                    refused.append((cls, name, kind, 'which bits of the design it holds is not known: '
                                    + known['unknown']))
                    continue
                if len(known['kept']) != st['bits']:
                    refused.append((cls, name, kind, f'{st["bits"]} bits in the model, {len(known["kept"])} '
                                    'followed to it'))
                    continue
                lsb = known.get('design', {}).get('lsb', 0)
                design_name[name] = known.get('design', {}).get('name', name)
                mine = [lsb + b for b in known['kept']]
                if mine != sorted(mine):
                    refused.append((cls, name, kind, 'its bits are not in the order the design has them'))
                    continue
                if 'design' in known or mine != list(range(known['bits'])):
                    narrowed = runs_of(mine)
                    design_bit[name] = mine
                consts = [(lsb + b, v) for b, v in known['consts']]
            if kind == 'other':
                refused.append((cls, name, kind, 'a register the fold does not thread'))
                continue
            bits, runs = st['bits'], narrowed
            if kind == 'register' and name in folded:
                other = set(range(bits)) - folded[name]
                if kept.get(name) and other:
                    refused.append((cls, name, kind, 'partly the last layer of a folded pipeline, partly in none'))
                    continue
                if narrowed is not None and name not in design_bit:
                    refused.append((cls, name, kind, 'split by the compiler and in a folded pipeline'))
                    continue
                here = sorted(kept.get(name) or other)
                runs = runs_of([design_bit[name][b] for b in here] if name in design_bit else here)
                bits = len(here)
            if store is None and kind == 'memory' and st['depth'] and all(
                    ('register', f'{name}_row{a}') in stores for a in range(st['depth'])):
                # A memory moved into rows or pages a word a register (<name>_row<a>, the fold's
                # memoriesAsRows): each word where its register is.
                store = {'form': 'rows', 'rows': [stores[('register', f'{name}_row{a}')] for a in range(st['depth'])]}
            if why or store is None or store['form'] in REFUSED_FORMS or scope is None:
                refused.append((cls, name, kind, why or (
                    'not a store of its own in the simulator (a row of state in RAM)' if store is None
                    else REFUSED_FORMS.get(store['form'], 'its copy is not in the simulator'))))
                continue
            for t, path in enumerate(c['instances']):
                path = path[:-1] if c['logic'] else path
                if not active(c, t):
                    continue
                e = {'model': cls, 'instance': '/'.join(path), 'name': name, 'kind': 'R' if kind == 'register' else 'M',
                     'bits': bits}
                if store['form'] == 'rows':
                    words_at = [locate('register', x['name'], x['form'], x['bits'], t, store=x) for x in store['rows']]
                    e['sim'] = None if None in words_at or occ else {'rows': words_at}
                else:
                    e['sim'] = locate(kind, name, store['form'], bits, t, st.get('depth'), occ, store)
                if e['sim'] is None and store['form'] == 'shared' and kind == 'register' and not occ \
                        and f'{scope}.{sanitized(name)}' not in sim:
                    # (No instance writes it: it holds what it starts with, a constant of the simulator, no register
                    # -- its preset, or 0 that the simulator's optimization makes of one without -- the value the
                    # fold's map says. Every instance's bits that constant: the design's must be it.)
                    if 'value' not in store:
                        refused.append((cls, name, kind, 'a register no instance writes: its value in the simulator '
                                        'is not in the map'))
                        break
                    v = int(store['value'], 16)
                    e['kind'] = 'K'
                    e['consts'] = [(b, v >> i & 1) for i, b in
                                   enumerate(b for lo, n in (runs or [[0, bits]]) for b in range(lo, lo + n))]
                    e['ref'] = ref_name(path, design_name.get(name, name))
                    entries.append(e)
                    continue
                if e['sim'] is None:
                    if bits == 0:
                        continue
                    refused.append((cls, name, kind, f'its store is not in the simulator as the fold named it ({sanitized(name)}, {bits} bits)'))
                    break
                size = sized.get(c['model'], {})
                size = size.get(None) or size.get((kind, name))
                if isinstance(size, str):
                    refused.append((cls, name, kind, size))
                    break
                if size:
                    e['bits'] = e['mask'] = size[0]
                if kind == 'memory':
                    e['depth'] = size[1] if size and size[1] else st['depth']
                    if st.get('read_latency'):
                        rs = stores.get(('read-register', name))
                        if rs is None and store['form'] == 'virtual':
                            # (A virtual memory's: its read buffer holds the row's answer, a row an instance.)
                            buf = f'{scope}.{sanitized(store["read_buffer"])}'
                            src = memory(store['read_buffer'], store['data_width'], store['buffer_rows']) \
                                if store['buffer_rows'] else buf if sim.get(buf) == ('R', store['data_width']) else None
                            loc = None if src is None or e['sim'] is None else dict(
                                {k: v for k, v in e['sim'].items() if k not in ('vm', 'inst', 'aw')},
                                buffer={'memory': src, 'row': t} if store['buffer_rows'] else {'register': src})
                            if loc is not None:
                                loc['bits'] = st['bits']
                            sync.append((cls, st, e, loc))
                        elif rs is None and ('register', name + '_rdata') in stores:
                            # (In rows or pages: the read data's register there, <name>_rdata.)
                            rs = stores[('register', name + '_rdata')]
                        elif rs is None and ('register', name + '_raddr') in stores:
                            # (... or the address's, <name>_raddr: the data is the word there.)
                            rs = dict(stores[('register', name + '_raddr')], address=True)
                        if store['form'] != 'virtual':
                            loc = rs and locate('register', name + ('_raddr' if rs.get('address') else '_rdata'),
                                                rs['form'], rs['bits'], t, store=rs)
                            if loc is not None and rs.get('address'):
                                loc = dict(loc, address=True)
                            sync.append((cls, st, e, loc))
                if runs is not None:
                    e['runs'] = runs
                if consts:
                    e['consts'] = consts
                was = lifted.get((c['model'], name)) or lifted.get((c['model'].removesuffix('_model'), name))
                if was and kind == 'register' and runs is not None:
                    refused.append((cls, name, kind, 'a lifted counter whose bits the passes narrowed (which of the '
                                    'design\'s are left is not mapped)'))
                    continue
                if was and kind == 'register':
                    # A register of the design that --lift-counters made an observer (a counter, the state
                    # only counters read, a read-out register): read under its design name, at its bits there.
                    # (A part of a vector the import cut (<signal>__part<lsb>, snapshot_parts.json): that part's
                    # bits of the vector.)
                    part = import_parts.get(was.get('module'), {}).get(was['rtl'])
                    e['ref'] = ref_name(path, part['signal'] if part else was['rtl'])
                    if part:
                        e['runs'] = [[part['lsb'] + was.get('rtl_lsb', 0), bits]]
                    elif 'rtl_lsb' in was:
                        e['runs'] = [[was['rtl_lsb'], bits]]
                    entries.append(e)
                    continue
                if ref is not None and observer.search(name) and len(ref_by.get(normal('.'.join(path + [name])), [])) != 1:
                    excluded.append(('/'.join(path + [name]), 'an observer the profile build adds (not in the '
                                     'design): profiling state, not the target\'s'))
                    continue
                elem = re.fullmatch(r'(.+)\[(\d+)\]', name) if kind == 'register' and ref is not None else None
                base = elem and ref_by.get(normal('.'.join(path + [elem.group(1)])), [])
                if elem and not ref_by.get(normal('.'.join(path + [name]))) and len(base) == 1 \
                        and ref[base[0]][0] == 'M' and ref[base[0]][1] == e['bits'] and runs is None:
                    # An element of an unpacked array the front end made a register of its own (x[k]): the
                    # design's array's element k. Past its last element at a run-time size, it is not in the
                    # design built at that size.
                    lo, hi = sorted(ref[base[0]][2:4])
                    k = int(elem.group(2))
                    if not lo <= k <= hi:
                        if sized.get(c['model']):
                            excluded.append(('/'.join(path + [name]), f'an element past {base[0]}[{lo}:{hi}], '
                                             'the design\'s array at the run-time size: not in the design'))
                        else:
                            unnamed.append(('/'.join(path + [name]), f'past {base[0]}[{lo}:{hi}]'))
                        continue
                    # (As the harness indexes an unpacked array, as ref_bits: element k of x[left:right].)
                    left, right = ref[base[0]][2:4]
                    e['ref'], e['element'] = base[0], right - (k - left) if left < right else k
                    entries.append(e)
                    continue
                if elem and not ref_by.get(normal('.'.join(path + [name]))) and len(base) == 1 \
                        and ref[base[0]][0] == 'R':
                    unnamed.append(('/'.join(path + [name]), f'an element of {base[0]}, a packed array the front end '
                                    'split: where its bits are in the design\'s word is not known'))
                    continue
                e['ref'] = ref_name(path, design_name.get(name, name))
                if e['ref'] and kind == 'register' and runs is None:
                    shape = ref[e['ref']]
                    have = shape[1] if shape[0] == 'R' else shape[1] * (abs(shape[2] - shape[3]) + 1)
                    if have != e['bits']:
                        refused.append((cls, name, kind, f'{have} bits in the design, {e["bits"]} in the model (the '
                                        'compiler removed bits: which are left is not known)'))
                        break
                entries.append(e)
        # Registers the compiler removed whole as constants (snapshot_bits.json "#gone"): no store, their bits
        # loaded as those constants.
        for name, g in sorted(kept_bits.get('#gone', {}).get(c.get('copy_of', c['model']), {}).items()):
            if g.get('unknown'):
                refused.append((cls, name, 'register', 'removed by the compiler, its bits not known: ' + g['unknown']))
                continue
            lsb = g.get('design', {}).get('lsb', 0)
            for t, path in enumerate(c['instances']):
                path = path[:-1] if c['logic'] else path
                entries.append({'model': cls, 'instance': '/'.join(path), 'name': name, 'kind': 'K', 'bits': 0,
                                'consts': [(lsb + b, v) for b, v in g['consts']],
                                'ref': ref_name(path, g.get('design', {}).get('name', name))})
        # Each pipeline's results on their way: its store's words from its slot on, for its last layer.
        for p in pipes:
            label = f'fold{p["fold"]}'
            bad = why or next((w for k, w in REFUSED_PIPELINES if p[k]), None)
            regs = {r['name']: r for r in p['registers']}
            base = p['enable']
            mode = 'always' if p['always'] else 'terms' if base is not None else 'probe' if p['probe'] else None
            if mode is None:
                bad = bad or 'its enable is neither bits of registers nor told by a bit of its first layer'
            gates = {}
            for wr in p['word']:
                en = regs.get(wr['register'], {}).get('enable')
                if p['gated'] and (en is None or base is None):
                    bad = bad or f'the gate of {wr["register"]} is not bits of registers'
                elif p['gated']:
                    gates[wr['register']] = [x for x in en if x not in base]
            lost = {r[1] for r in refused if r[0] == cls}
            used = {wr['register'] for wr in p['word']} | {x['register'] for x in base or []} \
                | {x['register'] for g in gates.values() for x in g}
            if used & lost:
                bad = bad or 'a register of it is refused: ' + sorted(used & lost)[0]
            slot_store = stores.get(('register', p['slot']))
            prefix = p['store'].removesuffix('_store')
            stream = p['hbm'] and (('register', prefix + '_hbm_wslot') not in stores
                                   or ('register', prefix + '_hbm_wvalid') not in stores)
            if bad or scope is None or slot_store is None:
                refused.append((cls, label, 'pipeline', bad or 'its slot is not in the simulator'))
                continue
            for t, path in enumerate(c['instances']):
                path = path[:-1] if c['logic'] else path
                if not active(c, t):
                    continue
                slot = locate('register', p['slot'], slot_store['form'], slot_store['bits'], t, store=slot_store)
                if stream:
                    # Streamed (fold-store-stream): row {instance, slot} of its port; the writes not sent yet
                    # are the landing ring's entries (<store>_lmeta: {[read valid, read row, instance,]
                    # write valid, write row}, its data <store>_landing): an entry per instance, pending where
                    # its <store>_lvalid bit is set; or L entries in turn from <store>_lcnt (the oldest), all
                    # pending once <store>_lprimed is set, those below the count before.
                    dev = device(p['store'], 0)
                    meta = sim.get(f'{scope}.{sanitized(p["store"])}_lmeta_ext.Memory')
                    ring = None
                    if dev is not None and meta is not None:
                        L = abs(meta[2] - meta[3]) + 1
                        lv, lc, lp = (f'{scope}.{sanitized(p["store"])}_{x}' for x in ('lvalid', 'lcnt', 'lprimed'))
                        rw = dev[1]['row_width']
                        ring = {'meta': memory(p['store'] + '_lmeta', meta[1], L),
                                'landing': memory(p['store'] + '_landing', p['word_bits'], L),
                                'n': L, 'rw': rw, 'iw': meta[1] - 2 - 2 * rw,
                                'lvalid': lv if sim.get(lv, ('',))[0] == 'R' else None,
                                'lcnt': lc if sim.get(lc, ('',))[0] == 'R' else None,
                                'lprimed': lp if sim.get(lp, ('',))[0] == 'R' else None}
                        if None in (ring['meta'], ring['landing']) or (ring['lvalid'] is None) == (ring['lcnt'] is None) \
                                or (ring['lcnt'] is not None and (ring['lprimed'] is None or ring['iw'] < 1)):
                            ring = None
                    store = None if ring is None else {'vm': dev[0], 'aw': dev[1]['row_width'], 'inst': t,
                                                        'ring': ring}
                elif p['hbm']:
                    # In device memory (fold-store-hbm): row {instance, slot} of its port. The last edge's
                    # results (<prefix>_hbm_wvalid) are written at the instance's next state pass to row
                    # <prefix>_hbm_wslot: until then the word there is the landing buffer's entry.
                    dev = device(p['store'], 0)
                    ws, wv = (stores[('register', prefix + x)] for x in ('_hbm_wslot', '_hbm_wvalid'))
                    pend = [locate('register', prefix + x, y['form'], y['bits'], t, store=y)
                            for x, y in (('_hbm_wslot', ws), ('_hbm_wvalid', wv))]
                    land = memory(p['store'] + '_landing', p['word_bits'], rows)
                    store = None if dev is None or None in pend or land is None else {
                        'vm': dev[0], 'aw': dev[1]['row_width'], 'inst': t, 'wslot': pend[0], 'wvalid': pend[1],
                        'landing': {'memory': land, 'row': t}}
                else:
                    store = memory(p['store'], p['word_bits'], p['depth'] * rows if n > 1 else p['depth'])
                if slot is None or store is None:
                    refused.append((cls, label, 'pipeline', 'its store or slot is not in the simulator as the fold named it'))
                    break
                if ref is None:
                    continue
                name_of = {r: ref_name(path, design_name.get(r, r)) for r in
                           {wr['register'] for wr in p['word']} | {x['register'] for x in base or []}
                           | {x['register'] for g in gates.values() for x in g}
                           | ({p['probe']['register']} if mode == 'probe' else set())}
                if None in name_of.values():
                    continue
                def design(reg, lsb, count):
                    """Bits [lsb, lsb + count) of a model's register in the design (shift: from lsb)."""
                    if reg not in design_bit:
                        return ref_bits(name_of[reg], lsb, count)
                    return [(nm, idx, l, n, sh + k) for k in range(count)
                            for nm, idx, l, n, sh in ref_bits(name_of[reg], design_bit[reg][lsb + k], 1)]
                term = lambda x: list(design(x['register'], x['bit'], 1)[0][:3])
                queues.append({
                    'id': f'{cls}.{label}.{t}', 'depth': p['depth'], 'mode': mode, 'slot': slot, 'store': store,
                    'row': t, 'stride': rows if n > 1 else 1,
                    'terms': [term(x) for x in base or []] if mode == 'terms' else [],
                    'probe': term(p['probe']) if mode == 'probe' else None,
                    'word': [{'at': wr['at'], 'gates': [term(x) for x in gates.get(wr['register'], [])],
                              'to': design(wr['register'], wr['lsb'], wr['bits'])} for wr in p['word']]})
    # A memory read through a register: the register is the memory's in the model (the simulator keeps the data
    # it shows, by instance). In the design it is a register beside the memory that the model has not by name:
    # of the word's bits (it holds the data), or of the address's (the data is the memory's word there).
    # Which names are such state is the design's to say (`classify`: the variables that hold a value and are
    # none of the model's, each with its names). A memory takes the one beside it (in its scope); state of
    # those bits further up that no memory took could be its register all the same: refused by name.
    mapped = {e['ref'] for e in entries if e.get('ref')}
    left = []
    # (An input port of an instance is no state of it -- its driver outside is the design's -- and one a constant
    # drives keeps a value written to it, so the design's harness would take it for a register: left out.)
    inputs = {normal('.'.join(path + [n])) for c in fold['classes'] for path in c['instances']
              for n in c.get('inputs', [])}
    if sync and ref is not None and classify:
        left = [names for names in classify([n for n in ref if ref[n][0] == 'R' and n not in mapped
                                             and normal(n) not in inputs],
                                            [n for n in mapped if ref[n][0] == 'R'])
                if all('.' in n for n in names)]
    taken = set()
    pending = []
    model_reads = []

    def module_of(cls):
        c = next(x for x in fold['classes'] if x['class'] == cls)
        base = re.sub(r'_copy\d+$', '', c['model'])
        return base[:-6] if c['logic'] and base.endswith('_model') else base
    for cls, st, e, loc in sync:
        why = None
        if st['read_latency'] != 1 or st.get('read_ports', 1) != 1:
            why = 'read through more than one register, or at more than one port'
        elif loc is None:
            why = 'its read data is not in the simulator as the fold named it'
        if why:
            refused.append((cls, st['name'], 'memory', why))
            continue
        if not e.get('ref'):
            continue
        if reads.get(module_of(cls), {}).get(st['name']) == 'reread':
            # Its read address is logic of registers' next values (the read port's own structure, the
            # prime pass's report, which names them): it is read through those registers of the model, so
            # the design's (its address register) is one the map has by name -- none of the state left
            # over, whatever its width -- if every one of them is in the map. Its word is the restored
            # state's, read again in the hold cycle.
            through = reads.get('#through', {}).get(module_of(cls), {}).get(st['name'])
            have = {x['name'] for x in entries if x['model'] == cls and x.get('ref') and x['kind'] in ('R', 'K')}
            lost = sorted(set(through or ()) - have)
            if through is None or lost:
                unnamed.append((e['instance'] + '/' + st['name'], 'read through registers of the model the '
                                'design has not by name: ' + (', '.join(lost[:4]) if lost else 'not reported')))
            else:
                model_reads.append({'model': cls, 'module': module_of(cls), 'memory': st['name']})
            continue
        at = e['ref'].rsplit('.', 1)[0]
        # (At a run-time size, the rows and bits at the configuration: the entry's.)
        dbits = e['bits']
        abits = max(1, (e['depth'] - 1).bit_length())
        fits = lambda names, dbits=dbits, abits=abits: ref[names[0]][1] in (dbits, abits)
        cands = [k for k, names in enumerate(left) if fits(names) and any(n.rsplit('.', 1)[0] == at for n in names)]
        if len(cands) > 1:
            unnamed.append((e['instance'] + '/' + st['name'], 'its read register: several beside it: '
                            + ', '.join(left[k][0].rsplit('.', 1)[1] for k in cands)))
        elif cands and dbits == abits:
            unnamed.append((e['instance'] + '/' + st['name'], f'its read register {left[cands[0]][0]}: the data\'s '
                            f'bits and the address\'s alike ({dbits}): whether it holds the data or the address is '
                            'not known'))
        elif cands and loc.get('address') and ref[left[cands[0]][0]][1] != abits:
            refused.append((cls, st['name'], 'memory', 'the simulator keeps its read address, the design its read data'))
        elif cands:
            taken.add(cands[0])
            entries.append({'model': cls, 'instance': e['instance'], 'name': st['name'], 'kind': 'RD',
                            'bits': dbits, 'sim': loc, 'ref': left[cands[0]][0], 'memory': e['ref'],
                            'shape': 'held-address' if loc.get('address') else
                            'data' if ref[left[cands[0]][0]][1] == dbits else 'address',
                            **({'mask': e['mask']} if 'mask' in e else {})})
        else:
            pending.append((cls, e, st, at, fits))
    for cls, e, st, at, fits in pending:
        # (None beside it: its read is from a register the model has, if no state above could be it.)
        above = [names[0] for k, names in enumerate(left) if k not in taken and fits(names)
                 and any(at.startswith(n.rsplit('.', 1)[0] + '.') for n in names)]
        if above:
            unnamed.append((e['instance'] + '/' + st['name'], 'its read register may be ' + ', '.join(above[:4])))
        else:
            # (A restore needs its word read again from the restored state: foldsim-restore-prime's report.)
            model_reads.append({'model': cls, 'module': module_of(cls), 'memory': st['name']})
    others = [names for k, names in enumerate(left) if k not in taken]
    return {'top': info['top'], 'frame': fold['frame'], 'entries': entries, 'pipelines': queues,
            'layers': max([p['layers'] for c in fold['classes'] for p in c.get('pipelines', [])], default=0),
            'unknown': [dict(zip(('model', 'name'), u)) for u in unknown],
            'other_state': others,
            'model_reads': [dict(t) for t in dict.fromkeys(tuple(sorted(r.items())) for r in model_reads)],
            'refused': [dict(zip(('model', 'name', 'kind', 'why'), r)) for r in dict.fromkeys(refused)],
            'excluded': [dict(zip(('name', 'why'), x)) for x in dict.fromkeys(excluded)],
            'unnamed': [dict(zip(('name', 'why'), u)) for u in dict.fromkeys(unnamed)],
            'observers': list(dict.fromkeys(observers)),
            'ref': {n: list(v) for n, v in ref.items()} if ref is not None else None}


def read_dump(path):
    regs, mems = {}, {}
    for line in open(path):
        f = line.split()
        if f[0] == 'R':
            regs[f[1]] = f[2]
        elif f[0] == 'M':
            mems[(f[1], int(f[2]))] = f[3]
    return regs, mems


def convert(map_json, dump, out):
    """(dump None: only the constants of the bits the compiler removed, as B lines.)
    A held simulator's dump as the design's state: lines R <name> <hex>, M <name> <index> <hex>,
    B <name> <index or -1> <lsb> <bits> <hex> (a run of bits; the rest is not in the snapshot), X <register>
    <memory> <hex> (the register addresses a word of the memory that holds <hex>), and each
    folded pipeline's results on their way (Q, F: see foldsim_replay.cpp)."""
    mp = json.load(open(map_json))
    regs, mems = read_dump(dump) if dump else ({}, {})
    ref = mp.get('ref') or {}
    lines, skipped, last = [], 0, []

    def sim_value(s, row):
        if 'register' in s:
            return int(regs[s['register']], 16)
        if 'buffer' in s:
            # A virtual memory's read buffer: the instance's answered row, the memory's bits of it.
            w = sim_value(s['buffer'], s['buffer'].get('row')) >> s['at']
            if s['lane_bits']:
                lb = s['lane_bits']
                w = sum(((w >> (j * s['pad'])) & ((1 << lb) - 1)) << (j * lb) for j in range(s['lanes']))
            return w & ((1 << s['bits']) - 1)
        if 'pieces' in s:
            # Runs of the register's bits in words of rows or pages (a device memory's row never written: 0).
            v = 0
            for p in s['pieces']:
                if 'pending' in p and int(regs[p['pending']], 16) and int(regs[p['pending_inst']], 16) == p['inst'] \
                        and (p['wen'] is None or int(regs[p['wen']], 16)):
                    v |= ((int(regs[p['writeback']], 16) >> p['lsb']) & ((1 << p['bits']) - 1)) << p['lsb']
                    continue
                w = int(mems.get((p['vm'], p['key']), '0'), 16) if 'vm' in p else sim_value(p, p['row'])
                v |= ((w >> p['at']) & ((1 << p['bits']) - 1)) << p['lsb']
            return v
        v, at = 0, 0
        for parts, depth in s['memory']:
            if row < depth:
                for mem, bits in parts:
                    v |= int(mems[(mem, row)], 16) << at
                    at += bits
                return v
            row -= depth
        sys.exit(f'foldsim_snapshot: row {row} past the banks of {s["memory"][0][0][0]}')

    def pieces(name, lsb, count):
        shape = ref[name]
        if shape[0] == 'R':
            return [(name, -1, lsb, count, 0)]
        eb, left, right = shape[1], shape[2], shape[3]
        o, at = [], lsb
        while at < lsb + count:
            k = at // eb
            n = min(lsb + count, (k + 1) * eb) - at
            o.append((name, right - k if left < right else right + k, at % eb, n, at - lsb))
            at += n
        return o

    def word_at(s, a, bits):
        """Word a of a memory: in its rows' registers, in device memory (a row an address of the instance,
        mask lanes unpadded), or in a store of the simulator (a row an entry and instance)."""
        if 'rows' in s:
            return sim_value(s['rows'][a], s['rows'][a].get('row'))
        if 'vm' in s:
            w = int(mems.get((s['vm'], (s['inst'] << s['aw']) | a), '0'), 16) >> s['at']
            if s['lane_bits']:
                lb = s['lane_bits']
                w = sum(((w >> (j * s['pad'])) & ((1 << lb) - 1)) << (j * lb) for j in range(s['lanes']))
            return w & ((1 << bits) - 1)
        return sim_value(s, a * s['stride'] + s['row'])

    for e in mp['entries']:
        if not e.get('ref'):
            skipped += 1
            continue
        name = e['ref']
        if e['kind'] == 'K':
            for bit, value in e['consts']:
                for nm, idx, l, n, sh in pieces(name, bit, 1):
                    lines.append(f'B {nm} {idx} {l} 1 {value}')
            continue
        if not dump:
            for bit, value in e.get('consts', []) if e['kind'] == 'R' and 'runs' in e else []:
                for nm, idx, l, n, sh in pieces(name, bit, 1):
                    lines.append(f'B {nm} {idx} {l} 1 {value}')
            continue
        s = e['sim']
        shape = ref[name]
        digits = (e['bits'] + 3) // 4
        # (A run-time size's element: the design's word at the run's value is the low `mask` bits.)
        cut = (lambda v: v & ((1 << e['mask']) - 1)) if 'mask' in e else (lambda v: v)
        if 'element' in e:
            lines.append(f'B {name} {e["element"]} 0 {e["bits"]} {cut(sim_value(s, s.get("row"))):x}')
        elif e['kind'] == 'RD':
            v = cut(sim_value(s, s.get('row')))
            if e['shape'] == 'data':
                lines.append(f'R {name} {v:0{digits}x}')
            elif e['shape'] == 'held-address':
                lines.append(f'R {name} {v:x}')
            else:
                last.append(f'X {name} {e["memory"]} {v:0{digits}x}')
        elif e['kind'] == 'R':
            v = cut(sim_value(s, s.get('row')))
            if 'runs' in e:
                at = 0
                for lsb, count in e['runs']:
                    for nm, idx, l, n, sh in pieces(name, lsb, count):
                        lines.append(f'B {nm} {idx} {l} {n} {(v >> (at + sh)) & ((1 << n) - 1):x}')
                    at += count
                for bit, value in e.get('consts', []):
                    for nm, idx, l, n, sh in pieces(name, bit, 1):
                        lines.append(f'B {nm} {idx} {l} 1 {value}')
            elif shape[0] == 'R':
                lines.append(f'R {name} {v:0{digits}x}')
            else:
                # An unpacked array kept as one register: element 0 the low bits.
                eb, left, right = shape[1], shape[2], shape[3]
                n = abs(left - right) + 1
                for k in range(n):
                    idx = right - k if left < right else right + k
                    lines.append(f'M {name} {idx} {(v >> (k * eb)) & ((1 << eb) - 1):0{(eb + 3) // 4}x}')
        elif shape[0] == 'R':
            # A packed array the model has as a memory: entry a is its a-th element from the low bits.
            if shape[1] != e['depth'] * e['bits']:
                sys.exit(f'foldsim_snapshot: {name}: a memory of {e["depth"]} x {e["bits"]} bits in the model, '
                         f'a register of {shape[1]} bits in the design')
            for a in range(e['depth']):
                v = cut(word_at(s, a, e['bits']))
                lines.append(f'B {name} -1 {a * e["bits"]} {e["bits"]} {v:x}')
        else:
            left, right = shape[2], shape[3]
            for a in range(e['depth']):
                v = cut(word_at(s, a, e['bits']))
                # (the front end's entry a is the design's index counted from the right bound)
                idx = right - a if left < right else right + a
                lines.append(f'M {name} {idx} {v:0{digits}x}')
    spec = lambda t: f'{t[0]} {t[1]} {t[2]}'
    regs_value = lambda loc: f'{sim_value(loc, loc.get("row")):x}'
    for q in mp.get('pipelines', []) if dump else []:
        at = sim_value(q['slot'], q['slot'].get('row'))
        lines.append(f'Q {q["id"]} {q["depth"]} ' + (
            'always' if q['mode'] == 'always' else 'probe ' + spec(q['probe']) if q['mode'] == 'probe'
            else ' '.join([f'terms {len(q["terms"])}'] + [spec(t) for t in q['terms']])))
        for j in range(q['depth']):
            r = (at + j) % q['depth']
            st = q['store']
            if isinstance(st, dict) and 'ring' in st:
                word = int(mems.get((st['vm'], st['inst'] << st['aw'] | r), '0'), 16)
                g = st['ring']
                if g['lvalid'] is not None:
                    order = [st['inst']] if int(regs[g['lvalid']], 16) >> st['inst'] & 1 else []
                else:
                    cnt, primed = int(regs[g['lcnt']], 16), int(regs[g['lprimed']], 16)
                    order = [(cnt + k) % g['n'] for k in range(g['n']) if primed or (cnt + k) % g['n'] < cnt]
                for k in order:
                    m = sim_value({'memory': g['meta']}, k)
                    row, valid = m & ((1 << g['rw']) - 1), m >> g['rw'] & 1
                    who = st['inst'] if g['lvalid'] is not None else m >> (g['rw'] + 1) & ((1 << g['iw']) - 1)
                    if valid and who == st['inst'] and row == r:
                        word = sim_value({'memory': g['landing']}, k)
            elif isinstance(st, dict) and 'vm' in st:
                if int(regs_value(st['wvalid']), 16) and int(regs_value(st['wslot']), 16) == r:
                    word = sim_value(st['landing'], st['landing']['row'])
                else:
                    word = int(mems.get((st['vm'], st['inst'] << st['aw'] | r), '0'), 16)
            else:
                word = sim_value({'memory': st}, r * q['stride'] + q['row'])
            for w in q['word']:
                gates = ' '.join([str(len(w['gates']))] + [spec(t) for t in w['gates']])
                for nm, idx, l, n, sh in w['to']:
                    lines.append(f'F {q["id"]} {j} {gates} {nm} {idx} {l} {n} '
                                 f'{(word >> (w["at"] + sh)) & ((1 << n) - 1):x}')
    lines += last
    with open(out, 'w') as f:
        f.write('\n'.join(lines) + '\n')
    return len(lines), skipped


def device_layout(sim_json):
    """The simulator's virtual memories as the kernel keeps them in device memory (foldsim.py, VMEM_INTERFACE.md):
    per port k, row r of instance i at base + ((r * instances + i) << log2(row_bytes)) from the region's base
    (VMEM_BASE), its data_width bits little-endian. (refused: why not) for a layout this does not read."""
    info = json.load(open(sim_json))
    vms = info.get('vmem') or []
    if info.get('vports') or info.get('vengines'):
        return None, 'virtual memories behind static ports or engines (--vmem-controller vport, vmem engines): ' \
                     'their rows\' place in device memory is not mapped'
    for v in vms:
        if 'pool_base' in v:
            return None, f'{v["memory"]}: a member of a pooled controller: its rows\' place in device memory is not mapped'
    return vms, None


def device_image_from_dump(sim_json, dump):
    """The device memory region as the kernel would hold it (bytes from VMEM_BASE), from a harness's dump of its
    device-memory model (`M __vm<k> <instance << row bits | row> <hex>`)."""
    vms, why = device_layout(sim_json)
    if vms is None:
        sys.exit(f'foldsim_snapshot: {why}')
    size = max([v['base'] + v['bytes'] for v in vms], default=0)
    image = bytearray(size)
    for line in open(dump):
        f = line.split()
        if len(f) != 4 or f[0] != 'M' or not f[1].startswith('__vm'):
            continue
        v = vms[int(f[1][4:])]
        key, aw = int(f[2]), v['row_width']
        at = v['base'] + (((key & ((1 << aw) - 1)) * v['instances'] + (key >> aw)) * v['row_bytes'])
        image[at:at + v['row_bytes']] = int(f[3], 16).to_bytes(v['row_bytes'], 'little')
    return bytes(image)


def with_device(sim_json, port_dump, door_dump, image=None):
    """A readout's dump (the on-chip stores) with device memory's rows added, as the host reads them: from the
    region's bytes (`image`), or here from the harness's model of it (its dump) laid out as the kernel would."""
    if not (json.load(open(sim_json)).get('vmem')):
        return
    if image is None:
        image = device_image_from_dump(sim_json, door_dump)
    with open(port_dump, 'a') as f:
        f.write('\n'.join(device_lines(sim_json, image)) + '\n')


def device_lines(sim_json, image):
    """Device memory's rows as the snapshot's tools read them (`M __vm<k> <instance << row bits | row> <hex>`),
    from the region's bytes (from VMEM_BASE) as the host read them."""
    vms, why = device_layout(sim_json)
    if vms is None:
        sys.exit(f'foldsim_snapshot: {why}')
    out = []
    for k, v in enumerate(vms):
        aw, mask = v['row_width'], (1 << v['data_width']) - 1
        for i in range(v['instances']):
            for r in range(1 << aw):
                at = v['base'] + ((r * v['instances'] + i) * v['row_bytes'])
                if at + v['row_bytes'] > len(image):
                    sys.exit(f'foldsim_snapshot: device memory image of {len(image)} bytes: {v["memory"]} needs '
                             f'{at + v["row_bytes"]}')
                word = int.from_bytes(image[at:at + v['row_bytes']], 'little') & mask
                out.append(f'M __vm{k} {i << aw | r} {word:x}')
    return out


def readout(layout_json, words_file, sim_list, out):
    """The words of the simulator's readout engine (foldsim-snapshot-port) as a dump of its stores by name."""
    layout = json.load(open(layout_json))
    words = [int(l, 16) for l in open(words_file).read().split()]
    if len(words) != layout['words']:
        sys.exit(f'foldsim_snapshot: the readout has {len(words)} words, its layout {layout["words"]}')
    sim = read_list(sim_list)
    at, lines = 0, []
    for e in layout['elements']:
        n = max(1, (e['bits'] + 63) // 64)
        digits = (e['bits'] + 3) // 4
        mask = (1 << e['bits']) - 1
        for a in range(max(e['depth'], 1)):
            v = sum(words[at + k] << (64 * k) for k in range(n)) & mask
            at += n
            if e['kind'] == 'M':
                name = f'{e["instance"]}.{sanitized(e["name"])}_ext.Memory'
                left, right = sim[name][2], sim[name][3]
                lines.append(f'M {name} {min(left, right) + a} {v:0{digits}x}')
            else:
                lines.append(f'R {e["instance"]}.{sanitized(e["name"])} {v:0{digits}x}')
    with open(out, 'w') as f:
        f.write('\n'.join(lines) + '\n')
    return len(lines)


def read_state(path):
    """A state file's values: whole registers and memory words, runs of bits, read registers' words (X) and
    folded pipelines' results on the way (F), by the design's names."""
    st = {'R': {}, 'M': {}, 'B': {}, 'X': {}, 'F': {}}
    for line in open(path):
        f = line.split()
        if not f:
            continue
        if f[0] == 'R':
            st['R'][f[1]] = int(f[2], 16)
        elif f[0] == 'M':
            st['M'][(f[1], int(f[2]))] = int(f[3], 16)
        elif f[0] == 'B':
            v, m = st['B'].get((f[1], int(f[2])), (0, 0))
            lsb, n = int(f[3]), int(f[4])
            st['B'][(f[1], int(f[2]))] = (v & ~(((1 << n) - 1) << lsb) | (int(f[5], 16) << lsb),
                                          m | (((1 << n) - 1) << lsb))
        elif f[0] == 'X':
            st['X'][(f[1], f[2])] = int(f[3], 16)
        elif f[0] == 'F':
            k = 4 + 3 * int(f[3])
            st['F'][(f[1], int(f[2]), f[k], int(f[k + 1]), int(f[k + 2]), int(f[k + 3]))] = int(f[k + 4], 16)
    return st


def state_to_sim(mp, st):
    """The inverse of convert: a state (the design's names) as the values of the simulator's stores
    (registers by name, memory words by name and row). A value the state has not is refused by name."""
    ref = mp.get('ref') or {}
    regs, mems, missing = {}, {}, []

    def design(name, idx, lsb, n):
        whole = st['R'].get(name) if idx == -1 else st['M'].get((name, idx))
        if whole is not None:
            return (whole >> lsb) & ((1 << n) - 1)
        v, m = st['B'].get((name, idx), (0, 0))
        want = ((1 << n) - 1) << lsb
        if m & want != want:
            missing.append(name + ('' if idx == -1 else f'[{idx}]') + f'[{lsb}+:{n}]')
            return 0
        return (v >> lsb) & ((1 << n) - 1)

    def put(s, row, v):
        if 'register' in s:
            regs[s['register']] = v
            return
        for parts, depth in s['memory']:
            if row < depth:
                at = 0
                for mem, bits in parts:
                    mems[(mem, row)] = (v >> at) & ((1 << bits) - 1)
                    at += bits
                return
            row -= depth
        sys.exit(f'foldsim_snapshot: row {row} past the banks of {s["memory"][0][0][0]}')

    def pieces(name, lsb, count):
        shape = ref[name]
        if shape[0] == 'R':
            return [(name, -1, lsb, count, 0)]
        eb, left, right = shape[1], shape[2], shape[3]
        o, at = [], lsb
        while at < lsb + count:
            k = at // eb
            n = min(lsb + count, (k + 1) * eb) - at
            o.append((name, right - k if left < right else right + k, at % eb, n, at - lsb))
            at += n
        return o

    def constant(name, bit, value):
        # (A bit the compiler holds as a constant: no store has it, and the state must have that value there.)
        for nm, idx, l, n, sh in pieces(name, bit, 1):
            whole = st['R'].get(nm) if idx == -1 else st['M'].get((nm, idx))
            v, m = (whole, -1) if whole is not None else st['B'].get((nm, idx), (0, 0))
            if m >> l & 1 and (v >> l & 1) != int(value):
                missing.append(nm + ('' if idx == -1 else f'[{idx}]') + f'[{l}] at {v >> l & 1} (the compiler holds '
                               f'it at {value}: a constant of the simulator, not a store)')

    for e in mp['entries']:
        name = e.get('ref')
        if not name:
            missing.append(f'{e["model"]} {e["instance"]}/{e["name"]} (no name in the design)')
            continue
        for bit, value in e.get('consts', []) if e['kind'] in ('K', 'R') else []:
            constant(name, bit, value)
        if e['kind'] == 'K':
            continue
        s = e['sim']
        shape = ref[name]
        if e['kind'] == 'RD':
            if e['shape'] == 'data':
                v = design(name, -1, 0, e['bits'])
            elif (name, e['memory']) in st['X']:
                v = st['X'][(name, e['memory'])]
            else:
                # (From a design's dump: the word its address register selects.)
                at = st['R'].get(name)
                v = st['M'].get((e['memory'], at)) if at is not None else None
                if v is None:
                    missing.append(f'{e["memory"]}[{name}]')
                    continue
            put(s, s.get('row'), v)
        elif e['kind'] == 'R':
            if 'runs' in e:
                v, at = 0, 0
                for lsb, count in e['runs']:
                    for nm, idx, l, n, sh in pieces(name, lsb, count):
                        v |= design(nm, idx, l, n) << (at + sh)
                    at += count
            elif shape[0] == 'R':
                v = design(name, -1, 0, e['bits'])
            else:
                eb, left, right = shape[1], shape[2], shape[3]
                v = 0
                for k in range(abs(left - right) + 1):
                    v |= design(name, right - k if left < right else right + k, 0, eb) << (k * eb)
            put(s, s.get('row'), v)
        elif shape[0] == 'R':
            for a in range(e['depth']):
                put(s, a * s['stride'] + s['row'], design(name, -1, a * e['bits'], e['bits']))
        else:
            left, right = shape[2], shape[3]
            for a in range(e['depth']):
                put(s, a * s['stride'] + s['row'], design(name, right - a if left < right else right + a, 0, e['bits']))
    for q in mp.get('pipelines', []):
        # (Its slot at 0: the j-th result on the way in row j.)
        put(q['slot'], q['slot'].get('row'), 0)
        for j in range(q['depth']):
            word = 0
            for w in q['word']:
                for nm, idx, l, n, sh in w['to']:
                    v = st['F'].get((q['id'], j, nm, idx, l, n))
                    if v is None:
                        missing.append(f'{q["id"]}: its result {j} on the way ({nm}[{l}+:{n}])')
                        v = 0
                    word |= v << (w['at'] + sh)
            put({'memory': q['store']}, j * q['stride'] + q['row'], word)
    return regs, mems, missing


def layout_words(layout, sim, value, rebased=()):
    """The words of a restore (or readout) layout from the stores' values: value(kind, name, index) -> int or
    None (not given: 0, and not cared for). Returns (words, cared); the words of the stores `rebased` (by
    name) are not cared for either."""
    words, cared = [], []
    for e in layout['elements']:
        n = max(1, (e['bits'] + 63) // 64)
        if e['kind'] == 'frames':
            v = value('F', e['name'], None)
            words.append((v or 0) & ((1 << 64) - 1))
            cared.append(False)
            continue
        for a in range(max(e['depth'], 1)):
            if e['kind'] == 'M':
                name = f'{e["instance"]}.{sanitized(e["name"])}_ext.Memory'
                v = value('M', name, min(sim[name][2], sim[name][3]) + a)
            else:
                name = f'{e["instance"]}.{sanitized(e["name"])}'
                v = value('R', name, None)
            for k in range(n):
                words.append(((v or 0) >> (64 * k)) & ((1 << 64) - 1))
                cared.append(v is not None and name not in rebased)
    return words, cared


def restore(map_json, layout_json, sim_list, state, out, frames=None):
    """A state (the design's names) as the restore engine's words, in its layout's order (the inverse of
    readout and convert). Every store the layout writes that the state does not give is refused by name;
    a memory's rows no instance has are written 0. A simulator built with --hold-at counts the frames
    started since its reset (hold_at_frames): its word is `frames` - 1 (the state's target cycles F before
    the hold cycle, whose frame makes it F)."""
    mp, layout, sim = json.load(open(map_json)), json.load(open(layout_json)), read_list(sim_list)
    if any(e['kind'] == 'frames' for e in layout['elements']):
        if frames is None or frames < 1:
            print('foldsim_snapshot: restore: refused: the simulator counts its frames (--hold-at): give the '
                  "state's target cycles (--frames F, F at least 1: a state after 0 cycles is the reset's)")
            return None
    if mp['refused'] or mp['unnamed']:
        for r in mp['refused']:
            print(f'foldsim_snapshot: restore: refused: {r["model"]}: {r["kind"]} {r["name"]}: {r["why"]}')
        for u in mp['unnamed']:
            print(f'foldsim_snapshot: restore: refused: {u["name"]}: {u["why"]}')
        return None
    # A memory read through a register the design has not (its word is the restored state's at the model's
    # own read register): the hold cycle reads it again (foldsim-restore-prime's report), else refused.
    report = os.path.join(os.path.dirname(os.path.abspath(layout_json)), 'restore_prime.json')
    reads = json.load(open(report)) if os.path.exists(report) else {}
    bad = [r for r in mp.get('model_reads', []) if reads.get(r['module'], {}).get(r['memory']) != 'reread']
    for r in bad:
        print(f'foldsim_snapshot: restore: refused: {r["model"]}: memory {r["memory"]}: read through a register '
              'the design has not, which the hold cycle does not read again (not a register retimed into it)')
    if bad:
        return None
    regs, mems, missing = state_to_sim(mp, read_state(state))
    used = set(regs) | {m for m, _ in mems}
    reread = {r['memory'] + '_rdata' for r in mp.get('model_reads', [])}
    for e in layout['elements']:
        if e['kind'] == 'frames':
            continue
        if e['name'] in reread or re.sub(r'_[pcb]\d+$', '', e['name']) in reread:
            continue  # (read again in the hold cycle: written 0, not cared for)
        name = f'{e["instance"]}.{sanitized(e["name"])}' + ('_ext.Memory' if e['kind'] == 'M' else '')
        if name not in used:
            missing.append(f'store {e["instance"]}.{e["name"]} (no element of the state is in it)')
    if missing:
        for m in missing[:20]:
            print(f'foldsim_snapshot: restore: not in the state: {m}')
        return None
    # A folded pipeline's slot and store: written with its slot at 0 (the j-th result on the way in row j),
    # the same results as the readout's at its own slot, in other rows: not compared word by word.
    rebased = set()
    for q in mp.get('pipelines', []):
        for s in (q['slot'], {'memory': q['store']}):
            if 'register' in s:
                rebased.add(s['register'])
            for parts, _ in s.get('memory', []):
                rebased.update(m for m, _ in parts)
    words, cared = layout_words(layout, sim, lambda k, n, i: frames - 1 if k == 'F' else regs.get(n) if k == 'R'
                                else mems.get((n, i)), rebased)
    with open(out, 'w') as f:
        f.write(''.join(f'{w:016x}\n' for w in words))
    return words, cared


def project(state, dump, out):
    """The elements a snapshot holds (its R, M and B lines), with the values a dump has for them."""
    regs, mems = read_dump(dump)
    with open(out, 'w') as fo:
        for line in open(state):
            f = line.split()
            if f[0] == 'R':
                fo.write(f'R {f[1]} {regs[f[1]]}\n')
            elif f[0] == 'M':
                fo.write(f'M {f[1]} {f[2]} {mems[(f[1], int(f[2]))]}\n')
            elif f[0] == 'B':
                v = int(regs[f[1]] if f[2] == '-1' else mems[(f[1], int(f[2]))], 16)
                fo.write(f'B {f[1]} {f[2]} {f[3]} {f[4]} {(v >> int(f[3])) & ((1 << int(f[4])) - 1):x}\n')
            elif f[0] == 'X':
                fo.write(f'X {f[1]} {f[2]} {mems.get((f[2], int(regs[f[1]], 16)), "0")}\n')


def elements(state, reference):
    """Each element of a state file with the value a dump of the design has for it: (kind, name, the state's value,
    the dump's or None), kind 0 a register, 1 a memory word, 2 a run of bits."""
    regs, mems = read_dump(reference)
    for line in open(state):
        f = line.split()
        if f[0] == 'R':
            yield 0, f[1], f[-1], regs.get(f[1])
        elif f[0] == 'M':
            yield 1, f'{f[1]}[{f[2]}]', f[-1], mems.get((f[1], int(f[2])))
        elif f[0] == 'B':
            want = regs.get(f[1]) if f[2] == '-1' else mems.get((f[1], int(f[2])))
            if want is not None:
                want = f'{(int(want, 16) >> int(f[3])) & ((1 << int(f[4])) - 1):x}'
            yield 2, f[1] + ('' if f[2] == '-1' else f'[{f[2]}]') + f'[{f[3]}+:{f[4]}]', f[-1], want
        elif f[0] == 'X':
            at = regs.get(f[1])
            yield 0, f'{f[2]}[{f[1]}]', f[-1], (mems.get((f[2], int(at, 16))) if at is not None else None)


def same(x, y):
    return x is not None and y is not None and int(x, 16) == int(y, 16)


def not_defined(state, reference, other):
    """The elements of a state whose value differs between two dumps of the design at the same cycle: (name, the
    one's, the other's). Only where both dumps have the element: one the reference lacks is not refused here but
    left to compare, which fails it."""
    return [(n, w, o) for (_, n, _, w), (_, _, _, o) in zip(elements(state, reference), elements(state, other))
            if w is not None and o is not None and not same(w, o)]


def compare(state, reference, undefined=()):
    """A snapshot against a dump of the design (every register and memory, whole). `undefined`: names of elements
    whose value the design's run does not define (not_defined: refused by name, not compared)."""
    undefined = set(undefined)
    bad, count, refused = [], [0, 0, 0], 0
    for kind, name, v, want in elements(state, reference):
        count[kind] += 1
        if name in undefined:
            refused += 1
        elif not same(v, want):
            bad.append((name, v, want))
    for n, v, r in bad[:10]:
        print(f'DIFFERS {n}: snapshot {v}, design {r}')
    print(f'{"STATE-MISMATCH" if bad else "STATE-MATCH"} {count[0]} registers, {count[1]} memory words'
          + (f', {count[2]} runs of bits' if count[2] else '') + (f', {len(bad)} differ' if bad else '')
          + (f'; {refused} not defined by the record, refused by name (NOT-DEFINED)' if refused else ''))
    return 1 if bad else 0


def prepare(a):
    """The harnesses of the design (ref) and of the simulator (sim) built, and the map of the one's state to the
    other's: (ref command, sim command, map, run, at) -- None for the map when something is refused."""
    gen, w = a.gen, a.work
    os.makedirs(w, exist_ok=True)
    at = lambda f: os.path.join(w, f)
    sim_json = os.path.join(gen, 'foldsim_sim.json')
    build('ref', sim_json, at('ref'), a.clock, [x for l in a.lists for x in ('-f', l)] + a.files, a.verilator, a.define)
    build('sim', sim_json, at('sim'), a.clock, [os.path.join(gen, 'foldsim_sim.sv')], a.verilator)
    ref, sim = [at('ref/replay')] + harness_args('ref', sim_json, a.clock), \
               [at('sim/replay')] + harness_args('sim', sim_json, a.clock)
    run = lambda cmd: subprocess.run(cmd, check=True, stdout=subprocess.PIPE, text=True).stdout
    run(ref + ['+list=' + at('ref.list')])
    run(sim + ['+list=' + at('sim.list')])
    def classify(names, model):
        with open(at('classify.txt'), 'w') as f:
            f.write(''.join(f'C {n}\n' for n in names) + ''.join(f'K {n}\n' for n in model))
        run(ref + ['+classify=' + at('classify.txt'), '+classified=' + at('classified.txt')])
        return [l.split() for l in open(at('classified.txt')).read().split('\n') if l.strip()]

    mp = make_map(gen, at('sim.list'), at('ref.list'), classify, a.set)
    json.dump(mp, open(at('map.json'), 'w'), indent=1)
    for r in mp['refused']:
        print(f'foldsim_snapshot: {r["model"]}: {r["kind"]} {r["name"]}: {r["why"]}')
    for u in mp['unnamed']:
        print(f'foldsim_snapshot: {u["name"]}: {u["why"]}')
    if mp['excluded']:
        print(f'EXCLUDED {len(mp["excluded"])}: ' + '; '.join(f'{x["name"]}: {x["why"]}' for x in mp['excluded'][:3]))
    if mp['observers']:
        print(f'foldsim_snapshot: {len(mp["observers"])} registers of the profile (observers the tools made: no state '
              'of the target) not in the snapshot')
    if mp['refused'] or mp['unnamed']:
        print(f'REFUSED {len(mp["refused"])} stores, {len(mp["unnamed"])} names')
        if not a.partial:
            return ref, sim, None, run, at
        print('PARTIAL: what is refused is not in the snapshot (the replay may differ where it is read)')
    return ref, sim, mp, run, at


def stim(sim_json, cycles, sets, out, rle=False):
    """A stimulus of every input 0 but the `name=value:from:to` given (cycles from..to-1, `to` empty: to the end),
    a line a cycle, as the harness reads it (the inputs concatenated in its order); with `rle`, a line `<hex>*<n>`
    for each run of n equal cycles (the harness reads both)."""
    _, ins, _ = channels(sim_json)
    width = dict(ins)
    spans = []
    for item in sets:
        name, _, rest = item.partition('=')
        value, lo, hi = (rest.split(':') + ['', ''])[:3]
        if name not in width:
            sys.exit(f'foldsim_snapshot: stim: no input {name} (inputs: {", ".join(width)})')
        spans.append((name, int(value, 0), min(int(lo or 0), cycles), min(int(hi), cycles) if hi else cycles))
    edges = sorted({0, cycles} | {x for _, _, lo, hi in spans for x in (lo, hi)})
    total = sum(width.values())
    runs = []
    for b, e in zip(edges, edges[1:]):
        row = dict.fromkeys(width, 0)
        for name, value, lo, hi in spans:
            if lo <= b < hi:
                row[name] = value
        v = 0
        for n, wd in ins:
            v = (v << wd) | (row[n] & ((1 << wd) - 1))
        line = f'{v:0{(total + 3) // 4}x}'
        if runs and runs[-1][0] == line:
            runs[-1][1] += e - b
        else:
            runs.append([line, e - b])
    with open(out, 'w') as f:
        for line, n in runs:
            f.write(f'{line}*{n}\n' if rle else f'{line}\n' * n)


def ports(sim_json, trace_csv, records, first, last, stim_out, expect_out, fill=None):
    """`ports`: the stimulus and the expected outputs of cycles first..last-1 from a trace.csv of the target's
    port records. `fill` = (NAME, N): cycles 0..first-1 too, each the inputs of cycle `first` with input NAME 1 in
    the first N cycles and 0 after (what a shell gave before the trace was set: FoldSim's control endpoint holds
    the target's reset for RESET_CYCLES from the kernel's reset, then offers idle tokens); NAME must be 0 at
    `first`. Returns None, or why not."""
    _, ins, outs = channels(sim_json, design=True)
    rec_in, rec_out = records
    seen = {rec_in: {}, rec_out: {}}
    for line in open(trace_csv):
        f = line.rstrip('\n').split(',', 6)
        if len(f) < 7 or not f[0].isdigit() or f[5] not in seen:
            continue
        t = int(f[0])
        if not first <= t < last:
            continue
        if t in seen[f[5]]:
            return f'cycle {t}: record {f[5]} twice'
        seen[f[5]][t] = dict(x.split('=', 1) for x in f[6].split(';') if x)
    for rec, chans in ((rec_in, ins), (rec_out, outs)):
        missing = [t for t in range(first, last) if t not in seen[rec]]
        if missing:
            return f'record {rec}: {len(missing)} of cycles {first}..{last - 1} have none (first {missing[0]})'
        fields = seen[rec][first]
        unknown = [n for n, _ in chans if n not in fields]
        if unknown:
            return f'record {rec}: no field for port(s) {", ".join(unknown[:5])}'

    def line(rec, chans, t, force=None):
        v, w = 0, 0
        for n, width in chans:
            x = int(seen[rec][t][n], 16) if force is None or n != force[0] else force[1]
            v = (v << width) | (x & ((1 << width) - 1))
            w += width
        return format(v, f'0{(w + 3) // 4}x')
    if fill:
        if fill[0] not in dict(ins):
            return f'--fill: no input {fill[0]}'
        if int(seen[rec_in][first][fill[0]], 16):
            return f'--fill: {fill[0]} is not 0 at the first traced cycle {first}'
    with open(stim_out, 'w') as fo:
        if first and fill:
            on = min(fill[1], first)
            if on:
                fo.write(f'{line(rec_in, ins, first, (fill[0], 1))}*{on}\n')
            if first > on:
                fo.write(f'{line(rec_in, ins, first)}*{first - on}\n')
        elif first:
            fo.write(f'0*{first}\n')
        prev, n = None, 0
        for t in range(first, last):
            cur = line(rec_in, ins, t)
            if cur == prev:
                n += 1
                continue
            if prev is not None:
                fo.write(f'{prev}*{n}\n')
            prev, n = cur, 1
        fo.write(f'{prev}*{n}\n')
    with open(expect_out, 'w') as fo:
        for t in range(first, last):
            fo.write(line(rec_out, outs, t) + '\n')
    return None


def stim_cycles(path):
    """The cycles of a stimulus file (a line a cycle, `<hex>*<n>` n cycles)."""
    n = 0
    for line in open(path):
        line = line.strip()
        if line:
            n += int(line.partition('*')[2] or 1)
    return n


def stream_words(sim_json, words_file, at_frames, out):
    """The readout's words of the sweep taken at `at_frames` (or the stream's one sweep) from a stream's words (a
    line each), to `out`: None, or why not."""
    import foldsim_profile
    prof = json.load(open(sim_json))['profile']
    raw = [int(x, 16) for x in open(words_file).read().split()] if not words_file.endswith('.bin') else \
        foldsim_profile.read_words(words_file)
    sweeps = foldsim_profile.snapshots(prof, raw)
    src = next(x for x in prof['sources'] if x.get('kind') == 6)
    pick = [ws for t, ws in sweeps if at_frames is None or not src['frames'] or t == at_frames & 0xfffff]
    if len(pick) != 1:
        return f'{len(sweeps)} sweeps on the stream, at frames ' + ', '.join(str(t) for t, _ in sweeps)
    open(out, 'w').write(''.join(f'{x:016x}\n' for x in pick[0]))
    return None


def witnessed(at, f, end, n):
    """replay --state-unknown: the elements of the snapshot at F (and of the replay's end state at F + K) whose value
    depends on the design's state at cycle 0: the design from its reset and one of the n witnesses (the same stimulus
    from another state at cycle 0) differ there. Written to not_defined_<cycle>.txt (compare --not-defined) and
    printed (NOT-DEFINED, the reference's value and the witness's); {cycle: names}."""
    got = {}
    # (The elements of the end state are the snapshot's: its R, M and B lines, with the reference's values.)
    project(at(f'snap_{f}.txt'), at(f'ref_{end}.txt'), at(f'ref_{end}_state.txt'))
    for c, state in ((f, at(f'snap_{f}.txt')), (end, at(f'ref_{end}_state.txt'))):
        nd = {}
        for w in range(n):
            for name, r, o in not_defined(state, at(f'ref_{c}.txt'), at(f'witness{w}_{c}.txt')):
                nd.setdefault(name, (r, w, o))
        got[c] = list(nd)
        with open(at(f'not_defined_{c}.txt'), 'w') as fo:
            fo.write(''.join(x + '\n' for x in nd))
        if nd:
            print(f'at {f}: at {c}: NOT-DEFINED {len(nd)} elements: the design from another state at cycle 0, on the '
                  'same stimulus, holds another value: they depend on what the target held before the stimulus (the '
                  'design does not reset them, nor overwrite them from it); not compared:')
            for name, (r, w, o) in nd.items():
                print(f'NOT-DEFINED {name}: design from its reset {r}, from another state (witness {w}) {o}')
    return got


def replay(a):
    """A snapshot taken elsewhere (a kernel's readout, on its profile stream) against the design: the design's
    state at F (STATE-MATCH) and a replay of the window F..F+K from it (REPLAY-MATCH: the design's own outputs;
    end: STATE-MATCH: its own state after them; with --next, the simulator's own readout at F+K: SIM-MATCH)."""
    ref, sim, mp, run, at = prepare(a)
    if mp is None:
        return 1
    json.dump(mp, open(at('map.json'), 'w'), indent=1)
    gen = a.gen
    sim_json = os.path.join(gen, 'foldsim_sim.json')
    port = os.path.join(gen, 'snapshot_port.json')
    f, k = int(a.at), a.window
    end = f + k
    s = '+stim=' + a.stim
    zero = '+verilator+rand+reset+0'
    if stim_cycles(a.stim) < end:
        sys.exit(f'foldsim_snapshot: replay: the stimulus has {stim_cycles(a.stim)} cycles, the window ends at {end}')
    if a.window_only and not (a.expect and a.next):
        sys.exit('foldsim_snapshot: replay --window-only: needs --expect and --next (with no reference run, what '
                 'the replay is held against)')
    import time
    times = open(a.times, 'a') if a.times else None
    expect = open(a.expect).read().split() if a.expect else None
    if expect is not None and len(expect) != k:
        sys.exit(f'foldsim_snapshot: replay: --expect has {len(expect)} cycles, the window {k}')

    def outputs(name, got):
        # (The harness writes each output's bits; --expect's lines the same, so the hex is compared as numbers.)
        diff = next((i for i, (x, y) in enumerate(zip(expect, got)) if int(x, 16) != int(y, 16)), None)
        if diff is None and len(got) == len(expect):
            print(f'at {f}: {name}: OUTPUTS-MATCH {k} cycles (the simulator\'s own, traced)')
            return 0
        print(f'at {f}: {name}: OUTPUTS-MISMATCH at cycle {f + (diff if diff is not None else len(got))}')
        return 1
    # (The design's own run as check's: from the compiler's constants in the bits it removed.)
    own = [zero] + (['+load=' + at('init.txt')] if convert(at('map.json'), None, at('init.txt'))[0] else [])
    bad = 0
    if not a.window_only:
        # The design from its reset to F + K; its outputs over the window F..F+K, its state at F and at F + K.
        t0 = time.time()
        # (From cycle 0, not a preroll: the harness loads +load after its preroll, and the compiler's constants must
        # be in the design from the start.)
        witnesses = []
        if a.state_unknown:
            # --state-unknown: the witnesses, the design on the same stimulus from other states at cycle 0 (every
            # register and memory at random), alongside the reference run.
            for w in range(a.witnesses):
                witnesses.append(subprocess.Popen(
                    ref + [s, '+verilator+rand+reset+2', f'+verilator+seed+{a.seed + 501 + w}', *own[1:], '+from=0',
                           f'+cycles={end}', f'+dump_at={f},{end}',
                           '+dump=' + at(f'witness{w}_{f}.txt') + ',' + at(f'witness{w}_{end}.txt')],
                    stdout=subprocess.DEVNULL))
        # (Traced in the window only: from cycle 0 to a late F, a trace of every cycle would not fit.)
        run(ref + [s, *own, '+from=0', f'+cycles={end}', '+trace=' + at('ref.trace'), f'+trace_from={f}',
                   f'+dump_at={f},{end}', '+dump=' + at(f'ref_{f}.txt') + ',' + at(f'ref_{end}.txt')])
        for w in witnesses:
            if w.wait():
                sys.exit(f'foldsim_snapshot: replay: a witness run failed (exit {w.returncode})')
        if times:
            times.write(f'{f} reference {time.time() - t0:.3f} s: the design from its reset to {end} (harness)'
                        + (f', with {len(witnesses)} witnesses alongside' if witnesses else '') + '\n')
        if expect is not None:
            bad |= outputs('reference', open(at('ref.trace')).read().split())

    def snapshot(words, frames, tag, device=None):
        why = stream_words(sim_json, words, frames, at(f'words_{tag}.txt'))
        if why:
            print(f'at {frames}: STREAM-MISMATCH: {why}')
            return False
        n = readout(port, at(f'words_{tag}.txt'), at('sim.list'), at(f'port_{tag}.txt'))
        if json.load(open(sim_json)).get('vmem'):
            # (Device memory as the host read it, the region's bytes from VMEM_BASE: --device-memory.)
            if not device:
                print(f'at {frames}: REFUSED: the simulator keeps state in device memory and no read of it is given '
                      '(--device-memory)')
                return False
            with_device(sim_json, at(f'port_{tag}.txt'), None, open(device, 'rb').read())
        convert(at('map.json'), at(f'port_{tag}.txt'), at(f'snap_{tag}.txt'))
        print(f'at {frames}: READOUT {n} values')
        return True

    t0 = time.time()
    if not snapshot(a.words, f, f'{f}', a.device_memory):
        return 1
    if times:
        times.write(f'{f} convert {time.time() - t0:.3f} s: the stream decoded, the readout converted to the design\'s '
                    f'state\n')
    undefined = {f: (), end: ()}
    if not a.window_only and a.state_unknown:
        undefined = witnessed(at, f, end, a.witnesses)
    if not a.window_only:
        print(f'at {f}: ', end='')
        bad |= compare(at(f'snap_{f}.txt'), at(f'ref_{f}.txt'), undefined[f])
    t0 = time.time()
    run(ref + [s, '+verilator+rand+reset+2', f'+verilator+seed+{a.seed + 7}', f'+from={f}', f'+cycles={k}',
               '+load=' + at(f'snap_{f}.txt'), '+trace=' + at(f'replay_{f}.trace'),
               f'+dump_at={end}', '+dump=' + at(f'replay_{f}_end.txt')] + (['+vcd=' + a.vcd] if a.vcd else []))
    if times:
        times.write(f'{f} replay {time.time() - t0:.3f} s: the design loaded with the snapshot, {k} cycles'
                    f'{" with a waveform" if a.vcd else ""} (harness)\n')
    got = open(at(f'replay_{f}.trace')).read().split()
    if not a.window_only:
        want = open(at('ref.trace')).read().split()
        if want != got:
            first = next((i for i, (x, y) in enumerate(zip(want, got)) if x != y), min(len(want), len(got)))
            print(f'at {f}: REPLAY-MISMATCH at cycle {f + first}')
            bad = 1
        else:
            print(f'at {f}: REPLAY-MATCH {k} cycles')
    if expect is not None:
        bad |= outputs('replay', got)
    if not a.window_only:
        project(at(f'snap_{f}.txt'), at(f'replay_{f}_end.txt'), at(f'replay_{f}_end_state.txt'))
        print(f'at {f}: end: ', end='')
        bad |= compare(at(f'replay_{f}_end_state.txt'), at(f'ref_{end}.txt'), undefined[end])
    if a.next:
        # The simulator's own state at F + K (its next readout) against the replay's.
        if not snapshot(a.next, end, f'{end}', a.next_device_memory):
            return 1
        print(f'at {f}: end: SIM-', end='')
        bad |= compare(at(f'snap_{end}.txt'), at(f'replay_{f}_end.txt'))
    return bad


def check(a):
    late = [x for x in a.at.split(',') if x and int(x) > a.cycles]
    if late:
        sys.exit(f'foldsim_snapshot: --at {",".join(late)}: beyond the run\'s {a.cycles} cycles (a hold at F needs '
                 'the target cycles below F; F = --cycles is the last)')
    ref, sim, mp, run, at = prepare(a)
    if mp is None:
        return 1
    gen = a.gen
    sim_json = os.path.join(gen, 'foldsim_sim.json')
    port = os.path.join(gen, 'snapshot_port.json')
    port = port if os.path.exists(port) else None
    stream = port and 'stream' in json.load(open(port))
    gate = [sys.executable, os.path.join(HERE, 'foldsim_gate.py')]
    run(gate + ['stim', at('stim.hex'), '--sim-json', sim_json, '--cycles', str(a.cycles), '--seed', str(a.seed)]
        + [x for r in a.reset for x in ('--reset', r)])
    stim, zero, bad = '+stim=' + at('stim.hex'), '+verilator+rand+reset+0', 0
    # (The simulator's stimulus; a spec group's environment is closed-loop -- what it offers follows the fires --
    # so the design's is the one a run of the simulator resolves: +resolved.)
    sstim = stim
    env_args = [f'+late={a.late}', f'+soonless={a.soonless}']
    # (Device memory answers +vmlo..+vmhi host cycles late, out of room on +vmfull percent; run-time inputs held.)
    vm_args = [f'+vmlo={a.vm_latency[0]}', f'+vmhi={a.vm_latency[1]}', f'+vmfull={a.vm_full}'] \
        + ([f'+set={",".join(a.set)}'] if a.set else []) \
        + ([f'+vmmode=' + ','.join(f'{int(v["read_first"])}:{v.get("tag_width", 0)}'
                                   for v in json.load(open(sim_json))['vmem'])]
           if json.load(open(sim_json)).get('vmem') else [])
    # The design's own run starts with the compiler's constants in the bits it removed: a register's value
    # before its reset or first write is the design's to choose (x), and the compiler chose these (a bit
    # without a reset that it finds constant, from an initial value it assumes); every other bit from 0.
    own = [zero] + (['+load=' + at('init.txt')] if convert(at('map.json'), None, at('init.txt'))[0] else [])
    if spec_of(sim_json):
        if a.restore:
            sys.exit('foldsim_snapshot: --restore with spec groups: not supported (foldsim refuses it)')
        out = run(sim + [sstim, zero, f'+cycles={a.cycles}', '+resolved=' + at('stim_design.hex'), f'+stall={a.stall}',
                         f'+bubble={a.bubble}', f'+seed={a.seed}'] + env_args + vm_args)
        print(next(l for l in out.splitlines() if l.startswith('RESOLVED')))
        stim = '+stim=' + at('stim_design.hex')
    run(ref + [stim, *own, '+from=0', f'+cycles={a.cycles}', '+trace=' + at('ref.trace')])
    rlayout = os.path.join(gen, 'snapshot_restore.json')
    if a.restore:
        if not os.path.exists(rlayout):
            print(f'foldsim_snapshot: --restore: {rlayout}: not built with --snapshot-restore')
            return 1
        # The design's own state after the whole run.
        run(ref + [stim, *own, '+from=0', f'+cycles={a.cycles}', f'+dump_at={a.cycles}', '+dump=' + at('ref_T.txt')])
    for k, f in enumerate(int(x) for x in a.at.split(',')):
        end = min(f + a.window, a.cycles)
        run(ref + [stim, *own, '+from=0', f'+cycles={a.cycles}', f'+dump_at={f}', '+dump=' + at(f'ref_{f}.txt')])
        run(ref + [stim, *own, '+from=0', f'+cycles={a.cycles}', f'+dump_at={end}', '+dump=' + at(f'ref_{f}_end.txt')])
        hold = f'+hold_at={f}' if a.hold_at else f'+pause={f}'
        out = run(sim + [sstim, zero, f'+cycles={a.cycles}', hold, '+dump=' + at(f'sim_{f}.txt'),
                         '+trace=' + at('sim.trace'), f'+stall={a.stall}', f'+bubble={a.bubble}', f'+seed={a.seed + k}',
                         f'+settle={64 + 4 * mp["layers"] + a.vm_latency[1] + a.late_max}'] + vm_args + env_args
                  + ([f'+snap=' + at(f'words_{f}.txt')] if port else [])
                  + (['+dump_end=' + at(f'sim_{f}_end.txt')] if a.restore else []))
        if 'PAUSED' not in out or open(at('sim.trace')).read().split()[a.skip:] != open(at('ref.trace')).read().split()[a.skip:]:
            print(f'at {f}: the simulator\'s run does not match the design\'s: {out.strip()[-200:]}')
            return 1
        if a.hold_at:
            # (The harness has checked the frames started: HOLD-MISMATCH stops it.)
            print(f'at {f}: HELD-MATCH ' + next(l for l in out.splitlines() if l.startswith('HELD')))
        if stream:
            # The readout's words from the stream's kind-6 records (the sweep taken at F frames).
            os.replace(at(f'words_{f}.txt'), at(f'stream_{f}.txt'))
            why = stream_words(sim_json, at(f'stream_{f}.txt'), f, at(f'words_{f}.txt'))
            if why:
                print(f'at {f}: STREAM-MISMATCH: {why}')
                return 1
        if port:
            # The simulator's own readout: every store it reads is what the back door shows, and the snapshot
            # is made from it alone.
            n = readout(port, at(f'words_{f}.txt'), at('sim.list'), at(f'port_{f}.txt'))
            door = dict(l.rsplit(' ', 1) for l in open(at(f'sim_{f}.txt')).read().splitlines())
            wrong = [l for l in open(at(f'port_{f}.txt')).read().splitlines()
                     if l.rsplit(' ', 1)[0] not in door or int(door[l.rsplit(' ', 1)[0]], 16) != int(l.rsplit(' ', 1)[1], 16)]
            print(f'at {f}: ' + (f'READOUT-MATCH {n} values' if not wrong else f'READOUT-MISMATCH {len(wrong)} of {n}: {wrong[0]}'))
            bad |= bool(wrong)
            with_device(sim_json, at(f'port_{f}.txt'), at(f'sim_{f}.txt'))
            convert(at('map.json'), at(f'port_{f}.txt'), at(f'snap_{f}.txt'))
        else:
            convert(at('map.json'), at(f'sim_{f}.txt'), at(f'snap_{f}.txt'))
        print(f'at {f}: ', end='')
        bad |= compare(at(f'snap_{f}.txt'), at(f'ref_{f}.txt'))
        # The replay: the design from random contents (no reset run), loaded with the snapshot alone.
        run(ref + [stim, '+verilator+rand+reset+2', f'+verilator+seed+{a.seed + 7 + k}', f'+from={f}', f'+cycles={end - f}',
                   '+load=' + at(f'snap_{f}.txt'), '+trace=' + at(f'replay_{f}.trace'),
                   f'+dump_at={end}', '+dump=' + at(f'replay_{f}_end.txt')])
        want = open(at('sim.trace')).read().split()[f:end]
        got = open(at(f'replay_{f}.trace')).read().split()
        if want != got:
            first = next(i for i, (x, y) in enumerate(zip(want, got)) if x != y)
            print(f'at {f}: REPLAY-MISMATCH at cycle {f + first}: simulator {want[first]}, replay {got[first]}')
            bad = 1
        else:
            print(f'at {f}: REPLAY-MATCH {end - f} cycles')
        # Its state after the window, in the elements a snapshot holds, is the design's own run's.
        project(at(f'snap_{f}.txt'), at(f'replay_{f}_end.txt'), at(f'replay_{f}_end_state.txt'))
        print(f'at {f}: end: ', end='')
        bad |= compare(at(f'replay_{f}_end_state.txt'), at(f'ref_{f}_end.txt'))
        if a.restore:
            bad |= restore_round_trip(a, at, sim, run, mp, f, k, port, rlayout,
                                      dict(ref=ref, stim=stim, zero=zero, own=own, stream=stream, sim_json=sim_json))
    return bad


def held_readout(a, at, sim_json, stream, port, out, tag, f2, name):
    """A run held at F2 (--hold-at: by itself, else its tokens withheld) and read out (+snap: the words on
    the profile stream or the readout port): READOUT-MATCH against its back door, its state in snap_<tag>.
    False (printed) if the run or the readout fails."""
    if 'PAUSED' not in out:
        print(f'{name}: the run was not held: {out.strip()[-200:]}')
        return False
    if a.hold_at:
        print(f'{name}: HELD-MATCH ' + next(l for l in out.splitlines() if l.startswith('HELD')))
    if stream:
        os.replace(at(f'words_{tag}.txt'), at(f'stream_{tag}.txt'))
        why = stream_words(sim_json, at(f'stream_{tag}.txt'), f2, at(f'words_{tag}.txt'))
        if why:
            print(f'{name}: STREAM-MISMATCH: {why}')
            return False
    n = readout(port, at(f'words_{tag}.txt'), at('sim.list'), at(f'port_{tag}.txt'))
    door = dict(l.rsplit(' ', 1) for l in open(at(f'sim_{tag}.txt')).read().splitlines())
    wrong = [l for l in open(at(f'port_{tag}.txt')).read().splitlines()
             if l.rsplit(' ', 1)[0] not in door or int(door[l.rsplit(' ', 1)[0]], 16) != int(l.rsplit(' ', 1)[1], 16)]
    print(f'{name}: ' + (f'READOUT-MISMATCH {len(wrong)} of {n}: {wrong[0]}' if wrong else f'READOUT-MATCH {n} values'))
    with_device(sim_json, at(f'port_{tag}.txt'), at(f'sim_{tag}.txt'))
    convert(at('map.json'), at(f'port_{tag}.txt'), at(f'snap_{tag}.txt'))
    return not wrong


def restore_round_trip(a, at, sim, run, mp, f, k, port, rlayout, ctx):
    """check --restore, at F: the snapshot (state file) restored into a fresh simulator, held after its reset
    (the restore engine's words, then one cycle with the hold input at 1), released at F: its outputs of
    cycles F..T-1 against the unbroken run's (RESTORE-MATCH), its state after T cycles against the
    unbroken run's and the design's own (end). Then the same from the design's own state at F (its dump
    projected onto the snapshot's elements)."""
    bad = 0
    sources = [('snapshot', at(f'snap_{f}.txt'))]
    # --rehold D: the run restored from the snapshot is held again at F2 = F + D and read out (--hold-at: by
    # itself, its frames counted from the restored F; else its tokens withheld): its state at F2 against the
    # unbroken run's at F2 and the design's own, and the design loaded with it replays F2..F2+K.
    f2 = f + a.rehold if a.rehold and port and f + a.rehold < a.cycles else None
    hold2 = ([f'+hold_at={f2}' if a.hold_at else f'+pause={f2}', '+dump=' + at(f'sim_B{f}_{f2}.txt'),
              '+snap=' + at(f'words_B{f}_{f2}.txt')] if f2 is not None else [])
    if mp['pipelines']:
        print(f'at {f}: restore from the design: REFUSED: a folded pipeline\'s results on the way (its layers '
              'before the last through their logic) are not values of the design\'s dump')
    else:
        project(at(f'snap_{f}.txt'), at(f'ref_{f}.txt'), at(f'design_{f}.txt'))
        sources.append(('design', at(f'design_{f}.txt')))
    for kind, state in sources:
        tag = f'{kind}_{f}'
        got = restore(at('map.json'), rlayout, at('sim.list'), state, at(f'rwords_{tag}.txt'), f)
        if got is None:
            print(f'at {f}: restore from the {kind}: REFUSED')
            bad = 1
            continue
        words, cared = got
        stores = [e for e in json.load(open(rlayout))['elements'] if e['kind'] != 'frames']
        if kind == 'snapshot' and port and stores == json.load(open(port))['elements']:
            # The restore's words are the readout's (where the state gives them).
            read = [int(x, 16) for x in open(at(f'words_{f}.txt')).read().split()]
            wrong = [i for i, (w, c) in enumerate(zip(words, cared)) if c and w != read[i]]
            print(f'at {f}: restore words: ' + (f'MISMATCH {len(wrong)} of {sum(cared)} (first at {wrong[0]})'
                                                if wrong else f'MATCH {sum(cared)} of {len(words)}'))
            bad |= bool(wrong)
        out = run(sim + [f'+stim={at("stim.hex")}', '+verilator+rand+reset+0', f'+cycles={a.cycles}',
                         f'+restore={at(f"rwords_{tag}.txt")}', f'+from={f}', '+trace=' + at(f'restore_{tag}.trace'),
                         '+dump_end=' + at(f'restore_{tag}_end.txt'), f'+stall={a.stall}', f'+bubble={a.bubble}',
                         f'+seed={a.seed + 101 + k}', f'+settle={64 + 4 * mp["layers"]}']
                  + (hold2 if kind == 'snapshot' else []))
        if 'RESTORED' not in out:
            print(f'at {f}: restore from the {kind}: the run failed: {out.strip()[-200:]}')
            bad = 1
            continue
        want = open(at('sim.trace')).read().split()[f:a.cycles]
        got = open(at(f'restore_{tag}.trace')).read().split()
        if want != got:
            first = next((i for i, (x, y) in enumerate(zip(want, got)) if x != y), min(len(want), len(got)))
            print(f'at {f}: restore from the {kind}: RESTORE-MISMATCH at cycle {f + first}: unbroken '
                  f'{want[first] if first < len(want) else "-"}, restored {got[first] if first < len(got) else "-"}')
            bad = 1
        else:
            print(f'at {f}: restore from the {kind}: RESTORE-MATCH {a.cycles - f} cycles')
        # Its state after T cycles: the unbroken run's (the same state file from both simulators' stores)
        # and the design's own.
        convert(at('map.json'), at(f'restore_{tag}_end.txt'), at(f'restore_{tag}_end_state.txt'))
        convert(at('map.json'), at(f'sim_{f}_end.txt'), at(f'sim_{f}_end_state.txt'))
        same = open(at(f'restore_{tag}_end_state.txt')).read() == open(at(f'sim_{f}_end_state.txt')).read()
        print(f'at {f}: restore from the {kind}: end: ' + ('SAME-STATE' if same else 'STATE-DIFFERS') + ', ', end='')
        bad |= not same
        bad |= compare(at(f'restore_{tag}_end_state.txt'), at('ref_T.txt'))
        if kind == 'snapshot' and f2 is not None:
            bad |= rehold(a, at, sim, run, mp, f, f2, k, port, ctx, out)
    return bad


def rehold(a, at, sim, run, mp, f, f2, k, port, ctx, out):
    """--rehold: the restored run (B, from F) held at F2 and read out, against the unbroken run (A) held at F2
    (SAME-STATE) and the design's own state at F2 (STATE-MATCH); the design from random contents loaded with
    B's snapshot replays F2..F2+K (REPLAY-MATCH) and its state after them is the design's own (end)."""
    name, bad = f'at {f}: rehold at {f2}', 0
    tagB, tagA = f'B{f}_{f2}', f'A{f}_{f2}'
    if not held_readout(a, at, ctx['sim_json'], ctx['stream'], port, out, tagB, f2, name + ' (restored)'):
        return 1
    hold = f'+hold_at={f2}' if a.hold_at else f'+pause={f2}'
    outA = run(sim + [ctx['stim'], ctx['zero'], f'+cycles={a.cycles}', hold, '+dump=' + at(f'sim_{tagA}.txt'),
                      '+trace=' + at(f'{tagA}.trace'), f'+stall={a.stall}', f'+bubble={a.bubble}',
                      f'+seed={a.seed + 201 + k}', f'+settle={64 + 4 * mp["layers"]}', '+snap=' + at(f'words_{tagA}.txt')])
    if not held_readout(a, at, ctx['sim_json'], ctx['stream'], port, outA, tagA, f2, name + ' (unbroken)'):
        return 1
    same = open(at(f'snap_{tagB}.txt')).read() == open(at(f'snap_{tagA}.txt')).read()
    print(f'{name}: ' + ('SAME-STATE' if same else 'STATE-DIFFERS') + ', ', end='')
    bad |= not same
    end = min(f2 + a.window, a.cycles)
    ref = ctx['ref']
    # (The design's own run as check's: from the compiler's constants in the bits it removed.)
    run(ref + [ctx['stim'], *ctx['own'], '+from=0', f'+cycles={a.cycles}', f'+dump_at={f2}', '+dump=' + at(f'ref_{f2}.txt')])
    run(ref + [ctx['stim'], *ctx['own'], '+from=0', f'+cycles={a.cycles}', f'+dump_at={end}', '+dump=' + at(f'ref_{f2}_end.txt')])
    bad |= compare(at(f'snap_{tagB}.txt'), at(f'ref_{f2}.txt'))
    run(ref + [ctx['stim'], '+verilator+rand+reset+2', f'+verilator+seed+{a.seed + 307 + k}', f'+from={f2}',
               f'+cycles={end - f2}', '+load=' + at(f'snap_{tagB}.txt'), '+trace=' + at(f'replay_{tagB}.trace'),
               f'+dump_at={end}', '+dump=' + at(f'replay_{tagB}_end.txt')])
    want = open(at('ref.trace')).read().split()[f2:end]
    got = open(at(f'replay_{tagB}.trace')).read().split()
    if want != got:
        first = next((i for i, (x, y) in enumerate(zip(want, got)) if x != y), min(len(want), len(got)))
        print(f'{name}: REPLAY-MISMATCH at cycle {f2 + first}')
        bad = 1
    else:
        print(f'{name}: REPLAY-MATCH {end - f2} cycles')
    project(at(f'snap_{tagB}.txt'), at(f'replay_{tagB}_end.txt'), at(f'replay_{tagB}_end_state.txt'))
    print(f'{name}: end: ', end='')
    bad |= compare(at(f'replay_{tagB}_end_state.txt'), at(f'ref_{f2}_end.txt'))
    return bad


def main():
    ap = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    ap.add_argument('what', choices=('build', 'map', 'convert', 'compare', 'args', 'check', 'stim', 'replay',
                                     'restore', 'ports'))
    ap.add_argument('--trace', help='ports: the trace records (foldsim_trace.py decode\'s trace.csv)')
    ap.add_argument('--records', default='inp,outp', help='ports: the records of the inputs and of the outputs')
    ap.add_argument('--from', dest='first', type=int, default=0, help='ports: the first cycle')
    ap.add_argument('--to', dest='last', type=int, help='ports: the cycle after the last')
    ap.add_argument('--expect', help='ports: the expected outputs written; replay: held against the replay\'s')
    ap.add_argument('--fill', metavar='NAME=N', help='ports: cycles before --from as a shell gave them (see ports)')
    ap.add_argument('--state-unknown', action='store_true', help='replay: the design\'s state at cycle 0 is not '
                    'known: an element whose value runs from other states at cycle 0 change is not compared '
                    '(NOT-DEFINED, by name; see replay)')
    ap.add_argument('--witnesses', type=int, default=2, help='replay --state-unknown: the runs from other states')
    ap.add_argument('--not-defined', metavar='FILE', help='compare: the names (a line each) not compared, '
                    'replay --state-unknown\'s not_defined_<cycle>.txt')
    ap.add_argument('--window-only', action='store_true', help='replay: no reference run from the reset (see ports)')
    ap.add_argument('--layout', help='restore: the restore engine\'s layout (snapshot_restore.json)')
    ap.add_argument('--restore', action='store_true', help='check: also restore each snapshot (and the design\'s '
                    'own state at F) into a fresh simulator (--snapshot-restore) and run it on to --cycles')
    ap.add_argument('files', nargs='*')
    ap.add_argument('--sim-json')
    ap.add_argument('--gen')
    ap.add_argument('--sim-list')
    ap.add_argument('--ref-list')
    ap.add_argument('--map')
    ap.add_argument('--clock', default='clk')
    ap.add_argument('--out')
    ap.add_argument('-o', dest='o')
    ap.add_argument('--define', action='append', default=[], help='a macro of the design (ref builds)')
    ap.add_argument('--work')
    ap.add_argument('-f', dest='lists', action='append', default=[], help='a file of sources and options of the design (ref builds)')
    ap.add_argument('--at', default='')
    ap.add_argument('--window', type=int, default=64)
    ap.add_argument('--frames', type=int, help='restore: the state\'s target cycles F (a simulator built with '
                    '--hold-at counts its frames: its count is restored)')
    ap.add_argument('--rehold', type=int, default=0, help='check --restore: hold the restored run again D '
                    'cycles after F and read it out (its state against the unbroken run\'s and the design\'s, '
                    'and the replay from it)')
    ap.add_argument('--cycles', type=int, default=400)
    ap.add_argument('--seed', type=int, default=1)
    ap.add_argument('--partial', action='store_true', help='check: go on without what is refused (a development '
                    'measure of how far the rest reaches; not a snapshot)')
    ap.add_argument('--skip', type=int, default=0, help='check: cycles at the start whose outputs are not compared '
                    '(before the reset has taken: what a store holds at power-up is not the design\'s)')
    ap.add_argument('--rle', action='store_true', help='stim: a line `<hex>*<n>` a run of n equal cycles (the '
                    'harness reads both; a stimulus of 10^9 cycles)')
    ap.add_argument('--stim', help='replay: the design\'s stimulus (stim\'s), from cycle 0')
    ap.add_argument('--words', help='replay: the stream (a word a line, or a .bin) with the readout at --at')
    ap.add_argument('--next', help='replay: the stream with the simulator\'s readout at --at + --window')
    ap.add_argument('--vcd', help='replay: the waveform of the replayed window (VCD)')
    ap.add_argument('--times', help='replay: wall times of its steps appended to this file')
    ap.add_argument('--hold-at', action='store_true', help='check: the simulator holds itself at F (built with '
                    '--hold-at) instead of having its tokens withheld')
    ap.add_argument('--stall', type=int, default=0)
    ap.add_argument('--late', default='0:1', metavar='PERCENT:MAX', help='check: an input token, once it may be '
                    'offered, held back 1..MAX more host cycles on PERCENT of the tokens (an answer late)')
    ap.add_argument('--soonless', type=int, default=0, metavar='PERCENT', help='check: an announced channel '
                    '(--announced-env) offers its next token without the announcement on PERCENT of them')
    ap.add_argument('--bubble', type=int, default=0)
    ap.add_argument('--reset', action='append', default=[])
    ap.add_argument('--set', action='append', default=[], metavar='INPUT=VALUE',
                    help='stim: NAME=VALUE[:FROM[:TO]], an input\'s value over cycles FROM..TO-1 (every other input '
                         '0); check, replay, map: INPUT=HEX, an input of the simulator held at a value the whole run '
                         '(a run-time count or size; the design is the one built at it, --define)')
    ap.add_argument('--device-memory', help='replay: the device memory the host read at the readout (the virtual '
                    'memories\' region\'s bytes from VMEM_BASE)')
    ap.add_argument('--next-device-memory', help='replay: the same at the --next readout')
    ap.add_argument('--vm-latency', default='1:1', type=lambda x: tuple(int(v) for v in x.split(':')),
                    metavar='LO:HI', help='check: device memory (virtual memories) answers LO to HI host cycles late')
    ap.add_argument('--vm-full', type=int, default=0, metavar='PERCENT',
                    help='check: device memory out of room on PERCENT of the host cycles')
    ap.add_argument('--verilator', default=os.environ.get('FOLDSIM_VERILATOR', 'verilator'))
    a = ap.parse_intermixed_args()
    a.late_max = int(a.late.split(':')[1]) if ':' in a.late else 1
    if a.what == 'check':
        return check(a)
    if a.what == 'replay':
        return replay(a)
    if a.what == 'stim':
        stim(a.sim_json, a.cycles, a.set, a.o, a.rle)
        return 0
    if a.what == 'ports':
        fill = (a.fill.split('=')[0], int(a.fill.split('=')[1])) if a.fill else None
        why = ports(a.sim_json, a.trace, a.records.split(','), a.first, a.last, a.stim, a.expect, fill)
        if why:
            print(f'foldsim_snapshot: ports: {why}')
            return 1
        print(f'ports: cycles {a.first}..{a.last - 1}: {a.stim}, {a.expect}')
        return 0
    if a.what == 'args':
        print(' '.join(harness_args(a.files[0], a.sim_json, a.clock)))
        return 0
    if a.what == 'build':
        build(a.files[0], a.sim_json, a.out, a.clock, [x for l in a.lists for x in ('-f', l)] + a.files[1:], a.verilator, a.define)
        return 0
    if a.what == 'map':
        mp = make_map(a.gen, a.sim_list, a.ref_list, inputs=a.set)
        json.dump(mp, open(a.o, 'w'), indent=1)
        for r in mp['refused']:
            print(f'foldsim_snapshot: {r["model"]}: {r["kind"]} {r["name"]}: {r["why"]}', file=sys.stderr)
        for u in mp['unnamed']:
            print(f'foldsim_snapshot: {u["name"]}: {u["why"]}', file=sys.stderr)
        print(f'snapshot map: {len(mp["entries"])} elements, {len(mp["refused"])} refused, '
              f'{len(mp["unnamed"])} without a name in the design')
        return 1 if mp['refused'] else 0
    if a.what == 'restore':
        got = restore(a.map, a.layout, a.sim_list, a.files[0], a.o, a.frames)
        if got is None:
            return 1
        print(f'restore: {len(got[0])} words, {sum(got[1])} from the state')
        return 0
    if a.what == 'convert':
        n, skipped = convert(a.map, a.files[0], a.o)
        print(f'snapshot: {n} values' + (f', {skipped} elements without a name in the design left out' if skipped else ''))
        return 0
    undefined = open(a.not_defined).read().split() if a.not_defined else ()
    return compare(*a.files, undefined)


if __name__ == '__main__':
    sys.exit(main())
