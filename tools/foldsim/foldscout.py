#!/usr/bin/env python3
"""FoldScout: one simulator for a range of a design's hardware parameter.

usage: foldscout --param NAME=LO..HI|NAME=V1,V2,... [--param ...] [--check-only]
                 [--values all|ends] [--restrict] [--enables]
                 [--combinations N] [--sampled] [--jobs J]
                 <foldsim options> <class> [<class> ...]

A design parameter (a macro the sources read, as `--define NAME=<value>` sets
it) whose value is a count of repeated things -- lanes, threads, cores, nodes
-- need not be fixed when the simulator is built. FoldScout builds the
simulator of the design at the parameter's largest value (`foldsim --static
--runtime-counts`), which then takes the count on an input and matches the
design built at any value of the range, cycle for cycle.

That holds only for a design whose netlist at a smaller value is the largest
one's with instances left out. FoldScout does not assume it: it elaborates
the design at values of the range (`--values all`, the default up to 16
values, else the ends: LO, LO + 1, HI - 1 and HI), cuts each into its netlists
and models as the driver does (`foldsim --models-only`), and compares each
with what the largest value's gives under the simulator's rule:

  - a module whose instance count in the netlist that holds its instances
    follows the parameter is counted; its instances there are numbered in
    the order of their names, a run of digits as a number (a generate
    loop's index: the elaboration's order), and count n keeps the first n. Where that netlist is
    itself a module of several instances (leaves in each core), the count is
    of each one's children, the same in all;
  - an instance of the counted module reads the instances it read (none at
    or past n);
  - anything else that read instance i of it reads instance i where i is
    below the least count, and otherwise the instance as far from the last
    (i - most + n): the reader of the last instance reads the last one kept;
  - every model's body is the same, its ports named for the instances they
    then connect to.

Copies of a counted model (`--copies`, with or without `--interleave-copies`)
change none of this: the instances are numbered in that order
whatever copies simulate them, and the options go to the build as given.

Several parameters (`--param` more than once), each with the modules whose
counts follow it: every combination of their values is a design, compared
with the largest values' under each module's rule in turn (all combinations
up to 16, else each parameter's values at the others' largest, and every
parameter at its least). The simulator takes a count input a counted model.
A counted module that is itself a netlist (a core that holds leaves) is
counted by its own logic's model (`<module>_model`), and its children are
kept with it; that, and a count of each parent's children, need the classes
nested (`--nest`, which FoldScout adds to the build).

A count's models may follow the parameter too, in what a size is made of:
constants (the count read as data: a status register that returns it, a
compare of an index with it) and widths (an identifier of $clog2(N) bits in
a register, on a port, on the links between the instances and their
parent). Where the wiring is the largest design's as the count keeps it --
compared with a link's bits left out and a netlist's constant by its number
-- and models differ, those models are generalized over the parameter's
values exactly as a size's are (`foldsim-generalize-sizes`; the ports the
netlist's model names for instances that the count moves are paired as the
count moves them), and every value is checked on its own: the generalized
models with the value's constants bound, their ports brought to the
design's at that value (`foldsim-fit-ports`), must be the models the design
elaborates there. A port of fewer bits at a value is the largest value's
with zeros above, and that is shown, not assumed: an input is read with
zeros above the design's bits only because every output is required to be
bounded by the design's bits in every cycle (the narrowing's bound, from
the starting state and the inputs' zeros: an induction over the links), a
netlist's constant has the same number, and bits of the design's own input
that follow the parameter are refused. A model's input that every instance
ties to a constant that follows the parameter is a run-time input, as a
bound's. A constant that differs from instance to instance and follows the
parameter (an identifier computed from the count) stays, in the simulator,
the largest design's in each instance, and the model reads it through a
map from those constants to the value's, listed by the parameter's value
(`foldsim-map-input`, `--runtime-instance-inputs`): taken where the
instances that the largest design ties to one constant are tied to one
constant at every value (checked on the netlists elaborated), refused by
name otherwise. The simulator then takes the parameter's
value on one input, `param_<NAME>`, which lists the counts that follow it
and every run-time constant (`--runtime-counts MODEL:MIN=param_<NAME>@...`
with `--runtime-sizes`): a count and its constants cannot be set apart.
With several parameters each such model follows one of them.

A value whose netlist or models differ from that is reported with the lines
that differ, and no simulator is built: the design's wiring or a model's
logic depends on the parameter in a way a count does not express.

A count given as a list (--param N=1,2,4) is bound a listed value: the values
need be neither adjacent nor regular, and nothing is inferred from a value
that was not listed. Where a listed value's logic is not one shape with the
largest's and the other values are too few to tell its constants from, the
places where the values differ are selected at run time by the parameter's
value (foldsim-generalize-sizes select), each value checked as before; the
simulator takes the value on `param_<NAME>` even where nothing but the count
follows it, and a value not listed starts no frame (`param_<NAME>_unlisted`).

A parameter that no instance count follows may be a latency: the stages of a
fixed-latency pipeline (`foldsim --static --runtime-latencies`). FoldScout
then takes the latency out of every pipeline of every model at each value
(`foldsim-collapse-pipelines`: a pipeline becomes the function it computes)
and compares what is left. Where that is the same at every value, the
designs differ only in stages of delay, and the simulator is built at the
largest value with each pipeline whose stages follow the parameter taking
its latency on an input.

Reset shift chains -- a valid bit and the tags a pipeline carries beside
its data, cleared by a reset -- are taken out alike: each becomes its
elements read, from the farthest from its end on, so that designs whose
chains differ only in depth and are read as far from their ends compare the
same (a chain read in the middle at a place that moves does not). A chain
whose depth follows the parameter is built with --runtime-chains; the valid
chain of a gated pipeline must follow its stages one for one, and moves with
the pipeline's --runtime-latencies.

A parameter that moves neither a count nor a pipeline's stages nor a chain's
depth may be a size:
a queue's depth, a table's entries (given as a list where only some values
are meant: --param ENTRIES=4,8,16). The models that differ between the
values are then generalized (`foldsim-generalize-sizes`): the elaborations
are walked together, and where they are the same logic up to constants and
widths that follow the parameter, one model is made at the widest of each
width, the constants run-time inputs. FoldScout reports what moves (the
constants and their value at each value, the registers' bits, the memories'
rows and bits) and then checks every value, on its own: the generalized
model with that value's constants bound (`foldsim-bind-sizes`), brought to
the bits its values need (`foldsim-narrow-widths`), must be the model the
design elaborates at that value (`foldsim-same-model`). Only then is the
simulator built, at the largest value with `--runtime-sizes`; it takes the
parameter's value on its input `param_<NAME>`. A value at which a model is
not the same logic (the import folds a one-bit pointer or a compare against
zero its own way; a generate threshold) is left out of the generalization,
by name. It may still be the generalized model at some constants: FoldScout
tries the ones the other values suggest (a mask or a shift by $clog2 of the
value, a constant linear in it) and holds the value if the same check
passes at it, against the same elaboration. A value that stays refused is
reported with why, and nothing is built unless --restrict asks for the
simulator of the values that hold.
Whatever else differs -- the netlist's wiring, a model's ports, a pipeline's
stages together with a size -- is refused. One thing the check does not
establish is reported as a condition: a memory whose depth is not a power of
two at some value is one of more rows in the simulator, the same while the
design addresses no row past its depth (which is undefined in the design).

A size may also be a bound that the design takes on an input: an input of a
model that every instance ties to one constant, another at another value (a
wrap value; a mask of the entries a table may use, where the table's logic
has a comparator an entry and is not the same logic at another number of
entries). The simulator is then the largest value's with that input run-time
(`foldsim --runtime-inputs`, the value listed for each value of the
parameter). The check is that with a value's constants tied, the largest
value's models and that value's are the same once each is brought to the
bits and the state its values need: that the entries past the bound are
never valid, and so never read, is what the narrowing has to find (by
induction from the starting state) for the two to meet.

A parameter that flips a generate condition -- a unit present or absent,
another unit or another body in its place, a module with other ports, any
number of values (NAME=0,1 or NAME=0..3) -- bounds nothing: each value is
another circuit. It is an enable: every value's design is built in one
simulator, the modules the same at every value once, the others with every
value's body side by side, and the simulator's input param_<NAME> selects
one (`foldsim --runtime-enables`, foldsim-union-alternatives). The values'
elaborations are this tool's (a class the design has not at a value left
out there: `--alternative-of`); the driver unites them and checks each
value before anything is built: the united design with the value selected
must be the design elaborated there. FoldScout takes a parameter for an
enable where an RTL module is elaborated at some of its values only
(circt-verilog's modules, a specialization by its module's name) and no
instance count of a module present at every value follows it; with
`--enables`, also where the latency or size check refuses it. What cannot
be one simulator is refused by name: a port of the design's own that is
not the same at every value.

The kind is decided by what follows the parameter, in this order, each step
on what the elaborations show:

  0. an enable, if a module with instances at some values has none at others
     and an RTL module is elaborated at some values only (one --param);
  1. a count, if an instance count in a netlist follows it (read off the
     netlists alone; several --param are each a count);
  2. otherwise a latency, if, with every pipeline's latency and every reset
     chain's depth taken out, a pipeline's stages or a chain's depth follow
     it (one --param);
  3. otherwise a size, if the models differ: a bound where it reaches a model
     through an input that the netlist ties to a constant that follows it,
     else the models that differ generalized (one --param);
  4. with --enables, an enable where 2 or 3 refuses; else, where an RTL
     module is elaborated at some values only, an enable before 2.

A step that finds its kind and then fails its check refuses the parameter:
the next kind is not tried. None of them takes another's case -- a count
changes the netlist, a latency the registers of a pipeline or a chain, which
neither a size's generalization (state with no counterpart) nor a bound's
check (models that do not meet) accepts -- so the order decides only what is
reported. A count whose models follow its parameter as a size's do is one
parameter of two kinds (above); parameters of several kinds in one run are
a mix (below), checked at every combination of their values.

Writes <out>/foldscout.json: the parameter, the counted model, its count at
each value, and the simulator's count input (`counted`: one entry a counted
model, for several, and with models that follow the count `sizes`: the
models with their run-time constants, the tied inputs, the input
`param_<NAME>` -- which is then the counted model's `port`; for a latency: the pipelines and the chains that follow
it, each with its input; for a size: the sized models with their run-time
constants and what moves, or the bound, the values held and refused, and
the simulator's input `param_<NAME>`). With --check-only, only checks.

Counted models whose counts move in lock step with one parameter (a class
and another beside it, instance k of one reading instance k of the
other) are not each other's readers from outside: where the designs are not
the largest one under each model's rule alone, they are compared with the
models taken together (an instance of any of them reads the instances it
read). The simulator then counts them together (`--runtime-counts A+B:MIN`): one
count input, the first model's, and a read between their instances stays
at its instance.

A mix of parameters of several kinds (`--param` more than once, where they
are not counts all, with at most one flip beside them): counts, sizes,
latencies and flips in one simulator, built once at the largest value of
each. Every combination of their values is a design, and every one is
elaborated and checked before anything is built (up to --combinations of
them, 4096 by default; --jobs at a time). Nothing is assumed of one
parameter's independence of another: what each mechanism establishes along
its own parameter is established again at every combination of the others,
and what follows two parameters is found there and taken or refused:

  - a flip (an RTL module elaborated at some of a parameter's values only,
    on any line of the combinations along that parameter, and no count) is
    an enable, the innermost: this tool runs again on the other parameters,
    every design it elaborates united over the enable's values, each value
    checked by the driver at that combination. The others are then checked
    on the united design, which is what is built; a unit whose form follows
    another parameter is in it. Several flips are one enable of their
    combinations. A flip that is there at some values of another parameter
    only (no module is elaborated at some of its values only at the
    other's other values) is no enable of its own: refused by name, or,
    with --enables, one enable with that parameter, of their combinations.
    A flip that is there at every value of the others is an enable whatever
    modules it puts there at each (another form of the unit, a helper module
    some sizes alone instantiate): each combination's union is its own;
  - a latency (a pipeline's stages or a reset chain's depth move along it):
    every combination is compared, pipelines and chains taken out, with the
    combination that has the latencies at their largest and the others as
    they are. A pipeline's input takes its stages at the combination, which
    may follow several parameters. What is left to check is the
    combinations with the latencies at their largest;
  - counts and sizes are checked together at each of those: the wiring the
    largest design's as the counts keep it, every model that differs
    generalized over the values of the key it follows and, with the key's
    value bound, the design's model at that combination. A key is a
    parameter -- or several together (<A>__<B>, the number of their
    combination, on the input param_<A>__<B>) for a model or a tied input
    that follows more than one: a constant that is a product of two sizes,
    a width of $clog2(A * B) bits. A model is given the key its
    differences along each parameter's own values show; where its check
    then fails at a combination off those lines, the parameters off their
    largest there join its key, and every combination is checked again
    with the keys the simulator is built with. A combination at which a
    model is not the same logic is refused by name, and nothing is built
    unless --restrict asks for the simulator of the others.

More combinations than --combinations are refused. --sampled checks a
sample instead (each parameter's values and every two parameters'
combinations with the others at their largest, and every parameter at its
least) and says so, here and in foldscout.json: the simulator is then shown
exact at the sample alone. (Counts alone, the rule above for more than 16
combinations, are such a sample too.)

foldscout.json's `matrix` is the run matrix, for any kind and any number
of parameters: every configuration checked -- its parameters' values and
the number each run-time input of the simulator takes there (`inputs`; a
count, a latency's stages, a parameter's value, a joint key's or an
enable's combination number). Where the simulator is built, the inputs the
matrix sets are checked to be its count_, latency_ and param_ inputs, all of
them (`matrix_inputs`, with their bits), or no matrix is written.
"""
import argparse
import collections
import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import sys

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
import foldscout_jobs  # noqa: E402  (the checks' commands, several at a time)

HERE = os.path.dirname(os.path.realpath(__file__))


SAID = threading.local()


def log(*a):
    if getattr(SAID, 'lines', None) is not None:
        SAID.lines.append(('foldscout:', *a))
        return
    print('foldscout:', *a, file=sys.stderr)


def debug(*a):
    """(FOLDSCOUT_DEBUG=1: why a check takes another path.)"""
    # dev aids
    if os.environ.get('FOLDSCOUT_DEBUG'):
        log('debug:', *a)


def said_later(fn):
    """`fn` with what it says held: (its result, the lines) -- a check
    started ahead of where it is read (foldscout_jobs.Ahead), said there by
    say()."""
    def held(item):
        SAID.lines = []
        try:
            return fn(item), SAID.lines
        finally:
            SAID.lines = None
    return held


def say(lines):
    for line in lines:
        print(*line, file=sys.stderr)


def parse_modules(text):
    """{name: (header, [body lines])} of an MLIR file's hw.modules, in order."""
    mods = collections.OrderedDict()
    name, head, body = None, None, []
    for line in text.splitlines():
        m = re.match(r'  hw\.module (?:private )?@([\w$.]+)\(', line)
        if m and name is None:
            name, head, body = m.group(1), line, []
        elif name is not None and line == '  }':
            mods[name] = (head, body)
            name = None
        elif name is not None:
            body.append(line)
    return mods


INSTANCE = re.compile(r'hw\.instance "([^"]+)" @([\w$.]+)\(')


def instances(mods):
    """{model: [instance names, in the netlists' order]}."""
    out = collections.OrderedDict()
    for holder, names in holders(mods).items():
        for model, held in names.items():
            out.setdefault(model, []).extend(held)
    return out


def holders(mods):
    """{netlist: {module: [its instances' names there, in order]}}."""
    out = collections.OrderedDict()
    for name, (head, body) in mods.items():
        if 'foldsim.netlist' not in head:
            continue
        held = out.setdefault(name, collections.OrderedDict())
        for line in body:
            m = INSTANCE.search(line)
            if m:
                held.setdefault(m.group(2), []).append(m.group(1))
    return out


def design_counts(mods):
    """{module: its instances in the whole design}: its instances in each
    netlist that holds it, times that netlist's own (the logic model of a
    class of several instances is a model of as many)."""
    held = holders(mods)
    memo = {}

    def total(name):
        if name not in memo:
            parents = [(h, len(by[name])) for h, by in held.items() if name in by]
            memo[name] = sum(n * total(h) for h, n in parents) if parents else 1
        return memo[name]
    return {m: total(m) for by in held.values() for m in by}


def mangle(name):
    """An instance's name as foldsim-extract-models writes it in a port's."""
    return re.sub(r'\W', '_', name)


def natural_key(name):
    """An instance name's sort key: runs of digits as numbers (h_2 before h_10)."""
    return [(1, int(p), '') if p.isdigit() else (0, 0, p) for p in re.split(r'(\d+)', name) if p]


def canonical(mods, model, holder, names):
    """`mods` with the counted module's instance names (in SSA values and the
    instance op, and mangled in the ports named for them) as <model#k>, in
    the netlist that holds them and in that netlist's own logic's model."""
    token = {}
    # (Numbered in the order of their names, a run of digits as a number: a
    # generate loop's index, the elaboration's order, as the simulator
    # numbers a counted model's instances. The netlist's op order is
    # foldsim-sort's, which groups instances by what they read.)
    for k, name in enumerate(sorted(names, key=natural_key)):
        token[name] = k
        token[mangle(name)] = k
        # (And as an SSA value's name spells it, a character it cannot hold
        # in hex: a hierarchical name's `/` as `2F`.)
        token[re.sub(r'[^\w$.\-]', lambda m: '%02X' % ord(m.group(0)), name)] = k
    if not token:
        return mods
    alts = sorted(token, key=len, reverse=True)
    raw = re.compile(r'(?<![\w.])(' + '|'.join(re.escape(a) for a in alts) + r')(?=[."_]|$)')

    def sub(text):
        return raw.sub(lambda m: f'<{model}#{token[m.group(1)]}>', text)

    out = collections.OrderedDict()
    for name, (head, body) in mods.items():
        if name in (holder, holder + '_model'):
            out[name] = (sub(head), [sub(line) for line in body])
        else:
            out[name] = (head, body)
    return out


# With --runtime-widths (set in main): a model whose inputs take EVERY counted
# instance's output one by one (logic over the lanes in groups, a channel's
# sum of its lanes) reads lane k as lane k at every count: what it reads of a
# lane the count leaves out is no input of it there (absent), never moved to
# the last instance kept. OWN_READERS: those found
# (expected() fills it), for count_sizes' ports.
OWN_LANES = [False]
OWN_READERS = {}


def port_name(port):
    """The name of a header's port (`in %a : t`, `out a : t`)."""
    return port.split(' : ')[0].split()[-1].lstrip('%')


def in_names(port):
    """An input's names in a header (`in %a : t`; `in %a "a/b" : t`, the
    value's name and the port's own where they differ)."""
    words = port.split(' : ')[0].split()
    return list(dict.fromkeys([words[1].lstrip('%')] + [w.strip('"') for w in words[2:3]]))


def instance_parts(line):
    """An instance line as (results, text up to its `(`, arguments, result
    ports with their types), or None."""
    m = INSTANCE.search(line)
    if not m or ' -> (' not in line:
        return None
    start, depth, end = m.end(), 1, m.end()
    while end < len(line) and depth:
        depth += {'(': 1, ')': -1}.get(line[end], 0)
        end += 1
    eq = line.find(' = hw.instance ')
    indent = line[:len(line) - len(line.lstrip())]
    results = split_top(line[:eq].strip()) if eq >= 0 else []
    arrow = line.rindex(' -> (')
    return (indent, results, line[eq + 3 if eq >= 0 else len(indent):start], split_top(line[start:end - 1]),
            split_top(line[arrow + 5:line.rindex(')')]))


def expected(mods, model, most, least, n):
    """The largest value's modules as count n of `model` keeps them, and the
    reads that count cannot keep. `model` may be a list of counted models
    whose counts move together (the same at every value): an instance of
    any of them then reads the instances of all of them that it read."""
    models = [model] if isinstance(model, str) else list(model)
    problems = []
    out = collections.OrderedDict()
    token = re.compile('<(' + '|'.join(re.escape(m) for m in models) + r')#(\d+)>')

    # (Models reading a port of EVERY instance of a counted model one by one,
    # where the moving end cannot keep those reads: {model: {the port's name
    # after the instance}}, read lane by lane. A port read of some instances
    # only -- a chain's end, the last lane's -- keeps the moving end.)
    owners = {}
    if OWN_LANES[0]:
        for name, (head, body) in mods.items():
            if 'foldsim.netlist' in head:
                continue
            read = {}
            for p in ports_in_order(head):
                # (By both its names: the value's that the body reads, and
                # the port's own where it is spelled apart, `in %a "a/b"`,
                # which the module's instances name it by.)
                for spelled in ([] if p.startswith('out ') else in_names(p)):
                    t = token.match(spelled)
                    if t:
                        read.setdefault((t.group(1), spelled[t.end():]), set()).add(int(t.group(2)))
            # (Only where the moving end cannot keep the reads: an instance
            # read that the least count would move before the first. Decided
            # at the least count, the same at every count: a port read lane
            # by lane at one count and by the moving end at another would
            # pair the model's ports apart at each.)
            mine = {suffix for (_, suffix), ks in read.items()
                    if most > least and set(range(most)) <= ks
                    and any(k >= least and k - most + least < 0 for k in ks)}
            if mine:
                owners[name] = mine
        for k_, v_ in owners.items():
            OWN_READERS.setdefault(k_, set()).update(v_)
    tail = re.compile(r'[\w$.]*')

    def own_port(where, text):
        """Whether `text` (a port's name, quoted where it is spelled apart,
        or what follows a reference to one) starts with an instance's port
        that `where` reads lane by lane."""
        t = token.match(text.lstrip('"'))
        if not t:
            return False
        rest = text.lstrip('"')[t.end():]
        return (rest.rstrip('"') if text.startswith('"') else tail.match(rest).group(0)) in owners.get(where, ())

    def own_index(text):
        """The instance an own port (as own_port takes it) is of."""
        return int(token.match(text.lstrip('"')).group(2))

    def moved(line, where):
        def sub(m):
            if where in owners and tail.match(line, m.end()).group(0) in owners[where]:
                return m.group(0)
            i = int(m.group(2))
            if i < least:
                return m.group(0)
            j = i - most + n
            if j < 0:
                problems.append(f'{where}: reads instance {i} of {m.group(1)}, which is before the first at '
                                f'count {n}')
                return m.group(0)
            return f'<{m.group(1)}#{j}>'
        return token.sub(sub, line)

    # A module's outputs to instances the count leaves out (a value its logic
    # gives every instance, or each its own) go with them: its ports, what
    # its body puts on them, and where it is instantiated, their results.
    # An output to an instance kept is that instance's at every count.
    gone = {}
    for name, (head, body) in mods.items():
        outs = [p for p in ports_in_order(head) if p.startswith('out ')]
        left = [k for k, p in enumerate(outs)
                if any(int(t.group(2)) >= n for t in token.finditer(p.split(' : ')[0]))]
        if left:
            gone[name] = (set(left), len(outs))

    def kept_head(head, name):
        inner = head[head.index('(') + 1:head.rindex(')')]
        parts, k = [], 0
        for p in ports_in_order(head):
            # (An own reader: an input of a lane left out is none; the
            # others are the lanes' they are, not moved.)
            if not p.startswith('out ') and own_port(name, port_name(p)):
                if own_index(port_name(p)) < n:
                    parts.append(p)
                continue
            if p.startswith('out '):
                if name not in gone or k not in gone[name][0]:
                    parts.append(p)
                k += 1
            else:
                parts.append(moved(p, name))
        return head[:head.index('(') + 1] + ', '.join(parts) + head[head.rindex(')'):]

    def kept_output(line, name):
        m = re.match(r'(\s*hw\.output )(.*) : (.*)$', line)
        if name not in gone or not m:
            return moved(line, name)
        left, total = gone[name]
        values, types = split_top(m.group(2)), split_top(m.group(3))
        if len(values) != total or len(types) != total:
            return moved(line, name)
        keep = [k for k in range(total) if k not in left]
        if not keep:
            return m.group(1).rstrip()
        return (m.group(1) + ', '.join(moved(values[k], name) for k in keep)
                + ' : ' + ', '.join(types[k] for k in keep))

    def kept_own(line, m, where):
        """An instance of an own reader: without the arguments of lanes left
        out (and its results to instances left out); nothing moved."""
        parts = instance_parts(line)
        if not parts:
            return line
        indent, results, call, args, types = parts
        mod = m.group(2)
        args = [x if own_port(mod, x.split(':')[0].strip()) else moved(x, where) for x in args
                if not own_port(mod, x.split(':')[0].strip()) or own_index(x.split(':')[0].strip()) < n]
        left, total = gone.get(mod, (set(), None))
        if total is not None and len(results) == total and len(types) == total:
            keep = [k for k in range(total) if k not in left]
            results, types = [results[k] for k in keep], [types[k] for k in keep]
        return (indent + (', '.join(results) + ' = ' if results else '') + call + ', '.join(args) + ') -> ('
                + ', '.join(types) + ')')

    def kept_instance(line, m, where):
        """An instance of a module with outputs gone: its results without them."""
        left, total = gone[m.group(2)]
        eq = line.index(' = hw.instance ')
        indent = line[:len(line) - len(line.lstrip())]
        results = split_top(line[:eq].strip())
        arrow = line.rindex(' -> (')
        types = split_top(line[arrow + 5:line.rindex(')')])
        if len(results) != total or len(types) != total:
            return moved(line, where)
        keep = [k for k in range(total) if k not in left]
        return (indent + ', '.join(results[k] for k in keep) + moved(line[eq:arrow], where)
                + ' -> (' + ', '.join(types[k] for k in keep) + ')')

    def glue(body, name):
        """{line index: k} of the netlist's own operations (unnamed wiring)
        that read instance k of the counted models alone and that only that
        instance's lines (of any counted model) read -- or an own reader's
        arguments for k:
        instance k's wiring, kept and left out with it."""
        owner = {}
        for i, line in enumerate(body):
            m = INSTANCE.search(line)
            if m and m.group(2) in models and token.search(m.group(1)):
                owner[i] = int(token.search(m.group(1)).group(2))
        defs = {}
        for i, line in enumerate(body):
            d = re.match(r'\s*(%[\w.$<>#-]+) = ', line)
            if d and i not in owner and not INSTANCE.search(line) and ', ' not in line[:d.end()]:
                defs[d.group(1)] = (i, {int(t.group(2)) for t in token.finditer(line[d.end():])})
        users = {v: [j for j, line in enumerate(body) if j != i and re.search(re.escape(v) + r'(?![\w.$])', line)]
                 for v, (i, _) in defs.items()}
        # (An own reader's instance reads a value for instance k where only
        # its arguments for k's port read it: {line: [(k or None, arg)]}.)
        own_args = {}
        for j, line in enumerate(body):
            m = INSTANCE.search(line)
            parts = instance_parts(line) if m and m.group(2) in owners else None
            if parts:
                own_args[j] = [(own_index(a.split(':')[0].strip()) if own_port(m.group(2), a.split(':')[0].strip())
                                else None, a) for a in parts[3]]

        def reader(j, v):
            if j not in own_args:
                return owner.get(j, out.get(j))
            ks = {k for k, a in own_args[j] if re.search(re.escape(v) + r'(?![\w.$])', a)}
            # (Read in its results' types or by any other argument: none.)
            line = body[j]
            rest = line[:line.find(' = hw.instance ')] + line[line.rindex(' -> ('):]
            return ks.pop() if len(ks) == 1 and None not in ks and not re.search(
                re.escape(v) + r'(?![\w.$])', rest) else None
        # (Through chains of such operations: the instance whose lines alone
        # read them, until none is added.)
        out = {}
        for _ in range(len(defs) + 1):
            more = False
            for v, (i, ks) in defs.items():
                if i in out or not users[v]:
                    continue
                by = {reader(j, v) for j in users[v]}
                if len(by) == 1 and None not in by and ks <= by:
                    out[i] = by.pop()
                    more = True
            if not more:
                break
        return out

    for name, (head, body) in mods.items():
        lines = []
        mine = glue(body, name) if 'foldsim.netlist' in head else {}
        for i_, line in enumerate(body):
            if i_ in mine:
                if mine[i_] < n:
                    lines.append(line)
                continue
            m = INSTANCE.search(line)
            own = m and m.group(2) in models and token.search(m.group(1))
            if own:
                k = int(token.search(m.group(1)).group(2))
                if k >= n:
                    continue
                for t in token.finditer(line):
                    if int(t.group(2)) >= n:
                        problems.append(f'{name}: instance {k} of {m.group(2)} reads instance {t.group(2)} '
                                        f'of {t.group(1)}, which count {n} leaves out')
                lines.append(line)
            elif m and m.group(2) in owners and ' -> (' in line:
                lines.append(kept_own(line, m, name))
            elif m and m.group(2) in gone and ' -> (' in line:
                lines.append(kept_instance(line, m, name))
            elif line.lstrip().startswith('hw.output'):
                lines.append(kept_output(line, name))
            else:
                lines.append(moved(line, name))
        out[name] = (kept_head(head, name), lines)
    return out, problems


VALUE_REF = re.compile(r'%[\w.$<>#-]+')


