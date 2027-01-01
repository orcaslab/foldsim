#!/usr/bin/env python3
"""Class discovery on the imported design (foldsim --discover, fsim).

The import (circt-verilog, its modules deduplicated by hw-dedup) leaves one
hw.module per group of instances whose logic is the same: parameters that
only name an instance in messages and assertions (instance IDs, bank numbers)
no longer split a definition, and a definition's parameter sets that differ
in logic are modules of their own. So a module is a group: its instances are
its hw.instance uses through the hierarchy, its size is the ops it and its
instances' modules hold, and its state is a register, a memory, a clocked
call or LLHD left in it or below. foldsim-opt's foldsim-discovery-stats
writes these per module (JSON); this chooses the classes from them, each a
module, which foldsim-extract-models takes by name.

usage: foldsim_discover.py --stats <stats.json> --top <top> --out <discovery.json>
                           [--exclude DEF] [--reuse-min N] [--split-parts N]
                           [--split-min N] [--split-policy cost|even]
(and as a module: foldsim.py's --discover.)
"""
import argparse
import collections
import json
import os
import re
import sys

# The policy. On a CPU an instance of a class costs an evaluation and the
# copies of its links every cycle, and a class's outputs that depend on its
# inputs in the same cycle (no register between) are settled in level order;
# what a class buys is its compilation shared by its instances, and its own
# compilation beside the others'. So:
#  * Shared classes. A group with state whose instances are at least two per
#    instance of the class around them (the top's: the design) and each of at
#    least REUSE_MIN ops: compiled once instead of once per copy. Groups are
#    taken outermost first, so a class's parts that it has once per instance
#    stay in it (they are compiled once with it already). All instances of a
#    class are in instances of one class (or all in the top's unit): nest mode
#    runs a class under one parent class.
#  * Split classes. A unit (the top's own logic, or a class's own logic,
#    without the classes inside it) should be within the bound, SPLIT_PARTS-th
#    of the design's compiled logic (and at least SPLIT_MIN ops): the backend
#    compiles the units side by side, so the build takes about its largest
#    unit's time, and the threads share the units out. By cost (the default,
#    below): the cheapest set of cuts for the simulator. Even (the first
#    policy): while a unit is over the bound, the subtree of the largest such
#    unit that cuts it most evenly (with state, and leaving both parts at
#    least SPLIT_MIN ops) becomes a class.
# A group without state never becomes a class: every output of it would be a
# combinational one, an extra level to settle for nothing it shares.
# Sizes are ops of the imported design (each instance one op), the logic the
# backend compiles. The thresholds were set in the syntax nodes of the SV
# (6000, 12000) the first discovery counted; on Vortex (c1, c4, a100) a
# group's ops are OPS_PER_NODE of its nodes (medians 0.115 to 0.13 by
# configuration, 0.10 to 0.14 for the groups that were classes), so these are
# those thresholds in ops. The ratio is the logic's: wide datapaths hold more
# ops per node (a command processor's DMA and register file, 0.2 to 0.28), so
# a group near a threshold or a cost tie may be cut where the node count
# left it whole; ops are what the backend compiles and evaluates.
OPS_PER_NODE = 0.12
REUSE_MIN = int(6000 * OPS_PER_NODE)
SPLIT_PARTS = 16
SPLIT_MIN = int(12000 * OPS_PER_NODE)

