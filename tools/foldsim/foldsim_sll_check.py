#!/usr/bin/env python3
"""foldsim_sll_check.py <gen dir> [--log <driver log>] [--slr-region v80|<json>] [--copy-cap SLR]
                       [--resources netlist|schedule] [--models <models.mlir> [--fold-options <options>]]
                       [--foldsim-opt <bin>] [--out <dir>] [--json <file>]

Whether an existing netlist places over the region's SLRs, and the SLLs each SLR boundary takes, without
regenerating it.

Each class copy's resources are counted on the generated netlist itself (`--resources netlist`, the default; the
check REFUSES without the generation's foldsim_sim.mlir, since the schedule's estimates miss stage registers, read
buffers and the simulator level and said "fits" where placement failed): its LUTs, LUTRAM LUTs, flip-flops,
URAM288 and RAMB36 (foldsim_cost over the copy's module `<copy>_static` and the stores and page RAMs below it; a
memory's RAM by its ram_style, as Vivado builds it: URAM288 by 72-bit columns of 4,096 rows, RAMB36 by
foldsim_cost.mem_cost), LUTs and flops scaled to synthesized ones (the region's netlist_lut_scale /
netlist_ff_scale) and then to placed ones (placed_per_synthesized: the kernel beside the simulator and the placer's
replication), and the simulator level's link memories and registers counted with the copy whose output they hold
(placed at the producer). `--resources schedule` gives an estimate from the class estimates of the generation's
models and its schedule (foldsim_degree.copy_sites), never a verdict.

The generation's fold is run again schedule-only (the `+ ... foldsim-opt <flat.mlir> ... --pass-pipeline=...` line
of the generation log, <gen dir>.gen.log by default; or `--models` and `--fold-options`): its II must be the
netlist's (an older or newer compiler checks another netlist: REFUSE). Then, in order:
  1. every copy fits whole, in each resource, the `--copy-cap` SLR's capacity times the region's margin (SLR a
     name, `smallest`, `largest`, `any` (the default: some SLR) or `none`; r16c, 11-07, a slice copy of 517 URAM
     against SLRs of 496 / 511 / 204 and 713k placed LUTs, failed partitioning at 23,987 SLLs);
  2. the design within the region at the placer's fill (the region's placement model: `fill` of each logic
     resource, LUTs, LUTRAM and flops; memories at their whole counts, their primitives placed apart);
  3. an assignment of whole copies to the SLRs, each within its fill (fold-static sll-estimate over the copies'
     LUT sites and, as further resources, their LUTRAM, flops, URAM and RAMB36); where there is none, the largest
     copies by logic (at most cut_copies) are left out, the others assigned within the SLRs' balanced share (the
     placer balances the SLRs' fill), and each left-out copy fills its SLR's room and levels the next SLRs' fill:
     the placer cuts it;
  4. each boundary's SLLs as placed (the placement model, fit on placed builds): the link wires between the two
     sides (sll_per_link_bit), each cut copy's own cut by Rent's rule over its smaller side (rent_t x placed
     LUTs^rent_p), and the simulator level and kernel (other_slls, sll_per_vmem_bit x the netlist's virtual memory
     port bits); past the boundary's SLLs a refusal, past the budget (sll_per_boundary x sll_margin) or with a copy
     cut a warning.

Exits 0 (OK, or WARN), 1 if a check refuses, 2 on error. Report in <out>/sll.txt (the estimate) and on stdout;
`--json` writes the copies' resources, the wires between them, the assignment, each copy's shares of the SLRs, the
copies that fit no SLR whole (`over`), the cut ones (`cuts`) and each SLR's capacity (`caps`, logic times `margin`).
--slr-policy guide (the default since 11-08 evening): a copy past every SLR (with the default --copy-cap any) is not
a refusal but a cut copy (step 3), its SLLs projected: a straddle is a WARN or OK with the copy in `cuts`, a guide
(the driver and fit_gate.sh print it with the suggested assignment), never a refusal; the region's fill, the
memories and the SLLs past a boundary still refuse. --slr-policy strict: the 11-08 hard rule (a copy past every SLR
refuses; the driver's --slr-policy strict and fit_gate.sh FIT_SLR_POLICY=strict fail on any cut).
"""
import argparse, json, math, os, re, shlex, subprocess, sys
from collections import defaultdict
from itertools import permutations, takewhile

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import foldsim_cost  # noqa: E402
import foldsim_degree  # noqa: E402

RESOURCES = ('lut', 'lutram', 'ff', 'uram', 'bram')
# The logic: what a copy placed whole keeps in one SLR (its memory primitives, on narrow ports, go apart).
LOGIC = ('lut', 'lutram', 'ff')
# A Versal CLB: 8 LUT6 and 16 flip-flops.
FFS_PER_LUT = 2
URAM_DEPTH, URAM_WIDTH = 4096, 72


def split_top(pipeline):
    """The top-level passes of builtin.module(...), braces and parentheses respected."""
    body = pipeline[pipeline.index('(') + 1:pipeline.rindex(')')]
    parts, depth, cur = [], 0, ''
    for ch in body:
        if ch in '({':
            depth += 1
        elif ch in ')}':
            depth -= 1
        if ch == ',' and depth == 0:
            parts.append(cur)
            cur = ''
        else:
            cur += ch
    parts.append(cur)
    return parts


def mem_ram(rec):
    """(URAM288, RAMB36) of a foldsim_cost memory record as Vivado builds it: a
    ram_style ultra memory in 72-bit columns of 4,096 rows (Vivado puts a
    small one in a whole URAM too), else foldsim_cost.mem_parts's block RAM (its cheapest aspect ratio)."""
    _, d, w, r, wr, rl, st, mk, *_ = rec
    if st == 'ultra':
        # A read port beyond the first is a copy (foldsim_storage.kind_cost); a deep one without its cascade_height
        # at Vivado's default build (foldsim_cost.uram_count).
        return foldsim_cost.uram_count(d, w, r, wr, mk, rec[9] if len(rec) > 9 else None), 0.0
    return 0.0, foldsim_cost.mem_parts(d, w, r, rl, st, mk)[2]


def add_memory(acc, rec):
    """A memory's URAM288, RAMB36 and distributed RAM LUTs (in `lut` and in
    `lutram`: a LUTRAM LUT takes a SLICEM's, of which an SLR has a share)."""
    u, b = mem_ram(rec)
    _, d, w, r, wr, rl, st, mk, *_ = rec
    # (Its read select and write enables are logic: LUTs, not LUTRAM sites.)
    lr, lg, _ = foldsim_cost.mem_parts(d, w, r, rl, st, mk) if st != 'ultra' else (0.0, 0.0, 0.0)
    acc['uram'] += u
    acc['bram'] += b
    acc['lut'] += lr + lg
    acc['lutram'] += lr
    # The bits its ports carry (a feature of the copy's own wiring).
    acc['port_bits'] = acc.get('port_bits', 0) + w * (r + wr)


def new_acc():
    return dict(lut=0.0, lutram=0.0, ff=0.0, uram=0.0, bram=0.0)


def subtree(mods, name, stop, acc):
    """A module's LUTs (logic, black boxes, distributed RAM), flops and RAM with
    its children, but not the `stop` modules (other copies)."""
    m = mods[name]
    acc['lut'] += sum(m.lut.values())
    acc['ff'] += m.ff
    acc['bram'] += m.bram
    for rec in m.mems:
        add_memory(acc, rec)
    for child, _ in m.insts:
        if child in stop:
            continue
        base = child.split('__')[0]
        if child in foldsim_cost.BLACKBOX or base in foldsim_cost.BLACKBOX:
            l, f, _ = foldsim_cost.BLACKBOX.get(child, foldsim_cost.BLACKBOX.get(base))
            acc['lut'] += l
            acc['ff'] += f
        elif child in mods:
            subtree(mods, child, stop, acc)
    return acc


def level_registers(sim, modules):
    """(module, name, bits) of each register of the simulator's level modules
    (@foldsim_sim and its SLR group modules)."""
    cur = None
    for line in open(sim):
        t = line.strip()
        if t.startswith('hw.module'):
            m = re.match(r'hw\.module(?:\s+private)?\s+@([\w$.]+)\(', t)
            cur = m.group(1) if m and m.group(1) in modules else None
            continue
        if cur and ' = seq.' in t:
            lhs, rhs = t.split(' = ', 1)
            if rhs.split()[0] in foldsim_cost.REGS:
                yield cur, lhs.strip().lstrip('%'), foldsim_cost.width(foldsim_cost.result_type(rhs))


def synthesized(path):
    """{copy instance: {lut, lutram, ff}} of a Vivado hierarchical utilization
    report (report_utilization -hierarchical) of a synthesis of the netlist:
    each `<copy>_copy` instance's Total LUTs, LUTRAMs (+ SRLs) and FFs."""
    out = {}
    for line in open(path):
        cells = [c.strip() for c in line.split('|')]
        if len(cells) < 12 or cells[1].startswith('('):
            continue
        off = 3 if re.match(r'\d', cells[3]) else 5
        nums = [int(re.match(r'(\d+)', c).group(1)) if re.match(r'\d+', c) else None for c in cells[off:off + 5]]
        if nums[0] is None or not cells[1].endswith('_copy'):
            continue
        out.setdefault(cells[1][:-len('_copy')], dict(lut=nums[0], lutram=nums[2] + (nums[3] or 0), ff=nums[4]))
    return out


def netlist_resources(sim, copies, region, synthesis=None):
    """{copy: {lut, lutram, ff, uram, bram}} of a generated simulator (`sim`,
    its foldsim_sim.mlir) for the schedule's `copies`, scaled to placed ones:
    the netlist count (foldsim_cost) times the region's netlist_*_scale
    (synthesized per counted) and placed_per_synthesized; the links read into
    a copy charged to it; the simulator level's rest and the region's kernel
    in '__top__'. With `synthesis` (a hierarchical utilization report of a
    synthesis of this netlist), each copy's own LUTs, LUTRAM and flops are
    the synthesized ones, and the copies it lacks take the measured ones'
    synthesized / counted ratio (a calibration per design)."""
    mods, _ = foldsim_cost.parse(sim, count=True)
    PARSED['mods'] = mods
    statics = {f'{c}_static' for c in copies if f'{c}_static' in mods}
    own, link = {}, {c: new_acc() for c in copies}
    for c in copies:
        acc = new_acc()
        if f'{c}_static' in mods:
            subtree(mods, f'{c}_static', statics - {f'{c}_static'}, acc)
            acc['io_bits'] = mods[f'{c}_static'].ins + mods[f'{c}_static'].outs
        own[c] = acc
    rest = new_acc()
    # An SLR group module's own logic, memories and registers (foldsim_sim_slr<g>: its links' selects, sequencers,
    # crossing registers, rings; the floorplan pins it with its group, foldsim_slr<g>): that group's, not the level's.
    glue = {}

    def rest_of(lv):
        g = re.fullmatch(r'foldsim_sim_slr(\d+)', lv)
        return glue.setdefault(int(g.group(1)), new_acc()) if g else rest
    # The simulator's level: @foldsim_sim and the SLR group modules under it.
    level = [m for m in ['foldsim_sim'] + [ch for ch, _ in mods['foldsim_sim'].insts
                                            if ch in mods and ch not in statics]] if 'foldsim_sim' in mods else []
    # (--physical-domains: the domain modules, foldsim_sim_dom_<class>, nested in the level and the SLR groups' modules,
    # are the level's too: their links charged to their readers, their controls the level's rest, as without them.)
    for lv in level:
        level += [ch for ch, _ in mods[lv].insts if ch.startswith('foldsim_sim_dom_') and ch in mods and ch not in level]
    names = sorted(copies, key=len, reverse=True)

    def owner(n):
        # A link memory or register `<producer>_<port>_to_<reader>_<port>` is
        # placed with its reader (the compiler puts the links read into an SLR
        # group in that group: b4e's opt checkpoint, 11-07, its group 0 670,951
        # LUTs against 498,646 counted with the links at their producers);
        # without a reader in its name, with its producer.
        return next((c for c in names if f'_to_{c}_' in n or n.endswith(f'_to_{c}')), None) or \
            next((c for c in names if n.startswith(c + '_')), None)
    # The level's array reads: not as foldsim_cost.parse prices them (a select of every entry: r16c, 2.23M LUTs
    # counted as array_get against a whole level of 129k synthesized), but on what each array is built of
    # (foldsim_cost.array_reads, as foldsim_fitdb.count; FOLDSIM_COST_LEVEL_ARRAY_READS=0: left out, as before).
    reads = foldsim_cost.array_reads(sim, level) \
        if os.environ.get('FOLDSIM_COST_LEVEL_ARRAY_READS', '1') != '0' else {}
    for lv in level:
        m = mods[lv]
        here = rest_of(lv)
        here['lut'] += float(os.environ.get('FOLDSIM_COST_LEVEL_SCALE', foldsim_cost.LEVEL_LOGIC_SYNTH)) * \
            sum(v for k, v in m.lut.items() if k != 'array_get') + reads.get(lv, (0.0, {}))[0]
        # (foldsim-table-roms' block ROMs: their RAMB36.)
        here['bram'] += reads.get(lv, (0.0, {}))[1].get('rom_bram', 0.0)
        for rec in m.mems:
            o = owner(rec[0])
            add_memory(link[o] if o else here, rec)
        for child, _ in m.insts:
            if child not in statics and child not in level and child in mods:
                subtree(mods, child, statics, here)
    for lv, reg, w in level_registers(sim, set(level)):
        o = owner(reg)
        (link[o] if o else rest_of(lv))['ff'] += w
    ls, fs = region.get('netlist_lut_scale', 1.0), region.get('netlist_ff_scale', 1.0)
    lr = region.get('netlist_lutram_scale', ls)
    pl = region.get('placed_per_synthesized', {})
    syn = synthesized(synthesis) if synthesis else {}
    measured = [c for c in copies if c in syn]
    ratio = {r: (sum(syn[c][r] for c in measured) / max(1e-9, sum(own[c][r] for c in measured))) if measured else None
             for r in ('lut', 'lutram', 'ff')}

    # The residual synthesized-per-counted scales by part (`netlist_scales`: `copy` for a class copy's own module,
    # `level` for the simulator level and its links; logic, LUTRAM and flops apart), where the region has them; else
    # the flat netlist_*_scale.
    parts = region.get('netlist_scales')

    def scale(v, sy=None, part=None):
        if parts and not sy and not syn:
            p = parts[part]
            logic = v['lut'] - v['lutram']
            v['lut'] = (logic * p['logic'] + v['lutram'] * p['lutram']) * pl.get('lut', 1.0)
            v['lutram'] = v['lutram'] * p['lutram'] * pl.get('lutram', 1.0)
            v['ff'] = v['ff'] * p['ff'] * pl.get('ff', 1.0)
            return
        for r, f in (('lut', ls), ('lutram', lr), ('ff', fs)):
            v[r] = (sy[r] if sy else v[r] * (ratio[r] if syn and ratio[r] else f)) * pl.get(r, 1.0)
    out = {}
    for c in copies:
        scale(own[c], syn.get(c), 'copy')
        scale(link[c], part='level')
        out[c] = {r: own[c][r] + link[c][r] for r in RESOURCES}
        out[c]['io_bits'] = own[c].get('io_bits', 0)
        out[c]['port_bits'] = own[c].get('port_bits', 0) + link[c].get('port_bits', 0)
    scale(rest, part='level')
    for x in glue.values():
        scale(x, part='level')
    # The kernel beside the simulator (its memory endpoints, virtual memory
    # controllers, host interface): not in the netlist, placed with it.
    kr = kernel_resources(os.path.dirname(os.path.abspath(sim)), region)
    for g, x in (kr.get('s28') or {}).items():
        # (Each S28 group's region controller and units with the group's domain root, placed in its SLR; the
        # level's spread where the root is no copy here.)
        tgt = out.get(x['root']) if x['root'] in out else rest
        for r in ('lut', 'lutram', 'bram'):
            tgt[r] = tgt.get(r, 0.0) + x[r] * (pl.get(r, 1.0) if r != 'bram' else 1.0)
    placed = {r: 0.0 for r in RESOURCES}
    for r in ('lut', 'lutram', 'ff', 'bram', 'uram'):
        placed[r] = kr.get(r, 0.0) * (pl.get(r, 1.0) if r in ('lut', 'lutram', 'ff') else 1.0)
        rest[r] = rest.get(r, 0.0) + placed[r]
    KERNEL['last'] = kr
    KERNEL['placed'] = placed
    ep = kr.get('endpoint')
    KERNEL['endpoint'] = dict({r: 0.0 for r in RESOURCES}, lut=ep['lut'] * pl.get('lut', 1.0), bram=ep['bram']) \
        if ep else None
    out['__top__'] = rest
    GLUE.clear()
    GLUE.update(glue)
    return out


