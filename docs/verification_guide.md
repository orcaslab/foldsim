# Verification guide

A folded simulator is only useful if it is exact: on every
[target cycle](glossary.md#target-cycle), every output equals what the
unfolded RTL produces. This page explains how foldsim shows that, what the
words MATCH, EXACT and H mean in its logs, and what to do when a check fails.

There are four layers of checks. Each one is cheaper and earlier than the
next.

| Layer | What it checks | Tool | Runs in |
|---|---|---|---|
| 1. Unit and pass tests | each pass's output, and small simulators against their RTL | `check-foldsim` (`test/`), `check-foldsim-shell` (`shell/test`) | minutes |
| 2. The design gate | a design's simulator against its own unfolded RTL, port by port, every cycle | `tools/foldsim/foldsim_gate.py` | seconds to hours |
| 3. The H check | the gate's measured host cycles per target cycle against what the compiler promised | `tools/foldsim/foldsim_h_check.py` | seconds |
| 4. Application runs | a program on the simulator inside the kernel [shell](glossary.md#shell), in Verilator, then on the card | the target project's harness, the in-process emulator `shell/emul/foldsim_emul.cpp` | hours |

Results of the fourth layer for Vortex are in [results.md](results.md).

## Terms

| Term | Meaning in this code base |
|---|---|
| **MATCH** | printed by `foldsim_gate.py compare` (`compare`) when the reference trace and the simulator trace are identical on every compared cycle: `MATCH <n> cycles` |
| **MISMATCH** | the first cycle where they differ, with the output ports that differ: `MISMATCH cycle <t>: <ports> (ref <hex>, sim <hex>)`; or a different number of cycles: `MISMATCH: <a> reference cycles, <b> simulated` |
| **TIMEOUT** | printed by the generated `gate_sim` testbench when the simulator has not produced `+cycles` output tokens within `+maxcyc` host cycles (default `T * 4096 + 100000`) |
| **H** | host cycles per target cycle: `SIM <T> cycles in <C> host cycles, H <C/T>` ([glossary.md#h](glossary.md#h)) |
| **II** | the static schedule's frame length in host cycles: `foldsim-fold-static: II = N`, also the first line of `<out>/schedule.txt` ([glossary.md#ii](glossary.md#ii)) |
| **EXACT** | an application-level verdict: the program run on the folded simulator gives the same results as on the unfolded RTL, and the counters it reports (instructions and target cycles, for Vortex) are identical. See [EXACT](#exact-application-runs) below ([glossary.md#exact](glossary.md#exact)) |

MATCH is the stronger statement: it compares every output token on every
cycle. EXACT compares what the application observes. A design is called
exact when its gate MATCHes and its applications are EXACT.

## Layer 1: the test suites

```sh
ninja -C build check-foldsim check-foldsim-shell check-beacon
```

(from the repository's `README.md`)

- `check-foldsim` runs the lit suite under `test/`. `test/Transforms` checks
  each pass's IR with FileCheck. `test/Driver` checks the driver and its
  Python tools. `test/Simulation` builds simulators with `firtool`, runs them
  with Verilator and compares them with their RTL. Most simulation tests use
  a testbench in `test/Simulation/Inputs` (for example `tb_late.sv`) that
  drives the unfolded design and the simulator side by side and prints
  `MATCH` or a mismatch.
- `check-foldsim-shell` runs `shell/test/Makefile`. Its main test,
  `shell/test/foldsim_mem/main.cpp`, drives the memory endpoint
  (`shell/rtl/foldsim_mem.sv`) and checks every response against the
  normative DRAM bank model (`shell/model/dram_bank_model.h`), once per
  endpoint configuration (`VARIANTS := base staged spec spec2 s8 spec_s8
  spec2_s8 ch2`). It prints `PASSED!` or `FAILED: <n> check(s)`. The same
  Makefile also runs the fixed engines (`run-vmem_engine`) and the
  virtual-memory port (`run-vport`).

A test that needs Verilator, SciPy or TOML support is *unsupported*, not
failed, when that feature is missing (`test/lit.cfg.py`). Read the suite's
summary, not only its exit status.

## Layer 2: the design gate

`tools/foldsim/foldsim_gate.py` is a cycle-exactness gate for any design. It
knows the design only by its top's ports, which it reads from the
generation's `foldsim_sim.json`. It has four commands (its docstring):

```
foldsim_gate.py tb --sim-json <foldsim_sim.json> --clock <port> --out <dir>
foldsim_gate.py ports --sim-json <foldsim_sim.json> [--clock <port>]
foldsim_gate.py stim <out.hex> --sim-json <foldsim_sim.json> --cycles T [--seed S]
                [--reset NAME:N[:low]]
foldsim_gate.py compare <ref trace> <sim trace> --sim-json <foldsim_sim.json> [--skip N]
```

### How it works

```mermaid
flowchart LR
  S[stimulus file: one line of inputs per target cycle] --> R[gate_ref: the unfolded top, one target cycle per clock]
  S --> M[gate_sim: foldsim_sim on the same tokens, channels stalled at random]
  R --> RT[ref.trace: one line of outputs per cycle]
  M --> MT[sim.trace: the same format]
  RT --> C[foldsim_gate.py compare]
  MT --> C
  C --> V{MATCH or MISMATCH}
```

`foldsim_gate.py tb` writes two Verilator testbenches (`ref_tb` and `sim_tb`
in `tools/foldsim/foldsim_gate.py`):

- `gate_ref.sv`, module `gate_ref`. It instantiates the unfolded top and
  clocks it once per target cycle. Each cycle it applies one line of the
  stimulus file (`+stim=<file>`, hex: the inputs concatenated in the order of
  `foldsim_sim.json`) and writes the outputs as one line to `+trace=<file>`.
  It ends with `REF <T> cycles`.
- `gate_sim.sv`, module `gate_sim`. It instantiates `foldsim_sim` and feeds
  each input channel its next token from the same stimulus. On each host
  cycle, each input valid and each output ready is low with probability
  `+stall=<percent>`. With `--bubbles` the `advance` input is low with
  probability `+bubble=<percent>`. It records the output tokens in the same
  format and ends with `SIM <T> cycles in <C> host cycles, H <C/T>`.

The randomness comes from `$urandom`, seeded by Verilator's
`+verilator+seed+<n>`. A different seed gives a different stall pattern, not
different data.

`foldsim_gate.py compare` reads both traces line by line, skips the first
`--skip` cycles, and prints `MATCH` or the first `MISMATCH`. It returns 0 on
a match and 1 otherwise.

`foldsim_gate.py stim` writes a random stimulus: each input uniform, except
the inputs named with `--reset NAME:N[:low]`, which are held active for the
first `N` cycles. A design with a meaningful workload writes its own stimulus
instead. The PicoRV32 example uses `examples/picorv32-array/stim.py`, which
reads the layout from `foldsim_gate.py ports`.

### Why stalls and bubbles

A simulator runs inside a shell whose memory and host channels are not
always ready. Stalls test that every channel's valid/ready handshake is
honoured: a token is never lost, duplicated or taken early. Bubbles (idle
slots in the frame, from `advance` low) test the static schedule's
behaviour when a slot must wait, for example for an off-chip memory read.
A correct simulator gives the same trace with any stall and bubble pattern.
Only H changes.

### Running it: the test suite's gate

`test/Simulation/manifest-gate.test` is the reference use. Its RUN lines:

```sh
foldsim --manifest %S/../Driver/Inputs/manifest/tree-arb.toml --out %t --bubbles > /dev/null 2>&1
python3 %foldsim_tools/foldsim_gate.py tb --sim-json %t/foldsim_sim.json --clock clk --out %t --max-cycles 1024
python3 %foldsim_tools/foldsim_gate.py stim %t/stim.hex --sim-json %t/foldsim_sim.json --cycles 400 --reset rst:2 --seed 1
%verilator --binary --timing -Wno-fatal -Wno-lint --top-module gate_ref -Mdir %t/ref %t/gate_ref.sv top.sv > %t/ref.log 2>&1
%verilator --binary --timing -Wno-fatal -Wno-lint --top-module gate_sim -Mdir %t/sim %t/gate_sim.sv %t/foldsim_sim.sv > %t/sim.log 2>&1
%t/ref/Vgate_ref +cycles=400 +stim=%t/stim.hex +trace=%t/ref.trace | FileCheck %s --check-prefix=REF
%t/sim/Vgate_sim +cycles=400 +stim=%t/stim.hex +trace=%t/sim.trace +stall=30 +bubble=20 +verilator+seed+3 | FileCheck %s --check-prefix=SIM
python3 %foldsim_tools/foldsim_gate.py compare %t/ref.trace %t/sim.trace --sim-json %t/foldsim_sim.json --skip 4 | FileCheck %s
```

The test then runs the simulator on a second stimulus and checks that
`compare` reports a `MISMATCH`: the gate must be able to fail.

`--skip 4` ignores the first cycles, while reset is held (`--reset rst:2`).
`--max-cycles` sizes the testbenches' stimulus arrays (default `1 << 20`
target cycles).

### Running it: the PicoRV32 example

`examples/picorv32-array/gate.sh` wraps the same steps for a real workload:

```sh
cd examples/picorv32-array
./fetch.sh                         # PicoRV32 at a pinned commit, into upstream/ (unmodified)
RISCV_PREFIX=riscv64-unknown-elf- ./gate.sh ../../build/bin out 100000
```

It runs the simulator four times, with `stall:bubble:seed` settings
`0:0:1 30:0:2 0:30:3 30:30:4` (the default `RUNS`), and prints one line per
run:

```
SIM 100000 cycles in 618372 host cycles, H 6.18
stall 30 bubble 0: MATCH 100000 cycles
```

To try other settings, pass them after the cycle count:
`gate.sh <bin> <out> <T> <stall:bubble:seed> ...`. The script also passes
`+verilator+rand+reset+0` and builds both sides with
`--x-initial unique`, so uninitialized state does not differ between the two
runs. See [getting_started.md](getting_started.md#step-6-fold-and-gate-the-picorv32-demo)
for the full expected output.

## Layer 3: the H check

H is the simulator's cost per target cycle. With no stalls and no bubbles, a
static simulator whose state is on chip takes exactly its II per target
cycle, plus a few host cycles at start. The PicoRV32 gate shows
`600001 host cycles` for 100,000 cycles at II 6.

`tools/foldsim/foldsim_h_check.py` checks a measured H against the
compiler's promise:

```
foldsim_h_check.py <gen dir> <gate H> [--tol 0.01]
```

What it reads (the script itself, 30 lines):

- the II, from `<gen dir>/gen/schedule.txt` (`II = N`);
- the `--state auto` projection, from the line
  `state auto: frame <f> (II <ii>), H at most <N>` in `<gen dir>.log`,
  `<gen dir>/*.log` or `<gen dir>/gen/*.log`;
- whether the design has virtual memories: a `FOLDSIM_VMEM_COUNT` define in
  `<gen dir>/gen/foldsim_sim.vh`.

The bound is the larger of the II and the projection. The verdict:

| Output | Exit status | Meaning |
|---|---|---|
| `... : OK (+x host cycles a frame)` | 0 | H at most `bound * (1 + tol)` |
| `... : OVER (+x host cycles a frame)` | 1 | H above the bound: a cost per frame that nobody priced |
| `h_check: <dir>: no II / projection` | 2 | nothing to compare with |
| `... [virtual memories: reported only]` | 0 | the design keeps memories in HBM; stalls there depend on the workload and the memory latency, so the bound is reported, not enforced |

Note that `<gen dir>` is the directory that *contains* `gen/`, as image and
gate scripts lay it out, not the `--out` directory itself.

An OVER verdict with a MATCH is not a correctness bug. It is a performance
bug: some link, memory or bubble costs host cycles the schedule did not
plan. Find it before building an image, since H multiplies every run's wall
time.

## Layer 4: application runs

### The in-process emulator

`shell/emul/foldsim_emul.cpp` runs the whole kernel (the shell's top
`foldsim_afu`, the simulator and its memory endpoints) in Verilator, in the
host program's process. It plays the device memory on the kernel's AXI4
ports. A target project's host runtime links it instead of the card driver;
see [host_runtime.md](host_runtime.md).

It reads these environment variables (`foldsim_emul.cpp`, the constructor's
`env_or` calls and `getenv`):

| Variable | Default | Meaning |
|---|---|---|
| `FOLDSIM_EMUL_MEM_LATENCY` | 100 | memory latency in kernel cycles |
| `FOLDSIM_EMUL_MMIO_CYCLES` | 250 | cycles per register access |
| `FOLDSIM_EMUL_STALL` | 0 | percent of cycles AWREADY, WREADY and ARREADY are low, and a due response is held back |
| `FOLDSIM_EMUL_MEM_JITTER` | 0 | each answer up to this many cycles later than the latency (in order per port) |
| `FOLDSIM_EMUL_STALL_FROM` | 0 | stress only masters from this index up |
| `FOLDSIM_EMUL_SEED` | 1 | the stress's random seed |
| `FOLDSIM_EMUL_TRACE` | unset | file: which classes finish a thread |
| `FOLDSIM_EMUL_AXI_TRACE` | unset | file: the kernel's memory ports, one line per transaction |
| `FOLDSIM_EMUL_REG_TRACE` | unset | file: register accesses |
| `FOLDSIM_EMUL_VCD` | unset | file: a waveform (in a trace-enabled build) |

### Stressed memory

With `FOLDSIM_EMUL_STALL` or `FOLDSIM_EMUL_MEM_JITTER` set, the emulator
behaves as a slow but legal AXI4 slave (the comment above `stressed` in
`foldsim_emul.cpp`):

- the ready signals drop at random;
- a read's data beats and a write's B response are raised at random once
  due, and held until taken, as AXI requires;
- each answer comes up to `JITTER` cycles late, in order per port;
- a write reaches memory only at its B; a read takes memory when its AR is
  taken.

A design that relies on a memory faster, readier or more eager than AXI
promises fails here. A gate with stressed memory and several memory
latencies is the strongest Verilator evidence before an FPGA run. The shell's
own reset and drain logic is tested the same way, against
`test/Simulation/Inputs/axi_stress_mem.sv` (in `afu-drain-reset.test` and
`vmem-reset.test`).

### EXACT: application runs

An application gate runs the same program twice:

- on the **reference**: the unfolded RTL of the design, simulated (for
  Vortex, its own RTL simulation);
- on the **fold**: the generated simulator inside the kernel shell, under the
  emulator.

The verdict is EXACT when the program's own output check passes on both and
the counters it reports are identical. For Vortex the harness compares the
instructions retired and the target cycles taken. A gate line of that form
reads, for example:

```
EXACT: sgemm_tcu -m 128 -n 128 -k 128: ref (19520, 16584) fold (19520, 16584) H 128.02
```

`(19520, 16584)` is (instructions, target cycles). Equal target cycles mean
the fold reproduced the RTL's timing, not only its function.

The application harness belongs to the target project, not to foldsim. The
repository's `README.md` names Vortex's: `hw/rtl/afu/foldsim/target`,
`hw/syn/foldsim`, `sim/foldsim` and `sw/runtime/foldsim` in the Vortex
repository. On the card the same program and the same comparison run on the
V80; see [v80_bringup.md](v80_bringup.md).

## Checks on the generated netlist

These do not run the simulator. They catch problems that would only show up
in Vivado, so they belong before any image build.

| Tool | Checks | Exit status |
|---|---|---|
| `tools/foldsim/foldsim_xcheck.py <foldsim_sim.mlir>` | every edge between SLR groups is registered: its value comes through wiring alone from registers, memory read data, constants or the simulator's ports. A comb op on the way is a LOGIC edge, a cross-SLR path with logic before the crossing | 0 all registered, 1 otherwise |
| `tools/foldsim/foldsim_sv_limits.py <file.sv>...` | no declared variable is larger than `--max-bits` (Vivado's limit, 1,000,000 bits; error Synth 8-4556) | 0 no error, 1 otherwise |
| `tools/foldsim/foldsim_ctrl_check.py <foldsim_sim.sv>` | the write-enable control sets of the LUT memories per SLR group; see [cost_model.md](cost_model.md#control-sets) | 0, or 1 on REFUSE |
| `tools/foldsim/foldsim_mc_judge.py <endpoints.csv> <foldsim_sim.json>` | multicycle paths are inside their constraints; counts end points at or above `--min-levels` (default 12); see [beacon_integration.md](beacon_integration.md) | 0, or 1 on a path outside the constraints |

## Reading a gate log

A gate log has three parts. Read them in this order.

1. **The generation.** The compiler's log (`out/gen.log` in the example).
   Find `foldsim-fold-static: II = N` and `foldsim: <model> xN, ...`. The II
   is the H you should expect without stalls. If `--state auto` ran, the
   `state auto: frame ..., H at most N` line is the projection.
   Warnings such as `foldsim: WARNING: the SLL check refuses this netlist`
   do not stop the gate but will matter for an image; see
   [multi_slr.md](multi_slr.md).
2. **The reference.** `REF <T> cycles`. If this line is missing, the
   reference did not build or did not finish: read `ref.build.log` in the
   example's output directory.
3. **Each simulator run.** A `SIM` line and a compare line per setting:
   - `H` without stalls or bubbles should be the II (plus the start-up
     cycles). With stalls or bubbles it is larger.
   - `MATCH <n> cycles` is a pass for that setting. `n` is `T` minus
     `--skip`.

A gate passes only when every setting MATCHes. One MATCH with stalls off is
not enough: many scheduling bugs show only under stalls or bubbles.

## When the gate fails

| Symptom | What it usually means | Next step |
|---|---|---|
| `MISMATCH cycle t: <ports>` with stall 0 bubble 0 | a functional difference: a pass changed the design's behaviour | find the earliest cycle; run with fewer classes or fewer copies to isolate the class; compare with an unfolded build (no positional classes) |
| MATCH at stall 0 but MISMATCH with stalls | a channel handshake bug: a token taken twice, dropped or taken before valid | look at the channels named in the mismatch; reproduce with the same `+verilator+seed+<n>` |
| MATCH without bubbles but MISMATCH with bubbles | a slot that moves when it should wait, or a value that moves in an idle slot | check the classes that read off-chip state; see [state_and_memory.md](state_and_memory.md) |
| `TIMEOUT after N host cycles` | the simulator deadlocked or livelocked: an output channel stopped producing tokens | check the last cycles of the trace; a design with an environment loop may need `--env-sinks` for outputs no token depends on |
| `MISMATCH: a reference cycles, b simulated` | the simulator stopped early (timeout) or the trace files differ in length | rerun and check the `SIM` line |
| H OVER, outputs MATCH | a performance bug, not a correctness bug | see [Layer 3](#layer-3-the-h-check) |
| Verilator build error in `sim.build.log` | generated SV that Verilator rejects | read the log; check `foldsim_sv_limits.py` for huge declarations |

The traces are plain hex, one line per target cycle, in the port order of
`foldsim_gate.py ports`. You can diff them directly.

## What counts as evidence

Each result in [results.md](results.md) is labelled with where it ran:

- **Verilator gate**: the design gate or an application gate in simulation.
  It proves exactness on the workloads run, at Verilator's speed.
- **Vivado**: synthesis, placement and routing reports. They prove fit and
  timing closure. They prove nothing about exactness.
- **V80 card**: the image on the FPGA. It proves the image is exact on the
  workloads run at the clock it was built for.

A design is ready for an image only after its Verilator gates are exact. An
image's card run repeats the application checks; it does not replace the
gate.
