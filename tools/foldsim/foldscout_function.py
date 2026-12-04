"""FoldScout's check of a generalized model by what it computes.

A model generalized with run-time widths (foldsim-generalize-sizes select)
and bound at a value is compared with the value's own model by its text
first (foldsim-same-model). The canonicalizer may leave the two in two
forms of one function (a mux with a constant of all ones on one side, an OR
on the other, by the order its folds met them). Then the two are checked
to compute the same (foldsim-equiv): with their inputs and their registers'
states the same -- by name, both brought to the bits the value needs
(foldsim-narrow-widths) -- the same outputs and the same next values, each
pair one value after the canonicalizer or the same at every assignment of
the inputs it reads. Nothing is assumed of the generalization: a pair that
is not shown the same refuses the value.
"""

import os
import re
import subprocess
import time

NORMAL = 'canonicalize,foldsim-sort,cse'


def shown(foldsim_opt, what, files, options='', by=None):
    """A proof made once a foldscout run. foldscout elaborates one design in
    several driver runs (each value of an enable alone, then the values
    united at every point of the others, then the build), and each run
    proves its rewrites of that design again: the same proof of the same
    files. A proof that passed is kept by what it read -- the check `what`
    and its `options`, the content of `files`, the tool, this checker and
    the caller's (`by`: its file) -- in the directory FOLDSCOUT_SHOWN
    (foldscout: <out>/scout/shown; a driver run alone has none and keeps
    nothing). Returns (record, keep): the
    record kept of this very proof (a dict, what the caller says of it), or
    None; and keep(record), which keeps it once the proof has passed. A
    proof that fails is never kept: it is made again and refuses again."""
    import hashlib
    import json
    store = os.environ.get('FOLDSCOUT_SHOWN')
    if not store:
        return None, lambda record: None
    h = hashlib.sha256()
    tool = os.stat(foldsim_opt)
    h.update(repr((what, options, os.path.realpath(foldsim_opt), tool.st_size, tool.st_mtime_ns)).encode())
    for f in (os.path.realpath(__file__), *([by] if by else []), *files):
        h.update(b'\0file\0')
        with open(f, 'rb') as g:
            for block in iter(lambda: g.read(1 << 20), b''):
                h.update(block)
    path = os.path.join(store, h.hexdigest() + '.json')

    def keep(record):
        os.makedirs(store, exist_ok=True)
        tmp = f'{path}.{os.getpid()}.tmp'
        with open(tmp, 'w') as f:
            json.dump(dict(record, what=what), f)
        os.replace(tmp, path)
    try:
        with open(path) as f:
            return json.load(f), keep
    except (OSError, ValueError):
        return None, keep


def _side(path, prefix, model):
    """The modules of `path`, every symbol prefixed, `model` the public one."""
    lines = open(path).read().splitlines()
    first = next(i for i, l in enumerate(lines) if l.startswith('module'))
    last = max(i for i, l in enumerate(lines) if l.startswith('}'))
    text = '\n'.join(lines[first + 1:last]) + '\n'
    text = re.sub(r'@("?)([\w$.]+)("?)\(', lambda m: f'@{m.group(1)}{prefix}{m.group(2)}{m.group(3)}(', text)
    text = re.sub(r'hw\.module (private )?@', 'hw.module private @', text)
    return text.replace(f'hw.module private @{prefix}{model}(', f'hw.module @{prefix}{model}(')