def ports_left_out(want, got):
    """`want` (the largest design as the counts keep it at a value) with the
    ports that the value's design (`got`) has not left out: an array of
    ports whose length follows the parameter (an interface array of C
    elements: a port each), the elements past the value's length no ports
    there. A module loses the largest's ports that the value's has not (by
    name and direction; ports only the value's has are the check's to
    report) from its header, its hw.output and
    each instance of it (the arguments of those inputs, the results of
    those outputs); a netlist's wiring that only they read goes with them.
    Kept as it is (and reported by the check) where something kept would
    read a value left out: a netlist reading such a result or input
    elsewhere. Returns (`want` so, {module: {(direction, port)} left out});
    the size path names those ports absent at the value (a model's input
    there is gated off, its output no one's)."""
    gone = {}
    for name, (head, _) in want.items():
        if name in got:
            mine = {(d, n) for d, n, _ in port_list(head)}
            there = {(d, n) for d, n, _ in port_list(got[name][0])}
            if mine - there:
                gone[name] = mine - there
    if not gone:
        return want, {}
    out = collections.OrderedDict()
    for name, (head, body) in want.items():
        netlist = 'foldsim.netlist' in head
        outs = [n for d, n, _ in port_list(head) if d == 'out']
        lines = list(body)
        # (Values left out: the results of outputs left out, and a
        # netlist's own inputs left out.)
        dropped = {'%' + n for d, n in gone.get(name, ()) if d == 'in'} if netlist else set()
        for i, line in enumerate(lines):
            m = INSTANCE.search(line)
            parts = instance_parts(line) if m and m.group(2) in gone else None
            if parts:
                indent, results, call, args, types = parts
                left = gone[m.group(2)]
                # (A result is named for its output, `%<instance>.<port>`, a
                # character of the instance's name that a value's may not
                # hold written as its hex code: `a/b` as a2Fb.)
                own = '%' + re.sub(r'[^\w$.]', lambda c: f'{ord(c.group(0)):X}', m.group(1)) + '.'
                if len(types) != len(results) or not all(r.startswith(own) for r in results):
                    debug(f'ports left out: {name}: instance {m.group(1)}: results not named for their '
                          'outputs: kept as it is')
                    return want, {}
                # (An output's own name with such characters is written so in
                # its result: `%<instance>.a2Fb` for output "a/b".)
                hexed = lambda n: re.sub(r'[^\w$.]', lambda c: f'{ord(c.group(0)):X}', n)
                outs_left = {hexed(n) for d, n in left if d == 'out'}
                keep = [k for k, r in enumerate(results) if r[len(own):] not in outs_left]
                dropped |= {results[k] for k in range(len(results)) if k not in keep}
                # (An argument's port name quoted where it is no identifier:
                # "a/b": %v: t.)
                args = [x for x in args if ('in', x.split(':')[0].strip().strip('"')) not in left]
                # (What follows the result types stays: an instance's
                # attributes -- the values of an enable that have it, in a
                # module united over them.)
                lines[i] = (indent + (', '.join(results[k] for k in keep) + ' = ' if keep else '') + call
                            + ', '.join(args) + ') -> (' + ', '.join(types[k] for k in keep) + ')'
                            + line[line.rindex(')') + 1:])
            elif name in gone and re.match(r'\s*hw\.output ', line):
                mo = re.match(r'(\s*hw\.output )(.*) : (.*)$', line)
                values, tys = (split_top(mo.group(2)), split_top(mo.group(3))) if mo else ([], [])
                if not mo or len(values) != len(outs) or len(tys) != len(outs):
                    debug(f'ports left out: {name}: hw.output of {len(values)} values, {len(outs)} outputs: '
                          'kept as it is')
                    return want, {}
                keep = [k for k, n in enumerate(outs) if ('out', n) not in gone[name]]
                lines[i] = (mo.group(1) + ', '.join(values[k] for k in keep) + ' : '
                            + ', '.join(tys[k] for k in keep)) if keep else mo.group(1).rstrip()
        if netlist:
            # Wiring that only what was left out read (an operation without
            # a name whose value nothing reads any more, but did before):
            # left out too, to a fixpoint.
            before = collections.Counter(r for line in body for r in VALUE_REF.findall(line))
            # A word of the ports' bits side by side (a concat of every
            # element's valid, the last element's first): where its leading
            # operands are left out, the word is the rest -- the value's
            # narrower word, the bits above it zero (an absent output is
            # zero at its value: foldsim-generalize-sizes). Left out entirely
            # where every operand is. One left out below one kept: kept as
            # it is (the guard below refuses it).
            concat = re.compile(r'(\s*(%[\w.$<>#-]+) = comb\.concat )(.*) : (.*)$')
            changed = True
            while changed:
                changed = False
                for i, line in enumerate(lines):
                    mc = concat.match(line)
                    if not mc or mc.group(2) in dropped:
                        continue
                    ops, tys = split_top(mc.group(3)), split_top(mc.group(4))
                    if len(ops) != len(tys):
                        continue
                    k = 0
                    while k < len(ops) and ops[k] in dropped:
                        k += 1
                    if not k:
                        continue
                    changed = True
                    if k == len(ops):
                        dropped.add(mc.group(2))
                        lines[i] = ''
                    else:
                        lines[i] = mc.group(1) + ', '.join(ops[k:]) + ' : ' + ', '.join(tys[k:])
                lines = [l for l in lines if l != '']
            while True:
                uses = collections.Counter(r for line in lines for r in VALUE_REF.findall(line))
                dead = [i for i, line in enumerate(lines)
                        for d in [UNNAMED.match(line)] if d and not INSTANCE.search(line)
                        and uses[d.group(1)] == 1 and (before[d.group(1)] > 1
                                                       or any(r in dropped for r in VALUE_REF.findall(line)[1:]))]
                if not dead:
                    break
                for i in reversed(dead):
                    dropped.add(UNNAMED.match(lines[i]).group(1))
                    del lines[i]
            reads = lambda line: VALUE_REF.findall(line)[1:] if UNNAMED.match(line) else \
                VALUE_REF.findall(line[line.find(' = hw.instance ') + 1:] if INSTANCE.search(line) else line)
            bad = next((line for line in lines if any(r in dropped for r in reads(line))), None)
            if bad is not None:
                debug(f'ports left out: {name}: kept logic reads a value left out: {bad.strip()[:300]}: '
                      'kept as it is')
                return want, {}
        if name in gone:
            # (By the port's own name, as `gone` has it: quoted where it is
            # no identifier, `out "a/b" : t`.)
            named = port_list(head)
            assert len(named) == len(ports_in_order(head)), f'ports left out: {name}: a port of no known form'
            inner = [p for p, (d, n, _) in zip(ports_in_order(head), named) if (d, n) not in gone[name]]
            head = head[:head.index('(') + 1] + ', '.join(inner) + head[head.rindex(')'):]
        out[name] = (head, lines)
    return out, gone


def split_top(text):
    """`text` split at its commas outside brackets."""
    parts, level, last = [], 0, 0
    for k, ch in enumerate(text):
        level += {'<': 1, '(': 1, '[': 1, '{': 1, '>': -1, ')': -1, ']': -1, '}': -1}.get(ch, 0)
        if ch == ',' and not level:
            parts.append(text[last:k].strip())
            last = k + 1
    if text[last:].strip():
        parts.append(text[last:].strip())
    return parts


def ports_in_order(head):
    """A module header's ports, in its order."""
    inner = head[head.index('(') + 1:head.rindex(')')]
    return [p.strip() for p in re.split(r',\s*(?=(?:in|out|inout) )', inner) if p.strip()]


CONSTANT = re.compile(r'\s*(%[^ ]+) = hw\.(?:aggregate_)?constant ')


def used_constants(mods):
    """`mods`, each netlist without the constants nothing in it reads (one an
    instance the count leaves out alone was given: its index, say)."""
    out = collections.OrderedDict()
    for name, (head, body) in mods.items():
        if 'foldsim.netlist' in head:
            text = '\n'.join(body)
            keep = []
            for line in body:
                m = CONSTANT.match(line)
                if m and len(re.findall(re.escape(m.group(1)) + r'(?![\w.])', text)) < 2:
                    continue
                keep.append(line)
            body = keep
        out[name] = (head, body)
    return out


def ports(head):
    """A module header's ports, sorted: their order is not the design's."""
    inner = head[head.index('(') + 1:head.rindex(')')]
    return sorted(p.strip() for p in re.split(r',\s*(?=(?:in|out|inout) )', inner) if p.strip())


def by_name(line):
    """A netlist's instance line with its inputs sorted, each once: they
    connect by port name, in whatever order the model lists its ports, and
    two ports that a count gives one name and one value (the first instance
    and the last, at a count of one) are one port."""
    m = INSTANCE.search(line)
    if not m:
        return line
    start, depth, end = m.end(), 1, m.end()
    while end < len(line) and depth:
        depth += {'(': 1, ')': -1}.get(line[end], 0)
        end += 1
    args, level, last = [], 0, start
    for k in range(start, end - 1):
        level += {'<': 1, '(': 1, '>': -1, ')': -1}.get(line[k], 0)
        if line[k] == ',' and not level:
            args.append(line[last:k].strip())
            last = k + 1
    args.append(line[last:end - 1].strip())
    # (Its results likewise, each with the value it defines: by port name,
    # in name order -- a model's outputs made in another order at another
    # value, one of them the model's own there and wiring moved into it
    # here, are the same outputs.)
    head, tail = line[:start], line[end - 1:]
    eq, arrow = head.find(' = '), tail.find(' -> (')
    if eq >= 0 and arrow >= 0 and tail.rstrip().endswith(')'):
        indent = len(head) - len(head.lstrip())
        values = [v.strip() for v in head[indent:eq].split(',')]
        close = tail.rstrip().rindex(')')
        results, level, last = [], 0, arrow + 5
        for k in range(arrow + 5, close):
            level += {'<': 1, '(': 1, '>': -1, ')': -1}.get(tail[k], 0)
            if tail[k] == ',' and not level:
                results.append(tail[last:k].strip())
                last = k + 1
        results.append(tail[last:close].strip())
        if len(values) == len(results) and len(values) > 1:
            both = sorted(zip(results, values))
            head = head[:indent] + ', '.join(v for _, v in both) + head[eq:]
            tail = tail[:arrow + 5] + ', '.join(r for r, _ in both) + tail[close:]
    return head + ', '.join(sorted(set(args))) + tail


PURE = re.compile(r'^\s*(%[^=]+?) = (comb\.|hw\.(?:constant|aggregate_constant|bitcast|array_|struct_))')
TOKEN = re.compile(r'%[\w.$-]+')


def pruned(lines):
    """A model's body without the logic nothing reads (what fed the ports of
    instances a count leaves out) and with its unnamed values numbered in
    order: the largest design as a count keeps it, compared with a smaller
    one's, which its canonicalization pruned and numbered the same way."""
    lines = list(lines)
    while True:
        used = collections.Counter()
        defs = {}
        for k, l in enumerate(lines):
            m = PURE.match(l)
            names = set(TOKEN.findall(m.group(1))) if m else set()
            if m:
                defs[k] = {n.split(':')[0] for n in names}
            for t in TOKEN.findall(l if not m else l[m.end(1):]):
                used[t] += 1
        dead = {k for k, ns in defs.items() if not any(used[n] for n in ns)}
        if not dead:
            break
        lines = [l for k, l in enumerate(lines) if k not in dead]
    order = {}
    for l in lines:
        m = re.match(r'\s*(%\d+)\b', l)
        if m and m.group(1) not in order:
            order[m.group(1)] = f'%{len(order)}'
    if not order:
        return lines
    num = re.compile(r'%\d+\b')
    return [num.sub(lambda m: order.get(m.group(0), m.group(0)), l) for l in lines]


def differences(want, got, limit=6):
    """Lines telling how the modules `got` differ from `want`."""
    out = []
    for name in want:
        if name not in got:
            out.append(f'module {name}: missing')
    for name in got:
        if name not in want:
            out.append(f'module {name}: not in the largest design')
    for name, (head, body) in want.items():
        if name not in got:
            continue
        ghead, gbody = got[name]
        if set(ports(head)) != set(ports(ghead)):
            a, b = set(ports(head)), set(ports(ghead))
            for p in sorted(a - b)[:limit]:
                out.append(f'module {name}: port expected, absent: {p}')
            for p in sorted(b - a)[:limit]:
                out.append(f'module {name}: port not expected: {p}')
        netlist = 'foldsim.netlist' in head
        # A netlist is wiring: its lines in any order. A model's body too:
        # each line names what it defines and what it reads, so the same
        # lines are the same logic in any order (a register the pass makes
        # where another number of lanes has it made elsewhere); logic nothing
        # reads is pruned first.
        a = sorted(map(by_name, body)) if netlist else sorted(pruned(body))
        b = sorted(map(by_name, gbody)) if netlist else sorted(pruned(gbody))
        if a != b:
            sa, sb = set(a), set(b)
            only_a = [l for l in a if l not in sb]
            only_b = [l for l in b if l not in sa]
            for l in only_a[:limit]:
                out.append(f'module {name}: expected, absent: {l.strip()}')
            for l in only_b[:limit]:
                out.append(f'module {name}: not expected: {l.strip()}')
            if not only_a and not only_b:
                out.append(f'module {name}: the same lines in another order')
    return out


def by_function_first(by_text, differs):
    """A value's refusal where its models are neither the design's by their
    text nor by what they compute: what the check by function found first,
    each line with its model (that check decides: the text of a model that
    computes the same differs too, in the forms the canonicalizer left),
    then the first lines of the text check, their models' names unquoted so
    that only the models that differ by function are taken as named."""
    return (['not by what it computes: ' + x for x in differs[:6]]
            + ['(nor by its text: ' + re.sub(r"['@]", '', x) + ')' for x in by_text[:2]])


def state_notes(largest, others, counted):
    """State outside the counted models that some values have and the
    largest design has not, or the reverse: a generate over or on the
    parameter, in a parent. `others`: {point: its modules}."""
    notes = []
    skip = {c['module'] for c in counted} | {c['model'] for c in counted}
    reg = re.compile(r'\s*%(\S+) = seq\.firreg .*?(?:\{name = "([^"]+)"|$)')
    for pt, got in others.items():
        for name, (head, body) in largest.items():
            if name in skip or name not in got:
                continue
            here, there = (set(m.group(2) or m.group(1) for m in map(reg.match, b) if m)
                           for b in (got[name][1], body))
            for which, names in (('has', sorted(here - there)), ('has not', sorted(there - here))):
                if names:
                    notes.append(f'{point_name(pt)[1]}: {name} {which} the state {", ".join(names[:4])}'
                                 + (f' ... ({len(names) - 4} more)' if len(names) > 4 else '')
                                 + f' {"that" if which == "has" else "of"} the largest design'
                                 + (' has not' if which == 'has' else '')
                                 + ': a generate that follows the parameter')
    return notes


def point_name(point):
    """A combination of parameter values, as a directory's name and a message's."""
    return '.'.join(f'{p}_{v}' for p, v in point), ', '.join(f'{p}={v}' for p, v in point)


def models_at(driver, rest, out, point):
    """The design's netlists and models at the parameters' values `point`
    ((name, value), ...): models.mlir."""
    d = os.path.join(out, 'scout', point_name(point)[0])
    os.makedirs(d, exist_ok=True)
    # (Beside an enable: its values' designs at this point, if not there yet.)
    if '--runtime-enables' in rest:
        alternatives_at(driver, rest, out, point)
    # dev aids
    # (FOLDSCOUT_REUSE=1: a point's models kept from an earlier run of the
    # same options are read again, for debugging the checks.)
    if os.environ.get('FOLDSCOUT_REUSE') and os.path.exists(os.path.join(d, 'models.mlir')):
        return open(os.path.join(d, 'models.mlir')).read()
    cmd = [driver, *rest, '--static', '--models-only', '--out', d]
    for p, v in point:
        cmd += ['--define', f'{p}={v}']
    # (FOLDSCOUT_DEBUG: the driver's arguments kept beside the point's files, to run one elaboration again.)
    if os.environ.get('FOLDSCOUT_DEBUG'):
        with open(os.path.join(d, 'models.args'), 'w') as f:
            json.dump(cmd, f)
    r = subprocess.run(cmd, text=True, capture_output=True)
    # (A class the design does not have at this value: a unit a generate
    # condition leaves out, an enable's. The elaboration leaves it out.)
    if r.returncode and re.search(r'^(no module \S+ in the design|classes not in )',
                                                      r.stderr, re.M):
        r = subprocess.run(cmd + ['--alternative-of', '__'.join(p for p, _ in point)], text=True,
                           capture_output=True)
    if r.returncode:
        sys.stderr.write(r.stderr[-4000:])
        # (What refused it, by name, where the end of the output does not say.)
        for line in [l for l in r.stderr.splitlines() if re.search(r'\berror: ', l)][:4]:
            log(re.sub(r'^.*?\berror: ', '', line)[:400])
        sys.exit(f'foldscout: the design does not elaborate at {point_name(point)[1]} '
                 f'({os.path.join(d, "models.mlir")})')
    return open(os.path.join(d, 'models.mlir')).read()


def rtl_modules(design):
    """The RTL modules a design elaborated (circt-verilog's design.mlir),
    by their names in the source: a module's specialization `<name>_<k>` is
    `<name>` where that is a module too."""
    names = set(re.findall(r'^  hw\.module(?:\.extern)? (?:private )?@([\w$.]+)\(', open(design).read(), re.M))
    return {m.group(1) if (m := re.fullmatch(r'(.+)_\d+', n)) and m.group(1) in names else n for n in names}


def stateful_modules(design):
    """The RTL modules of a design (design.mlir) that hold state: a register
    or a memory in the module or in a module it instantiates, or a module
    with no body here; by their names in the source, as rtl_modules."""
    text = open(design).read()
    heads = list(re.finditer(r'^  hw\.module(\.extern)? (?:private )?@([\w$.]+)\(', text, re.M))
    own, uses = set(), {}
    for k, h in enumerate(heads):
        body = text[h.end():heads[k + 1].start() if k + 1 < len(heads) else len(text)]
        if h.group(1) or re.search(r'\bseq\.(?!from_clock|to_clock|clock_)\w', body):
            own.add(h.group(2))
        uses[h.group(2)] = set(re.findall(r'\bhw\.instance\s+"[^"]*"(?:\s+sym\s+@[\w$.]+)?\s+@([\w$.]+)', body))
    grew = True
    while grew:
        grew = False
        for m, us in uses.items():
            if m not in own and us & own:
                own.add(m)
                grew = True
    names = set(uses)
    return {m.group(1) if (m := re.fullmatch(r'(.+)_\d+', n)) and m.group(1) in names else n for n in own}


def unit_flips(a, flipped):
    """Of the modules elaborated at some points only (flips()'s `flipped`),
    those that make a parameter a flip. With --runtime-widths, the ones that
    hold state: a module of logic alone (a reduction over N terms built of
    other modules at each N; a helper some sizes alone instantiate) is, in
    the model it is flattened into, the same as that logic written in
    place -- the model's logic of another shape there, a size's or a
    count's, generalized with it or refused there by name. A unit present
    at some values only (its registers, its memories) is another circuit."""
    if not flipped or not getattr(a, 'runtime_widths', False):
        return flipped
    held = set()
    for pt in {pt for pts in flipped.values() for pt in pts}:
        held |= stateful_modules(os.path.join(a.out, 'scout', point_name(pt)[0], 'design.mlir'))
    return {m: pts for m, pts in flipped.items() if m in held}


def flips(out, points):
    """Whether the parameters flip a generate condition: a module of the RTL
    is elaborated at some of the combinations `points` only (a unit present
    or absent, another unit in its place); with the module, at which."""
    at = {pt: rtl_modules(os.path.join(out, 'scout', point_name(pt)[0], 'design.mlir')) for pt in points}
    every = set.union(*at.values())
    return {m: [pt for pt in points if m in at[pt]] for m in sorted(every)
            if not all(m in at[pt] for pt in points)}


def flip_reason(flipped):
    """The modules of `flips`, for a message."""
    def where(pts):
        return ','.join(str(pt[0][1]) if len(pt) == 1 else '(' + ' '.join(f'{p}={v}' for p, v in pt) + ')'
                        for pt in pts)
    shown = [f'{m} at {where(pts)}' for m, pts in flipped.items()]
    return ('modules elaborated at some values only: ' + '; '.join(shown[:6])
            + (f' ({len(shown) - 6} more)' if len(shown) > 6 else ''))


def enable(a, rest, names, points, why, build=()):
    """The parameters `names` as an enable: the design at every combination
    of their values `points` in one simulator, the modules that differ built
    for every combination, the combination a run-time input (foldsim
    --runtime-enables); checked at every combination by the driver. One
    parameter: its input param_<NAME> carries its value. Several (a generate
    condition that one decides and another changes: a unit present at one
    value, its form following another parameter): one enable of their
    combinations, param_<A>__<B>... carrying the combination's number in
    `combinations` (foldscout.json), the parameters' values in the order
    given, the last one changing fastest."""
    single = len(names) == 1
    param = names[0] if single else '__'.join(names)
    # (A point may also hold other parameters, fixed: a count's at its most.)
    key = {pt: (dict(pt)[param] if single else k) for k, pt in enumerate(points)}
    top = max(points, key=lambda pt: key[pt] if single else tuple(v for _, v in pt))
    hi = key[top]
    scout = os.path.join(a.out, 'scout')
    flat = lambda pt: os.path.abspath(os.path.join(scout, point_name(pt)[0], 'flat.mlir'))
    shown = ','.join(str(key[pt]) for pt in points)
    log(f'{param} = {shown}: an enable ({why}): every value\'s design built, the value selected at run time '
        f'(param_{param})')
    spec = f'{param}={hi}:' + ','.join(f'{key[pt]}={flat(pt)}' for pt in points if pt != top)
    report = dict(param=param, lo=min(key.values()), hi=hi, checked=[key[pt] for pt in points], kind='enable',
                  why=why, port=f'param_{param}', exact=False)
    if not single:
        report['params'] = list(names)
        report['combinations'] = {str(key[pt]): dict(pt) for pt in points}
    if build:
        report['with'] = list(build)
    defines = [x for p, v in top for x in ('--define', f'{p}={v}')]

    def finish(code):
        with open(os.path.join(a.out, 'foldscout.json'), 'w') as f:
            json.dump(report, f, indent=1)
            f.write('\n')
        if code:
            sys.exit(f'foldscout: {param} does not act as an enable: no simulator built')

    # The check: the driver unites the values and checks each (the united
    # design with a value selected is that value's design), then stops before
    # the fold; the build does the same before it folds.
    d = os.path.join(scout, 'enable')
    cmd = [a.foldsim, *rest, '--static', '--models-only', *defines, '--alternative-of',
           param, '--runtime-enables', spec, '--out', d]
    log('+', ' '.join(cmd))
    r = subprocess.run(cmd, text=True, capture_output=True)
    for line in r.stderr.splitlines():
        if line.startswith('foldsim: --runtime-enables') or ('foldsim-union-alternatives: ' in line
                                                             and not line.startswith('+')):
            log(re.sub(r'^.*?(foldsim-union-alternatives: |foldsim: --runtime-enables: )', '', line))
    united = os.path.join(d, 'enables.json')
    if os.path.exists(united):
        u = json.load(open(united))
        report.update(bits=u['bits'], selector=u['selector'], modules=u['modules'])
        # (What the shell's configuration register takes at each value: the key itself.)
        report['ports'] = [dict(name=f'param_{param}', bits=u['bits'],
                                value={str(key[pt]): key[pt] for pt in points})]
        for m in u['modules']:
            if m.get('split'):
                log(f'{m["module"]}: built apart at {param}={m["why"].split("=")[-1]} as {m["split"]} ({m["why"]})')
            elif m.get('united'):
                log(f'{m["module"]}: every value\'s body ({",".join(map(str, m["values"]))}), '
                    f'{len(m["instances"])} instances'
                    + (f', ports widened (narrower at some values): {", ".join(m["widened"])}'
                       if m.get('widened') else ''))
            elif len(m['values']) < len(points):
                log(f'{m["module"]}: at {",".join(f"{param}={v}" for v in m["values"])} only')
    if r.returncode:
        sys.stderr.write(r.stderr[-2000:])
        finish(1)
    report['exact'] = True
    finish(0)
    if a.check_only:
        return
    cmd = [a.foldsim, *rest, '--static', *defines, '--alternative-of', param,
           '--runtime-enables', spec, *build, '--out', a.out]
    log('+', ' '.join(cmd))
    sys.exit(subprocess.run(cmd).returncode)


COLLAPSE = ('builtin.module(foldsim-collapse-pipelines{{report={report}}},hw.module(hw-aggregate-to-comb),'
            'hw-convert-bitcasts,canonicalize,foldsim-sort,cse,foldsim-canonical-order)')


Collapsed = collections.namedtuple('Collapsed', 'text pipes gates chains')


def collapsed_at(foldsim_opt, out, param, value, where=None, models='models.mlir'):
    """The models at `param` = `value` (or at the point whose directory is
    `where`, said as `value`) with their pipelines' latency and
    their chains' depth taken out: the text, the pipelines {(model, k):
    (layers, stored, how)}, the valid chain of each gated one {(model, k):
    group} and the chains {(model, i): (group, depth, farthest read, the
    register of its last element)}."""
    d = os.path.join(out, 'scout', where or f'{param}_{value}')
    stem = os.path.splitext(models)[0].replace('models', 'collapsed')
    report = os.path.join(d, 'pipelines.txt' if models == 'models.mlir' else f'pipelines_{stem}.txt')
    r = subprocess.run([foldsim_opt, os.path.join(d, models),
                        '--pass-pipeline=' + COLLAPSE.format(report=report),
                        '-o', os.path.join(d, f'{stem}.mlir')], text=True, capture_output=True)
    if r.returncode:
        sys.stderr.write(r.stderr[-4000:])
        sys.exit(f'foldscout: foldsim-collapse-pipelines failed at {value if where else f"{param}={value}"}')
    pipes, gates, chains = {}, {}, {}
    for line in open(report):
        f = line.split()
        if f[0] == 'gate':
            gates[(f[1], int(f[2]))] = int(f[3])
        elif f[0] == 'chain':
            chains[(f[1], int(f[2]))] = (int(f[3]), int(f[4]), f[5], f[6])
        else:
            model, k, layers, stored, how = f
            pipes[(model, int(k))] = (int(layers), stored == 'stored', how)
    return Collapsed(open(os.path.join(d, f'{stem}.mlir')).read(), pipes, gates, chains)


# The fewest stages the static fold folds (Pipelines.h, minDepth): a
# pipeline's stages are its layers, less its last when that is kept.
FOLD_STAGES = 3


def fold_number(pipes, model, k):
    """The static fold's number of `model`'s pipeline k (as
    foldsim-collapse-pipelines numbers them, {(model, k): (layers, stored,
    how)}), or None if the fold leaves it registers."""
    stages = lambda layers, stored: layers if stored else layers - 1
    if stages(*pipes[(model, k)][:2]) < FOLD_STAGES:
        return None
    return sum(1 for (m, j), (layers, stored, _) in pipes.items()
               if m == model and j < k and stages(layers, stored) >= FOLD_STAGES)


def observers_of(text, modules=None):
    """FOLDSIM_PROFILE: the observers (registers and wires named
    foldsim_obs_<kind>__<label>, their last component) of the models in
    `text`, of `modules` only if given, by name."""
    out, module = [], None
    for line in text.splitlines():
        m = re.match(r'\s*hw\.module(?:\.\w+)? @(\S+?)\(', line)
        if m:
            module = m.group(1)
            continue
        if modules is not None and module not in modules:
            continue
        for n in re.findall(r'(?:%|name = ")([\w$./\[\]]*foldsim_obs_[a-z0-9]+__\w+)', line):
            if n not in out and not re.search(r'foldsim_obs_tick__', n):
                out.append(n)
    return out