KERNEL = {}
# The last netlist_resources' SLR group modules' own parts, {group: resources} (placed with their groups).
GLUE = {}


def ctl_scaled(path, k):
    """The netlist's controllers (foldsim_degree.read_built: foldsim_storage.ctl_cost) at the kernel fit's
    synthesized scales: `ctl_lut_scale` by kind (vmem of one memory, vmem_group of several, engine; a static
    port `vport`, else engine's) for logic and LUTRAM, `ctl_bram_scale` for RAMB36."""
    j = json.load(open(path))
    sizes = [g.get('size') or len(g.get('members', [])) or 1 for g in j['vmem_groups']] if j.get('vmem_groups') \
        else [1] * len(j.get('vmem', []))
    sizes += [1] * len(j.get('vports') or [])   # (static ports: read_built lists them last; scale `vport`, else engine's)
    sc = k['ctl_lut_scale']
    out = []
    built = foldsim_degree.read_built(path)['controllers']
    if j.get('s28'):
        # (S28's units are priced as measured placed (foldsim_degree.S28_*): no synthesized scale.)
        return [dict(c) for c in built]
    # (Fixed engines, after the static ports: their own measured synthesized cost, no scale.)
    out += [dict(c) for c in built[len(sizes):] if c['kind'] == 'vengine']
    for c, n in zip(built, sizes):
        key = c['kind'] if c['kind'] in ('engine', 'vport') else ('vmem_group' if n > 1 else 'vmem')
        if key == 'vport' and isinstance(sc, dict) and 'vport' not in sc:
            key = 'engine'
        f = sc.get(key, sc.get('vmem', 1.0)) if isinstance(sc, dict) else sc
        out.append(dict(c, logic=c['logic'] * f, lutram=c['lutram'] * f, bram=c['bram'] * k.get('ctl_bram_scale', 1.0)))
    return out


def kernel_resources(gdir, region):
    """The kernel beside a netlist's simulator, synthesized: {lut, lutram, ff, bram, parts}. With the region's
    `kernel` fit (11-11: `ctl_lut_scale` present): a fixed residue (host control, `base_lut`), the memory
    endpoints (one folded endpoint, `mem_fold_lut`, where the netlist folds its memory port bundles, else
    `mem_port_lut` a m_axi_mem_<k> port) and the netlist's own virtual-memory controllers
    (foldsim_degree.read_built -> foldsim_storage.ctl_cost, LUT x `ctl_lut_scale`, RAMB36 x `ctl_bram_scale`). Without
    it, the region's flat `lut` / `ff` (the 11-07 term, which held the calibration builds' own controllers)."""
    k = region.get('kernel', {})
    if 'ctl_lut_scale' not in k:
        return dict(lut=k.get('lut', 0.0), lutram=0.0, ff=k.get('ff', 0.0), bram=0.0, parts={'flat': k.get('lut', 0.0)})
    path = os.path.join(gdir, 'foldsim_sim.json')
    j = json.load(open(path)) if os.path.exists(path) else {}
    fold_bram = 0.0
    if j.get('port_bundles'):
        # A per-way fit (11-14: e4b, e8h, g16i1p1 at 4 / 8 / 16 ways): base + a way each.
        ways = (j['port_bundles'] or {}).get('count', 0) if isinstance(j['port_bundles'], dict) else 0
        if 'mem_fold_lut_per_way' in k and ways:
            mem = k['mem_fold_lut_base'] + k['mem_fold_lut_per_way'] * ways
            fold_bram = k.get('mem_fold_bram', 0.0) + k.get('mem_fold_bram_per_way', 0.0) * ways
            mem_what = f'folded memory endpoint ({ways} ways)'
        else:
            mem = k['mem_fold_lut']
            mem_what = 'folded memory endpoint'
    else:
        ports = {m.group(1) for m in (re.match(r'(m_axi_mem_\d+)_', p.get('name', '')) for p in j.get('ports', [])) if m}
        mem = k['mem_port_lut'] * len(ports)
        mem_what = f'{len(ports)} memory port endpoints'
    ctl = ctl_scaled(path, k) if j else []
    # S28 (--vmem-controller s28): the region controllers and the simulator's units sit in their region's group, not
    # beside the level: apart (`s28`, by group), each group's added to its domain root's copy by the caller.
    s28 = {}
    if j.get('s28'):
        roots = {r['group']: (r['inputs'][0]['root'] if r['inputs'] else None) for r in j['s28']['regions']}
        for c in ctl:
            x = s28.setdefault(c['group'], dict(root=roots.get(c['group']), lut=0.0, lutram=0.0, bram=0.0))
            x['lut'] += c['logic'] + c['lutram']
            x['lutram'] += c['lutram']
            x['bram'] += c['bram']
        ctl = []
    cl = sum(c['logic'] for c in ctl)
    cr = sum(c['lutram'] for c in ctl)
    cb = sum(c['bram'] for c in ctl)
    # The fixed engines' own flops and URAM (measured; the other controllers' flops are in the fit's flat `ff`).
    cf = sum(c.get('ff', 0.0) for c in ctl if c['kind'] == 'vengine')
    cu = sum(c.get('uram', 0.0) for c in ctl if c['kind'] == 'vengine')
    return dict(lut=k['base_lut'] + mem + cl + cr, lutram=cr, ff=k.get('ff', 0.0) + cf, bram=cb + fold_bram, uram=cu,
                s28=s28, endpoint=dict(lut=mem, bram=fold_bram) if j.get('port_bundles') else None,
                parts=dict({'base': k['base_lut'], mem_what: mem, f'{len(ctl)} controllers': cl + cr,
                            'controller RAMB36': cb}, **({'endpoint RAMB36': fold_bram} if fold_bram else {}),
                           **({'engine URAM': cu} if cu else {}),
                           **({f'S28 group {g} (with {x["root"]})': x['lut'] for g, x in s28.items()})))


PARSED = {}


def split_copies(sim, gdir, res, names):
    """Copies split over SLRs by foldsim-slr-split (`<copy>_static_p<k>` parts, instances
    `fs_split_<copy>_static_p<k>`, each assigned to an SLR in <gen>/foldsim_floorplan.tcl): {copy: {'slr': [SLR index
    per part], 'frac': {resource: [share per part]}, 'cross': [(part, part, bits)]}}. A part's share of each resource
    is its subtree's share of the copy's netlist count (the copy's resources as counted: its links and scales kept);
    the crossing bits are the part instances' inputs from another part (each crossing a register to a register, one
    SLL a bit per boundary between their SLRs)."""
    mods = PARSED.get("mods") or foldsim_cost.parse(sim, count=True)[0]
    fp = os.path.join(gdir, 'foldsim_floorplan.tcl')
    where = {}
    if os.path.exists(fp):
        for m in re.finditer(r'get_cells -quiet -hierarchical (fs_split_\S+)\]\s*\n.*?USER_SLR_ASSIGNMENT (\S+) ',
                             open(fp).read()):
            where[m.group(1)] = m.group(2)
    out = {}
    for c in res:
        parts = sorted((int(m.group(1)), n) for n in mods for m in [re.fullmatch(re.escape(c) + r'_static_p(\d+)', n)]
                       if m)
        if not parts:
            continue
        slr = []
        for k, n in parts:
            s = where.get(f'fs_split_{n}')
            if s not in names:
                sys.exit(f'{c} is split but its part {n} has no SLR in {fp}')
            slr.append(names.index(s))
        accs = [subtree(mods, n, set(), new_acc()) for _, n in parts]
        frac = {r: [x[r] / max(1e-9, sum(y[r] for y in accs)) if sum(y[r] for y in accs) else 1.0 / len(accs)
                    for x in accs] for r in RESOURCES}
        cross = defaultdict(int)
        text = ''.join(line for line in open(sim) if 'hw.instance "fs_split_' + c + '_static_p' in line)
        for line in text.splitlines():
            k = int(re.search(r'hw\.instance "fs_split_' + re.escape(c) + r'_static_p(\d+)"', line).group(1))
            for j, t in re.findall(r'%fs_split_' + re.escape(c) + r'_static_p(\d+)\.[\w.$-]+: ([^,)]+)', line):
                cross[(int(j), k)] += foldsim_cost.width(t)
        # Each part's share of the copy's inputs and outputs (the links it reads and writes).
        io_in, io_out = [0] * len(parts), [0] * len(parts)
        for line in text.splitlines():
            k = int(re.search(r'hw\.instance "fs_split_' + re.escape(c) + r'_static_p(\d+)"', line).group(1))
            for name, t in re.findall(r'(%[\w.$-]+): ([^,)]+)', line.split(') -> ')[0]):
                if not name.startswith('%fs_split_') and not t.startswith('!seq.clock'):
                    io_in[k] += foldsim_cost.width(t)
        body = re.search(r'hw\.module @' + re.escape(c) + r'_static\(.*?\n(.*?)\n\s*hw\.output ([^\n]*)', open(sim).read(), re.S)
        if body:
            for k2 in re.findall(r'%fs_split_' + re.escape(c) + r'_static_p(\d+)\.', body.group(2).split(' : ')[0]):
                io_out[int(k2)] += 1
        norm = lambda v: [x / sum(v) if sum(v) else 1.0 / len(v) for x in v]
        frac['in'], frac['out'] = norm(io_in), norm(io_out)
        out[c] = dict(slr=slr, frac=frac, cross=[(i, j, b) for (i, j), b in cross.items() if i != j],
                      parts=[n for _, n in parts])
    return out


def slr_caps(region):
    """Per SLR (in order), its capacity in each resource: LUTs and flops times
    the margin (logic placed whole must route), URAM and RAMB36 whole (a
    copy's RAM primitives, each on narrow ports, are placed where they fit:
    b4e's opc copy of 1,024 RAMB36, 98 % of SLR1's and past its margin,
    placed and routed, 11-07)."""
    m = region.get('margin', 1.0)
    return [dict(name=s['name'], lut=m * s['luts'], lutram=m * s.get('lutram_luts', s['luts']),
                 ff=m * FFS_PER_LUT * s['luts'], uram=s.get('uram', 0), bram=s.get('ramb36', 0))
            for s in region['slrs']]


