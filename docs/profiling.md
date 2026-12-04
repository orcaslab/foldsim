# Profiling the target (FOLDSIM_PROFILE)

FoldSim can count, trace and check what the target does while it runs folded, without changing what it
computes or how fast it runs. The profiling is built only with

    cmake ... -DFOLDSIM_PROFILE=ON

A build without it is FoldSim as before: no pass, port or register of the profiling exists, the driver's
output for every design is byte for byte the same, and the profiling options are refused by name
("FOLDSIM_PROFILE's ..., which this foldsim is built without"). A build with it and a run without
`--profile` (or any option below) also leaves the output unchanged.

The comments in the code number the parts as in this table.

| Part | What | Switches |
|---|---|---|
| C1 | Events: a tap file and RTL attributes, covers | `--events FILE`, `(* foldsim_event *)`, `cover property` |
| C2/C3 | Observers folded with their class, sampled at exact target cycles, drained as a stream | `--profile`, `--profile-width`, `--profile-tick-bits`, `--profile-stall`, `--profile-row-store`, `--profile-row-read` |
| C4 | Structural events of every model (no annotation) | `--profile-structural active,toggles,memports,links`, `--profile-toggles-chunk` |
| C5 | The design's own counters read out of band | `--lift-counters dead\|watch\|cut`, `--split-counters` |
| C6 | Trace records, the ring in device memory, the compact form | `foldsim_kind = "trace"`, `--trace-depth`, `--profile-ring`, `--trace-compact` |
| C7 | Triggers and windows, host values | `foldsim_cycles`, `--profile-trigger-window`, `--profile-trigger-latency` |
| C8 | Host tools | `foldsim_profile.py`, `foldsim_profile_table.py`, `_heatmap.py`, `_topdown.py`, `_stacks.py`, `foldsim_trace.py` |
| C9 | Asserts, assumes, prints, monitors | `assert property`, `$display`, `--profile-prints`, `--profile-assert-stop` |
| C10 | State snapshots, readout, restore and replay | `--snapshot`, `--snapshot-port`, `--snapshot-restore`, `--hold-at`, `foldsim_snapshot.py`, `foldsim_replay` |
| C15 | The simulator's own host cycles by cause | `--profile-self` |

## Observers

An observer is a register of the target that nothing of the target reads, named
`foldsim_obs_<kind>__<label>`. The kinds:

