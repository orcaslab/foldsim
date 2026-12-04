#!/usr/bin/env python3
"""FOLDSIM_PROFILE, C6 (docs/profiling.md): the folded trace port's host side.

A simulator built with --profile whose design marks trace records (the RTL's attributes foldsim_kind = "trace" /
"field:<record>", or a tap file's [[trace]]) sends, on the profile stream, a record of kind 2 for every instance
and target cycle in which the record's valid holds while `trace_enable` is set (foldsim_sim.json
`profile.traces`: a source per copy and record). The header gives the source, the instance (the row of the copy)
and T, the target cycle after the record's, modulo 2^tick_bits; a header alone (no payload) with T = 0 marks the
wrap of an instance's target cycle, so a record's cycle is exact however rare the records are.

Losses: without --profile-stall a full queue drops the entry (the profile's prof_lost counts it), and the next
entry the source queues has header bit 27 (len's top bit) set. A dropped wrap mark makes every later cycle of
that source unknown modulo 2^tick_bits, so `decode` refuses such a stream by name; with --lossy it writes the
records after the loss with target_cycle `~<T-1 mod 2^tick_bits>` (and their order is still exact per instance).

    foldsim_trace.py decode --json foldsim_sim.json profile.hex -o trace.csv
    foldsim_trace.py refgen --json foldsim_sim.json --target target -o trace_ref.svh
    foldsim_trace.py refgen --vpi --json foldsim_sim.json --rename 'foldsim_obs_tr[vf]__=foldsim_trc_' -o probe.txt

    foldsim_trace.py prints --json foldsim_sim.json profile.hex [--text] -o prints.txt

trace.csv, a line a record:  target_cycle,class,copy,instance,path,record,field=hex;field=hex...
`prints` (C9, --profile-prints): each print record's text, formatted by the host from its message (the JSON's
`print`: literals and each argument's format, as the RTL's $display / $write / $fwrite) and the record's fields:
a line a print, target_cycle,instance,path,task,fd,text (the text in Python's repr), in the order of the target
cycles, then the instances (the copy's order), then the prints of an instance (their order in its source); --text
writes the texts alone, in that order, as the RTL's simulator prints them; --fd one stream's (- for stdout).
`refgen` writes the SV task trace_ref_dump(fd, cycle) that prints the same lines from the unfolded target (the
models exported with firtool, instance `--target`), for our exactness tests; with --vpi, the design's harness's
+probe file instead (foldsim_replay.cpp reads the records from the RTL by name each cycle and writes trace.csv's
lines: the reference of a trace taken through a kernel, the RTL driven by the traced inputs).
"""

import argparse
import json
import re
import struct
import sys