def fmt(r, x):
    return f'{x:,.1f}' if r in ('uram', 'bram') else f'{x:,.0f}'


def lut_equivalent(res, caps):
    """A copy's binding resource in LUTs: each resource as the share of the
    region's it takes, times the region's LUTs."""
    tot = {r: sum(c[r] for c in caps) for r in RESOURCES}
    return max(res[r] / tot[r] * tot['lut'] for r in RESOURCES if tot[r])


def schedule_ii(text):
    m = re.search(r'II = (\d+)', text)
    return int(m.group(1)) if m else None


def full_capacities(region):
    """Per SLR (in order, the chain of the region), each resource whole."""
    return [dict(name=s['name'], lut=s['luts'], lutram=s.get('lutram_luts', s['luts']), ff=FFS_PER_LUT * s['luts'],
                 uram=s.get('uram', 0), bram=s.get('ramb36', 0)) for s in region['slrs']]


def spread(top, full, level_slr=None, kernel=None):
    """The simulator level's share of each SLR (spread over the region in
    proportion to each resource's capacity). With `level_slr` (the floorplan
    pins the level beside an SLR group: foldsim --slr-level), the level is
    that SLR's whole and only the kernel beside it (`kernel`, its placed part
    of `top`: not pinned) spreads."""
    tot = {r: sum(c[r] for c in full) for r in RESOURCES}
    if level_slr is None or level_slr not in [c['name'] for c in full]:
        return [{r: (top or {}).get(r, 0.0) * c[r] / tot[r] if tot[r] else 0.0 for r in RESOURCES} for c in full]
    k = kernel or {}
    lev = {r: max(0.0, (top or {}).get(r, 0.0) - k.get(r, 0.0)) for r in RESOURCES}
    return [{r: k.get(r, 0.0) * c[r] / tot[r] + (lev[r] if c['name'] == level_slr else 0.0) if tot[r] else 0.0
             for r in RESOURCES} for c in full]


def spread_pinned(top, full, level_slr=None, kernel=None, pin_slr=None, pin=None):
    """spread(), with `pin` (a part of the kernel, e.g. the folded memory endpoint, in `top` and `kernel`) whole in
    SLR `pin_slr` instead of spread."""
    if not pin or pin_slr is None or top is None:
        return spread(top, full, level_slr, kernel)
    top = {r: top.get(r, 0.0) - pin.get(r, 0.0) for r in RESOURCES}
    kernel = {r: (kernel or {}).get(r, 0.0) - pin.get(r, 0.0) for r in RESOURCES}
    out = spread(top, full, level_slr, kernel)
    i = [c['name'] for c in full].index(pin_slr)
    out[i] = {r: v + pin.get(r, 0.0) for r, v in out[i].items()}
    return out


def endpoint_slr(gdir, names):
    """The SLR the generation pins its folded memory endpoint to (foldsim --mem-endpoint-slr: FOLDSIM_MEM_ENDPOINT_SLR
    in foldsim_sim.vh; the flow pins the kernel's mem_fold_ep, its PC demux and their masters there), or None."""
    try:
        m = re.search(r'^`define FOLDSIM_MEM_ENDPOINT_SLR "SLR(\d+)"', open(os.path.join(gdir, 'foldsim_sim.vh')).read(), re.M)
    except OSError:
        return None
    return f'SLR{m.group(1)}' if m and f'SLR{m.group(1)}' in names else None


def endpoint_bits(gdir):
    """The folded memory port bundle's wires between the simulator and its endpoint (FOLDSIM_PORTS_REQ_W +
    FOLDSIM_PORTS_RSP_W), and the class that drives them (the top's model), or (0, None)."""
    try:
        vh = open(os.path.join(gdir, 'foldsim_sim.vh')).read()
        top = json.load(open(os.path.join(gdir, 'foldsim_sim.json'))).get('top')
    except (OSError, ValueError):
        return 0, None
    w = [int(x) for x in re.findall(r'^`define FOLDSIM_PORTS_(?:REQ|RSP)_W (\d+)', vh, re.M)]
    return sum(w), (f'{top}_model' if top else None)


def floorplan_level(path):
    """The SLR the floorplan pins the simulator level to (foldsim --slr-level: the sim's cells outside the
    foldsim_slr<g> groups, after `set sim [get_property PARENT $g]`), or None."""
    if not path or not os.path.exists(path):
        return None
    m = re.search(r'set sim \[get_property PARENT \$g\]\s*\n[^\n]*foldsim_slr[^\n]*\n[^\n]*USER_SLR_ASSIGNMENT (SLR\d+) \$c',
                  open(path).read())
    return m.group(1) if m else None


def distribute(res_l, room, home, use, full):
    """A copy's (`res_l`) share of each SLR, per resource: its `home` SLR
    up to its `room`, the rest over the SLRs next out (the nearer first),
    levelling their fill (`use` of `full`: the placer balances the SLRs) up to
    each one's room. {resource: [share per SLR]}, or None if some resource's
    room is short. A copy's memory primitives go apart where there is room,
    its logic as a whole (the `lut` shares, which cut it)."""
    n = len(room)
    out = {}
    for r in RESOURCES:
        need = res_l[r]
        if need <= 0:
            out[r] = [float(s == home) for s in range(n)]
            continue
        amt = [0.0] * n
        amt[home] = min(need, max(0.0, room[home][r]))
        left = need - amt[home]
        for d in range(1, n):
            ring = [s for s in range(n) if abs(s - home) == d and full[s][r] > 0]
            if left <= 1e-9 or not ring:
                continue
            # The fill level at which the ring takes `left` (or all its room).
            def take(level):
                return sum(min(max(0.0, room[s][r]), max(0.0, level * full[s][r] - use[s][r])) for s in ring)
            lo, hi = 0.0, 1.0 + max(use[s][r] / full[s][r] for s in ring) + max(
                max(0.0, room[s][r]) / full[s][r] for s in ring)
            if take(hi) <= left:
                level = hi
            else:
                for _ in range(60):
                    mid = (lo + hi) / 2
                    lo, hi = (mid, hi) if take(mid) < left else (lo, mid)
                level = hi
            for s in ring:
                amt[s] = min(max(0.0, room[s][r]), max(0.0, level * full[s][r] - use[s][r]))
            left = need - sum(amt)
        if left > 1e-6 * need:
            return None
        out[r] = [x / need for x in amt]
    return out


def vmem_bits(gdir):
    """The bits of the netlist's virtual memory ports (foldsim_sim.json: each
    port's read and write data, row and instance): its wiring to the kernel's
    memory controllers, which the placer puts apart from the copies."""
    path = os.path.join(gdir, 'foldsim_sim.json')
    if not os.path.exists(path):
        return 0
    return sum(2 * v['data_width'] + v['row_width'] + v['inst_width'] for v in json.load(open(path)).get('vmem', []))


def port_links(stext, wires=None):
    """{(producer class, reader class): bits} of the schedule's `A -> B: n links, m bits` lines: each link's bits
    once (its producer's output port), what crosses when the two sit in different SLRs. The fold writes those lines
    only for the links between SLR groups (--slr-groups); without groups, its sll estimate's `wires A B n` lines
    (`wires`: the same bits, each producer output's bits a reader class reads once, both ways of a pair summed)
    stand for them, so the link term is never silently empty."""
    out = {}
    for line in stext.split('\n'):
        m = re.match(r'\s+(\S+) -> (\S+): (\d+) links, (\d+) bits', line)
        if m:
            out[(m.group(1), m.group(2))] = int(m.group(4))
    if not out and wires:
        out = {(c, d): w for (c, d), w in wires.items() if w}
    return out


def link_slls(shares, links, b, splits=None):
    """Port-width link bits over boundary b: each link's bits times the chance its two ends sit on either side
    (a split copy's ends by its parts' shares of the copy's outputs and inputs)."""
    def low(c, end):
        if splits and c in splits:
            sp = splits[c]
            return sum(f for f, g in zip(sp['frac']['out' if end == 'p' else 'in'], sp['slr']) if g <= b)
        return sum(shares[c]['lut'][:b + 1])
    return sum(w * (low(p, 'p') * (1 - low(c, 'c')) + low(c, 'c') * (1 - low(p, 'p')))
               for (p, c), w in links.items() if p in shares and c in shares)


PLAN_OVER = []


def plan(res, splits, links, room, model, other):
    """The global SLR plan (--plan): every whole copy and every split part a node, each in one SLR within `room`
    (per SLR and resource), minimising the worst boundary's SLLs, then their sum: the links' port widths over the
    boundaries (sll_per_port_bit), the split parts' crossings (one SLL a bit) and `other` (the simulator level and
    kernel). Greedy by size, then single moves and swaps while they improve. {node: SLR index}, [SLLs a boundary]."""
    n = len(room)
    nodes = {}
    for c, x in res.items():
        if c in splits:
            for k, part in enumerate(splits[c]['parts']):
                nodes[(c, k)] = {r: x[r] * splits[c]['frac'][r][k] for r in RESOURCES}
        else:
            nodes[(c, None)] = dict(x)
    k_port = model.get('sll_per_port_bit', model.get('sll_per_link_bit', 0.01))

    def ends(c, end):
        """[(node, weight)] a class's link end goes to."""
        if c in splits:
            fr = splits[c]['frac']['out' if end == 'p' else 'in']
            return [((c, k), f) for k, f in enumerate(fr) if f]
        return [((c, None), 1.0)]
    pairs = []
    for (p, c), w in links.items():
        if p in res and c in res:
            for a, fa in ends(p, 'p'):
                for d, fd in ends(c, 'c'):
                    pairs.append((a, d, w * fa * fd * k_port))
    for c, sp in splits.items():
        for i, j, bits in sp['cross']:
            pairs.append(((c, i), (c, j), float(bits)))

    def slls(at):
        out = []
        for b in range(n - 1):
            out.append(other + sum(w for a, d, w in pairs if a in at and d in at and
                                   min(at[a], at[d]) <= b < max(at[a], at[d])))
        return out

    def over(at):
        """How far the assignment is past the caps (each resource's excess as a share of its cap), and whether a
        split copy's parts share an SLR."""
        use = [{r: 0.0 for r in RESOURCES} for _ in range(n)]
        for v, g in at.items():
            for r in RESOURCES:
                use[g][r] += nodes[v][r]
        # Logic within each SLR's cap; memories within the region's (a copy's block RAMs, each on narrow ports, go
        # apart where there is room, as the check's placement model has them).
        x = sum(max(0.0, use[g][r] - room[g][r]) / max(1.0, room[g][r]) for g in range(n) for r in LOGIC)
        x += sum(max(0.0, sum(u[r] for u in use) - sum(rm[r] for rm in room)) / max(1.0, sum(rm[r] for rm in room))
                 for r in ('uram', 'bram'))
        # A split copy's parts each in an SLR of its own (the split is for the copy that fits no SLR with the rest).
        for c, sp in splits.items():
            gs = [at[(c, k)] for k in range(len(sp['parts'])) if (c, k) in at]
            x += len(gs) - len(set(gs))
        return x

    def score(at):
        x = slls(at)
        return (round(over(at), 9), max(x) if x else 0.0, sum(x))
    at = {}
    order = sorted(nodes, key=lambda v: -max(nodes[v][r] / max(1e-9, max(rm[r] for rm in room)) for r in RESOURCES))
    for v in order:
        best = None
        for g in range(n):
            at[v] = g
            sc = score(at)
            if best is None or sc < best[0]:
                best = (sc, g)
        at[v] = best[1]
    improved = True
    while improved:
        improved = False
        cur = score(at)
        for v in list(nodes):
            for g in range(n):
                if g == at[v]:
                    continue
                old = at[v]
                at[v] = g
                sc = score(at)
                if sc < cur:
                    cur = sc
                    improved = True
                else:
                    at[v] = old
        for v in list(nodes):
            for u in list(nodes):
                if at[u] == at[v]:
                    continue
                at[v], at[u] = at[u], at[v]
                sc = score(at)
                if sc < cur:
                    cur = sc
                    improved = True
                else:
                    at[v], at[u] = at[u], at[v]
    if over(at) > 1e-9:
        # Past the caps: the closest assignment, its overflow per SLR and resource reported.
        use = [{r: 0.0 for r in RESOURCES} for _ in range(n)]
        for v, g in at.items():
            for r in RESOURCES:
                use[g][r] += nodes[v][r]
        PLAN_OVER[:] = [(g, r, use[g][r], room[g][r]) for g in range(n) for r in LOGIC
                        if use[g][r] > room[g][r] + 1e-9]
        return None, None
    return at, slls(at)


