#!/usr/bin/env python3
"""Interface boundary lifting: make interface-port units foldsim classes.

A class is threaded and wired into the token fabric port by port, so it must be
a module whose ports are plain signals; units such as VX_issue_slice or
VX_cluster have SystemVerilog interface ports instead. This pass gives each
requested unit a boundary made of plain wires, without touching the RTL: it
rewrites a copy of the (preprocessed) sources.

For each unit U:
  * every elaborated instance must have the same parameter values (parameters
    listed as droppable -- debug labels such as ISSUE_ID -- are left at their
    defaults);
  * a parameter-free wrapper U__lift is generated: each interface port becomes
    one plain port per signal (per array element, packed), with the direction
    taken from the port's modport or, for a bare interface port, from where
    the signal is driven (inside the unit -> output); the wrapper instantiates
    the interfaces with their elaborated parameters and U with its elaborated
    parameter values;
  * every instantiation site of U is replaced by glue wires/assigns between
    the parent's interfaces and an instance of U__lift.
Behaviour is unchanged: the glue is pure wiring. A unit with no elaborated
instance (one the configuration leaves out) is skipped with a note on stderr.

A unit whose instances differ in real parameters (VX_cache_bank: the L2, L1
data and L1 instruction caches' banks, which share one instantiation site in
VX_cache) is lifted with `sets`: one wrapper per parameter set, U__lift_<tag>,
each a class of its own. The tag is the shallowest instance-path segment that
all of the set's instances have and no other set's do (l2cache, dcache, ...),
else s<k> in hierarchy order. A site that serves several sets becomes a
generate-if over the site's own parameter overrides, one branch per set, each
instantiating that set's wrapper; a unit with one set is lifted as before.

Parameters that are functional instance IDs (e.g. VX_cluster's CLUSTER_ID)
are promoted to 32-bit input ports (port=P): the parameter becomes a port of U,
every child parameter override whose expression uses it is promoted the same
way down the hierarchy, and every affected instantiation passes the value as a
port connection instead (the old default where it was not overridden). Uses in
constant contexts (widths, generate conditions) make the re-elaboration fail,
so an invalid promotion cannot go through silently.

usage: lift_boundaries.py --srcs <srcs.f> --top <top> --out <dir>
                          --unit U[:drop=P1,P2][;port=P3][;sets] [--unit ...]
                          [--max-generate-steps N]
(installed also as bin/foldsim-lift)
"""
import argparse
import collections
import json
import os
import re
import shutil
import sys

import pyslang
from pyslang import ast, analysis

SIG_KINDS = (ast.SymbolKind.Variable, ast.SymbolKind.Net)
SK = pyslang.syntax.SyntaxKind


class LiftError(Exception):
    """A unit that cannot be lifted as written: fatal for a unit asked for by
    name, a skipped unit for one discovery chose."""


def read_srcs(path):
    defines, incdirs, files = [], [], []
    for line in open(path):
        line = line.strip()
        if line.startswith("+define+"):
            defines.append(line[len("+define+"):])
        elif line.startswith("+incdir+"):
            incdirs.append(line[len("+incdir+"):])
        elif line:
            files.append(line)
    return defines, incdirs, files


def q(a):
    return "'" + a.replace("'", "'\\''") + "'" if any(c in a for c in " '\"") else a


def elaborate(defines, incdirs, files, top, max_generate_steps=0):
    d = pyslang.driver.Driver()
    d.addStandardArgs()
    # The Vortex RTL references some nets before their declaration (VX_tcu_core),
    # which Vivado and Verilator accept; slang makes it an error unless allowed.
    args = ["slang", "--top", top, "--allow-hierarchical-const", "--allow-use-before-declare",
            "--ignore-unknown-modules"]
    # slang bounds the blocks a generate loop may make, counting those of the
    # loops around it (131072 by default, a guard against endless loops); a
    # large configuration's trees (VX_popcount over 16k inputs) go over it.
    if max_generate_steps:
        args += ["--max-generate-steps", str(max_generate_steps)]
    args += [f"-D{x}" for x in defines] + [f"-I{x}" for x in incdirs] + files
    if not (d.parseCommandLine(" ".join(q(a) for a in args), pyslang.driver.CommandLineOptions())
            and d.processOptions() and d.parseAllSources()):
        sys.exit("lift: slang could not parse the sources")
    comp = d.createCompilation()
    # Elaborates one canonical body per distinct instance (slang's instance
    # cache) and marks the others as copies of it.
    diags = comp.getAllDiagnostics()
    graph = definition_graph(comp)
    used = set(graph) | {c for cs in graph.values() for c in cs}
    sm = comp.sourceManager

    def unused_only(fname):
        # A file that only defines modules outside the elaborated hierarchy:
        # errors there cannot affect the design.
        names = re.findall(r"^\s*(module|interface|package)\s+(\w+)", open(fname).read(), re.M)
        return bool(names) and all(k == "module" and n not in used for k, n in names)
    errs = [x for x in diags if x.isError()
            and not unused_only(str(sm.getFileName(x.location)))]
    if errs:
        x = errs[0]
        sys.exit(f"lift: {len(errs)} elaboration errors (first: {x.code} at "
                 f"{sm.getFileName(x.location)}:{sm.getLineNumber(x.location)})")
    am = analysis.AnalysisManager()
    am.analyze(comp)
    return d, comp, am, graph


def definition_graph(comp):
    """{definition: {definitions it instantiates}} over the elaborated hierarchy.

    Walks canonical bodies only: an instance that slang's instance cache made a
    copy of another has the same children, and elaborating every copy's body
    costs memory per instance instead of per distinct body."""
    graph = collections.defaultdict(set)
    stack = list(comp.getRoot().topInstances)
    for t in stack:
        graph[t.definition.name]
    while stack:
        inst = stack.pop()
        name = inst.definition.name

        def visit(sym):
            if sym is inst:
                return ast.VisitAction.Advance
            if sym.kind == ast.SymbolKind.Instance:
                graph[name].add(sym.definition.name)
                if sym.canonicalBody is None:
                    stack.append(sym)
                return ast.VisitAction.Skip
            return ast.VisitAction.Advance
        inst.visit(visit)
    return graph


def find_instances(comp, graph, names):
    """{definition: [instances]} of the named definitions, in hierarchy order.

    Descends only into instances whose definition can contain one of them."""
    rev = collections.defaultdict(set)
    for p, cs in graph.items():
        for c in cs:
            rev[c].add(p)
    holders, todo = set(), list(names)
    while todo:
        for p in rev[todo.pop()]:
            if p not in holders:
                holders.add(p)
                todo.append(p)
    out = {n: [] for n in names}

    def visit(sym):
        if sym.kind == ast.SymbolKind.Instance:
            n = sym.definition.name
            if n in out:
                out[n].append(sym)
            return ast.VisitAction.Advance if n in holders else ast.VisitAction.Skip
        return ast.VisitAction.Advance
    for t in comp.getRoot().topInstances:
        t.visit(visit)
    return out


