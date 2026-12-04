#!/usr/bin/env python3
"""shell-snapshot.test (C10): the kernel's snapshots against the RTL.

    snap_replay.py --tools <dir> --verilator <v> --gen <gen> --work <dir> --run <run.txt> --stream <profile.bin>
                   -f <design's file list>

run.txt is foldsim_snap_host's: `<go cycle> <c1> <F1> <F2> ...`. The RTL's stimulus is Kern's run under the control
endpoint (prof_kernel/kern.sv, as tb_prof_kern.sv drives it): rst the first 64 target cycles, go at the go cycle,
every other input 0. For each F: foldsim_snapshot.py replay of the kernel's readout at F (STATE-MATCH: the RTL's own
state at F; REPLAY-MATCH and end STATE-MATCH over the window to the next F, or 20 cycles after the last; SIM-STATE-
MATCH: the replay's state at the next F against the kernel's own readout there). And, as a control that the
comparison tells one target cycle apart, the first snapshot against the RTL's state at F - 1 and F + 1 (must
differ: OFF-BY-ONE-MISMATCH). --rle: the stimulus written run-length (the harness's `<hex>*<n>` lines).
--state-unknown: the run's state at cycle 0 is not known (the host reset the kernel after the target had run,
foldsim_snap_host --kreset): each replay with --state-unknown (what depends on the state at cycle 0 refused by name,
NOT-DEFINED), and the control without those elements."""
import argparse
import os
import subprocess
import sys


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--tools', required=True)
    ap.add_argument('--verilator', required=True)
    ap.add_argument('--gen', required=True)
    ap.add_argument('--work', required=True)
    ap.add_argument('--run', required=True)
    ap.add_argument('--stream', required=True)
    ap.add_argument('-f', dest='lists', action='append', default=[])
    ap.add_argument('--rle', action='store_true', help='the stimulus run-length (`<hex>*<n>` lines)')
    ap.add_argument('--state-unknown', action='store_true', help='the state at cycle 0 not known')
    # (Other arguments go to each replay as they are: --set, --define. Device memory (C10-D): the host's read of
    # the region at the k-th F, vmem_<k>.bin beside the run file, when there is one.)
    a, extra = ap.parse_known_args()
    snap = [sys.executable, os.path.join(a.tools, 'foldsim_snapshot.py')]
    sim_json = os.path.join(a.gen, 'foldsim_sim.json')
    go, c1, *fs = (int(x) for x in open(a.run).read().split())
    os.makedirs(a.work, exist_ok=True)
    stim = os.path.join(a.work, 'stim.hex')
    cycles = c1 + 2
    subprocess.run(snap + ['stim', '--sim-json', sim_json, '--cycles', str(cycles), '--set', 'rst=1:0:64',
                           '--set', f'go=1:{go}:{go + 1}', '-o', stim] + (['--rle'] if a.rle else []), check=True)
    bad = 0
    for k, f in enumerate(fs):
        nxt = fs[k + 1] if k + 1 < len(fs) else None
        window = (nxt if nxt is not None else min(f + 20, cycles - 1)) - f
        work = os.path.join(a.work, f'r{k}')
        cmd = snap + ['replay', '--gen', a.gen, '--work', work, '--verilator', a.verilator, '--stim', stim,
                      '--words', a.stream, '--at', str(f), '--window', str(window)] + \
            (['--next', a.stream] if nxt is not None else []) + [x for l in a.lists for x in ('-f', l)] + extra + \
            (['--state-unknown'] if a.state_unknown else [])
        vmem = lambda j: os.path.join(os.path.dirname(a.run), f'vmem_{j}.bin')
        if os.path.exists(vmem(k)):
            cmd += ['--device-memory', vmem(k)] + (['--next-device-memory', vmem(k + 1)] if nxt is not None else [])
        r = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        sys.stdout.write(r.stdout)
        bad |= r.returncode != 0
        if k == 0 and r.returncode == 0:
            # The control: the same snapshot against the RTL a target cycle earlier and later.
            args = subprocess.run(snap + ['args', 'ref', '--sim-json', sim_json], check=True, stdout=subprocess.PIPE,
                                  text=True).stdout.split()
            ref = [os.path.join(work, 'ref', 'replay')] + args
            for off in (f - 1, f + 1):
                dump = os.path.join(work, f'ref_{off}.txt')
                subprocess.run(ref + ['+stim=' + stim, '+verilator+rand+reset+0', '+from=0', f'+cycles={cycles}',
                                      f'+dump_at={off}', '+dump=' + dump], check=True, stdout=subprocess.DEVNULL)
                nd = ['--not-defined', os.path.join(work, f'not_defined_{f}.txt')] if a.state_unknown else []
                c = subprocess.run(snap + ['compare', os.path.join(work, f'snap_{f}.txt'), dump] + nd,
                                   stdout=subprocess.PIPE, text=True)
                last = c.stdout.strip().splitlines()[-1]
                ok = c.returncode != 0 and last.startswith('STATE-MISMATCH')
                print(f'at {f}: against the RTL at {off}: ' + ('OFF-BY-ONE-MISMATCH ' if ok else 'NOT TOLD APART ')
                      + last)
                bad |= not ok
    print('FAILED' if bad else 'PASSED')
    return 1 if bad else 0


if __name__ == '__main__':
    sys.exit(main())