def same_function(foldsim_opt, bound, ref, models, work, bits=20, conditions=None, listed=None, fields=False,
                  inside=(), ordered=False, zeros=False):
    """Why the models `models` of `bound` do not compute what those of `ref`
    do (both narrowed), if so: the pairs that differ. `conditions` (a set):
    what the check did not check and says (a memory's rows that only one
    has: the same while no address reaches them). `listed` (a dict): every
    difference of each model that differs, not the first few. `fields`: the
    two compared with their aggregates as bits and their selects of words a
    field at a time (hw-aggregate-to-comb, foldsim-mux-fields): for a module
    that carries a word whole against one that carries it by its fields."""
    os.makedirs(work, exist_ok=True)
    import foldscout_jobs

    def one(m):
        src = os.path.join(work, f'both_{m}.mlir')
        with open(src, 'w') as f:
            f.write('module {\n' + _side(bound, 'a_', m) + _side(ref, 'b_', m) + '}\n')

        def run(swap):
            pipe = ('symbol-dce,hw-flatten-modules,symbol-dce,'
                    + ('hw.module(hw-aggregate-to-comb),canonicalize,foldsim-mux-fields,' if fields else '')
                    + 'canonicalize,cse,'
                    f'foldsim-equiv{{step=build a=a_{m} b=b_{m}'
                    + (f' swap={",".join(swap)}' if swap else '')
                    + (f' inside={",".join(inside)}' if inside else '') + (' ordered' if ordered else '')
                    + f'}},{NORMAL},'
                    + (f'foldsim-mux-fields,{NORMAL},foldsim-mux-fields,{NORMAL},' if fields else '')
                    + f'{NORMAL},'
                    f'foldsim-equiv{{step=check bits={bits}' + (' list' if listed is not None else '')
                    + (' zeros' if zeros else '') + '}')
            return foldscout_jobs.run([foldsim_opt, src, '--mlir-print-op-on-diagnostic=false',
                                       f'--pass-pipeline=builtin.module({pipe})', '-o',
                                       os.path.join(work, f'equiv_{m}.mlir')])
        r = run(())
        # (States of one name, `<name>#<k>`, that nothing told apart are
        # paired in the order written, which the passes before may have
        # left either way: where such states' next values differ, once more
        # with those paired the other way round. Any pairing is sound: it is
        # the states assumed alike, and the check decides.)
        swap = sorted(set(re.findall(r'next:([^\s:,#]+)#\d+', r.stderr))) if r.returncode else []
        if swap:
            again = run(swap)
            if not again.returncode:
                return again
        return r
    # (A model's check reads the two files and writes its own: the models'
    # several at a time, FOLDSCOUT_CHECK_JOBS, read in the models' order.)
    out = []
    models = list(models)
    for m, r in zip(models, foldscout_jobs.ordered(one, models)):
        if conditions is not None:
            conditions.update(re.sub(r'^.*?: warning: (foldsim-[\w-]+: )?', '', l)
                              for l in r.stderr.splitlines() if ': warning: ' in l)
        if r.returncode and listed is not None:
            listed[m] = re.findall(r'^foldsim-equiv: differ: (.*)$', r.stderr, re.M)
        if r.returncode:
            # (Each line with the model it is of: the caller reports these
            # before what differs by text, which may be another model's.)
            out += [f"'{m}': " + x for x in
                    [re.sub(r'^.*?: (error|note): (foldsim-equiv: )?', '', l) for l in r.stderr.splitlines()
                     if re.search(r': (error|note): ', l) and 'see current operation' not in l]
                    or [r.stderr.strip()[-300:] or 'foldsim-equiv failed']]
    return out


def indexed_reads(foldsim_opt, pre, models, post, work, bits=20):
    """The models of `pre` (generalized with `indexed-reads=false`, checked)
    with their reads by a run-time index built one-hot made indexed selects
    (foldsim-indexed-reads) into `post`, and why the two are not the same
    models, if so. Shown the same by text: `post` read one-hot again
    (foldsim-one-hot-reads, each step the definition of a pick) is `pre`; a
    model whose text the canonicalizer leaves in another form, by what the
    two compute (foldsim-equiv), as above."""
    os.makedirs(work, exist_ok=True)
    indexed = ','.join(f'foldsim-indexed-reads{{model={m}}}' for m in models)
    raw = os.path.join(work, 'indexed_raw.mlir')
    back = os.path.join(work, 'one_hot.mlir')
    ref = os.path.join(work, 'pre_normal.mlir')

    def opt(src, pipe, dst):
        r = subprocess.run([foldsim_opt, src, '--mlir-print-op-on-diagnostic=false',
                            f'--pass-pipeline=builtin.module({pipe})', '-o', dst],
                           capture_output=True, text=True)
        return r
    for src, pipe, dst in ((pre, NORMAL, ref), (pre, indexed, raw), (raw, NORMAL, post),
                           (raw, ','.join(f'foldsim-one-hot-reads{{model={m}}}' for m in models) + ',' + NORMAL,
                            back)):
        r = opt(src, pipe, dst)
        if r.returncode:
            return [f'foldsim-indexed-reads: {r.stderr.strip()[-300:]}']
    # (Each model by text first; those that differ, by what they compute.)
    differ = []
    for m in models:
        if opt(back, f'foldsim-same-model{{model={m} with={ref}}}', os.devnull).returncode:
            differ.append(m)
    return same_function(foldsim_opt, back, ref, differ, os.path.join(work, 'function'), bits) if differ else []


