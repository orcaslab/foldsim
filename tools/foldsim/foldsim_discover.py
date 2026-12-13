#!/usr/bin/env python3
"""Class discovery on the imported design (foldsim --discover).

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
                           [--split-min N]
(and as a module: foldsim.py's --discover.)
"""
import argparse
import collections
import json
import re
import sys

# The policy. What a class buys is its logic shared by its instances (built
# once), and its own compilation beside the others'. So:
#  * Shared classes. A group with state whose instances are at least two per
#    instance of the class around them (the top's: the design) and each of at
#    least REUSE_MIN ops: compiled once instead of once per copy. Groups are
#    taken outermost first, so a class's parts that it has once per instance
#    stay in it (they are compiled once with it already).
#  * Split classes. A unit (the top's own logic, or a class's own logic,
#    without the classes inside it) should be within the bound, SPLIT_PARTS-th
#    of the design's compiled logic (and at least SPLIT_MIN ops): the units
#    compile side by side, so the build takes about its largest unit's time.
#    While a unit is over the bound, the subtree of the largest such unit that
#    cuts it most evenly (with state, and leaving both parts at least
#    SPLIT_MIN ops) becomes a class.
# A group without state never becomes a class: every output of it would be a
# combinational one, an extra level to settle for nothing it shares.
# Sizes are ops of the imported design (each instance one op), the logic the
# backend compiles. The thresholds were calibrated in syntax nodes of the SV
# (6000, 12000); on Vortex (c1, c4, a100) a
# group's ops are OPS_PER_NODE of its nodes (medians 0.115 to 0.13 by
# configuration, 0.10 to 0.14 for the groups that were classes), so these are
# those thresholds in ops. The ratio is the logic's: wide datapaths hold more
# ops per node (a command processor's DMA and register file, 0.2 to 0.28), so
# a group near a threshold may be a class where the node count left it
# out; ops are what the backend compiles.
OPS_PER_NODE = 0.12
REUSE_MIN = int(6000 * OPS_PER_NODE)
SPLIT_PARTS = 16
SPLIT_MIN = int(12000 * OPS_PER_NODE)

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
    __slots__ = ("mod", "defn", "nodes", "size", "state", "reason", "name", "nested", "eligible")

    def __init__(self, mod, defn):
        self.mod, self.defn, self.nodes = mod, defn, []
        self.size = 0
        self.state = False
        self.reason = self.name = ""
        self.nested = False
        self.eligible = True


def discover(design, top, exclude=(), reuse_min=REUSE_MIN, split_parts=SPLIT_PARTS, split_min=SPLIT_MIN):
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
    # 1. Shared classes, outermost first.
    for g in sorted(groups.values(), key=lambda g: min(n.depth for n in g.nodes)):
        if not g.eligible or len(g.nodes) < 2 or g.size < reuse_min:
            continue
        around = {id(enclosing(n)) for n in g.nodes}
        per = len(g.nodes) / len(around)
        if per >= 2:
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


def run(stats_path, top, out, exclude=(), reuse_min=REUSE_MIN, split_parts=SPLIT_PARTS, split_min=SPLIT_MIN):
    """Discovery from a foldsim-discovery-stats report into `out`
    (discovery.json): (classes, nest, design)."""
    design = Design(json.load(open(stats_path)))
    chosen, groups, total = discover(design, top, exclude, reuse_min, split_parts, split_min)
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
    ap.add_argument("--split-min", type=int, default=SPLIT_MIN,
                    help="the bound's floor (ops); each part's size at least")
    a = ap.parse_args()
    classes, nest, _ = run(a.stats, a.top, a.out, a.exclude, a.reuse_min, a.split_parts, a.split_min)
    print(f"discover: {len(classes)} classes{', nested' if nest else ''}: {' '.join(classes)}")


if __name__ == "__main__":
    main()
