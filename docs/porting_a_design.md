# Porting a design to foldsim

This page is for an engineer who has a working SystemVerilog design and
wants a foldsim simulator of it: first under Verilator, then on an FPGA. It
lists what the design must provide, the rules for clocks, resets, memories
and black boxes, how to choose the [classes](glossary.md#class), and the
error messages you are most likely to meet.

foldsim keeps nothing about a design in the compiler. Everything it needs is
in the design's [manifest](glossary.md#manifest) (the docstring of
`tools/foldsim/foldsim_manifest.py`). A port is a manifest, plus, for an FPGA,
a thin wrapper module and a host runtime. The repository's two examples are
the reference:

| File | What it shows |
|---|---|
| `examples/picorv32-array/pico_array.sv`, `pico_array.toml` | a design folded and gated under Verilator |
| `examples/picorv32-array/pico_v80.sv`, `pico_v80.toml` | the same design bound to the kernel shell for the V80 |
| `test/Driver/Inputs/manifest/tree-arb.toml` | a manifest with fused classes and `--class-at` globs |

## The steps

```mermaid
flowchart TD
  A[Design imports with circt-verilog] --> B[Write a manifest: top, RTL, classes]
  B --> C[foldsim --manifest: no classes first, then the classes]
  C --> D[Design gate: foldsim_gate.py, MATCH under stalls and bubbles]
  D --> E[Choose copies, state home, SLR groups]
  E --> F[Bind to the shell: wrapper, platform.control, memory ports]
  F --> G[Application gate in the emulator: EXACT]
  G --> H[Image flow and the card]
```