def module_names(path):
    """The hw.modules of an MLIR file, by name."""
    return re.findall(r'^  hw\.module (?:private )?@"?([\w$.]+)"?\(', open(path).read(), re.M)


def same_design(foldsim_opt, before, after, work, bits=20, like=True, normal=NORMAL, times=None,
                ordered=False):
    """Why the design `after` -- `before` after a rewrite that runs ahead of
    FoldScout's per-value checks, which therefore see it on both sides -- is
    not `before`, if so (lines, each with its module). Module by module, so
    that a module instantiated many times is compared once:

      - `after` is given `before`'s ports back where the rewrite cut them
        (foldsim-ports-like, `like`: each instance then gives the old value
        and each module takes it apart, one plan read both ways);
      - the two must then have the same modules, each the same by its text
        (foldsim-same-model, both through the canonicalizer alone) or, where
        the text differs, by what it computes (foldsim-equiv) with its
        instances open (foldsim-open-instances: an instance's results are
        inputs and its operands outputs, by the instance's and its module's
        names -- what the instantiated modules compute is their own check).

    Every module the same so, the two designs are the same: by induction
    from the modules without instances up. Nothing of the rewrite is
    assumed. `times` (a dict): seconds by step, added to. `ordered`: the
    two write their states of one name in one order (foldsim-equiv
    `ordered`: no search for the pairing)."""
    os.makedirs(work, exist_ok=True)
    import foldscout_jobs
    at = lambda f: os.path.join(work, f)
    t0 = time.time()

    def clock(step):
        nonlocal t0
        if times is not None:
            times[step] = times.get(step, 0) + time.time() - t0
        t0 = time.time()

    def opt(src, pipe, dst):
        return foldscout_jobs.run([foldsim_opt, src, '--mlir-print-op-on-diagnostic=false',
                                   f'--pass-pipeline=builtin.module({pipe})', '-o', dst])

    def why(r, tool):
        return [re.sub(r'^.*?: (error|note): ', '', l) for l in r.stderr.splitlines()
                if re.search(r': (error|note): ', l) and 'see current operation' not in l][:4] \
            or [r.stderr.strip()[-300:] or f'{tool} failed']
    ref, mine = at('before.mlir'), at('after.mlir')
    fit = f'foldsim-ports-like{{like={before}}},' if like else ''
    rs = foldscout_jobs.ordered(lambda x: opt(*x), [(before, normal, ref), (after, fit + normal, mine)])
    clock('normal')
    for r, tool in zip(rs, ('the design before', 'foldsim-ports-like')):
        if r.returncode:
            return why(r, tool)
    want, got = module_names(ref), module_names(mine)
    missing = [f"'{m}': not in the design rewritten" for m in want if m not in got] \
        + [f"'{m}': in the design rewritten alone" for m in got if m not in want]
    if missing:
        return missing
    # (One run for all where all are the same by text; else each alone.)
    r = opt(mine, ','.join(f'foldsim-same-model{{model={m} with={ref}}}' for m in want), os.devnull)
    differ = []
    if r.returncode:
        texts = foldscout_jobs.ordered(
            lambda m: opt(mine, f'foldsim-same-model{{model={m} with={ref}}}', os.devnull), want)
        differ = [m for m, r in zip(want, texts) if r.returncode]
    clock('text')
    if not differ:
        return []
    opened = [(ref, at('before_open.mlir')), (mine, at('after_open.mlir'))]
    rs = foldscout_jobs.ordered(lambda x: opt(x[0], 'foldsim-open-instances', x[1]), opened)
    for r in rs:
        if r.returncode:
            return why(r, 'foldsim-open-instances')
    out = same_function(foldsim_opt, opened[1][1], opened[0][1], differ, at('function'), bits, fields=True,
                        ordered=ordered)
    clock('function')
    if times is not None:
        times['by function'] = times.get('by function', []) + differ
    return out


