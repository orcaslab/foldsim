# foldsim

foldsim (FAME Optimizing Library for Device SIMulation) compiles a
SystemVerilog design into a FAME-5 simulator for an FPGA. The units a design
replicates (cores, issue slices, execution units) are *folded*: each class of
identical instances becomes one physical copy that simulates its instances in
turn, one thread per host cycle, and the copies talk over a token fabric. A
GPU that does not fit on an FPGA as RTL runs on one as a simulator,
cycle-exact to the RTL.

foldsim builds on [CIRCT](https://circt.llvm.org), the way POCL builds on
LLVM: CIRCT imports and lowers the design (`circt-verilog`, `circt-opt`,
`firtool`), and foldsim adds the passes that build the simulator. It uses
[Beacon](https://github.com/orcaslab/beacon) (a submodule, `third_party/beacon`)
for logic levels and area before synthesis: Beacon's mapping sizes a fold's
pipeline stages (`stage-levels-mapped`) and prices a class's area
(`--degree-estimator beacon-area`).

**Versions.** CIRCT: [orcaslab/circt](https://github.com/orcaslab/circt)
`main` (`ab733d13d`), which carries the CIRCT changes foldsim needs on top of
llvm/circt. Beacon: the commit of the `third_party/beacon` submodule.

**Related repositories:** [orcaslab/circt](https://github.com/orcaslab/circt),
[orcaslab/beacon](https://github.com/orcaslab/beacon),
[orcaslab/firesim](https://github.com/orcaslab/firesim) (the FireSim
baseline foldsim is compared with, on the V80),
[orcaslab/slash](https://github.com/orcaslab/slash) (the V80 shell and
runtime images run on), and [Vortex](https://github.com/vortexgpgpu/vortex),
the GPU foldsim folds.

## Contents

| Path | What |
|---|---|
| `lib/Transforms` | the passes: `foldsim-extract-models`, `foldsim-fuse-models`, `foldsim-fame5`, `foldsim-compose`, `foldsim-fold-static`, ... |
| `third_party/beacon` | Beacon: `beacon-map`, `beacon-estimate-timing` and `beacon-estimate-area` (logic levels and area before synthesis), its `beacon` driver and `beacon-opt` |
| `tools/foldsim-opt` | runs them, with Beacon's passes and CIRCT's HW, Comb, Seq, SV and Synth passes |
| `tools/foldsim` | the driver: design in, simulator out; `foldsim-lift`, plain-port boundaries for interface-port units; the fold-degree search, priced by `beacon-estimate-area` |
| `shell/rtl` | the FPGA shell around a simulator: the control endpoint (target reset, start, register writes, busy), a memory endpoint per AXI4 port with its DRAM bank timing model, and the token plumbing |
| `shell/include`, `shell/emul` | the shell's register map for a host runtime, and the shell simulated in-process with Verilator |
| `shell/model` | the normative DRAM bank model the memory endpoint implements, in C++ |
| `shell/test` | the memory endpoint against that model, per endpoint configuration (`check-foldsim-shell`); a host of FoldScout's configuration registers on the emulated kernel (`foldsim_cfg`, run by `test/Simulation/shell-config.test`) |
| `examples/picorv32-array` | the quick-start demo: four PicoRV32 tiles folded into one copy, gated cycle-exact against the unfolded RTL |
| `test` | lit tests (`check-foldsim`): the passes' output, and simulators run with Verilator |
| `docs` | the documentation: user guides, architecture, tooling, the V80 platform, results and a glossary ([docs/README.md](docs/README.md)) |

## Quick start: build and run a demo

FoldSim depends on two other projects:
- **CIRCT:** [orcaslab/circt](https://github.com/orcaslab/circt) `main`. FoldSim
  links its libraries and runs its tools: `circt-verilog`, `circt-opt` and
  `firtool`.
- **Beacon:** a git submodule, built together with FoldSim. Beacon also builds
  on that CIRCT.

Steps 1 to 4 build CIRCT; skip them if you already have a build of it (step 4
of its README). Tested on Ubuntu 24.04 (x86-64) with clang 18, CMake 3.31,
Ninja 1.11, Python 3.12, Verilator 5.050 and RISC-V GCC 12.2; also built on
Ubuntu 22.04 with GCC 11.4 and Python 3.10 (`check-foldsim` without Verilator).

**1. Prerequisites.**

```sh
sudo apt-get install -y git cmake ninja-build clang lld python3 ccache curl \
  verilator gcc-riscv64-unknown-elf
```

- **Build:** CMake 3.20 or newer, and clang 16+ or GCC 11+. Without `lld`, set
  `LINKER=gold` in step 3.
- **Python:** 3.10 or newer for the `foldsim` driver. A TOML manifest is read
  with `tomllib` (3.11+) or, on 3.10 (Ubuntu 22.04), `tomli`
  (`sudo apt-get install -y python3-tomli`). Some options need more packages: `foldsim-lift` needs
  `pyslang`, and the state and SLR planners need `numpy` and `scipy`, plus
  `mtkahypar` for the SLR split. The demo needs none of them.
- **Verilator 5:** used by the `check-foldsim` simulation tests and the demo.
  Ubuntu 24.04 packages 5.020; the tests were run with 5.050. If the packaged
  one fails, build Verilator from source.
- **RISC-V GCC:** the demo's workload is freestanding rv32im code. Ubuntu's
  `riscv64-unknown-elf-gcc` builds it (with `RISCV_PREFIX=riscv64-unknown-elf-`),
  as does a `riscv32-unknown-elf-gcc` toolchain (the default prefix).

**2. Clone CIRCT and its LLVM.**

```sh
mkdir -p ~/orcaslab && cd ~/orcaslab
git clone https://github.com/orcaslab/circt.git
cd circt
git submodule update --init --depth 1 llvm
```

**3. Build LLVM and MLIR.**

```sh
J=$(nproc); LINKER=lld
cmake -G Ninja -S llvm/llvm -B llvm/build -DCMAKE_BUILD_TYPE=Release \
  -DCMAKE_C_COMPILER=clang -DCMAKE_CXX_COMPILER=clang++ -DLLVM_USE_LINKER=$LINKER \
  -DLLVM_ENABLE_PROJECTS=mlir -DLLVM_TARGETS_TO_BUILD=host \
  -DLLVM_ENABLE_ASSERTIONS=ON -DLLVM_INSTALL_UTILS=ON -DLLVM_CCACHE_BUILD=ON
ninja -C llvm/build -j$J
```

**4. Build CIRCT** with its SystemVerilog front end (`circt-verilog`).

```sh
cmake -G Ninja -S . -B build -DCMAKE_BUILD_TYPE=Release \
  -DCMAKE_C_COMPILER=clang -DCMAKE_CXX_COMPILER=clang++ -DLLVM_USE_LINKER=$LINKER \
  -DMLIR_DIR=$PWD/llvm/build/lib/cmake/mlir -DLLVM_DIR=$PWD/llvm/build/lib/cmake/llvm \
  -DLLVM_EXTERNAL_LIT=$PWD/llvm/build/bin/llvm-lit \
  -DCIRCT_SLANG_FRONTEND_ENABLED=ON -DLLVM_ENABLE_ASSERTIONS=ON -DLLVM_CCACHE_BUILD=ON \
  -DCMAKE_CXX_SCAN_FOR_MODULES=OFF   # slang's C++20 module scan needs clang-scan-deps
ninja -C build -j$J
export CIRCT=$PWD LLVM_BUILD=$PWD/llvm/build
export PATH=$CIRCT/build/bin:$PATH
```

**5. Build FoldSim and Beacon**, and run their tests. `--recursive` fetches
the Beacon submodule; in an existing clone, run `git submodule update --init`.

```sh
cd ~/orcaslab
git clone --recursive https://github.com/orcaslab/foldsim.git
cd foldsim
cmake -G Ninja -S . -B build -DCMAKE_BUILD_TYPE=Release \
  -DCMAKE_C_COMPILER=clang -DCMAKE_CXX_COMPILER=clang++ -DLLVM_USE_LINKER=$LINKER \
  -DCIRCT_DIR=$CIRCT/build/lib/cmake/circt \
  -DMLIR_DIR=$LLVM_BUILD/lib/cmake/mlir -DLLVM_DIR=$LLVM_BUILD/lib/cmake/llvm \
  -DLLVM_EXTERNAL_LIT=$LLVM_BUILD/bin/llvm-lit
ninja -C build                     # build/bin: foldsim, foldsim-opt, beacon, beacon-opt, ...
ninja -C build check-foldsim check-foldsim-shell check-beacon
export PATH=$PWD/build/bin:$PATH
```

The simulation tests under `test/Simulation` need `verilator` on the `PATH`,
or `-DFOLDSIM_VERILATOR=<path>` at configure time; without it they are
reported unsupported. To install instead of running from the build tree,
use `cmake --install build --prefix <prefix>`.

Out-of-band profiling of the target (`foldsim --profile`: event counters,
traces, triggers, asserts and prints, state snapshots, the simulator's own
host cycles) is built with `-DFOLDSIM_PROFILE=ON`; without it the build and
every simulator are as before. See [docs/profiling.md](docs/profiling.md).

**6. Run the demo:**
[`examples/picorv32-array`](examples/picorv32-array). The design is four
[PicoRV32](https://github.com/YosysHQ/picorv32) cores, each with a private
4 KiB RAM, passing words around a mailbox ring. FoldSim folds the repeated
tile, `pico_tile`, into one physical copy that simulates the four tiles in
turn. Everything the compiler is told about the design is in
`pico_array.toml`.

`gate.sh` does the following:
1. Builds the workload (`sw/work.c`: sort, checksum, sieve and ring exchange)
   with RISC-V GCC.
2. Generates the simulator with `foldsim --manifest pico_array.toml`.
3. Builds both the unfolded RTL and the folded simulator with Verilator.
4. Runs both for the same number of target cycles. The folded simulator runs
   once per stall:bubble:seed setting, with random stalls and bubbles on its
   host-side token channels.
5. Compares every target cycle's outputs.

```sh
cd examples/picorv32-array
./fetch.sh                         # PicoRV32 at a pinned commit, into upstream/ (unmodified)
RISCV_PREFIX=riscv64-unknown-elf- ./gate.sh ../../build/bin out 100000
```

Expected output:

```
foldsim-fold-static: II = 6
foldsim: pico_array_model x1, pico_tile x4
stim: 103 program words, 4 tiles, load 668 cycles, T 100000
REF 100000 cycles
SIM 100000 cycles in 600001 host cycles, H 6.00
stall 0 bubble 0: MATCH 100000 cycles
SIM 100000 cycles in 618372 host cycles, H 6.18
stall 30 bubble 0: MATCH 100000 cycles
SIM 100000 cycles in 857027 host cycles, H 8.57
stall 0 bubble 30: MATCH 100000 cycles
SIM 100000 cycles in 861339 host cycles, H 8.61
stall 30 bubble 30: MATCH 100000 cycles
```

How to read it:
- **`II = 6`:** the one `pico_tile` copy takes 6 host cycles per target cycle,
  so the four tiles are simulated in turn.
- **`MATCH 100000 cycles`:** every output of the folded simulator matched the
  unfolded RTL on every target cycle, with and without stalls and bubbles.
- **H:** host cycles per target cycle. It is 6.00 without stalls or bubbles,
  and grows as they are added.

The run takes about 15 seconds. `out/gen/foldsim_sim.sv` is the generated
simulator, and `out/gen.log` is the compiler's log.

## Use

```bash
foldsim --srcs design.f --top Top --out gen --circt-bin $CIRCT/bin \
  Unit A+B Socket
```

`design.f` lists `+define+`, `+incdir+` and source files, and other lists
with `-f` (paths as written) or `-F` (paths relative to that list); `//`
starts a comment. Each class names a module whose instances are folded; `A+B` fuses two modules of the same parent
into one model. The driver writes `gen/foldsim_sim.sv` (the simulator: a
channel per target port and a `profile_finish` bit per class),
`gen/foldsim_sim.json` (its ports and each class's thread count) and
`gen/foldsim_sim.vh`.

### The shell

The shell (`shell/`, installed as `share/foldsim/shell`) is target-agnostic.
A target joins it through a wrapper module with plain ports: a control
interface (register writes, start, busy) and up to 8 AXI4 memory ports, of
single-beat transactions. `rtl/foldsim_afu.sv` puts the generated simulator
inside the shell. It takes the generated `foldsim_sim.vh` and a
`foldsim_kernel.vh` the target's flow writes: `FOLDSIM_MEM_PORTS`,
`FOLDSIM_MEM_CH_SHIFT`, `FOLDSIM_MEM_ID_W`, `FOLDSIM_MEM_REPEAT` and, for
speculative reads, `FOLDSIM_MEM_SPEC`.

A target project keeps only its glue: the wrapper, the classes it folds, its
image flow and its host runtime. Vortex's glue is in
`hw/rtl/afu/foldsim/target`, `hw/syn/foldsim`, `sim/foldsim` and
`sw/runtime/foldsim`.

## Documentation

The full documentation is in [`docs/`](docs/README.md). Start with
[docs/getting_started.md](docs/getting_started.md) and
[docs/architecture.md](docs/architecture.md); the
[command-line reference](docs/driver_reference.md), the
[image flow](docs/flow_guide.md), the [verified results](docs/results.md)
and the [known limitations](docs/limitations.md) are there too. To make a
change, read [CONTRIBUTING.md](CONTRIBUTING.md).

## FoldScout

FoldScout is an extension of FoldSim. It builds **one** statically scheduled FPGA simulator that
covers a range of a design's hardware parameters, so a sweep over those parameters needs one FPGA
image instead of one image per configuration. Each parameter becomes a run-time input of the
simulator, set through the shell's configuration registers. At every value it accepts, the
simulator matches the RTL elaborated at that value, cycle for cycle. FoldScout keeps two
guarantees:

- **Exact or refused.** Before anything is scheduled, every value is checked against the design
  elaborated there. A shape that cannot be made exact is refused by name, never approximated.
- **Static schedule.** Only bounds become registers: an instance count, a pipeline latency, a
  chain's depth, a size. The schedule itself stays static, and the frame at each value stays close
  to what plain FoldSim builds at that value.

FoldScout works on RTL structure, not on what a parameter means. It handles instance counts,
latencies, sizes, replication packed into a wide word, run-time widths, and generate conditions
that switch units on or off. The same machinery therefore serves any design: a GPU's core or
thread count, a systolic array's PE count, or a CPU's cache or predictor size.

### Building it

FoldScout is off by default. A build without it is plain FoldSim: FoldScout's options are refused
by name, its passes refuse to run, the `foldscout` tool is not installed, and its tests are
unsupported.

    cmake -G Ninja -B build <the usual FoldSim options> -DFOLDSCOUT_ENABLE=ON
    ninja -C build && ninja -C build check-foldsim

| CMake option | Default | What it adds |
|---|---|---|
| `FOLDSCOUT_ENABLE` | OFF | FoldScout: the driver's `--runtime-*` options, its passes (`foldsim-generalize-sizes`, `foldsim-union-alternatives`, `foldsim-equiv`, ...), the `foldscout` tool, and its lit tests (feature `foldscout`) |
| `FOLDSCOUT_MULTISCHED` | OFF | A separate schedule for each value of a run-time enable (`--runtime-enables`), each with its own frame inside the one simulator. Needs `FOLDSCOUT_ENABLE=ON` (lit feature `foldscout_multisched`) |
| `FOLDSCOUT_PR` | OFF | A class's backends (implementations of one interface, the values of a run-time enable) as reconfigurable regions: the static part once, a region a backend (`--reconfigurable`). Needs `FOLDSCOUT_ENABLE=ON` (lit feature `foldscout_pr`) |

| `FOLDSCOUT_DSE_PRUNE` | OFF | Profile-guided design-space pruning: probe configurations run first, and their exact counters discard the points that general rules (unused, idle, saturate) show to be dominated. Every pruned point gets a reason. The kept set is swept exhaustively (`foldscout_dse_prune.py`; docs/design_space.md). Host tools only. Needs `FOLDSCOUT_ENABLE=ON` (lit feature `foldscout_dse_prune`) |
| `FOLDSCOUT_DSE_BO` | OFF | Bayesian optimisation over the same design space: from the profiles of the configurations run so far, the next ones to run (`foldscout_dse_bo.py`: `gp`, `rf`, `gp-size`, multi-objective `parego` and `ehvi`). `--within` takes pruning's kept set (prune, then BO). With `FOLDSCOUT_DSE_PRUNE` too, `foldscout_dse_compare.py` evaluates the two. Needs numpy, scipy and scikit-learn on the host (refused by name without them; `FOLDSCOUT_DSE_BO_PYTHON` for the tests, lit feature `dse_bo_deps`). Host tools only. Needs `FOLDSCOUT_ENABLE=ON` (lit feature `foldscout_dse_bo`) |

`FOLDSCOUT_PR_VERIF` (an environment switch of FOLDSCOUT_PR's XRT flow, `flow/xrt-pr`; off by default): `pr_verify`
of every backend's configuration against the first one's after the build, a dev-mode check, skipped when off.

### Using it

    foldscout --param N=1..8 --srcs top.f --top Top --out out [foldsim options and classes]

`foldscout` elaborates the design across the range and finds what each parameter drives. It
checks every value, then builds `out/foldsim_sim.sv`. The simulator has a `count_<model>`,
`latency_<model>_fold<k>` or `param_<P>` input for each parameter, and `out/foldscout.json` says
what follows each parameter. Several `--param` options are checked at all their combinations.
The driver's own options (`--runtime-counts`, `--runtime-latencies`, `--runtime-chains`,
`--runtime-inputs`, `--runtime-sizes`, `--runtime-enables`) are described below.

**Not supported yet:** FoldScout's run-time parameters together with FoldSim
options that came after FoldScout was built and that it has not been tested
with (among them `pp-idle-skip`, `link-engines`, `stream-masters`, the
`slr-cross-*` options, `go-partials`, `--class-auto`). The driver and
`foldsim-fold-static` refuse each such combination by name.

### Options

- `foldsim --static --runtime-counts <model>:<min>[,...]`: the instance count
  of a model is an input of the simulator (`count_<model>`), which then
  matches the design built with that many instances, cycle for cycle. The
  model may be in copies (`--copies`); several models each have their count;
  with `--nest`, a model under a class of several instances (lanes in each
  core) is counted by its parent, the same count under all.
- `foldsim --static --runtime-latencies <model>:<k>:<min>`: the latency of a
  folded pipeline is an input (`latency_<model>_fold<k>`), for pipelines
  whose stages past their logic are delay alone. A gated pipeline's valid
  chain (with a reset) follows its latency.
- `foldsim --static --runtime-chains <model>:<c>:<min>`: the depth of a
  group of reset shift chains (a valid bit and its tags delayed with a
  reset) is an input (`latency_<model>_chain<c>`): the chain keeps its
  elements and is read at the depth given.
- `foldsim --static --runtime-inputs <model>:<input>[=<port>][@<key>=<value>/...]`:
  an input of a model that the design ties to a constant (a bound) is fed by
  an input of the simulator instead: its value, or the value listed for the
  key (a parameter's value) the port carries. A key that is none of the
  listed values (a size or a bound the simulator was not built for) is
  refused by the simulator itself: while the port holds one, no frame
  starts, no output token leaves, and its output `<port>_unlisted` is high
  (the schedule report says so for each such port).
- `foldsim --static --runtime-sizes <model>:<param>=<value>:<v>=<models>,...`:
  a model sized by a parameter (a queue's depth, a table's entries) is
  generalized over the listed values (`foldsim-generalize-sizes`): the
  constants that follow the parameter are run-time inputs fed from the
  simulator's input `param_<param>`, registers and memories are the widest
  value's, a field boundary that moves is a shift by a run-time amount. The
  driver checks every value before it schedules or builds anything (also
  with `--copies auto` and `--schedule-only`): the generalized model with
  the value's constants bound must be the model the design elaborates
  there -- this design's own models at `<value>`, the models given at each
  other listed value (taken as the design's there: the driver does not
  elaborate those again), and, for a value that `--runtime-sizes-extra`
  gives by its numbers alone, the design the driver elaborates itself with
  `--define <param>=<v>`. The parameter must be a macro that the command
  line defines first at `<value>` (`--define <param>=<value>`) and that the
  source list does not define. A value that differs is refused with what
  differs, and no simulator is built. A size goes with `--runtime-counts`
  and `--runtime-latencies` of the same class in one simulator (the other
  values' models elaborated at the largest count and latency).
- `foldsim --static --runtime-enables <param>=<value>:<v>=<flat.mlir>,...`:
  a parameter that flips a generate condition (a unit present or absent,
  another body, other ports, any number of values) is no bound: every
  value's design is built and the simulator's input `param_<param>` selects
  one (`foldsim-union-alternatives`). The other values' designs are the
  flat.mlir that a run of the same options with `--alternative-of <param>`
  (a class absent at its value left out) wrote at each. A module the same at
  every value it is in stays one; any other is built with every value's
  body, its outputs the selected value's; class instances of one name and
  module are shared, their inputs the selected value's drives; a module
  whose ports change type is built apart for each value. The design's own
  ports must be the same at every value. Before anything is scheduled, every
  value is checked: the united design with the value selected must be the
  design elaborated there (`foldsim-bind-alternative`, after the
  canonicalizer), or nothing is built. What costs: every value's differing
  modules sit side by side on the FPGA, and their instances take their
  frame positions; a switch of value is a configuration change, applied
  while the target is held in reset (the shell's configuration registers).
- `foldsim --static --runtime-enables ... --reconfigurable <class>`
  (FOLDSCOUT_PR): the enable's values are implementations of the
  class of one interface (its backends: the same ports, names and widths;
  any latency, state and area), and only one of them is on the FPGA at a
  time. The simulator is built once as the enable's union -- one schedule,
  frame, set of links and sequencers -- then cut at the class's copy
  modules: `<out>/foldsim_sim.sv` is the static part (the copies external),
  the same netlist for every backend, and
  `<out>/regions/<class>/<P>_<V>/<copy>.sv` each backend's region: the
  union's copy with the selected value the constant V and the other
  backends' logic and state taken out, of the same ports and host-cycle
  timing (`<out>/reconfig.json`). Each backend is exact as the union is at
  its value (checked before the build). While a loaded region is not the
  backend that `param_<P>` holds, no frame starts and `param_<P>_unlisted`
  is high. Backends of their own module names are given to every run with
  `--class-backends <class>=<module>,...` (each renamed the class at its
  value). Backends of the same outputs whose inputs differ are made one
  interface: each is given the inputs the others have, unread and driven
  with zeros at its instances (`foldsim-pad-inputs`); the union then selects
  that input's drive by the backend, which costs nothing when the drives are
  known before the frame (constants, run-time inputs) and may cost a frame
  when one comes from the same target cycle. Backends of other outputs, or
  of an input of one name and other types, are refused with what differs. A switch
  of backend is loading another region's image and a configuration change
  to its value; on a device where a region cannot be a partition of its own
  (the V80: nested DFX is not supported on Versal), each backend's image is
  the static part and that region built whole.
  On an XRT (Alveo, UltraScale+) card the region is a partition of its own:
  `flow/xrt-pr/pr_build.sh --fold <out> --kernel-srcs <list> --link <cfg>
  --platform <name> --out <work>` builds the kernel once with the backend of
  the enable's default (B0) in a child partition of the platform's dynamic
  region (UG909 nested DFX; Vivado step hooks in v++'s own implementation,
  so the parent is placed and routed once), then every other backend's
  region alone against the child's abstract shell, side by side, and writes
  `bin/pr_parent.xclbin` and `bin/pr_child_<v>.xclbin` (the parent's with
  the child's partial as its bitstream). The child's rectangle of clock
  regions holds `--margin` (1.5) times the largest backend in every
  resource; it takes no clock region of the static region's columns or next
  to them, none with hard IP, and, of those that fit, one that leaves the
  rest of its SLR connected, with the fewest SLR-crossing rows, the fewest
  regions and the fewest sides shared with the rest (`--slr` picks the SLR
  tried first; `--ip-cache <dir>` shares the platform's synthesized IPs between
  builds, which then synthesize only the kernel). A switch of backend: park the kernel
  (`RST_CTRL` = `FOLDSIM_RST_PARK`, wait for `DONE` with `ISOLATED`; `cfg_host --park`): XRT's
  child load asserts `ap_rst_n` without a drain, and the platform hands the parked kernel
  stray R and B meanwhile, which its gates drop
  ([host_runtime.md](docs/host_runtime.md#timeouts-and-recovery)). Then load the backend's child xclbin
  (`xbutil program`, or `xrt::device::load_xclbin`: XRT's own load writes
  only the child's frames, the kernel's AXI gate frozen meanwhile), then the
  GO that reopens the masters (the next open does it when `ISOLATED` is set), then the
  configuration change to its value above; the child's registers start from
  their initial values, and nothing of the target's state is kept across it.
  A host's device buffer goes into the memory the kernel's masters are
  linked to as a whole (a group of banks, e.g. `HBM[0:7]`, is one memory
  index of its own), not into one of its banks. Setting
  `FOLDSCOUT_PR_VERIF=1` in the flow's environment (off by default) adds
  `pr_verify` of every backend's configuration against B0's, a check of the
  flow itself that takes about an hour on a large design.
- `foldscout --param NAME=LO..HI <foldsim options>` (or `NAME=V1,V2,...`):
  elaborates the design across the range, checks that each value is the
  largest one with instances left out, or with stages of delay taken off, or
  -- for a size -- that the generalized model with the value's constants
  bound is the model the design elaborates at that value
  (`foldsim-bind-sizes`, `foldsim-narrow-widths`, `foldsim-same-model`), and
  only then builds the simulator. Several `--param`, each a count, are
  checked at their combinations. A bound that the design takes on an input
  (a wrap value; a mask of the entries a table may use) is found from the
  constants the netlist ties it to and checked the same way, entries past
  the bound never valid included. A parameter at whose values an RTL module
  is elaborated at some values only is an enable (`--runtime-enables`,
  checked by the driver before the build); with `--enables`, so is one the
  latency and size checks refuse. A design that does not fit is refused with
  what differs; `foldscout.json` tells what follows the parameter and the
  simulator's inputs.

### FoldScout in the shell

A simulator with run-time inputs describes them: `foldsim_sim.json` gains
`foldscout` (each input in port order with its bits, kind -- count,
latency, chain, size or input --, what it feeds, its legal values: least
and most, and a size's listed keys -- and its default, the design as
elaborated, which is the built maximum; and the frame, host cycles a target
cycle, at the built maximum and at each combination of counts), and
`foldsim_sim.vh` the same as `FOLDSIM_CFG_*` for the kernel. The kernel's
top then has FoldScout's configuration registers (`shell/rtl/foldsim_cfg.sv`,
`FOLDSIM_REG_CFG_*` from 0x1000 of the control port in `foldsim_regs.vh` and
`shell/include/foldsim_regs.h`): a register an input, a descriptor each
(bits, kind, least, most, default, listed values), reset to the defaults.
A host sets a configuration as follows: set `CFG_CTRL` hold and wait for
`CFG_STATUS` HELD; write the values; clear hold. A value written at any
other time, or one out of its range (a size: not listed), is ignored and
sets a sticky ERROR with its cause. Neither holding nor applying waits for
a target cycle, so a simulator that takes no step -- one refusing a value
its port holds, stalled, or waiting on memory -- can always be held,
rewritten and applied: HELD comes at once (the target is in reset from its
next cycle, if one comes: TARGET_HELD). Clearing hold applies the values in
steps that wait only for device memory: the simulator side (the
simulator, the control endpoint's token ends and current command) is held
in reset with the new values; the virtual memories' controllers and the
static ports are reset, which they take as the kernel's reset: each
finishes the writes it took and writes its host cache's dirty rows back,
answers nothing asked before it, and carries every AXI transaction to its
end (its drain); once every one has drained and the memory ports' masters
have had nothing in flight for a while (the simulator in reset sends them
nothing more), the memory endpoints (each port's, or the folded ports'
one) are reset; then the simulator side leaves its reset, every channel
starting again at its first token as at the kernel's reset, and the
target's reset is counted again from its start. APPLYING clears then. The
simulator's inputs thus change only while it is itself in reset, never in
a frame. Without run-time inputs none of it is in the kernel.

Device memory across a switch. The kernel never writes device memory but
for the target: the memory ports' data (the target's DRAM, at MEM_BASE) and
the virtual memories' and static ports' region (VMEM_BASE) hold, after the
apply, exactly what the previous configuration left in them, every write
the target made included. The target's memory image is the host's, as
after the kernel's reset: a run from the new configuration's reset sees
what the host puts there. An apply leaves the virtual memories' region as
the kernel's reset does -- not placed, VMEM_ZERO taken back -- so the
simulator takes no step until the host places it again. A host switching
configuration: (1) wait for the target to be idle (STATUS BUSY clear); (2)
set `CFG_CTRL` hold, wait for `CFG_STATUS` HELD; (3) write the values and
check that `CFG_STATUS` ERROR is clear; (4) clear hold; (5) wait for
APPLYING to clear (from then on nothing of the kernel touches device
memory); (6) restore the memory image as after the kernel's reset: the
memory ports' data the target is to start from, and the virtual memories'
region cleared (or loaded); (7) place the region again (VMEM_BASE_LO, then
VMEM_BASE_HI), and write VMEM_ZERO 1 if it is clear; wait for STATUS
VMEM_MOVE to clear; (8) wait for STATUS BUSY to clear (the target's reset),
then run. A host that skips (6) runs the new configuration on the previous
one's memory: what a target reads before writing it is then the previous
run's (shell-config.test shows the mismatch). Kernels without virtual
memories or static ports skip (7).

State between configurations. A static simulator's state is its memories
(the classes' state stores, the link memories, the folded pipelines' stores,
the models' memories) and registers. The FPGA's configuration starts them at
0 (or a register's preset); the simulator's reset (hostReset) restarts its
control -- sequencer, position counters, channels, token queues -- and
nothing in its memories. The target's state is not reset by either: it comes
from the target's own reset, which the simulator applies as the design does,
in every active instance (registers with a reset take their reset value; a
preset is not modelled). Nothing else of the memories is relied on: every
read of a link, state or pipeline entry is of one written earlier in the
same frame or by an earlier frame (the static schedule), except in the first
frame after the simulator's reset, where it reads what is there -- in the
design, the registers' values before their first edge, which it leaves
undefined. (The fold's tests run the simulator from random contents of every
memory and register.) One kind of memory is cleared: a generalized model's
memory whose bits follow a size (`--runtime-sizes`, `foldsim.cleared`) is
read without a mask at a smaller value, so it must hold no bits above the
value's; the simulator sweeps every such memory to zero after each of its
resets -- a row a host cycle, the deepest one's rows, its own reset and
every valid and ready of its ports held until then (foldsim-fold-static
reports the sweep's length) -- a one-time wait per apply that no frame
pays. Beyond that a switch needs nothing more than the reset of the
target side above: after it the simulator matches the
design built at the new configuration, run from its reset, cycle for cycle,
in every output the design defines from its reset, its inputs and its
memory image as the host restored it -- for a design whose registers all
reset, every output from its reset on. What the
design leaves undefined (a register without a reset before it is written, a
memory row never written) may differ from a freshly configured FPGA, which
starts them at 0: there they hold the previous configuration's values (rows
of instances a count left out included). A clearing sweep returning every
memory and register to 0 would make the two identical, at the cost of a
write port's address, data and enable switched on every memory of the
simulator, for nothing the design defines; it is paid only where it saves
the masks of a memory's reads, above.

`foldscout_overhead.py` (beside the driver) prices what FoldScout adds to a
simulator with Beacon (`beacon-estimate-area`, `beacon-estimate-timing`):
each mechanism on the designs of `test/Driver/Inputs`, built with and without
its option at the same maximum.

Without FOLDSCOUT_ENABLE none of this is built in: the driver refuses each
of its options by name before it elaborates anything, foldsim-fold-static
refuses its options, its passes (`foldsim-collapse-pipelines`,
`foldsim-canonical-order`, `foldsim-generalize-sizes` and the three of its
check: `foldsim-bind-sizes`, `foldsim-narrow-widths`, `foldsim-same-model`)
refuse to run, the tool is not installed, and its tests are unsupported
(test/Driver/foldscout-off.test checks all of this in such a build).

## License

Apache License v2.0 with LLVM Exceptions (see `LICENSE`).