1. **Make it import.** `circt-verilog` must accept the design. The driver's
   import flags are in `main` in `tools/foldsim/foldsim.py` (see
   [driver_reference.md](driver_reference.md#the-source-list)).
2. **Fold it with no classes.** With no positional classes the whole target
   is one model of one thread. This checks the import and the flow without
   any folding.
3. **Add the classes**, one at a time, and gate each step with
   `foldsim_gate.py` ([verification_guide.md](verification_guide.md)).
4. **Choose the fold**: copies, where state lives, SLR groups
   ([cost_model.md](cost_model.md), [state_and_memory.md](state_and_memory.md),
   [multi_slr.md](multi_slr.md)).
5. **Bind it to the shell** for an FPGA ([The shell binding](#the-shell-binding)
   below, and [flow_guide.md](flow_guide.md)).

## What the design must provide

### A top module and its ports

The top is `[design] top` (`--top`). Every port of the top, except the clock,
becomes a channel of the simulator `foldsim_sim`: `<port>_valid`,
`<port>_ready` and `<port>_bits`. One token on a channel is one
[target cycle](glossary.md#target-cycle). The simulator adds `hostClock`,
`hostReset` and a `profile_finish` bit per class
(`tools/foldsim/foldsim.py` docstring, and `channels` in
`tools/foldsim/foldsim_gate.py`).

Ports must have a bit width; an `inout` port on a model is an error
(`inout port on a model` in `lib/Transforms/ExtractModels.cpp`).

### One clock

A folded model has one clock input, and every register and memory in it runs
on that clock. These are checked in `lib/Transforms/FAME5.cpp`
(`Threader::checkModel`) and `lib/Transforms/StaticFold.cpp`:

| Message | Meaning |
|---|---|
| `a model has a single clock input` | a class module has two clock inputs, or a clock output |
| `register not on the model's clock` | a register in a class runs on another clock |
| `clock used other than by a register or memory` / `a clock used as a bit in a folded model` | the clock drives logic, not only registers |
| `clock of a model not from a parent input` | a class's clock is generated inside the design |

Clock gates are not other clocks: `foldsim-clock-gates`
(`lib/Transforms/ClockGates.cpp`) turns each `seq.clock_gate`, and each
latch-based integrated clock gate as an ICG cell's behavioural model
imports, into enables of the registers, memory ports and DPI calls it
clocks, on the gate's source clock; a class clocked by a gate gets an
enable input `<clock>_foldsim_enable`. A clock made otherwise (a divider, a
plain AND of the clock without a latch) is still refused.

The target clock is not a port of the simulator. The design gate names it with
`--clock` (`foldsim_gate.py tb`), and the manifest keeps it as `[flow] clock`.

### A reset

The target's reset is an ordinary input. The simulator receives it as a
token, like any other input.

Registers with an asynchronous reset are converted automatically: on the
flat design, after `foldsim-clock-gates`, `main` runs `foldsim-sync-async-resets`
(`lib/Transforms/PrepareNetlist.cpp`, declared in `include/foldsim/Passes.td`
as `SyncAsyncResets`). The pass description explains why this is exact: a
simulator steps the target one cycle at a time with the reset as one of the
cycle's inputs, so an asynchronously reset register becomes a synchronously
reset one read through a select on the reset, which gives the same value in
every cycle.

### Memories

foldsim recognises memories at import (`circt-verilog --detect-memories`).
The rules for a memory inside a class (`StaticFold.cpp`, `FAME5.cpp`):

| Rule | Message when broken |
|---|---|
| read latency 0 or 1, write latency 1 | `a folded memory has a read latency of 0 or 1 and a write latency of 1` |
| no initial contents | `initialized memory in a folded model` |
| with the token fabric (no `--static`): a power-of-two thread count | `threading a memory needs a power of two of threads` |

A memory kept off chip with `--virtual-memories` (state in
[HBM](glossary.md#hbm)) has stricter rules (`StaticFold.cpp`):

| Rule | Message |
|---|---|
| a registered read | `a virtual memory needs a registered read` |
| one read port, at most one write port | `a virtual memory has one read port and at most one write port` |
| equal mask lanes | `a virtual memory's mask lanes are not equal` |
| a long enough state gap | `a virtual memory needs a state gap of N host cycles; class C has M` |

Options that help memories fit these rules, all exact rewrites:

- `--retime-memory-reads MIN_BITS`: a memory without a `ram_style` hint,
  read asynchronously at an address that depends only on registers (a
  queue's head, a buffer's tail), is read through a register instead
  (`circt-opt seq-retime-firmem-reads mode=auto`). It may then be a virtual
  memory or live in block RAM.
- `--localize-read-addresses hinted|auto`: copies a memory read's address
  registers across a kept class boundary
  (`lib/Transforms/LocalizeReadAddresses.cpp`).
- Byte-masked memories wider than 64 bits are split into 64-bit columns
  automatically (`foldsim-split-masked-memories`, in
  `lib/Transforms/PrepareNetlist.cpp`, always in the driver's pipeline as
  `SPLIT`). The pass description gives the reason: on the V80,
  a 72-bit block RAM column that packs a ninth byte into the parity bits lost
  one RAM half's bits on byte-masked writes.

Memories that ask for block RAM (a `ram_style` hint) always have their read
addresses localized; unhinted ones only with `--localize-read-addresses auto`
(the comment above the `foldsim-localize-read-addresses` step in `main`).

### Black boxes

A module the synthesis flow provides (a vendor floating-point core, for
example) is declared with the Verilog attribute `black_box`.
`foldsim-black-boxes` (`lib/Transforms/BlackBoxes.cpp`) turns it into an
external module, so flattening keeps its instances. The driver runs it when
the import contains `black_box`.

Inside a class, a black box must also declare a **pipeline contract**, so
the compiler knows it has no hidden state. The contract's attributes, from
`lib/Transforms/Pipelines.h` (`PipelineContract`):

```systemverilog
(* black_box, fixed_latency = 16, clock = "aclk", clock_enable = "aclken",
   data_in = "a b", data_out = "r flags", tie = "a_valid=1",
   pure_pipeline *)
```

It promises that the `data_out` outputs depend only on the `data_in` inputs
exactly `fixed_latency` enabled cycles earlier, and on nothing else. The
`tie` inputs must be driven with those constants; other outputs must be
unused. A class with several instances simulates such a box as a folded
pipeline: one unthreaded copy and a per-thread store of its results
(`foldsim-fame5` `fold-pipelines`; `foldsim-find-pipelines` reports what it
finds).

| Message | Meaning |
|---|---|
| `black box '<m>' in a threaded model has no pipeline contract: its state cannot be threaded, and without a contract it cannot be folded` | add the contract, or keep the box out of the class |
| `a black box without a pipeline contract in a statically folded model of one instance` | the same, in a static fold |
| `a black box in a statically folded model of several instances outside a folded pipeline` | the box's inputs or outputs are not a clean pipeline |

`--stage-levels` and `--fold-stage-levels` do not apply to a class with
black boxes (their option text in `include/foldsim/Passes.td`).

### Interface ports

A class must have plain ports: the compiler threads and wires it port by
port. The import (circt-verilog) flattens a module's SystemVerilog interface
ports into plain ports, one per signal, so a unit with interface ports is a
class as it is: `foldsim --discover` finds such classes with no lift.

`foldsim-lift` (`tools/foldsim/flow/lift_boundaries.py`, needs `pyslang`)
writes plain-port wrappers into a copy of the sources instead, leaving the
RTL unchanged, for the cases discovery does not cover:

- every elaborated instance of the unit must have the same parameter values,
  except the ones listed as droppable (`:drop=P1,P2`);
- a wrapper `U__lift` gets one plain port per interface signal;
- a parameter that is a functional instance ID can become a 32-bit input port
  (`;port=P`): its instances then share a class, which nothing else makes;
- a unit whose instances use several real parameter sets gets one wrapper per
  set (`;sets`).

Usage, from its docstring:

```
foldsim-lift --srcs <srcs.f> --top <top> --out <dir>
             --unit U[:drop=P1,P2][;port=P3][;sets] [--unit ...]
             [--max-generate-steps N]
```

`foldsim --lift-unit U[...]` runs it before the import. Discovery
(`foldsim --discover`, [fsim.md](fsim.md) 2.1) needs none: the import merges
the modules that differ only in labels (parameters only messages and
assertions read, `hw-dedup`), and each remaining module is a group of
instances of the same logic, so a design needs no class or lift list
([driver_reference.md](driver_reference.md)). A design that changes often
should use it: the classes follow the RTL.

In a manifest, the units go in `[lift] units`, and
`tools/foldsim/foldsim_flow.py lift` runs `tools/foldsim/flow/lift_boundaries.py` on them
and writes the driver's source list (`<out>/srcs.f`). A unit with no instance
in the elaborated design is skipped with a note, so one list serves
configurations with and without it. See
[flow_guide.md](flow_guide.md).

## Choosing the classes

A class pays off when it has many identical instances: one copy of its logic
simulates all of them. Rules of thumb, each tied to what the code does:

- **Same parameters.** The importer specializes a module per parameter set.
  `--class-at` makes one class module per parameter set (`TAG` or
  `TAG_<k>`, `class_at` in `tools/foldsim/foldsim.py`), and `foldsim-lift`
  needs equal parameters or `;sets`. With `--discover` the import merges the
  parameter sets that differ only in labels. Instances that differ in an ID
  parameter that changes their logic fold best when that parameter becomes a
  port.
- **Big units first.** The frame is set by the deepest copy: a class of `n`
  instances in one copy needs at least `n` slots. Units with many
  instances and much logic save the most area. `--class-auto N[:OPS]` lists
  the generate-loop groups with at least `N` instances and `OPS` operations.
- **Nesting.** A class can hold classes (`--class-at nest:GLOB`, `--nest`).
  Fold the hierarchy as it is: a core class holding its execution units as
  classes. [architecture.md](architecture.md) explains hierarchical folding.
- **Fuse tightly coupled pairs.** Two modules of the same parent that
  exchange signals combinationally both ways are a fused class `A+B`
  (`foldsim-fuse-models`).
- **Start small.** Gate after each class you add. A MISMATCH then points to
  the class just added.

## The environment

A static simulator plans its schedule around the top's ports. An output that
no input token of the environment depends on (a status flag, a debug bus)
should be named in `--env-sinks` (`[env] sinks`): such an output closes no
round trip through the environment (the option's help in `build_parser`).
`pico_v80.toml` lists `host_rsp_valid`, `host_rsp_data` and `running`.

## The shell binding

To run on an FPGA, the simulator sits inside the kernel
[shell](glossary.md#shell) (`shell/rtl`). The shell's top,
`shell/rtl/foldsim_afu.sv.in`, is filled in per design by
`foldsim_flow.py afu` (`tools/foldsim/foldsim_flow.py`). It needs two things
from the design.

### A control binding

The control endpoint (`shell/rtl/foldsim_ctrl.sv`) drives and reads a few
roles. Without a manifest, each role binds the design's port of the
endpoint's own name (`reset`, `start`, `busy`, `dcr_req_*`, `dcr_rsp_*`) where
the design has it, with the CSR widths of the bound ports.
`[platform.control]` in the manifest names other ports for them. From `examples/picorv32-array/pico_v80.toml`:

```toml
[platform.control]
# pico_v80's own port names bound to the control endpoint's roles.
reset = "rst"
start = "go"
busy = "running"
csr_addr_width = 12
csr_data_width = 32
csr_req = { valid = "host_req_valid", rw = "host_req_write", addr = "host_req_addr", data = "host_req_data" }
csr_rsp = { valid = "host_rsp_valid", data = "host_rsp_data" }
```

The roles (`afu` in `tools/foldsim/foldsim_flow.py`):

| Role | Direction | Meaning |
|---|---|---|
| `reset` | shell drives | the target's reset |
| `start` | shell drives | start the run |
| `csr_req.valid`, `.rw`, `.addr`, `.data` | shell drives | a register request from the host |
| `csr_rsp.valid`, `.data` | shell reads | the register response |
| `busy` | shell reads | the target is running |

A name starting with `!` binds an active-low port (one-bit roles only). A
role left out is tied off. `csr_addr_width` and `csr_data_width` default to
12 and 32.

### Memory ports

The design's device-memory masters are AXI4 ports named
`m_axi_mem_<k>_<signal>` on the top (`aw*`, `w*`, `b*`, `ar*`, `r*` with
`awid`, `awlen`, `wstrb`, `wlast`, `rlast`, ...), as in
`examples/picorv32-array/pico_v80.sv` and the port macro in
`shell/rtl/foldsim_afu.sv.in`. The kernel binds at least one; a design with
no device memory leaves `m_axi_mem_0` idle, as `pico_v80` does.

`[platform]` gives their shape, read by `foldsim_flow.py`:

| Key | Meaning |
|---|---|
| `kernel` | the kernel's top (`foldsim_afu`) |
| `adapter` | the memory adapter (`axi4`) |
| `mem_ports` | the number of memory ports: 1, 2, 4, 8, 16 or 32 (`mem_ports` in `foldsim_flow.py`) |
| `mem_id_width` | the AXI ID width |
| `mem_channel_shift` | the channel shift of the address map |
| `clock_mhz` | the kernel clock |
| `device` | the FPGA part (`xcv80-lsva4737-2MHP-e-S` for the V80) |

The repository's `README.md` says the shell takes "up to 8 AXI4 memory
ports"; the flow code accepts up to 32. Read the code
(`foldsim_flow.py mem_ports`) for the current limit.

A Verilator check of the binding is the PicoRV32 host build:
`examples/picorv32-array/host/build.sh` (`emul`) runs the host program on
the kernel in-process, against a golden result from the unfolded RTL.

## Common failure messages

From the driver (`tools/foldsim/foldsim.py`) and the passes. The driver's own
messages go to stderr and exit 1; see
[driver_reference.md](driver_reference.md#exit-codes).

| Message | Cause | Fix |
|---|---|---|
| `classes not in <top>: <names>` | a class module is not instantiated under the top | check the module name; a parameterized module may have a specialized name |
| `--class-at <spec>: not TAG@GLOB` | malformed `--class-at` | `TAG@GLOB`, `TAG` an identifier |
| `--class-at <tag>: a module of the design has that name` | the tag collides with a module name | pick another tag |
| `a fused class is two modules, A+B` / `A+B: not instantiated by the same module` | a bad fused pair | fuse only siblings |
| `<list>: unsupported option <token> in a source list` | a simulator flag in the source list | only `+define+`, `+incdir+`, `-f`, `-F` and files |
| `--rewrite <f>: no '<A>' in it` | the rewrite's text is not in the file | match the source exactly |
| `manifest <file> [<sec>] <key>: no driver option <dest>` | a typo, or a flow key in a driver section | see [driver_reference.md](driver_reference.md#the-manifest) |
| `asynchronous reset in a folded model` | an async reset reached a fold without conversion | should not happen through the driver; report it |
| `initialized memory in a folded model` | a memory with initial contents inside a class | load it through the design's ports instead |
| `a model has a single clock input` | a class with two clocks | split the clock domains out of the class |
| `inout port on a model` | an `inout` port on a class | not supported |
| `black box '<m>' ... has no pipeline contract` | a black box inside a class | add the contract attributes |
| `--copies auto: no choice that places ... within ...` | nothing fits the budget | raise `--lut-budget` or change the recipe ([cost_model.md](cost_model.md)) |
| `--state auto: nothing fits the V80 region (II N)` | no state placement fits | see [state_and_memory.md](state_and_memory.md) |
| `foldsim: error: the SLR check refuses this netlist: ...` | the netlist cannot place on the region | see [multi_slr.md](multi_slr.md) |

## Checklist

- [ ] The design imports with `circt-verilog` and folds with no classes.
- [ ] Every class has plain ports, one clock, no initialized memories, and
      black boxes only with a pipeline contract.
- [ ] The design gate MATCHes under stalls and bubbles
      ([verification_guide.md](verification_guide.md)).
- [ ] The manifest holds the whole recipe; the command line holds only run
      options.
- [ ] For an FPGA: `[platform]` is set, the control ports carry the endpoint's
      names or `[platform.control]` binds them, the memory
      masters are named `m_axi_mem_<k>_*`, and the application gate in the
      emulator is EXACT.
- [ ] Before an image: the fit gate passes ([cost_model.md](cost_model.md))
      and the logic screen is clean ([beacon_integration.md](beacon_integration.md)).