def read_words(path):
    if path.endswith('.hex'):
        return [int(line, 16) for line in open(path) if line.strip()]
    data = open(path, 'rb').read()
    return list(struct.unpack(f'<{len(data) // 8}Q', data[:len(data) // 8 * 8]))


def line(cycle, src, inst, values):
    fields = ';'.join(f'{f["field"]}={v:x}' for f, v in zip(src['fields'], values))
    return f'{cycle},{src["class"]},{src["copy"]},{inst},{src["path"]},{src["record"]},{fields}'


def batch(src, words, i):
    """C6c (--trace-compact): the batch of kind 7 at word i, a bit string most significant first over whole words:
    a header {kind 7 (4 bits), source (12), lost (1), key (K)}, then a slot a record {1, record (1), difference (D,
    signed), payload (P)}, then a 0, zero padded to the word (the JSON's `compact`: key_bits K, delta_bits D,
    slot_bits 2 + D + P). A key is T << (K - Wt) | instance; the first slot's is the header's, each next one's the
    one before plus its difference (mod 2^K). Returns ([(lost before, key, record, payload)], words)."""
    c = src['compact']
    kb, db = c['key_bits'], c['delta_bits']
    pb = c['slot_bits'] - 2 - db
    at = [i, 0]  # (word, bits of it read)

    def take(n):
        v = 0
        while n:
            if at[0] >= len(words):
                sys.exit(f'word {i}: the stream ends within a batch of source {src["id"]}')
            k = min(n, 64 - at[1])
            v = v << k | (words[at[0]] >> (64 - at[1] - k)) & ((1 << k) - 1)
            n -= k
            at[1] += k
            if at[1] == 64:
                at[0], at[1] = at[0] + 1, 0
        return v

    take(16)
    lost, key = take(1), take(kb)
    out = []
    while take(1):
        record, delta, payload = take(1), take(db), take(pb)
        if out:
            key = (key + delta - ((delta >> (db - 1)) << db)) & ((1 << kb) - 1)
        out.append((bool(lost) and not out, key, record, payload))
    if not out:
        sys.exit(f'word {i}: a batch of source {src["id"]} with no record')
    return out, at[0] + (at[1] > 0) - i


def entries(prof, words):
    """The trace sources' entries of the stream, in its order, whatever their form: (word, source id, instance,
    lost before, T, payload words) as the full form (kind 2) gives them; a batch (kind 7, C6c) gives each of its
    records so."""
    tick_bits = prof['tick_bits']
    by_id = {t['id']: t for t in prof.get('traces', [])}
    i = 0
    while i < len(words):
        at, h = i, words[i]
        kind, sid, inst, n, tick = h >> 60, (h >> 48) & 0xfff, (h >> 28) & 0xfffff, (h >> 20) & 0xff, h & 0xfffff
        src = by_id.get(sid)
        if kind == 7:
            if src is None or 'compact' not in src:
                sys.exit(f'word {at}: a batch (kind 7) of source {sid}, which the JSON does not list as compact '
                         '(a simulator built without --trace-compact)')
            recs, n = batch(src, words, i)
            i += n
            idx_bits = src['compact']['key_bits'] - tick_bits
            for lost, key, record, payload in recs:
                yield (at, sid, key & ((1 << idx_bits) - 1), lost, key >> idx_bits,
                       [(payload >> (64 * k)) & ((1 << 64) - 1) for k in range(src['words'] - 1)] if record else [])
            continue
        lost = False
        if kind == 2:
            lost, n = bool(n & 0x80), n & 0x7f
        payload = words[i + 1:i + 1 + n]
        if len(payload) < n:
            sys.exit(f'the stream ends within a record (word {i})')
        i += 1 + n
        if kind != 2:
            continue
        if src is None:
            sys.exit(f'word {at}: a trace record of source {sid}, which the JSON does not list')
        yield at, sid, inst, lost, tick, payload


def record_words(prof, words, i):
    """The words of the record at word i of the stream (C6c: a batch's, with the JSON's layout)."""
    h = words[i]
    if h >> 60 == 7:
        src = next((t for t in prof.get('traces', []) if t['id'] == (h >> 48) & 0xfff and 'compact' in t), None)
        if src is None:
            sys.exit(f'word {i}: a batch (kind 7) of source {(h >> 48) & 0xfff}, which the JSON does not list as '
                     'compact')
        return batch(src, words, i)[1]
    n = (h >> 20) & 0xff
    return 1 + (n & 0x7f if h >> 60 == 2 else n)


def decode(prof, words, start=0, lossy=False):
    """The trace records of the stream, in its order: (cycle, source, instance, values)."""
    tick_bits = prof['tick_bits']
    by_id = {t['id']: t for t in prof.get('traces', [])}
    # (Each instance of each source counts its own wraps: the queues of two sources drain in turns.)
    epoch = {}
    unknown = set()  # sources that lost an entry: their later cycles are known modulo 2^tick_bits only
    for at, sid, inst, lost, tick, payload in entries(prof, words):
        n = len(payload)
        i = at + 1 + n  # (the messages below name the record's first word as i - 1 - n)
        src = by_id[sid]
        if inst >= len(src['instances']):
            sys.exit(f'word {i - 1 - n}: source {sid}: instance {inst} of {len(src["instances"])}')
        key = (sid, inst)
        if lost and sid not in unknown:
            if not lossy:
                sys.exit(f'word {i - 1 - n}: source {sid} ({src["class"]} {src["record"]}) lost entries (its '
                         'queue was full): later cycles are unknown; build with --profile-stall for an exact '
                         'trace, or decode with --lossy')
            unknown.add(sid)
        if tick == 0:
            epoch[key] = epoch.get(key, start >> tick_bits) + 1
        if n == 0:
            if tick != 0:
                sys.exit(f'word {i - 1}: a mark (no payload) at T = {tick}, not 0')
            continue
        if n != src['words'] - 1:
            sys.exit(f'word {i - 1 - n}: source {sid}: {n} payload words, not {src["words"] - 1}')
        bits = sum(w << (64 * k) for k, w in enumerate(payload))
        values = [(bits >> f['lsb']) & ((1 << f['width']) - 1) for f in src['fields']]
        if sid in unknown:
            cycle = f'~{(tick - 1) % (1 << tick_bits)}'
        else:
            cycle = (epoch.get(key, start >> tick_bits) << tick_bits) + tick - 1
        yield cycle, src, src['instances'][inst], values


def hier_path(src, inst, scope, renames):
    """%m of an instance: the target's own path (`scope`), then the instance's path in it ('/' -> '.'), renamed."""
    if src['class'].endswith('_model') and len(src['instances']) == 1 and inst == 'logic':
        rel = src['path']  # (the top's own logic: the module the print was in, by its path in the top)
    else:
        rel = src['path'] + '/' + inst if src['path'] else inst
    rel = rel.replace('/', '.')
    for pat, rep in renames:
        rel = re.sub(pat, rep, rel)
    return '.'.join(x for x in (scope, rel) if x)


def print_text(pieces, values, path=''):
    """C9: a print's text, as SystemVerilog formats it ($display's %d, %h, %b, %o, %c, %m, widths, - and 0
    flags), exactly as Verilator's runtime does (_vl_vsformat): a `-` holds for the fields after it in the print
    (the import marks only its own field), and a left-aligned %h / %b / %o with no width has no padding."""
    out = []
    left = False
    for p in pieces:
        if 'lit' in p:
            out.append(p['lit'])
            continue
        left = left or bool(p.get('left'))
        if p.get('hier'):
            out.append(path)
            continue
        v = values[p['arg']]
        if p['fmt'] == 'c':
            out.append(chr(v & 0xff))
            continue
        bits = p['bits']
        v &= (1 << bits) - 1
        if p.get('signed') and v >> (bits - 1):
            v -= 1 << bits
        if p['fmt'] == 'd':
            text = str(v)
            auto = len(str(-(1 << (bits - 1)))) if p.get('signed') else len(str((1 << bits) - 1))
        else:
            base = {'b': 2, 'o': 8, 'h': 16, 'H': 16}[p['fmt']]
            digits = '0123456789abcdef'  # (%H too, as Verilator prints it)
            u = v & ((1 << bits) - 1)
            text = ''
            while True:
                text = digits[u % base] + text
                u //= base
                if not u:
                    break
            auto = {2: bits, 8: (bits + 2) // 3, 16: (bits + 3) // 4}[base]
        width = p.get('width', auto if p['fmt'] == 'd' or not left else 0)
        if left:
            text = text.ljust(width)
        elif p.get('zero'):
            text = text.rjust(width, '0')  # (%05d of -3: 000-3, as Verilator prints it)
        else:
            text = text.rjust(width)
        out.append(text)
    return ''.join(out)


def prints(prof, words, start=0, lossy=False, scope='', renames=()):
    """C9: (cycle, instance index, record order, instance, path, task, fd, text) of each print record."""
    order = {}
    for src in prof.get('traces', []):
        if 'print' in src:
            order[src['id']] = len(order)
    out = []
    for cycle, src, inst, values in decode(prof, words, start, lossy):
        pr = src.get('print')
        if not pr:
            continue
        by_field = {f['field']: v for f, v in zip(src['fields'], values)}
        args = [by_field[f] for f in pr['fields'] if f != 'fd']
        fd = f'{by_field["fd"]:x}' if 'fd' in by_field else '-'
        # (A record's src is file:line:col: the prints of an instance in their source order.)
        where = pr['src'].rsplit(':', 2)
        key = (int(where[1]), int(where[2])) if len(where) == 3 and where[1].isdigit() else (0, order[src['id']])
        out.append((cycle, src['instances'].index(inst), key, inst, src['path'], pr['task'], fd,
                    print_text(pr['pieces'], args, hier_path(src, inst, scope, renames))))
    out.sort(key=lambda r: (r[0] if not isinstance(r[0], str) else int(r[0][1:]), r[1], r[2]))
    return out


def refgen(prof, target, renames, rtl=False):
    lines = ['// foldsim_trace.py refgen: the unfolded target\'s trace records.',
             'task automatic trace_ref_dump(int fd, longint t);']
    for src in prof.get('traces', []):
        for inst in src['instances']:
            def ref(name):
                if rtl:  # the RTL's own hierarchy: instance paths and names as they are (renames map the rest)
                    r = f'{target}.' + inst.replace('/', '.') + '.' + name.replace('/', '.')
                else:  # the models exported with firtool: an instance a flat name, a path in the name
                    r = f'{target}.' + re.sub(r'\W', '_', inst) + '.' + re.sub(r'\W', '_', name.replace('/', '2F'))
                for pattern, repl in renames:
                    r = re.sub(pattern, repl, r)
                return r
            fmt = ';'.join(f'{f["field"]}=%0h' for f in src['fields'])
            args = ''.join(f', {ref(f["name"])}' for f in src['fields'])
            lines.append(f'  if ({ref(src["valid"])} === 1\'b1) $fdisplay(fd, "%0d,{src["class"]},{src["copy"]},'
                         f'{inst},{src["path"]},{src["record"]},{fmt}", t{args});')
    lines.append('endtask')
    return '\n'.join(lines) + '\n'


def refgen_vpi(prof, renames, records=None):
    """+probe for the design's harness (foldsim_replay.cpp, RTL mode): a line a record of an instance, tab
    separated: trace.csv's head of it, its valid's name and field=<name> for each field, the names relative to the
    harness's top (the instance's path in it, '/' -> '.', then the renames: the observers' names to the RTL's)."""
    lines = []
    for src in prof.get('traces', []):
        if records is not None and src['record'] not in records:
            continue
        for inst in src['instances']:
            def ref(name):
                # The instance's path in the top, then the name, which has the record's path in the instance
                # (a lifted class's inner module); the top's own logic is the top itself.
                top = src['class'].endswith('_model') and len(src['instances']) == 1 and inst == 'logic'
                r = '.'.join(x for x in ('' if top else inst.replace('/', '.'), name.replace('/', '.')) if x)
                for pattern, repl in renames:
                    r = re.sub(pattern, repl, r)
                return r
            head = f'{src["class"]},{src["copy"]},{inst},{src["path"]},{src["record"]}'
            lines.append('\t'.join([head, ref(src['valid'])] + [f'{f["field"]}={ref(f["name"])}' for f in src['fields']]))
    return '\n'.join(lines) + '\n'


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest='cmd', required=True)
    d = sub.add_parser('decode')
    d.add_argument('--json', required=True)
    d.add_argument('stream', help='the profile stream: 64-bit words, little endian (or .hex: a word a line)')
    d.add_argument('-o', '--out', default='-')
    d.add_argument('--start', type=int, default=0,
                   help='the target cycle at which trace_enable was set (default 0: from the reset)')
    d.add_argument('--start-run', metavar='RUN_TXT',
                   help='the start from a shell host\'s run file (`<go> <c1> <mask> <phase> <enabled at>`: the '
                        'target cycle tracing was set at; -1: from the reset)')
    d.add_argument('--sort', action='store_true', help='order the lines (a comparison with a reference)')
    d.add_argument('--lossy', action='store_true',
                   help='a stream whose queues dropped entries: write the records after a loss with their cycle '
                        'modulo 2^tick_bits (`~T`) instead of refusing')
    d.add_argument('--from', dest='first', type=int, default=0,
                   help='leave out records of target cycles before this one (e.g. before the reset)')
    p = sub.add_parser('prints')
    p.add_argument('--json', required=True)
    p.add_argument('stream')
    p.add_argument('-o', '--out', default='-')
    p.add_argument('--start', type=int, default=0)
    p.add_argument('--start-run', metavar='RUN_TXT', help='the start from a shell host\'s run file')
    p.add_argument('--from', dest='first', type=int, default=0,
                   help='leave out prints of target cycles before this one')
    p.add_argument('--scope', default=None,
                   help='%%m: the target\'s own path (default: the design\'s top, as Verilator names it with the '
                        'design as top module; in a bench e.g. tb.target)')
    p.add_argument('--rename', action='append', default=[], metavar='REGEX=REPLACEMENT',
                   help='%%m: rewrite each instance path (e.g. \'g_(\\d+)=g[\\1]\' for a generate array)')
    p.add_argument('--lossy', action='store_true')
    p.add_argument('--text', action='store_true', help='the texts alone, as the RTL\'s simulator prints them')
    p.add_argument('--fd', default=None, metavar='FD',
                   help='only the prints to this descriptor: - for $display / $write (stdout), else $fwrite\'s, '
                        'in hex (80000002: stderr)')
    r = sub.add_parser('refgen')
    r.add_argument('--json', required=True)
    r.add_argument('--target', help='the unfolded target\'s instance in the bench (not with --vpi)')
    r.add_argument('-o', '--out', default='-')
    r.add_argument('--rename', action='append', default=[], metavar='REGEX=REPLACEMENT',
                   help='rewrite each reference path')
    r.add_argument('--rtl', action='store_true',
                   help='the target is the RTL (instance paths kept; --rename maps observer names to the RTL\'s)')
    r.add_argument('--vpi', action='store_true',
                   help='write the design\'s harness\'s +probe file instead (foldsim_replay.cpp, RTL mode: the '
                        'records read by name each cycle; names relative to its top, --rename maps the observers\' '
                        'names to the RTL\'s, e.g. foldsim_obs_tr[vf]__=foldsim_trc_ for a tap file\'s records)')
    r.add_argument('--records', help='--vpi: only these records (comma separated; e.g. a tap file\'s, whose nets '
                        'foldsim_trc_<record>[_<field>] the rename reaches, not those of attributes, which keep '
                        'their own names)')
    a = ap.parse_args()
    sim = json.load(open(a.json))
    prof = sim.get('profile')
    if not prof or not prof.get('traces'):
        sys.exit(f'{a.json}: no trace record (a simulator built with --profile from a design that marks them)')
    out = sys.stdout if a.out == '-' else open(a.out, 'w')
    if a.cmd == 'refgen':
        if a.vpi:
            recs = set(a.records.split(',')) if a.records else None
            if recs and recs - {t['record'] for t in prof['traces']}:
                sys.exit(f'foldsim_trace.py refgen: no record {", ".join(sorted(recs - {t["record"] for t in prof["traces"]}))}')
            out.write(refgen_vpi(prof, [r.split('=', 1) for r in a.rename], recs))
            return
        if not a.target:
            sys.exit('foldsim_trace.py refgen: --target (or --vpi)')
        out.write(refgen(prof, a.target, [r.split('=', 1) for r in a.rename], a.rtl))
        return
    if a.cmd == 'prints':
        if a.start_run:
            a.start = max(0, int(open(a.start_run).read().split()[4]))
        scope = a.scope if a.scope is not None else sim.get('top', '')
        recs = [r for r in prints(prof, read_words(a.stream), a.start, a.lossy, scope,
                                  [x.split('=', 1) for x in a.rename])
                if (a.fd is None or r[6] == a.fd.lower().lstrip('0x') or r[6] == a.fd)
                and (isinstance(r[0], str) or r[0] >= a.first)]
        if a.text:
            out.write(''.join(r[7] for r in recs))
        else:
            out.write('target_cycle,instance,path,task,fd,text\n')
            for r in recs:
                out.write(f'{r[0]},{r[3]},{r[4]},{r[5]},{r[6]},{r[7]!r}\n')
        return
    if a.start_run:
        a.start = max(0, int(open(a.start_run).read().split()[4]))
    lines = [line(*rec) for rec in decode(prof, read_words(a.stream), a.start, a.lossy)
             if isinstance(rec[0], str) or rec[0] >= a.first]
    if a.sort:
        lines.sort()
    else:
        out.write('target_cycle,class,copy,instance,path,record,fields\n')
    out.write('\n'.join(lines) + ('\n' if lines else ''))


if __name__ == '__main__':
    main()
