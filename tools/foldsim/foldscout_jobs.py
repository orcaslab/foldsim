"""FoldScout's checks, several at a time.

A check of a value (the generalized models bound at it against the design
elaborated there: bind, fit-ports, narrow-widths, same-model, and by what
the two compute where their text differs, foldsim-equiv a model) reads the
generalized models and that value's files alone, and writes that value's
files alone: the values' checks, and one value's models' checks by
function, are independent. Here they are run several at a time, and
nothing else changes: what is checked, each check's commands and files,
and the order in which the caller reads the results (so its messages, its
report and its refusals are those of the checks run one after another).

  FOLDSCOUT_CHECK_JOBS=N    N commands at a time on this machine (foldscout
                            --check-jobs; 1, the default: one after another,
                            every command run by the caller as before)
  FOLDSCOUT_CHECK_REMOTE=HOST:M[,HOST:M...]
                            M more at a time on HOST (foldscout --remote),
                            taken when the N here are busy: the command runs
                            there on copies of the files it names (below)

`run` is subprocess.run for one command, in a slot. `ordered` maps a
function over items, the results in the items' order. `Ahead` starts a
function on items the caller is about to ask for one after another; the
caller reads each result where it would have computed it, and closes what
it no longer wants (a refusal that ends the loop: the commands still
running are killed, those not started never start).

A remote command: every file under the local root (the home directory,
FOLDSCOUT_REMOTE_ROOT) that the command names -- its program, its
arguments, the files in its pipeline, a response file and what that names
-- is copied to HOST:<FOLDSCOUT_REMOTE_HOME, default fsdev>/ (rsync by
checksum: a file there is the file here), the command is run there in the
container FOLDSCOUT_REMOTE_IMAGE (default foldscout-dev:24.04) with that
directory mounted at the local root, so every path is the same, and every
file it names is copied back by checksum. Its exit status and its output
are the command's. A command that names a file outside the root, or a host
that fails (no connection, no container, the memory cap
FOLDSCOUT_REMOTE_MEM, default 8g), is run here instead: the same command
on the same files.
"""

import concurrent.futures
import os
import re
import shlex
import subprocess
import sys
import threading
import time
import uuid


def jobs():
    try:
        return max(1, int(os.environ.get('FOLDSCOUT_CHECK_JOBS', '1') or 1))
    except ValueError:
        return 1


def remotes():
    """[(host, slots)] of FOLDSCOUT_CHECK_REMOTE."""
    out = []
    for spec in os.environ.get('FOLDSCOUT_CHECK_REMOTE', '').split(','):
        m = re.fullmatch(r'([\w.@-]+)(?::(\d+))?', spec.strip())
        if m and int(m.group(2) or 8) > 0:
            out.append((m.group(1), int(m.group(2) or 8)))
    return out


def parallel():
    return jobs() > 1 or bool(remotes())


class _Group:
    """The commands of one Ahead (and of what its functions start): killed
    together."""

    def __init__(self, parent=None):
        self.parent, self.cancelled, self.lock, self.kills = parent, False, threading.Lock(), {}

    def dead(self):
        g = self
        while g is not None:
            if g.cancelled:
                return True
            g = g.parent
        return False

    def add(self, key, kill):
        g = self
        while g is not None:
            with g.lock:
                g.kills[key] = kill
            g = g.parent

    def remove(self, key):
        g = self
        while g is not None:
            with g.lock:
                g.kills.pop(key, None)
            g = g.parent

    def cancel(self):
        self.cancelled = True
        with self.lock:
            kills = list(self.kills.values())
        for kill in kills:
            try:
                kill()
            except Exception:
                pass


_here = threading.local()
_cond = threading.Condition()
_free = None          # {None: local slots free, host: its slots free}
_failed = set()       # hosts given up


def _slots():
    global _free
    if _free is None:
        _free = {None: jobs(), **dict(remotes())}
    return _free


def _acquire(remotable):
    """A slot: None (here) while one is free here, else a host's."""
    with _cond:
        free = _slots()
        while True:
            if free[None] > 0:
                free[None] -= 1
                return None
            for host in free:
                if host is not None and remotable and host not in _failed and free[host] > 0:
                    free[host] -= 1
                    return host
            _cond.wait()


def _release(slot):
    with _cond:
        _slots()[slot] += 1
        _cond.notify_all()


ROOT = os.path.realpath(os.environ.get('FOLDSCOUT_REMOTE_ROOT', os.path.expanduser('~')))
PATH = re.compile(r'/[^\s,={}()"\'`;]+')


def _named(cmd):
    """The paths `cmd` names, its response files' too; None if one that is a
    file here is outside the root."""
    paths, texts = [], [str(x) for x in cmd]
    for x in list(texts):
        if x.startswith('@') and os.path.isfile(x[1:]):
            texts.append(open(x[1:]).read())
    for text in texts:
        for p in PATH.findall(text):
            p = p.rstrip('.:')
            if p not in paths and (os.path.isfile(p) or os.path.isdir(os.path.dirname(p))) \
                    and not os.path.isdir(p):
                paths.append(p)
    for p in paths:
        if os.path.isfile(p) and not (p.startswith(ROOT + '/') and os.path.realpath(p).startswith(ROOT + '/')):
            return None
    return [p for p in paths if p.startswith(ROOT + '/')]