def latency(a, rest, param, lo, hi, values, texts, counts):
    """`param` as a latency: the designs differ only in stages of delay."""
    foldsim_opt = os.path.join(os.path.dirname(a.foldsim), 'foldsim-opt')
    got = {v: collapsed_at(foldsim_opt, a.out, param, v) for v in values}
    top, pipes, chains = parse_modules(got[hi].text), got[hi].pipes, got[hi].chains
    # No pipeline's stages and no chain's depth follow it, and the models
    # differ: a size (the third kind tried).
    if all(got[v].pipes == pipes and got[v].chains == chains and got[v].gates == got[hi].gates
           for v in values) and any(texts[v] != texts[hi] for v in values):
        return size(a, rest, param, values, texts, counts)
    failed = {}
    for v in values:
        if v == hi:
            continue
        diffs = differences(top, parse_modules(got[v].text))
        if set(got[v].pipes) != set(pipes):
            diffs.append(f'pipelines {sorted(set(got[v].pipes) ^ set(pipes))} at one value only')
        for key in sorted(set(got[v].pipes) & set(pipes)):
            if got[v].pipes[key][2] != pipes[key][2]:
                diffs.append(f'{key[0]} pipeline {key[1]}: {got[v].pipes[key][2]} here, '
                             f'{pipes[key][2]} at {param}={hi}')
        # A chain is known by its place among the chains and the register
        # of its last element.
        if set(got[v].chains) != set(chains):
            diffs.append(f'{len(got[v].chains)} chains, {len(chains)} at {param}={hi}')
        for key in sorted(set(got[v].chains) & set(chains)):
            if got[v].chains[key][3] != chains[key][3] or got[v].chains[key][2] != chains[key][2]:
                diffs.append(f'{key[0]} chain {key[1]} ends at {got[v].chains[key][3]}, read '
                             f'{got[v].chains[key][2]} from its end; at {param}={hi} at '
                             f'{chains[key][3]}, read {chains[key][2]} from it')
        if diffs:
            failed[v] = diffs
            log(f'{param}={v}: the design is not the largest one less stages of delay:')
            for d in diffs[:12]:
                log('   ', d)
        else:
            log(f'{param}={v}: the models are the largest value\'s but for stages of delay')
    moving, problems = [], []
    # The chain groups (as the largest value's analysis groups them) and
    # their depth at each value: every chain of a group the same.
    groups = collections.OrderedDict()
    for (model, i), (group, depth, read, reg) in sorted(chains.items()):
        groups.setdefault((model, group), []).append(i)
    depth = {}
    for (model, group), members in groups.items():
        series = {tuple(got[v].chains[(model, i)][1] for v in values if (model, i) in got[v].chains)
                  for i in members}
        if len(series) != 1:
            problems.append(f'{model} chain {group}: its chains do not all follow {param} alike')
            continue
        depth[(model, group)] = dict(zip([v for v in values if (model, members[0]) in got[v].chains],
                                         series.pop()))
    gated = {}
    for (model, k), (layers, stored, how) in sorted(pipes.items()):
        at = {v: got[v].pipes[(model, k)][0] for v in values if (model, k) in got[v].pipes}
        gate = got[hi].gates.get((model, k))
        if how == 'gated' and gate is not None and (model, gate) in depth:
            # Its valid chain follows it: as many elements fewer as it has
            # stages fewer, whatever the parameter.
            d = depth[(model, gate)]
            if any(d[v] - at[v] != d[hi] - at[hi] for v in at if v in d) or \
                    any(got[v].gates.get((model, k)) != gate for v in at):
                problems.append(f'{model} pipeline {k}: its valid chain {gate} does not follow its stages '
                                f'(chain {d}, stages {at})')
            gated[(model, gate)] = k
        if len(set(at.values())) <= 1:
            continue
        if how not in ('collapsed', 'gated'):
            problems.append(f'{model} pipeline {k} follows {param} and is not a plain one ({how})')
        if counts[hi].get(model, 0) < 2:
            problems.append(f'{model} pipeline {k} follows {param}, and {model} has one instance: '
                            'its pipeline stays registers (only a model of several instances is folded)')
        if lo not in at:
            # (A pipeline the least value has not: no latency to bound.)
            problems.append(f'{model} pipeline {k}: no pipeline at {param}={lo}: {at}')
            continue
        if max(at.values()) != at[hi] or min(at.values()) != at[lo]:
            problems.append(f'{model} pipeline {k}: its stages do not grow with {param}: {at}')
        # The static fold numbers only the pipelines it folds, those of three
        # stages on, where foldsim-collapse-pipelines numbers every one: the
        # build takes the fold's number.
        fold = fold_number(pipes, model, k)
        if fold is None:
            problems.append(f'{model} pipeline {k} follows {param} and has fewer than {FOLD_STAGES} stages '
                            f'at {param}={hi}: the static fold leaves it registers')
            fold = k
        moving.append(dict(model=model, pipeline=k, fold=fold, most=at[hi], least=at[lo],
                           latency={str(v): at[v] for v in sorted(at)},
                           port=f'latency_{model}_fold{fold}'))
        log(f'{model} pipeline {k}: {at[lo]}..{at[hi]} stages '
            f'({", ".join(f"{v}: {at[v]}" for v in sorted(at))})'
            + (f', its valid chain {gate} with it' if how == 'gated' else ''))
    moving_chains = []
    for (model, group), d in depth.items():
        if len(set(d.values())) <= 1:
            continue
        if (model, group) in gated:
            if not any(m['model'] == model and m['pipeline'] == gated[(model, group)] for m in moving):
                problems.append(f'{model} chain {group} follows {param} and gates pipeline '
                                f'{gated[(model, group)]}, whose stages do not')
            continue
        if hi not in d or lo not in d:
            # (A chain that some values do not have: no depth to bound.)
            problems.append(f'{model} chain {group}: no chain at {param}={lo if lo not in d else hi}: {d}')
            continue
        if max(d.values()) != d[hi] or min(d.values()) != d[lo]:
            problems.append(f'{model} chain {group}: its depth does not grow with {param}: {d}')
        moving_chains.append(dict(model=model, chain=group, most=d[hi], least=d[lo],
                                  depth={str(v): d[v] for v in sorted(d)},
                                  port=f'latency_{model}_chain{group}'))
        log(f'{model} chain {group}: {d[lo]}..{d[hi]} deep '
            f'({", ".join(f"{v}: {d[v]}" for v in sorted(d))})')
    for m in moving:
        if (m['model'], m['pipeline']) in got[hi].gates:
            m['valid_chain'] = got[hi].gates[(m['model'], m['pipeline'])]
    for q in problems:
        log(q)
    if not moving and not moving_chains and not failed:
        problems.append(f'{param} changes neither an instance count nor a pipeline\'s stages '
                        'nor a chain\'s depth')
        log(problems[-1])
    # FOLDSIM_PROFILE (C11): a design with observers (--profile) that does
    # not act as a latency but acts as one without them: an observer reads a
    # pipeline's stage or a chain's element whose place does not follow the
    # parameter (or that the fold keeps no state of). Refused by name.
    if (failed or problems) and observers_of(got[hi].text):
        plain = {v: os.path.join(a.out, 'scout', f'{param}_{v}', 'models_plain.mlir') for v in values}
        if all(os.path.exists(f) for f in plain.values()):
            bare = {v: collapsed_at(foldsim_opt, a.out, param, v, models='models_plain.mlir') for v in values}
            same = all(not differences(parse_modules(bare[hi].text), parse_modules(bare[v].text))
                       for v in values if v != hi)
            if same and any(bare[v].pipes != bare[hi].pipes or bare[v].chains != bare[hi].chains
                            for v in values):
                mods = sorted({d.split(':')[0].split()[1] for ds in failed.values() for d in ds
                               if d.startswith('module ')} or {m for (m, _) in pipes} | {m for (m, _) in chains})
                obs = observers_of(got[hi].text, mods)
                problems.append(f'profile: {param}: without its observers the design acts as a latency, with '
                                f'them it does not: an observer of {", ".join(mods)} ('
                                f'{", ".join(obs[:8])}{", ..." if len(obs) > 8 else ""}) reads a stage of a '
                                f'pipeline or an element of a chain whose place does not follow {param}, which '
                                'profiling cannot follow (an observer may read a pipeline\'s last stage and a '
                                'chain\'s elements counted from its end, as the target does)')
                log(problems[-1])
    report = dict(param=param, lo=lo, hi=hi, checked=values, kind='latency', pipelines=moving,
                  chains=moving_chains,
                  exact=not failed and not problems,
                  differences={str(v): d for v, d in failed.items()}, problems=problems)
    with open(os.path.join(a.out, 'foldscout.json'), 'w') as f:
        json.dump(report, f, indent=1)
        f.write('\n')
    if failed or problems:
        sys.exit(f'foldscout: {param} does not act as a latency: no simulator built')
    if a.check_only:
        return
    cmd = [a.foldsim, *rest, '--static', '--define', f'{param}={hi}', '--out', a.out]
    if moving:
        cmd += ['--runtime-latencies', ','.join(f'{m["model"]}:{m["fold"]}:{m["least"]}' for m in moving)]
    if moving_chains:
        cmd += ['--runtime-chains', ','.join(f'{m["model"]}:{m["chain"]}:{m["least"]}'
                                             for m in moving_chains)]
    log('+', ' '.join(cmd))
    sys.exit(subprocess.run(cmd).returncode)

NORMAL = 'canonicalize,foldsim-sort,cse'
# (State no output observes: a register that reads only itself and its cone.)
DEAD = 'hw.module(foldsim-remove-dead-state),canonicalize'


def opt(foldsim_opt, src, pipeline, dst, warnings=None):
    """foldsim-opt on `src`; its error lines if it fails (and its warnings
    into `warnings`, a set)."""
    args = [src, '--mlir-print-op-on-diagnostic=false', f'--pass-pipeline=builtin.module({pipeline})', '-o', dst]
    # (A pipeline longer than one argument may be -- a model's absent ports,
    # thousands of a large design's lanes -- goes in a response file.)
    rsp = None
    if len(args[2]) > 100000:
        fd, rsp = tempfile.mkstemp(suffix='.args', dir=os.path.dirname(os.path.abspath(src)))
        with os.fdopen(fd, 'w') as f:
            f.write('\n'.join('"' + x.replace('\\', '\\\\').replace('"', '\\"') + '"' for x in args) + '\n')
        args = ['@' + rsp]
    # dev aids
    # (FOLDSCOUT_DEBUG: each call's arguments kept beside its output, a
    # response file -- `foldsim-opt @<output>.args` runs it again.)
    if os.environ.get('FOLDSCOUT_DEBUG') and dst != os.devnull and not rsp:
        with open(dst + '.args', 'w') as f:
            f.write('\n'.join('"' + x.replace('\\', '\\\\').replace('"', '\\"') + '"' for x in args) + '\n')
    r = foldscout_jobs.run([foldsim_opt, *args])
    if rsp:
        os.remove(rsp)
    if warnings is not None:
        warnings.update(re.sub(r'^.*?: warning: (foldsim-[\w-]+: )?', '', l)
                        for l in r.stderr.splitlines() if ': warning: ' in l)
    if not r.returncode:
        return []
    lines = [re.sub(r'^.*?: (error|note): ', '', l) for l in r.stderr.splitlines()
             if re.search(r': (error|note): ', l) and 'see current operation' not in l]
    return lines or [r.stderr.strip()[-400:] or 'foldsim-opt failed']


def formed(foldsim_opt, ref, form, models, work, pack='', conditions=None):
    """Why the models `models` of `form` -- a value's own models `ref`
    brought to the form its check compares the generalized models in (packed
    and split as they are, narrowed: this tool's own rewrites, which made the
    generalized models too) -- are not `ref`'s, if so: shown by what they
    compute, on nothing those rewrites claim (foldscout_function.same_form).
    The check's reference is then the design as elaborated, not a rewrite of
    it."""
    import foldscout_function
    times = {}
    err = foldscout_function.same_form(foldsim_opt, ref, form, models, work, pack.rstrip(','),
                                       conditions=conditions, times=times)
    debug(f'{os.path.basename(os.path.dirname(form))}: the form checked against the elaboration: '
          f'{times.get("form", 0):.2f} s' + (' (' + ', '.join(times['form by function']) + ')'
                                             if times.get('form by function') else ''))
    with FORM_LOCK:
        FORM_TIME[0] += times.get('form', 0)
    return (['the value\'s own models in the form they are compared in (packed, narrowed) are not the '
             'models elaborated there:'] + err) if err else []


FORM_TIME, FORM_LOCK = [0.0], threading.Lock()


def long_arguments(cmd, where):
    """`cmd` with each argument longer than one may be (a large design's port
    lists for the build) in a file of `where`, named `@<file>`: foldsim reads
    its arguments from it."""
    out = []
    for k, x in enumerate(cmd):
        # dev aids
        # (FOLDSCOUT_LONG_ARGUMENT: the length, for a test on a small design.)
        if len(x) > int(os.environ.get('FOLDSCOUT_LONG_ARGUMENT', 100000)):
            path = os.path.join(where, f'build_argument_{k}.txt')
            with open(path, 'w') as f:
                f.write(x + '\n')
            x = '@' + path
        out.append(x)
    return out