def vmem_controllers(gdir, stext=''):
    """The kernel's virtual-memory controllers (foldsim_sim.json): each group
    (foldsim --vmem-group), else each memory, as {name, cls, port_bits,
    members}: the bits of their ports (each port's read and write data, row
    and instance) and the class copies those ports are wired to (`members`,
    class -> weight). A class's own controller: that class. A page engine
    (class `__pages<k>`, the simulator level's): the classes of its members as
    the schedule's `page engine <k> ...: <members>` line names them (a PP row
    chunk `<class>:pps<j>_rows`, a page column `<class>:<column>`, a link
    stream `link:<producer>><reader>`: half each), each member alike."""
    path = os.path.join(gdir, 'foldsim_sim.json')
    if not os.path.exists(path):
        return []
    j = json.load(open(path))
    vm = j.get('vmem', [])
    bits = lambda v: 2 * v['data_width'] + v['row_width'] + v['inst_width']
    engines = {}
    for line in (stext or '').split('\n'):
        mm = re.match(r'\s+page engine (\d+) \d+ bits, tag \d+, row \d+: (.*)$', line)
        if not mm:
            continue
        w = defaultdict(float)
        for x in mm.group(2).split():
            if x.startswith('link:') and '>' in x:
                # (A link stream's reader may carry the stream's mode, `<reader>(zero idle)`: the class is before it.)
                pc, rc = x[5:].split('>', 1)
                rc = rc.split('(', 1)[0]
                w[pc] += 0.5
                w[rc] += 0.5
            elif ':' in x:
                w[x.split(':', 1)[0]] += 1.0
        if w:
            engines[f'__pages{mm.group(1)}'] = dict(w)
    def members(cls):
        return engines.get(cls) or {cls: 1.0}
    # Static ports (vport-engines): port p is page engine p's, controllers after the memories' (as the kernel and
    # read_built number them), its bits 2 DW + OW (flow/v80/vmem_ports.py port_bits).
    ports = [dict(name=f'P{p}', cls=f'__pages{p}', members=members(f'__pages{p}'), port_bits=2 * v['DW'] + v['OW'])
             for p, v in enumerate(j.get('vports') or [])]
    # Fixed engines (vengines, after the static ports): engine k is wired to its SLR group's module (GROUP: the
    # fold's group g, foldsim_sim_slr<g>, whose classes the schedule's `slr groups:` section lists; -1 or no such
    # section: the simulator level's spread). Its port bits: write data, strobes, forward data and the landing
    # (3 x 512 + 64), the read and write beats (2 x BW), the forward gap and the step / valid / ready flags.
    gcls = {}
    sec = stext[stext.index('  slr groups:'):] if stext and '  slr groups:' in stext else ''
    for g, cl in re.findall(r'^    slr(\d+) \(\d+ sites\):(.*)$', sec, re.M):
        gcls[int(g)] = {c: 1.0 for c in cl.split()}
    engines_ = [dict(name=f'E{k}', cls=f'__vengine{k}', members=gcls.get(e.get('GROUP', -1)) or {f'__vengine{k}': 1.0},
                     port_bits=3 * 512 + 64 + 2 * e.get('BW', 26) + (e.get('D', 4096) - 1).bit_length() + 8)
                for k, e in enumerate(j.get('vengines') or [])]
    if j.get('vmem_groups'):
        return [dict(name=f'G{g}', cls=x['class'], members=members(x['class']),
                     port_bits=sum(bits(vm[k]) for k in x['members'])) for g, x in enumerate(j['vmem_groups'])] + \
            ports + engines_
    return [dict(name=str(k), cls=v['class'], members=members(v['class']), port_bits=bits(v))
            for k, v in enumerate(vm)] + ports + engines_


S28_UNIT = re.compile(r'\)\s+(s28_(?:ad_vm(\d+)_\w+|lsw_\w+|csw_r(\d+)_(\d+)))\s*\(')


def s28_memory_paths(gdir, fpath, names=None):
    """--vmem-controller s28 (fold-static vmem-s28): every memory path of the S28 tree, from the generated netlist
    (foldsim_sim.sv) and the floorplan, and whether it crosses an SLR boundary. The paths: memory k's adapter to its
    class's local switch, that switch to its domain root's central switch, that switch to its region's controller
    (the kernel's s28_region_<r>, pinned by the floorplan), and the region controller to its masters' HBM ports
    (foldsim_sp.txt: group r's SLR and tags). Each end's place: the SLR group whose module (foldsim_sim_slr<g>,
    nested domains included) instantiates it, by the floorplan's pin of foldsim_slr<g> (fs_slr<g>: the placer's
    choice, still one place), or the simulator level. Returns None without an S28 tree, else {'paths': [(from, to,
    bits, crosses)], 'crossings': n, 'bits': crossing bits}."""
    jpath = os.path.join(gdir, 'foldsim_sim.json')
    svp = os.path.join(gdir, 'foldsim_sim.sv')
    if not (os.path.exists(jpath) and os.path.exists(svp)):
        return None
    j = json.load(open(jpath))
    s28 = j.get('s28')
    if not s28:
        return None
    sv = open(svp).read()
    mods = {m.group(1): m.group(2) for m in re.finditer(r'^module (\w+)\((.*?)^endmodule', sv, re.M | re.S)}
    children = {m: [(c, i) for c, i in re.findall(r'^\s+(\w+)\s+(\w+)\s*\(', body, re.M) if c in mods]
                for m, body in mods.items()}
    pins = dict(re.findall(r'-hierarchical (\w+)\]\s*\n[^\n]*USER_SLR_ASSIGNMENT (\S+) \$c',
                           open(fpath).read())) if fpath and os.path.exists(fpath) else {}
    # Each module's place: the group of the foldsim_slr<g> instance above it (the level: None).
    place, todo, grouped = {'foldsim_sim': None}, ['foldsim_sim'], set()
    while todo:
        m = todo.pop()
        for c, inst in children.get(m, []):
            g = re.fullmatch(r'foldsim_slr(\d+)', inst)
            if g:
                grouped.add(int(g.group(1)))
            where = (pins.get(inst) or f'fs_slr{g.group(1)}') if g else place[m]
            if c not in place:
                place[c] = where
                todo.append(c)
    level = pins.get('level') or 'level'
    at = {}
    for m, body in mods.items():
        for mm in S28_UNIT.finditer(body):
            at[mm.group(1)] = place.get(m, level) or level
    vm = j.get('vmem', [])
    sp = {}
    spath = os.path.join(gdir, 'foldsim_sp.txt')
    if os.path.exists(spath):
        for line in open(spath):
            f = line.split()
            if len(f) >= 3 and f[0] == 'group':
                sp[int(f[1])] = f[2]
    out = []
    for r in s28['regions']:
        g = r['group']
        # (Unpinned: its group's place, or beside the level without SLR groups.)
        rplace = pins.get(f's28_region_{g}') or (f'fs_slr{g}' if g in grouped else level)
        by_cls = {}
        for e in r['entries']:
            v = vm[e['vm']]
            ad = next((n for n in at if n.startswith(f's28_ad_vm{e["vm"]}_')), f's28_ad_vm{e["vm"]}')
            lsw = f's28_lsw_{v["class"]}'
            by_cls[e['cls']] = lsw
            for x, y, bits in ((ad, lsw, 2 * v['data_width'] + 2 * v['row_width'] + 2 * v['inst_width'] + 512),):
                out.append((x, y, bits, at.get(x) != at.get(y)))
        for x in r['inputs']:
            csw = f's28_csw_r{g}_{x["index"]}'
            for c, lsw in sorted(by_cls.items()):
                if x['class_mask'] >> c & 1:
                    out.append((lsw, csw, s28.get('req_w', 619) + s28.get('rsp_w', 542) + 4, at.get(lsw) != at.get(csw)))
            # The region controller: at its pin (an SLR, or its group's fs_slr<g>).
            cplace = at.get(csw)
            same = cplace == rplace or (rplace == f'fs_slr{g}' and cplace == pins.get(f'foldsim_slr{g}', rplace))
            out.append((csw, f's28_region_{g}', s28.get('req_w', 619) + s28.get('rsp_w', 542) + 4, not same))
        # Masters: the region's SLR against its group's ports (foldsim_sp.txt).
        if g in sp and re.fullmatch(r'SLR\d+', rplace or ''):
            out.append((f's28_region_{g}', f'{sp[g]} HBM ports', 1290, sp[g] != rplace))
    n = sum(1 for p_ in out if p_[3])
    return {'paths': out, 'crossings': n, 'bits': sum(p_[2] for p_ in out if p_[3]),
            'missing': sorted({x for p_ in out for x in p_[:2] if x and x.startswith('s28_') and
                               not x.startswith('s28_region_') and x not in at})}


def floorplan_copies(path):
    """The class copies the floorplan pins one by one (foldsim_pin_copies.py: the `# foldsim pinned copies` section,
    a USER_SLR_ASSIGNMENT of each `<class>_copy` to an SLR by name): {class: SLR name}, or None without it."""
    if not path or not os.path.exists(path):
        return None
    text = open(path).read()
    if '# foldsim pinned copies' not in text:
        return None
    sec = text[text.index('# foldsim pinned copies'):]
    return {c: w for c, w in re.findall(r'-hierarchical (\w+)_copy\]\s*\n[^\n]*USER_SLR_ASSIGNMENT (SLR\d+) \$c', sec)}


VMEM_FLOORPLAN_MARK = '(vmem_ports.py --floorplan)'


def floorplan_vmem(path):
    """The virtual-memory controllers and their masters' shares the floorplan pins by SLR group (flow/v80/
    vmem_ports.py --floorplan: its section's marker line, then one USER_SLR_ASSIGNMENT a cell): {'ctrls': {controller
    name as vmem_controllers names it (G<g> a group's, <k> a memory's, P<p> a static port's): SLR}, 'masters': [the
    SLR of each pinned master's share]}, the SLRs as named (fs_slr<g>: the placer's choice), or None without it."""
    if not path or not os.path.exists(path):
        return None
    text = open(path).read()
    at = text.find(VMEM_FLOORPLAN_MARK)
    if at < 0:
        return None
    ctrls, masters = {}, []
    for pat, where in re.findall(r'-regexp \{([^}]*)\}\]\s*\n[^\n]*USER_SLR_ASSIGNMENT (\S+) \$c', text[at:]):
        for rx, name in ((r'\.\*/g_vg(\d+)\[\./\]', 'G{}'), (r'\.\*/\(vmem\|vport\)_(\d+)\$', '{}'),
                         (r'\.\*/vport(\d+)\$', 'P{}'), (r'\.\*/vengine(\d+)\$', 'E{}')):
            mm = re.match(rx, pat)
            if mm:
                ctrls[name.format(mm.group(1))] = where
                break
        else:
            if re.match(r'\.\*/g_vmem_master\\\[\d+\\\]', pat):
                masters.append(where)
    return dict(ctrls=ctrls, masters=masters)


def floorplan_groups(path, stext):
    """The compiler's own SLR groups as the implementation gets them (foldsim --slr-groups): each foldsim_slr<g> the
    floorplan (foldsim_floorplan.tcl, the file pre_opt_hook.tcl applies) pins whole, by SLR name (--slr-region) or
    as fs_slr<g> (the placer's choice), with the generation's own schedule's `slr groups:` section (its
    `slr<g> (<sites> sites): <classes>` lines). [(g, classes, SLR name or None)], or None without such pins."""
    if not path or not os.path.exists(path):
        return None
    pins = re.findall(r'-hierarchical foldsim_slr(\d+)\]\s*\n[^\n]*USER_SLR_ASSIGNMENT (\S+) \$c', open(path).read())
    if not pins:
        return None
    sec = stext[stext.index('  slr groups:'):] if '  slr groups:' in stext else ''
    out = []
    for g, where in sorted((int(g), w) for g, w in pins):
        mm = re.search(rf'^    slr{g} \(\d+ sites\):(.*)$', sec, re.M)
        out.append((g, mm.group(1).split() if mm else [], where if re.fullmatch(r'SLR\d+', where) else None))
    return out


# --vmem-engines: where each controller (its engine) sits. placer (default) and auto: where it crosses the fewest
# SLLs (the placer moves it there: y8r1di, 11-07, put each controller beside its class copy, VX_opc_unit's in
# SLR1 with its master crossing to the NMUs); nmu: at its HBM NMU's SLR; local: in its copies' main SLR; flat: the
# 11-07 fitted constant (sll_per_vmem_bit x every port bit at every boundary).
# slr: each controller in its members' SLR (page engines of one SLR group: foldsim --vmem-slr-groups), the
# controllers of an SLR sharing that SLR's masters (foldsim_vmem_share placed with them), so only the masters cross:
# the binding's HBM ports (noc ports reaching HBM, or --vmem-masters) split over the SLRs by the controllers' port
# bits, at least one an SLR with controllers. A floorplan with vmem_ports.py --floorplan's section (the image's, the
# controllers and the masters' shares pinned in their SLR groups) is slr mode by default, with its pins as given.
VMEM_ENGINES =('placer', 'auto', 'nmu', 'local', 'flat', 'slr')


def slr_masters(weights, total):
    """Masters per SLR: `total` split by `weights` (largest remainder), at least one where a weight is positive."""
    live = [i for i, w in enumerate(weights) if w > 0]
    if not live:
        return [0] * len(weights)
    total = max(total, len(live))
    tw = sum(weights[i] for i in live)
    out = [0] * len(weights)
    for i in live:
        out[i] = max(1, int(total * weights[i] / tw))
    while sum(out) > total:
        i = max((i for i in live if out[i] > 1), key=lambda i: out[i] - total * weights[i] / tw, default=None)
        if i is None:
            break
        out[i] -= 1
    while sum(out) < total:
        i = max(live, key=lambda i: total * weights[i] / tw - out[i])
        out[i] += 1
    return out


def tall_uram_chains(sim, limit):
    """The netlist's ultra RAMs whose cascade_height is past `limit`: [(name, height)]."""
    out = []
    if not sim or not os.path.exists(sim):
        return out
    for line in open(sim):
        m = re.search(r'#sv\.attribute<"cascade_height" = "(\d+)">', line)
        if m and int(m.group(1)) > limit:
            n = re.search(r'%([\w.$-]+) = seq\.firmem', line)
            out.append((n.group(1) if n else '?', int(m.group(1))))
    return out