# The split classes by cost (the default policy): the set of subtrees to cut
# that costs the simulator least per cycle while it keeps every unit about
# within the bound above (1/SPLIT_PARTS of the design's compiled logic, at
# least SPLIT_MIN ops). A cut costs, per instance and cycle (ns on the
# engine, docs/cpu_backend.md 2.1; Vortex profiles, FSIM_PROFILE):
#  * UNIT_NS: one more instance to tick, and its share of the edge's
#    synchronization (an instance whose edge does nothing still costs ~20 ns);
#  * PORT_NS per boundary port: a link, copied every cycle (ports as written:
#    foldsim-discovery-stats counts the ports the import splits a port into,
#    or adds to read an output back, as the one port they came from);
#  * GLUE_NS if it holds classes: its netlist is one more instance;
#  * if some of its outputs depend on its inputs in the same cycle (Mealy
#    outputs, foldsim-discovery-stats): combinational evaluations of its
#    unit, about min(1.2, 0.25 + 0.06 per Mealy output) a cycle, each
#    EVAL_NS + NODE_NS per thousand ops of the unit, DPI_NS per call of a
#    DPI import its combinational logic makes (`sim.func.dpi.call` without a
#    clock: a unit runs its combinational logic again at each evaluation,
#    and a call is work the op count does not see), and LEVEL_NS for the
#    level its outputs may add to the combinational phase.
# A unit over the bound costs EXCESS_NS per thousand ops over it: the work a
# thread waits for at the edge, the compilation the build waits for. Every
# group with state and plain ports of at least REUSE_MIN ops, or with DPI
# calls in its combinational logic, may be cut, except the glue around a
# shared class's instances (discover()); the choice
# is exact (a dynamic program over the hierarchy). So a cut falls where the
# logic is a unit of its own: a narrow boundary, registered outputs, no class
# inside that would leave its parent as glue; a large unit that only costly
# cuts would divide stays whole. NODE_NS and EXCESS_NS were 2.5 and 9 per
# thousand syntax nodes: per thousand ops, those over OPS_PER_NODE. DPI_NS:
# Vortex's TCU dot product (VX_tcu_fedp_tfr_dpi, one call in an always @(*))
# costs ~47 ns per instance and cycle as a class of its own, ~22 ns of it the
# call (FSIM_PROFILE); FOLDSIM_DPI_NS sets it, 0 leaves calls out of the cost.
UNIT_NS = 25.0
PORT_NS = 1.0
GLUE_NS = 20.0
EVAL_NS = 25.0
NODE_NS = 2.5 / OPS_PER_NODE
LEVEL_NS = 20.0
EXCESS_NS = 9.0 / OPS_PER_NODE
DPI_NS = float(os.environ.get("FOLDSIM_DPI_NS", "25"))
DPI_STEP = 0.5  # the cost model's resolution in DPI calls (DPI_NS * 1.2 * 0.25: ~7.5 ns a unit at most)
SPLIT_POLICIES = ("cost", "even")


def comb_evals(mealy):
    """A unit's combinational evaluations per cycle, from its Mealy outputs."""
    return min(1.2, 0.25 + 0.06 * mealy) if mealy else 0.0


def unit_cost(mealy, size, dpi=0.0):
    """A unit's combinational evaluations, per cycle (ns); dpi: the DPI calls
    its combinational logic makes per evaluation."""
    e = comb_evals(mealy)
    return e * (EVAL_NS + NODE_NS * size / 1000.0 + DPI_NS * dpi) + (LEVEL_NS if e else 0.0)


def cut_cost(mealy, ports, size, nested, dpi=0.0):
    """A cut's cost per instance and cycle (ns): see above."""
    return UNIT_NS + PORT_NS * ports + (GLUE_NS if nested else 0.0) + unit_cost(mealy, size, dpi)


def excess_cost(size, bound):
    return EXCESS_NS * max(0, size - bound) / 1000.0