def suggest(points, v, role, bits):
    """The number a run-time constant may take at value `v`, from its numbers
    at other values (`points`): a guess, which is only ever used if the check
    then passes at `v`. A mask or a shift follows $clog2 of the parameter (the
    number of a value with the same $clog2, else a mask of bits, or a shift,
    that is linear in it); a constant is linear in the parameter."""
    clog2 = lambda n: (n - 1).bit_length()

    def linear(xs, ys, x):
        if len(xs) < 2 or (ys[1] - ys[0]) % (xs[1] - xs[0]):
            return None
        k = (ys[1] - ys[0]) // (xs[1] - xs[0])
        if any(y != ys[0] + k * (u - xs[0]) for u, y in zip(xs, ys)):
            return None
        return ys[0] + k * (x - xs[0])

    def by_class(off=0):
        clog2 = lambda n: (n + off - 1).bit_length()
        cls = {}
        for u, n in points.items():
            cls.setdefault(clog2(u), set()).add(n)
        if any(len(ns) != 1 for ns in cls.values()):
            return None
        ks = sorted(cls)
        ns = [min(cls[k]) for k in ks]
        if clog2(v) in cls:
            return min(cls[clog2(v)])
        if all(n & (n + 1) == 0 for n in ns):
            e = linear(ks, [n.bit_length() for n in ns], clog2(v))
            return None if e is None or e < 0 else (1 << e) - 1
        return linear(ks, ns, clog2(v))

    def scaled():
        """The parameter in a field whose place follows $clog2 of it: the
        value shifted by an amount linear in the $clog2."""
        shifts = {}
        for u, n in points.items():
            if not u or n % u or (n // u) & (n // u - 1) or not n:
                return None
            if shifts.setdefault(clog2(u), (n // u).bit_length() - 1) != (n // u).bit_length() - 1:
                return None
        ks = sorted(shifts)
        e = shifts.get(clog2(v), linear(ks, [shifts[k] for k in ks], clog2(v)))
        return None if e is None or e < 0 else v << e

    us = sorted(points)
    by_value = lambda: linear(us, [points[u] for u in us], v)

    def bits_by_value():
        """A mask of as many bits as a number linear in the parameter (a
        vector of a bit for each instance)."""
        if not all(points[u] & (points[u] + 1) == 0 for u in us):
            return None
        e = linear(us, [points[u].bit_length() for u in us], v)
        return None if e is None or e < 0 else (1 << e) - 1
    # (Also of $clog2 of one more than the parameter: the bits of a count
    # of up to that many.)
    by_class1 = lambda: by_class(1)
    for way in ((by_value, by_class, scaled) if role == 'constant'
                else (by_class, by_class1, bits_by_value, by_value)):
        n = way()
        if n is not None and 0 <= n < (1 << bits):
            return n
    return None


OPERAND = re.compile(r'(\w+): (%[\w.$-]+): i(\d+)')
CONSTANT = re.compile(r'\s*(%[\w.$-]+) = hw\.constant (-?\d+|true|false)(?: : i(\d+))?$')


def tied_inputs(mods):
    """{(model, input): (constant, bits)}: the inputs that the netlists tie
    to one constant in every instance of the model."""
    seen = {}
    for head, body in mods.values():
        if 'foldsim.netlist' not in head:
            continue
        constants = {}
        for line in body:
            m = CONSTANT.match(line)
            if m:
                bits = int(m.group(3) or 1)
                number = {'true': 1, 'false': 0}.get(m.group(2))
                constants[m.group(1)] = ((int(m.group(2)) if number is None else number) % (1 << bits), bits)
        for line in body:
            m = INSTANCE.search(line)
            if not m:
                continue
            inner = line[m.end():line.index(') -> (')] if ') -> (' in line else line[m.end():]
            for name, value, bits in OPERAND.findall(inner):
                seen.setdefault((m.group(2), name), []).append(constants.get(value))
    return {k: v[0] for k, v in seen.items() if v[0] is not None and all(x == v[0] for x in v)}


def instance_ties(mods):
    """{(model, input): {(netlist, instance): constant or None}}: what the
    netlists tie each input of each instance to (None: no constant)."""
    seen = {}
    for holder, (head, body) in mods.items():
        if 'foldsim.netlist' not in head:
            continue
        constants = {}
        for line in body:
            m = CONSTANT.match(line)
            if m:
                bits = int(m.group(3) or 1)
                number = {'true': 1, 'false': 0}.get(m.group(2))
                constants[m.group(1)] = (int(m.group(2)) if number is None else number) % (1 << bits)
        for line in body:
            m = INSTANCE.search(line)
            if not m:
                continue
            inner = line[m.end():line.index(') -> (')] if ') -> (' in line else line[m.end():]
            for name, value, bits in OPERAND.findall(inner):
                seen.setdefault((m.group(2), name), {})[(holder, m.group(1))] = constants.get(value)
    return seen


def untied(mods, moving):
    """`mods` with, in the netlists, the constants tied to the inputs
    `moving` left out (and every constant's definition: a use names it)."""
    out = collections.OrderedDict()
    for name, (head, body) in mods.items():
        if 'foldsim.netlist' in head:
            lines = []
            for line in body:
                if CONSTANT.match(line):
                    continue
                m = INSTANCE.search(line)
                if m:
                    for model, port in moving:
                        if model == m.group(2):
                            line = re.sub(rf'(?<=[(, ]){port}: %[\w.$-]+: i', f'{port}: <tied>: i', line)
                lines.append(line)
            body = lines
        out[name] = (head, body)
    return out


# (Run-time widths: words whose fields move with the parameter kept spread,
# foldsim-generalize-sizes `layout`; FOLDSCOUT_LAYOUT=0: low-packed, as before.)
LAYOUT = ' layout=true' if os.environ.get('FOLDSCOUT_LAYOUT', '1') != '0' else ''

def bound(a, rest, param, values, hi, path, tied, moving, models, report, refused, finish, foldsim_opt):
    """`param` as a bound the design takes on inputs (`moving`: model inputs
    tied to a constant that follows it): the models of the largest value
    with those inputs run-time. Checked at every value: with the value's
    constants tied, the largest value's models and that value's, each
    brought to the bits and the state its values need, are the same."""
    log(f'{param} = {",".join(map(str, values))}: a bound on '
        + ', '.join(f'{m}:{i}' for m, i in moving))
    for m, i in moving:
        log(f'{m}: input {i} ({tied[hi][(m, i)][1]} bits): '
            + ', '.join(f'{v}: {tied[v][(m, i)][0]}' for v in values))
    checked = sorted(set(models) | {m for m, _ in moving})
    # (Rounds: what a round shows never set, the next shows never read.)
    narrow = ','.join(['canonicalize'] + [f'foldsim-narrow-widths{{model={m}}}' for m in checked])
    rounds = f'{narrow},{narrow},{narrow},{NORMAL}'

    def ties(v):
        return ','.join('foldsim-bind-sizes{model=%s inputs=%s}' % (
            m, ','.join(f'{i}={tied[v][(mm, i)][0]}' for mm, i in moving if mm == m))
            for m in sorted({m for m, _ in moving}))
    held, conditions = [], {}
    for v in values:
        d = os.path.dirname(path(v))
        ref, at = os.path.join(d, 'narrowed.mlir'), os.path.join(d, 'bound.mlir')
        same = ','.join(f'foldsim-same-model{{model={m} with={ref}}}' for m in checked)
        conditions[v] = set()
        # (The value's own models narrowed, shown the models elaborated with
        # the inputs tied: formed.)
        tied_ = os.path.join(d, 'tied.mlir')
        err = (opt(foldsim_opt, path(v), f'{ties(v)},{NORMAL}', tied_)
               or opt(foldsim_opt, path(v), f'{ties(v)},{rounds}', ref)
               or formed(foldsim_opt, tied_, ref, checked, os.path.join(d, 'form'), conditions=conditions[v])
               or opt(foldsim_opt, path(hi), f'{ties(v)},{rounds},{same}', at, conditions[v]))
        if err:
            refused[v] = err
            log(f'{param}={v}: refused: the design at {param}={hi} with the inputs of {v} is not '
                f'the design at {param}={v}:')
            for line in err[:8]:
                log('   ', line)
        else:
            held.append(v)
            log(f'{param}={v}: {", ".join(checked)} of {param}={hi} with the inputs of {v}: '
                f'the design\'s at {param}={v}')
            for c in sorted(conditions[v]):
                log(f'    on a condition not checked: {c} (undefined in the design)')
    bits = max(1, hi.bit_length())
    report.update(held=held, exact=not refused,
                  conditions={str(v): sorted(conditions[v]) for v in held if conditions.get(v)},
                  bound=[dict(model=m, input=i, bits=tied[hi][(m, i)][1],
                              values={str(v): tied[v][(m, i)][0] for v in held}) for m, i in moving],
                  ports=[dict(name=f'param_{param}', bits=bits, value={str(v): v for v in held})])
    if hi not in held or len(held) < 2:
        finish(f'{param} does not act as a bound on {", ".join(f"{m}:{i}" for m, i in moving)}')
    if refused and not a.restrict:
        finish(f'{param} does not act as a bound at '
               + ', '.join(f'{param}={v}' for v in sorted(refused))
               + f' (it does at {",".join(map(str, held))}: --param {param}={",".join(map(str, held))}, '
                 'or --restrict)')
    finish(None)
    if a.check_only:
        return
    spec = ','.join(f'{m}:{i}=param_{param}@' + '/'.join(f'{v}={tied[v][(m, i)][0]}' for v in held)
                    for m, i in moving)
    cmd = [a.foldsim, *rest, '--static', '--define', f'{param}={hi}', '--out', a.out,
           '--runtime-inputs', spec]
    log('+', ' '.join(cmd))
    sys.exit(subprocess.run(cmd).returncode)


def size(a, rest, param, values, texts, counts):
    """`param` as a size: the models that differ are one model each, their
    constants run-time inputs; checked at every value."""
    foldsim_opt = os.path.join(os.path.dirname(a.foldsim), 'foldsim-opt')
    hi = max(values)
    scout = os.path.join(a.out, 'scout')
    path = lambda v: os.path.join(scout, f'{param}_{v}', 'models.mlir')
    mods = {v: parse_modules(texts[v]) for v in values}
    problems, refused = [], {}
    # A bound the design takes on an input: an input of a model that every
    # instance ties to one constant, another at another value.
    tied = {v: tied_inputs(mods[v]) for v in values}
    # (--runtime-widths: one constant in other bits at another value -- a
    # field of a record tied to zero, as wide as the value has it -- is no
    # bound: a port whose bits follow the parameter, as any link's.)
    number = (lambda t: t[0]) if getattr(a, 'runtime_widths', False) else (lambda t: t)
    moving = sorted(k for k in tied[hi]
                    if all(k in tied[v] for v in values) and len({number(tied[v][k]) for v in values}) > 1)
    raw = mods
    mods = {v: untied(mods[v], moving) for v in values}
    # What differs besides: models, whose bodies may follow a size; nothing
    # else may.
    # (--runtime-widths: a netlist that differs in the bits of its links
    # alone -- instances wired as at the largest value, ports whose bits
    # follow the parameter -- is the same wiring: a link's bits are its
    # ports', the models', each held against its value's design with its
    # ports brought to that design's (foldsim-fit-ports), as a count's are.)
    widths = getattr(a, 'runtime_widths', False)
    held_nets = holders(mods[hi])
    roots = [h for h in held_nets if not any(h in by for by in held_nets.values())]
    # (From the netlists with their constants: a constant is its number
    # there, whatever its bits and its name.)
    wired = {v: wiring(raw[v], roots, moving, True) for v in values} if widths else {}
    models, linked = [], set()
    for v in values:
        for d in differences(mods[hi], mods[v], limit=2):
            name = d.split(':')[0].split()[1]
            missing = name not in mods[hi] or name not in mods[v]
            if widths and not missing and 'foldsim.netlist' in mods[hi][name][0] \
                    and not differences({name: wired[hi][name]}, {name: wired[v][name]}):
                linked.add(name)
            elif missing or 'foldsim.netlist' in mods[hi][name][0] or name not in counts[hi]:
                problems.append(f'{param}={v}: {d} (not a model whose logic is the same)')
            elif name not in models:
                models.append(name)
    models.sort()
    report = dict(param=param, lo=min(values), hi=hi, checked=values, kind='size',
                  port=f'param_{param}', models=[], exact=False, problems=problems)

    def finish(why):
        report['refused'] = {str(v): d for v, d in refused.items()}
        with open(os.path.join(a.out, 'foldscout.json'), 'w') as f:
            json.dump(report, f, indent=1)
            f.write('\n')
        if why:
            sys.exit(f'foldscout: {why}: no simulator built')

    for q in problems[:12]:
        log(q)
    if problems:
        finish(f'{param} does not act as a size (more than models\' logic follows it)')
    if moving:
        return bound(a, rest, param, values, hi, path, tied, moving, models, report, refused,
                     finish, foldsim_opt)
    log(f'{param} = {",".join(map(str, values))}: a size of {", ".join(models)}')
    # One model of each at the values where it is the same logic, then each
    # value checked on its own: the generalized models with its constants
    # bound are the models the design elaborates at it. A value refused by
    # either is left out, by name, and the others generalized and checked
    # again: what is built was checked as it is.
    held = list(values)
    sized = os.path.join(scout, 'sized.mlir')
    narrow = ','.join(f'foldsim-narrow-widths{{model={m}}}' for m in models)
    bind = lambda v: ','.join(f'foldsim-bind-sizes{{model={m} value={v}}}' for m in models)
    # (Ports whose bits follow the parameter: the models' ports are the most
    # bits of any value held -- the largest design's, or more where another
    # value has more, foldsim-widen-ports -- and each value's check brings
    # them to the design's there.)
    ported = widths and any(
        {(d, n): type_bits(t) for d, n, t in port_list(mods[v][m][0])}
        != {(d, n): type_bits(t) for d, n, t in port_list(mods[hi][m][0])} for m in models for v in values)
    widest = lambda: wider_ports(mods[hi], {v: mods[v] for v in held if v != hi}) if widths else []
    if linked:
        log(f'{param}: the links in {", ".join(sorted(linked))} have bits that follow it: wired the same at '
            'every value, their bits the models\' ports\'')
    # (--runtime-widths: the value's own models with their arrays packed, as
    # the generalization packs them.)
    pack = ''.join(f'foldsim-pack-arrays{{model={m} like={sized}}},' for m in models) + 'canonicalize,' if widths else ''

    def make(extra):
        """The models generalized over `held` (`extra`: {value: {model:
        {input: number}}} besides) into `sized`; the first refusal."""
        variants = ','.join(f'{v}={path(v)}' for v in held if v != hi)
        src = path(hi)
        wider = widest()
        if wider:
            log('ports of more bits at another value than at the largest, given the most (foldsim-widen-ports): '
                + ', '.join(f'{m}.{n} ({b})' for m, n, b in wider[:6])
                + (f' ... ({len(wider) - 6} more)' if len(wider) > 6 else ''))
            err = opt(foldsim_opt, src, 'foldsim-widen-ports{ports='
                      + ','.join(f'{m}:{n}={b}' for m, n, b in wider) + '},' + NORMAL, sized + '.wide')
            if err:
                return wider[0][0], err
            src = sized + '.wide'
        for m in models:
            more = ','.join(f'{v}:{i}={n}' for v in sorted(extra) for i, n in extra[v][m].items())
            err = opt(foldsim_opt, src, f'foldsim-generalize-sizes{{model={m} param={param} value={hi} '
                      f'variants={variants}' + (f' extra={more}' if more else '')
                      + (' select=true' + LAYOUT if widths else '')
                      # (The one-hot reads made indexed selects after the
                      # check, foldscout_function.indexed_reads: the models
                      # checked by text are the one-hot ones.)
                      + ' indexed-reads=false'
                      + f' report={os.path.join(scout, f"sizes_{m}.json")}}},{NORMAL}', sized + '.next')
            if err:
                return m, err
            # (Not written onto its own input: a large file is read mapped.)
            os.replace(sized + '.next', sized)
            src = sized
        return None, []

    def check(v):
        """Why the generalized models at `v` are not the design's, if so."""
        d = os.path.dirname(path(v))
        ref, at = os.path.join(d, 'narrowed.mlir'), os.path.join(d, 'bound.mlir')
        same = ','.join(f'foldsim-same-model{{model={m} with={ref}}}' for m in models)
        conditions[v] = set()
        # (The ports brought to the design's at `v`: an input's bits above
        # the design's read as zero, an output's shown zero.)
        fit = ''.join(','.join(f'foldsim-fit-ports{{model={m} with={path(v)}{outputs}}}' for m in models)
                      + ',canonicalize,' for outputs in ('', ' outputs')) if ported else ''
        narrow_ = fit + narrow
        err = (opt(foldsim_opt, path(v), f'{pack}{narrow},{NORMAL}', ref)
               or formed(foldsim_opt, path(v), ref, models, os.path.join(d, 'form'), pack, conditions[v])
               or opt(foldsim_opt, sized, f'{bind(v)},canonicalize,{narrow_},{NORMAL},{same}', at,
                      conditions[v]))
        if err and widths and 'foldsim-same-model' in err[0]:
            # (Two forms of one function, as the canonicalizer left them: the
            # same check by what the two compute.)
            import foldscout_function
            if not opt(foldsim_opt, sized, f'{bind(v)},canonicalize,{narrow_},{NORMAL}', at, conditions[v]):
                differs = foldscout_function.same_function(foldsim_opt, at, ref, models,
                                                           os.path.join(d, 'function'), conditions=conditions[v])
                if not differs:
                    functional.add(v)
                    return []
                err = by_function_first(err, differs)
        return err

    other, conditions, functional = [], {}, set()
    while True:
        if len(held) < 2:
            finish(f'{param} does not act as a size: no two values at which '
                   f'{", ".join(models)} is the same logic')
        m, err = make({})
        if err:
            at = re.search(rf'{param}=(\d+): ', err[0])
            bad = int(at.group(1)) if at and int(at.group(1)) in held and int(at.group(1)) != hi else None
            why = re.sub(r"^foldsim-generalize-sizes: '[^']*' is not the same logic at every \w+: ", '', err[0])
            if bad is None:
                log(f'{m}: {why}')
                report['problems'].append(f'{m}: {why}')
                finish(f'{param} does not act as a size of {m}')
            refused[bad] = [f'{m} is not the same logic: {why}']
            log(f'{param}={bad}: {m} is not the same logic as at {param}={hi}:')
            log('   ', why)
            held.remove(bad)
            other.append(bad)
            continue
        again = False
        # (Each value's check reads `sized` and writes its own files: several
        # at a time, FOLDSCOUT_CHECK_JOBS, read in the values' order.)
        with foldscout_jobs.Ahead(check, held) as ahead:
            for v in list(held):
                err = ahead.result(v)
                if err:
                    refused[v] = err
                    log(f'{param}={v}: refused: the generalized model is not the design\'s:')
                    for line in err[:8]:
                        log('   ', line)
                    held.remove(v)
                    again = True
        if hi not in held:
            finish(f'{param} does not act as a size: the check fails at the largest value')
        if not again:
            break
    # A value whose elaboration is not the same logic (the import folded it
    # another way) may still be the generalized model at some constants: the
    # ones the other values suggest are tried, and the value is held if the
    # check passes at it -- the same check, against the same elaboration.
    extra = {}
    for v in sorted(other):
        tables = {m: json.load(open(os.path.join(scout, f'sizes_{m}.json')))['inputs'] for m in models}
        trial = {m: {i['name']: suggest({u: int(i['values'][str(u)]) for u in held}, v, i['role'], i['bits'])
                     for i in tables[m]} for m in models}
        if any(n is None for t in trial.values() for n in t.values()):
            log(f'{param}={v}: refused (the other values suggest no constants for it)')
            continue
        _, err = make({**extra, v: trial})
        err = err or check(v)
        if err:
            refused[v] += ['nor the generalized model at the constants the other values suggest: ' + err[-1]]
            log(f'{param}={v}: refused: nor is it the generalized model at the constants the other values '
                f'suggest ({err[-1]})')
            make(extra)
            continue
        extra[v] = trial
        del refused[v]
        log(f'{param}={v}: held: the generalized model at the constants the other values suggest is '
            f'the design\'s at {param}={v}')
    elaborated, held = list(held), sorted(held + list(extra))
    # What moves, and what was checked.
    report['models'] = []
    for m in models:
        j = json.load(open(os.path.join(scout, f'sizes_{m}.json')))
        report['models'].append(dict(model=m, inputs=j['inputs'], moved=j['moved'],
                                     masks=j['masks'], shifts=j['shifts'],
                                     **({'selects': j.get('selects', 0), 'signs': j.get('signs', 0)}
                                        if widths else {})))
        if widths:
            log(f'{m}: {j["masks"]} masks, {j["shifts"]} shifts, {j.get("selects", 0)} selects, '
                f'{j.get("signs", 0)} sign extensions at run time'
                + (f', {j["gates"]} places gated' if j.get('gates') else ''))
        for i in j['inputs']:
            log(f'{m}: {i["role"]} {i["name"]} ({i["bits"]} bits): '
                + ', '.join(f'{v}: {i["values"][str(v)]}' for v in held))
        for x in j['moved']:
            # (State some values have not -- a stage of a pipeline whose
            # depth follows the parameter -- is said absent there.)
            if 'register' in x:
                log(f'{m}: register {x["register"]}: '
                    + ', '.join(f'{v}: {x["bits"][str(v)]} bits' if str(v) in x['bits'] else f'{v}: absent'
                                for v in elaborated))
            else:
                log(f'{m}: memory {x["memory"]}: '
                    + ', '.join(f'{v}: {x["depth"][str(v)]} x {x["bits"][str(v)]}' if str(v) in x['bits']
                                else f'{v}: absent' for v in elaborated))
        if not j['inputs'] and not j['moved']:
            log(f'{m}: nothing of it follows {param} at these values')
    for v in held:
        log(f'{param}={v}: {", ".join(models)} with the constants of {v} bound: the design\'s at {param}={v}'
            + (' (by what it computes: foldsim-equiv)' if v in functional else ''))
        for c in sorted(conditions.get(v, ())):
            log(f'    on a condition not checked: {c} (undefined in the design)')
    bits = max(1, hi.bit_length())
    report.update(held=held, suggested=sorted(extra), exact=not refused,
                  conditions={str(v): sorted(conditions[v]) for v in held if conditions.get(v)},
                  ports=[dict(name=f'param_{param}', bits=bits, value={str(v): v for v in held})])
    if refused and not a.restrict:
        finish(f'{param} does not act as a size at '
               + ', '.join(f'{param}={v}' for v in sorted(refused))
               + f' (it does at {",".join(map(str, held))}: --param {param}={",".join(map(str, held))}, '
                 'or --restrict)')
    finish(None)
    if a.check_only:
        return
    variants = ','.join(f'{v}={path(v)}' for v in elaborated if v != hi)
    cmd = [a.foldsim, *rest, '--static', '--define', f'{param}={hi}', '--out', a.out,
           '--runtime-sizes', f'{"+".join(models)}:{param}={hi}:{variants}',
           # (Every value was checked above on these models, and the models
           # built are compared with them below: the driver's own check of
           # each value would be the same check again.)
           '--runtime-sizes-shown']
    if widths:
        cmd += ['--runtime-widths']
    if ported:
        cmd += ['--runtime-sizes-fit']
    if widest():
        cmd += ['--runtime-sizes-widen', ','.join(f'{m}:{n}={b}' for m, n, b in widest())]
    if extra:
        cmd += ['--runtime-sizes-extra', ','.join(f'{m}:{v}:{i}={n}' for v in sorted(extra)
                                                  for m in models for i, n in extra[v][m].items())]
    cmd = long_arguments(cmd, scout)
    log('+', ' '.join(cmd))
    rc = subprocess.run(cmd).returncode
    # The simulator was built from <out>/models.mlir: the models checked
    # (both in one normal form, as a count's are: the build's last passes
    # may leave a form the canonicalizer rewrites).
    # The models checked are the one-hot ones (generalized with
    # indexed-reads=false); the simulator is built with their reads by a
    # run-time index made indexed selects: those shown the same models first
    # (foldscout_function.indexed_reads), then the simulator's.
    indexed_ = [os.path.join(scout, 'sized_indexed.mlir')]

    def indexed_checked():
        import foldscout_function
        differs = foldscout_function.indexed_reads(foldsim_opt, sized, models, indexed_[0],
                                                   os.path.join(scout, 'indexed'))
        if differs:
            return ['the models with indexed selects are not the models checked: ' + differs[0]]
        log(f'{", ".join(models)}: reads by a run-time index made indexed selects: the models checked')
        return []
    built = os.path.join(a.out, 'models.mlir')
    normal = os.path.join(scout, 'sized_normal.mlir')
    # (State no output observes -- a register a generalization left reading
    # only itself -- is no part of either: taken out of both.)
    err = [] if rc else (indexed_checked()
        or opt(foldsim_opt, indexed_[0], f'{DEAD},{NORMAL}', normal)
        or opt(foldsim_opt, built, ','.join([DEAD, NORMAL] + [
            f'foldsim-same-model{{model={m} with={normal}}}' for m in models]), os.devnull))
    if err:
        for f in ('foldsim_sim.sv', 'foldsim_sim.mlir'):
            if os.path.exists(os.path.join(a.out, f)):
                os.remove(os.path.join(a.out, f))
        sys.exit('foldscout: the simulator was not built from the models checked (removed): ' + err[0])
    sys.exit(rc)


PORT = re.compile(r'(in|out|inout) %?"?([^"\s:]+)"?(?: "([^"]+)")? : (.+)')


def port_list(head):
    """A module header's ports in order: (direction, name, type). An input
    spelled apart (`in %a "a/b" : t`) by the port's own name, which its
    instances and the generalization pair it by."""
    inner = head[head.index('(') + 1:head.rindex(')')]
    out = []
    for p in re.split(r',\s*(?=(?:in|out|inout) )', inner):
        m = PORT.match(p.strip())
        if m:
            out.append((m.group(1), m.group(3) or m.group(2), m.group(4)))
    return out


UNNAMED = re.compile(r'\s*(%\d+) = (.*)$')


def wiring(mods, roots, tied=(), packed=False):
    """The netlists of `mods` as a count's rule compares them where widths
    follow the count: a link's bits are its ports' (the models', checked with
    them), so an instance's and an output's types are left out, and a
    constant is its number, whatever its bits; an operation without a name
    is written where it is read. The design's own ports (the
    netlists `roots`) stay as they are; `tied`: (model, input) left out (a
    constant that is a run-time input); `packed`: arrays as words (`words`)."""
    word = words if packed else (lambda line: line)
    out = collections.OrderedDict()
    for name, (head, body) in mods.items():
        if 'foldsim.netlist' not in head:
            continue
        constants = {}
        for line in body:
            m = CONSTANT.match(line)
            if m:
                bits = int(m.group(3) or 1)
                number = {'true': 1, 'false': 0}.get(m.group(2))
                constants[m.group(1)] = (int(m.group(2)) if number is None else number) % (1 << bits)
        value = re.compile(r'(%[\w.$<>#-]+)(?=[:,)\s]|$)')
        # A netlist's own operations (a cast between a port's type and
        # bits) have no names: each is written where it is read, so that
        # one of an instance left out is gone with the instance and the
        # numbers of the others do not matter.
        unnamed = {}
        for line in body:
            m = UNNAMED.match(line)
            if m and not INSTANCE.search(line):
                unnamed[m.group(1)] = m.group(2)
        inlined = {}

        def inline(text, seen=()):
            def sub(m):
                v = m.group(1)
                if v in constants:
                    return f'<{constants[v]}>'
                if v not in unnamed or v in seen:
                    return v
                if v not in inlined:
                    inlined[v] = '{' + inline(unnamed[v], seen + (v,)).replace('->', 'to').replace(',', ';').replace(' : ', ' of ') + '}'
                return inlined[v]
            return value.sub(sub, text)
        lines = []
        for line in body:
            if CONSTANT.match(line) or (UNNAMED.match(line) and not INSTANCE.search(line)):
                continue
            line = inline(line)
            line = value.sub(lambda m: f'<{constants[m.group(1)]}>' if m.group(1) in constants
                             else m.group(1), line)
            m = INSTANCE.search(line)
            if m:
                for model, port in tied:
                    if model == m.group(2):
                        line = re.sub(rf'(?<=[(, ]){re.escape(port)}: <\d+>: i', f'{port}: <tied>: i', line)
            if m:
                line = re.sub(r': i\d+', ': i_', word(line))
            elif re.match(r'\s*hw\.output\b', line):
                line = line.split(' : ')[0]
            lines.append(line)
        if name not in roots:
            head = re.sub(r': i\d+', ': i_', word(head))
        out[name] = (head, lines)
    return out


def type_bits(t):
    """The bits of a port's type as written (an integer, an array, a packed
    struct or union of those); None for another."""
    t = t.strip()
    m = re.fullmatch(r'i(\d+)', t)
    if m:
        return int(m.group(1))
    m = re.fullmatch(r'!hw\.array<(\d+)x(.*)>', t)
    if m:
        each = type_bits(m.group(2))
        return None if each is None else int(m.group(1)) * each
    m = re.fullmatch(r'!hw\.(struct|union)<(.*)>', t)
    if not m:
        return None
    fields, level, start = [], 0, 0
    for k, c in enumerate(m.group(2) + ','):
        level += {'<': 1, '>': -1}.get(c, 0)
        if c == ',' and not level:
            fields.append(m.group(2)[start:k])
            start = k + 1
    bits = [type_bits(f.split(':', 1)[1]) if ':' in f else None for f in fields]
    if any(x is None for x in bits):
        return None
    return sum(bits) if m.group(1) == 'struct' else max(bits, default=0)


def wider_ports(largest, others, there=lambda name, pt: {}):
    """[(module, port, bits)]: the ports of the largest design (`largest`,
    its modules) that have more bits at one of `others` ({point: modules});
    `there(module, point)`: {port: its name at the point} where another."""
    out = []
    for name, (head, _) in largest.items():
        most = {}
        for pt, mods in others.items():
            if name not in mods:
                continue
            names = there(name, pt)
            bits = {n: type_bits(t) for _, n, t in port_list(mods[name][0])}
            for _, n, t in port_list(head):
                if (bits.get(names.get(n, n)) or 0) > (type_bits(t) or 1 << 62):
                    most[n] = max(most.get(n, 0), bits[names.get(n, n)])
        out += [(name, n, b) for n, b in most.items()]
    return out


def aggregates(text):
    """The spans of `text` that are array or struct types (`!hw.array<..>`,
    `!hw.struct<..>`, nested to any depth)."""
    out = []
    for m in re.finditer(r'!hw\.(?:array|struct)<', text):
        if out and m.start() < out[-1][1]:
            continue
        level, k = 0, m.end() - 1
        while k < len(text):
            level += {'<': 1, '>': -1}.get(text[k], 0)
            k += 1
            if not level:
                break
        out.append((m.start(), k))
    return out


def words(line):
    """`line` (a netlist's instance or a module's header, as `wiring` writes
    it) with an array or a struct on a port written as its word: with
    --runtime-widths a model's arrays and structs are their bits packed
    (foldsim-pack-arrays), its port's relation to an elaboration's the
    word's (the low bits the elaboration's, zeros above), so an entry or a
    field whose bits follow the parameter, or a one-bit entry written as a
    plain bit, is bits as an integer's are; a bitcast between one and its
    word (a netlist's cast into a model's input) is the bits it casts."""
    spans = aggregates(line)
    if not spans:
        return line
    # (Each aggregate type a placeholder of its number, put back where it
    # is neither a port's type nor a bitcast's.)
    held = [line[a:b] for a, b in spans]
    for k, (a, b) in reversed(list(enumerate(spans))):
        line = line[:a] + f'@AGG{k}@' + line[b:]
    agg = r'@AGG\d+@'
    line = re.sub(r'\{hw\.bitcast (%[\w.$<>#-]+) of \((?:i\d+|' + agg + r')\) to (?:i\d+|' + agg + r')\}',
                  r'\1', line)
    line = re.sub(r': ' + agg, ': i_', line)
    return re.sub(r'@AGG(\d+)@', lambda m: held[int(m.group(1))], line)


def wiring_ports(want, got):
    """The instance inputs two sets of netlists wire differently:
    {(module, class, port)} over the instances both have (by name)."""
    def lines(body):
        out = {}
        for line in body:
            m, parts = INSTANCE.search(line), instance_parts(line)
            if m and parts and not m.group(2).endswith('_model'):
                out[m.group(1)] = (m.group(2), dict(x.split(': ', 1) for x in parts[3] if ': ' in x))
        return out
    moves = set()
    for name, (head, body) in want.items():
        if name not in got or 'foldsim.netlist' not in head:
            continue
        mine, theirs = lines(body), lines(got[name][1])
        for inst, (cls, args) in mine.items():
            if inst in theirs and theirs[inst][0] == cls:
                moves |= {(name, cls, port) for port in set(args) | set(theirs[inst][1])
                          if args.get(port) != theirs[inst][1].get(port)}
    return moves


def wired_outputs(want, got):
    """The output ports two sets of netlists (as `wiring` writes them) put
    together differently by wiring from several values -- a concat, or a
    cast of one, of a class's results: {(module, port)}. Where the fields'
    widths follow the parameter at different rates their offsets in the word
    move, which wiring fixed at the largest value cannot make; a port a
    field (foldsim-split-wired-outputs) is each field's width alone."""
    def outputs(head, body):
        names = [n for d, n, _ in port_list(head) if d == 'out']
        for line in body:
            if re.match(r'\s*hw\.output\b', line):
                ops, level, cur = [], 0, ''
                for ch in line.split('hw.output', 1)[1]:
                    level += {'{': 1, '}': -1}.get(ch, 0)
                    if ch == ',' and not level:
                        ops.append(cur.strip())
                        cur = ''
                    else:
                        cur += ch
                if cur.strip():
                    ops.append(cur.strip())
                return dict(zip(names, ops)) if len(ops) == len(names) else {}
        return {}
    wired = re.compile(r'^\{(?:hw\.bitcast \{)?comb\.concat ')
    # (And a class's output of struct type that the netlist takes apart by
    # wiring -- its fields at their offsets in the struct's bits, which move
    # where a field's width follows the parameter: the class's port cut into
    # its leaf fields.)
    taken = re.compile(r'\{hw\.bitcast (%[\w.$<>#-]+) of \(!hw\.struct<')
    moves = set()
    for name, (head, body) in want.items():
        if name not in got or 'foldsim.netlist' not in head:
            continue
        mine, theirs = outputs(head, body), outputs(*got[name])
        for port in set(mine) & set(theirs):
            if mine[port] != theirs[port] and (wired.match(mine[port]) or wired.match(theirs[port])):
                moves.add((name, port))
        insts = {}
        for line in body + got[name][1]:
            m = INSTANCE.search(line)
            if m:
                insts['%' + m.group(1).replace('/', '2F') + '.'] = m.group(2)
        for line in set(body) ^ set(got[name][1]):
            for m in taken.finditer(line):
                inst, _, port = m.group(1).rpartition('.')
                if inst + '.' in insts:
                    moves.add((insts[inst + '.'], port))
    return moves


def tie_refusals(diffs):
    """Among a netlist's `diffs` (differences' lines), the instances that
    differ in a constant alone: each by name."""
    seen = {}
    for d in diffs:
        m = re.match(r'module ([\w$.]+): (expected, absent|not expected): (.*hw\.instance "([^"]+)" @([\w$.]+)\(.*)', d)
        if m:
            seen.setdefault((m.group(1), m.group(4), m.group(5)), {})[m.group(2)] = m.group(3)
    out = []
    for (netlist, inst, model), lines in seen.items():
        if len(lines) != 2:
            continue
        a, b = lines['expected, absent'], lines['not expected']
        blank = lambda l: re.sub(r'<\d+>', '<>', l)
        if blank(a) != blank(b):
            continue
        for x, y in zip(re.finditer(r'([\w$.]+): <(\d+)>', a), re.finditer(r'([\w$.]+): <(\d+)>', b)):
            if x.group(2) != y.group(2):
                out.append(f'{netlist}: instance {inst} of {model}: input {x.group(1)} is tied to '
                           f'{y.group(2)}, and to {x.group(2)} in the largest design: a constant of '
                           'each instance that follows the parameter, and no function of the largest '
                           'design\'s (not supported)')
    return out


def one_lane(a, out, name, want, got, holder, classes):
    """A count's point with one lane against the largest design: `want`, the
    largest one's modules as the count keeps one instance of each, and
    `got`, the design's there, each made one flat module and checked to compute the same
    (foldsim-equiv): with their inputs and their registers' states the same,
    the same outputs and next values. The differences, if any."""
    work = os.path.join(out, 'scout', 'equiv_' + name)
    os.makedirs(work, exist_ok=True)
    token = re.compile(r'<([\w$.]+)#(\d+)>')

    def text(mods, side):
        lines = []
        for m, (head, body) in mods.items():
            h = token.sub(lambda t: f'{t.group(1)}__{t.group(2)}', head)
            h = re.sub(r'hw\.module (private )?@', 'hw.module @' if m == holder else 'hw.module private @', h)
            # (Two inputs for two instances the count makes one -- the
            # largest's last instance and the one kept read alike: given the
            # same value, the second named apart.)
            seen = collections.Counter()

            def apart(t):
                seen[t.group(1)] += 1
                return t.group(0) if seen[t.group(1)] == 1 else f'in %{t.group(1)}__{seen[t.group(1)]} :'
            h = re.sub(r'in %([\w$.\-]+) :', apart, h)
            lines.append(h)
            body = [token.sub(lambda t: f'{t.group(1)}__{t.group(2)}', l) for l in body]
            for k, l in enumerate(body):
                i = INSTANCE.search(l)
                if i and ' -> (' in l:
                    count = collections.Counter()

                    def label(t):
                        count[t.group(1)] += 1
                        n = count[t.group(1)]
                        return t.group(0) if n == 1 else f'{t.group(1)}__{n}: %'
                    cut = l.rindex(' -> (')
                    body[k] = l[:i.end()] + re.sub(r'([\w$.\-]+): %', label, l[i.end():cut]) + l[cut:]
            lines += body
            lines.append('  }')
        return re.sub(r'@([\w$.]+)', lambda t: f'@{side}_{t.group(1)}', '\n'.join(lines)) + '\n'

    # The prefixes of the registers of the holder's instances inlined that
    # are not counted classes' (its logic's model): their
    # registers are the design's by name either way.
    drop = set()
    for mods in (want, got):
        for line in mods[holder][1]:
            m = INSTANCE.search(line)
            if m and m.group(2) not in classes:
                drop.add(token.sub(lambda t: f'{t.group(1)}__{t.group(2)}', m.group(1)) + '/')
    src = os.path.join(work, 'both.mlir')
    with open(src, 'w') as f:
        f.write('module {\n' + text(got, 'a') + text(want, 'b') + '}\n')
    foldsim_opt = os.path.join(os.path.dirname(a.foldsim), 'foldsim-opt')
    flat = os.path.join(work, 'flat.mlir')
    err = opt(foldsim_opt, src, 'symbol-dce,hw-flatten-modules,symbol-dce,canonicalize,cse', flat)
    if err:
        return ['the two designs do not flatten: ' + err[-1][:300]]
    err = opt(foldsim_opt, flat, f'foldsim-equiv{{step=build a=a_{holder} b=b_{holder} '
              f'drop={",".join(sorted(drop))}}},{NORMAL},{NORMAL},foldsim-equiv{{step=check}}',
              os.path.join(work, 'equiv.mlir'))
    return [re.sub(r'^foldsim-equiv: ', '', e) for e in err]


def count_schedules(a, param, counts, ports):
    """--count-schedules: foldsim's --key-schedules for the count of `param`
    (`counts`: each value's count): a schedule a group of its values -- `each`:
    the values of one count a group; or the groups given, <v>+<v>/... --, the
    keys of `ports` (other inputs whose keys go with the parameter's values: a
    joint key's, {port: {key: value of param}}) listed with each group's."""
    values = sorted(counts)
    if a.count_schedules == 'each':
        by = collections.OrderedDict()
        for v in values:
            by.setdefault(counts[v], []).append(v)
        groups = list(by.values())
    else:
        try:
            groups = [[int(x) for x in g.split('+')] for g in a.count_schedules.split('/')]
        except ValueError:
            groups = []
        # (A value served apart -- an alternative of its own design -- is no count's here.)
        groups = [g for g in ([v for v in g if v in values] for g in groups) if g]
        if sorted(v for g in groups for v in g) != values:
            sys.exit(f'foldscout: --count-schedules: \'{a.count_schedules}\' is not each value of {param} '
                     f'({", ".join(map(str, values))}) once, as <v>+<v>/...')
    if len(groups) < 2:
        return []
    specs = []
    for g in groups:
        listed = [f'param_{param}=' + '/'.join(map(str, g))]
        for port, of in ports.items():
            mine = sorted(k for k, v in of.items() if v in g)
            if mine:
                listed.append(f'param_{port}=' + '/'.join(map(str, mine)))
        specs.append(';'.join(listed))
    return ['--key-schedules', '|'.join(specs)]


def count_sizes(a, rest, params, values, combinations, top, texts, counted, canon, wanted, nested, roots,
                lockstep=(), one_pts=(), check_one=None, mix=None):
    """A count whose models' logic follows the parameter too, in constants
    (the parameter read as data) and in widths (a port or a register of
    $clog2(N) bits): the wiring is the largest design's as the count keeps
    it, and the models that differ are generalized over the parameter's
    values as a size's are. None where that is not the case (the wiring
    itself differs: the caller reports it); else the check, the report and
    the build."""
    foldsim_opt = os.path.join(os.path.dirname(a.foldsim), 'foldsim-opt')
    scout = os.path.join(a.out, 'scout')
    path = lambda pt: os.path.join(scout, point_name(pt)[0], 'models.mlir')
    combinations_all = list(combinations) + sorted(one_pts)
    given = (dict(values), list(combinations), set(one_pts))

    def selected(why):
        """A parameter given as a list of values, where a value's logic is
        not one shape with the largest's and the other values listed are too
        few to tell its constants from (or what they suggest does not hold):
        nothing is inferred from values that were not listed -- the values'
        logic is bound a value, the places where they are not one shape
        selected at run time by the parameter's value
        (foldsim-generalize-sizes select, as --runtime-widths has it), and
        every value checked as before. In a mix, a key of several parameters
        (their combinations) where each is listed: selected by the
        combination. None where that is how this run already generalizes,
        and for a range (whose values are generalized as one form,
        --runtime-widths apart)."""
        listed_ = getattr(a, 'listed', {})
        if getattr(a, 'runtime_widths', False) or not all(
                p in listed_ or (p in keys and all(q in listed_ for q in keys[p])) for p in hi):
            return None
        log(f'{why}: a list of values: the values\' logic selected by the parameter\'s value where it is '
            'not one shape (foldsim-generalize-sizes select)')
        a.runtime_widths = True
        return count_sizes(a, rest, params, given[0], given[1], top, texts, counted, canon, wanted_counts, nested,
                           roots, lockstep, given[2], check_one, mix)
    raw = {pt: parse_modules(texts[pt]) for pt in combinations}
    canonical_ = {pt: canon(pt) for pt in combinations}
    wanted_counts = wanted

    def wanted(pt, together=False):
        """As the counts keep the largest design at `pt`, and with
        --runtime-widths the ports the value's design has not left out
        (ports_left_out: an array of ports whose length follows the
        parameter), which renames() then names absent."""
        mods, problems = wanted_counts(pt, together)
        if getattr(a, 'runtime_widths', False):
            mods, left = ports_left_out(mods, canonical_[pt])
            said = '; '.join(f'{m}: {", ".join(sorted(n for _, n in ps)[:6])}'
                             + (f' ... ({len(ps) - 6} more)' if len(ps) > 6 else '') for m, ps in left.items())
            if left and (pt, said) not in told:
                told.add((pt, said))
                log(f'{point_name(pt)[1]}: ports of the largest design that this value\'s has not, left out '
                    f'with their wiring (absent there): {said}')
        return mods, problems
    told = set()
    want = {pt: wanted(pt) for pt in combinations if pt != top}
    hi = {p: h for p, _, h in params}
    index = {p: i for i, (p, _, _) in enumerate(params)}
    # What a model or a tied input follows is a key: a parameter, or (a mix of
    # parameters, `mix`) several together, where it follows more than one --
    # a constant that is a product of two sizes, a width of $clog2(A * B)
    # bits. A joint key <A>__<B>... is a parameter of its own to all that
    # follows here: its values the numbers of its parameters' combinations
    # elaborated with every other parameter at its largest (in the order of
    # the points, the largest last), its input param_<A>__<B>.
    values = dict(values)
    keys = collections.OrderedDict((p, (p,)) for p in hi)
    number = {}

    def joint(names):
        """The key of the parameters `names` together, made if new."""
        names = tuple(p for p, _, _ in params if p in names)
        if len(names) == 1:
            return names[0]
        key = '__'.join(names)
        if key not in keys:
            face = [pt for pt in combinations if all(v == hi[q] for q, v in pt if q not in names)]
            number[key] = {tuple(v for q, v in pt if q in names): k for k, pt in enumerate(
                sorted(face, key=lambda pt: tuple(v for q, v in pt if q in names)))}
            keys[key] = names
            values[key] = sorted(number[key].values())
            hi[key] = number[key][tuple(hi[q] for q in names)]
            axis[key] = face
            log(f'{key}: {", ".join(names)} together, one key: ' + ', '.join(
                f'{k}: (' + ' '.join(f'{q}={v}' for q, v in zip(names, c)) + ')'
                for c, k in sorted(number[key].items(), key=lambda x: x[1])))
        return key
    # Inputs that every instance of a model ties to one constant, another at
    # another value: run-time inputs, as a bound's.
    tied = {pt: tied_inputs(raw[pt]) for pt in combinations}
    ties = sorted(k for k in tied[top] if all(k in tied[pt] for pt in combinations)
                  and len({tied[pt][k][0] for pt in combinations}) > 1)
    def differs(name, pt):
        """Whether model `name` at `pt` is not the largest design's as the
        counts keep it. (The same lines in another order are the same model:
        each line names what it defines and what it reads.)"""
        mods, got = want[pt][0], canonical_[pt]
        return set(ports(mods[name][0])) != set(ports(got[name][0])) or \
            sorted(mods[name][1]) != sorted(got[name][1])

    # Inputs tied to a constant of each instance, and to another at another
    # value (an identifier computed from the count): where the instances
    # that the largest design ties to one constant are tied to one constant
    # at every value, the model reads the input through a map from the
    # largest design's constants to the value's (foldsim-map-input), listed
    # by the parameter's value. {(model, input): {point: {constant: its
    # value there}}}.
    there = {pt: instance_ties(canonical_[pt]) for pt in combinations}

    def scan():
        """The check of the wiring against `want`: None where it is not the
        largest design's as the counts keep it but for bits and constants,
        else what follows the parameter."""
        largest = {pt: instance_ties(want[pt][0]) for pt in want}
        maps = {}
        last_moves.clear()
        split_moves.clear()
        for k in sorted(there[top]):
            if k in ties or any(c is None for c in there[top][k].values()):
                continue
            by_point, fits = {}, True
            for pt in want:
                mine, kept = there[pt].get(k, {}), largest[pt].get(k, {})
                table = by_point.setdefault(pt, {})
                if set(mine) != set(kept):
                    fits = False
                for inst in mine:
                    if mine[inst] is None or kept.get(inst) is None or \
                            table.setdefault(kept[inst], mine[inst]) != mine[inst]:
                        fits = False
            if fits and any(c != n for t in by_point.values() for c, n in t.items()) \
                    and len(set(there[top][k].values())) <= 64:
                maps[k] = by_point
        # The wiring: as the count keeps the largest design's, but for bits.
        ties_ = ties + sorted(maps)
        models, hard, named = [], {}, False
        for pt in combinations:
            if pt == top:
                continue
            mods, problems = want[pt]
            if problems:
                debug(f'{point_name(pt)[1]}: reads the count cannot keep: {problems[:4]}')
                return None
            got = canonical_[pt]
            if set(mods) != set(got):
                debug(f'{point_name(pt)[1]}: other modules: {sorted(set(mods) ^ set(got))[:8]}')
                return None
            packed = getattr(a, 'runtime_widths', False)
            d = differences(wiring(mods, roots, ties_, packed), wiring(got, roots, ties_, packed), limit=1 << 20)
            if d:
                last_moves.update(wiring_ports(wiring(mods, roots, ties_, packed), wiring(got, roots, ties_, packed)))
                split_moves.update(wired_outputs(wiring(mods, roots, ties_, packed),
                                                 wiring(got, roots, ties_, packed)))
                hard[point_name(pt)[1]] = tie_refusals(d) or d
                named |= bool(tie_refusals(d))
            for name in mods:
                if 'foldsim.netlist' not in mods[name][0] and differs(name, pt) and name not in models:
                    models.append(name)
        # (Wiring that differs and nothing else: the caller's report.)
        if not (models or ties or named or maps):
            debug(f'the wiring differs and nothing else: {list(hard)}')
            return None
        return maps, ties_, models, hard, named

    last_moves, split_moves = set(), set()
    found, together = scan(), False
    debug(f'sizes: lock step {[[c["module"] for c in g] for g in lockstep]}, '
          f'found {found is not None}')
    if lockstep and (found is None or found[3]):
        # Models in lock step: taken together, as a count alone takes them
        # (a read between their instances stays at its instance).
        apart = want
        want = {pt: wanted(pt, True) for pt in combinations if pt != top}
        again = scan()
        debug(f'sizes: together: found {found is not None and bool(found[3])}, again '
              f'{"none" if again is None else bool(again[3])}')
        if again is not None and again[3]:
            for where, d in again[3].items():
                debug(f'{where}: together, the wiring differs: {d[:3]}')
                # dev aids
                if os.environ.get('FOLDSCOUT_DEBUG'):
                    with open(os.path.join(a.out, f'wiring_{where.replace("=", "_")}.txt'), 'w') as f:
                        f.write('\n'.join(d))
        # (Together, wiring that differs at some points: those may be held
        # out below, where nothing else holds.)
        if again is not None and (not again[3] or (found is None and check_one is not None)):
            found, together = again, True
            log('the counts of ' + '; '.join(', '.join(g['module'] for g in group) for group in lockstep)
                + ' move in lock step: checked together')
        else:
            want = apart
    if lockstep and found is not None and not together:
        # Models in lock step whose instances read each other are counted together where each rule alone holds
        # too: two counts do not keep such reads.
        def reads(x, y):
            return any(m and m.group(2) == x['module'] and f'<{y["module"]}#' in line
                       for line in canonical_[top][x['holder']][1] for m in [INSTANCE.search(line)])
        if any(reads(x, y) and reads(y, x)
               for g in lockstep for x in g for y in g if x is not y):
            apart = want
            want = {pt: wanted(pt, True) for pt in combinations if pt != top}
            again = scan()
            if again is not None and not again[3]:
                found, together = again, True
                log('the counts of ' + '; '.join(', '.join(g['module'] for g in group) for group in lockstep)
                    + ' move in lock step, their instances reading each other: counted together')
            else:
                debug(f'sizes: together: {"none" if again is None else list(again[3].items())[:2]}')
                want = apart
    # Wiring into an instance's input that is not the largest design's at
    # some value (a field of $clog2(N) bits padded into a lane's input; a
    # value that is logic at one value and wiring at another) is not the
    # netlist's to hold: with --runtime-widths it is made in the module's
    # model at every value (foldsim-model-wiring), where the size path
    # generalizes it, and the scout starts again with those inputs named.
    # An output port that the netlist puts together from several values (a
    # word of a class's results whose fields' widths follow the parameter at
    # different rates) is cut into a port a field at every value
    # (foldsim-split-wired-outputs), and the scout starts again with those
    # ports named.
    if (last_moves or split_moves) and getattr(a, 'runtime_widths', False) and (found is None or found[3]):
        have, split = set(), set()
        argv = list(sys.argv)
        for flag, into in (('--model-wiring', have), ('--split-wired-outputs', split)):
            while flag in argv:
                k = argv.index(flag)
                into |= {tuple(x.split(':')) for x in argv[k + 1].split(',') if x}
                del argv[k:k + 2]
        # (Per port of a class in a module: every instance's, so that the lanes stay alike.)
        if last_moves - have or split_moves - split:
            if last_moves - have:
                log('wiring that follows ' + ', '.join(p for p, _, _ in params) + ': '
                    + ', '.join(f'{m}: {c}.{p}' for m, c, p in sorted(last_moves - have))
                    + ': made in the models (foldsim-model-wiring), the scout run again')
            if split_moves - split:
                log('outputs put together by wiring whose fields follow ' + ', '.join(p for p, _, _ in params)
                    + ': ' + ', '.join(f'{m}.{p}' for m, p in sorted(split_moves - split))
                    + ': a port a field (foldsim-split-wired-outputs), the scout run again')
            sys.stdout.flush()
            sys.stderr.flush()
            have |= last_moves
            split |= split_moves
            os.execv(sys.executable, [sys.executable] + argv
                     + (['--model-wiring', ','.join(':'.join(x) for x in sorted(have))] if have else [])
                     # (In the reader where no instance is counted -- lanes packed in their
                     # models, a size: the frame is plain FoldSim's; beside counted instances,
                     # whose ports the count's own rules name, the holder's model as before.)
                     + (['--model-wiring-reader'] if have and not counted and '--model-wiring-reader' not in argv
                        else [])
                     + (['--split-wired-outputs', ','.join(':'.join(x) for x in sorted(split))] if split else []))
    if found is None:
        return None
    maps, ties_, models, hard, named = found
    if together:
        for group in lockstep:
            for c in group:
                c['port'] = group[0]['port']
    report = dict(kind='count' if counted else 'size', exact=False, together=together, nested=nested,
                  counted=[{k: c[k] for k in ('param', 'model', 'module', 'holder', 'most', 'least',
                                              'count', 'port')} for c in counted],
                  params=[dict(param=p, lo=lo, hi=h, checked=values[p]) for p, lo, h in params],
                  checked=[dict(pt) for pt in combinations],
                  sizes=dict(models=[], tied=[], mapped=[], ports=[]),
                  differences={}, problems=[])
    if len(params) == 1:
        p, lo, h = params[0]
        report.update(param=p, lo=lo, hi=h)

    def finish(why):
        if len(params) == 1 and len(counted) == 1:
            # One parameter and one model: the keys of a count alone, too.
            c = report['counted'][0]
            report.update(checked=values[params[0][0]], model=c['model'], most=c['most'], least=c['least'],
                          count=c['count'], port=c['port'])
        with open(os.path.join(a.out, 'foldscout.json'), 'w') as f:
            json.dump(report, f, indent=1)
            f.write('\n')
        if why:
            sys.exit(f'foldscout: {why}: no simulator built')

    names = ', '.join(c['module'] for c in counted)
    of = ', '.join(p for p, _, _ in params if not mix or p not in mix['fixed'])
    # (A mix of parameters: said for what they are.)
    act = f'{of} does not act as a count of {names}' if counted else f'{of} do not act as sizes'
    # Points whose wiring is not the largest design's as the counts keep it
    # (lanes scanned into another form at a few lanes): where the others
    # give the generalization, held out and checked by what they compute,
    # the generalized models bound at the constants the others suggest (as
    # a one-lane point is).
    soft = [pt for pt in combinations if point_name(pt)[1] in hard]
    # (Not in a mix of parameters: a point off the largest in a size is held out by its key.)
    if soft and check_one is not None and not named and len(combinations) - len(soft) >= 2 and not mix:
        for where, d in hard.items():
            log(f'{where}: the design is not the largest one with instances left out, bits apart:')
            for line in d[:12]:
                log('   ', line)
            if len(d) > 12:
                log(f'    ... ({len(d) - 12} more)')
        log(f'{"; ".join(hard)}: held out, checked by what it computes')
        return count_sizes(a, rest, params, values, [pt for pt in combinations if pt not in soft], top, texts,
                           counted, canon, wanted_counts, nested, roots, lockstep, set(one_pts) | set(soft),
                           check_one, mix)
    if hard:
        for where, d in hard.items():
            log(f'{where}: the design is not the largest one with instances left out, bits apart:')
            for line in d[:12]:
                log('   ', line)
            if len(d) > 12:
                log(f'    ... ({len(d) - 12} more)')
        for note in state_notes(canonical_[top], {pt: canonical_[pt] for pt in combinations
                                                  if pt != top and point_name(pt)[1] in hard}, counted):
            log(note)
        report['differences'] = hard
        finish(f'{act} at {"; ".join(hard)}')
    # Each model, and each tied input, follows one parameter: the one along
    # whose values (the others at their largest) it differs.
    axis = {p: [pt for pt in combinations if all(v == hi[q] for q, v in pt if q != p)] for p in hi}
    single = list(hi)

    def at_(pt, p):
        # (-1: a combination of a joint key's parameters not elaborated with
        # the others at their largest -- a sample of the combinations.)
        return dict(pt)[p] if p in index else number[p].get(tuple(v for q, v in pt if q in keys[p]), -1)
    follows = {}
    for name in models:
        along = [p for p in single if any(pt != top and differs(name, pt) for pt in axis[p])]
        if mix and len(along) != 1:
            # Several parameters, or none alone (a model that differs only
            # where two are off their largest): those off their largest
            # where it differs, together.
            off = {q for pt in combinations if pt != top and differs(name, pt)
                   for q, v in pt if v != hi[q]} if not along else set(along)
            # (Not a count's own parameter where the model's logic does not
            # follow it along its values: the count moves its ports alone.)
            log(f'{name}: its logic follows {", ".join(p for p in single if p in off)} together')
            follows[name] = joint(off)
        elif len(along) != 1:
            report['problems'].append(f'{name}: its logic follows {", ".join(along) or "no one parameter alone"} '
                                      '(one parameter a model)')
        else:
            follows[name] = along[0]
    tie_of = {}
    for k in ties:
        along = [p for p in single if len({tied[pt][k][0] for pt in axis[p]}) > 1]
        alone = len(along) == 1 and not any(
            tied[pt][k][0] != tied[tuple((q, v if q == along[0] else hi[q]) for q, v in pt)][k][0]
            for pt in combinations)
        if mix and not alone:
            # (Every parameter along whose values, the others anywhere, the
            # constant moves.)
            off = {q for q in single for line in grid_lines(combinations, index[q])
                   if len({tied[pt][k][0] for pt in line}) > 1}
            log(f'{k[0]}: input {k[1]} is tied to a constant that follows '
                f'{", ".join(p for p in single if p in off)} together')
            tie_of[k] = joint(off)
        elif not alone:
            report['problems'].append(f'{k[0]}: input {k[1]} is tied to a constant that follows '
                                      f'{", ".join(along) or "no one parameter alone"} (one parameter an input)')
        else:
            tie_of[k] = along[0]
    # (A map follows the parameter whose value alone gives it.)
    map_of, rows = {}, {}
    for k in maps:
        for p in single:
            merged, fits = {}, True
            for pt, table in maps[k].items():
                row = merged.setdefault(at_(pt, p), {})
                fits &= all(row.setdefault(c, n) == n for c, n in table.items())
            fits &= all(c == n for c, n in merged.get(hi[p], {}).items())
            if fits:
                map_of[k], rows[k] = p, merged
                break
        else:
            report['problems'].append(f'{k[0]}: input {k[1]} is tied to a constant of each instance that '
                                      'follows no one parameter alone (one parameter an input)')
    if mix:
        # (A tied input's constant at every point is the one its key lists.)
        for k, key in tie_of.items():
            listed_ = {at_(pt, key): tied[pt][k][0] for pt in axis[key]}
            off = [pt for pt in combinations if listed_.get(at_(pt, key)) != tied[pt][k][0]]
            if off:
                report['problems'].append(f'{k[0]}: input {k[1]} is tied to a constant that {key} does not give at '
                                          + '; '.join(point_name(pt)[1] for pt in off[:4]))
    if mix:
        used = {q for k in list(follows.values()) + list(tie_of.values()) + list(map_of.values()) for q in keys[k]}
        for p in single:
            if p not in used and p not in mix['fixed'] and not any(c['param'] == p for c in counted):
                report['problems'].append(f'nothing of the design follows {p} (no instance count, no pipeline\'s '
                                          'stages or chain\'s depth, no model\'s logic, no generate condition)')
    for q in report['problems']:
        log(q)
    if report['problems']:
        finish(f'{act} with sizes' if counted else act)
    for p in list(hi):
        mine = [m for m in models if follows[m] == p]
        if mine or any(tie_of[k] == p for k in ties) or p in map_of.values():
            log(f'{p} = {",".join(map(str, values[p]))}: logic follows it too (constants, widths)'
                + (f', in {", ".join(mine)}' if mine else ''))
    for k in ties:
        p = tie_of[k]
        log(f'{k[0]}: input {k[1]} ({tied[top][k][1]} bits) tied to: '
            + ', '.join(f'{at_(pt, p)}: {tied[pt][k][0]}' for pt in axis[p]))

    for k in maps:
        p = map_of[k]
        moved = [c for c in sorted(set(there[top][k].values()))
                 if any(c in rows[k][v] for v in rows[k] if v != hi[p])]
        log(f'{k[0]}: input {k[1]}, a constant of each instance that follows {p}: the instances tied to '
            + '; to '.join(f'{c} at {p}={hi[p]}: ' + ', '.join(
                f'{v}: {rows[k][v][c]}' for v in sorted(rows[k]) if v != hi[p] and c in rows[k][v])
                for c in moved[:8]) + (' ...' if len(moved) > 8 else ''))

    left, absent = {}, {}

    def renames(name, pt):
        """{port of the largest design's `name`: its name at `pt`} where
        another: the ports named for instances that the count moves."""
        base = [n for _, n, _ in port_list(raw[top][name][0])]
        moved = [n for _, n, _ in port_list(want[pt][0][name][0])] if pt != top else \
            [n for _, n, _ in port_list(canonical_[top][name][0])]
        there = dict(zip([n for _, n, _ in port_list(canonical_[pt][name][0])],
                         [n for _, n, _ in port_list(raw[pt][name][0])]))
        # An output to an instance the count leaves out is no port at `pt`
        # (expected() drops it with the instance): nothing reads it at that
        # count, and it is paired with the same output to the last instance
        # kept, which is what the logic of one more instance gives there.
        tops = port_list(canonical_[top][name][0])
        # A port that the model at `pt` does not have (expected() drops it
        # with a lane's port that the count leaves out; an input: logic
        # between the lanes reading every lane's word) is ABSENT there: an
        # input is never paired with the last lane's (the simulator's link
        # of a lane left out is stale), its readers are gated off at `pt` by
        # the generalization, and the bound model is refused if it still
        # reads it (fit-ports' left); an output there is no one's.
        has = {(d, n) for d, n, _ in port_list(want[pt][0][name][0])} if pt != top else set()
        if pt != top and len(moved) != len(base):
            index = {p: v for p, v in pt}
            kept = {c['module']: c['count'][str(index[c['param']])] for c in counted}
            token = re.compile('<(' + '|'.join(re.escape(m) for m in kept) + r')#(\d+)>')
            gone = lambda n: any(int(t.group(2)) >= kept[t.group(1)] for t in token.finditer(n))
            last = lambda n: token.sub(lambda t: t.group(0) if int(t.group(2)) < kept[t.group(1)]
                                       else f'<{t.group(1)}#{kept[t.group(1)] - 1}>', n)
            rest, moved = iter(moved), []
            for (d, n, _), b in zip(tops, base):
                # (With run-time widths an output to an instance left out
                # is absent too: the last instance's logic need not be
                # one more instance's -- a lane's port passed on is
                # another input there.)
                if (not token.search(n) and (d, n) not in has) or \
                        (d == 'out' and gone(n) and getattr(a, 'runtime_widths', False)) or \
                        (d == 'in' and gone(n) and token.match(n)
                         and n[token.match(n).end():] in OWN_READERS.get(name, ())):
                    absent.setdefault((name, pt), set()).add(b)
                    moved.append(None)
                    continue
                if d == 'out' and gone(n):
                    left.setdefault((name, pt), set()).add(b)
                moved.append(last(n) if d == 'out' and gone(n) else next(rest, None))
        return {b: there[m] for b, m in zip(base, moved) if m in there and there[m] != b}

    at = at_
    sized = os.path.join(scout, 'sized.mlir')
    # (The one-lane values: held out, their constants the ones the others
    # suggest, checked by what they compute -- check_one.)
    ones = {p: sorted({at(pt, p) for pt in one_pts
                       if all(q in one_pts for q in combinations_all if at(q, p) == at(pt, p))})
            for p in hi}
    held = {p: [v for v in values[p] if v not in ones[p]] for p in hi}
    refused, other = {(p, v): ['one lane'] for p in hi for v in ones[p]}, {p: list(ones[p]) for p in hi}

    # (--runtime-widths: each model generalized with selects where its
    # values are not one shape, and checked at every combination as without
    # them -- against the design's model there with its arrays packed, as the
    # generalization packs them, and by what the two compute where only the
    # canonicalizer's form differs -- as size() has it for one parameter.)
    widths = getattr(a, 'runtime_widths', False)
    pack = ''.join(f'foldsim-pack-arrays{{model={m} like={sized}}},' for m in models) + 'canonicalize,' if widths else ''

    def widest_ports():
        """[(module, port, bits)]: the largest design's ports that have more
        bits at some value held (a model's port by its name there)."""
        return wider_ports(raw[top], {pt: raw[pt] for pt in combinations
                                      if pt != top and all(at(pt, p) in held[p] for p in hi)},
                           lambda name, pt: renames(name, pt) if name in models else {})

    def make(extra):
        """The models generalized, each over its parameter's values held
        (`extra`: {param: {value: {model: {input: number}}}} besides) into
        `sized`; the first refusal: (model, lines)."""
        checked_by_text.clear()
        src = path(top)
        # (A port of more bits at another value than at the largest -- a
        # width that falls as the parameter grows -- is the widest in the one
        # simulator, along its whole link: foldsim-widen-ports, before the
        # models are generalized over it.)
        wider = widest_ports()
        if wider:
            log('ports of more bits at another value than at the largest, given the most (foldsim-widen-ports): '
                + ', '.join(f'{m}.{n} ({b})' for m, n, b in wider[:6])
                + (f' ... ({len(wider) - 6} more)' if len(wider) > 6 else ''))
            if not widths:
                return wider[0][0], [f"port '{wider[0][1]}' has more bits at another value than at the largest: "
                                     'held only with --runtime-widths']
            err = opt(foldsim_opt, src, 'foldsim-widen-ports{ports='
                      + ','.join(f'{m}:{n}={b}' for m, n, b in wider) + '},' + NORMAL, sized + '.wide')
            if err:
                return wider[0][0], err
            src = sized + '.wide'
        for m in models:
            p = follows[m]
            pts = [pt for pt in axis[p] if pt != top and at(pt, p) in held[p]]
            variants = ','.join(f'{at(pt, p)}={path(pt)}' for pt in pts)
            names = ','.join(f'{at(pt, p)}:{b}={n}' for pt in pts for b, n in renames(m, pt).items())
            gaps = ','.join(f'{at(pt, p)}:{b}' for pt in pts for b in sorted(absent.get((m, pt), ())))
            more = ','.join(f'{v}:{i}={n}' for v in sorted(extra.get(p, {}))
                            for i, n in extra[p][v][m].items())
            if gaps and not widths:
                # (Ports that go with lanes left out -- a lane's port taken or
                # given by the model -- are absent at those values, which
                # only the selects of run-time widths hold.)
                return m, [f'ports that go with the lanes a value leaves out ('
                           + ', '.join(sorted({g.split(':', 1)[1] for g in gaps.split(',')})[:4])
                           + ', ...): absent at that value, held only with --runtime-widths (a list of '
                           'values has it on its own)']
            err = opt(foldsim_opt, src, f'foldsim-generalize-sizes{{model={m} param={p} value={hi[p]} '
                      f'variants={variants}' + (f' ports={names}' if names else '')
                      + (f' extra={more}' if more else '')
                      + (f' absent={gaps}' if gaps else '')
                      + (' select=true' + LAYOUT if widths else '')
                      # (The one-hot reads made indexed selects after the
                      # check, foldscout_function.indexed_reads: the models
                      # checked by text are the one-hot ones.)
                      + ' indexed-reads=false'
                      + f' report={os.path.join(scout, f"sizes_{m}.json")}}},{NORMAL}', sized + '.next')
            if err:
                return m, err
            # (Not written onto its own input: a large file is read mapped.)
            os.replace(sized + '.next', sized)
            src = sized
        if not models:
            opt(foldsim_opt, src, NORMAL, sized)
        return None, []

    conditions, functional = {}, set()
    # Checks by what they read: the text of each checked model (and what it
    # instantiates) in the design at the point, with the value it is bound
    # to, its ports' names and those left out there, and the tied inputs'
    # values. Points that differ only in parameters none of the models
    # follows give the same check, done once (most of a mix's points are
    # such). Emptied when the models are generalized again (make).
    checked_by_text, ran = {}, [0]

    def check_key(pt):
        mods, parts = raw[pt], []
        for m in models:
            todo, seen = [m], set()
            while todo:
                x = todo.pop()
                if x in seen:
                    continue
                if x not in mods:
                    return None
                seen.add(x)
                head, body = mods[x]
                parts += [head] + body
                todo += [i.group(2) for i in map(INSTANCE.search, body) if i]
            parts.append(repr((m, at(pt, follows[m]), sorted(renames(m, pt).items()),
                               sorted(left.get((m, pt), ())), sorted(absent.get((m, pt), ())))))
        parts.append(repr(sorted((k, tied[pt][k][0]) for k in ties)))
        return '\n'.join(parts)

    def check(pt):
        key = check_key(pt) if models else None
        if key is not None and key in checked_by_text:
            err, conditions[pt], by_function = checked_by_text[key]
            if by_function:
                functional.add(pt)
            debug(f'{point_name(pt)[1]}: the models checked as at another point (the same text)')
            return list(err)
        err = check_text(pt)
        ran[0] += 1
        if key is not None:
            checked_by_text[key] = (list(err), conditions.get(pt, set()), pt in functional)
        return err

    # (The checks of the points a loop is about to ask for, started several
    # at a time -- FOLDSCOUT_CHECK_JOBS; each reads `sized` and writes its
    # own point's files -- and read by check_text where it would have run
    # them: check_run changes nothing here, so a check started and not read
    # leaves nothing.)
    started = [None]

    def ahead(pts):
        """The checks that check() would run over `pts`, started: one a
        text."""
        seen, todo = set(checked_by_text), []
        for pt in pts if foldscout_jobs.parallel() else []:
            key = check_key(pt) if models else None
            if key is None or key not in seen:
                seen.add(key)
                todo.append(pt)
                # (What check_run reads of the point, found here.)
                for m in models:
                    renames(m, pt)
        started[0] = foldscout_jobs.Ahead(check_run, todo)
        return started[0]

    def check_text(pt):
        err, found, by_function = started[0].result(pt) if started[0] else check_run(pt)
        if found is not None:
            conditions[pt] = found
        if by_function:
            functional.add(pt)
        return err

    def check_run(pt):
        """Why the generalized models at `pt` are not the design's there, if
        so (and the conditions it rests on; whether by what they compute).
        Each model with the constants of its parameter's value bound and
        its ports brought to the design's at `pt`: an input's bits above
        the design's read as zero, an output's shown zero (fit-ports)."""
        d = os.path.dirname(path(pt))
        ref, narrowed, bound_ = (os.path.join(d, f) for f in ('tied.mlir', 'narrowed.mlir', 'bound.mlir'))
        tie = ','.join('foldsim-bind-sizes{model=%s inputs=%s}' % (
            m, ','.join(f'{i}={tied[pt][(mm, i)][0]}' for mm, i in ties if mm == m))
            for m in sorted({m for m, _ in ties}))
        if not models:
            return [], None, False
        narrow = ','.join(f'foldsim-narrow-widths{{model={m}}}' for m in models)
        same = ','.join(f'foldsim-same-model{{model={m} with={narrowed}}}' for m in models)
        bind = ','.join(f'foldsim-bind-sizes{{model={m} value={at(pt, follows[m])}}}' for m in models)

        def fit(outputs):
            steps = []
            for m in models:
                there = renames(m, pt)
                out_ = sorted(set(left.get((m, pt), ())) | absent.get((m, pt), set()))
                names = ','.join(f'{b}={n}' for b, n in there.items() if b not in out_)
                steps.append(f'foldsim-fit-ports{{model={m} with={ref}' + (f' ports={names}' if names else '')
                             + (f' left={",".join(out_)}' if out_ else '')
                             + (' outputs' if outputs else '') + '}')
            return ','.join(steps)
        found = set()
        # (An absent input's readers are gated off by the bound value: folded
        # away before fit-ports asks that nothing reads it.)
        for m in models:
            renames(m, pt)
        gated = 'canonicalize,' if any(absent.get((m, pt)) for m in models) else ''
        steps = (f'{bind},' + (tie + ',' if tie else '')
                 + f'{gated}{fit(False)},canonicalize,{fit(True)},canonicalize,{narrow},{NORMAL}')
        err = (opt(foldsim_opt, path(pt), (tie + ',' if tie else '') + NORMAL, ref)
               or opt(foldsim_opt, ref, f'{pack}{narrow},{NORMAL}', narrowed)
               or formed(foldsim_opt, ref, narrowed, models, os.path.join(d, 'form'), pack, found)
               or opt(foldsim_opt, sized, f'{steps},{same}', bound_, found))
        if err and widths and 'foldsim-same-model' in err[0] and not opt(foldsim_opt, sized, steps, bound_):
            # (--runtime-widths: two forms of one function, as the
            # canonicalizer left them: the same check by what the two compute,
            # as size() has it.)
            import foldscout_function
            # (Only the models whose text differs: each model's text compared
            # alone, the bound models written by the run above.)
            texts = list(foldscout_jobs.ordered(
                lambda m: opt(foldsim_opt, bound_, f'foldsim-same-model{{model={m} with={narrowed}}}',
                              os.devnull), models))
            differ = [m for m, e in zip(models, texts) if e]
            differs = foldscout_function.same_function(foldsim_opt, bound_, narrowed, differ,
                                                       os.path.join(d, 'function'), conditions=found)
            if not differs:
                return [], found, True
            err = by_function_first(err, differs)
        return err, found, False

    while True:
        m, err = make({})
        if err:
            p = follows[m]
            where = re.search(rf'{p}=(\d+): ', err[0])
            bad = int(where.group(1)) if where and int(where.group(1)) in held[p] \
                and int(where.group(1)) != hi[p] else None
            why = re.sub(r"^foldsim-generalize-sizes: '[^']*' is not the same logic at every \w+: ", '', err[0])
            if bad is None or len(held[p]) < 3:
                again = selected(f'{m}: {why}')
                if again is not None:
                    return again
                log(f'{m}: {why}')
                report['problems'].append(f'{m}: {why}')
                for note in state_notes(canonical_[top], {pt: canonical_[pt] for pt in combinations if pt != top},
                                        counted):
                    log(note)
                finish(f'{act}: {m} is not the same logic at every {p}')
            refused[(p, bad)] = [f'{m} is not the same logic: {why}']
            log(f'{p}={bad}: {m} is not the same logic as at {p}={hi[p]}:')
            log('   ', why)
            held[p].remove(bad)
            other[p].append(bad)
            continue
        break
    rounds = [0]

    def check_all():
        failed, done, ran[0] = {}, 0, 0
        pts = [pt for pt in combinations if all(at(pt, p) in held[p] for p in hi)]
        with ahead(pts):
            for pt in pts:
                err = check(pt)
                done += 1
                if err:
                    failed[pt] = err
                    # (FOLDSCOUT_DEBUG: each round's failures in full, and the
                    # point's check files kept: a later round overwrites them.)
                    debug(f'check round {rounds[0]}: {point_name(pt)[1]}: ' + ' | '.join(err[:8]))
                    if os.environ.get('FOLDSCOUT_DEBUG'):
                        d = os.path.dirname(path(pt))
                        keep = os.path.join(d, f'round{rounds[0]}')
                        os.makedirs(keep, exist_ok=True)
                        for f in ('tied.mlir', 'narrowed.mlir', 'bound.mlir', 'bound.mlir.args',
                                  'narrowed.mlir.args', 'tied.mlir.args'):
                            if os.path.exists(os.path.join(d, f)):
                                shutil.copy(os.path.join(d, f), keep)
                        if not os.path.exists(sized + f'.round{rounds[0]}'):
                            shutil.copy(sized, sized + f'.round{rounds[0]}')
        rounds[0] += 1
        if models and ran[0] < done:
            log(f'{", ".join(models)}: {done} combinations checked, {ran[0]} of them by '
                'running the check (the others the same models\' text as one of those)')
        return failed
    failed = check_all()
    # A mix of parameters: a model whose check fails where parameters besides
    # its key are off their largest follows them too (nothing along either's
    # own values showed it: a term that is there only where both are small).
    # Its key is then those together, and everything is checked again: what
    # holds was checked at every combination with the keys it is built with.
    for _ in range(len(params) if mix else 0):
        wider = {}

        def names(err):
            return [m for m in models if any(f"'{m}'" in line or f'@{m}' in line for line in err)] or models
        for pt, err in failed.items():
            off = {q for q, v in pt if v != hi[q]}
            for m in names(err):
                if not off <= set(keys[follows[m]]):
                    # (Where the model fails as well at the same values of its
                    # key with the other parameters at their largest, the
                    # failure is its key's own: the mix does not make it, and
                    # a joint key would not mend it.)
                    alone = tuple((q, v if q in keys[follows[m]] else hi[q]) for q, v in pt)
                    if alone in failed and m in names(failed[alone]):
                        continue
                    wider.setdefault(m, set(keys[follows[m]])).update(off)
        if not wider:
            break
        for m, names_ in wider.items():
            log(f'{m}: not the model of its {follows[m]} alone at '
                + '; '.join(point_name(pt)[1] for pt in list(failed)[:4])
                + f': its logic follows {", ".join(q for q in single if q in names_)} together')
            follows[m] = joint(names_)
            held.setdefault(follows[m], list(values[follows[m]]))
            ones.setdefault(follows[m], [])
            other.setdefault(follows[m], [])
        m, err = make({})
        if err:
            log(f'{m}: {err[0]}')
            report['problems'].append(f'{m}: {err[0]}')
            finish(f'{act}: {m} is not the same logic at every combination of {follows[m]}')
        failed = check_all()
    for pt, err in failed.items():
        log(f'{point_name(pt)[1]}: refused: the generalized models are not the design\'s:')
        for line in err[:8]:
            log('   ', line)
    failed = {point_name(pt)[1]: err for pt, err in failed.items()}
    # A value whose elaboration is not the same logic (the import folded it
    # another way) may still be the generalized model at some constants: the
    # ones the other values suggest are tried, and the value is held if the
    # same check passes at every point of it.
    extra = {}
    for p in hi:
        for v in sorted(other[p]):
            mine = [m for m in models if follows[m] == p]
            if p not in index:
                # (A joint key's values are numbers of combinations: nothing
                # to suggest constants from.)
                log(f'{p}={v}: refused (a combination, not a value: no constants suggested for it)')
                continue
            tables = {m: json.load(open(os.path.join(scout, f'sizes_{m}.json')))['inputs'] for m in mine}
            trial = {m: {i['name']: suggest({u: int(i['values'][str(u)]) for u in held[p]}, v, i['role'],
                                            i['bits']) for i in tables[m]} for m in mine}
            # (A point checked by what it computes: where the others suggest
            # nothing, the largest value's number, which the check then
            # decides.)
            if any(at(pt, p) == v for pt in one_pts):
                for m in mine:
                    for i in tables[m]:
                        if trial[m][i['name']] is None:
                            trial[m][i['name']] = int(i['values'][str(hi[p])])
            # A flag that selects among the values' shapes (select) follows no
            # formula: at a value held out, the flags are those of one of the
            # values listed -- its logic there is that value's --, each tried
            # in turn, the nearest value first, and kept where the check
            # passes. (Its other numbers: what the others suggest, else that
            # value's.)
            flags = any(i['role'] == 'select' for m in mine for i in tables[m])
            trials = []
            if not any(n is None for t in trial.values() for n in t.values()):
                trials.append(trial)
            for u in sorted(held[p], key=lambda u: (abs(u - v), u)) if flags or not trials else []:
                like = {m: {i['name']: int(i['values'][str(u)]) if i['role'] == 'select'
                            or trial[m][i['name']] is None else trial[m][i['name']] for i in tables[m]}
                        for m in mine}
                if like not in trials:
                    trials.append(like)
            if not trials:
                log(f'{p}={v}: refused (the other values suggest no constants for it)')
                continue
            one_before, ones_before = set(one_pts), list(ones[p])
            for trial in trials:
                now = {**extra, p: {**extra.get(p, {}), v: trial}}
                _, err = make(now)
                # (Up to the first refusal: the checks started beyond it are stopped.)
                with ahead([] if err else [pt for pt in combinations if at(pt, p) == v
                                           and all(at(pt, q) in held[q] for q in hi if q != p)]):
                    for pt in combinations:
                        if at(pt, p) == v and not err and all(at(pt, q) in held[q] for q in hi if q != p):
                            err = check(pt)
                            if err and check_one:
                                # (Not the generalized model by its text -- another
                                # implementation of the same function: by what it
                                # computes, the models bound at v.)
                                bound1 = os.path.join(scout, point_name(pt)[0] + '_bound.mlir')
                                e2 = opt(foldsim_opt, sized, ','.join(
                                    f'foldsim-bind-sizes{{model={m} value={at(pt, follows[m])}}}'
                                    for m in models) + f',{NORMAL}', bound1)
                                if not e2:
                                    bmods = parse_modules(open(bound1).read())
                                    e2 = check_one(pt, {m: bmods[m] for m in models if m in bmods})
                                if not e2:
                                    err = []
                                    one_pts.add(pt)
                                    ones[p] = sorted(set(ones[p]) | {v})
                for pt in sorted(one_pts):
                    if at(pt, p) == v and not err:
                        bound1 = os.path.join(scout, point_name(pt)[0] + '_bound.mlir')
                        err = opt(foldsim_opt, sized, ','.join(
                            f'foldsim-bind-sizes{{model={m} value={at(pt, follows[m])}}}'
                            for m in models) + f',{NORMAL}', bound1)
                        if not err:
                            bmods = parse_modules(open(bound1).read())
                            err = check_one(pt, {m: bmods[m] for m in models if m in bmods})
                if not err:
                    break
                one_pts.intersection_update(one_before)
                ones[p] = list(ones_before)
            if err:
                refused[(p, v)] += ['nor the generalized model at the constants the other values suggest: '
                                    + err[-1]]
                log(f'{p}={v}: refused: nor is it the generalized model at the constants the other values '
                    f'suggest ({err[-1]})')
                make(extra)
                continue
            extra = now
            del refused[(p, v)]
            held[p] = sorted(held[p] + [v])
            log(f'{p}={v}: held: the generalized model at the constants the other values suggest is '
                f'the design\'s at {p}={v}')
    # What moves, and what was checked.
    for m in models:
        j = json.load(open(os.path.join(scout, f'sizes_{m}.json')))
        p = follows[m]
        report['sizes']['models'].append(dict(model=m, param=p, inputs=j['inputs'], moved=j['moved'],
                                              masks=j['masks'], shifts=j['shifts']))
        for i in j['inputs']:
            log(f'{m}: {i["role"]} {i["name"]} ({i["bits"]} bits): '
                + ', '.join(f'{v}: {i["values"][str(v)]}' for v in held[p]))
        for x in j['moved']:
            if 'register' in x:
                log(f'{m}: register {x["register"]}: '
                    + ', '.join(f'{v}: {x["bits"][v]} bits' for v in sorted(x['bits'], key=int)))
            else:
                log(f'{m}: memory {x["memory"]}: '
                    + ', '.join(f'{v}: {x["depth"][v]} x {x["bits"][v]}' for v in sorted(x['depth'], key=int)))
    for pt in combinations:
        where = point_name(pt)[1]
        if where in failed or any(at(pt, p) not in held[p] for p in hi):
            continue
        index_ = dict(pt)
        what = ', '.join(f'{c["module"]} x{c["count"][str(index_[c["param"]])]}' for c in counted)
        log((f'{where} ({what}): the wiring as the counts keep it' if counted else
             f'{where}: the wiring the largest design\'s')
            + (f'; {", ".join(models)} with the constants of the value bound: the design\'s' if models else '')
            + (' (by what it computes: foldsim-equiv)' if pt in functional else ''))
        for c in sorted(conditions.get(pt, ())):
            log(f'    on a condition not checked: {c} (undefined in the design)')
    # The simulator's inputs: a parameter that constants follow is one input,
    # which lists them and the counts that follow it.
    keyed = {}
    for p, h in list(hi.items()):
        mine = [m for m in report['sizes']['models'] if m['param'] == p and m['inputs']]
        # (A count given as a list is bound a listed value too, beside other
        # parameters as alone: param_<NAME> lists its counts.)
        listed_count = p in getattr(a, 'listed', {}) and any(c['param'] == p for c in counted)
        if mine or any(tie_of[k] == p for k in ties) or p in map_of.values() or listed_count:
            # (The keys in the order the generalization lists them.)
            keyed[p] = [h] + [v for v in values[p] if v != h and v not in extra.get(p, {}) and v in held[p]] \
                + sorted(extra.get(p, {}))
            report['sizes']['ports'].append(dict(name=f'param_{p}', bits=max(1, h.bit_length()),
                                                 value={str(v): v for v in sorted(held[p])}))
            if p not in index:
                # (A joint key: the combination of its parameters at each number.)
                report['sizes']['ports'][-1].update(
                    params=list(keys[p]), combinations={str(k): dict(zip(keys[p], c))
                                                        for c, k in number[p].items()})
    for c in report['counted']:
        if c['param'] in keyed:
            c['port'] = f'param_{c["param"]}'
    for k in ties:
        p = tie_of[k]
        report['sizes']['tied'].append(dict(model=k[0], input=k[1], bits=tied[top][k][1], param=p,
                                            values={str(at(pt, p)): tied[pt][k][0] for pt in axis[p]}))
    for k in maps:
        p = map_of[k]
        report['sizes']['mapped'].append(dict(
            model=k[0], input=k[1], param=p,
            values={str(c): {str(v): rows[k][v].get(c, c) for v in sorted(rows[k])}
                    for c in sorted(set(there[top][k].values()))}))
    if mix:
        # (The points checked: every one elaborated whose keys' values hold,
        # and those held by what they compute, one lane.)
        report['checked'] = [dict(pt) for pt in list(combinations) + sorted(set(one_pts) - set(combinations))
                             if all(at(pt, p) in held[p] or at(pt, p) in extra.get(p, {}) for p in hi)]
    else:
        # (And the points held by what they compute: one lane.)
        report['checked'] = [dict(pt) for pt in sorted(set(combinations) | set(one_pts))
                             if all(at(pt, p) in held[p] for p in hi)]
    report.update(exact=not failed and not refused, differences=failed,
                  refused={f'{p}={v}': d for (p, v), d in refused.items()},
                  suggested={p: sorted(extra[p]) for p in extra},
                  conditions={point_name(pt)[1]: sorted(c) for pt, c in conditions.items() if c})
    def said(p, v):
        """A key's value, for a message: a joint key's as its parameters'."""
        if p in index:
            return f'{p}={v}'
        return '(' + ' '.join(f'{q}={x}' for c, k in number[p].items() if k == v for q, x in zip(keys[p], c)) + ')'
    if failed or refused:
        bad = list(failed) + [said(p, v) for p, v in refused if not any(f'{p}={v}' in w for w in failed)]
        again = selected(f'{of}: refused at {"; ".join(bad)}')
        if again is not None:
            return again
        if mix and a.restrict and not failed:
            # (--restrict: the simulator of the combinations that hold; a
            # key's value refused is not listed on its input.)
            log(f'{of}: refused at {"; ".join(bad)}; --restrict: the simulator of the '
                f'{len(report["checked"])} combinations that hold')
            report.update(exact=True, restricted=bad)
        else:
            if counted:
                served_apart(a, rest, params, given[0], bad)
            finish((f'{act} with sizes at {"; ".join(bad)}' if counted else f'{act} at {"; ".join(bad)}')
                   + (' (--restrict: the simulator of the combinations that hold)' if mix and not failed else ''))
    finish(None)
    if a.check_only:
        return True
    cmd = [a.foldsim, *rest, '--static', '--out', a.out]
    # (A joint key is no macro of the design's: defined at its number, which
    # the driver's own check of a size asks for, and read by nothing.)
    for p in hi:
        if p not in index and any(follows[m] == p for m in models):
            cmd += ['--define', f'{p}={hi[p]}']
    for p, _, h in params:
        cmd += ['--define', f'{p}={h}']
    if nested and '--nest' not in rest:
        cmd.append('--nest')
    if mix:
        cmd += mix['build']
    # (Models checked together are built together: one count.)
    done = [c for g in lockstep for c in g[1:]] if together else []
    joined = lambda c: '+'.join(g['model'] for g in next((g for g in lockstep if g[0] is c), [c])) \
        if together else c['model']
    if counted:
        cmd += ['--runtime-counts', ','.join(
            f'{joined(c)}:{c["least"]}' + (f'=param_{c["param"]}@' + '/'.join(
                f'{v}={c["count"][str(v)]}' for v in keyed[c['param']]) if c['param'] in keyed else '')
            for c in counted if not any(c is d for d in done))]
    if getattr(a, 'count_schedules', '') and counted:
        mine = [c for c in counted if not any(c is d for d in done)]
        if len(mine) != 1 or mine[0]['param'] not in keyed:
            sys.exit('foldscout: --count-schedules: one count, of a parameter given as a list of values '
                     f'({len(mine)} counts here): no simulator built')
        p = mine[0]['param']
        cmd += count_schedules(a, p, {v: mine[0]['count'][str(v)] for v in keyed[p]},
                               {key: {k: c[names.index(p)] for c, k in number[key].items()}
                                for key, names in keys.items() if len(names) > 1 and p in names})
    if models:
        specs = []
        for p in hi:
            mine = [m for m in models if follows[m] == p]
            if mine:
                variants = ','.join(f'{at(pt, p)}={path(pt)}' for pt in axis[p]
                                    if pt != top and at(pt, p) not in extra.get(p, {}) and at(pt, p) in held[p])
                specs.append(f'{"+".join(mine)}:{p}={hi[p]}:{variants}')
        # (Every point was checked above on these models, and the models
        # built are compared with them below: the driver's own check of each
        # value would be the same check again.)
        cmd += ['--runtime-sizes', ';'.join(specs), '--runtime-sizes-shown'] + (['--runtime-widths'] if widths else [])
        # (A value held without its models, too: the driver's own check of it
        # brings the model to the ports of the design it elaborates there.)
        # (`!`: an output to an instance the count leaves out there, paired
        # with the last instance's kept; not a port of that design.)
        names_ = [f'{m}:{at(pt, follows[m])}:{b}={n}' + '!' * (b in left.get((m, pt), ()))
                  for m in models for pt in axis[follows[m]]
                  if pt != top and pt not in one_pts and at(pt, follows[m]) in held[follows[m]]
                  for b, n in renames(m, pt).items()]
        # (A port absent at a value: its name alone.)
        names_ += [f'{m}:{at(pt, follows[m])}:{b}'
                   for m in models for pt in axis[follows[m]]
                   if pt != top and pt not in one_pts and at(pt, follows[m]) in held[follows[m]]
                   for b in sorted(absent.get((m, pt), ()))]
        if names_:
            cmd += ['--runtime-sizes-ports', ','.join(names_)]
        wider = widest_ports()
        if wider:
            cmd += ['--runtime-sizes-widen', ','.join(f'{m}:{n}={b}' for m, n, b in wider)]
        more = [f'{m}:{v}:{i}={n}' for p in extra for v in sorted(extra[p]) for m in models
                if follows[m] == p for i, n in extra[p][v][m].items()]
        if more:
            cmd += ['--runtime-sizes-extra', ','.join(more)]
        if any(ones.values()):
            cmd += ['--runtime-sizes-checked', ','.join(str(v) for p in ones for v in ones[p])]
    if ties:
        cmd += ['--runtime-inputs', ','.join(
            f'{m}:{i}=param_{tie_of[(m, i)]}@' + '/'.join(
                f'{v}=%d' % next(tied[pt][(m, i)][0] for pt in axis[tie_of[(m, i)]]
                                 if at(pt, tie_of[(m, i)]) == v) for v in keyed[tie_of[(m, i)]])
            for m, i in ties)]
    steps = []
    if maps:
        entries = [(k, f'param_{map_of[k]}', [f'{c}@' + '/'.join(
            f'{v}={rows[k].get(v, {}).get(c, c)}' for v in keyed[map_of[k]])
            for c in sorted(set(there[top][k].values()))]) for k in maps]
        cmd += ['--runtime-instance-inputs', ','.join(f'{m}:{i}={port}:{row}' for (m, i), port, table in entries
                                                      for row in table)]
        steps = [f'foldsim-map-input{{model={m} input={i} port={port} values={",".join(table)}}}'
                 for (m, i), port, table in entries]
    cmd = long_arguments(cmd, scout)
    log('+', ' '.join(cmd))
    rc = subprocess.run(cmd).returncode
    # The simulator was built from <out>/models.mlir: the models checked
    # (those with a mapped input, with the same map). (Both in one normal
    # form: the build's last passes -- an enable's selector tied to its
    # input -- may leave a form the canonicalizer rewrites.)
    # The models checked are the one-hot ones (generalized with
    # indexed-reads=false); the simulator is built with their reads by a
    # run-time index made indexed selects: those shown the same models first
    # (foldscout_function.indexed_reads), then the simulator's.
    indexed_ = [os.path.join(scout, 'sized_indexed.mlir')]

    def indexed_checked():
        import foldscout_function
        differs = foldscout_function.indexed_reads(foldsim_opt, sized, models, indexed_[0],
                                                   os.path.join(scout, 'indexed'))
        if differs:
            return ['the models with indexed selects are not the models checked: ' + differs[0]]
        log(f'{", ".join(models)}: reads by a run-time index made indexed selects: the models checked')
        return []
    built = os.path.join(a.out, 'models.mlir')
    checked = models + [m for m, _ in maps if m not in models]
    mapped = os.path.join(scout, 'mapped.mlir')
    # (State no output observes is taken out of both, as above.)
    err = [] if rc or not checked else (indexed_checked()
        or opt(foldsim_opt, indexed_[0], ','.join(steps + [DEAD, NORMAL]), mapped)
        or opt(foldsim_opt, built, ','.join([DEAD, NORMAL] + [
            f'foldsim-same-model{{model={m} with={mapped}}}' for m in checked]), os.devnull))
    if err:
        for f in ('foldsim_sim.sv', 'foldsim_sim.mlir'):
            if os.path.exists(os.path.join(a.out, f)):
                os.remove(os.path.join(a.out, f))
        sys.exit('foldscout: the simulator was not built from the models checked (removed): ' + err[0])
    sys.exit(rc)


def count_with_enable(a, rest, params, values, flip, points):
    """Counts of the parameters besides `flip`, `flip` an enable: one
    simulator. This tool runs again on the counts alone, every design it
    elaborates united over the flip's values (--runtime-enables, each value's
    flat design at the same counts, elaborated here: the driver checks every
    value there); so the counts, and the models that follow them, are checked
    on the united design, which is what is built: at (n, v) the design is
    the united one at n with v selected (the enable check at n), and the
    united one at n is the most's as the counts keep it (the count check)."""
    hi = max(values[flip])
    scout = os.path.abspath(os.path.join(a.out, 'scout'))
    # Each value's flat design, at the counts the driver elaborates ({NAME}: its --define of NAME).
    def flat(v):
        pt = tuple((p, v if p == flip else '{%s}' % p) for p, _, _ in params)
        return os.path.join(scout, point_name(pt)[0], 'flat.mlir')
    spec = f'{flip}={hi}:' + ','.join(f'{v}={flat(v)}' for v in values[flip] if v != hi)
    me = os.path.realpath(__file__)
    cmd = [sys.executable, me, *(['--check-only'] if a.check_only else []), '--out', a.out,
               *(['--count-schedules', a.count_schedules] if getattr(a, 'count_schedules', '') else []), '--foldsim', a.foldsim,
           '--values', a.values, '--jobs', str(a.jobs),
           *(['--runtime-widths'] if getattr(a, 'runtime_widths', False) else []),
           *(['--restrict'] if getattr(a, 'restrict', False) else []),
           *(x for p, lo, h in params if p != flip for x in ('--param', f'{p}=' + ','.join(map(str, values[p])))),
           *(x for p, lo, h in params if p != flip and p not in getattr(a, 'listed', {})
             for x in ('--range-values', p)),
           *rest, '--define', f'{flip}={hi}', '--alternative-of', flip, '--runtime-enables', spec]
    log(f'{flip} = {",".join(map(str, values[flip]))}: an enable beside the counts of '
        f'{", ".join(p for p, _, _ in params if p != flip)} ({flip_reason(flips(a.out, points))}): the counts '
        'checked on the design united over its values at each count')
    log('+', ' '.join(cmd))
    r = subprocess.run(cmd)
    report = os.path.join(a.out, 'foldscout.json')
    if os.path.exists(report):
        rep = json.load(open(report))
        rep['enable'] = dict(param=flip, values=values[flip], port=f'param_{flip}',
                             ports=[dict(name=f'param_{flip}', value={str(v): v for v in values[flip]})])
        with open(report, 'w') as f:
            json.dump(rep, f, indent=1)
            f.write('\n')
    if r.returncode:
        sys.exit(f'foldscout: {flip} beside the counts: no simulator built')


# ---------------------------------------------------------------------------
# A mix of parameters of several kinds in one simulator (main's `mix`).


def grid_lines(points, k):
    """The lines of `points` along their k-th parameter: the points that
    are the same everywhere else, where there are two or more."""
    by = collections.OrderedDict()
    for pt in points:
        by.setdefault(pt[:k] + pt[k + 1:], []).append(pt)
    return [line for line in by.values() if len(line) > 1]


def sampled_points(params, values):
    """A sample of the combinations of `values`, for more of them than are
    elaborated: every parameter's values with the others at their largest,
    every two parameters' combinations with the others at their largest,
    and every parameter at its least."""
    names = [p for p, _, _ in params]
    most = [h for _, _, h in params]
    pts = []
    for i in range(len(names)):
        for j in range(i, len(names)):
            for vi in values[names[i]]:
                for vj in (values[names[j]] if j != i else [None]):
                    pt = list(most)
                    pt[i] = vi
                    if j != i:
                        pt[j] = vj
                    pts.append(tuple(zip(names, pt)))
    pts.append(tuple((p, min(values[p])) for p in names))
    return list(dict.fromkeys(pts))


def elaborate(a, rest, points, texts):
    """The design's netlists and models at each of `points` not in `texts`
    yet, into it (--jobs at a time)."""
    todo = [pt for pt in points if pt not in texts]
    if a.jobs > 1 and len(todo) > 1:
        import concurrent.futures
        with concurrent.futures.ThreadPoolExecutor(a.jobs) as pool:
            for pt, text in zip(todo, pool.map(lambda pt: models_at(a.foldsim, rest, a.out, pt), todo)):
                texts[pt] = text
    else:
        for pt in todo:
            texts[pt] = models_at(a.foldsim, rest, a.out, pt)


def alternatives_at(driver, rest, out, point):
    """Beside an enable (this run's --runtime-enables, whose files name the
    points of the run that gave it: <scout>/<point>/flat.mlir, {NAME} this
    point's value of NAME): each value's design at `point`, elaborated here
    where it is not there yet -- as that run elaborates a point, without
    the enable's options and its parameters' definitions."""
    k = rest.index('--runtime-enables')
    name, files = rest[k + 1].split(':', 1)
    parts = name.split('=')[0].split('__')
    at = dict(point)
    plain, skip = [], 0
    for i, x in enumerate(rest):
        if skip:
            skip -= 1
        elif x in ('--runtime-enables', '--alternative-of') or \
                (x == '--define' and rest[i + 1].split('=')[0] in parts):
            skip = 1
        else:
            plain.append(x)
    for entry in files.split(','):
        f = re.sub(r'\{(\w+)\}', lambda n: str(at.get(n.group(1), n.group(0))), entry.split('=', 1)[1])
        where = os.path.basename(os.path.dirname(f))
        if os.path.exists(f) or '{' in f or os.path.basename(os.path.dirname(os.path.dirname(f))) != 'scout':
            continue
        other = tuple((piece.rsplit('_', 1)[0], int(piece.rsplit('_', 1)[1])) for piece in where.split('.'))
        models_at(driver, plain, os.path.dirname(os.path.dirname(os.path.dirname(f))), other)


def flip_groups(a, params, points):
    """Which of `params` flip a generate condition somewhere on the
    elaborated `points` (an RTL module elaborated at some of a parameter's
    values only, the other parameters the same), and no count: every
    instance count that moves along it is of a module absent at some value
    (flips() and main's rule for one parameter, on every line). And what a
    flip depends on: the other parameters along whose values it is there
    at some and not at others (no module elaborated at some of its values
    only). Which modules it puts there or leaves out may follow the others.
    Returns (the flipping parameters, {parameter: those it depends on},
    {parameter: {the others' values: {module: its values where there}}})."""
    names = [p for p, _, _ in params]
    mods = {pt: rtl_modules(os.path.join(a.out, 'scout', point_name(pt)[0], 'design.mlir')) for pt in points}
    held = {pt: {(h, m): len(ns) for h, by in holders(parse_modules(
        open(os.path.join(a.out, 'scout', point_name(pt)[0], 'models.mlir')).read())).items()
        for m, ns in by.items()} for pt in points}
    flipping, depends, forms = [], {}, {}
    for k, p in enumerate(names):
        sig, count = {}, False
        for line in grid_lines(points, k):
            every = set.union(*(mods[pt] for pt in line))
            some = {m: tuple(pt[k][1] for pt in line if m in mods[pt]) for m in sorted(every)
                    if not all(m in mods[pt] for pt in line)}
            # (--runtime-widths: a module of logic alone is its model's logic: unit_flips.)
            units = unit_flips(a, {m: [pt for pt in line if m in mods[pt]] for m in some})
            some = {m: vs for m, vs in some.items() if m in units}
            sig[line[0][:k] + line[0][k + 1:]] = some
            keys = {key for pt in line for key in held[pt]}
            count |= any(len({held[pt].get(key, 0) for pt in line}) > 1
                         and all(held[pt].get(key, 0) for pt in line) for key in keys)
        if not any(sig.values()) or count:
            continue
        flipping.append(p)
        forms[p] = sig
        others = [q for q in names if q != p]
        # (There at some of another's values and not at others. Where it is
        # there at every one, the modules it puts there may still follow the
        # other -- a unit of another form at another size, a helper module
        # some sizes alone instantiate: an enable all the same, united at
        # each combination and checked there.)
        dep = [others[j] for j in range(len(others))
               if any(len({bool(sig[pt]) for pt in line}) > 1
                      for line in grid_lines(list(sig), j))]
        if dep:
            depends[p] = dep
    return flipping, depends, forms


def served_apart(a, rest, params, values, failed):
    """A count given as a list, refused at some listed values only (`failed`:
    the points' names): those values' designs as alternatives of the design
    (foldsim --runtime-enables on a key <NAME>_ALT, 0 the counted design),
    the count checked and built over the other listed values, each
    alternative checked against its own design (foldsim-bind-alternative):
    a value whose generate branch differs structurally (one requester, no
    arbiter) is served by structure, with no formula. Runs this tool again
    and exits with it; returns where it does not apply."""
    # (Beside an enable of one parameter: one enable of its values and the
    # alternatives together, below. A run that is itself an alternative's: no.)
    enable = None
    if '--runtime-enables' in rest:
        m = re.fullmatch(r'(\w+)=(\d+):(\d+=[^,]+(?:,\d+=[^,]+)*)', rest[rest.index('--runtime-enables') + 1])
        if not m or '__' in m.group(1) or rest.count('--runtime-enables') > 1:
            return
        enable = (m.group(1), int(m.group(2)), dict((int(v), f) for v, f in
                                                    (x.split('=', 1) for x in m.group(3).split(','))))
    elif '--alternative-of' in rest:
        return
    # (Each refusal's values of the parameters; one of a joint key is told
    # again by the run below, which checks everything anew.)
    names_ = {q for q, _, _ in params}
    pts = [d for d in ({q: v for q, v in re.findall(r'\b(\w+)=(-?\d+)', name) if q in names_}
                       for name in failed) if d]
    if not pts:
        return
    # (A value refused by itself, every combination with it: the refusals of
    # combinations beside it may follow from it, and are told again below.)
    if any(len(d) == 1 for d in pts):
        pts = [d for d in pts if len(d) == 1]
    for p, lo, hi in params:
        vs = getattr(a, 'listed', {}).get(p)
        if not vs or not all(p in pt for pt in pts):
            continue
        out_ = sorted({int(pt[p]) for pt in pts})
        held = [v for v in vs if v not in out_]
        if len(held) < 2 or max(vs) in out_:
            continue
        key = f'{p}_ALT'
        if enable and enable[0] == key:
            # (A run that already serves values of this parameter apart:
            # another value served apart would be a second key over the same
            # values, its combinations not the design's. Refused as it is.)
            log(f'{p} = {",".join(map(str, out_))}: refused within the count that serves other values '
                f'of {p} apart already (one set of values served apart a count: not supported)')
            return
        others = [(q, l, h) for q, l, h in params if q != p]
        scout = os.path.abspath(os.path.join(a.out, 'scout'))
        def flat(v):
            pt = tuple((q, v if q == p else '{%s}' % q) for q, _, _ in params)
            return os.path.join(scout, point_name(pt)[0], 'flat.mlir')
        keys = {v: k + 1 for k, v in enumerate(out_)}
        spec = f'{key}=0:' + ','.join(f'{keys[v]}={flat(v)}' for v in out_)
        alts = dict(param=p, key=key, port=f'param_{key}', values={str(v): keys[v] for v in out_},
                    least=min(held))
        rest_ = list(rest)
        if enable:
            # One enable of the enable's values and the alternatives: its
            # combinations numbered, this run's (the enable's own value, the
            # count) first; an alternative's design at each enable value the
            # one elaborated there ({NAME}: the others' values at the run's).
            x, xhi, files = enable
            def at(xv, v):
                f = files[xv] if xv != xhi else next(iter(files.values()))
                if xv == xhi:
                    x0 = next(iter(files))
                    d, base = os.path.split(os.path.dirname(f))
                    f = os.path.join(d, re.sub(rf'(^|\.){x}_{x0}(?=\.|$)', rf'\g<1>{x}_{xhi}', base),
                                     os.path.basename(f))
                return f.replace('{%s}' % p, str(v))
            combos = [(xhi, 0)] + [(xv, 0) for xv in sorted(files)] + \
                     [(xv, keys[v]) for xv in [xhi] + sorted(files) for v in out_]
            number = {c: k for k, c in enumerate(combos)}
            joint = f'{x}__{key}'
            spec = f'{joint}=0:' + ','.join(
                f'{number[(xv, k)]}=' + (files[xv] if k == 0 else at(xv, next(v for v in out_ if keys[v] == k)))
                for xv, k in combos[1:])
            i = rest_.index('--runtime-enables')
            del rest_[i:i + 2]
            # (The enable's own union at the largest count, which this run
            # was told to follow, is not the joint key's: an alternative's
            # modules are united or split there too. The run below makes its
            # own at its largest count and follows that.)
            if '--runtime-enables-follow' in rest_:
                i = rest_.index('--runtime-enables-follow')
                del rest_[i:i + 2]
            if '--alternative-of' in rest_:
                i = rest_.index('--alternative-of')
                rest_[i + 1] = joint
            alts.update(joint=joint, enable=x, combinations={str(n): [xv, k] for (xv, k), n in number.items()})
            fixed = [n for (xv, k), n in number.items() if k]
        else:
            fixed = list(keys.values())
        # (Under FOLDSCOUT_MULTISCHED an alternative's own schedule takes no count.)
        rest_ += ['--enable-fixed', ','.join(map(str, fixed))]
        me = os.path.realpath(__file__)
        cmd = [sys.executable, me, *(['--check-only'] if a.check_only else []), '--out', a.out,
               *(['--count-schedules', a.count_schedules] if getattr(a, 'count_schedules', '') else []),
               '--foldsim', a.foldsim, '--jobs', str(a.jobs),
               *(['--runtime-widths'] if getattr(a, 'runtime_widths', False) else []),
               '--param', f'{p}=' + ','.join(map(str, held)),
               *(x for q, l, h in others
                 for x in ('--param', f'{q}=' + (','.join(map(str, values[q])) if q in a.listed else f'{l}..{h}'))),
               *rest_, '--define', f'{key}=0', '--runtime-enables', spec]
        log(f'{p} = {",".join(map(str, out_))}: refused as counts of the others\' design; each its own design, '
            f'an alternative selected at run time ({key}: ' + ', '.join(f'{v}: {keys[v]}' for v in out_)
            + f'), the count over {p} = {",".join(map(str, held))}')
        log('+', ' '.join(cmd))
        r = subprocess.run(cmd, env=dict(os.environ, FOLDSCOUT_ALTERNATIVES=json.dumps(alts)))
        sys.exit(r.returncode)


def enable_beside(a, rest, params, values, group, why):
    """The parameters `group` an enable (one, or several as one enable of
    their combinations) beside the others, of any kinds: one simulator.
    This tool runs again on the others alone, every design it elaborates
    united over the enable's values (--runtime-enables, each value's flat
    design at the same point: the driver checks every value there); so the
    others are checked on the united design, which is what is built: at
    (v, e) the design is the united one at v with e selected (the enable's
    check at v), and the united one at v is the simulator's at v (the
    others' checks). An enable is thus checked at every combination of the
    others that is elaborated, and whatever of it depends on them (another
    form of the unit at another size) is in the united design they are
    checked on."""
    names = [p for p, _, _ in params if p in group]
    single = len(names) == 1
    param = names[0] if single else '__'.join(names)
    combos = [()]
    for n in names:
        combos = [c + (v,) for c in combos for v in values[n]]
    key = {c: (c[0] if single else k) for k, c in enumerate(combos)}
    topc = tuple(max(values[n]) for n in names)
    hi = key[topc]
    scout = os.path.abspath(os.path.join(a.out, 'scout'))

    def flat(c):
        own = dict(zip(names, c))
        pt = tuple((p, own[p] if p in own else '{%s}' % p) for p, _, _ in params)
        return os.path.join(scout, point_name(pt)[0], 'flat.mlir')
    spec = f'{param}={hi}:' + ','.join(f'{key[c]}={flat(c)}' for c in combos if c != topc)
    me = os.path.realpath(__file__)
    cmd = [sys.executable, me, *(['--check-only'] if a.check_only else []), '--out', a.out,
               *(['--count-schedules', a.count_schedules] if getattr(a, 'count_schedules', '') else []), '--foldsim', a.foldsim,
           # (Every combination of the others, as here, unless a sample is taken; their values as here.)
           '--values', a.values if a.sampled else 'all', '--combinations', str(a.combinations),
           '--jobs', str(a.jobs), *(['--sampled'] if a.sampled else []),
           # (The others' own options: their widths as widths, a restricted grid.)
           *(['--runtime-widths'] if getattr(a, 'runtime_widths', False) else []),
           *(['--restrict'] if getattr(a, 'restrict', False) else []),
           *(x for p, lo, h in params if p not in group
             for x in ('--param', f'{p}=' + (','.join(map(str, values[p])) if len(values[p]) > 1 else f'{lo}..{h}'))),
           *(x for p, lo, h in params if p not in group and p not in getattr(a, 'listed', {})
             for x in ('--range-values', p)),
           *rest, *(x for n in names for x in ('--define', f'{n}={max(values[n])}')),
           '--alternative-of', param, '--runtime-enables', spec]
    log(f'{param} = {",".join(str(key[c]) for c in combos)}: an enable beside '
        f'{", ".join(p for p, _, _ in params if p not in group)} ({why}): they are checked on the design '
        'united over its values at each of their combinations')
    log('+', ' '.join(cmd))
    r = subprocess.run(cmd)
    report = os.path.join(a.out, 'foldscout.json')
    if os.path.exists(report):
        rep = json.load(open(report))
        rep['enable'] = dict(param=param, values=[key[c] for c in combos], port=f'param_{param}',
                             ports=[dict(name=f'param_{param}', value={str(key[c]): key[c] for c in combos})])
        if not single:
            rep['enable'].update(params=names, combinations={str(key[c]): dict(zip(names, c)) for c in combos})
        with open(report, 'w') as f:
            json.dump(rep, f, indent=1)
            f.write('\n')
    if r.returncode:
        sys.exit(f'foldscout: {param} beside {", ".join(p for p, _, _ in params if p not in group)}: '
                 'no simulator built')


def latency_grid(a, rest, params, points, top, texts):
    """The latencies among a mix of parameters: those along whose values
    (the others the same, at any values) a pipeline's stages or a reset
    chain's depth move. Every elaborated point is compared, with every
    pipeline's latency and every chain's depth taken out, with the point
    that has the latencies at their largest and the other parameters as
    they are there: the same, and the two differ only in stages of delay --
    shown at every combination, not along the latencies' own values alone.
    What is left to check of the others is then the points with the
    latencies at their largest. A pipeline's stages may follow several
    parameters (their sum): its input takes the stages at the combination,
    which the run matrix lists. None if no parameter is a latency; else
    the latencies, the pipelines and the chains that move with their stages
    at each point, and the build's options."""
    foldsim_opt = os.path.join(os.path.dirname(a.foldsim), 'foldsim-opt')
    names = [p for p, _, _ in params]
    got = {pt: collapsed_at(foldsim_opt, a.out, None, point_name(pt)[1], point_name(pt)[0]) for pt in points}
    table = lambda pt: json.dumps([sorted((list(k), list(v)) for k, v in got[pt].pipes.items()),
                                   sorted((list(k), list(v)) for k, v in got[pt].chains.items()),
                                   sorted((list(k), v) for k, v in got[pt].gates.items())])
    lat = [names[k] for k in range(len(names))
           if any(len({table(pt) for pt in line}) > 1 for line in grid_lines(points, k))]
    # (--runtime-widths: a size, whatever else it may look like -- a register
    # of N bits that shifts is a chain N deep by its text, as main has it for
    # one parameter. A latency there is a parameter along whose own values,
    # the others as they are, the designs differ in stages of delay alone;
    # one that moves more than that is left to the sizes' check, which holds
    # every combination or refuses it.)
    if lat and getattr(a, 'runtime_widths', False):
        def delays_alone(k):
            for line in grid_lines(points, k):
                ref = max(line, key=lambda pt: pt[k][1])
                for pt in line:
                    if pt != ref and (set(got[pt].pipes) != set(got[ref].pipes)
                                      or len(got[pt].chains) != len(got[ref].chains)
                                      or differences(parse_modules(got[ref].text), parse_modules(got[pt].text),
                                                     limit=1)):
                        return False
            return True
        sized = [p for p in lat if not delays_alone(names.index(p))]
        if sized:
            log(f'{", ".join(sized)}: more than stages of delay follow{"s" if len(sized) == 1 else ""} it '
                '(--runtime-widths): no latency, checked as a size')
            lat = [p for p in lat if p not in sized]
    if not lat:
        return None
    of = ', '.join(lat)
    up = lambda pt: tuple((p, h if p in lat else v) for (p, v), (_, _, h) in zip(pt, params))
    # (A sample of the combinations: the points it is compared with, too.)
    missing = list(dict.fromkeys(up(pt) for pt in points if up(pt) not in got))
    elaborate(a, rest, missing, texts)
    points += missing
    got.update({pt: collapsed_at(foldsim_opt, a.out, None, point_name(pt)[1], point_name(pt)[0]) for pt in missing})
    failed, problems = {}, []
    for pt in points:
        ref = up(pt)
        if ref == pt:
            continue
        diffs = differences(parse_modules(got[ref].text), parse_modules(got[pt].text))
        if set(got[pt].pipes) != set(got[ref].pipes):
            diffs.append(f'pipelines {sorted(set(got[pt].pipes) ^ set(got[ref].pipes))} at one of the two only')
        for key in sorted(set(got[pt].pipes) & set(got[ref].pipes)):
            if got[pt].pipes[key][2] != got[ref].pipes[key][2]:
                diffs.append(f'{key[0]} pipeline {key[1]}: {got[pt].pipes[key][2]} here, '
                             f'{got[ref].pipes[key][2]} at {point_name(ref)[1]}')
        if set(got[pt].chains) != set(got[ref].chains):
            diffs.append(f'{len(got[pt].chains)} chains, {len(got[ref].chains)} at {point_name(ref)[1]}')
        for key in sorted(set(got[pt].chains) & set(got[ref].chains)):
            if got[pt].chains[key][3] != got[ref].chains[key][3] or got[pt].chains[key][2] != got[ref].chains[key][2]:
                diffs.append(f'{key[0]} chain {key[1]} ends at {got[pt].chains[key][3]}, read '
                             f'{got[pt].chains[key][2]} from its end; at {point_name(ref)[1]} at '
                             f'{got[ref].chains[key][3]}, read {got[ref].chains[key][2]} from it')
        if diffs:
            failed[point_name(pt)[1]] = diffs
            log(f'{point_name(pt)[1]}: the design is not the one at {point_name(ref)[1]} less stages of delay:')
            for d in diffs[:12]:
                log('   ', d)
    log(f'{of}: at each of {len(points) - len(failed)} combinations the models are those with {of} at '
        f'{", ".join(str(dict(top)[p]) for p in lat)} but for stages of delay')
    # The pipelines and the chains are the largest point's at every point
    # (a pipeline is known by its number in its model).
    pipes, chains, gates = got[top].pipes, got[top].chains, got[top].gates
    for pt in points:
        if set(got[pt].pipes) != set(pipes) or set(got[pt].chains) != set(chains) or got[pt].gates != gates:
            problems.append(f'{point_name(pt)[1]}: not the pipelines and chains of {point_name(top)[1]} '
                            '(their number follows a parameter that is no latency)')
            break
    place = {p: k for k, p in enumerate(names)}
    along = lambda value: [p for p in names if any(len({value(pt) for pt in line}) > 1
                                                   for line in grid_lines(points, place[p]))]
    counts = design_counts(parse_modules(texts[top]))
    moving, moving_chains, depth, gated = [], [], {}, {}
    groups = collections.OrderedDict()
    for (model, i), (group, _, _, _) in sorted(chains.items()):
        groups.setdefault((model, group), []).append(i)
    if not problems:
        for (model, group), members in groups.items():
            series = {tuple(got[pt].chains[(model, i)][1] for pt in points) for i in members}
            if len(series) != 1:
                problems.append(f'{model} chain {group}: its chains do not all follow {of} alike')
                continue
            depth[(model, group)] = dict(zip(points, series.pop()))
        for (model, k), (layers, stored, how) in sorted(pipes.items()):
            at = {pt: got[pt].pipes[(model, k)][0] for pt in points}
            gate = gates.get((model, k))
            if how == 'gated' and gate is not None and (model, gate) in depth:
                d = depth[(model, gate)]
                if any(d[pt] - at[pt] != d[top] - at[top] for pt in points):
                    problems.append(f'{model} pipeline {k}: its valid chain {gate} does not follow its stages')
                gated[(model, gate)] = k
            if len(set(at.values())) <= 1:
                continue
            if how not in ('collapsed', 'gated'):
                problems.append(f'{model} pipeline {k} follows {of} and is not a plain one ({how})')
            if counts.get(model, 0) < 2:
                problems.append(f'{model} pipeline {k} follows {of}, and {model} has one instance: '
                                'its pipeline stays registers (only a model of several instances is folded)')
            if max(at.values()) != at[top]:
                problems.append(f'{model} pipeline {k}: its stages are not the most at {point_name(top)[1]} '
                                f'({at[top]}; {max(at.values())} elsewhere)')
            fold = fold_number(pipes, model, k)
            if fold is None:
                problems.append(f'{model} pipeline {k} follows {of} and has fewer than {FOLD_STAGES} stages '
                                f'at {point_name(top)[1]}: the static fold leaves it registers')
                fold = k
            follows = along(lambda pt: at[pt])
            moving.append(dict(model=model, pipeline=k, fold=fold, most=at[top], least=min(at.values()),
                               follows=follows, port=f'latency_{model}_fold{fold}',
                               at=[[dict(pt), at[pt]] for pt in points]))
            log(f'{model} pipeline {k}: {min(at.values())}..{at[top]} stages, following {", ".join(follows)}'
                + (f', its valid chain {gate} with it' if how == 'gated' else ''))
        for (model, group), d in depth.items():
            if len(set(d.values())) <= 1:
                continue
            if (model, group) in gated:
                if not any(m['model'] == model and m['pipeline'] == gated[(model, group)] for m in moving):
                    problems.append(f'{model} chain {group} follows {of} and gates pipeline '
                                    f'{gated[(model, group)]}, whose stages do not')
                continue
            if max(d.values()) != d[top]:
                problems.append(f'{model} chain {group}: its depth is not the most at {point_name(top)[1]}')
            follows = along(lambda pt: d[pt])
            moving_chains.append(dict(model=model, chain=group, most=d[top], least=min(d.values()),
                                      follows=follows, port=f'latency_{model}_chain{group}',
                                      at=[[dict(pt), d[pt]] for pt in points]))
            log(f'{model} chain {group}: {min(d.values())}..{d[top]} deep, following {", ".join(follows)}')
        for m in moving:
            if (m['model'], m['pipeline']) in gates:
                m['valid_chain'] = gates[(m['model'], m['pipeline'])]
    for q in problems:
        log(q)
    if failed or problems:
        with open(os.path.join(a.out, 'foldscout.json'), 'w') as f:
            json.dump(dict(kind='mix', exact=False, params=[dict(param=p, lo=lo, hi=h) for p, lo, h in params],
                           latency=dict(params=lat, differences=failed, problems=problems)), f, indent=1)
            f.write('\n')
        sys.exit(f'foldscout: {of} does not act as a latency'
                 + (f' at {"; ".join(list(failed)[:6])}' if failed else '') + ': no simulator built')
    build = []
    if moving:
        build += ['--runtime-latencies', ','.join(f'{m["model"]}:{m["fold"]}:{m["least"]}' for m in moving)]
    if moving_chains:
        build += ['--runtime-chains', ','.join(f'{m["model"]}:{m["chain"]}:{m["least"]}' for m in moving_chains)]
    return dict(params=lat, pipelines=moving, chains=moving_chains, build=build)


def run_matrix(report, mix=None):
    """The run matrix of a report (foldscout.json): every configuration the
    simulator serves -- a combination of the parameters' values that was
    elaborated and checked -- with the value each of its run-time inputs
    takes there. [{values: {parameter: value}, inputs: {port: number}}],
    and the parameters. A combination that was not elaborated (a sample of
    the combinations: main's --sampled, or the counts' ends) is not in it."""
    def cross(rows, name, vals, ports):
        return [dict(values={**r['values'], **v}, inputs={**r['inputs'], **ports(k)})
                for r in rows for k, v in vals]

    def enable_rows(rows, e):
        port = e['port']
        if 'combinations' in e:
            vals = [(int(k), dict(c)) for k, c in sorted(e['combinations'].items(), key=lambda x: int(x[0]))]
        else:
            vals = [(v, {e['param']: v}) for v in (e.get('values') or e.get('checked'))]
        return cross(rows, e['param'], vals, lambda k: {port: k})

    rows = [dict(values={}, inputs={})]
    kind = report.get('kind')
    if kind == 'enable':
        return enable_rows(rows, report)
    if kind == 'latency':
        for v in report['checked']:
            ins = {m['port']: m['latency'][str(v)] for m in report['pipelines']}
            ins.update({m['port']: m['depth'][str(v)] for m in report['chains']})
            rows.append(dict(values={report['param']: v}, inputs=ins))
        return rows[1:]
    if kind == 'size' and 'held' in report:
        return [dict(values={report['param']: v},
                     inputs={p['name']: p['value'][str(v)] for p in report['ports']}) for v in report['held']]
    # Counts, with what follows their parameters, and a mix.
    checked = report.get('checked') or []
    if mix and mix.get('points'):
        points = mix['points']
    elif checked and isinstance(checked[0], dict):
        points = checked
    else:
        points = [{report['param']: v} for v in checked]
    held = checked if mix and checked and isinstance(checked[0], dict) else None
    fixed = (mix or {}).get('fixed', {})
    sizes = report.get('sizes', {})
    out = []
    for pt in points:
        # (A mix: the point with its latencies at their largest was checked.)
        if held is not None and {**pt, **fixed} not in held:
            continue
        ins = {}
        for p in sizes.get('ports', []):
            if 'combinations' in p:
                k = [k for k, c in p['combinations'].items() if all(pt[q] == v for q, v in c.items())]
                if not k:
                    break
                ins[p['name']] = int(k[0])
            else:
                ins[p['name']] = pt[p['name'][len('param_'):]]
        else:
            for c in report.get('counted', []):
                if c['port'] not in ins:
                    ins[c['port']] = c['count'][str(pt[c['param']])]
            for m in (mix or {}).get('latency', {}).get('pipelines', []) + \
                    (mix or {}).get('latency', {}).get('chains', []):
                ins[m['port']] = next(n for q, n in m['at'] if q == pt)
            out.append(dict(values=dict(pt), inputs=ins))
    alt = report.get('alternatives')
    if alt and alt.get('joint'):
        # (One enable of an enable's values and the alternatives: each row at
        # every enable value, the combination's number on its input.)
        port = f'param_{alt["joint"]}'
        number = {tuple(c): int(n) for n, c in alt['combinations'].items()}
        xs = sorted({c[0] for c in number})
        rows = []
        for xv in xs:
            rows += [dict(values={**r['values'], alt['enable']: xv}, inputs={**r['inputs'], port: number[(xv, 0)]})
                     for r in out]
            least = [r for r in out if r['values'].get(alt['param']) == alt['least']]
            for v, k in sorted(alt['values'].items(), key=lambda x: int(x[0])):
                rows += [dict(values={**r['values'], alt['param']: int(v), alt['enable']: xv},
                              inputs={**r['inputs'], port: number[(xv, k)]}) for r in least]
        return rows
    if 'enable' in report:
        out = enable_rows(out, report['enable'])
    # (Values served as alternatives of the design: the count at the least
    # value counted, the alternative's key on its input; the counted values 0.)
    if alt:
        least = [r for r in out if r['values'].get(alt['param']) == alt['least']]
        for r in out:
            r['inputs'][alt['port']] = 0
        for v, k in sorted(alt['values'].items(), key=lambda x: int(x[0])):
            out += [dict(values={**r['values'], alt['param']: int(v)}, inputs={**r['inputs'], alt['port']: k})
                    for r in least]
    return out


def simulator_inputs(sim):
    """The run-time inputs of the simulator `sim` (foldsim_sim.sv) that a
    configuration sets -- its count_, latency_ and param_ inputs that are no
    channel's -- with their bits."""
    head = re.search(r'^module foldsim_sim\((.*?)^\);', open(sim).read(), re.M | re.S)
    found, direction = {}, None
    for line in (head.group(1) if head else '').splitlines():
        m = re.match(r'\s*(?:(input|output|inout)\s+)?(?:\[(\d+):0\]\s+)?(\w+)\s*,?\s*(?://.*)?$', line)
        if not m:
            continue
        if m.group(1):
            direction, bits = m.group(1), int(m.group(2) or 0) + 1
        name = m.group(3)
        if direction == 'input' and re.match(r'(count|latency|param)_', name) and \
                not re.search(r'_(valid|ready|bits)$', name):
            found[name] = bits
    return found


def write_matrix(out, inner=False):
    """foldscout.json's `matrix` (run_matrix), once the report is written
    and the simulator, if any, built: with it `inputs`, the run-time inputs
    the matrix sets, and, where the simulator is there, the check that they
    are its inputs and that it has no other count, latency or parameter
    input (`matrix_inputs`: {port: bits}; where they are not the same, the
    two lists, said, and no matrix: nothing is to be run from one that does
    not set the simulator's inputs)."""
    path = os.path.join(out, 'foldscout.json')
    side = os.path.join(out, 'scout', 'mix.json')
    if not os.path.exists(path):
        return
    report = json.load(open(path))
    # (This run's count is the alternatives' beside, apart(): said in the report.)
    if os.environ.get('FOLDSCOUT_ALTERNATIVES') and 'alternatives' not in report:
        report['alternatives'] = json.loads(os.environ['FOLDSCOUT_ALTERNATIVES'])
    mix = json.load(open(side)) if os.path.exists(side) else None
    if mix:
        report['mix'] = {k: mix[k] for k in ('params', 'product', 'elaborated', 'sampled', 'latency') if k in mix}
    for k in ('matrix', 'inputs', 'matrix_inputs'):
        report.pop(k, None)
    if report.get('exact'):
        rows = run_matrix(report, mix)
        ports = sorted({p for r in rows for p in r['inputs']})
        report.update(matrix=rows, inputs=ports)
        sim = os.path.join(out, 'foldsim_sim.sv')
        if os.path.exists(sim) and not inner and '--check-only' not in sys.argv:
            have = simulator_inputs(sim)
            report['matrix_inputs'] = have
            if sorted(have) != ports:
                del report['matrix']
                log(f'the run matrix sets {", ".join(ports) or "nothing"}; the simulator\'s run-time inputs are '
                    f'{", ".join(sorted(have)) or "none"}: no run matrix written')
        if 'matrix' in report and not inner:
            if mix and mix.get('sampled'):
                log(f'SAMPLED: {len(rows)} combinations were elaborated and checked, of the more that the '
                    'values given make; the simulator is shown exact at those alone, and the run matrix '
                    'lists those alone. The others are NOT checked.')
            # (Counts alone, more than 16 combinations: the ends were elaborated.)
            every = 1
            for q in report.get('params', []) if not mix else []:
                every *= len(q['checked']) if isinstance(q, dict) else 1
            every *= len(report['enable']['values']) if 'enable' in report and every > 1 else 1
            if every > len(rows):
                log(f'{len(rows)} of {every} combinations were elaborated and checked (--values all: every '
                    'one); the run matrix lists those alone')
            log(f'run matrix: {len(rows)} configurations, inputs {", ".join(ports) or "none"} ({path})')
    with open(path, 'w') as f:
        json.dump(report, f, indent=1)
        f.write('\n')


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter,
                                 allow_abbrev=False)
    ap.add_argument('--param', action='append', default=[], metavar='NAME=LO..HI|NAME=V1,V2,...',
                    required=True)
    ap.add_argument('--values', choices=('all', 'ends', 'auto'), default='auto')
    ap.add_argument('--restrict', action='store_true',
                    help='a size: build the simulator of the values that hold when some are refused')
    ap.add_argument('--check-only', action='store_true')
    ap.add_argument('--runtime-widths', action='store_true',
                    help='a size: where a model is not the same logic at some values (a field of $clog2(N) '
                         'bits that truncates, a reduction over N terms, an array of N elements), the '
                         'values are split there into classes of one shape, each class\'s logic is '
                         'generalized on its own and a run-time flag selects the value\'s; the state and '
                         'the inputs are one at every value (foldsim-generalize-sizes select; arrays packed '
                         'into words, foldsim-pack-arrays). Checked at every value as any size is')
    ap.add_argument('--enables', action='store_true',
                    help='a parameter that is not a latency or a size by their checks: taken as an enable '
                         '(every value\'s design built, the value selected at run time)')
    ap.add_argument('--count-schedules', default='', metavar='each|V+V/V...',
                    help='FOLDSCOUT_MULTISCHED (a build switch: frame against area): a count of a parameter given '
                         'as a list of values scheduled apart for groups of its values (each: the values of one '
                         'count a group), so that a count is not held to the schedule the others need: '
                         'foldsim --key-schedules, the group selected by the parameter\'s input (no input added)')
    ap.add_argument('--combinations', type=int, default=4096, metavar='N',
                    help='a mix of parameters of several kinds: the most combinations of their values '
                         'elaborated and checked, every one (default 4096); more are refused, or with '
                         '--sampled a sample is taken')
    ap.add_argument('--sampled', action='store_true',
                    help='a mix with more combinations than --combinations: check a sample of them (each '
                         'parameter\'s values and every two parameters\' combinations, the others at their '
                         'largest, and every parameter at its least) and build; said in the output and in '
                         'foldscout.json, whose run matrix lists the combinations checked alone')
    ap.add_argument('--jobs', type=int, default=1, metavar='J',
                    help='a mix: elaborate J combinations at a time')
    ap.add_argument('--check-jobs', type=int, default=None, metavar='N',
                    help='the checks of the values (and of a value\'s models by what they compute), N '
                         'foldsim-opt runs at a time (default: --jobs); what is checked, the messages and '
                         'the report are those of one at a time (FOLDSCOUT_CHECK_JOBS)')
    ap.add_argument('--remote', default=None, metavar='HOST:M[,...]',
                    help='M more checks at a time on HOST over ssh, taken when the N here are busy: each '
                         'command run there on copies of the files it names, in the container that mounts '
                         'them at the same paths (foldscout_jobs.py; FOLDSCOUT_CHECK_REMOTE)')
    ap.add_argument('--range-values', action='append', default=[], metavar='NAME', help=argparse.SUPPRESS)
    ap.add_argument('--out', required=True)
    ap.add_argument('--foldsim', default=os.path.join(HERE, 'foldsim'),
                    help='the driver (beside this script by default)')
    a, rest = ap.parse_known_args()
    # One form of a count, the one that keeps plain FoldSim's frame: the
    # instances of the classes given are the lanes, the parent's model reads
    # every one and those a count leaves out are absent; lanes kept in wide
    # words stay packed in their holders' models, each generalized over their
    # number as a size (--runtime-widths). The forms that fold the lanes in
    # time (a lane class split out of the words, the lanes scanned into a
    # cell) are not FoldScout's.
    for r in rest:
        flag = r.split('=')[0]
        if flag.startswith(('--lane-split', '--lane-ports', '--lane-scan')) or flag == '--absorb-only':
            sys.exit(f'foldscout: {flag}: not an option of FoldScout: a count is served with the lanes as the '
                     'classes given (their instances counted) or packed in their holders\' models '
                     '(--runtime-widths), in plain FoldSim\'s frame; give the run without it')
    # (In the environment: the runs of this tool and of the driver that this
    # one starts check as many at a time.)
    if a.check_jobs is not None or (a.jobs > 1 and 'FOLDSCOUT_CHECK_JOBS' not in os.environ):
        os.environ['FOLDSCOUT_CHECK_JOBS'] = str(max(1, a.check_jobs if a.check_jobs is not None else a.jobs))
    if a.remote is not None:
        os.environ['FOLDSCOUT_CHECK_REMOTE'] = a.remote
    # (Likewise: a proof the driver makes of a design is kept by what it read
    # for the runs of this one tool run -- one design is elaborated in
    # several of them: foldscout_function.shown.)
    os.environ.setdefault('FOLDSCOUT_SHOWN', os.path.join(os.path.abspath(a.out), 'scout', 'shown'))
    # A value one instance gives every instance (a chain's end read back) goes
    # through the parent's model, which reads the last instance kept.
    if '--relay-broadcasts' not in rest:
        rest = ['--relay-broadcasts', *rest]
    # (--runtime-widths: a record between two models -- a port of struct
    # type of a class -- a port a field at every value, each field its own
    # width's: foldsim-split-wired-outputs structs.)
    if getattr(a, 'runtime_widths', False) and '--split-struct-ports' not in rest:
        rest = ['--split-struct-ports', *rest]
    params, listed = [], {}
    for spec in a.param:
        m = re.fullmatch(r'(\w+)=(\d+)\.\.(\d+)', spec)
        some = re.fullmatch(r'(\w+)=(\d+(?:,\d+)+)', spec)
        if some:
            # The values meant (sizes are usually powers of two), each checked.
            vs = sorted({int(v) for v in some.group(2).split(',')})
            if len(vs) < 2:
                sys.exit(f"foldscout: --param '{spec}': two values or more")
            m, lo, hi = some, vs[0], vs[-1]
        elif not m or int(m.group(2)) > int(m.group(3)):
            sys.exit(f"foldscout: --param '{spec}' is not NAME=LO..HI or NAME=V1,V2,...")
        else:
            lo, hi = int(m.group(2)), int(m.group(3))
        if m.group(1) in [p for p, _, _ in params]:
            sys.exit(f"foldscout: --param {m.group(1)} given twice")
        params.append((m.group(1), lo, hi))
        if some:
            listed[m.group(1)] = vs
    # (The values the user listed: bound a value, below. --range-values NAME,
    # from this tool: NAME's list is the values of a range it checks.)
    a.listed = {p: vs for p, vs in listed.items() if p not in a.range_values}
    # Each parameter's values, then the combinations elaborated: all of them
    # up to 16, else each parameter's values at the others' largest, and
    # every parameter at its least.
    values = {}
    for param, lo, hi in params:
        every = a.values == 'all' or (a.values == 'auto' and hi - lo < 16)
        values[param] = listed.get(param) or (list(range(lo, hi + 1)) if every
                                              else sorted({lo, min(lo + 1, hi), max(hi - 1, lo), hi}))
    top = tuple((p, hi) for p, _, hi in params)
    combinations = [()]
    for param, _, _ in params:
        combinations = [c + ((param, v),) for c in combinations for v in values[param]]
    product = combinations
    if len(params) > 1 and len(combinations) > 16 and a.values != 'all':
        points = [tuple((p, v if p == param else hi) for p, _, hi in params)
                  for param, _, _ in params for v in values[param]]
        points.append(tuple((p, lo) for p, lo, _ in params))
        combinations = [c for c in combinations if c in set(points)]
    os.makedirs(a.out, exist_ok=True)
    if os.path.exists(os.path.join(a.out, 'scout', 'mix.json')):
        os.remove(os.path.join(a.out, 'scout', 'mix.json'))

    # Beside an enable (--runtime-enables: a flip's values, or a count's
    # values served apart) and a count: the values united at the count's
    # largest value first, and every other point's union made as that one
    # (a module united there united, one split there split): which modules
    # the values share must not follow the count -- a module whose ports or
    # body agree with another value's at some counts only would otherwise be
    # one module at those counts and two at the others.
    most_text = None
    if '--runtime-enables' in rest and '--runtime-enables-follow' not in rest and len(combinations) > 1:
        most_text = models_at(a.foldsim, rest, a.out, top)
        made = os.path.join(a.out, 'scout', point_name(top)[0], 'enables.json')
        if os.path.exists(made):
            follow = os.path.join(a.out, 'enables_most.json')
            shutil.copyfile(made, follow)
            rest = [*rest, '--runtime-enables-follow', os.path.abspath(follow)]
            kept = [m['split'] if 'split' in m else m['module'] for m in json.load(open(follow)).get('modules', [])
                    if 'split' in m or m.get('united')]
            if kept:
                log(f'the enable\'s values united as at {point_name(top)[1]} at every point: '
                    + ', '.join(kept[:6]) + (' ...' if len(kept) > 6 else ''))
    # (--jobs at a time, as a mix's.)
    found = {top: most_text} if most_text is not None and top in combinations else {}
    elaborate(a, rest, combinations, found)
    texts = {pt: found[pt] for pt in combinations}
    # (--runtime-widths: a model's input that is a run of bits of a class's
    # output -- the bits between those that are constants in the class,
    # `<instance>_<port>_<hi>_<lo>_` -- where the runs are others at another
    # value (a field whose place follows the parameter): the output taken
    # whole at every value, its constant bits with it (--whole-inputs), one
    # port whose bits follow the parameter; the scout starts again with
    # those outputs named.)
    if getattr(a, 'runtime_widths', False) and len(combinations) > 1:
        run = re.compile(r'(.+?)_\d+_(?:\d+_)?$')
        ins = {pt: {name: {n for d, n, _ in port_list(head) if d == 'in'}
                    for name, (head, _) in parse_modules(texts[pt]).items() if 'foldsim.netlist' not in head}
               for pt in combinations}
        moved = set()
        for name in ins[top]:
            there = [ins[pt][name] for pt in combinations if name in ins[pt]]
            for n in set.union(*there) - set.intersection(*there):
                m = run.match(n)
                # (A run of an output: another run of the same output, or the output whole, at another value.)
                if m and any(o == m.group(1) or ((mo := run.match(o)) and mo.group(1) == m.group(1) and o != n)
                             for other in there if n not in other for o in other):
                    moved.add(m.group(1))
        # (Every instance of the class in its netlist, at the most there
        # are: a count's instances that another value leaves out have no
        # runs there to differ from, and the lanes of one class stay alike.)
        if moved:
            mods_ = parse_modules(texts[top])
            cut = lambda inst: re.sub(r'[^A-Za-z0-9_]', '_', inst)
            for name, (head, body) in mods_.items():
                if 'foldsim.netlist' not in head:
                    continue
                insts = [(i.group(1), i.group(2)) for i in map(INSTANCE.search, body) if i]
                for inst, cls in insts:
                    if cls not in mods_:
                        continue
                    for d, port, _ in port_list(mods_[cls][0]):
                        if d == 'out' and f'{cut(inst)}_{port}' in moved:
                            moved |= {f'{cut(other)}_{port}' for other, c in insts if c == cls}
        argv, have = list(sys.argv), set()
        while '--whole-inputs' in argv:
            k = argv.index('--whole-inputs')
            have |= {x for x in argv[k + 1].split(',') if x}
            del argv[k:k + 2]
        if moved - have:
            log('inputs that are runs of bits of a class\'s output between its constant bits, other runs at '
                'another value: ' + ', '.join(sorted(moved - have)[:8])
                + (f' ... ({len(moved - have) - 8} more)' if len(moved - have) > 8 else '')
                + ': the outputs taken whole (--whole-inputs), the scout run again')
            sys.stdout.flush()
            sys.stderr.flush()
            os.execv(sys.executable, [sys.executable] + argv + ['--whole-inputs', ','.join(sorted(have | moved))])
    # A mix of parameters of several kinds: any that the rules below for
    # several parameters do not take (counts all, with at most one flip
    # beside them; flips all). Told on the combinations elaborated so far by
    # those rules' own tests. Every combination is then elaborated and
    # checked, up to --combinations; beyond, refused, or (--sampled) a sample.
    mix, names = None, [p for p, _, _ in params]
    if len(params) > 1:
        def line(p):
            return [tuple((q, v if q == p else qhi) for q, _, qhi in params) for v in values[p]]
        counts_ = {pt: {(holder, model): len(ns) for holder, by in holders(parse_modules(texts[pt])).items()
                        for model, ns in by.items()} for pt in combinations}
        counting_ = [p for p in names if len({json.dumps(sorted(counts_[pt].items())) for pt in line(p)}) > 1]
        # (A count: an instance count that moves and is nowhere none. A module
        # there at some values only is a flip's.)
        really = [p for p in names if any(
            len({counts_[pt].get(key, 0) for pt in line(p)}) > 1 and all(counts_[pt].get(key, 0) for pt in line(p))
            for key in {key for pt in line(p) for key in counts_[pt]})]
        # (A flip: an RTL module elaborated at some of its values only. Along
        # a count that is so only where a module has instances at some
        # values and none at others (a unit the count puts there); a count's
        # logic may bring a module of its own at some values, a helper some
        # sizes alone instantiate: its models follow it as a size's do, or
        # are refused. The unit: one of those modules, by its name.)
        flipping_ = [p for p in names for there in [unit_flips(a, flips(a.out, line(p)))] if there and (p not in really or any(
            key[1] in there and len({bool(counts_[pt].get(key, 0)) for pt in line(p)}) > 1
            for key in {key for pt in line(p) for key in counts_[pt]}))]
        moving_ = {key for pt in combinations for key in set(counts_[pt]) | set(counts_[top])
                   if counts_[pt].get(key, 0) != counts_[top].get(key, 0)}
        taken = (len(flipping_) == 1 and all(p in counting_ for p in names if p not in flipping_)) or \
            (all(any(counts_[pt].get(key, 0) == 0 for pt in combinations) for key in moving_)
             and bool(unit_flips(a, flips(a.out, combinations)))
             # (Where no instance count moves at all: flips every one, each
             # along its own values -- a size beside a flip is a mix.)
             and (bool(moving_) or all(p in flipping_ for p in names))) or all(p in really for p in names)
        if not taken:
            mix = dict(fixed={}, build=[], product=len(product), sampled=False)
    if mix is not None:
        log(f'{", ".join(names)}: parameters of several kinds, {len(product)} combinations of their values')
        for p, lo, h in params:
            if len(values[p]) < h - lo + 1 and p not in listed:
                log(f'{p} = {lo}..{h}: its values {",".join(map(str, values[p]))} alone are elaborated and checked '
                    '(--values all: every one); the run matrix lists those alone')
        if len(product) > a.combinations and not a.sampled:
            sys.exit(f'foldscout: {len(product)} combinations of {", ".join(names)}, more than '
                     f'{a.combinations}: not every one can be elaborated and checked (--combinations N: '
                     'elaborate and check that many; fewer values; or --sampled: a sample, the simulator '
                     'shown exact at the sample alone): no simulator built')
        if len(product) > a.combinations:
            mix['sampled'] = True
            combinations = sampled_points(params, values)
            log(f'SAMPLED: {len(combinations)} of the {len(product)} combinations are elaborated and checked: '
                'every parameter\'s values and every two parameters\' combinations with the others at their '
                'largest, and every parameter at its least. The others are NOT checked.')
        else:
            combinations = product
        elaborate(a, rest, combinations, texts)
        # Flips: an enable, the innermost -- the others are checked on the
        # design united over its values at each of their combinations.
        flipping, depends, forms = flip_groups(a, params, combinations)
        if flipping:
            group = list(flipping)
            for f, deps in depends.items():
                where = '; '.join(
                    ' '.join(f'{q}={v}' for q, v in others) + ': '
                    + (', '.join(f'{m} at {f}={",".join(map(str, vs))}' for m, vs in some.items()) or 'none')
                    for others, some in list(forms[f].items())[:6])
                if not a.enables:
                    sys.exit(f'foldscout: the generate condition that {f} flips depends on {", ".join(deps)} '
                             f'(the modules elaborated at some values of {f} only, at {where}): a flip that '
                             'is there at some values of another parameter is no enable of its own. With '
                             f'--enables, {f} and {", ".join(deps)} are one enable of their combinations '
                             '(every combination\'s design built): no simulator built')
                log(f'the generate condition that {f} flips depends on {", ".join(deps)} ({where}): '
                    f'--enables: {f} and {", ".join(deps)} one enable of their combinations')
                group += [q for q in deps if q not in group]
            # (Each flip's modules where the others are at their largest, or the first of where it is there.)
            why = 'modules elaborated at some values only: ' + '; '.join(
                f'{m} at {f}={",".join(map(str, vs))}'
                for f in flipping
                for some in [next((s_ for o, s_ in forms[f].items() if s_ and all(dict(top)[q] == v for q, v in o)),
                                  next(s_ for s_ in forms[f].values() if s_))]
                for m, vs in list(some.items())[:4])
            if len(group) == len(params):
                return enable(a, rest, [p for p in names if p in group], combinations, why)
            if mix['sampled'] and len(group) > 1:
                sys.exit(f'foldscout: {", ".join(group)} are one enable of their combinations, which a sample '
                         'does not elaborate (--combinations N): no simulator built')
            return enable_beside(a, rest, params, values, group, why)
        # Latencies: every point shown the point with the latencies at their
        # largest but for stages of delay; the others are then checked there.
        lat = latency_grid(a, rest, params, combinations, top, texts)
        mix.update(params=names, elaborated=len(combinations), points=[dict(pt) for pt in combinations],
                   latency=lat or {})
        if lat:
            mix['fixed'] = {p: h for p, _, h in params if p in lat['params']}
            mix['build'] = lat['build']
            values = {p: ([h] if p in mix['fixed'] else values[p]) for p, _, h in params}
            combinations = [pt for pt in combinations if all(dict(pt)[p] == h for p, h in mix['fixed'].items())]
        with open(os.path.join(a.out, 'scout', 'mix.json'), 'w') as f:
            json.dump(mix, f, indent=1)
            f.write('\n')
        if len(combinations) == 1:
            # Latencies alone.
            with open(os.path.join(a.out, 'foldscout.json'), 'w') as f:
                json.dump(dict(kind='mix', exact=True, counted=[],
                               params=[dict(param=p, lo=lo, hi=h, checked=values[p]) for p, lo, h in params],
                               checked=[dict(top)]), f, indent=1)
                f.write('\n')
            if a.check_only:
                return
            cmd = [a.foldsim, *rest, '--static', '--out', a.out,
                   *(x for p, _, h in params for x in ('--define', f'{p}={h}')), *mix['build']]
            log('+', ' '.join(cmd))
            sys.exit(subprocess.run(cmd).returncode)
    # A generate flip beside counts: one parameter that flips (an RTL module
    # elaborated at some of its values only, the others at their most) and
    # the others counts. Each count is checked at every value of the flip
    # (this tool, again, with the flip's value defined), the flip at the
    # counts' most; then one simulator takes both: the counts on the united
    # design (--runtime-counts with --runtime-enables).
    held = {pt: holders(parse_modules(texts[pt])) for pt in combinations}
    # Each module's instances, by the netlist that holds them.
    counts = {pt: {(holder, model): len(names) for holder, by in held[pt].items()
                   for model, names in by.items()} for pt in combinations}
    moving = sorted({key for pt in combinations for key in set(counts[pt]) | set(counts[top])
                     if counts[pt].get(key, 0) != counts[top].get(key, 0)})
    if len(params) > 1 and mix is None:
        def line(p):
            return [tuple((q, v if q == p else qhi) for q, _, qhi in params) for v in values[p]]
        # (A count, nowhere none, with no module there at some values only, is no flip: above.)
        def unit(p, there):
            keys = {key for pt in line(p) for key in counts[pt]}
            return any(key[1] in there and len({bool(counts[pt].get(key, 0)) for pt in line(p)}) > 1
                       for key in keys) or not any(
                len({counts[pt].get(key, 0) for pt in line(p)}) > 1 and all(counts[pt].get(key, 0) for pt in line(p))
                for key in keys)
        flipping = [p for p, _, _ in params for there in [unit_flips(a, flips(a.out, line(p)))]
                    if there and unit(p, there)]
        # (The others counts: an instance count moves along each.)
        counting = all(len({json.dumps(sorted(counts[pt].items())) for pt in line(p)}) > 1
                       for p, _, _ in params if p not in flipping)
        if len(flipping) == 1 and counting:
            return count_with_enable(a, rest, params, values, flipping[0], line(flipping[0]))
    # A module with instances at some values and none at others is no count:
    # a generate condition that flips puts it there or leaves it out (a unit
    # present or absent, another unit in its place), an enable.
    # (Several parameters: their combinations one enable, where every module
    # whose count moves is one of those absent at some combination.)
    if all(any(counts[pt].get(key, 0) == 0 for pt in combinations) for key in moving) and \
            (moving or len(params) > 1) and mix is None:
        flipped = unit_flips(a, flips(a.out, combinations))
        if flipped:
            return enable(a, rest, [p for p, _, _ in params], combinations, flip_reason(flipped))
    wired_size = False
    if not moving and mix is None:
        if len(params) != 1:
            sys.exit('foldscout: no instance count follows '
                     f'{", ".join(p for p, _, _ in params)}: a latency or a size is one --param')
        param, lo, hi = params[0]
        # A generate condition that flips: an enable (no bound on anything).
        flipped = flips(a.out, combinations)
        flat = {v: texts[((param, v),)] for v in values[param]}
        totals = {v: design_counts(parse_modules(flat[v])) for v in values[param]}
        # (--runtime-widths: modules of no class elaborated at some values
        # only -- a reduction over N terms built of other modules at each N,
        # inside a model -- are the model's logic of another shape there, a
        # size's select: the size first, one generalized body; the enable,
        # every value's design side by side, where the size is refused.)
        # (And a size whose netlists' wiring follows the parameter too --
        # ports a value's design has not, a link cast another way -- is
        # checked as a count's wiring is, with no instance counted: the
        # largest design's wiring with the ports a value has not named
        # absent, below.)
        WIRED = "does not act as a size (more than models' logic follows it)"
        if a.runtime_widths and any(flat[v] != flat[hi] for v in values[param]):
            try:
                return size(a, rest, param, values[param], flat, totals)
            except SystemExit as e:
                if e.code in (0, None) or not str(e.code).startswith('foldscout: '):
                    raise
                if WIRED in str(e.code):
                    log(f'{param}: the wiring follows it too: checked as a count\'s wiring is, no instance '
                        'counted')
                    wired_size = True
                elif not flipped:
                    raise
                else:
                    log(f'not as a size ({str(e.code).removeprefix("foldscout: ")}): as an enable')
        if flipped and not wired_size:
            return enable(a, rest, [param], combinations, flip_reason(flipped))
        if not wired_size:
            # (--runtime-widths: a size, whatever else it may look like -- a
            # register of N bits that shifts is a chain N deep by its text:
            # the check at every value is the same; taken above.)
            try:
                return latency(a, rest, param, lo, hi, values[param], flat, totals)
            except SystemExit as e:
                if e.code in (0, None) or not str(e.code).startswith('foldscout: '):
                    raise
                if not a.enables:
                    log(f'(as an enable, every value\'s design built and selected at run time, {param} would '
                        'be exact: --enables)')
                    raise
                return enable(a, rest, [param], combinations,
                              f'--enables: {str(e.code).removeprefix("foldscout: ")}')
    # A counted module: its count follows one parameter, in one netlist.
    all_mods = parse_modules(texts[top])
    roots = [h for h in held[top] if not any(h in by for by in held[top].values())]
    counted = []
    OWN_LANES[0] = bool(getattr(a, 'runtime_widths', False))
    one_pts = set()
    for holder, model in moving:
        follows = [param for param, _, hi in params
                   if any(counts[pt].get((holder, model), 0) != counts[top].get((holder, model), 0)
                          for pt in combinations
                          if all(v == h for (p, v), (_, _, h) in zip(pt, params) if p != param))]
        if len(follows) != 1 and mix is not None and not follows:
            # (A mix, sampled: a count that moves where two parameters are off their largest alone.)
            sys.exit(f'foldscout: the count of {model} in {holder} moves only where several parameters are '
                     'off their largest: not a count of one parameter')
        if len(follows) != 1:
            sys.exit(f'foldscout: the count of {model} in {holder} follows '
                     f'{", ".join(follows) or "no one parameter"}: not a count of one parameter')
        param = follows[0]
        index = [p for p, _, _ in params].index(param)
        count = {}
        for pt in combinations:
            n = counts[pt].get((holder, model), 0)
            if count.setdefault(pt[index][1], n) != n:
                sys.exit(f'foldscout: the count of {model} in {holder} follows {param} and another parameter')
        lo, hi = params[index][1], params[index][2]
        most, least = count[hi], count[lo]
        if any(n > most or n < least for n in count.values()) or least < 1:
            sys.exit(f'foldscout: the count of {model} does not grow with {param}: {count}')
        if sum(1 for h, m in counts[top] if m == model) != 1:
            sys.exit(f'foldscout: {model}, whose count in {holder} follows {param}, has instances in '
                     'other netlists too (not supported yet)')
        # A netlist is counted by its own logic's model.
        netlist = 'foldsim.netlist' in all_mods[model][0] if model in all_mods else False
        sim = model + '_model' if netlist else model
        if sim not in all_mods:
            sys.exit(f'foldscout: {model}, whose count follows {param}, is a netlist with no logic of '
                     f'its own ({sim}): nothing to count it by (not supported yet)')
        counted.append(dict(param=param, model=sim, module=model, holder=holder, most=most, least=least,
                            count={str(v): count[v] for v in sorted(count)}, port=f'count_{sim}',
                            netlist=netlist))
        log(f'{param} = {lo}..{hi}: {model} x{least}..{most} '
            f'({", ".join(f"{v}: {count[v]}" for v in sorted(count))})'
            + (f' in each {holder}' if holder not in roots else ''))
    for param, _, _ in params:
        if not any(c['param'] == param for c in counted) and mix is None and not wired_size:
            sys.exit(f'foldscout: no instance count follows {param} (a latency or a size is one --param '
                     'of its own; a size beside a count: foldsim --runtime-counts with --runtime-sizes)')
    # Nested: a count of each parent's children, or of a netlist with children.
    nested = any(c['netlist'] or c['holder'] not in roots for c in counted)

    classes = {c['module'] for c in counted}

    def check_one(pt, models=None):
        """The one-lane point `pt` against the largest design with one
        instance of each counted module, its models (`models`: {name:
        (head, body)}, those generalized and bound at pt) in; the
        differences."""
        index = {p: v for p, v in pt}
        mods = parse_modules(texts[top])
        if models:
            mods = collections.OrderedDict((k, models.get(k, v)) for k, v in mods.items())
        for c in counted:
            mods = canonical(mods, c['module'], c['holder'], held[top].get(c['holder'], {}).get(c['module'], []))
        want, problems = mods, []
        groups = []
        for g in counted:
            group = [c for c in counted if c['count'] == g['count'] and c['param'] == g['param']]
            if group not in groups:
                groups.append(group)
        for group in groups:
            c = group[0]
            which = [g['module'] for g in group] if len(group) > 1 else c['module']
            want, more = expected(want, which, c['most'], c['least'], c['count'][str(index[c['param']])])
            problems += more
        if problems:
            # (Reads the count cannot keep: refused by them.)
            problems = list(dict.fromkeys(problems))
            log(f'{point_name(pt)[1]}: the largest design with its instances left out reads what they gave:')
            for d in problems[:8]:
                log('   ', d)
            return problems
        got = parse_modules(texts[pt])
        for c in counted:
            got = canonical(got, c['module'], c['holder'], held[pt].get(c['holder'], {}).get(c['module'], []))
        holder = counted[0]['holder'] if counted else roots[0]
        # What the check by function covers: the holder and what it holds.
        # Every other module must be the largest design's with instances
        # left out by its text (a pipeline whose depth follows the parameter
        # in the parent of several holders is no holder's function).
        covered, todo = set(), [holder]
        while todo:
            x = todo.pop()
            if x in covered or x not in want:
                continue
            covered.add(x)
            todo += [i.group(2) for i in map(INSTANCE.search, want[x][1]) if i]
        outside = differences(used_constants(collections.OrderedDict(
                                  (k, v) for k, v in want.items() if k not in covered)),
                              used_constants(collections.OrderedDict(
                                  (k, v) for k, v in got.items() if k not in covered)))
        if outside:
            log(f'{point_name(pt)[1]}: outside {holder}, which the check by what it computes covers, '
                'not the largest design with instances left out:')
            for d in outside[:8]:
                log('   ', d)
            return outside
        diffs = one_lane(a, a.out, point_name(pt)[0], want, got, holder, classes)
        what = 'one lane' if pt in one_pts else 'by what it computes'
        if diffs:
            log(f'{point_name(pt)[1]}: {what}: not what the largest design computes with its instances:')
            for d in diffs[:8]:
                log('   ', d)
        else:
            log(f'{point_name(pt)[1]}: {what}: computes what the largest design does with its instances '
                '(foldsim-equiv)')
        return diffs

    every = combinations
    combinations = [pt for pt in combinations if pt not in one_pts]

    def canon(pt):
        mods = parse_modules(texts[pt])
        for c in counted:
            names = held[pt].get(c['holder'], {}).get(c['module'], [])
            mods = canonical(mods, c['module'], c['holder'], names)
        return mods

    largest = canon(top)
    single = len(params) == 1 and len(counted) == 1
    # The counted modules whose counts move in lock step (one parameter, the
    # same count at every value), for the check of them taken together.
    steps = collections.OrderedDict()
    for c in counted:
        steps.setdefault((c['param'], json.dumps(c['count'], sort_keys=True)), []).append(c)
    lockstep = [g for g in steps.values() if len(g) > 1]

    def check(pt, together):
        index = {p: v for p, v in pt}
        want, problems = largest, []
        for group in (steps.values() if together else [[c] for c in counted]):
            c = group[0]
            which = [g['module'] for g in group] if len(group) > 1 else c['module']
            want, more = expected(want, which, c['most'], c['least'], c['count'][str(index[c['param']])])
            problems += more
        return list(dict.fromkeys(problems)) + differences(used_constants(want), used_constants(canon(pt)))

    def wanted(pt, together=False):
        """The largest design as each counted model's rule keeps it at `pt`
        (`together`: the models in lock step as one), and the reads the
        counts cannot keep."""
        index = {p: v for p, v in pt}
        want, problems = largest, []
        for group in (steps.values() if together else [[c] for c in counted]):
            c = group[0]
            which = [g['module'] for g in group] if len(group) > 1 else c['module']
            want, more = expected(want, which, c['most'], c['least'], c['count'][str(index[c['param']])])
            problems += more
        return want, problems

    # The wiring as the counts keep it, and models that follow the parameter
    # in constants and widths besides (the parameter read as data, a port of
    # $clog2(N) bits): those generalized as a size's are.
    # A point whose design is not the largest one with instances left out by
    # its text, with the counts in lock step taken together, whose state is
    # not the largest's either (a generate that follows the parameter: the
    # same function implemented another way): checked by what it computes,
    # the largest design's models as they are; where that holds, a point
    # checked (held out of the checks by text, as a one-lane point is).
    asked = []
    for pt in combinations:
        if pt == top or not check(pt, True):
            continue
        # (A mix: a point off the largest in a parameter that is no count's
        # is not the largest design with instances left out, nor meant to be.)
        if mix is not None and any(v != h and not any(c['param'] == p for c in counted)
                                   for (p, v), (_, _, h) in zip(pt, params)):
            continue
        notes = state_notes(largest, {pt: canon(pt)}, counted)
        if notes:
            asked.append(pt)
    # (Each point's check writes its own files: several at a time, each said
    # where it is read, in the points' order.)
    with foldscout_jobs.Ahead(said_later(check_one), asked) as ahead:
        for pt in asked:
            diffs, lines = ahead.result(pt)
            say(lines)
            if not diffs:
                one_pts.add(pt)
    combinations = [pt for pt in combinations if pt not in one_pts]
    if any(check(pt, False) for pt in combinations if pt != top):
        if count_sizes(a, rest, params, values, combinations, top, texts, counted, canon, wanted, nested,
                       roots, lockstep, one_pts, check_one, mix):
            return
    if mix is not None:
        # (A parameter that is no latency and no count's, here: no model
        # follows it either.)
        idle = [p for p in names if p not in mix['fixed'] and not any(c['param'] == p for c in counted)]
        differ = [point_name(pt)[1] for pt in combinations if pt != top and check(pt, False)]
        if idle and not differ:
            sys.exit(f'foldscout: nothing of the design follows {", ".join(idle)} (no instance count, no '
                     'pipeline\'s stages or chain\'s depth, no model\'s logic, no generate condition): '
                     'no simulator built')
        if not counted:
            sys.exit(f'foldscout: {", ".join(idle)}: more than models\' logic follows them (the netlist\'s '
                     f'wiring, at {"; ".join(differ[:6])}): no simulator built')
    # The one-lane points, the largest design's models as they are.
    failed1 = []
    with foldscout_jobs.Ahead(said_later(check_one), sorted(one_pts)) as ahead:
        for pt in sorted(one_pts):
            diffs, lines = ahead.result(pt)
            say(lines)
            if diffs:
                failed1.append(point_name(pt)[1])
    if failed1:
        served_apart(a, rest, params, values, failed1)
        sys.exit(f'foldscout: {", ".join(p for p, _, _ in params)} does not act as a count at '
                 f'{"; ".join(failed1)}: no simulator built')
    # Each model's rule alone, as the simulator counts them; where that does
    # not hold and models move in lock step, those taken together.
    together = False
    if lockstep and any(check(pt, False) for pt in combinations if pt != top):
        together = True
        log('the counts of ' + '; '.join(', '.join(g['module'] for g in group) for group in lockstep)
            + ' move in lock step: checked together')
    # Models in lock step whose instances read each other are counted together where each rule alone holds too (a least
    # count one below the most): two counts do not keep such reads.
    if lockstep and not together:
        def reads(x, y):
            return any(m and m.group(2) == x['module'] and f'<{y["module"]}#' in line
                       for line in largest[x['holder']][1] for m in [INSTANCE.search(line)])
        if any(reads(x, y) and reads(y, x)
               for g in lockstep for x in g for y in g if x is not y) \
                and not any(check(pt, True) for pt in combinations if pt != top):
            together = True
            log('the counts of ' + '; '.join(', '.join(g['module'] for g in group) for group in lockstep)
                + ' move in lock step, their instances reading each other: counted together')
    failed = {}
    for pt in combinations:
        if pt == top:
            continue
        index = {p: v for p, v in pt}
        diffs = check(pt, together)
        what = ', '.join(f'{c["module"]} x{c["count"][str(index[c["param"]])]}' for c in counted)
        where = point_name(pt)[1]
        if diffs and together:
            # Not the largest design with instances left out by its text (a
            # generate that follows the parameter: another implementation of
            # the same function): checked by what it computes.
            log(f'{where} ({what}): not the largest design with instances left out by its text '
                f'({diffs[0][:160]}); checked by what it computes')
            if not check_one(pt):
                diffs = []
        if diffs:
            failed[where] = diffs
            log(f'{where} ({what}): the design is not the largest one with instances left out:')
            for d in diffs[:12]:
                log('   ', d)
            if len(diffs) > 12:
                log(f'    ... ({len(diffs) - 12} more)')
        elif single:
            n = counted[0]['count'][str(pt[0][1])]
            log(f'{where} ({what}): netlist and models as count {n} keeps them')
        else:
            log(f'{where} ({what}): netlists and models as the counts keep them')
    if together:
        # One count input a group in lock step: the first model's.
        for group in lockstep:
            for c in group:
                c['port'] = group[0]['port']
    for c in counted:
        if c['param'] in a.listed:
            c['port'] = f'param_{c["param"]}'
    report = dict(kind='count', exact=not failed, together=together,
                  counted=[{k: c[k] for k in ('param', 'model', 'module', 'holder', 'most', 'least',
                                              'count', 'port')} for c in counted],
                  nested=nested)
    if single:
        # One parameter and one model: the keys as before `counted`.
        param, lo, hi = params[0]
        c = counted[0]
        report = dict(param=param, lo=lo, hi=hi, checked=values[param], model=c['model'], most=c['most'],
                      least=c['least'], kind='count', count=c['count'], port=c['port'],
                      exact=not failed, differences={k.split('=')[1]: d for k, d in failed.items()},
                      counted=report['counted'], nested=nested, together=False)
    else:
        # (The points checked: those by what they compute too.)
        report.update(params=[dict(param=p, lo=lo, hi=hi, checked=values[p]) for p, lo, hi in params],
                      checked=[dict(pt) for pt in every], differences=failed)
    if any(c['param'] in a.listed for c in counted):
        report['sizes'] = dict(models=[], tied=[], mapped=[], ports=[
            dict(name=f'param_{p}', bits=max(1, hi.bit_length()), value={str(v): v for v in a.listed[p]})
            for p, _, hi in params if p in a.listed and any(c['param'] == p for c in counted)])
    with open(os.path.join(a.out, 'foldscout.json'), 'w') as f:
        json.dump(report, f, indent=1)
        f.write('\n')
    if failed:
        for note in state_notes(largest, {pt: canon(pt) for pt in combinations if pt != top
                                          and point_name(pt)[1] in failed}, counted):
            log(note)
        served_apart(a, rest, params, values, list(failed))
        names = ', '.join(c['module'] for c in counted)
        of = params[0][0] if single else ', '.join(p for p, _, _ in params)
        sys.exit(f'foldscout: {of} does not act as a count of {names} at '
                 f'{(", " if single else "; ").join(failed)}: no simulator built')
    if a.check_only:
        return
    cmd = [a.foldsim, *rest, '--static', '--out', a.out]
    for p, _, hi in params:
        cmd += ['--define', f'{p}={hi}']
    if nested and '--nest' not in rest:
        cmd.append('--nest')
    # (Models checked together are built together: one count, and a read
    # between their instances kept at its instance, as the check took it.)
    groups = list(steps.values()) if together else [[c] for c in counted]
    # (A parameter given as a list of values: the simulator takes the value on
    # `param_<NAME>`, which lists each value's count -- a value not listed was
    # not checked, and is refused at run time, `param_<NAME>_unlisted`.)
    def keyed_(c):
        if c['param'] not in a.listed:
            return ''
        vs = a.listed[c['param']]
        return f'=param_{c["param"]}@' + '/'.join(f'{v}={c["count"][str(v)]}' for v in [vs[-1]] + vs[:-1])
    cmd += ['--runtime-counts', ','.join(f'{"+".join(c["model"] for c in g)}:{g[0]["least"]}{keyed_(g[0])}'
                                         for g in groups)]
    if getattr(a, 'count_schedules', ''):
        if len(groups) != 1 or groups[0][0]['param'] not in a.listed:
            sys.exit('foldscout: --count-schedules: one count, of a parameter given as a list of values: '
                     'no simulator built')
        c = groups[0][0]
        cmd += count_schedules(a, c['param'], {v: c['count'][str(v)] for v in a.listed[c['param']]}, {})
    if mix is not None:
        cmd += mix['build']
    log('+', ' '.join(cmd))
    sys.exit(subprocess.run(cmd).returncode)


def refused_out(out, why):
    """A run that did not end well (a refusal at any stage: the check, a
    sub-run, the build): nothing left in `out` that one could run -- no
    simulator, and the report without a run matrix, marked refused."""
    for f in ('foldsim_sim.sv', 'foldsim_sim.mlir'):
        if os.path.exists(os.path.join(out, f)):
            os.remove(os.path.join(out, f))
    path = os.path.join(out, 'foldscout.json')
    if os.path.exists(path):
        try:
            report = json.load(open(path))
        except ValueError:
            report = {}
        for k in ('matrix', 'inputs', 'matrix_inputs'):
            report.pop(k, None)
        report.update(exact=False, refused=why)
        with open(path, 'w') as f:
            json.dump(report, f, indent=1)
            f.write('\n')


if __name__ == '__main__':
    out_ = sys.argv[sys.argv.index('--out') + 1] if '--out' in sys.argv[:-1] else None
    status = 1
    try:
        main()
        status = 0
    except SystemExit as e:
        status = 0 if e.code is None else e.code if isinstance(e.code, int) else 1
        if isinstance(e.code, str):
            # (The refusal said first, as the interpreter would at exit, so
            # that what follows comes after it.)
            sys.stdout.flush()
            sys.stderr.write(e.code + '\n')
            sys.stderr.flush()
            raise SystemExit(1)
        raise
    finally:
        # (The run matrix, whatever wrote the report and built the simulator
        # -- where the run ended well; else nothing to run from.)
        if out_ and status == 0:
            try:
                write_matrix(out_, inner='--alternative-of' in sys.argv)
            except Exception as e:
                log(f'no run matrix written ({type(e).__name__}: {e})')
        elif out_:
            refused_out(out_, f'exit status {status}')
            log(f'refused (exit status {status}): no simulator and no run matrix left in {out_}')
