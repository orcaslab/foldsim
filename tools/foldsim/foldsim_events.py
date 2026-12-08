"""FOLDSIM_PROFILE, C1 (docs/profiling.md): the events of a tap file (--events FILE).

A tap file names events of RTL that is not edited (vendor IP, HLS output): each one an SV expression over the
signals of one module, which every instance of the module counts. TOML:

    [[event]]
    module = "Leaf"                # the SV module whose signals the expression reads
    expr   = "valid & ready"       # an SV expression over them ($countones(stall_vec), ...)
    label  = "fire"                # [A-Za-z_][A-Za-z0-9_]*, unique in the module
    kind   = "accumulate"          # (default) | "identity" | "max" | "min" | "histogram:B1,B2,..."
    width  = 24                    # optional: the counter's bits (default --profile-width)
    instances = "u_core*/..."      # optional: a glob of the instance paths the host keeps (all are counted)
    desc   = "..."                 # optional
    trigger = "win"                # optional: count only while this trigger is open: the module's own, else
                                   # that of the nearest enclosing instance (folded in the same class) whose
                                   # module defines one of the name (a core's `busy` over its pipeline's events)

    [[trigger]]                    # C7: a per-instance window, in each instance of the module
    module = "Leaf"
    name   = "win"                 # [A-Za-z_][A-Za-z0-9_]*, unique in the module
    start  = "v && d == 5"         # opens at a cycle this holds in (an SV expression; its OR)
    stop   = "d == 9"              # closes at a cycle this holds in (that cycle not counted); both optional
    # or: cycles = "100:2000"      # the target cycles [A, B) from the simulator's start, instead of start/stop
    # or: cycles = "host"          # [lo, hi) the host sets while the target runs (simulator input prof_hin)

    [[trace]]                      # C6: a trace record, emitted by each instance at every cycle `valid` holds
    module = "Leaf"
    name   = "commit"              # [A-Za-z][A-Za-z0-9]* (no underscore), unique in the module
    valid  = "commit_valid"        # one bit (an SV expression)
    fields = { pc = "commit_pc", insn = "commit_insn" }   # the record's fields, each an SV expression
    trigger = "win"                # optional: emitted only while this trigger is open

    [[monitor]]                    # C9: a monitor module (ordinary SV), bound to every instance of a module
    module  = "Leaf"               # the module it watches: instantiated in it, folded with it
    monitor = "GapMon"             # the monitor's SV module: its state per instance, its registers named as
                                   # observers (foldsim_obs_<kind>__<label>) sampled, the rest private
    label   = "gm"                 # [A-Za-z_][A-Za-z0-9_]*: the instance foldsim_obs_mod__<label>, unique in the module
    ports   = { clk = "clk", ev = "q[7] & ~d[0]" }   # each INPUT of the monitor: an SV expression of the module's
    params  = { W = "8" }          # optional: the monitor's parameters
    src     = "gapmon.sv"          # optional: the file defining the monitor (relative to the tap file), else the
                                   # sources' own

A monitor's outputs are left unconnected: it reads the module, nothing reads it (a port mapped onto a signal the
module drives is refused by the build's check: the models without their observers are the build's without
--profile). It becomes, before the module's `endmodule` (in <out>/events_src),

    GapMon #(.W(8)) foldsim_obs_mod__gm (.clk(clk), .ev(q[7] & ~d[0]));

Each event becomes, in a copy of the module's source (<out>/events_src), a net with the SV attributes
foldsim-profile-events-import reads (the same path as an event written in the RTL):

    (* foldsim_event = "fire", foldsim_kind = "accumulate", foldsim_origin = "tapfile" *)
    logic [$bits(valid & ready)-1:0] foldsim_tap_fire;
    assign foldsim_tap_fire = valid & ready;

so the SV front end resolves the names and widths, with the module's own semantics. An expression over signals of
two modules is an event of their common parent, named there. Refused by name: a module the sources do not define
exactly once, a duplicate label, an unknown kind or field.
"""

