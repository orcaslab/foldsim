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

"""Each class's share of its SLR group module's own logic, as a generation built it: the input of
foldsim-fold-static's slr-glue-measured (the groups' glue charged to the classes placed in them).

foldsim_slr_glue.py <gen dir> [--region R.json] [-o glue.json]

An SLR group module (foldsim_sim_slr<g>) holds, beside the class copies and the links' memories (which slr-charge-links
charges), its own logic: the links' read selects and serializers, the sequencers, the crossing registers, the rings
(slr-group-vmem), the environment's frames. Each op's LUTs (foldsim_cost's count, as the fit check's) go to the named
sinks whose fan-in cones hold it -- registers, memory write and read ports, the module's outputs, instance inputs --
split evenly over the sinks that reach it; a sink is its reader class's (a `<producer>_..._to_<reader>_...` name),
else the class its name starts with or ends with (`..._<class>`, `..._<class>_<k>`); the rest is the group's, spread
over its classes by their own shares. Each module's attribution is scaled to its counted logic (the post-pass refunds
and the level scale, foldsim_cost.LEVEL_LOGIC_SYNTH, as the fit count), then with --region to placed LUTs (its
netlist_scales' level logic and placed_per_synthesized, as foldsim_sll_check prices the level). The module's memories
not owned by a link (foldsim_sll_check's owner) are LUTRAM LUTs of the class they name, else the group's.

Writes {"source", "scale", "classes": {class: {"lut", "lutram", "groups": {g: lut}}}, "groups": {g: {"lut", "lutram",
"unattributed"}}}."""

import argparse
import collections
import json
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import foldsim_cost  # noqa: E402
import foldsim_sll_check  # noqa: E402

HDR = re.compile(r'^\s*hw\.module(?:\s+private)?\s+@([\w$.]+)\((.*)\)')


def sinks_and_defs(sim, modules):
    """{module: ({value: operands of a combinational op}, {sink name: [values]})} of `modules` in `sim`."""
    out = {m: ({}, collections.defaultdict(list)) for m in modules}
    cur, outs = None, []
    for line in open(sim):
        s = line.strip()
        if s.startswith('hw.module'):
            m = HDR.match(line)
            cur = m.group(1) if m and m.group(1) in out else None
            if cur:
                outs = re.findall(r'out\s+("?[\w$.]+"?)\s*:', m.group(2))
            continue
        if not cur:
            continue
        defs, sinks = out[cur]
        if s.startswith('hw.output'):
            for o, v in zip(outs, re.findall(foldsim_cost.SSA, s.split(' : ')[0])):
                sinks[o.strip('"')].append(v)
            cur = None
            continue
        if s.startswith('seq.firmem.write_port'):
            mm = re.match(r'seq\.firmem\.write_port\s+(' + foldsim_cost.SSA + r')\[', s)
            sinks[mm.group(1).lstrip('%')].extend(re.findall(foldsim_cost.SSA, s.split(' : ')[0])[1:])
            continue
        if ' = ' not in s or not s.startswith('%'):
            continue
        lhs, rhs = s.split(' = ', 1)
        op = rhs.split()[0]
        res = re.findall(foldsim_cost.SSA, lhs)
        opnds = re.findall(foldsim_cost.SSA, rhs.split(' : ')[0])
        if op in foldsim_cost.REGS:
            sinks[res[0].lstrip('%')].extend(opnds[:1] + opnds[2:] if op.startswith('seq.compreg') else opnds[:1])
        elif op == 'seq.firmem.read_port':
            mm = re.search(r'(' + foldsim_cost.SSA + r')\[', rhs)
            sinks[mm.group(1).lstrip('%')].extend(v for v in opnds if v != mm.group(1))
        elif op == 'hw.instance':
            mm = re.search(r'hw\.instance\s+"([^"]*)"', rhs)
            sinks[mm.group(1)].extend(opnds)
        elif op != 'seq.firmem':
            for r in res:
                defs[r] = tuple(opnds)
    return out


def class_of(name, copies):
    """The class a sink's name belongs to: its reader's (`_to_<c>`), else the one it starts with, else ends with."""
    name = re.sub(r'2F', '/', name)
    for c in copies:
        if f'_to_{c}_' in name or name.endswith(f'_to_{c}'):
            return c
    for c in copies:
        if name.startswith(c + '_'):
            return c
    for c in copies:
        if re.search(rf'_{re.escape(c)}(_\d+)?$', name):
            return c
    return None


