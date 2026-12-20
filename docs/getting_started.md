# Getting started

This page takes you from a clean machine to a folded simulator that runs
under Verilator and matches its RTL on every target cycle. It follows the
quick start in the repository's [`README.md`](../README.md) and adds what
each step does and what to look at when it fails.

You will:

1. Build CIRCT, the compiler framework foldsim builds on.
2. Build foldsim and Beacon, and run their tests.
3. Fold the four-core PicoRV32 example and gate it against its RTL.

For what the words *fold*, *class*, *copy* and *H* mean, see
[glossary.md](glossary.md). For how the compiler works inside, see
[architecture.md](architecture.md).

## What you need

| Tool | Version tested | Used for |
|---|---|---|
| CMake | 3.20 or newer (3.31 tested) | the builds |
| clang or GCC | clang 16+ or GCC 11+ (clang 18 tested) | the builds |
| Ninja | 1.11 | the builds |
| Python | 3.10 or newer (3.12 tested) | the `foldsim` driver and its tools |
| Verilator | 5 (5.050 tested) | the simulation tests and the demo |
| RISC-V GCC | 12.2 tested | the demo's workload |

The repository's `README.md` lists the same versions. It also notes:

- A TOML [manifest](glossary.md#manifest) is read with `tomllib` (Python 3.11+)
  or, on Python 3.10, with `tomli`. The loader is
  `tools/foldsim/foldsim_manifest.py` (`toml_module`). A `.json` manifest needs
  neither.
- Some options need more Python packages. `foldsim-lift`
  (`tools/foldsim/flow/lift_boundaries.py`, `--lift-unit`; class discovery does
  not use it) imports `pyslang`. The state and SLR
  planners need `numpy` and `scipy`, and the SLR split needs `mtkahypar`. The
  demo needs none of them.
- Ubuntu 24.04 packages Verilator 5.020. The tests were run with 5.050. If the
  packaged one fails, build Verilator from source.

## Step 1: prerequisites

From `README.md`:

```sh
sudo apt-get install -y git cmake ninja-build clang lld python3 ccache curl \
  verilator gcc-riscv64-unknown-elf
```

Without `lld`, set `LINKER=gold` in step 3.

## Steps 2 to 4: build CIRCT

foldsim links CIRCT's libraries and runs three of its tools: `circt-verilog`
(the SystemVerilog importer), `circt-opt` and `firtool` (which writes the
simulator's SystemVerilog). It needs the `orcaslab/circt` fork, which carries
the CIRCT changes foldsim uses. If you already have a build of it, skip to
step 5.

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

**4. Build CIRCT** with its SystemVerilog front end.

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

The `export` lines matter: step 5 uses `$CIRCT` and `$LLVM_BUILD`, and the
driver finds `circt-verilog`, `circt-opt` and `firtool` on the `PATH` unless
you pass `--circt-bin` (see [driver_reference.md](driver_reference.md)).

## Step 5: build foldsim and Beacon

[Beacon](glossary.md#beacon) is a git submodule at `third_party/beacon`. The
top-level `CMakeLists.txt` stops with
`third_party/beacon is missing: git submodule update --init` if it is not
checked out. `--recursive` below fetches it.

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

What lands in `build/bin`:

| File | Source | What it is |
|---|---|---|
| `foldsim` | `tools/foldsim/foldsim.py` | the driver: design in, simulator out |
| `foldsim-opt` | `tools/foldsim-opt/foldsim-opt.cpp` | runs foldsim's passes, Beacon's passes and CIRCT's HW, Comb, Seq, SV and Synth passes |
| `foldsim_*.py` | `tools/foldsim/` | the helper tools: gate, cost model, fit gate, SLR check, flow steps |
| `foldsim-lift` | `tools/foldsim/flow/lift_boundaries.py` | plain-port wrappers of named units (needs `pyslang`) |
| `foldsim_discover.py` | `tools/foldsim/foldsim_discover.py` | class discovery on the imported design (`--discover`) |
| `flow/`, `calibrations/`, `rtl/kernel/` | `tools/foldsim/flow`, `tools/foldsim/calibrations`, `shell/rtl` | the image flow's scripts, the area models' calibrations and the kernel [shell](glossary.md#shell) RTL |
| `beacon`, `beacon-opt` | the Beacon submodule | Beacon's driver and pass runner |

`tools/foldsim/CMakeLists.txt` copies each of these with `configure_file`, so
the build tree works without an install. To install instead, use
`cmake --install build --prefix <prefix>`.

### The test targets

| Target | Defined in | What it runs |
|---|---|---|
| `check-foldsim` | `test/CMakeLists.txt` | the lit suite under `test/`: `test/Transforms` (pass output, FileCheck), `test/Driver` (the driver and its Python tools) and `test/Simulation` (simulators built with `firtool` and run with Verilator) |
| `check-foldsim-shell` | `shell/CMakeLists.txt` | `shell/test/Makefile`: the memory endpoint against the C++ bank model, once per endpoint configuration, plus the virtual-memory engine and port tests |
| `check-beacon` | the Beacon submodule | Beacon's own lit suite |

`check-foldsim-shell` exists only if CMake found Verilator
(`FOLDSIM_VERILATOR` in `test/CMakeLists.txt`). The simulation tests under
`test/Simulation` need `verilator` on the `PATH` at configure time, or
`-DFOLDSIM_VERILATOR=<path>`. Without it, `test/lit.cfg.py` does not set the
`verilator` feature, and those tests are reported *unsupported*, not failed.
The same file sets the `scipy` feature (a Python with `scipy.optimize`, from
`FOLDSIM_PYTHON` or `python3`), the `toml` feature (`tomllib` or `tomli`)
and the `tclsh` feature. A test that needs a missing feature is reported
unsupported.

An unsupported test is not a pass. Before you trust a build, check that the
suite's summary shows the simulation tests as passed.

## Step 6: fold and gate the PicoRV32 demo

The example is in [`examples/picorv32-array`](../examples/picorv32-array).
It is four [PicoRV32](https://github.com/YosysHQ/picorv32) cores, each with
a private 4 KiB RAM, passing words around a mailbox ring
(`examples/picorv32-array/pico_array.sv`, modules `pico_tile` and
`pico_array`). The repeated tile, `pico_tile`, is the one
[class](glossary.md#class). foldsim folds its four instances into one
physical [copy](glossary.md#copy) that simulates them in turn.

Everything the compiler is told about the design is in its manifest,
`examples/picorv32-array/pico_array.toml`:

```toml
[design]
format = 1
name = "picorv32-array4"
description = "4 x PicoRV32 (rv32im) with private 4 KiB RAMs and a mailbox ring"
top = "pico_array"

[rtl]
files = ["upstream/picorv32.v", "pico_array.sv"]

[classes]
modules = ["pico_tile"]          # the repeating tile: one threaded copy, four threads

[options]
static = true
zero_latency_links = true
zero_latency_chains = true
bubbles = true

[flow]
clock = "clk"                    # the target clock (foldsim_gate.py --clock)
workload = "sw/work.c"           # sorted words, checksum, sieve, ring exchange (gate.sh, stim.py)
```

(The file also holds comments, left out here.) The `[options]` keys are
driver options: `static = true` is `--static`, and so on. See
[driver_reference.md](driver_reference.md#the-manifest) for the mapping.

Run the gate, from `README.md`:

```sh
cd examples/picorv32-array
./fetch.sh                         # PicoRV32 at a pinned commit, into upstream/ (unmodified)
RISCV_PREFIX=riscv64-unknown-elf- ./gate.sh ../../build/bin out 100000
```

`fetch.sh` downloads `picorv32.v` at a fixed commit into `upstream/` and
records it in `upstream/SOURCE`. The RTL is not modified.

`gate.sh <foldsim bin dir> <out dir> [T] [stall:bubble:seed ...]` does five
things (read `examples/picorv32-array/gate.sh`):

1. Builds the workload `sw/work.c` (sort, checksum, sieve and ring exchange)
   with RISC-V GCC. `RISCV_PREFIX` defaults to `riscv32-unknown-elf-`.
2. Generates the simulator: `foldsim --manifest pico_array.toml --out out/gen`,
   its log in `out/gen.log`.
3. Writes the two testbenches with `foldsim_gate.py tb`, the input layout with
   `foldsim_gate.py ports`, and the stimulus with `stim.py` (each tile's RAM
   loaded with the cores in reset, then the cores released).
4. Builds the unfolded RTL (`gate_ref`) and the folded simulator (`gate_sim`)
   with Verilator, then runs both for `T` target cycles. `T` defaults to
   400000; the README passes 100000. The simulator runs once per
   `stall:bubble:seed` setting. The default settings are
   `0:0:1 30:0:2 0:30:3 30:30:4`.
5. Compares the two traces with `foldsim_gate.py compare`.

Expected output, from `README.md`:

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

- `foldsim-fold-static: II = 6`. The static schedule's frame is 6
  [host cycles](glossary.md#host-cycle) per [target cycle](glossary.md#target-cycle).
  This is the [II](glossary.md#ii). The one `pico_tile` copy simulates the
  four tiles in turn within that frame.
- `foldsim: pico_array_model x1, pico_tile x4`. The driver's summary of the
  [threads](glossary.md#thread) per model (`main` in `tools/foldsim/foldsim.py`
  prints it from `foldsim_sim.json`'s `threads`). `pico_array_model` is the
  rest of the design, one thread. `pico_tile` has four threads.
- `REF 100000 cycles`. The unfolded RTL ran 100,000 target cycles.
- `SIM ... H 6.00`. The simulator took 600,001 host cycles. H is host cycles
  per target cycle ([glossary.md#h](glossary.md#h)). With no stalls and no
  bubbles, H equals the II.
- `MATCH 100000 cycles`. Every output of the simulator matched the unfolded
  RTL on every target cycle.
- With `stall 30` the testbench holds each channel's valid or ready low on 30 %
  of host cycles. With `bubble 30` it holds the `advance` input low on 30 % of
  host cycles, which inserts idle slots. H grows; the outputs still match.

The run takes about 15 seconds. `out/gen/foldsim_sim.sv` is the generated
simulator and `out/gen.log` is the compiler's log.
[verification_guide.md](verification_guide.md) explains the gate in detail.

### If it fails

| Symptom | Likely cause | Where to look |
|---|---|---|
| `riscv32-unknown-elf-gcc: command not found` | the default `RISCV_PREFIX` | pass `RISCV_PREFIX=riscv64-unknown-elf-` as in the README |
| `+` lines followed by a Python traceback naming `circt-verilog` | CIRCT tools not on `PATH` | export `PATH` as in step 4, or set `CIRCT_BIN` (`gate.sh` passes it on as `--circt-bin`) |
| `manifest ...: a TOML manifest needs Python >= 3.11 or the tomli package` | Python 3.10 without `tomli` | `foldsim_manifest.py` `toml_module`; install `python3-tomli` |
| `MISMATCH cycle N: <ports>` | the simulator differs from the RTL | see [verification_guide.md](verification_guide.md#when-the-gate-fails) |
| `TIMEOUT after N host cycles` | the simulator stopped producing tokens | see [verification_guide.md](verification_guide.md#when-the-gate-fails) |

`gate.sh` runs with `set -eu`, so it stops at the first failing step. The
compiler's own output is in `out/gen.log`; `gate.sh` prints only its first two
summary lines.

### A Chisel design

A design written in Chisel needs no SystemVerilog: give the FIRRTL circuit
Chisel writes (`.fir`) as the one source, and the driver lowers it with the
`firtool` of the CIRCT you built ([driver_reference.md](driver_reference.md#a-firrtl-circuit)).
For a CPU simulator of it:

```sh
fsim build --top TestHarness TestHarness.fir --out sim --circt-bin $CIRCT/bin
```

`--top` is the circuit's main module; the harness drives `TestHarnessModel`
from `sim/TestHarness_model.h` as with a Verilog design ([fsim.md](fsim.md)).

## Where to go next

- Fold your own design: [porting_a_design.md](porting_a_design.md).
- Every driver option and output: [driver_reference.md](driver_reference.md).
- From a simulator to an FPGA image: [flow_guide.md](flow_guide.md). The same
  example has a V80 binding, `examples/picorv32-array/pico_v80.toml` and
  `pico_v80.sv`, and host programs in `examples/picorv32-array/host/`.
- How a simulator is shown exact: [verification_guide.md](verification_guide.md).
