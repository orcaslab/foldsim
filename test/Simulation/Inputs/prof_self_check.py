# The self-profile of a decoded profile (CSV; II: a number, or the schedule report that names it): every record's
# causes sum to its host cycles, and its busy host cycles are II a frame. C15 v2, with --json <foldsim_sim.json>: busy
# is the frames times the frame, and each copy's derived host cycles (state, ready, ii_limited, fill, stopped) sum to
# the host cycles; with --ref <self_ref.txt> (prof_self_ref.py's bench), at every record the counters equal the
# simulator's own signals counted (busy, idle positions, bubble, memory, trace) and each copy's derived state passes
# equal its state control's count, at one lead for all.
import csv, json, re, sys
args = sys.argv[1:]
opt = {}
pos = []
while args:
    a = args.pop(0)
    if a in ('--json', '--ref'):
        opt[a] = args.pop(0)
    else:
        pos.append(a)
rows, copies = {}, {}
for r in csv.DictReader(open(pos[0])):
    if r['kind'] != 'self':
        continue
    t, v = int(r['target_cycle']), int(r['value'])
    if r['class'] == '(simulator)':
        rows.setdefault(t, {})[r['label']] = v
    else:
        copies.setdefault(t, {}).setdefault(r['copy'], {})[r['label']] = v
ii = int(pos[1]) if pos[1].isdigit() else int(re.search(r'II = (\d+)', open(pos[1]).read()).group(1))
me = json.load(open(opt['--json']))['profile']['self'] if '--json' in opt else None
frame = {c['name']: c['frame'] for c in me['configs']} if me else {}
bad, why = 0, []
causes = lambda v: sum(x for k, x in v.items() if k != 'host_cycles')
for t, v in sorted(rows.items()):
    if causes(v) != v['host_cycles']:
        bad += 1; why.append(f'T {t}: causes {causes(v)} != host cycles {v["host_cycles"]}')
    if v['busy'] != (frame.get('-', ii) if me else ii) * t:
        bad += 1; why.append(f'T {t}: busy {v["busy"]} != frame x T')
    for name, c in copies.get(t, {}).items():
        s = c['state'] + c['ready'] + c['ii_limited'] + c.get('fill', 0) + c['stopped']
        if s != v['host_cycles'] or c['stopped'] != v['host_cycles'] - v['busy']:
            bad += 1; why.append(f'T {t}: copy {name}: {c} does not close on host cycles {v["host_cycles"]}')
note = ''
if '--ref' in opt:
    G, C = {}, {}
    for line in open(opt['--ref']):
        p = line.split()
        if p[0] == 'G':
            G[int(p[1])] = list(map(int, p[2:]))
        elif p[0] == 'C':
            C.setdefault(int(p[1]), {})[p[2]] = list(map(int, p[3:]))
    seen = 0
    v_busy = {t: v['busy'] for t, v in rows.items()}
    for t, v in sorted(rows.items()):
        g = G.get(t)
        if g is None:
            bad += 1; why.append(f'T {t}: no reference'); continue
        seen += 1
        mine = [v['busy'], v['wait_input'] + v['wait_output'] + v['idle'], v['bubble'], v.get('memory', 0),
                v.get('trace', 0)]
        if mine != g:
            bad += 1; why.append(f'T {t}: busy, idle positions, bubble, memory, trace {mine} != reference {g}')
    leads = set(range(16))
    for t, cs in copies.items():
        for name, c in cs.items():
            ref = C.get(t, {}).get(name)
            if ref is None:
                continue
            leads &= {k for k in range(16) if ref[k] == c['state']}
    if not leads:
        bad += 1; why.append('no one lead of the state controls matches every copy at every record')
    note = f'; reference at {seen} records, copies at lead {min(leads) if leads else "-"}'
t, v = max(rows.items())
print(len(rows), 'records; last T', t, v, 'closure+busy==II*T', 'OK' if not bad else 'FAIL', note)
for w in why[:10]:
    print('  ', w)