def module_text(path):
    """{name: text} of an MLIR file's hw.modules."""
    mods, name, body = {}, None, []
    for line in open(path).read().splitlines():
        m = re.match(r'  hw\.module (?:private )?@"?([\w$.]+)"?\(', line)
        if m and name is None:
            name, body = m.group(1), [line]
        elif name is not None:
            body.append(line)
            if line == '  }':
                mods[name], name = '\n'.join(body), None
    return mods


# (A model's form shown its elaboration once: the same two texts at another
# point of a mix -- most points differ in parameters a model does not follow --
# are the same check.)
_FORMS = {}


def same_form(foldsim_opt, ref, formed, models, work, pack='', bits=20, conditions=None, times=None,
              narrowed=False):
    """Why the models `models` of `formed` are not those of `ref`, if so.

    `ref` is a value's own models as elaborated; `formed` is what the
    per-value check compares the generalized models with: `ref` brought to
    their form by FoldScout's own rewrites (`pack`: foldsim-pack-arrays
    like=, which splits the carried words as the generalization split them,
    then foldsim-narrow-widths). The generalized models are made by the same
    code, so the check sees a mistake of it on both sides, and not at all.
    Here the form is shown the elaboration, each model by what it computes
    (foldsim-equiv), on nothing those rewrites claim:

      - first the packed form (`pack` alone) against `ref`: its ports
        brought back to `ref`'s (foldsim-ports-like: an aggregate port packed
        into a word is cast), `ref`'s states held in the pieces the packed
        form holds them in (foldsim-states-like: an element, a field, a
        piece of a word, by the names the packed models give them -- any
        plan keeps the model, a wrong one fails here);
      - then `formed` against the packed form: a state `formed` holds with
        fewer bits is the wider one's low bits, the bits above zeros
        (foldsim-equiv's induction: the next value keeps them zero) or,
        where that fails, a state of their own that nothing compared may
        read (`above`: the bits no output depends on).

    The second proof is made only where asked (`narrowed`), and FoldScout's
    checks do not ask yet. It rests, as foldsim-narrow-widths does, on the
    state the simulator starts in: a state the form has not at all is zero
    in every cycle where it starts at zero and the states so taken keep one
    another zero (foldsim-equiv `zeros`: an induction over the cycles,
    decided by the solver), or else a state that nothing compared may read;
    a state the form has with fewer bits has zeros above (`above:`, by the
    same induction) or bits above that nothing reads. That shows the
    narrowed form of most models (of design D's: all six at 1 core and 4 or
    8 threads and at 4 cores and 4 threads), but not every right narrowing:
    design D's socket at 2 cores and 16 threads is refused through a
    cache crossbar's buffers, whose top bits the narrowed form has not and
    the packed form reads -- an invariant this induction does not find. The
    narrowing is therefore still taken on trust by the per-value check, on
    both sides; what is shown without `narrowed` is the packed form.

    A state of one alone is no difference while nothing compared depends on
    it (a register nothing reads, taken out). An array read past its length
    is undefined in the design and reads zeros in the form: a condition
    (foldsim-pad-array-reads). Lines, each with its model."""
    os.makedirs(work, exist_ok=True)
    import hashlib
    import foldscout_jobs
    at = lambda f: os.path.join(work, f)
    t0 = time.time()
    # dev aids
    # (FOLDSCOUT_NARROWED=1: the narrowed form's proof asked of every check of
    # a form -- slow, and it refuses some right narrowings, as said above.)
    narrowed = narrowed or bool(os.environ.get('FOLDSCOUT_NARROWED'))

    def opt(src, pipe, dst):
        return foldscout_jobs.run([foldsim_opt, src, '--mlir-print-op-on-diagnostic=false',
                                   f'--pass-pipeline=builtin.module({pipe})', '-o', dst])

    def why(r, tool):
        return [re.sub(r'^.*?: (error|note): ', '', l) for l in r.stderr.splitlines()
                if re.search(r': (error|note): ', l) and 'see current operation' not in l][:4] \
            or [r.stderr.strip()[-300:] or f'{tool} failed']

    def done(out, by_function=()):
        if times is not None:
            times['form'] = times.get('form', 0) + time.time() - t0
            times['form by function'] = times.get('form by function', []) + list(by_function)
        return out
    models = list(models)
    # (Checked once a text: the model in the two files, and the tool.)
    mine, theirs = module_text(ref), module_text(formed)
    key = {m: hashlib.sha256('\0'.join((foldsim_opt, pack, mine.get(m, ''), theirs.get(m, ''))).encode()).hexdigest()
           for m in models}
    todo = [m for m in models if _FORMS.get(key[m]) != []]
    # (The same text: nothing was rewritten.)
    todo = [m for m in todo if mine.get(m) != theirs.get(m) or m not in mine]
    if not todo:
        return done([])
    def warned(r, of):
        if conditions is not None:
            conditions.update(re.sub(r'^.*?: warning: (foldsim-[\w-]+: )?', '', l)
                              for l in r.stderr.splitlines() if ': warning: ' in l
                              and any(f"'{m}'" in l for m in of))
    pad = 'foldsim-pad-array-reads'
    out, by_function = [], []
    # The packed form (its words split, its fields that nothing reads taken
    # out) against the elaboration: the elaboration's states in the pieces
    # the packed form holds -- all of them, those taken out too (`fields`).
    packed = ref
    if pack:
        packed, pieces = at('packed.mlir'), at('packed_fields.mlir')
        rs = foldscout_jobs.ordered(lambda x: opt(*x), [
            (ref, pack, packed),
            (ref, re.sub(r'(foldsim-pack-arrays\{[^}]*)\}', r'\1 fields}', pack), pieces)])
        for r in rs:
            if r.returncode:
                return done(why(r, 'foldsim-pack-arrays'))
        there = module_text(packed)
        first = [m for m in todo if mine.get(m) != there.get(m)]
        if first:
            rs = foldscout_jobs.ordered(lambda x: opt(*x), [
                (packed, f'foldsim-ports-like{{like={ref}}},{pad}', at('packed_ports.mlir')),
                (ref, f'foldsim-states-like{{like={pieces}}},{pad}', at('ref_states.mlir'))])
            for r, tool in zip(rs, ('foldsim-ports-like', 'foldsim-states-like')):
                if r.returncode:
                    return done(why(r, tool))
            warned(rs[1], first)
            # (The states of one name in the order written first, as below;
            # the models that does not show, by the search for the pairing.)
            out = same_function(foldsim_opt, at('packed_ports.mlir'), at('ref_states.mlir'), first,
                                at('packed_function'), bits, conditions, fields=True, ordered=True)
            if out:
                again = [m for m in first if any(l.startswith(f"'{m}': ") for l in out)]
                out = same_function(foldsim_opt, at('packed_ports.mlir'), at('ref_states.mlir'), again,
                                    at('packed_function'), bits, conditions, fields=True)
            by_function += first
            if out:
                return done(['packed (foldsim-pack-arrays): ' + l for l in out], by_function)
    # The form (narrowed) against the packed one, or the elaboration.
    there = module_text(packed) if pack else mine
    todo = [m for m in todo if there.get(m) != theirs.get(m)] if narrowed else []
    above = set()
    # (The states of one name are paired in the order the two write them
    # first: the narrowing mostly keeps it, and the search for the pairing
    # is most of the time on a module with many such states. Where that
    # comes to no proof, by the search.)
    ordered, attempt = True, 0
    while todo and attempt < 12:
        wide = at('wide_states.mlir')
        r = opt(packed, (f'foldsim-states-like{{like={formed} above={",".join(sorted(above))}}},' if above else '')
                + pad, wide)
        if r.returncode:
            return done(why(r, 'foldsim-states-like'))
        warned(r, todo)
        if not attempt:
            r = opt(formed, pad, at('formed_padded.mlir'))
            if r.returncode:
                return done(why(r, pad))
            by_function += [m for m in todo if m not in by_function]
        attempt += 1
        listed = {}
        out = same_function(foldsim_opt, at('formed_padded.mlir'), wide, todo, at('function'), bits, conditions,
                            listed, fields=True, zeros=True, ordered=ordered)
        if not out:
            break
        # (A state with fewer bits in the form whose bits above are not kept
        # zero (`above:<state>`, apart from a next value that is another:
        # `next:<state>`): read by nothing, if the form is right -- a state
        # of their own, and the check again.)
        more = {n for lines in listed.values() for l in lines
                for n in re.findall(r'^(?:above|resetvalue):(.+?): ', l) + re.findall(r'^mem:(.+?):write\d+:', l)}
        todo = [m for m in todo if m in listed]
        if more - above:
            above |= more
        elif ordered:
            # (From the start: what a wrong pairing made states of their own
            # may be kept zero.)
            ordered, above = False, set()
        else:
            break
    if out:
        out = ['narrowed (foldsim-narrow-widths): ' + l for l in out]
    todo = by_function
    for m in models:
        if not any(l.startswith(f"'{m}': ") for l in out):
            _FORMS[key[m]] = []
    return done(out, todo)


