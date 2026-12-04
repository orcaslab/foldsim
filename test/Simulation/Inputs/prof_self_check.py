# The self-profile of a decoded profile (CSV; II: a number, or the schedule report that names it): every record's
# causes sum to its host cycles, and its busy host cycles are II a frame. C15 v2, with --json <foldsim_sim.json>: busy
# is the frames of each configuration times its frame, and each copy's derived host cycles (state, ready, absent,
# ii_limited, stopped) sum to the host cycles; with --ref <self_ref.txt> (prof_self_ref.py's bench), at every record
# the counters equal the simulator's own signals counted (busy, idle positions, bubble, memory, trace) and each
# copy's derived state passes equal its state control's count, at one lead for all. FOLDSCOUT_MULTISCHED (the
# JSON's self.schedules): II is the run's schedule's frame (a run is of one schedule); --config NAME: a run of one
# configuration, the JSON's of that name, whose frame its busy host cycles are T times.
import csv, json, re, sys
args = sys.argv[1:]
opt = {}
pos = []
while args:
    a = args.pop(0)
    if a in ('--json', '--ref', '--config'):
        opt[a] = args.pop(0)
    else:
        pos.append(a)
rows, copies, per = {}, {}, {}
for r in csv.DictReader(open(pos[0])):
    if r['kind'] != 'self':
        continue
    t, v = int(r['target_cycle']), int(r['value'])
    if r['class'] == '(simulator)':
        (rows if r['config'] == '-' else per.setdefault(r['config'], {})).setdefault(t, {})[r['label']] = v
    elif r['config'] == '-':
        copies.setdefault(t, {}).setdefault(r['copy'], {})[r['label']] = v
ii = int(pos[1]) if pos[1].isdigit() else int(re.search(r'II = (\d+)', open(pos[1]).read()).group(1))
me = json.load(open(opt['--json']))['profile']['self'] if '--json' in opt else None
# (FOLDSCOUT_MULTISCHED: every schedule's configurations, each named with its schedule; a run of one configuration
# is checked against II, the run's schedule's frame.)
frame = {c['name']: c['frame'] for c in (me['configs'] if 'configs' in me else
                                         [c for s in me['schedules'] for c in s['configs']])} if me else {}
bad, why = 0, []
if '--config' in opt and opt['--config'] not in frame:
    sys.exit(f'--config {opt["--config"]}: no configuration of that name in the JSON ({", ".join(frame)})')
causes = lambda v: sum(x for k, x in v.items() if k not in ('host_cycles', 'changes'))
for t, v in sorted(rows.items()):
    if causes(v) != v['host_cycles']:
        bad += 1; why.append(f'T {t}: causes {causes(v)} != host cycles {v["host_cycles"]}')
    if not per and v['busy'] != (frame.get(opt.get('--config', '-'), ii) if me else ii) * t:
        bad += 1; why.append(f'T {t}: busy {v["busy"]} != frame x T')
    for name, c in copies.get(t, {}).items():
        s = c['state'] + c['ready'] + c['absent'] + c['ii_limited'] + c.get('foreign', 0) + c.get('fill', 0) + \
            c['stopped']
        if s != v['host_cycles'] or c['stopped'] != v['host_cycles'] - v['busy']:
            bad += 1; why.append(f'T {t}: copy {name}: {c} does not close on host cycles {v["host_cycles"]}')
if per:
    # Each configuration's busy host cycles are its frames times its frame; together, the record's busy.
    for name, recs in per.items():
        for t, v in recs.items():
            if v['busy'] != frame[name] * t:
                bad += 1; why.append(f'{name}: {t} frames: busy {v["busy"]} != {frame[name]} x {t}')
    last = {name: max(recs.items()) for name, recs in per.items()}
    t, v = max(rows.items())
    for f in ('host_cycles', 'busy'):
        if sum(x[1].get(f, 0) for x in last.values()) != v[f]:
            bad += 1; why.append(f'the configurations\' {f} do not sum to the last record\'s')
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
            # (FOLDSCOUT_MULTISCHED: a copy the run's schedule has none of is foreign throughout -- its controls,
            # if the union drives them, are another schedule's, on no instance of the run's target -- so it is no
            # state pass of the run's and is not compared; its partition is checked above.)
            if c.get('foreign', 0):
                if c['state'] or c['ready'] or c['absent'] or c['ii_limited'] or c['foreign'] != v_busy[t]:
                    bad += 1; why.append(f'T {t}: foreign copy {name}: {c}')
                continue
            leads &= {k for k in range(16) if ref[k] == c['state']}
    if not leads:
        bad += 1; why.append('no one lead of the state controls matches every copy at every record')
    note = f'; reference at {seen} records, copies at lead {min(leads) if leads else "-"}'
t, v = max(rows.items())
print(len(rows), 'records; last T', t, v, 'closure+busy==II*T', 'OK' if not bad else 'FAIL', note)
for w in why[:10]:
    print('  ', w)
