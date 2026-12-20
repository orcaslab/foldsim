#!/usr/bin/env python3
# cpu-host-affinity.test's checker: runs affinity_tb on CPU sets taken from
# this process's allowed CPUs and checks the engine's rule for the calling
# thread. Workers are pinned, one CPU each; the calling thread's set becomes
# the CPUs of no worker's core (SMT siblings included) if there are two or
# more, else those of no worker if two or more, else stays as it was.
# A case the machine has too few CPUs (or cores) for is skipped.
import os
import subprocess
import sys

tb = sys.argv[1]


def cpulist(s):
    out = set()
    for part in s.strip().split(','):
        if not part:
            continue
        a, _, b = part.partition('-')
        out.update(range(int(a), int(b or a) + 1))
    return out


def topo(c, f):
    try:
        return open(f'/sys/devices/system/cpu/cpu{c}/{f}').read()
    except OSError:
        return None


def siblings(c):
    s = topo(c, 'topology/thread_siblings_list')
    return cpulist(s) if s else {c}


def llc(c):
    s = topo(c, 'cache/index3/shared_cpu_list')
    return min(cpulist(s)) if s else c


allowed = sorted(os.sched_getaffinity(0))
# the engine's order: one last-level cache first, physical cores before siblings
order = sorted(allowed, key=lambda c: (llc(c), 0 if min(siblings(c)) == c else 1, c))
cores = [c for c in order if min(siblings(c)) == c]
smt = {c: sorted(siblings(c) - {c}) for c in cores}

cases = []   # (name, cpu set, threads)
if len(cores) >= 4:
    cases.append(('4 cores, 3 threads', cores[:4], 3))
if len(cores) >= 6:
    cases.append(('6 cores, 4 threads', cores[:6], 4))
if len(cores) >= 3:
    cases.append(('3 cores, 3 threads (one CPU left: unchanged)', cores[:3], 3))
if len(order) >= 2:
    cases.append(('2 CPUs, 4 threads (workers wrap: unchanged)', order[:2], 4))
pairs = [c for c in cores if smt[c] and smt[c][0] in allowed]
if len(pairs) >= 2:
    a, b = pairs[:2]
    cases.append(('2 cores and their siblings, 3 threads (no free core: no worker CPU)',
                  [a, b, smt[a][0], smt[b][0]], 3))
if len(pairs) >= 3:
    a, b, c = pairs[:3]
    cases.append(('3 cores and their siblings, 4 threads',
                  [a, b, c, smt[a][0], smt[b][0], smt[c][0]], 4))

bad = 0
for name, cpus, threads in cases:
    cpus = set(cpus)
    env = dict(os.environ, FSIM_THREADS=str(threads))
    for k in ('FOLDSIM_CPU_CPUS', 'FSIM_CPUS', 'FOLDSIM_CPU_PIN', 'FSIM_PIN'):
        env.pop(k, None)
    out = subprocess.run([tb], env=env, capture_output=True, text=True,
                         preexec_fn=lambda: os.sched_setaffinity(0, cpus)).stdout
    caller = next((cpulist(l.split()[1]) for l in out.splitlines() if l.startswith('caller ')), None)
    workers = [cpulist(l.split()[1]) for l in out.splitlines() if l.startswith('thread ')]
    if caller is None or len(workers) != threads - 1 or any(len(w) != 1 for w in workers):
        print(f'FAIL {name}: unexpected output: {out!r}')
        bad += 1
        continue
    wcpu = set().union(*workers)
    no_core = cpus - set().union(*(siblings(w) for w in wcpu)) - wcpu
    no_cpu = cpus - wcpu
    want = no_core if len(no_core) >= 2 else no_cpu if len(no_cpu) >= 2 else cpus
    ok = caller == want and (caller == cpus or (len(caller) >= 2 and not caller & wcpu))
    print(f'{"ok" if ok else "FAIL"} {name}: caller {sorted(caller)}, workers {sorted(wcpu)}, expected {sorted(want)}')
    bad += not ok
print(f'affinity: {len(cases)} cases, {bad} failed')
sys.exit(1 if bad else 0)