| Kind | Holds | The host reads |
|---|---|---|
| `acc` | a sum of increments (an event's count) | the total, unwrapped |
| `hist<k>` | one bin of a histogram | the total of the bin |
| `val` | a value sampled as it is | the value |
| `max`, `min` | a high (low) water mark | the mark |
| `cnt` | a design's own counter, lifted (C5) | the value |
| `reg` | a live register of the target sampled in place (`--lift-counters watch`) | the value |

The events file (C1, `foldsim_events.py`), the RTL's attributes and covers, the structural events (C4) and
the counter lifting (C5) all make observers; a design may also write them by hand. `foldsim-observers`
checks that the target reads none of them and gives each model a target-cycle counter
(`--profile-tick-bits`). The observers are folded with their class like any other state: one store a copy,
an entry an instance.

## Sampling and the stream

The simulator samples every instance's observers at the target cycles T with
`((T ^ prof_phase) & prof_mask) == 0` while `prof_enable` is high, and moves the rows onto a stream of
64-bit words (`prof_valid` / `prof_ready` / `prof_bits`). A record is a header {kind [63:60], source
[59:48], instance [47:28], payload words [27:20], T [19:0]} and its payload. Kinds: 1 a row of observers,
2 a trace record, 5 the simulator's self record, 6 a snapshot readout's words, 7 a batch of trace records.
`<out>/foldsim_sim.json` `profile` lists every source, its instances and its row's fields; `max_period_log2`
is the longest sampling period at which no accumulator can wrap twice between two samples.

The stream never holds the target back: a row with no room is dropped and counted (`prof_lost`,
`prof_lost_count`). With `--profile-stall` (and `--bubbles`) the simulator instead asks for bubbles while a
queue is nearly full (`prof_hold`), so the profile is exact at any drain rate and the target is slowed by
exactly those bubbles.

On a card the kernel's PROF block (`shell/rtl/foldsim_prof.sv`, at `0x2000` of the control port) holds the
settings and a FIFO of the words, which the host pops by MMIO or, with `--profile-ring`, reads from a ring in
device memory. The registers are in [shell.md](shell.md) ("The PROF block") and `shell/include/foldsim_regs.h`;
`shell/include/foldsim_prof.h` is the host side.

## The CSV

`foldsim_profile.py decode --json <out>/foldsim_sim.json profile.bin` writes a line a sample, instance and
field:

    config,target_cycle,class,copy,instance,path,label,kind,value

`config` is the run's name (`--config`, `-` by default), `value` the cumulative total over target cycles
[0, target_cycle) for the counting kinds (acc, hist bins, self) and the sampled value for the others.
`--raw` gives the sampled bits, as `refgen`'s reference bench prints them for the unfolded RTL. The table,
heatmap and top-down tools read this CSV; a value `absent` (an instance a run does not have) stays absent.

## The build's check

Every `--profile` build checks that the models with their observers removed (`foldsim-strip-observers`)
are the models of the same build without `--profile`, flattened and normalized, and refuses the build by
name if they are not. Two sides that hold the same operations in another order pass; anything else is
refused. The plain side is built beside the rest of the build.

## Cost

Development measurements, Beacon (versal, unrouted) unless marked Vivado; a chain of 64 leaves, E observers a
leaf, plain and profiled builds at the same configuration.

| Kind | Fixed LUT | LUT / event | FF / event | BRAM at E=16 | II plain = profiled |
|---|---|---|---|---|---|
| acc (16-bit accumulator) | 123 | 34.8 | 35.2 | +4.0 | 64 = 64 |
| val | 157 | 7.4 | 9.5 | +1.5 | 64 = 64 |
| hist (4 bins) | 128 | 133.5 | 143.0 | +15.0 | 64 = 64 |
| cnt (lifted) | 128 | 31.3 | 38.6 | +3.0 | 64 = 64 |
| watch | 163 | 3.3 | 8.1 | +2.5 | 70 = 70 |
| trace (16-bit field) | 139 | 39.0 | 39.3 | +16.0 | 64 = 64 |
| self (`--profile-self`) | 389 | 34.2 | 35.0 | +4.0 | 64 = 64 |
| toggles (structural, whole class) | 242 | - | - | +1.0 | 64 = 64 |

- The frame (II) is the same in every profiled build; logic levels are the same except for structural
  `toggles` (+9 levels, a population count over the state bits; `--profile-toggles-chunk 8` brings it to
  about 300 MHz in Vivado, WNS -1 ps) and `active` (+2).
- Vivado (xcv80, OOC synthesis, 300 MHz), 16 accumulators a leaf: 678 -> 1,524 LUT, 0 -> 4 BRAM, WNS 0.899 ->
  0.886 ns; histograms 678 -> 3,655 LUT; trace 678 -> 2,463 LUT, WNS 0.896 ns.
- On a large design (Vortex, 4 cores x 32 threads, 46 fields of its own performance counters, watched):
  +0.59 % LUT, no block RAM, II and levels unchanged; `--profile-self` there costs +0.08 % LUT.
- The kernel's ring (`--profile-ring`): foldsim_prof 345 -> 673 LUT in Vivado; the simulator is the same.
- Off (no `--profile`, or a build without FOLDSIM_PROFILE): zero; the output is byte-identical.

## Limits

See [limitations.md](limitations.md) sections 9-11: counts over a cycle from uninitialised state, what a state
restore refuses, what a split of a counter refuses.