def master_ports(noc):
    """The NoC ports a device-memory master of the kernel can be bound to: those reaching HBM, and of them, when
    the region's noc section names `masters_to` (linker tags), only those tags' (the asl9 shell's per-SLR ports reach
    a quarter of the HBM pseudo-channels each, which the kernel's memory map cannot use yet: its masters bind to MEM
    in SLR2, 11-14)."""
    tags = noc.get('masters_to')
    return [p for p in noc.get('ports', []) if 'HBM' in p.get('targets', ()) and (not tags or p.get('tag') in tags)]


def vmem_slls(ctrls, shares, top_spread, names, noc, mode, masters=0, pinned=None, taken=()):
    """Each boundary's SLLs of the virtual-memory wiring with the controllers
    placed by `mode` (--vmem-engines), and each controller's placement.

    A controller sits between the class copies its ports are wired to
    (`port_bits` wires, from where those copies sit: their shares of the SLRs'
    LUTs, as assigned; a class the assignment does not name, the simulator
    level's spread) and a memory NoC master unit, the NMU of the shell nearest
    its SLR that reaches HBM (`noc['ports']`, flow/v80/noc_ports.py: all eight
    in SLR2 on the V80 compute shell), over its AXI master (`master_bits`
    wires); the NoC carries the traffic on without SLLs. A port wire bit
    crossing a boundary takes `sll_per_port_bit` SLLs, a master's
    `sll_per_master_bit` (fit on y8r1di's placed controllers, 11-11: see the
    region's noc `about`). Only the bits that cross a boundary are charged to
    it. With `pinned` (slr mode: floorplan_vmem, the floorplan's own pins),
    each pinned controller in its SLR and (without `masters`) the masters as
    pinned, their count per SLR, as given; the others as slr mode places them. Returns ([SLLs
    per boundary], [{name, cls, slr, slls}])."""
    n = len(names)
    at = {nm: i for i, nm in enumerate(names)}
    # (`taken`: SLRs whose HBM ports the folded endpoint owns, --mem-endpoint-slr through its PC demux: the
    # controllers' masters bind to the nearest other SLR's, as vmem_ports.py --sp binds them.)
    hbm = sorted({at[p['slr']] for p in master_ports(noc) if p.get('slr') in at and p['slr'] not in taken})
    if not hbm:
        raise SystemExit('foldsim_sll_check.py: the region\'s noc section names no NMU reaching HBM')
    near = lambda i: min(hbm, key=lambda j: (abs(i - j), j))
    mbits = noc.get('master_bits', 1290)
    kp = noc.get('sll_per_port_bit', noc.get('sll_per_bit', 1.0))
    km = noc.get('sll_per_master_bit', noc.get('sll_per_bit', 1.0))
    tot = sum(t['lut'] for t in top_spread) or 1.0
    top = [t['lut'] / tot for t in top_spread]
    out, rows = [0.0] * (n - 1), []
    for c in ctrls:
        mem = c.get('members') or {c['cls']: 1.0}
        wsum = sum(mem.values()) or 1.0
        dist = [0.0] * n
        for cls, w in mem.items():
            d = shares[cls]['lut'] if cls in shares else top
            for i in range(n):
                dist[i] += w / wsum * d[i]

        def slls_at(g):
            x = [0.0] * (n - 1)
            for i, f in enumerate(dist):
                for b in range(min(i, g), max(i, g)):
                    x[b] += kp * c['port_bits'] * f
            h = near(g)
            for b in range(min(g, h), max(g, h)):
                x[b] += km * mbits
            return x
        if mode == 'slr':
            g = max(range(n), key=lambda i: (dist[i], -i))
            if pinned and pinned['ctrls'].get(c['name']) in at:
                g = at[pinned['ctrls'][c['name']]]
            x = [0.0] * (n - 1)
            for i, f in enumerate(dist):
                for b in range(min(i, g), max(i, g)):
                    x[b] += kp * c['port_bits'] * f
            out = [u + v for u, v in zip(out, x)]
            rows.append(dict(name=c['name'], cls=c['cls'], slr=names[g], slls=x, port_bits=c['port_bits']))
            continue
        if mode == 'nmu':
            g = min(hbm, key=lambda h: (sum(slls_at(h)), h))
        elif mode == 'local':
            g = max(range(n), key=lambda i: (dist[i], -i))
        else:
            g = min(range(n), key=lambda i: (sum(slls_at(i)), i))
        x = slls_at(g)
        out = [u + v for u, v in zip(out, x)]
        rows.append(dict(name=c['name'], cls=c['cls'], slr=names[g], slls=x))
    if mode == 'slr':
        weights = [sum(r['port_bits'] for r in rows if r['slr'] == nm) for nm in names]
        total = masters or len(master_ports(noc))
        ms = slr_masters(weights, total)
        if not masters and pinned and pinned['masters'] and all(w in at for w in pinned['masters']):
            ms = [sum(1 for w in pinned['masters'] if w == nm) for nm in names]
        for i, m in enumerate(ms):
            h = near(i)
            for b in range(min(i, h), max(i, h)):
                out[b] += km * mbits * m
        rows.append(dict(name='masters', cls='', slr='', slls=[], masters=dict(zip(names, ms))))
    return out, rows