def _ssh(args, **kw):
    """ssh / rsync, tried again where the connection itself fails."""
    for wait in (0, 2, 6):
        time.sleep(wait)
        r = subprocess.run(args, text=True, capture_output=True, **kw)
        if r.returncode != 255:
            break
    return r


def _remote(host, cmd, paths, group):
    """`cmd` on `host`: a CompletedProcess, or None where the host failed."""
    home = os.environ.get('FOLDSCOUT_REMOTE_HOME', 'fsdev')
    image = os.environ.get('FOLDSCOUT_REMOTE_IMAGE', 'foldscout-dev:24.04')
    mem = os.environ.get('FOLDSCOUT_REMOTE_MEM', '8g')
    rel = lambda p: p[len(ROOT) + 1:]
    here = '\n'.join(rel(p) for p in paths if os.path.isfile(p)) + '\n'
    r = _ssh(['rsync', '-ltpLc', '--files-from=-', ROOT + '/', f'{host}:{home}/'], input=here)
    if r.returncode:
        return None
    name = 'fscheck-' + uuid.uuid4().hex[:16]
    dirs = sorted({os.path.dirname(rel(p)) for p in paths})
    script = (f'cd {shlex.quote(home)} && mkdir -p {" ".join(shlex.quote(d) for d in dirs)} && '
              f'exec docker run --rm --init --name {name} --label foldscout-check=1 --network none '
              f'--user $(id -u):$(id -g) --memory {mem} --memory-swap {mem} --cpus 1 '
              f'-v "$PWD":{shlex.quote(ROOT)} {shlex.quote(image)} nice -n 10 '
              + ' '.join(shlex.quote(str(x)) for x in cmd) + '\n')
    key = object()
    if group is not None:
        group.add(key, lambda: subprocess.run(['ssh', host, f'docker kill {name}'], capture_output=True))
    try:
        r = _ssh(['ssh', host, 'bash -s'], input=script)
    finally:
        if group is not None:
            group.remove(key)
    if group is not None and group.dead():
        return r
    # (ssh: 255; docker itself: 125-127; the memory cap: 137.)
    if r.returncode in (255, 125, 126, 127, 137):
        return None
    back = '\n'.join(rel(p) for p in paths if p != str(cmd[0])) + '\n'
    b = _ssh(['rsync', '-ltpc', '--ignore-missing-args', '--files-from=-', f'{host}:{home}/', ROOT + '/'],
             input=back)
    if b.returncode:
        return None
    return subprocess.CompletedProcess(cmd, r.returncode, r.stdout, r.stderr)


def run(cmd):
    """subprocess.run(cmd, text=True, capture_output=True), in a slot."""
    if not parallel():
        return subprocess.run(cmd, text=True, capture_output=True)
    group = getattr(_here, 'group', None)
    paths = _named(cmd) if remotes() else None
    slot = _acquire(paths is not None)
    try:
        if group is not None and group.dead():
            return subprocess.CompletedProcess(cmd, -9, '', 'foldscout: check not wanted any more')
        if slot is not None:
            r = _remote(slot, cmd, paths, group)
            if r is not None:
                return r
            if group is not None and group.dead():
                return subprocess.CompletedProcess(cmd, -9, '', 'foldscout: check not wanted any more')
            with _cond:
                if slot not in _failed:
                    _failed.add(slot)
                    print(f'foldscout: checks on {slot} failed to run: run here from now on', file=sys.stderr)
            _release(slot)
            slot = _acquire(False)
        p = subprocess.Popen(cmd, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        key = object()
        if group is not None:
            group.add(key, p.kill)
        try:
            out, err = p.communicate()
        finally:
            if group is not None:
                group.remove(key)
        return subprocess.CompletedProcess(cmd, p.returncode, out, err)
    finally:
        _release(slot)


def _threads():
    return jobs() + sum(n for _, n in remotes())


def _within(group, fn, item):
    _here.group = group
    try:
        if group.dead():
            return None
        return fn(item)
    finally:
        _here.group = None


class Ahead:
    """`fn` started on each of `items` (hashable, each once); result(item)
    where the caller would have called fn(item) -- which it is, for an item
    not started, and for every item with one job."""

    def __init__(self, fn, items):
        self.fn, self.futures, self.pool = fn, {}, None
        self.group = _Group(getattr(_here, 'group', None))
        items = list(dict.fromkeys(items))
        if parallel() and len(items) > 1:
            self.pool = concurrent.futures.ThreadPoolExecutor(min(len(items), _threads()))
            for item in items:
                self.futures[item] = self.pool.submit(_within, self.group, fn, item)

    def result(self, item):
        f = self.futures.get(item)
        return self.fn(item) if f is None else f.result()

    def close(self):
        """Nothing more is wanted: what runs is killed, the rest not started."""
        if self.pool is not None:
            if any(not f.done() for f in self.futures.values()):
                self.group.cancel()
            self.pool.shutdown(wait=True, cancel_futures=True)
            self.pool, self.futures = None, {}

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


def ordered(fn, items):
    """[fn(item) for item in items], several at a time."""
    items = list(items)
    if not parallel() or len(items) < 2:
        return [fn(item) for item in items]
    index = list(range(len(items)))
    with Ahead(lambda i: fn(items[i]), index) as ahead:
        return [ahead.result(i) for i in index]