def main(argv):
    """foldscout_function.py same-form --opt FOLDSIM_OPT --ref FILE --form FILE --models M,... [--like SIZED]
                              [--work DIR]
       foldscout_function.py same-design --opt FOLDSIM_OPT --before FILE --after FILE [--work DIR]

    The two checks on files: a value's models in the form they are compared
    in (`--form`: `--ref` packed -- its words split as `--like`'s models are
    -- and narrowed) against the models as elaborated; a design after a
    rewrite against the design before it. Prints why they differ and exits 1,
    or says they are the same."""
    import argparse
    import tempfile
    ap = argparse.ArgumentParser(description=main.__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('check', choices=('same-form', 'same-design'))
    ap.add_argument('--opt', default='foldsim-opt')
    ap.add_argument('--ref')
    ap.add_argument('--form')
    ap.add_argument('--models', default='')
    ap.add_argument('--like', default='')
    ap.add_argument('--before')
    ap.add_argument('--after')
    ap.add_argument('--work')
    ap.add_argument('--narrowed', action='store_true',
                    help='same-form: also the narrowed form against the packed one')
    a = ap.parse_args(argv)
    work = a.work or tempfile.mkdtemp(prefix='foldscout_function_')
    conditions = set()
    if a.check == 'same-form':
        models = [m for m in a.models.split(',') if m]
        pack = (''.join(f'foldsim-pack-arrays{{model={m} like={a.like}}},' for m in models) + 'canonicalize'
                if a.like else '')
        differs = same_form(a.opt, a.ref, a.form, models, work, pack, conditions=conditions, narrowed=a.narrowed)
        what = f'{", ".join(models)}: the form'
    else:
        differs = same_design(a.opt, a.before, a.after, work)
        what = 'the design rewritten'
    for c in sorted(conditions):
        print(f'on a condition not checked: {c}')
    if differs:
        print(f'{what}: refused:')
        for line in differs[:8]:
            print('    ' + line)
        return 1
    print(f'{what}: the same' + (' models as elaborated' if a.check == 'same-form' else ' design as before it'))
    return 0


if __name__ == '__main__':
    import sys
    sys.exit(main(sys.argv[1:]))