def boundary_slls(shares, res, wires, top_share, model, vbits=0, splits=None, links=None, vmem=None):
    """Each boundary's SLLs: SLLs per link wire bit times the link wires
    between the copies' shares on either side; Rent's rule (t x LUTs^p) over
    each cut copy's smaller side (and over the simulator level's, with
    top_rent_t); and the simulator level and the kernel beside it (a
    constant, other_slls, and SLLs per virtual memory port bit, or with
    `vmem` that boundary's virtual-memory SLLs as vmem_slls placed them).
    Returns [(link SLLs, cut SLLs, simulator-level and kernel SLLs)] per
    boundary."""
    n = len(top_share)
    t, p = model['rent_t'], model['rent_p']
    out = []
    for b in range(n - 1):
        low = {c: sum(x['lut'][:b + 1]) for c, x in shares.items()}
        if links is not None and 'sll_per_port_bit' in model:
            # The links' port widths (each link's bits once), calibrated (sll_per_port_bit).
            link = link_slls(shares, links, b, splits) * model['sll_per_port_bit'] / model['sll_per_link_bit']
        else:
            link = sum(w * (low[c] * (1 - low[d]) + low[d] * (1 - low[c]))
                       for (c, d), w in wires.items() if c in low and d in low)
        cut = sum(t * (min(f, 1 - f) * res[c]['lut']) ** p for c, f in low.items()
                  if 1e-9 < f < 1 - 1e-9 and c not in (splits or {}))
        # A split copy's crossings: its parts' bits between SLRs on either side of the boundary.
        for sp in (splits or {}).values():
            cut += sum(bits for i, j, bits in sp['cross'] if min(sp['slr'][i], sp['slr'][j]) <= b < max(sp['slr'][i],
                                                                                                        sp['slr'][j]))
        tl = sum(x['lut'] for x in top_share[:b + 1])
        th = sum(x['lut'] for x in top_share[b + 1:])
        # The simulator level and the kernel beside it, spread over the SLRs.
        sim = model.get('top_rent_t', 0.0) * min(tl, th) ** p + model.get('other_slls', 0.0) + \
            (vmem[b] if vmem is not None else model.get('sll_per_vmem_bit', 0.0) * vbits)
        out.append((model['sll_per_link_bit'] * link, cut, sim))
    return out


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('gen')
    ap.add_argument('--log')
    ap.add_argument('--slr-region', default='v80')
    ap.add_argument('--copy-cap', default='any', metavar='SLR',
                    help='where every class copy must fit whole: any (default: some SLR of the region), or the '
                         'SLR named, smallest or largest (by LUTs)')
    ap.add_argument('--resources', choices=('netlist', 'schedule'), default='netlist',
                    help='netlist (default; the check refuses without the generated foldsim_sim.mlir) or '
                         'schedule (an estimate only, never a verdict: stage registers, read buffers and the '
                         'netlist\'s own logic are not in it)')
    ap.add_argument('--foldsim-opt', default=os.path.join(HERE, 'foldsim-opt'))
    ap.add_argument('--out')
    ap.add_argument('--synthesis', help='a hierarchical utilization report (report_utilization -hierarchical) of a '
                                        'synthesis of this netlist: the copies\' synthesized sizes instead of the '
                                        'counted ones (a calibration per design)')
    ap.add_argument('--models', help='the pre-fold models (models.mlir) instead of running the logged pipeline\'s '
                                     'passes before the fold on its input again')
    ap.add_argument('--fold-options', help='the fold\'s options (foldsim-fold-static{...}) instead of the log\'s; '
                                           'needs --models')
    ap.add_argument('--plan', metavar='FLOORPLAN',
                    help='the global SLR plan: every whole copy and split part assigned to an SLR within its caps, '
                         'the worst boundary\'s SLLs least; its floorplan (parts in pblocks, copies soft) written here')
    ap.add_argument('--json', help='write the copies\' resources, wires and assignment here (calibration)')
    ap.add_argument('--floorplan', metavar='TCL',
                    help='the floorplan the implementation applies (default <gen>/foldsim_floorplan.tcl): SLR groups '
                         'it pins whole (foldsim_slr<g>) are checked as pinned, each within its SLR\'s room; class '
                         'copies it pins one by one (foldsim_pin_copies.py) are the assignment, as given')
    ap.add_argument('--register-state-entries', type=int, default=None)
    ap.add_argument('--slr-policy', choices=('guide', 'strict'), default='guide',
                    help='guide (default, 11-08): a copy past every SLR (with --copy-cap any) is cut by the placer like '
                         'a copy left out of the assignment, its SLLs projected: a straddle is a warning with the '
                         'suggested assignment, never a refusal; the design past the placement fill, the memories '
                         'past the region\'s and the SLLs past a boundary still refuse. strict: a copy past every SLR '
                         'refuses (the 11-08 hard SLR rule)')
    ap.add_argument('--vmem-masters', type=int, default=0,
                    help='with --vmem-engines slr: the controllers\' masters in all (default: the region\'s NoC '
                         'ports that reach HBM), split over the SLRs by their controllers\' port bits')
    ap.add_argument('--vmem-engines', choices=VMEM_ENGINES, default=None,
                    help='the virtual-memory controllers\' SLLs, placed against the region\'s memory NMUs (its '
                         '`noc` section, flow/v80/noc_ports.py), only the wire bits that cross a boundary charged '
                         'to it: placer (default) and auto, each controller where it crosses the fewest (the '
                         'placer\'s choice on y8r1di); nmu, at its HBM NMU (its ports cross); local, with its '
                         'copies (its master crosses); flat, the 11-07 fitted term (sll_per_vmem_bit x every port '
                         'bit at every boundary); slr, each in its members\' SLR (page engines of one SLR group, '
                         'foldsim --vmem-slr-groups) on its SLR\'s shared masters, only the masters crossing. '
                         'Default: slr when the floorplan pins the controllers and their masters\' shares by SLR group '
                         '(flow/v80/vmem_ports.py --floorplan\'s section: those pins as given), else placer')
    a = ap.parse_args()
    gen = os.path.abspath(a.gen.rstrip('/'))
    gdir = os.path.join(gen, 'gen') if os.path.isdir(os.path.join(gen, 'gen')) else gen
    log = a.log or gen + '.gen.log'
    out = os.path.abspath(a.out or gen + '.sll')
    os.makedirs(out, exist_ok=True)
    region_path = os.path.join(HERE, 'foldsim_v80_slr.json') if a.slr_region == 'v80' else a.slr_region
    region = json.load(open(region_path))
    spl = region['sites_per_lut']
    caps = slr_caps(region)
    names = [c['name'] for c in caps]
    budget = int(region.get('sll_margin', 1.0) * region.get('sll_per_boundary', 0))
    name = os.path.basename(gen)
    sim = os.path.join(gdir, 'foldsim_sim.mlir')
    mode = a.resources
    report = os.path.join(out, 'sll.txt')

    def finish(lines, verdict):
        # The kernel beside the simulator, as the region sums take it (kernel_resources); and its controllers
        # priced by the bare model (foldsim_storage.ctl_cost).
        try:
            built = foldsim_degree.read_built(os.path.join(gdir, 'foldsim_sim.json'))
            ctl = built.get('controllers', [])
            if ctl:
                lut = sum(x['logic'] + x['lutram'] for x in ctl)
                lines.append(f'  kernel controllers: {len(ctl)}, {sum(x.get("dw", 0) for x in ctl):,} data bits, '
                             f'{lut:,.0f} LUT [ctl_cost], {sum(x["bram"] for x in ctl):,.1f} RAMB36')
            kr = KERNEL.get('last')
            if kr:
                lines.append('  kernel (in the region sums): ' + ', '.join(
                    f'{n} {v:,.0f}' for n, v in kr['parts'].items()) + f'; LUT {kr["lut"]:,.0f}, RAMB36 {kr["bram"]:,.1f}')
        except Exception:
            pass
        lines.append(f'{name}: {verdict}')
        print('\n'.join(lines))
        with open(report, 'a' if os.path.exists(report) else 'w') as f:
            f.write('\n'.join(lines) + '\n')
        sys.exit(1 if verdict.startswith('REFUSE') else 0)

    if mode == 'netlist' and not os.path.exists(sim):
        if os.path.exists(report):
            os.remove(report)
        finish([], f'REFUSE: no netlist ({sim} missing): the check counts the generated netlist (stage registers, '
                    'read buffers and the simulator level are not in the schedule\'s estimates); keep '
                    'foldsim_sim.mlir in the generation, or run with --resources schedule for an estimate')

    run = lambda cmd: subprocess.run(cmd, check=True, capture_output=True, text=True)
    if a.fold_options is not None:
        # The generation's fold options and pre-fold models given (the driver's --sll-check).
        fold, models = a.fold_options, a.models
        if not models:
            sys.exit('--fold-options needs --models')
    else:
        line = next((l for l in open(log) if 'foldsim-fold-static{' in l and '--pass-pipeline=' in l), None)
        if not line:
            sys.exit(f'no fold pipeline line in {log}')
        # The trace line is unquoted (the pipeline's options hold spaces): the input is the token after
        # foldsim-opt, the pipeline everything from --pass-pipeline= to the final -o.
        flat = line.lstrip('+ ').split()[1]
        m = re.search(r'--pass-pipeline=[\'"]?(builtin\.module\(.*\))[\'"]? -o \S+\s*$', line)
        if not m:
            sys.exit(f'no --pass-pipeline=builtin.module(...) -o in the fold line of {log}')
        passes = split_top(m.group(1))
        fi = next(i for i, p in enumerate(passes) if p.startswith('foldsim-fold-static{'))
        fold = passes[fi][len('foldsim-fold-static{'):-1]
        models = a.models or os.path.join(out, 'models.mlir')
        if not a.models:
            if not os.path.exists(flat):
                for alt in (os.path.join(gdir, 'flat.mlir'), os.path.join(gdir, 'models.mlir')):
                    if os.path.exists(alt):
                        flat = alt
                        break
            if os.path.basename(flat) == 'models.mlir':
                models = flat
            else:
                run([a.foldsim_opt, flat, '--mlir-print-op-on-diagnostic=false',
                     f'--pass-pipeline=builtin.module({",".join(passes[:fi])})', '-o', models])
    # A generation folded into SLR groups (slr-groups: its copies pinned to SLRs, links between groups registered or
    # serialized) is checked as built: its own options refold it (the groups change the schedule: a refold without
    # them is another netlist), its groups are the assignment, its boundaries' link wires (serialized) the links.
    fold_gen = ' '.join(o for o in shlex.split(fold) if not re.match(r'(report|schedule-only|sll-estimate)\b', o))
    grouped = any(re.match(r'slr-groups=', o) for o in shlex.split(fold_gen))
    # Options this check sets itself, or that would write the generation's outputs.
    fold = ' '.join(o for o in shlex.split(fold) if not re.match(
        r'(report|slr-groups|slr-capacity|slr-capacities|slr-sites|slr-assign|slr-sll-budget|sll-estimate|schedule-only)\b',
        o))
    # The class copies and their instances: the generation's own schedule (same fold options).
    stext = open(os.path.join(gdir, 'schedule.txt')).read()
    # The floorplan the implementation gets: SLR groups pinned whole are the assignment, whatever the options in
    # the log (y8b, 11-12: the check judged its own 3-SLR assignment while the floorplan pinned 2 groups whole at
    # 94.5 % / 90 % of SLR2 / SLR1's LUTs; the route failed).
    fpath = a.floorplan or os.path.join(gdir, 'foldsim_floorplan.tcl')
    vmem_cross = None
    fpg = floorplan_groups(fpath, stext)
    grouped = grouped or fpg is not None
    # Class copies pinned one by one (foldsim_pin_copies.py): the assignment as given, not one of the check's own
    # (y64c2, 11-12: the check's full-region assignment moved VX_opc_unit to SLR2, URAM 125 %, where the sim-only one,
    # pinned, keeps it in SLR1).
    pins = floorplan_copies(fpath) if fpg is None else None
    # The virtual-memory controllers and their masters' shares the floorplan pins by SLR group (vmem_ports.py
    # --floorplan, as an image appends it): slr mode by default, those pins as given (y64c2, 11-12: the fit gate placed
    # every static port in SLR2 by the placer default, 29,540 SLLs, where the image pins them in their groups: 16,004).
    vpins = floorplan_vmem(fpath)
    # Else the controllers' placement the generation built (foldsim --vmem-engines local / auto: each controller
    # pinned with its class copy in the floorplan, the mode in foldsim_sim.json): judged as built, never a default
    # (11-21: the fit gate priced m64v3's 37 controllers by the placer default, all in SLR2, where the
    # generation pins each with its copies).
    built_mode = None
    try:
        built_mode = (json.load(open(os.path.join(gdir, 'foldsim_sim.json'))).get('vmem_engines') or {}).get('mode')
    except (OSError, ValueError):
        pass
    if a.vmem_engines is None:
        a.vmem_engines = 'slr' if vpins is not None else (built_mode if built_mode in VMEM_ENGINES else 'placer')
        if vpins is None and built_mode in VMEM_ENGINES:
            print(f'{name}: virtual-memory controllers as the generation built them (foldsim_sim.json): '
                  f'--vmem-engines {built_mode}')
    ii, classes, _ = foldsim_degree.parse_schedule(stext)
    info = foldsim_degree.parse_classes(stext)

    top_share, glue = None, {}
    if mode == 'netlist':
        res = netlist_resources(sim, list(classes), region, a.synthesis)
        top_share = res.pop('__top__')
        glue = dict(GLUE)
    else:
        cal = json.load(open(os.path.join(HERE, 'foldsim_v80.json')))
        entries = a.register_state_entries
        if entries is None:
            m = re.search(r'register-state-entries=(\d+)', fold)
            entries = int(m.group(1)) if m else 2
        of = {c: re.sub(r'_copy\d+$', '', c) for c in classes}
        est = foldsim_degree.class_estimates(models, sorted(set(of.values())))
        res = {c: dict(new_acc(), lut=foldsim_degree.copy_sites(cal, est[of[c]], of[c], n, entries, info.get(c), ii)
                       / spl) for c, n in classes.items()}
    model = region.get('placement', {})
    full = full_capacities(region)
    fills = model.get('fill', {})
    # The simulator level's own logic and unowned memories spread over the region (each SLR keeps its share free);
    # the placer fills an SLR up to its `fill` of each resource (the region's placement model).
    level_slr = floorplan_level(fpath)
    # Each SLR group module's own part (glue) in the SLR the floorplan pins its group to (foldsim_slr<g>); a group
    # the floorplan pins to no named SLR, or without the floorplan's groups, the level's, as before.
    glue_at = {g: names.index(w) for g, _, w in (fpg or []) if w in names}
    glue_slr = [new_acc() for _ in full]
    for g, x in glue.items():
        if g in glue_at:
            for r in RESOURCES:
                glue_slr[glue_at[g]][r] += x.get(r, 0.0)
        elif top_share is not None:
            for r in RESOURCES:
                top_share[r] += x.get(r, 0.0)
    # The folded memory endpoint the generation pins to an SLR (--mem-endpoint-slr: the flow pins mem_fold_ep, its PC
    # demux and their masters there) is that SLR's whole, not spread with the rest of the kernel (11-23: v16e was
    # judged with its 101,780-LUT endpoint spread by capacity where the image pins it in SLR0).
    ep_slr = endpoint_slr(gdir, names) if mode == 'netlist' else None
    ep_res = KERNEL.get('endpoint') if ep_slr else None
    top_spread = spread_pinned(top_share, full, level_slr, KERNEL.get('placed') if mode == 'netlist' else None,
                               ep_slr if top_share is not None else None, ep_res)
    top_spread = [{r: t[r] + gl[r] for r in RESOURCES} for t, gl in zip(top_spread, glue_slr)]
    # (The level's whole, for the region's sums: the level, the kernel and the groups' own parts.)
    level_all = {r: (top_share or {}).get(r, 0.0) + sum(gl[r] for gl in glue_slr) for r in RESOURCES}
    fill_of = {r: fills.get(r, region.get('margin', 1.0) if r in LOGIC else 1.0) for r in RESOURCES}
    room0 = [{r: fill_of[r] * c[r] - t[r] for r in RESOURCES} for c, t in zip(full, top_spread)]
    # Copies split over SLRs (foldsim-slr-split): each part placed in its SLR (the floorplan's), not assigned; the
    # SLRs' room what the parts leave.
    splits = split_copies(sim, gdir, res, names) if mode == 'netlist' else {}
    part_of = lambda c, k: {r: res[c][r] * splits[c]['frac'][r][k] for r in RESOURCES}
    for c, sp in splits.items():
        for k, g in enumerate(sp['slr']):
            for r in RESOURCES:
                room0[g][r] -= part_of(c, k)[r]
    res_est = dict(res, **{c: new_acc() for c in splits})
    room_whole = [{r: fill_of[r] * c[r] - t[r] for r in RESOURCES} for c, t in zip(full, top_spread)]

    scales = (('by part: ' + ', '.join(f'{k} logic x{v["logic"]} LUTRAM x{v["lutram"]} FF x{v["ff"]}'
                                      for k, v in region['netlist_scales'].items() if isinstance(v, dict)))
              if region.get('netlist_scales') else
              f'LUT x{region.get("netlist_lut_scale", 1.0)}, FF x{region.get("netlist_ff_scale", 1.0)}')
    lines = [f'{name}: SLRs {",".join(names)}, resources from the {mode}'
             + (f' ({scales}, placed per synthesized {region.get("placed_per_synthesized", {})})'
                if mode == 'netlist' else ' (AN ESTIMATE ONLY: no stage registers, read buffers or simulator level)')
             + f'; margin {region.get("margin", 1.0)}; SLL budget {budget} a '
             f'boundary ({region.get("sll_per_boundary")} x {region.get("sll_margin")})']
    for c in caps:
        lines.append(f'  {c["name"]} capacity: ' + ', '.join(f'{r} {fmt(r, c[r])}' for r in RESOURCES))
    if top_share:
        lines.append(('  simulator level (in ' + level_slr + ', the kernel spread): ' if level_slr else
                      '  simulator level (spread): ') + ', '.join(f'{r} {fmt(r, top_share[r])}' for r in RESOURCES))
    for g, i in sorted(glue_at.items()):
        if g in glue:
            lines.append(f'  SLR group slr{g}\'s own part (foldsim_sim_slr{g}: link selects, sequencers, crossing registers, '
                         f'rings; in {names[i]} with its group): ' + ', '.join(f'{r} {fmt(r, glue[g][r])}' for r in RESOURCES))
    # 1. Each copy whole within an SLR: any of them, or the one named.
    if a.copy_cap == 'none':
        allowed = [dict(c, **{r: math.inf for r in RESOURCES}) for c in caps]
    elif a.copy_cap == 'any':
        allowed = caps
    elif a.copy_cap in ('smallest', 'largest'):
        allowed = [(min if a.copy_cap == 'smallest' else max)(caps, key=lambda c: c['lut'])]
    else:
        allowed = [c for c in caps if c['name'] == a.copy_cap]
        if not allowed:
            sys.exit(f'--copy-cap: no SLR {a.copy_cap} in the region')
    fill = lambda c, s: max(res[c][r] / s[r] if s[r] else (math.inf if res[c][r] else 0.0) for r in RESOURCES)
    big = sorted(res, key=lambda c: -lut_equivalent(res[c], caps))
    over = []
    lines.append(f'  copy cap: {a.copy_cap} (' + ', '.join(s['name'] for s in allowed) + ')')
    for c in big[:6]:
        lines.append(f'    {c}: ' + ', '.join(f'{r} {fmt(r, res[c][r])}' for r in RESOURCES)
                     + '; of each SLR\'s capacity (binding resource): '
                     + ', '.join(f'{s["name"]} {100 * fill(c, s):.0f} %' for s in caps))
    for c, sp in splits.items():
        lines.append(f'    {c} split in {len(sp["slr"])} parts (foldsim-slr-split): ' + '; '.join(
            f'{n} in {names[g]}: ' + ', '.join(f'{r} {fmt(r, part_of(c, k)[r])}' for r in RESOURCES)
            for k, (n, g) in enumerate(zip(sp['parts'], sp['slr'])))
            + '; crossings ' + ', '.join(f'p{i}->p{j} {b:,} bits' for i, j, b in sp['cross']))
    for c in res:
        if c in splits:
            # Each part within its SLR's capacity.
            bad = [(sp_k, r) for sp_k, g in enumerate(splits[c]['slr']) for r in RESOURCES
                   if part_of(c, sp_k)[r] > caps[g][r] + 1e-9]
            if bad:
                over.append((c, names[splits[c]['slr'][bad[0][0]]], sorted({r for _, r in bad})))
            continue
        if all(fill(c, s) > 1 + 1e-9 for s in allowed):
            s = min(allowed, key=lambda s: fill(c, s))
            over.append((c, s['name'], [r for r in RESOURCES if res[c][r] > s[r] + 1e-9]))

    # 2. An assignment of whole copies within each SLR's fill in every resource (fold-static sll-estimate: LUT
    # sites, then LUTRAM LUTs, flops, and URAM and RAMB36 in tenths as further resources); where there is none,
    # the largest copy is left out of the assignment and spread over the room the others leave, from the SLR the
    # search gave it outwards (the placer cuts it).
    # A copy's memories count up to the largest SLR's room: past it their primitives go apart.
    def vec(x, sites, clamp=None):
        return '/'.join([str(max(0, round(sites)))] + [str(max(0, round(x[r]))) for r in LOGIC[1:]] +
                        [str(max(0, round(10 * (min(x[r], clamp[r]) if clamp else x[r])))) for r in ('uram', 'bram')])

    def estimate(sizes, caps_g, memories=True):
        if os.path.exists(report):
            os.remove(report)
        # Without `memories` the copies' memories are left to go apart (the placer balances the logic).
        mem_room = {r: max(0.0, max(x[r] for x in caps_g)) if memories else 0.0 for r in ('uram', 'bram')}
        opts = (f'{fold} schedule-only report={report} sll-estimate slr-sll-budget={budget} slr-capacities='
                + ','.join(vec(c, spl * c['lut']) for c in caps_g) + ' slr-sites='
                + ','.join(f'{c}:{vec(sizes[c], spl * sizes[c]["lut"], mem_room)}' for c in classes))
        run([a.foldsim_opt, models, f'--pass-pipeline=builtin.module(foldsim-fold-static{{{opts}}})', '-o',
             os.devnull])
        text = open(report).read()
        est_lines = text[text.index('  sll estimate:'):].split('\n')
        sec = [est_lines[0]] + list(takewhile(lambda l: l.startswith('    '), est_lines[1:]))
        wires = {}
        for l in sec:
            mw = re.match(r'    wires (\S+) (\S+) (\d+)$', l)
            if mw:
                wires[(mw.group(1), mw.group(2))] = int(mw.group(3))
        sec = [l for l in sec if not l.startswith('    wires ')]
        groups = None
        # A copy larger than every SLR's room is put whole in the largest: not an assignment within the room.
        if re.search(r'\(worst \d+, total \d+\)', '\n'.join(sec)) and \
                not any(l.startswith('    larger than every SLR') for l in sec):
            groups = []
            for g in range(len(room0)):
                mm = re.search(rf'^    slr{g} \(\d+ sites\):(.*)$', '\n'.join(sec), re.M)
                groups.append(mm.group(1).split() if mm else [])
        return text, sec, wires, groups

    def as_built():
        if os.path.exists(report):
            os.remove(report)
        run([a.foldsim_opt, models, f'--pass-pipeline=builtin.module(foldsim-fold-static{{{fold_gen} schedule-only '
             f'report={report}}})', '-o', os.devnull])
        text = open(report).read()
        start = text.index('  slr groups:')
        sec = [text[start:].split('\n')[0]] + list(takewhile(lambda l: l.startswith('    ') or l.startswith('  slr '),
                                                               text[start:].split('\n')[1:]))
        groups = []
        for g in range(len(room0)):
            mm = re.search(rf'^    slr{g} \(\d+ sites\):(.*)$', '\n'.join(sec), re.M)
            groups.append(mm.group(1).split() if mm else [])
        # Each boundary's link wires: the links between groups (`A -> B: n links, b bits[, k host cycles on w
        # wires]`, w a serialized pair's wires, else its bits) over every boundary between their groups.
        gof = {c: g for g, cs in enumerate(groups) for c in cs}
        bwires = [0] * (len(room0) - 1)
        for m in re.finditer(r'^\s+(\S+) -> (\S+): \d+ links, (\d+) bits(?:, \d+ host cycles on (\d+) wires)?', text,
                             re.M):
            x, y = gof.get(m.group(1)), gof.get(m.group(2))
            if x is None or y is None or x == y:
                continue
            w = int(m.group(4) or m.group(3))
            for b in range(min(x, y), max(x, y)):
                bwires[b] += w
        return text, sec, groups, bwires

    bwires = None
    if fpg is not None:
        # The floorplan's groups: a named SLR as named; the others (fs_slr<g>) where they fit best (the least
        # largest LUT fill over the SLRs left), the placer's best case. Links: the generation's own schedule.
        text = stext
        need = lambda cs: sum(res[c]['lut'] for c in cs if c in res)
        taken = {names.index(w): g for g, _, w in fpg if w in names}
        free = [g for g, _, w in fpg if w not in names]
        slots = [i for i in range(len(names)) if i not in taken]
        if len(free) > len(slots):
            finish(lines, f'REFUSE: the floorplan {fpath} pins {len(fpg)} SLR groups on {len(names)} SLRs')
        best = min(permutations(slots, len(free)),
                   key=lambda pm: max([need(dict((g, cs) for g, cs, _ in fpg)[g]) / full[i]['lut']
                                       for g, i in zip(free, pm)] or [0]))
        at = {**taken, **{i: g for g, i in zip(free, best)}}
        cls_of = {g: cs for g, cs, _ in fpg}
        groups = [list(cls_of[at[i]]) if i in at else [] for i in range(len(names))]
        gof = {c: i for i, cs in enumerate(groups) for c in cs}
        bwires = [0] * (len(names) - 1)
        for m in re.finditer(r'^\s+(\S+) -> (\S+): \d+ links, (\d+) bits(?:, \d+ host cycles on (\d+) wires)?', text,
                             re.M):
            x, y = gof.get(m.group(1)), gof.get(m.group(2))
            if x is None or y is None or x == y:
                continue
            for b in range(min(x, y), max(x, y)):
                bwires[b] += int(m.group(4) or m.group(3))
        wires = {}
        gsec = stext[stext.index('  slr groups:'):].split('\n') if '  slr groups:' in stext else ['']
        sec = [f'  as built (slr-groups: the generation\'s groups and serialized link wires), pinned whole by the '
               f'floorplan {fpath}'] + [l for l in takewhile(lambda l: l.startswith('    '), gsec[1:])
                                         if re.match(r'    slr\d+ \(', l)] + [
            f'    slr{at[i]} -> {names[i]} ({"named" if at[i] in taken.values() else "the placer: its best fit"}): '
            + f'lut {need(groups[i]):,.0f} ({100 * need(groups[i]) / full[i]["lut"]:.0f} % of the SLR): '
            + ' '.join(groups[i]) for i in sorted(at)] + [
            f'    {names[i]}: no group pinned' for i in range(len(names)) if i not in at]
    elif pins is not None:
        text, sec, wires, est = estimate(res_est, room0)
        unknown = sorted(c for c in pins if c not in res)
        if unknown or any(w not in names for w in pins.values()):
            finish(lines, 'REFUSE: the floorplan ' + fpath + ' pins ' + (
                f'copies this netlist does not have: {" ".join(unknown)}' if unknown else
                f'copies to SLRs the region does not name: {" ".join(sorted(set(pins.values()) - set(names)))}'))
        left = [c for c in res if c not in pins]
        if left and est is None:
            finish(lines, f'REFUSE: the floorplan {fpath} pins {len(pins)} of {len(res)} copies and the others have no '
                          f'assignment of the check\'s ({" ".join(sorted(left))})')
        eg = {c: i for i, cs in enumerate(est or []) for c in cs}
        groups = [[c for c in res if (names.index(pins[c]) if c in pins else eg.get(c)) == i] for i in range(len(names))]
        sec = [f'  as pinned: {len(pins)} of {len(res)} copies by the floorplan {fpath}'
               + (f', the other {len(left)} as the check assigns them' if left else '')] + [
            f'    {names[i]}: lut {sum(res[c]["lut"] for c in groups[i]):,.0f}, uram '
            f'{sum(res[c]["uram"] for c in groups[i]):,.0f}, bram {sum(res[c]["bram"] for c in groups[i]):,.0f}: '
            + ' '.join(sorted(groups[i])) for i in range(len(names))]
    elif grouped:
        text, sec, groups, bwires = as_built()
        wires = {}
        sec = ['  as built (slr-groups: the generation\'s groups and serialized link wires)'] + sec
    else:
        text, sec, wires, groups = estimate(res_est, room0)
    # The refold must be the generation's schedule: a compiler that does not take the generation's options the same
    # way (an older one without staging: e8, 11-07, refolded to II 2,748 for 2,931) checks another netlist.
    rii = schedule_ii(text)
    if rii != ii:
        finish(lines, f'REFUSE: the check\'s refold has II {rii}, the netlist\'s schedule II {ii}: this compiler '
                      f'({a.foldsim_opt}) does not reproduce the generation; run the check with the generation\'s')
    # No assignment of whole copies: the largest copies by logic (at most model['cut_copies']) left out one by one
    # and spread over the room the others leave.
    cuts = []
    by_logic = sorted((c for c in res if c not in splits),
                      key=lambda c: -max(res[c][r] / room0[0][r] for r in LOGIC if room0[0][r] > 0))
    # Guide (--slr-policy guide, any SLR): a copy past every SLR is cut by the placer, as a copy left out of the
    # assignment is (its own cut by Rent's rule, its links over the boundary): left out from the start.
    guide = a.slr_policy == 'guide' and a.copy_cap == 'any'
    forced = [c for c, _, _ in over] if guide and mode == 'netlist' and not grouped and pins is None else []
    # The other copies within the SLRs' balanced share (the placer balances the SLRs' fill: each SLR at most the
    # region's fill of the whole design plus model['balance_slack']), the cut copies filling the room left.
    tot_full = {r: sum(c[r] for c in full) for r in RESOURCES}
    u = {r: (sum(x[r] for x in res.values()) + level_all[r]) / tot_full[r] if tot_full[r] else 0.0
         for r in RESOURCES}
    balanced = [{r: min(room0[g][r], (u[r] + model.get('balance_slack', 0.05)) * full[g][r] - top_spread[g][r])
                 for r in RESOURCES} for g in range(len(full))]
    if forced:
        cuts = list(forced)
        _, sec2, _, groups = estimate(dict(res_est, **{c: new_acc() for c in cuts}), balanced, memories=False)
        sec += ['    (past every SLR: ' + ', '.join(cuts) + ' left out, spread over the room the others leave)'] \
            + sec2[1:]
    while groups is None and mode == 'netlist' and (not over or guide) and \
            len(cuts) < len(forced) + model.get('cut_copies', 2):
        cuts.append(next(c for c in by_logic if c not in cuts))
        _, sec2, _, groups = estimate(dict(res_est, **{c: new_acc() for c in cuts}), balanced, memories=False)
        sec += ['    (no whole assignment: ' + ', '.join(cuts) + ' left out, spread over the room the others leave)'] \
            + sec2[1:]
    cut_copy = cuts[-1] if cuts else None
    lines += sec
    largest = big[0]
    lines.append(f'{name}: largest class copy {largest}: ' + ', '.join(
        f'{s["name"]} {100 * max(res[largest][r] / s[r] if s[r] else 0 for r in RESOURCES):.0f} %' for s in caps)
        + ' of the SLR\'s capacity (its binding resource)')
    shares = slls = failed = None
    group_over = []
    # Memories go apart (a copy's primitives where there is room): within the region's, at the fill.
    mem_over = [r for r in ('uram', 'bram') if sum(x[r] for x in res.values()) > sum(x[r] for x in room_whole) + 1e-9]
    # The whole design against the region at the placer's fill (the placed builds: 66-74 % of its LUTs).
    region_fill = {r: (sum(x[r] for x in res.values()) + level_all[r]) / sum(c[r] for c in full)
                   for r in LOGIC if sum(c[r] for c in full)}
    # The placer fills an SLR's room to `fill` with whole copies, the region as a whole to `region_fill` (placed
    # builds 66-74 % of its LUTs; r16c failed partitioning at 84 %).
    region_cap = {r: model.get('region_fill', {}).get(r, fill_of[r]) for r in LOGIC}
    lines.append('  the design over the region: ' + ', '.join(f'{r} {100 * f:.0f} %' for r, f in region_fill.items())
                 + ' (region fill ' + ', '.join(f'{r} {100 * region_cap[r]:.0f} %' for r in LOGIC) + ')')
    fill_over = [r for r, f in region_fill.items() if f > region_cap[r] + 1e-9]
    if groups is not None:
        shares = {c: {r: [float(c in g) for g in groups] for r in RESOURCES} for c in classes}
        # A cut copy fills the SLRs up to the region's fill (the placer fills past an SLR's whole-copy room to
        # place it).
        roomr = [{r: (region_cap[r] * full[g][r] - top_spread[g][r]) if r in LOGIC else room_whole[g][r]
                  for r in RESOURCES} for g in range(len(groups))]
        room = [{r: roomr[g][r] - sum(res[c][r] for c in groups[g] if c not in cuts and c not in splits)
                 - sum(part_of(c, k)[r] for c, sp in splits.items() for k, h in enumerate(sp['slr']) if h == g)
                 for r in RESOURCES} for g in range(len(groups))]
        for c, sp in splits.items():
            shares[c] = {r: [sum(sp['frac'][r][k] for k, h in enumerate(sp['slr']) if h == g)
                             for g in range(len(groups))] for r in RESOURCES}
        failed = None
        # As built (slr-groups): every group within its SLR's room (the fold placed them by its own estimate).
        group_over = [(names[g], r) for g in range(len(groups)) for r in RESOURCES if room[g][r] < -1e-9] \
            if grouped or pins is not None else []
        for c in cuts:
            home = next(g for g, cs in enumerate(groups) if c in cs)
            use = [{r: roomr[g][r] - room[g][r] + top_spread[g][r] for r in RESOURCES} for g in range(len(groups))]
            shares[c] = distribute(res[c], room, home, use, full)
            if shares[c] is None:
                failed = c
                break
            room = [{r: room[g][r] - res[c][r] * shares[c][r][g] for r in RESOURCES} for g in range(len(groups))]
        if failed is None:
            for g, s in enumerate(full):
                use = {r: sum(res[c][r] * shares[c][r][g] for c in classes) + top_spread[g][r] for r in RESOURCES}
                lines.append(f'    {s["name"]} as placed: ' + ', '.join(
                    f'{r} {fmt(r, use[r])} ({100 * use[r] / s[r]:.0f} %)' if s[r] else f'{r} 0' for r in RESOURCES))
            for c in cuts:
                lines.append(f'    {c} cut over the SLRs: ' + ', '.join(
                    f'{s["name"]} {100 * x:.0f} %' for s, x in zip(full, shares[c]['lut'])) + ' of its logic')
            if model:
                vm = None
                if a.vmem_engines != 'flat' and 'noc' in region:
                    vm, vmem_rows = vmem_slls(vmem_controllers(gdir, stext), shares, top_spread, names,
                                              region['noc'], a.vmem_engines, a.vmem_masters,
                                              vpins if a.vmem_engines == 'slr' else None,
                                              (ep_slr,) if ep_res else ())
                    vmem_cross = (sum(1 for r in vmem_rows if r['cls'] and sum(r['slls']) > 0.5),
                                  [r for r in vmem_rows if r['cls']])
                    mrow = [r for r in vmem_rows if r['name'] == 'masters' and not r['cls']]
                    vmem_rows = [r for r in vmem_rows if r not in mrow]
                    if vpins is not None:
                        lines.append(f'  virtual memories pinned by the floorplan {fpath} (vmem_ports.py --floorplan): '
                                     f'{len(vpins["ctrls"])} controllers, {len(vpins["masters"])} master shares'
                                     + ('' if a.vmem_engines == 'slr' else
                                        f'; NOT as given: --vmem-engines {a.vmem_engines}'))
                    if mrow:
                        lines.append('  virtual-memory masters per SLR (--vmem-engines slr, shared in their SLR): '
                                     + ', '.join(f'{k} {v}' for k, v in mrow[0]['masters'].items()))
                    # Where the controllers sit (their LUTs and RAMB36 by the kernel fit, if any): per die.
                    kk = region.get('kernel', {})
                    if 'ctl_lut_scale' in kk:
                        built = ctl_scaled(os.path.join(gdir, 'foldsim_sim.json'), kk)
                        die = defaultdict(lambda: [0.0, 0.0])
                        for row, c in zip(vmem_rows, built) if not any('group' in c for c in built) else \
                                [(dict(slr=names[c['group']]), c) for c in built]:
                            die[row['slr']][0] += c['logic'] + c['lutram']
                            die[row['slr']][1] += c['bram']
                        lines.append('  kernel controllers as placed: ' + ', '.join(
                            f'{n} LUT {v[0]:,.0f} RAMB36 {v[1]:,.1f}' for n, v in sorted(die.items())))
                    by_slr = defaultdict(lambda: [0, 0])
                    for r in vmem_rows:
                        by_slr[r['slr']][0] += 1
                    lines.append(f'  virtual memories (--vmem-engines {a.vmem_engines}): {len(vmem_rows)} controllers, '
                                 + ', '.join(f'{k} {v[0]}' for k, v in sorted(by_slr.items())))
                elif a.vmem_engines != 'flat':
                    lines.append(f'  virtual memories: the region ({region_path}) has no noc section: the fitted '
                                 'flat term (sll_per_vmem_bit x port bits at every boundary)')
                slls = boundary_slls(shares, res, wires, top_spread, model, vmem_bits(gdir), splits,
                                     None if grouped else port_links(stext, wires), vm)
                if grouped:
                    # The generation's own link wires over each boundary (serialized links a k-th): one SLL a wire.
                    slls = [(float(bwires[b]) if b < len(bwires) else 0.0, ct, sm) for b, (_, ct, sm) in enumerate(slls)]
                    # As built (fold-static's count of the groups' ports, each net once over its span: the links,
                    # the controls, the environment and every port between the level and the classes, their
                    # virtual memories' too): that count in place of the link wires and the virtual memories' term.
                    built = re.search(r'slr boundaries built \(group port bits[^)]*\):((?: \d+-\d+ \d+ \(model \d+\))+)',
                                      stext)
                    if built:
                        bb = {int(x): int(v) for x, v in re.findall(r' (\d+)-\d+ (\d+) \(model', built.group(1))}
                        slls = [(float(bb.get(b, lk)), ct, max(0.0, sm - (vm[b] if vm is not None else 0.0)))
                                for b, (lk, ct, sm) in enumerate(slls)]
                        lines.append('    (links: the group ports as built, fold-static\'s count; the virtual '
                                     'memories\' ports in it)')
                if ep_res:
                    # The pinned endpoint's port bundle: its wires from the class that drives them (the top's model,
                    # where the assignment puts it) to the endpoint's SLR, a port wire's SLLs at each boundary between.
                    ebits, owner = endpoint_bits(gdir)
                    kp = (region.get('noc') or {}).get('sll_per_port_bit', (region.get('noc') or {}).get('sll_per_bit', 1.0))
                    tl = sum(t['lut'] for t in top_spread) or 1.0
                    dist = shares[owner]['lut'] if owner in shares else [t['lut'] / tl for t in top_spread]
                    e = names.index(ep_slr)
                    ecross = [ebits * kp * sum(d for i, d in enumerate(dist) if (i <= b) != (e <= b)) for b in range(len(slls))]
                    slls = [(lk, ct, sm + ecross[b]) for b, (lk, ct, sm) in enumerate(slls)]
                    lines.append(f'  folded memory endpoint pinned in {ep_slr} (FOLDSIM_MEM_ENDPOINT_SLR): '
                                 f'{fmt("lut", ep_res["lut"])} LUT, {ep_res["bram"]:,.1f} RAMB36 there; its port bundle '
                                 f'{ebits:,} wires from {owner or "the level"}: '
                                 + ', '.join(f'{names[b]}-{names[b + 1]} {x:,.0f} SLLs' for b, x in enumerate(ecross)))
                for b, (lk, ct, sm) in enumerate(slls):
                    lines.append(f'    boundary {names[b]}-{names[b + 1]}: {lk + ct + sm:,.0f} SLLs projected '
                                 f'(links {lk:,.0f}, cut copies {ct:,.0f}{" and split crossings" if splits else ""}, '
                                 f'simulator level and kernel {sm:,.0f}'
                                 + (f', of which virtual memories {vm[b]:,.0f}' if vm is not None else '') + ')')
    if a.plan:
        # The global plan: the region's caps (the margin) less the simulator level's spread share.
        room_p = [{r: caps[g][r] - top_spread[g][r] for r in RESOURCES} for g in range(len(caps))]
        other = model.get('other_slls', 0.0) + model.get('sll_per_vmem_bit', 0.0) * vmem_bits(gdir)
        at, pl = plan(res, splits, port_links(stext, wires), room_p, model, other)
        if at is None:
            lines.append('  plan: no assignment of the copies and split parts within the SLRs\' caps; the closest past them: '
                         + ', '.join(f'{names[g]} {r} {fmt(r, u)} > {fmt(r, c_)}' for g, r, u, c_ in PLAN_OVER))
        else:
            for g, s_ in enumerate(names):
                lines.append(f'  plan {s_}: ' + ' '.join(sorted(c if k is None else f'{c}_p{k}' for (c, k), h in
                                                              at.items() if h == g)))
            lines.append('  plan SLLs: ' + ', '.join(f'{names[b]}-{names[b + 1]} {x:,.0f}' for b, x in enumerate(pl)))
            with open(a.plan, 'w') as f:
                f.write('# Generated by foldsim_sll_check.py --plan: split parts in pblocks of their SLR, every other '
                        'copy a soft USER_SLR_ASSIGNMENT (run with FOLDSIM_SLR_PBLOCKS=0).\n')
                for (c, k), h in sorted(at.items(), key=lambda x: (x[0][0], -1 if x[0][1] is None else x[0][1])):
                    cell = f'fs_split_{c}_static_p{k}' if k is not None else f'{c}_copy'
                    f.write(f'set c [get_cells -quiet -hierarchical {cell}]\n'
                            f'if {{[llength $c] == 1}} {{ set_property USER_SLR_ASSIGNMENT {names[h]} $c'
                            + (f'; fs_slr_pblock $c {names[h]}' if k is not None else '') + ' }\n')
    if a.json:
        json.dump(dict(name=name, ii=ii, mode=mode, copies=res, top=top_share, glue={str(g): x for g, x in glue.items()}, top_kernel=KERNEL.get('placed'), level_slr=level_slr, wires=[[x, y, w] for (x, y), w in
                                                                                     wires.items()],
                       assignment=groups, cuts=cuts, shares=shares,
                       slls=slls, over=[c for c, _, _ in over], caps=caps, margin=region.get('margin', 1.0)),
                  open(a.json, 'w'), indent=1)
    if mode != 'netlist':
        finish(lines, 'ESTIMATE (schedule resources, not a verdict): '
                      + ('an assignment within the SLRs' if groups is not None else 'no assignment'))
    # Primitive shapes, not only totals: an ultra RAM's cascade is one vertical run of a URAM column's sites, and the
    # placer finds none for a chain past the region's run (16 SMs, 11-14: a chain of 32 in SLR0 at 50 % of its URAM).
    tall = tall_uram_chains(sim, region.get('uram_cascade_max', 8)) if mode == 'netlist' else []
    if tall:
        lines.append(f'  URAM cascades past the region\'s {region.get("uram_cascade_max", 8)}: ' +
                     ', '.join(f'{n} ({h})' for n, h in tall[:6]) + (' ...' if len(tall) > 6 else ''))
    if tall:
        verdict = (f'REFUSE: {len(tall)} ultra RAM cascades past the region\'s {region.get("uram_cascade_max", 8)} '
                   'URAM288 (no legal place in a URAM column: rebuild with foldsim-fold-static uram-cascade-max)')
    elif over and not guide:
        verdict = 'REFUSE: ' + '; '.join(f'{c} fits no SLR whole (the nearest, {s}: over its {"/".join(r)})'
                                         for c, s, r in over) + \
            ' (a copy past its SLR is cut by the placer, its SLLs unknown: r16c failed so)'
    elif grouped and group_over:
        verdict = 'REFUSE: the generation\'s SLR groups past their SLRs\' room: ' + ', '.join(
            f'{n} {r}' for n, r in group_over)
    elif pins is not None and group_over:
        verdict = 'REFUSE: the pinned copies past their SLRs\' room: ' + ', '.join(f'{n} {r}' for n, r in group_over)
    elif fill_over:
        verdict = 'REFUSE: the design\'s ' + ', '.join(f'{r} {100 * region_fill[r]:.0f} %' for r in fill_over) + \
            ' of the region, past the placement fill (' + ', '.join(f'{100 * region_cap[r]:.0f} %' for r in fill_over) + \
            '; r16c failed placement at 84 % of its LUTs)'
    elif mem_over:
        verdict = f'REFUSE: the copies\' {"/".join(mem_over)} past the region\'s at the placement fill'
    elif groups is None:
        verdict = 'REFUSE: no assignment of the copies within the SLRs\' fill, even with the largest cut'
    elif failed is not None:
        verdict = f'REFUSE: {failed} does not fit the room the other copies leave in the SLRs'
    elif slls is None:
        verdict = 'OK: an assignment within the SLRs (no placement model in the region: SLLs not projected)'
    elif not slls:
        verdict = 'OK: within the region (one SLR: no boundary to cross)'
    else:
        worst = max(sum(x) for x in slls)
        wb = max(range(len(slls)), key=lambda b: sum(slls[b]))
        where = f'{names[wb]}-{names[wb + 1]}'
        cutn = f'; {", ".join(cuts)} cut over SLRs' if cuts else ''
        if worst > region.get('sll_per_boundary', budget):
            verdict = f'REFUSE: {worst:,.0f} SLLs projected over {where}, past its {region.get("sll_per_boundary")}' \
                      + cutn
        elif worst > budget or cuts:
            verdict = f'WARN: {worst:,.0f} SLLs projected over {where} (budget {budget}){cutn}'
        else:
            verdict = f'OK: {worst:,.0f} SLLs projected over {where}, within the {budget} budget'
    # Memory paths that cross an SLR boundary (S28's rule: none). S28: each path of the tree, from the netlist and
    # the floorplan; else the kernel controllers whose port wires the projection above takes over a boundary.
    mp = s28_memory_paths(gdir, fpath)
    if mp is not None:
        lines.append(f'  memory paths (S28): {len(mp["paths"])}, {mp["crossings"]} crossing an SLR boundary '
                     f'({mp["bits"]:,} bits)')
        for x, y, bits, cr in mp['paths']:
            if cr:
                lines.append(f'    crossing: {x} -> {y} ({bits} bits)')
        if mp['missing']:
            lines.append('    not in the netlist: ' + ', '.join(mp['missing']))
        if (mp['crossings'] or mp['missing']) and not verdict.startswith('REFUSE'):
            verdict = (f'REFUSE: {mp["crossings"]} memory paths cross an SLR boundary ({mp["bits"]:,} bits)'
                       + (f', {len(mp["missing"])} S28 units missing' if mp['missing'] else '')
                       + ' (S28: each region\'s memory tree stays in its SLR)')
    elif vmem_cross is not None:
        lines.append(f'  memory paths (kernel controllers): {len(vmem_cross[1])}, {vmem_cross[0]} crossing an SLR '
                     'boundary (port wires projected over a boundary)')
    finish(lines, verdict)


if __name__ == '__main__':
    try:
        main()
    except subprocess.CalledProcessError as e:
        sys.stderr.write(e.stderr[-3000:] if e.stderr else str(e))
        sys.exit(2)