def vec(w):
    return "" if w == 1 else f"[{w - 1}:0] "


def lit(p):
    """A value parameter's value as SV text. A value that comes from a string
    literal stays a string literal: an untyped parameter that takes one is
    implicitly a string where it is passed on to a string parameter, and its
    integral form (8'd82 for "R") is not."""
    t = str(p.value)
    m = re.fullmatch(r"(\d+)'d(\d+)", t)
    init = p.declaredType.initializer
    if m and int(m.group(1)) % 8 == 0 and init is not None and init.isImplicitString:
        data = int(m.group(2)).to_bytes(int(m.group(1)) // 8, "big")
        return '"' + "".join(chr(c) if 32 <= c < 127 and c not in (34, 92) else f"\\{c:03o}"
                             for c in data) + '"'
    return t


class Unit:
    def __init__(self, spec):
        name, _, opts = spec.partition(":")
        self.name = name
        self.drop = set()
        self.ports = []  # parameters promoted to input ports (functional instance IDs)
        for o in filter(None, opts.split(";")):
            k, _, v = o.partition("=")
            if k == "drop":
                self.drop |= set(filter(None, v.split(",")))
            elif k == "port":
                self.ports += [x for x in v.split(",") if x]
            elif k == "sets" and not v:
                self.sets = True
            else:
                sys.exit(f"lift: unknown option '{o}' for {name} (U[:drop=P,...][;port=P,...][;sets])")
        self.insts = []

    sets = False


def params_of(inst, drop=()):
    """Overridable value and type parameters of an elaborated instance, as SV text."""
    out = collections.OrderedDict()
    for m in inst.body:
        if m.name in drop:
            continue
        if m.kind == ast.SymbolKind.Parameter and not m.isLocalParam:
            out[m.name] = lit(m)
        elif m.kind == ast.SymbolKind.TypeParameter and not m.isLocalParam:
            t = str(m.targetType.type)
            if not re.match(r"^[A-Za-z_][\w$]*(::[A-Za-z_][\w$]*)*$", t) and not re.match(r"^(logic|bit)( ?\[\d+:\d+\])*$", t):
                raise LiftError(f"lift: type parameter {inst.hierarchicalPath}.{m.name} = '{t}' has no name to pass")
            out[m.name] = t
    return out


def iface_elements(conn):
    target, modport = conn.ifaceConn
    if target.kind == ast.SymbolKind.InstanceArray:
        return list(target.elements), modport
    return [target], modport


def signal_dirs(unit_inst, elem, modport_name, am):
    """[(signal, 'input'|'output', width)] from the unit's point of view."""
    out = []
    mp = None
    if modport_name:
        mp = next((m for m in elem.body if m.kind == ast.SymbolKind.Modport and m.name == modport_name), None)
    mp_dirs = {}
    if mp is not None:
        for p in mp:
            mp_dirs[p.name] = "input" if str(p.direction).endswith("In") else "output"
    upath = unit_inst.hierarchicalPath
    for m in elem.body:
        if m.kind not in SIG_KINDS:
            continue
        if m.type.isUnpackedArray:
            raise LiftError(f"lift: unpacked interface signal {elem.hierarchicalPath}.{m.name} not supported")
        if mp is not None:
            if m.name not in mp_dirs:
                continue
            d = mp_dirs[m.name]
        else:
            if unit_inst.canonicalBody is not None:
                raise LiftError(f"lift: {upath} is a cached copy of another instance's body; "
                         f"its drivers are not analyzed")
            drv = am.getDrivers(m)
            inside = any(dv.containingSymbol.hierarchicalPath == upath
                         or dv.containingSymbol.hierarchicalPath.startswith(upath + ".")
                         or dv.containingSymbol.hierarchicalPath.startswith(upath + "[") for dv in drv)
            d = "output" if inside else "input"
        out.append((m.name, d, m.type.bitWidth))
    return out


def port_range(port):
    """Declared interface-array range as text ('[0:3]'), or '' for a single interface."""
    r = port.declaredRange
    if not r:
        return "", 1
    rr = r[0]
    lo, hi = rr.left, rr.right
    return f"[{lo}:{hi}]", abs(hi - lo) + 1


def build_wrapper(u, rep, am, wname=None):
    ports, body, inner_conns = [], [], []
    shape = []  # per port: ('plain', name, dir, w) or ('iface', name, rng, n, [(sig, dir, w)])
    for c in rep.portConnections:
        p = c.port
        if p.kind == ast.SymbolKind.InterfacePort:
            elems, mp = iface_elements(c)
            rng, n = port_range(p)
            sigs = signal_dirs(rep, elems[0], p.modport, am)
            idef = p.interfaceDef.name
            iparams = params_of(elems[0])
            pa = ""
            if iparams:
                pa = " #(" + ", ".join(f".{k}({v})" for k, v in iparams.items()) + ")"
            body.append(f"    {idef}{pa} {p.name} {rng}();".replace(" ();", "();"))
            for s, d, w in sigs:
                pn = f"{p.name}__{s}"
                ports.append(f"    {d} wire {('[' + str(n - 1) + ':0]') if rng else ''}{vec(w)}{pn}")
                for k in range(n):
                    ref = f"{p.name}[{k}].{s}" if rng else f"{p.name}.{s}"
                    pk = f"{pn}[{k}]" if rng else pn
                    body.append(f"    assign {ref} = {pk};" if d == "input" else f"    assign {pk} = {ref};")
            inner_conns.append(f"        .{p.name} ({p.name})")
            shape.append(("iface", p.name, rng, n, sigs))
        else:
            d = str(p.direction).split(".")[-1].lower()
            d = {"in": "input", "out": "output", "inout": "inout"}.get(d, d)
            if p.type.isUnpackedArray:
                raise LiftError(f"lift: unpacked port {u.name}.{p.name} not supported")
            w = p.type.bitWidth
            ports.append(f"    {d} wire {vec(w)}{p.name}")
            inner_conns.append(f"        .{p.name} ({p.name})")
            shape.append(("plain", p.name, d, w))
    for pp in u.ports:
        ports.insert(0, f"    input wire [31:0] {pp}")
        inner_conns.insert(0, f"        .{pp} ({pp})")
        shape.insert(0, ("promoted", pp))
    prm = params_of(rep, u.drop | set(u.ports))
    pa = (" #(\n" + ",\n".join(f"        .{k} ({v})" for k, v in prm.items()) + "\n    )") if prm else ""
    text = (f"// Generated by lift_boundaries.py: {u.name} with plain ports (FAME-5 fold boundary).\n"
            f"module {wname or u.name + '__lift'} (\n" + ",\n".join(ports) + "\n);\n" + "\n".join(body) + "\n\n"
            f"    {u.name}{pa} inner (\n" + ",\n".join(inner_conns) + "\n    );\nendmodule\n")
    return text, shape


SLICE = re.compile(r"^(.*)\[(.+)\+:(.+)\]$")


def elem_expr(e, k, is_array):
    e = e.strip()
    if not is_array:
        return e
    m = SLICE.match(e)
    if m:
        return f"{m.group(1)}[({m.group(2).strip()}) + {k}]"
    if re.match(r"^[A-Za-z_]\w*$", e):
        return f"{e}[{k}]"
    if k == 0:
        return e  # a single element bound to a one-element array port
    raise LiftError(f"lift: cannot index connection expression '{e}'")


def site_connections(u, inst, shape):
    """{port: expression text} of an instance's connections, by name.

    `.p` is `.p (p)`, and `.*` connects each port not named otherwise to the
    signal of its name, as SystemVerilog defines them. Connections by
    position are refused: the rewrite reorders the ports."""
    iname = str(inst.decl.name).strip()
    conns, wildcard = {}, False
    for c in inst.connections:
        if isinstance(c, pyslang.parsing.Token):
            continue  # separator
        k = c.kind
        if k == SK.NamedPortConnection:
            nm = str(c.name).strip()
            if c.openParen.kind != pyslang.parsing.TokenKind.OpenParenthesis:
                conns[nm] = nm
            else:
                conns[nm] = str(c.expr).strip() if c.expr is not None else ""
        elif k == SK.WildcardPortConnection:
            wildcard = True
        elif k in (SK.OrderedPortConnection, SK.EmptyPortConnection):
            raise LiftError(f"lift: {u.name} instance {iname}: ports connected by position; "
                     f"connect them by name")
        else:
            raise LiftError(f"lift: {u.name} instance {iname}: unsupported port connection {k}")
    if wildcard:
        for kind, *rest in shape:
            if kind in ("plain", "iface") and rest[0] not in conns:
                conns[rest[0]] = rest[0]
    return conns


def rewrite_site(u, site_syntax, shape, uid, wname=None):
    """Replacement text for one instantiation statement."""
    wname = wname or u.name + "__lift"
    inst = site_syntax.instances[0]
    iname = str(inst.decl.name).strip()
    conns = site_connections(u, inst, shape)
    overrides = site_overrides(site_syntax)
    pre = f"__lift{uid}"
    decl, glue, pc = [], [], []
    for kind, *rest in shape:
        if kind == "promoted":
            pp = rest[0]
            if pp not in overrides:
                raise LiftError(f"lift: {u.name} instance {iname}: promoted parameter {pp} is not overridden at the site")
            pc.append(f"        .{pp} ({overrides[pp]})")
            continue
        if kind == "plain":
            name, d, w = rest
            pc.append(f"        .{name} ({conns.get(name, '')})")
            continue
        name, rng, n, sigs = rest
        e = conns.get(name)
        if e is None:
            raise LiftError(f"lift: {u.name} instance {iname}: interface port {name} not connected by name")
        for s, d, w in sigs:
            wn = f"{pre}_{name}__{s}"
            decl.append(f"wire {('[' + str(n - 1) + ':0]') if rng else ''}{vec(w)}{wn};")
            for k in range(n):
                ek = elem_expr(e, k, bool(rng))
                wk = f"{wn}[{k}]" if rng else wn
                glue.append(f"assign {wk} = {ek}.{s};" if d == "input" else f"assign {ek}.{s} = {wk};")
            pc.append(f"        .{name}__{s} ({wn})")
    return ("// lift_boundaries: " + u.name + " -> " + wname + "\n        "
            + "\n        ".join(decl + glue) + "\n        "
            + f"{wname} {iname} (\n" + ",\n".join(pc) + "\n        );")


def site_overrides(site):
    """{param: expr text} of a HierarchyInstantiationSyntax's #(...) named overrides."""
    out = {}
    pva = site.parameters
    if pva is None:
        return out
    for it in pva.parameters:
        if hasattr(it, "name") and hasattr(it, "expr"):
            out[str(it.name).strip()] = str(it.expr).strip() if it.expr is not None else ""
    return out


def _remove_item(text_len_getter, node, sm):
    """(start, end) covering a separated-list item and one adjacent comma."""
    return node.sourceRange.start.offset, node.sourceRange.end.offset


class Promoter:
    """Parameter-to-port promotion across definitions (see module docstring)."""

    def __init__(self, comp, sm, lifted_sites, graph):
        self.comp, self.sm, self.graph = comp, sm, graph
        self.lifted_sites = lifted_sites  # site keys rewritten by lifting: skip
        self.done = {}                   # (def, param) -> default text
        self.edits = collections.defaultdict(list)
        self.site_conv = collections.defaultdict(set)  # site key -> {param} converted
        self._insts = {}

    def insts(self, defname):
        if defname not in self._insts:
            self._insts[defname] = find_instances(self.comp, self.graph, [defname])[defname]
        return self._insts[defname]

    def key(self, node):
        r = node.sourceRange
        return (self.sm.getFileName(r.start), r.start.offset)

    def promote(self, defname, param):
        if (defname, param) in self.done:
            return
        rep = self.insts(defname)[0]
        dsyn = rep.definition.syntax
        hdr = dsyn.header
        f = self.sm.getFileName(dsyn.sourceRange.start)
        text = src_text(f)
        default = None
        target = None
        for it in hdr.parameters.declarations:
            if not hasattr(it, "declarators"):
                continue
            names = [str(dd.name).strip() for dd in it.declarators if hasattr(dd, "name")]
            if param in names:
                if len(names) != 1:
                    sys.exit(f"lift: {defname}.{param} shares a declaration; split it first")
                dd = [dd for dd in it.declarators if hasattr(dd, "name")][0]
                default = str(dd.initializer.expr).strip() if dd.initializer is not None else "0"
                target = it
        if target is None:
            sys.exit(f"lift: no parameter {param} in {defname}")
        self.done[(defname, param)] = default
        a, b = target.sourceRange.start.offset, target.sourceRange.end.offset
        self.edits[f].append(_with_comma(text, a, b))
        op = hdr.ports.openParen.location.offset + 1
        self.edits[f].append((op, op, f"\n    input wire [31:0] {param},"))
        # children whose overrides use the promoted value
        for cinst in self._children(rep):
            site = cinst.syntax.parent
            ov = site_overrides(site)
            for q, ex in ov.items():
                if re.search(rf"\b{re.escape(param)}\b", ex):
                    self.promote(cinst.definition.name, q)

    def _children(self, inst):
        out = []
        def v(sym):
            if sym is inst:
                return ast.VisitAction.Advance
            if sym.kind == ast.SymbolKind.Instance:
                out.append(sym)
                return ast.VisitAction.Skip
            return ast.VisitAction.Advance
        inst.visit(v)
        return out

    def convert_sites(self):
        """Every instantiation of a promoted (def, param): override -> port connection."""
        for (defname, param), default in self.done.items():
            for inst in self.insts(defname):
                site = inst.syntax.parent
                k = self.key(site)
                if k in self.lifted_sites or param in self.site_conv[k]:
                    continue
                self.site_conv[k].add(param)
                f = k[0]
                text = src_text(f)
                ov_items = {}
                if site.parameters is not None:
                    for it in site.parameters.parameters:
                        if hasattr(it, "name"):
                            ov_items[str(it.name).strip()] = it
                if param in ov_items:
                    it = ov_items[param]
                    ex = str(it.expr).strip()
                    a, b = it.sourceRange.start.offset, it.sourceRange.end.offset
                    self.edits[f].append(_with_comma(text, a, b))
                else:
                    ex = default
                inst_syn = site.instances[0]
                if any(not isinstance(c, pyslang.parsing.Token)
                       and c.kind in (SK.OrderedPortConnection, SK.EmptyPortConnection)
                       for c in inst_syn.connections):
                    sys.exit(f"lift: {defname} instance {str(inst_syn.decl.name).strip()}: ports "
                             f"connected by position cannot take {param} as a port; "
                             f"connect them by name")
                op = inst_syn.openParen.location.offset + 1
                self.edits[f].append((op, op, f"\n            .{param} ({ex}),"))


def _with_comma(text, a, b):
    """Deletion range for a list item at [a, b) plus its separating comma."""
    j = b
    while j < len(text) and text[j] in " \t\r\n":
        j += 1
    if j < len(text) and text[j] == ",":
        return (a, j + 1, "")
    i = a - 1
    while i >= 0 and text[i] in " \t\r\n":
        i -= 1
    if i >= 0 and text[i] == ",":
        return (i, b, "")
    return (a, b, "")


def src_text(path):
    """A source file's text, one character per byte: slang locations are byte
    offsets, so a UTF-8 character before an edit must not shift it."""
    return open(path, "rb").read().decode("latin-1")


def apply_edits(text, edits):
    """Apply (start, end, repl) edits to a src_text() text; overlapping pure
    deletions are merged. The result is src_text() form: write it as latin-1."""
    edits = [(s, e, t.encode().decode("latin-1")) for s, e, t in edits]
    edits = sorted(edits, key=lambda e: (e[0], e[1]))
    merged = []
    for s, e, t in edits:
        if merged and s < merged[-1][1]:
            ps, pe, pt = merged[-1]
            if t or pt:
                sys.exit(f"lift: overlapping edits at {s}")
            merged[-1] = (ps, max(pe, e), "")
        else:
            merged.append((s, e, t))
    for s, e, t in reversed(merged):
        text = text[:s] + t + text[e:]
    return text


SV_INT = re.compile(r"^(?:\d+)?'(s?)([bodhBODH])([0-9a-fA-F_]+)$")


def num(v):
    """A parameter value's number, where its SV text is an integer literal
    (`1`, `1'b1`, `32'sd4` are the same number to `==`); else the text."""
    t = v.strip()
    if re.fullmatch(r"-?\d+", t):
        return int(t)
    m = SV_INT.match(t)
    if m:
        return int(m.group(3).replace("_", ""), {"b": 2, "o": 8, "d": 10, "h": 16}[m.group(2).lower()])
    return t


def set_key(params):
    return tuple((k, num(v)) for k, v in params.items())


def path_segments(inst):
    """The instance path's segment names, without array/generate indices."""
    return [re.sub(r"\[[^\]]*\]", "", x) for x in inst.hierarchicalPath.split(".")]


def set_tags(sets):
    """A name for each parameter set: the shallowest path segment that every
    instance of the set has and no instance of another set has, else s<k>."""
    segs = [[set(path_segments(i)) for i in insts] for _, insts in sets]
    tags = []
    for k, (_, insts) in enumerate(sets):
        common = set.intersection(*segs[k])
        others = set().union(*(x for j, ss in enumerate(segs) if j != k for x in ss))
        tag = next((g for g in path_segments(insts[0]) if g in common and g not in others), None)
        tag = re.sub(r"\W", "_", tag) if tag else f"s{k}"
        tags.append(tag)
    if len(set(tags)) != len(tags):
        tags = [f"s{k}" for k in range(len(sets))]
    return tags


def site_select(u, site, keys, iname):
    """For a site serving several parameter sets: per set, the generate
    condition that selects it, over the parameters the site overrides."""
    ov = site_overrides(site)
    vals = [dict(k) for k in keys]  # numbers where the values are integers
    cand = [p for p in vals[0] if p in ov and len({v[p] for v in vals}) > 1]
    chosen = []
    for p in cand:  # declaration order, until the values tell the sets apart
        chosen.append(p)
        if len({tuple(v[q] for q in chosen) for v in vals}) == len(vals):
            break
    else:
        raise LiftError(f"lift: {u.name} instance {iname}: the parameter sets at one site differ only "
                 f"in parameters the site does not override")
    lit_of = lambda x: str(x) if isinstance(x, int) else x
    return [" && ".join(f"(({ov[p]}) == {lit_of(v[p])})" for p in chosen) for v in vals]


def iface_key(inst):
    """The interfaces an instance's interface ports connect, with their
    parameters: they shape the instance's body as its own parameters do."""
    key = []
    for c in inst.portConnections:
        if c.port.kind != ast.SymbolKind.InterfacePort or not c.ifaceConn or c.ifaceConn[0] is None:
            continue
        elems, _ = iface_elements(c)
        key.append((c.port.name + ".", (elems[0].definition.name,) + set_key(params_of(elems[0]))))
    return tuple(key)


def inst_key(inst, skip=()):
    """An instance's parameter set, but the parameters `skip` names: its
    parameters' values (as numbers where they are integers) and its interface
    ports' interfaces. The instances of one set have the same body."""
    return set_key(params_of(inst, skip)) + iface_key(inst)


def representative(insts):
    """An instance of the set whose body slang elaborated (not a cached copy):
    the drivers of a bare interface port's signals are analyzed in it."""
    return next((i for i in insts if i.canonicalBody is None), insts[0])


def lift_unit(u, sm, am, uid):
    """The wrappers of one unit and the rewrites of its instantiation sites.
    Returns (wrappers {name: text}, edits {file: [(start, end, text)]}, sites,
    {instance path: wrapper}, uid); raises LiftError if it cannot be lifted."""
    edits = collections.defaultdict(list)
    wrappers, lifted_sites, of_inst = {}, set(), {}
    skip = u.drop | set(u.ports)
    by_key = collections.OrderedDict()  # one wrapper per parameter set, in hierarchy order
    for i in u.insts:
        by_key.setdefault(inst_key(i, skip), []).append(i)
    if len(by_key) > 1 and not u.sets:
        keys = [dict(k) for k in by_key]
        diff = [k for k in keys[0] if len({repr(x.get(k)) for x in keys}) > 1]
        raise LiftError(f"lift: instances of {u.name} differ in {diff}; drop them if they are labels, "
                        f"or lift one class per parameter set (sets)")
    if len(by_key) == 1:
        text, shape = build_wrapper(u, representative(u.insts), am)
        wname = u.name + "__lift"
        wrappers[wname] = text
        seen = set()
        for i in u.insts:
            of_inst[i.hierarchicalPath] = wname
            site = i.syntax.parent  # HierarchyInstantiationSyntax
            rng = site.sourceRange
            key = (sm.getFileName(rng.start), rng.start.offset)
            if key in seen:
                continue
            seen.add(key)
            lifted_sites.add(key)
            if len(site.instances) != 1:
                raise LiftError(f"lift: {u.name}: multi-instance statement at {key}")
            edits[key[0]].append((rng.start.offset, rng.end.offset, rewrite_site(u, site, shape, uid)))
            uid += 1
        print(f"lift: {u.name}: {len(u.insts)} instances, {len(seen)} sites, "
              f"{sum(1 for s in shape if s[0] == 'iface')} interface ports, "
              f"{sum(len(s[4]) for s in shape if s[0] == 'iface')} lifted signals")
        return wrappers, edits, lifted_sites, of_inst, uid
    sets = list(by_key.items())
    tags = set_tags(sets)
    shapes = {}
    wn = {key: f"{u.name}__lift_{tag}" for (key, _), tag in zip(sets, tags)}
    for (key, insts), tag in zip(sets, tags):
        text, shapes[key] = build_wrapper(u, representative(insts), am, wn[key])
        wrappers[wn[key]] = text
        for i in insts:
            of_inst[i.hierarchicalPath] = wn[key]
        print(f"lift: {u.name}: set {tag} -> {wn[key]}: {len(insts)} instances "
              f"(first {insts[0].hierarchicalPath})")
    sites = collections.OrderedDict()  # site key -> (syntax, [set keys])
    for key, insts in sets:
        for i in insts:
            site = i.syntax.parent
            rng = site.sourceRange
            sk = (sm.getFileName(rng.start), rng.start.offset)
            ent = sites.setdefault(sk, (site, []))
            if key not in ent[1]:
                ent[1].append(key)
    for sk, (site, keys) in sites.items():
        lifted_sites.add(sk)
        if len(site.instances) != 1:
            raise LiftError(f"lift: {u.name}: multi-instance statement at {sk}")
        rng = site.sourceRange
        if len(keys) == 1:
            text = rewrite_site(u, site, shapes[keys[0]], uid, wn[keys[0]])
            uid += 1
        else:
            iname = str(site.instances[0].decl.name).strip()
            conds = site_select(u, site, keys, iname)
            parts = []
            for n, (key, cond) in enumerate(zip(keys, conds)):
                head = "if" if n == 0 else "end else if"
                if n == len(keys) - 1:
                    head, cond = "end else", None
                body = rewrite_site(u, site, shapes[key], uid, wn[key])
                uid += 1
                blk = wn[key][len(u.name) + len("__lift_"):]
                # named after the instance too: one scope may hold sites of several units
                parts.append(f"{head}{' (' + cond + ')' if cond else ''} begin : g_{iname}_lift_{blk}\n"
                             f"        {body}\n        ")
            text = ("// lift_boundaries: " + u.name + ", one wrapper per parameter set\n        "
                    + "".join(parts) + "end")
        edits[sk[0]].append((rng.start.offset, rng.end.offset, text))
    print(f"lift: {u.name}: {len(u.insts)} instances, {len(sets)} parameter sets, "
          f"{len(sites)} sites")
    return wrappers, edits, lifted_sites, of_inst, uid


# ---------------------------------------------------------------- discovery
#
# --discover: the lift picks the design's classes, and the units it must lift
# for them, from the elaborated hierarchy, so that no list names them.
#
# 1. Every instance is grouped by its definition and its parameter set, the
#    parameters that are labels left out. A parameter is a label of its
#    definition if no use of it can change the elaborated logic: every use is
#    in a print ($display, $error, ...), in an assertion's condition, in a
#    parameter of the definition that is itself a label, or in a child's
#    parameter that is a label of the child's definition (INSTANCE_ID strings
#    built with $sformatf down the hierarchy; a bank number only in messages).
#    A parameter some other module reads by a hierarchical name never is. The
#    instances of a group therefore have the same logic: they can share one
#    compiled class.
# 2. A group is a class if it pays (choose()): its instances share one
#    compilation, or a single large instance compiles beside the rest.
# 3. A class's definition is lifted when its instances differ in labels
#    (drop=: the wrapper leaves them at their defaults, so one module serves
#    them all), when the design has several parameter sets of it (sets: one
#    wrapper, one module name, per set) or when it has interface ports (the
#    lift's plain-port boundary). Otherwise the class is the module itself.
#    A discovered unit the lift cannot rewrite is skipped with its classes.

PRINT_TASKS = frozenset(
    f"${t}{s}" for t in ("display", "write", "strobe", "monitor", "fdisplay", "fwrite", "fstrobe", "fmonitor")
    for s in ("", "b", "h", "o")) | frozenset(("$info", "$warning", "$error", "$fatal"))
ASSERTIONS = frozenset((SK.ImmediateAssertStatement, SK.ImmediateAssumeStatement, SK.ImmediateCoverStatement,
                        SK.AssertPropertyStatement, SK.AssumePropertyStatement, SK.CoverPropertyStatement,
                        SK.CoverSequenceStatement))
DECLS = frozenset((SK.ModuleDeclaration, SK.InterfaceDeclaration, SK.ProgramDeclaration))
# A dotted name (`a.b[2].c`): a hierarchical reference, or a member's.
# The scope a member access `S.` or `S[i].` ends with (the text before the dot).
SCOPE = re.compile(r"([A-Za-z_]\w*)\s*(?:\[[^\[\]]*\]\s*)*$")


class Labels:
    """Which parameters of a definition are labels (see above), from the
    definitions' syntax."""

    def __init__(self, defs, files, inst_names):
        self.defs = defs   # name -> definition syntax
        self.idents = {}   # name -> {identifier: [IdentifierName syntax]}
        self.memo = {}
        self.inst_names = inst_names  # definition -> the names its instances have
        # The scopes `S` of every dotted name `S.P` in the sources, per member
        # name P, read on demand: a parameter P of a module read as
        # `<instance>.P` from elsewhere is not a label (`u_core.ID`; a struct's
        # field of the same names only makes this careful). An interface's:
        # any `S.P` (its ports have other names).
        self.texts = [open(f, errors="replace").read() for f in files]
        self.scopes = {}

    def scopes_of(self, pname):
        if pname not in self.scopes:
            found = set()
            member = re.compile(r"\.\s*" + re.escape(pname) + r"\b")
            for text in self.texts:
                for m in member.finditer(text):
                    s = SCOPE.search(text, max(0, m.start() - 256), m.start())
                    if s:
                        found.add(s.group(1))
            self.scopes[pname] = found
        return self.scopes[pname]

    def read_elsewhere(self, dname, pname):
        scopes = self.scopes_of(pname)
        if dname not in self.inst_names:  # an interface
            return bool(scopes)
        return any(i in scopes for i in self.inst_names[dname])

    def names(self, dname):
        if dname not in self.idents:
            found = collections.defaultdict(list)

            def visit(n):
                if not isinstance(n, pyslang.parsing.Token) and n.kind == SK.IdentifierName:
                    found[n.identifier.valueText].append(n)
                return True
            self.defs[dname].visit(visit)
            self.idents[dname] = found
        return self.idents[dname]

    def is_label(self, dname, pname):
        key = (dname, pname)
        if key not in self.memo:
            # (A parameter whose uses lead back to itself is not a label:
            # the least answer, never a wrong one.)
            self.memo[key] = False
            self.memo[key] = (self.defs.get(dname) is not None and not self.read_elsewhere(dname, pname) and
                              all(self.use_is_label(dname, n) for n in self.names(dname).get(pname, ())))
        return self.memo[key]

    def use_is_label(self, dname, node):
        prev, n = node, node.parent
        while n is not None and n.kind not in DECLS:
            k = n.kind
            if k == SK.InvocationExpression:
                if n.left.kind == SK.SystemName and str(n.left).strip() in PRINT_TASKS:
                    return True
            elif k in ASSERTIONS:
                return prev is not n.action  # the condition, not the action's statements
            elif k == SK.NamedParamAssignment:
                inst = n.parent.parent if n.parent is not None else None
                if inst is None or inst.kind != SK.HierarchyInstantiation:
                    return False
                child = inst.type.valueText
                # An instantiation of a definition the design never
                # elaborates is in a generate branch no instance takes: it
                # makes no logic.
                return child not in self.defs or self.is_label(child, n.name.valueText)
            elif k == SK.Declarator:
                decl = n.parent
                if decl is not None and decl.kind == SK.ParameterDeclaration:
                    return self.is_label(dname, n.name.valueText)
                return False
            prev, n = n, n.parent
        return False


class Node:
    """One elaborated module instance."""
    __slots__ = ("sym", "defn", "params", "parent", "kids", "key", "depth")

    def __init__(self, sym, defn, params, parent, depth):
        self.sym, self.defn, self.params, self.parent, self.depth = sym, defn, params, parent, depth
        self.kids, self.key = [], None


def instance_tree(comp):
    """The elaborated hierarchy's module instances (interfaces left out):
    [Node], parents before children, and {definition: syntax} of every
    definition elaborated, interfaces included."""
    nodes, defs = [], {}

    def add(sym, parent, depth):
        dfn = sym.definition
        defs.setdefault(dfn.name, dfn.syntax)  # (interfaces too: a parameter passed to one is looked up)
        if dfn.definitionKind != ast.DefinitionKind.Module:
            return
        params, kids = [], []
        body = sym.body

        def members(scope):
            for m in scope:
                k = m.kind
                if k == ast.SymbolKind.Parameter:
                    if not m.isLocalParam and scope is body:
                        params.append((m.name, num(lit(m))))
                elif k == ast.SymbolKind.TypeParameter:
                    if not m.isLocalParam and scope is body:
                        params.append((m.name, str(m.targetType.type)))
                elif k == ast.SymbolKind.Instance:
                    kids.append(m)
                elif k == ast.SymbolKind.InstanceArray:
                    stack = [m]
                    while stack:
                        for e in stack.pop().elements:
                            if e.kind == ast.SymbolKind.Instance:
                                kids.append(e)
                            elif e.kind == ast.SymbolKind.InstanceArray:
                                stack.append(e)
                elif k == ast.SymbolKind.GenerateBlock:
                    if not m.isUninstantiated:
                        members(m)
                elif k == ast.SymbolKind.GenerateBlockArray:
                    for e in m.entries:
                        if not e.isUninstantiated:
                            members(e)
        members(body)
        node = Node(sym, dfn.name, tuple(params), parent, depth)
        nodes.append(node)
        if parent is not None:
            parent.kids.append(node)
        for c in kids:
            add(c, node, depth + 1)
    for t in comp.getRoot().topInstances:
        add(t, None, 0)
    return nodes, defs


def clocked(pb):
    """Whether a procedural block is clocked: always_ff, or always on an edge."""
    k = pb.procedureKind
    if k == ast.ProceduralBlockKind.AlwaysFF:
        return True
    if k != ast.ProceduralBlockKind.Always or pb.body.kind != ast.StatementKind.Timed:
        return False
    t = pb.body.timing
    events = [t] if t.kind == ast.TimingControlKind.SignalEvent else \
        list(t.events) if t.kind == ast.TimingControlKind.EventList else []
    return any(e.kind == ast.TimingControlKind.SignalEvent and e.edge != ast.EdgeKind.None_ for e in events)


LOOP_TRIPS_MAX = 4096
STOP_OPS = {"LessThan": lambda i, e: e - i, "LessThanEqual": lambda i, e: e - i + 1,
            "GreaterThan": lambda i, e: i - e, "GreaterThanEqual": lambda i, e: i - e + 1,
            "Inequality": lambda i, e: abs(e - i)}


def loop_trips(loop, ctx):
    """A procedural for loop's trip count where its one loop variable starts
    at a constant, is compared with a constant and steps by one (++, --);
    else 1. The backend unrolls such a loop: its body is that many copies."""
    try:
        if len(loop.loopVars) != 1 or len(loop.steps) != 1 or loop.loopVars[0].initializer is None:
            return 1
        var, stop, step = loop.loopVars[0], loop.stopExpr, loop.steps[0]
        if stop.kind != ast.ExpressionKind.BinaryOp or step.kind != ast.ExpressionKind.UnaryOp:
            return 1
        op = str(stop.op).split(".")[-1]
        if op not in STOP_OPS or getattr(stop.left, "symbol", None) is not var:
            return 1
        start, end = int(var.initializer.eval(ctx).value), int(stop.right.eval(ctx).value)
        up = "increment" in str(step.op).split(".")[-1].lower()
        if up != op.startswith("Less") and op != "Inequality":
            return 1
        return max(1, min(LOOP_TRIPS_MAX, STOP_OPS[op](start, end)))
    except Exception:  # not constant: counted once
        return 1


def const_branch(st, ctx):
    """The branch an if statement always takes, where its condition is a
    constant (a parameter's, `RESET_RAM && reset` with RESET_RAM 0): True
    (the if branch), False (the else branch), else None."""
    try:
        conds = list(st.conditions)
        if len(conds) != 1 or conds[0].pattern is not None:
            return None
        v = conds[0].expr.eval(ctx)  # no value (unset) where it is not a constant
        return True if v.isTrue() else False if v.isFalse() else None
    except Exception:
        return None


def body_stats(body):
    """A body's elaborated nodes (symbols, statements, expressions), its
    instances' bodies left out (the size of the logic it adds), and whether
    it has clocked state of its own. The body of a for loop in an always
    process counts once per trip (loop_trips): elaboration keeps such a loop
    rolled, the backend's logic has every trip of it. The branch an if never
    takes (its condition a constant) does not count: the backend's logic has
    none of it (a memory's reset loop when the memory is not reset)."""
    n, state, ctx, mult, rolled = 0, False, ast.EvalContext(body), [1], [False]

    def visit(x):
        nonlocal n, state
        n += mult[-1]
        k = getattr(x, "kind", None)
        if x is not body and k in (ast.SymbolKind.Instance, ast.SymbolKind.InstanceArray):
            return ast.VisitAction.Skip
        if k == ast.SymbolKind.ProceduralBlock:
            if not state and clocked(x):
                state = True
            # initial and final run once: their loops are not per-cycle logic
            rolled[0] = x.procedureKind in (ast.ProceduralBlockKind.Initial, ast.ProceduralBlockKind.Final)
        elif k == ast.StatementKind.ForLoop and not rolled[0]:
            mult.append(mult[-1] * loop_trips(x, ctx))
            x.body.visit(visit)
            mult.pop()
            return ast.VisitAction.Skip
        elif k == ast.StatementKind.Conditional:
            take = const_branch(x, ctx)
            if take is not None:
                branch = x.ifTrue if take else x.ifFalse
                if branch is not None:
                    branch.visit(visit)
                return ast.VisitAction.Skip
        return ast.VisitAction.Advance
    body.visit(visit)
    return n, state


def interface_ports(sym):
    return any(p.kind == ast.SymbolKind.InterfacePort for p in sym.body.portList)


def plain_ports(sym):
    """Whether every port is an input, an output or an interface port (no
    inout, ref or multiport): a boundary the engine can copy."""
    for p in sym.body.portList:
        if p.kind == ast.SymbolKind.Port:
            if str(p.direction).split(".")[-1] not in ("In", "Out"):
                return False
        elif p.kind != ast.SymbolKind.InterfacePort:
            return False
    return True


# The policy. An instance of a class costs an evaluation and the
# copies of its links every cycle, and a class's outputs that depend on its
# inputs in the same cycle (no register between) are settled in level order;
# what a class buys is its compilation shared by its instances, and its own
# compilation beside the others'. So:
#  * Shared classes. A group with state whose instances are at least two per
#    instance of the class around them (the top's: the design) and each of at
#    least REUSE_MIN nodes: compiled once instead of once per copy. Groups are
#    taken outermost first, so a class's parts that it has once per instance
#    stay in it (they are compiled once with it already).
#  * Split classes. While a unit (the top's own logic, or a class's own
#    logic, without the classes inside it) is over SPLIT_PARTS-th of the
#    design's compiled logic (and over SPLIT_MIN nodes), the subtree of the
#    largest such unit that cuts it most evenly (with state, and leaving both
#    parts at least SPLIT_MIN nodes) becomes a class: the backend compiles
#    the units side by side, so the build takes about its largest unit's time.
# A group without state never becomes a class: every output of it would be a
# combinational one, an extra level to settle for nothing it shares.
REUSE_MIN = 10000
SPLIT_PARTS = 16
SPLIT_MIN = 20000


class Group:
    __slots__ = ("defn", "key", "nodes", "size", "state", "reason", "name", "nested", "lift", "eligible")

    def __init__(self, defn, key):
        self.defn, self.key, self.nodes = defn, key, []
        self.size = 0
        self.state = False
        self.reason = self.name = ""
        self.nested = self.lift = False
        self.eligible = True


def discover(comp, files, top, exclude=(), reuse_min=REUSE_MIN, split_parts=SPLIT_PARTS, split_min=SPLIT_MIN):
    """The design's classes and the units to lift for them: (groups chosen,
    every group, {definition: unit spec}, the design's size)."""
    nodes, defs = instance_tree(comp)
    inst_names = collections.defaultdict(set)
    for n in nodes:
        inst_names[n.defn].add(n.sym.name)
    labels = Labels(defs, files, inst_names)
    by_def = collections.defaultdict(list)
    for n in nodes:
        by_def[n.defn].append(n)
    # 1. Labels: of the parameters whose values differ between a definition's
    # instances, those that cannot change its logic.
    dropped = {}
    for dname, ns in by_def.items():
        distinct = [dict(x) for x in {n.params for n in ns}]
        differ = [p for p, _ in ns[0].params if len({repr(x.get(p)) for x in distinct}) > 1]
        dropped[dname] = [p for p in differ if labels.is_label(dname, p)]
    has_iface = {d: interface_ports(ns[0].sym) for d, ns in by_def.items()}
    groups = collections.OrderedDict()
    for n in nodes:
        drop = dropped[n.defn]
        n.key = (n.defn, tuple(x for x in n.params if x[0] not in drop) +
                 (iface_key(n.sym) if has_iface[n.defn] else ()))
        g = groups.get(n.key)
        if g is None:
            g = groups[n.key] = Group(n.defn, n.key)
        g.nodes.append(n)
    group_of = lambda n: groups[n.key]
    # Sizes and state: a group's instances have one body; its size is its own
    # logic and that of every instance below it.
    for n in reversed(nodes):  # children first
        g = group_of(n)
        if not g.size:
            own, state = body_stats(n.sym.body)
            g.size = own + sum(group_of(c).size for c in n.kids)
            g.state = state or any(group_of(c).state for c in n.kids)
    root = nodes[0]
    total = group_of(root).size
    for g in groups.values():
        n0 = g.nodes[0]
        if n0 is root:
            g.eligible = False
        elif g.defn in exclude:
            g.eligible, g.reason = False, "excluded"
        elif not g.state:
            g.eligible = False
        elif not plain_ports(n0.sym):
            g.eligible, g.reason = False, "inout or ref ports"
    chosen = set()

    def enclosing(n):
        p = n.parent
        while p is not None and id(group_of(p)) not in chosen:
            p = p.parent
        return p
    # 2a. Shared classes, outermost first.
    for g in sorted(groups.values(), key=lambda g: min(n.depth for n in g.nodes)):
        if not g.eligible or len(g.nodes) < 2 or g.size < reuse_min:
            continue
        around = {id(enclosing(n)) for n in g.nodes}
        per = len(g.nodes) / len(around)
        if per >= 2:
            chosen.add(id(g))
            g.reason = f"shared: {len(g.nodes)} instances, {per:g} per enclosing instance"

    # 2b. Split classes: the largest unit cut while it is too large.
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
        g.reason = f"split: {part} of {size} nodes of {group_of(rep).defn}'s unit"

    chosen = [g for g in groups.values() if id(g) in chosen]
    # 3. The units: a definition with a chosen group is lifted if a plain
    # module name cannot stand for the group.
    sets_of = collections.defaultdict(set)
    full_of = collections.defaultdict(set)
    for g in groups.values():
        sets_of[g.defn].add(g.key)
        for n in g.nodes:
            full_of[g.defn].add(n.params)
    units = collections.OrderedDict()
    for g in chosen:
        d = g.defn
        if has_iface[d] or dropped[d] or len(full_of[d]) > 1:
            g.lift = True
            if d not in units:
                opts = []
                if dropped[d]:
                    opts.append("drop=" + ",".join(dropped[d]))
                if len(sets_of[d]) > 1:
                    opts.append("sets")
                units[d] = d + (":" + ";".join(opts) if opts else "")
        else:
            g.name = d
    in_class = set()
    for g in chosen:
        in_class.update(id(n) for n in g.nodes)
    for g in chosen:
        p = g.nodes[0].parent
        while p is not None and id(p) not in in_class:
            p = p.parent
        g.nested = p is not None
    return chosen, list(groups.values()), units, total


def write_discovery(path, chosen, groups, units, total, skipped, classes, nest):
    rows = []
    for g in sorted(groups, key=lambda g: -g.size * len(g.nodes)):
        if g.size * len(g.nodes) < total * 0.002 and not g.reason:
            continue
        rows.append({"definition": g.defn, "instances": len(g.nodes), "size": g.size, "state": g.state,
                     "class": g.name, "reason": g.reason,
                     "first": g.nodes[0].sym.hierarchicalPath,
                     "params": {p: (v if isinstance(v, (int, str)) else str(v)) for p, v in g.key[1]
                                if not p.endswith(".")}})
    with open(path, "w") as f:
        json.dump({"design_size": total, "classes": classes, "nest": nest, "units": list(units.values()),
                   "skipped": skipped, "groups": rows}, f, indent=1)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--srcs", required=True)
    ap.add_argument("--top", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--unit", action="append", default=[],
                    help="U[:drop=P,...][;port=P,...][;sets]: lift U (with --discover: U's options, "
                         "in place of those discovery finds)")
    ap.add_argument("--max-generate-steps", type=int, default=0,
                    help="slang's generate-loop step limit (0: slang's default)")
    ap.add_argument("--discover", action="store_true",
                    help="pick the classes and the units to lift from the hierarchy; writes "
                         "<out>/discovery.json (its classes, nest, units and why)")
    ap.add_argument("--exclude", action="append", default=[], metavar="DEFINITION",
                    help="with --discover: never a class of this definition")
    ap.add_argument("--reuse-min", type=int, default=REUSE_MIN,
                    help="with --discover: the size (elaborated nodes) of an instance of a shared class, "
                         "at least")
    ap.add_argument("--split-parts", type=int, default=SPLIT_PARTS,
                    help="with --discover: split the largest unit while it is over this fraction (1/N) "
                         "of the design's compiled logic (0: no split classes)")
    ap.add_argument("--split-min", type=int, default=SPLIT_MIN,
                    help="with --discover: the size (elaborated nodes) of each part of a split, at least")
    a = ap.parse_args()
    if not a.unit and not a.discover:
        ap.error("no --unit and no --discover: nothing to lift")
    a.out = os.path.abspath(a.out)
    defines, incdirs, files = read_srcs(a.srcs)
    d, comp, am, graph = elaborate(defines, incdirs, files, a.top, a.max_generate_steps)
    sm = comp.sourceManager
    units = {u.name: u for u in (Unit(s) for s in a.unit)}
    explicit = set(units)
    chosen = []
    if a.discover:
        chosen, groups, specs, total = discover(comp, files, a.top, set(a.exclude), a.reuse_min, a.split_parts, a.split_min)
        for dname, spec in specs.items():
            if dname not in units:
                units[dname] = Unit(spec)
    # Only the elaborated hierarchy: slang also builds placeholder instances of
    # uninstantiated definitions, which must not count.
    for name, insts in find_instances(comp, graph, list(units)).items():
        units[name].insts = insts
    # A unit this configuration has no instance of is not an error: one unit
    # list serves configurations with and without it (a manifest's units, as
    # its class list, where a class with no instance is skipped too).
    for name in [n for n, u in units.items() if not u.insts]:
        print(f"lift: {name}: no instance in this design, skipped", file=sys.stderr)
        del units[name]

    edits = collections.defaultdict(list)  # file -> [(start, end, text)]
    wrappers, of_inst, skipped = {}, {}, []
    uid = 0
    lifted_sites = set()
    for u in list(units.values()):
        try:
            w, e, s, oi, uid = lift_unit(u, sm, am, uid)
        except LiftError as err:
            if u.name in explicit:
                sys.exit(str(err))
            # A discovered unit: its classes are left out.
            print(f"lift: {u.name}: not lifted, no class of it ({err})", file=sys.stderr)
            skipped.append({"unit": u.name, "why": str(err)})
            del units[u.name]
            continue
        wrappers.update(w)
        for f, es in e.items():
            edits[f].extend(es)
        lifted_sites |= s
        of_inst.update(oi)

    pr = Promoter(comp, sm, lifted_sites, graph)
    for u in units.values():
        for pp in u.ports:
            pr.promote(u.name, pp)
    pr.convert_sites()
    for f, es in pr.edits.items():
        edits[f].extend(es)
    if pr.done:
        print("lift: promoted " + ", ".join(f"{d}.{p}" for d, p in pr.done))

    os.makedirs(os.path.join(a.out, "src"), exist_ok=True)
    out_files = []
    by_real = {os.path.realpath(str(k)): k for k in edits}
    applied, matched = 0, set()
    for f in files:
        dst = os.path.join(a.out, "src", os.path.basename(f))
        key = by_real.get(os.path.realpath(f))
        if key is not None:
            open(dst, "w", encoding="latin-1").write(apply_edits(src_text(f), edits[key]))
            applied += 1
            matched.add(key)
        else:
            shutil.copyfile(f, dst)
        out_files.append(dst)
    if applied != len(edits):
        sys.exit(f"lift: edits for unmatched files: {sorted(set(edits) - matched)}")
    for name, text in wrappers.items():
        p = os.path.join(a.out, "src", f"{name}.sv")
        open(p, "w").write(text)
        out_files.append(p)
    if a.discover:
        # Each chosen group's class: its wrapper where its definition was
        # lifted, else the module itself.
        classes = []
        for g in chosen:
            if g.lift:
                g.name = of_inst.get(g.nodes[0].sym.hierarchicalPath, "")
                if not g.name:
                    g.reason += " (not lifted)"
                    continue
            if g.name not in classes:
                classes.append(g.name)
        nest = any(g.nested and g.name for g in chosen)
        write_discovery(os.path.join(a.out, "discovery.json"), chosen, groups,
                        {n: u for n, u in specs.items() if n in units}, total, skipped, classes, nest)
        print(f"lift: discovered {len(classes)} classes ({sum(len(g.nodes) for g in chosen if g.name)} "
              f"instances{', nested' if nest else ''}): {' '.join(classes)}")
    # Written last: the list is the build's mark of a finished lift.
    with open(os.path.join(a.out, "srcs.f"), "w") as o:
        for x in defines:
            o.write(f"+define+{x}\n")
        for x in incdirs:
            o.write(f"+incdir+{x}\n")
        o.write(f"+incdir+{os.path.join(a.out, 'src')}\n")
        for x in out_files:
            o.write(x + "\n")
    print(f"lift: wrote {len(out_files)} files ({applied} of {len(edits)} rewritten) to {a.out}")


if __name__ == "__main__":
    main()