def main():
    ap = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    ap.add_argument('gen')
    ap.add_argument('--region', help='the SLR region (netlist_scales, placed_per_synthesized): placed LUTs; '
                                     'without it, counted LUTs')
    ap.add_argument('-o', '--out', default='-')
    a = ap.parse_args()
    sim = next((p for p in (os.path.join(a.gen, 'gen', 'foldsim_sim.mlir'), os.path.join(a.gen, 'foldsim_sim.mlir'))
                if os.path.exists(p)), None)
    if not sim:
        sys.exit(f'{a.gen}: no foldsim_sim.mlir')
    foldsim_cost.OP_COSTS = {}
    mods, _ = foldsim_cost.parse(sim, count=True)
    costs, foldsim_cost.OP_COSTS = foldsim_cost.OP_COSTS, None
    statics = {m for m in mods if m.endswith('_static')}
    copies = sorted({s[:-len('_static')] for s in statics}, key=len, reverse=True)
    groups = {int(g.group(1)): ch for ch, _ in mods.get('foldsim_sim', foldsim_cost.Mod('x', '')).insts
              for g in [re.fullmatch(r'foldsim_sim_slr(\d+)', ch)] if g and ch in mods}
    reads = foldsim_cost.array_reads(sim, list(groups.values())) if groups else {}
    scale = {'logic': 1.0, 'lutram': 1.0}
    if a.region:
        region = json.load(open(a.region))
        part = (region.get('netlist_scales') or {}).get('level') or {}
        pl = region.get('placed_per_synthesized', {})
        scale = {'logic': part.get('logic', region.get('netlist_lut_scale', 1.0)) * pl.get('lut', 1.0),
                 'lutram': part.get('lutram', region.get('netlist_lutram_scale', 1.0)) * pl.get('lutram', 1.0)}
    owner = lambda n: next((c for c in copies if f'_to_{c}_' in n or n.endswith(f'_to_{c}')), None) or \
        next((c for c in copies if n.startswith(c + '_')), None)
    graph = sinks_and_defs(sim, set(groups.values()))
    out = {'source': os.path.abspath(a.gen), 'scale': scale, 'classes': {}, 'groups': {}}
    for g, mname in sorted(groups.items()):
        m = mods[mname]
        defs, sinks = graph[mname]
        reach = collections.Counter()
        cones = {}
        for k, vals in sinks.items():
            seen, st = set(), list(vals)
            while st:
                v = st.pop()
                if v in seen or v not in defs:
                    continue
                seen.add(v)
                st.extend(defs[v])
            cones[k] = [v for v in seen if (mname, v) in costs]
            for v in cones[k]:
                reach[v] += 1
        share = collections.Counter()
        for k, c in cones.items():
            who = class_of(k, copies) or ''
            for v in c:
                share[who] += costs[(mname, v)] / reach[v]
        counted = foldsim_cost.LEVEL_LOGIC_SYNTH * sum(v for k, v in m.lut.items() if k != 'array_get') + \
            reads.get(mname, (0.0, {}))[0]
        tot = sum(share.values())
        f = counted / tot if tot else 0.0
        lutram = collections.Counter()
        for rec in m.mems:
            if owner(rec[0]):
                continue
            acc = foldsim_sll_check.new_acc()
            foldsim_sll_check.add_memory(acc, rec)
            lutram[class_of(rec[0], copies) or ''] += acc['lutram']
        mine = [c for c in share if c] + [c for c in lutram if c and c not in share]
        rest, rest_ram = share.pop('', 0.0) * f, lutram.pop('', 0.0)
        own = sum(share.values())
        for c in mine:
            # (A class's sinks in another group's module, a link's far end: its own, wherever it goes.)
            w = share.get(c, 0.0) / own if own else 1.0 / len(mine)
            x = out['classes'].setdefault(c, {'lut': 0.0, 'lutram': 0.0, 'groups': {}})
            lut = (share.get(c, 0.0) * f + rest * w) * scale['logic']
            x['lut'] = round(x['lut'] + lut, 1)
            x['lutram'] = round(x['lutram'] + (lutram.get(c, 0.0) + rest_ram * w) * scale['lutram'], 1)
            x['groups'][str(g)] = round(lut, 1)
        out['groups'][str(g)] = {'lut': round(counted * scale['logic'], 1),
                                 'lutram': round((sum(lutram.values()) + rest_ram) * scale['lutram'], 1),
                                 'unattributed': round(rest * scale['logic'], 1)}
    text = json.dumps(out, indent=1, sort_keys=True)
    if a.out == '-':
        print(text)
    else:
        open(a.out, 'w').write(text + '\n')
        for g, x in sorted(out['groups'].items()):
            print(f'group {g}: lut {x["lut"]:,.0f} (unattributed {x["unattributed"]:,.0f}), lutram {x["lutram"]:,.0f}')


if __name__ == '__main__':
    main()