import os
import re
import sys

KINDS = ('accumulate', 'identity', 'max', 'min')
FIELDS = {'module', 'expr', 'label', 'kind', 'width', 'instances', 'desc', 'trigger'}
TRIGGER_FIELDS = {'module', 'name', 'start', 'stop', 'cycles'}


def fail(msg):
    sys.exit(f'foldsim: --events: {msg}')


def valid_kind(kind):
    if kind in KINDS:
        return True
    m = re.fullmatch(r'histogram:(\d+(?:,\d+)*)', kind)
    if not m:
        return False
    bounds = [int(x) for x in m.group(1).split(',')]
    return all(a < b for a, b in zip(bounds, bounds[1:]))


def read(path):
    """The events of the tap file at `path`: a list of dicts, checked."""
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    from foldsim_manifest import toml_module
    toml = toml_module()
    if toml is None:
        fail(f'{path}: reading a tap file needs Python >= 3.11 or the tomli package '
             f'(apt install python3-tomli, or pip install tomli); this is Python {sys.version.split()[0]}')
    try:
        with open(path, 'rb') as f:
            doc = toml.load(f)
    except (OSError, ValueError) as e:  # a TOMLDecodeError is a ValueError
        fail(f'{path}: {e}')
    tables = {'event', 'trigger', 'trace', 'monitor'}
    if set(doc) - tables:
        fail(f'{path}: unknown table(s) {", ".join(sorted(set(doc) - tables))} '
             '(only [[event]], [[trigger]], [[trace]] and [[monitor]])')
    events = doc.get('event', [])
    if not isinstance(events, list):
        fail(f'{path}: `event` is an array of tables ([[event]])')
    seen = set()
    for i, e in enumerate(events):
        where = f'{path}: event {i + 1}'
        extra = set(e) - FIELDS
        if extra:
            fail(f'{where}: unknown field(s) {", ".join(sorted(extra))}')
        for k in ('module', 'expr', 'label'):
            if not isinstance(e.get(k), str) or not e[k].strip():
                fail(f'{where}: `{k}` is required (a string)')
        if not re.fullmatch(r'[A-Za-z_$][\w$]*', e['module']):
            fail(f'{where}: module {e["module"]!r} is not an SV module name')
        if not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*', e['label']):
            fail(f'{where}: label {e["label"]!r} is not [A-Za-z_][A-Za-z0-9_]*')
        e.setdefault('kind', 'accumulate')
        if not valid_kind(e['kind']):
            fail(f'{where}: kind {e["kind"]!r}: not accumulate, identity, max, min or histogram:B1,B2,... '
                 '(increasing upper bounds)')
        if 'width' in e and (not isinstance(e['width'], int) or not 1 <= e['width'] <= 64):
            fail(f'{where}: width {e["width"]!r} is not 1 to 64')
        if (e['module'], e['label']) in seen:
            fail(f'{where}: label {e["label"]!r} twice in module {e["module"]}')
        seen.add((e['module'], e['label']))
        if ';' in e['expr'] or '`' in e['expr']:
            fail(f'{where}: expr {e["expr"]!r}: one SV expression (no `;`, no macro)')
        if 'trigger' in e and not (isinstance(e['trigger'], str)
                                   and re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*', e['trigger'])):
            fail(f'{where}: trigger {e.get("trigger")!r} is not [A-Za-z_][A-Za-z0-9_]*')
    triggers = doc.get('trigger', [])
    if not isinstance(triggers, list):
        fail(f'{path}: `trigger` is an array of tables ([[trigger]])')
    names = set()
    for i, t in enumerate(triggers):
        where = f'{path}: trigger {i + 1}'
        extra = set(t) - TRIGGER_FIELDS
        if extra:
            fail(f'{where}: unknown field(s) {", ".join(sorted(extra))}')
        for k in ('module', 'name'):
            if not isinstance(t.get(k), str) or not t[k].strip():
                fail(f'{where}: `{k}` is required (a string)')
        if not re.fullmatch(r'[A-Za-z_$][\w$]*', t['module']):
            fail(f'{where}: module {t["module"]!r} is not an SV module name')
        if not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*', t['name']):
            fail(f'{where}: name {t["name"]!r} is not [A-Za-z_][A-Za-z0-9_]*')
        for k in ('start', 'stop'):
            if k in t and (not isinstance(t[k], str) or not t[k].strip() or ';' in t[k] or '`' in t[k]):
                fail(f'{where}: {k} {t[k]!r}: one SV expression (no `;`, no macro)')
        if 'cycles' in t:
            m = re.fullmatch(r'(\d+):(\d+)', str(t['cycles']))
            if t['cycles'] != 'host' and (not m or int(m.group(1)) >= int(m.group(2))):
                fail(f'{where}: cycles {t["cycles"]!r} is not "A:B" with A < B, nor "host"')
            if 'start' in t or 'stop' in t:
                fail(f'{where}: cycles, or start and stop, not both')
        elif 'start' not in t:
            fail(f'{where}: a trigger needs start (and stop), or cycles')
        if (t['module'], t['name']) in names:
            fail(f'{where}: trigger {t["name"]!r} twice in module {t["module"]}')
        names.add((t['module'], t['name']))
        t['_trigger'] = True
    # Trace records (C6): the valid and each field become events of kinds `trace` and `field:<record>`.
    traces = doc.get('trace', [])
    if not isinstance(traces, list):
        fail(f'{path}: `trace` is an array of tables ([[trace]])')
    records = set()
    for i, t in enumerate(traces):
        where = f'{path}: trace {i + 1}'
        extra = set(t) - {'module', 'name', 'valid', 'fields', 'trigger', 'desc'}
        if extra:
            fail(f'{where}: unknown field(s) {", ".join(sorted(extra))}')
        for k in ('module', 'name', 'valid'):
            if not isinstance(t.get(k), str) or not t[k].strip():
                fail(f'{where}: `{k}` is required (a string)')
        if not re.fullmatch(r'[A-Za-z_$][\w$]*', t['module']):
            fail(f'{where}: module {t["module"]!r} is not an SV module name')
        if not re.fullmatch(r'[A-Za-z][A-Za-z0-9]*', t['name']):
            fail(f'{where}: name {t["name"]!r} is not [A-Za-z][A-Za-z0-9]* (no underscore)')
        fields = t.get('fields')
        if not isinstance(fields, dict) or not fields:
            fail(f'{where}: `fields` is required: a table of field = "SV expression"')
        for name, expr in [('valid', t['valid'])] + list(fields.items()):
            if not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*', name):
                fail(f'{where}: field {name!r} is not [A-Za-z_][A-Za-z0-9_]*')
            if not isinstance(expr, str) or not expr.strip() or ';' in expr or '`' in expr:
                fail(f'{where}: {name} {expr!r}: one SV expression (no `;`, no macro)')
        if 'trigger' in t and not (isinstance(t['trigger'], str)
                                   and re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*', t['trigger'])):
            fail(f'{where}: trigger {t.get("trigger")!r} is not [A-Za-z_][A-Za-z0-9_]*')
        if (t['module'], t['name']) in records or (t['module'], t['name']) in seen:
            fail(f'{where}: record {t["name"]!r} twice (or an event\'s label) in module {t["module"]}')
        records.add((t['module'], t['name']))
        head = {'module': t['module'], 'label': t['name'], 'kind': 'trace', 'expr': t['valid'],
                '_net': f'foldsim_trc_{t["name"]}'}
        for k in ('trigger', 'desc'):
            if k in t:
                head[k] = t[k]
        events.append(head)
        for name, expr in fields.items():
            events.append({'module': t['module'], 'label': name, 'kind': f'field:{t["name"]}', 'expr': expr,
                           '_net': f'foldsim_trc_{t["name"]}_{name}'})
    # Monitors (C9): an instance of the monitor in the module, named as an observer module.
    monitors = doc.get('monitor', [])
    if not isinstance(monitors, list):
        fail(f'{path}: `monitor` is an array of tables ([[monitor]])')
    labels = set()
    for i, m in enumerate(monitors):
        where = f'{path}: monitor {i + 1}'
        extra = set(m) - {'module', 'monitor', 'label', 'ports', 'params', 'src'}
        if extra:
            fail(f'{where}: unknown field(s) {", ".join(sorted(extra))}')
        for k in ('module', 'monitor', 'label'):
            if not isinstance(m.get(k), str) or not m[k].strip():
                fail(f'{where}: `{k}` is required (a string)')
        for k in ('module', 'monitor'):
            if not re.fullmatch(r'[A-Za-z_$][\w$]*', m[k]):
                fail(f'{where}: {k} {m[k]!r} is not an SV module name')
        if m['module'] == m['monitor']:
            fail(f'{where}: a module does not monitor itself')
        if not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*', m['label']):
            fail(f'{where}: label {m["label"]!r} is not [A-Za-z_][A-Za-z0-9_]*')
        if (m['module'], m['label']) in labels:
            fail(f'{where}: monitor {m["label"]!r} twice in module {m["module"]}')
        labels.add((m['module'], m['label']))
        for k in ('ports', 'params'):
            table = m.get(k, {})
            if k == 'ports' and (not isinstance(table, dict) or not table):
                fail(f'{where}: `ports` is required: a table of input = "SV expression"')
            if not isinstance(table, dict):
                fail(f'{where}: `{k}` is a table of name = "SV expression"')
            for name, expr in table.items():
                if not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_$]*', name):
                    fail(f'{where}: {k[:-1]} {name!r} is not an SV identifier')
                if not isinstance(expr, (str, int)) or not str(expr).strip() or ';' in str(expr) \
                        or '`' in str(expr):
                    fail(f'{where}: {name} {expr!r}: one SV expression (no `;`, no macro)')
        if 'src' in m:
            src = os.path.join(os.path.dirname(os.path.abspath(path)), str(m['src']))
            if not os.path.isfile(src):
                fail(f'{where}: src {m["src"]!r}: no such file ({src})')
            m['_src'] = src
        m['_monitor'] = True
    # (An event's trigger may be one the RTL defines: the import checks that it exists.)
    return events + triggers + monitors


def _strip_comments(text):
    """`text` with comments and strings blanked (same length), for finding module boundaries."""
    out = list(text)
    i, n = 0, len(text)
    while i < n:
        if text.startswith('//', i):
            j = text.find('\n', i)
            j = n if j < 0 else j
        elif text.startswith('/*', i):
            j = text.find('*/', i + 2)
            j = n if j < 0 else j + 2
        elif text[i] == '"':
            j = i + 1
            while j < n and text[j] != '"' and text[j] != '\n':
                j += 2 if text[j] == '\\' else 1
            j = min(j + 1, n)
        else:
            i += 1
            continue
        for k in range(i, j):
            if out[k] != '\n':
                out[k] = ' '
        i = j
    return ''.join(out)


def inject(files, events, outdir):
    """The source list with each module an event names read from a copy (in `outdir`) that carries the events'
    attributed nets before its `endmodule`."""
    if not events:
        return files
    # (A monitor's own source, when the tap file names it: after the design's.)
    for e in events:
        if e.get('_src') and e['_src'] not in [os.path.abspath(f) for f in files]:
            files = files + [e['_src']]
    by_module = {}
    for e in events:  # (and triggers)
        by_module.setdefault(e['module'], []).append(e)
    found = {m: [] for m in by_module}
    texts = {}
    for f in files:
        if not re.search(r'\.(s?v|svh?|vh)$', f):
            continue
        try:
            text = open(f).read()
        except OSError:
            continue
        clean = _strip_comments(text)
        for m in by_module:
            for hit in re.finditer(r'(?m)^[ \t]*(?:extern[ \t]+)?(?:macro)?module[ \t]+(?:(?:static|automatic)[ \t]+)?'
                                   + re.escape(m) + r'\b', clean):
                if clean[:hit.start()].rstrip().endswith('extern'):
                    continue
                found[m].append((f, hit.start()))
        texts[f] = (text, clean)
    for m, hits in found.items():
        if len(hits) != 1:
            fail(f'module {m}: defined {len(hits)} times in the sources (an event needs exactly one definition'
                 + (f': {", ".join(sorted({h[0] for h in hits}))}' if hits else '') + ')')
    os.makedirs(outdir, exist_ok=True)
    edits = {}
    for m, [(f, start)] in found.items():
        text, clean = texts[f]
        end = re.search(r'\bendmodule\b', clean[start:])
        if not end:
            fail(f'module {m} in {f}: no endmodule')
        at = start + end.start()
        lines = ['', f'  // foldsim --events: {len(by_module[m])} event(s), trigger(s) and monitor(s) of the tap file']
        for e in by_module[m]:
            if e.get('_monitor'):
                params = ', '.join(f'.{k}({v})' for k, v in e.get('params', {}).items())
                ports = ', '.join(f'.{k}({v})' for k, v in e['ports'].items())
                lines.append(f'  {e["monitor"]} {"#(" + params + ") " if params else ""}'
                             f'foldsim_obs_mod__{e["label"]} ({ports});')
                continue
            if e.get('_trigger'):
                roles = [('cycles', "1'b0")] if 'cycles' in e else [(r, e[r]) for r in ('start', 'stop') if r in e]
                for role, expr in roles:
                    attrs = [f'foldsim_trigger = "{e["name"]}"', f'foldsim_role = "{role}"',
                             'foldsim_origin = "tapfile"']
                    if role == 'cycles':
                        attrs.append(f'foldsim_cycles = "{e["cycles"]}"')
                    net = f'foldsim_trg_{e["name"]}_{role}'
                    lines.append(f'  (* {", ".join(attrs)} *)')
                    lines.append(f'  logic [$bits({expr})-1:0] {net};')
                    lines.append(f'  assign {net} = {expr};')
                continue
            attrs = [f'foldsim_event = "{e["label"]}"', f'foldsim_kind = "{e["kind"]}"',
                     'foldsim_origin = "tapfile"']
            if 'width' in e:
                attrs.append(f'foldsim_width = "{e["width"]}"')
            if 'trigger' in e:
                attrs.append(f'foldsim_trigger = "{e["trigger"]}"')
            for k in ('desc', 'instances'):
                if k in e:
                    v = str(e[k]).replace('\\', '\\\\').replace('"', '\\"')
                    attrs.append(f'foldsim_{k} = "{v}"')
            net = e.get('_net') or f'foldsim_tap_{e["label"]}'
            lines.append(f'  (* {", ".join(attrs)} *)')
            lines.append(f'  logic [$bits({e["expr"]})-1:0] {net};')
            lines.append(f'  assign {net} = {e["expr"]};')
        edits.setdefault(f, []).append((at, '\n'.join(lines) + '\n'))
    out = []
    for f in files:
        if f in edits:
            text = texts[f][0]
            for at, ins in sorted(edits[f], reverse=True):
                text = text[:at] + ins + text[at:]
            g = os.path.join(outdir, os.path.basename(f))
            if os.path.exists(g) and any(os.path.basename(x) == os.path.basename(f) and x != f for x in edits):
                fail(f'two sources named {os.path.basename(f)} both carry events')
            with open(g, 'w') as h:
                h.write(text)
            f = g
        out.append(f)
    return out
