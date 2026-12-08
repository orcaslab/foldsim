# The CPU backend

foldsim's front end, compiled for a CPU instead of an FPGA: the classes the
driver extracts become a C++ simulator in which each class is compiled once,
whatever its number of instances, and every instance has its own state. A
host in C++ (`shell/cpu`) gives that simulator the kernel shell's host
interface, so a runtime written for the in-process emulator
([host_runtime.md](host_runtime.md)) runs it unchanged.

Files: `tools/foldsim/foldsim_cpu.py` (installed as `bin/foldsim_cpu.py`),
`shell/cpu/foldsim_cpu_host.cpp` (installed in `share/foldsim/shell/cpu`),
`test/Driver/cpu-backend.test`.

## 1. Building a simulator

```sh
foldsim --srcs top.f --top Top --out gen --static --schedule-only Inc Acc
python3 foldsim_cpu.py --models gen/models.mlir --top Top --out cpu
clang++ -std=c++17 -O2 -Icpu tb.cpp cpu/engine.cpp cpu/units/*/m.o -o tb
```

`--schedule-only` stops the driver once the classes are extracted and the
schedule chosen; it writes `gen/models.mlir`, one module per class,
instantiated where the design has it. The classes are the driver's: its
positional classes, `--class-at`, `--class-auto` or a manifest
([driver_reference.md](driver_reference.md)).

`foldsim_cpu.py` options:

| Option | Meaning |
|---|---|
| `--models`, `--top`, `--out` | the extraction, its top module and the output directory |
| `--circt-bin DIR` | the directory with `circt-opt`, `arcilator`, `opt` and `llc` (default `FOLDSIM_CPU_CIRCT_BIN`, else the installation's `libexec/foldsim_cpu`, else `PATH`) |
| `--jobs N` | modules compiled in parallel (default: the CPU count) |
| `--opt`, `--march` | `opt`'s level (`-O3`) and `llc`'s `-mcpu` (`native`; a module `llc` cannot compile for the host's CPU is retried for `x86-64-v3`) |
| `--define NAME=VALUE` | a `#define` written into `fscpu_engine.h`, for the host to read |

A module is compiled again only when its MLIR changed, so a second run on the
same extraction takes seconds.

## 2. The simulator

Every module that instantiates others is cut at its instances: an instance's
inputs become outputs of the module and its outputs inputs, so each module
compiles alone, by arcilator, into a function over a state buffer. A
connection between instances is a link, a copy of a port's bytes from one
state buffer to another. One target cycle is:

1. **the clock low**: every instance evaluated, then any whose inputs a link
   changed again, until no link changes. A combinational path that crosses
   *k* instances settles in *k* rounds;
2. **the clock high**: every instance evaluated once, its registers taking
   the settled inputs;
3. every link copied: the new outputs for the next cycle.

`fscpu_engine.h` declares the interface: `top()` is the top instance's state,
its ports at the offsets of `fscpu_top_ports[]`; `settle()` is step 1 and
returns the evaluations it took; `edge()` is steps 2 and 3. A testbench sets
the inputs, calls `settle()`, reads the outputs and calls `edge()`, as
`test/Driver/Inputs/cpu/tb.cpp` does.

The simulator is exact: it evaluates the RTL's own logic, extracted by the
same front end as an FPGA simulator, cycle by cycle. `cpu-backend.test`
checks a design whose combinational paths cross every instance of a class
against Verilator on every cycle.

Limits today:

- one clock domain: a module with two clocks, or an instance clocked by
  another signal than its parent's clock, is refused;
- one thread: the instances are evaluated in turn;
- the four tools come from the CIRCT foldsim is built on, whose IR the driver
  writes: the installation carries them in `libexec/foldsim_cpu` when that
  CIRCT has all four (`arcilator` is built with it by default); otherwise
  `--circt-bin` names them.

## 3. The host

`shell/cpu/foldsim_cpu_host.cpp` implements `foldsim::foldsim_emul`
(`include/foldsim_emul.h`) around the compiled target: the control endpoint's
registers and command queue (`rtl/foldsim_ctrl.sv`, [shell.md](shell.md)),
and per memory port an AXI4 slave timed by the bank model
(`model/dram_bank_model.h`, `DramBankAxi`) over one device memory. Build it
with the simulator:

```sh
clang++ -std=c++17 -O2 -fPIC -shared -I$SHELL/include -I$SHELL/model -Icpu \
  $SHELL/cpu/foldsim_cpu_host.cpp cpu/engine.cpp cpu/units/*/m.o -o libtarget.so
```

The target's ports are found by name. The defaults are the platform
contract's (`reset`, `start`, `busy`, `dcr_req_*`, `dcr_rsp_*`, and memory
ports `m_axi_mem_<i>_*`); each can be overridden with a `-D`
(`FSCPU_CTL_RESET`, ..., `FSCPU_MEM_PREFIX`). `FSCPU_MEM_CHANNEL_SHIFT`, from
`fscpu_engine.h` (`--define`), is the number of low beat-address bits that
select the port when memory is interleaved: the bank model sees the address
within its channel.

The host serves the registers a runtime needs: identity, control, status,
the command queue and the DCR response, the cycle counters, the memory base,
the bank model's settings and capabilities, and each port's counters
(`FOLDSIM_REG_MEM_STATS`, defined as the memory endpoint's). Registers of an
FPGA image's other blocks (the classes' finish counters, virtual memories,
the drain-then-reset block) read 0.

The target runs only while the host is accessed: each register access runs
`FOLDSIM_CPU_MMIO_CYCLES` target cycles (16 by default), so a runtime that
polls the status is what advances it, as with the kernel in Verilator. A
cycle count the target measures across host activity depends on that rate,
as it would on a card with a different host. `FOLDSIM_CPU_STATS=1` prints
the target cycles, the speed and the evaluations per instance per cycle at
exit.