def cost_splits(root, kids, own, chosen_at, candidate, boundary_of, bound, root_mealy=0, own_dpi=lambda n: 0.0):
    """The cheapest set of subtrees to cut under root (one unit: the top's, or
    a class's): [nodes], cost. kids(n): n's children; own(n): the ops of n's
    own body; chosen_at(n): n is a class already (a unit of its own);
    candidate(n): n may be cut; boundary_of(n): (Mealy outputs, ports);
    root_mealy: root's Mealy outputs; own_dpi(n): the DPI calls n's own
    combinational logic makes per evaluation.

    For each node, the Pareto front of (ops left in its unit, cost, whether
    a class is below it, -, DPI calls left in its unit) over the choices
    below it."""
    span = max(1, bound // 100)  # the front keeps one point per span of sizes
    useful = {}

    def has(n):  # a candidate or a class at or below n
        if id(n) not in useful:
            useful[id(n)] = chosen_at(n) or candidate(n) or any([has(c) for c in kids(n)])
        return useful[id(n)]

    def prune(pts):
        out = []
        for key in sorted({(p[2], p[4]) for p in pts}):
            best, anchor, k = None, None, len(out)
            for p in sorted((p for p in pts if (p[2], p[4]) == key), key=lambda p: (p[0], p[1])):
                if best is not None and p[1] >= best:
                    continue  # dominated: larger and no cheaper
                if anchor is not None and p[0] - anchor < span and len(out) > k:
                    out[-1] = p  # in the same span: the cheaper one stands for both
                else:
                    out.append(p)
                    anchor = p[0]
                best = p[1]
        return out

    def calls(x):  # DPI calls on a grid of DPI_STEP: the front keeps one point per step
        return round(x / DPI_STEP) * DPI_STEP

    def front(n):
        size, dpi = own(n), own_dpi(n)
        inner = []
        for c in kids(n):
            if chosen_at(c):
                inner.append([(0, 0.0, True, None, 0.0)])
            elif not has(c):
                size += subtree(c)
                dpi += subtree_dpi(c)
            else:
                f = front(c)
                opts = [(e[0], e[1], e[2], ("keep", e), e[4]) for e in f]
                if candidate(c):
                    mealy, ports = boundary_of(c)
                    cut = lambda e: e[1] + cut_cost(mealy, ports, e[0], e[2], e[4]) + excess_cost(e[0], bound)
                    e = min(f, key=cut)
                    opts.append((0, cut(e), True, ("cut", c, e), 0.0))
                inner.append(prune(opts))
        pts = [(size, 0.0, False, None, calls(dpi))]
        for opts in inner:
            pts = prune([(a[0] + b[0], a[1] + b[1], a[2] or b[2], (a[3], b[3]), calls(a[4] + b[4]))
                         for a in pts for b in opts])
        return pts

    sizes, dpis = {}, {}

    def subtree(n):
        if id(n) not in sizes:
            sizes[id(n)] = own(n) + sum(subtree(c) for c in kids(n))
        return sizes[id(n)]

    def subtree_dpi(n):
        if id(n) not in dpis:
            dpis[id(n)] = own_dpi(n) + sum(subtree_dpi(c) for c in kids(n))
        return dpis[id(n)]

    pts = front(root)
    close = lambda e: e[1] + excess_cost(e[0], bound) + unit_cost(root_mealy, e[0], e[4])
    best = min(pts, key=close)
    cuts, stack = [], [best[3]]
    while stack:
        b = stack.pop()
        if b is None:
            continue
        if isinstance(b[0], str):
            if b[0] == "cut":
                cuts.append(b[1])
            stack.append(b[-1][3])
        else:
            stack.extend(b)
    return cuts, close(best)


# ---------------------------------------------------------------- the design

MODULE_RE = re.compile(r"\b(?:module|macromodule|program)\s+(?:automatic\s+|static\s+)?([A-Za-z_][\w$]*)")


class Design:
    """foldsim-discovery-stats' report: {module: info}, and each module's
    definition (the SV module it was elaborated from)."""

    def __init__(self, stats):
        self.mods = stats["modules"]
        self._defs = {}
        self._lines = {}

    def definition(self, sym):
        """The definition's name: read at the module's source location where
        the IR has one, else the symbol without the `_<n>` the import adds to
        a definition's second and later parameter sets (`VX_cache_bank_1731`)
        where the rest names a module too (`VX_csa_32` stays)."""
        d = self._defs.get(sym)
        if d is None:
            d = self._from_loc(self.mods.get(sym, {}).get("loc", ""))
            if not d:
                base = re.sub(r"_\d+$", "", sym)
                d = base if base != sym and base in self.mods else sym
            self._defs[sym] = d
        return d

    def _from_loc(self, loc):
        m = re.fullmatch(r"(.*):(\d+):(\d+)", loc or "")
        if not m or not re.search(r"\.(s?v|svh|vh)$", m.group(1)):
            return ""  # (an IR file's location: not the definition's)
        f, line = m.group(1), int(m.group(2))
        if f not in self._lines:
            try:
                self._lines[f] = open(f, errors="replace").read().split("\n")
            except OSError:
                self._lines[f] = None
        lines = self._lines[f]
        if not lines or line > len(lines):
            return ""
        # (slang's location: the declaration, `module <name>` on its line.)
        mm = MODULE_RE.search(lines[line - 1])
        return mm.group(1) if mm else ""

    def modules_of(self, name):
        """The modules a name stands for in a list (an exclude list, a
        manifest's classes): every module of that definition (a definition's
        parameter sets are modules of their own, and the module that keeps a
        merged group's name is only its first), else the module of that
        symbol (`VX_cache_bank_1731`: one parameter set)."""
        defs = [s for s in self.mods if self.definition(s) == name]
        return defs or ([name] if name in self.mods else [])


class Node:
    """One module instance."""
    __slots__ = ("mod", "path", "parent", "kids", "depth")

    def __init__(self, mod, path, parent, depth):
        self.mod, self.path, self.parent, self.depth = mod, path, parent, depth
        self.kids = []


def instance_tree(design, top):
    """The hierarchy's instances, parents before children (preorder)."""
    if top not in design.mods:
        sys.exit(f"discover: no module {top} in the design")
    nodes = []
    stack = [(top, top, None, 0)]
    while stack:
        mod, path, parent, depth = stack.pop()
        node = Node(mod, path, parent, depth)
        nodes.append(node)
        if parent is not None:
            parent.kids.append(node)
        insts = design.mods[mod].get("insts", [])
        for name, child in reversed(insts):
            if child in design.mods:
                stack.append((child, f"{path}.{name}", node, depth + 1))
    return nodes


class Group:
    __slots__ = ("mod", "defn", "nodes", "size", "state", "reason", "name", "nested", "eligible", "dpi")

    def __init__(self, mod, defn):
        self.mod, self.defn, self.nodes = mod, defn, []
        self.size = 0
        self.dpi = 0.0  # DPI calls per evaluation in its combinational logic and its instances'
        self.state = False
        self.reason = self.name = ""
        self.nested = False
        self.eligible = True


def discover(design, top, exclude=(), reuse_min=REUSE_MIN, split_parts=SPLIT_PARTS, split_min=SPLIT_MIN,
             policy="cost"):
    """The design's classes: (groups chosen, every group, the design's size)."""
    nodes = instance_tree(design, top)
    mods = design.mods
    groups = collections.OrderedDict()
    for n in nodes:
        g = groups.get(n.mod)
        if g is None:
            g = groups[n.mod] = Group(n.mod, design.definition(n.mod))
        g.nodes.append(n)
    group_of = lambda n: groups[n.mod]
    # Sizes and state: a group's size is its own ops and those of every
    # instance below it.
    for n in reversed(nodes):  # children first
        g = group_of(n)
        if not g.size:
            info = mods[n.mod]
            g.size = info.get("ops", 0) + sum(group_of(c).size for c in n.kids)
            if DPI_NS and policy == "cost":
                g.dpi = info.get("dpi", 0) + sum(group_of(c).dpi for c in n.kids)
            g.state = bool(info.get("state")) or any(group_of(c).state for c in n.kids)
    root = nodes[0]
    total = group_of(root).size
    excluded = {m for x in exclude for m in design.modules_of(x)}
    for g in groups.values():
        info = mods[g.mod]
        if g.nodes[0] is root:
            g.eligible = False
        elif g.mod in excluded:
            g.eligible, g.reason = False, "excluded"
        elif info.get("extern"):
            g.eligible, g.reason = False, "external module"
        elif not g.state:
            g.eligible = False
        elif info.get("inout"):
            g.eligible, g.reason = False, "inout ports"
    chosen = set()

    def enclosing(n):
        p = n.parent
        while p is not None and id(group_of(p)) not in chosen:
            p = p.parent
        return p

    def parent_classes(g):
        """The classes g's instances are in (the top's module for the top)."""
        return sorted({group_of(enclosing(n) or root).mod for n in g.nodes})

    def mixed(parents):
        return (f"not a class: its instances are in {', '.join(parents)}; nest mode runs a class's "
                f"instances under one parent class")
    # 1. Shared classes, outermost first. Nest mode times a class's instances
    # by those of the class around them, so all of them must be in instances
    # of one class (or all in the top's unit).
    for g in sorted(groups.values(), key=lambda g: min(n.depth for n in g.nodes)):
        if not g.eligible or len(g.nodes) < 2 or g.size < reuse_min:
            continue
        around = {id(enclosing(n)) for n in g.nodes}
        per = len(g.nodes) / len(around)
        if per < 2:
            continue
        parents = parent_classes(g)
        if len(parents) > 1:
            g.reason = mixed(parents)
            continue
        chosen.add(id(g))
        g.reason = f"shared: {len(g.nodes)} instances, {per:g} per enclosing instance"

    # 2. Split classes.
    def unit_parts(rep):
        """The unit of `rep`'s class (or the top's): its own size, and per
        node of its own logic the size that node would take out of it."""
        parts = []

        def walk(n):
            inner = 0  # sizes of the classes below n
            for c in n.kids:
                if id(group_of(c)) in chosen:
                    inner += group_of(c).size
                else:
                    inner += walk(c)
            if n is not rep:
                parts.append((group_of(n).size - inner, n))
            return inner
        inner = walk(rep)
        return group_of(rep).size - inner, parts

    def boundary_of(n):
        info = mods[n.mod]
        return info.get("mealy", 0), info.get("ins", 0) + info.get("outs", 0)

    if split_parts > 0 and policy == "cost":
        reps = [root] + [g.nodes[0] for g in groups.values() if id(g) in chosen]
        bound = max(sum(unit_parts(rep)[0] for rep in reps) / split_parts, split_min)
        shared = set(chosen)
        is_shared = lambda n: id(group_of(n)) in shared
        # Glue around shared instances: a subtree that holds instances of a
        # shared class but no candidate of at least split_min ops that holds
        # none. Its own unit, once they are classes, would be the logic that
        # spreads requests over them and gathers their responses (arbiters,
        # crossbars), in series with them: one more combinational level, and
        # one more unit, for logic the unit around it settles in passing. It
        # is not cut (Vortex: a cache and its wrappers around its banks, the
        # cluster around its sockets).
        holds, free, glue = {}, {}, set()
        for n in reversed(nodes):  # children first
            holds[id(n)] = any(is_shared(c) or holds[id(c)] for c in n.kids)
            free[id(n)] = any(not is_shared(c) and (free[id(c)] or (
                not holds[id(c)] and group_of(c).eligible and group_of(c).size >= split_min)) for c in n.kids)
            if holds[id(n)] and not free[id(n)]:
                glue.add(id(n))

        def own(n):
            return group_of(n).size - sum(group_of(c).size for c in n.kids)

        def own_dpi(n):
            return group_of(n).dpi - sum(group_of(c).dpi for c in n.kids)
        # A candidate: at least reuse_min ops, or DPI calls in its
        # combinational logic (work its op count does not show).
        for rep in reps:
            cuts, _ = cost_splits(rep, lambda n: n.kids, own, lambda n: id(group_of(n)) in shared,
                                  lambda n: (group_of(n).eligible and id(n) not in glue and
                                             (group_of(n).size >= reuse_min or group_of(n).dpi > 0)),
                                  boundary_of, bound, boundary_of(rep)[0], own_dpi)
            for n in cuts:
                g = group_of(n)
                if id(g) not in chosen:
                    chosen.add(id(g))
                    m, p = boundary_of(n)
                    calls = f", {g.dpi:g} DPI calls per combinational evaluation" if g.dpi else ""
                    g.reason = (f"split by cost: {g.size} ops{calls}, {p} boundary ports, {m} Mealy outputs, "
                                f"in {group_of(rep).mod}'s unit (bound {int(bound)})")
        for n in nodes:
            g = group_of(n)
            if id(n) in glue and id(g) not in chosen and g.eligible and g.size >= reuse_min and not g.reason:
                g.reason = "not split: glue around shared classes' instances"
        split_parts = 0
    while split_parts > 0:  # (0: no split classes)
        units = [(rep,) + unit_parts(rep) for rep in [root] + [g.nodes[0] for g in groups.values()
                                                                if id(g) in chosen]]
        limit = max(sum(u for _, u, _ in units) / split_parts, split_min)
        best = None
        # The largest unit over the limit that a subtree cuts.
        for rep, size, parts in sorted(units, key=lambda u: -u[1]):
            if size <= limit:
                break
            for part, n in parts:
                g = group_of(n)
                if not g.eligible or id(g) in chosen:
                    continue
                cut = min(part, size - part)
                if cut >= split_min and (best is None or cut > best[0]):
                    best = (cut, g, part, size, rep)
            if best is not None:
                break
        if best is None:
            break
        _, g, part, size, rep = best
        chosen.add(id(g))
        g.reason = f"split: {part} of {size} ops of {group_of(rep).mod}'s unit"

    # A split class can come between some instances of a class and the top:
    # such a class is dropped, and so on until every class has one parent class.
    again = True
    while again:
        again = False
        for g in groups.values():
            if id(g) in chosen and len(parent_classes(g)) > 1:
                chosen.discard(id(g))
                g.reason = mixed(parent_classes(g))
                again = True

    chosen = [g for g in groups.values() if id(g) in chosen]
    in_class = set()
    for g in chosen:
        g.name = g.mod
        in_class.update(id(n) for n in g.nodes)
    for g in chosen:
        p = g.nodes[0].parent
        while p is not None and id(p) not in in_class:
            p = p.parent
        g.nested = p is not None
    return chosen, list(groups.values()), total


def write_discovery(path, chosen, groups, total):
    """discovery.json: the classes, whether one holds another, and per group
    of at least 0.2 % of the design (or with a reason) why it is or is not a
    class."""
    rows = []
    for g in sorted(groups, key=lambda g: -g.size * len(g.nodes)):
        if g.size * len(g.nodes) < total * 0.002 and not g.reason:
            continue
        rows.append({"definition": g.defn, "module": g.mod, "instances": len(g.nodes), "size": g.size,
                     "state": g.state, "class": g.name, "reason": g.reason, "first": g.nodes[0].path})
    classes = [g.name for g in chosen]
    nest = any(g.nested for g in chosen)
    with open(path, "w") as f:
        json.dump({"design_size": total, "size_unit": "ops", "classes": classes, "nest": nest, "groups": rows},
                  f, indent=1)
    return classes, nest


def run(stats_path, top, out, exclude=(), reuse_min=REUSE_MIN, split_parts=SPLIT_PARTS, split_min=SPLIT_MIN,
        policy="cost"):
    """Discovery from a foldsim-discovery-stats report into `out`
    (discovery.json): (classes, nest, design)."""
    design = Design(json.load(open(stats_path)))
    chosen, groups, total = discover(design, top, exclude, reuse_min, split_parts, split_min, policy)
    classes, nest = write_discovery(out, chosen, groups, total)
    return classes, nest, design


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--stats", required=True, help="foldsim-discovery-stats' report")
    ap.add_argument("--top", required=True)
    ap.add_argument("--out", required=True, help="discovery.json")
    ap.add_argument("--exclude", action="append", default=[], metavar="DEFINITION",
                    help="never a class of this definition (or module)")
    ap.add_argument("--reuse-min", type=int, default=REUSE_MIN,
                    help="the size (ops) of an instance of a shared class, at least")
    ap.add_argument("--split-parts", type=int, default=SPLIT_PARTS,
                    help="the bound of a unit, this fraction (1/N) of the design's compiled logic "
                         "(0: no split classes)")
    ap.add_argument("--split-policy", choices=SPLIT_POLICIES, default=os.environ.get("FOLDSIM_SPLIT_POLICY", "cost"),
                    help="how split classes are chosen: cost (the cuts the simulator pays least for, every unit "
                         "about within the bound) or even (the largest unit cut most evenly while over the bound); "
                         "default cost (FOLDSIM_SPLIT_POLICY)")
    ap.add_argument("--split-min", type=int, default=SPLIT_MIN,
                    help="the bound's floor (ops); with even cuts, each part's size at least")
    a = ap.parse_args()
    classes, nest, _ = run(a.stats, a.top, a.out, a.exclude, a.reuse_min, a.split_parts, a.split_min,
                           a.split_policy)
    print(f"discover: {len(classes)} classes{', nested' if nest else ''}: {' '.join(classes)}")


if __name__ == "__main__":
    main()
