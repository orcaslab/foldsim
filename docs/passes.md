# Passes

This document describes every Foldsim pass, in the order the driver runs it.
For each pass it gives the file, what goes in and what comes out, the rules
the input must follow, the main options, the driver option that turns it on,
and the tests that cover it.

Read [architecture.md](architecture.md) first: it explains the terms
([class](glossary.md#class), [model](glossary.md#model),
[thread](glossary.md#thread), [copy](glossary.md#copy),
[frame](glossary.md#frame), [slot](glossary.md#slot), [II](glossary.md#ii))
that this document uses without repeating.

## Where passes live

| What | Where |
|---|---|
| Pass definitions, descriptions and options | `include/foldsim/Passes.td` |
| Pass implementations | `lib/Transforms/*.cpp` |
| The tool that runs them | `tools/foldsim-opt/foldsim-opt.cpp` (`foldsim-opt`): Foldsim's passes, Beacon's passes, and CIRCT's HW, Comb, Seq, SV and Synth passes |
| The pipeline | `main()` in `tools/foldsim/foldsim.py` |
| Lit tests | `test/Transforms` (one pass, FileCheck), `test/Simulation` (Verilator runs against the target), `test/Driver` (the driver) |

Every pass is exact by design: it changes how the simulator is built, never
what the target computes on a target cycle. The descriptions in
`include/foldsim/Passes.td` say "Exact" where a rewrite could look otherwise.

You can run one pass by hand with `foldsim-opt`, as the lit tests do. For
example, the first RUN line of `test/Transforms/compose.mlir`:

```sh
foldsim-opt %s --foldsim-extract-models="module=Top models=Child netlist" --foldsim-compose="module=Top" | FileCheck %s
```

(`%s` is lit's name for the test file.)

## The pipeline

`main()` in `tools/foldsim/foldsim.py` runs the steps below in this order. A
step in *italics* is a CIRCT tool or pass, not a Foldsim pass.

| # | Step | Runs when | Driver option |
|---|---|---|---|
| 1 | *`circt-verilog --ir-hw`*, or for a FIRRTL circuit *`firtool --ir-hw --lower-to-core`* then [`foldsim-firrtl-to-hw`](#foldsim-firrtl-to-hw) | always | `--srcs`, `--src`, `--define`, `--incdir`, `--format` |
| 1b | [`foldsim-forward-clocks`](#foldsim-forward-clocks) | always (a no-op without a clock passed through a module) | — |
| 2 | [`foldsim-black-boxes`](#foldsim-black-boxes) | the design has a `black_box` attribute | — |
| 3 | class marking (driver code, not a pass) | `--class-at`, `--class-auto` | `--class-at`, `--class-auto` |
| 4 | *`circt-opt --hw-flatten-modules`* | always; classes stay instances | — |
| 5 | [`foldsim-clock-gates`](#foldsim-clock-gates), then [`foldsim-sync-async-resets`](#foldsim-sync-async-resets) | always (each a no-op without clock gates or asynchronous resets) | — |
| 6 | [`foldsim-localize-read-addresses`](#foldsim-localize-read-addresses) | always | `--localize-read-addresses`, `--retime-memory-reads` |
| 7 | *`circt-opt --seq-retime-firmem-reads`* | always | `--retime-memory-reads` |
| 8 | [`foldsim-lane-scan`](#foldsim-lane-scan) | asked | `--lane-scan` |
| 9 | [`foldsim-outline-scopes`](#foldsim-outline-scopes) | asked | `--outline-scopes` |
| 10 | [`foldsim-remove-dead-state`](#foldsim-remove-dead-state) | always | — |
| 11 | [`foldsim-split-array-registers`](#foldsim-split-array-registers) | asked | `--split-array-registers` |
| 12 | [`foldsim-memories-to-registers`](#foldsim-memories-to-registers) | memories chosen | `--memory-registers` |
| 13 | [`foldsim-extract-models`](#foldsim-extract-models) | once per module with classes, innermost first | `--absorb-exclusive`, `--absorb-registers`, `--direct-outputs` |
| 14 | [`foldsim-fuse-models`](#foldsim-fuse-models) | a class `A+B` | class `A+B` |
| 15 | [`foldsim-lower-wide-negation`](#foldsim-lower-wide-negation) | asked | `--prefix-negate` |
| 16 | [`foldsim-narrow-shift-amounts`](#foldsim-narrow-shift-amounts) | asked | `--narrow-shifts` |
| 17 | *`comb-balance-mux`* | asked | `--balance-mux` |
| 18 | [`foldsim-compress-add-trees`](#foldsim-compress-add-trees) | asked | `--compress-adds` |
| 19 | [`foldsim-index-class-inputs`](#foldsim-index-class-inputs) | asked | `--index-class-inputs` |
| 20 | [`OPTIMIZE`](#optimize-the-per-model-clean-up) | always | — |
| 21a | [`foldsim-fold-static`](#foldsim-fold-static) | `--static` | `--static` and many more |
| 21b | [`foldsim-compose`](#foldsim-compose) | without `--static` | `--schedule`, `--copies`, `--nest`, ... |
| 22 | [`foldsim-merge-memories`](#foldsim-merge-memories) | `--static`, asked | `--csf-merge-links` |
| 23 | [`foldsim-split-masked-memories`](#foldsim-split-masked-memories) | always | — |
| 24 | [`foldsim-replicate-controls`](#foldsim-replicate-controls) | `--static` | `--control-fanout`, `--fanout`, `--fanout-logic` |
| 25 | [`foldsim-table-roms`](#foldsim-table-roms) | `--static`, asked | `--table-roms`, `--table-roms-min-depth` |
| 26 | *`canonicalize`*, [`foldsim-sort`](#foldsim-sort), *`cse`* | always | — |
| 27 | [`foldsim-slr-split`](#foldsim-slr-split) | asked | `--slr-split` |
| 28 | *`firtool`* | always | — |

Steps 10 to 26 run in one `foldsim-opt` call (the `pipeline` list in `main()`).
With `--copies auto`, `--slr-groups` or an SLR region, the driver first writes
the models to `models.mlir` and runs steps 21 onward from there.

Two passes are not in the pipeline. [`foldsim-fame5`](#foldsim-fame5) is the
threading that `foldsim-compose` calls as a function, also available alone.
[`foldsim-find-pipelines`](#foldsim-find-pipelines) is a report.

The driver also runs `foldsim-fold-static` with `schedule-only` several times
before step 21 to search for a configuration: in `choose_copies()`,
`choose_pages()`, `choose_state()`, `domain_merge()` and `slr_options()`. Those
runs build no simulator. See [cost_model.md](cost_model.md).

```mermaid
flowchart LR
  subgraph prep["Prepare (steps 2-9)"]
    BB[black-boxes] --> SAR[sync-async-resets] --> LRA[localize-read-addresses] --> LS[lane-scan] --> OS[outline-scopes]
  end
  subgraph cut["Cut models (10-14)"]
    RDS[remove-dead-state] --> SAR2[split-array-registers] --> M2R[memories-to-registers] --> EM[extract-models] --> FM[fuse-models]
  end
  subgraph rew["Per-model rewrites (15-20)"]
    LWN[lower-wide-negation] --> NSA[narrow-shift-amounts] --> CAT[compress-add-trees] --> ICI[index-class-inputs] --> OPT[OPTIMIZE]
  end
  subgraph build["Build (21-27)"]
    FS["fold-static<br/>or compose"] --> MM[merge-memories] --> SMM[split-masked-memories] --> RC[replicate-controls] --> TR[table-roms] --> SRT[sort] --> SLR[slr-split]
  end
  prep --> cut --> rew --> build
```

---

## Stage 1: prepare the design

### foldsim-firrtl-to-hw

- **File:** `lib/Transforms/FirrtlImport.cpp`. Scope: the whole module.
- **In:** `firtool --ir-hw --lower-to-core` of a FIRRTL circuit (Chisel's
  output): hw, comb and seq, the modules as firtool keeps them (deduplicated
  by FIRRTL's dedup), memories as `seq.firmem`, prints and assertions as `sim`
  and `verif` ops, OM classes and Emit ops beside the design.
- **Out:** the same design without what firtool makes of `printf`, `assert`,
  `assume`, `cover` and `stop` (every verif op, every `sim.triggered` with
  its body, prints and terminations, then the formats, streams, clock
  conversions and logic only they read), and without the OM classes and Emit
  ops. DPI functions and their calls stay.
- **Why:** the Verilog import drops prints, assertions and covers
  (`foldsim-profile-covers{drop}` on its Moore IR); the FIRRTL import leaves
  the rest of the flow the same kind of design.
- **Driver:** run on firtool's output when the sources are a FIRRTL circuit
  (`--format firrtl`, or one `.fir` / `.fir.mlir` source), in the same
  `foldsim-opt` run as `foldsim-forward-clocks` and discovery's report.
  A verification op whose result the design's logic reads is refused.
- **Tests:** `test/Transforms/firrtl-to-hw.mlir`,
  `test/Transforms/firrtl-to-hw-errors.mlir`, and end to end
  `test/Driver/fsim-firrtl.test`.

### foldsim-forward-clocks

- **File:** `lib/Transforms/ForwardClocks.cpp`. Scope: the whole module.
- **In:** modules with a clock output that is one of their clock inputs as
  it is, directly, through wires, or through such an output of an instance
  below (a clock node passing its clock on: Chisel's diplomacy routes every
  clock domain's clock through the modules this way).
- **Out:** every user of such an output of an instance reads the instance's
  matching clock input instead, and the port is removed (unless the module
  is public). A clock made by logic (a gate, a mux, a divider) is left as it
  is. A clock that never rises (`seq.const_clock`, a clock input the harness
  ties low: chipyard's serial-TL clock, which reaches the chip as bits
  through an IO cell) is folded: a private module's clock input that every
  instance ties to the same constant clock (a constant clock made bits and
  a clock again through passthroughs counts) becomes that constant inside it
  and the port is removed, a register on a constant clock (without an asynchronous
  reset) is its initial value (its preset, else zero), and a memory write
  port on one is erased.
- **Why:** the simulators have one clock, which must reach every register
  directly; and `foldsim-extract-models` refuses a class output its parent
  reads that has no bits (a clock), and a class clock that is not one of its
  parent's inputs.
- **Driver:** run on the import, Verilog or FIRRTL, before discovery's report.
- **Tests:** `test/Transforms/forward-clocks.mlir`.

### foldsim-black-boxes

- **File:** `lib/Transforms/BlackBoxes.cpp`. Scope: the whole module.
- **In:** a design where some modules carry the `black_box` Verilog attribute:
  a core that the synthesis flow provides (a vendor floating-point unit, for
  example), whose RTL body is empty or a stand-in.
- **Out:** each such module becomes an `hw.module.extern` with the same ports
  and attributes. Flattening keeps its instances.
- **Why:** the threading folds a black box by its *pipeline contract*, the
  attributes `fixed_latency`, `clock`, `clock_enable`, `data_in`, `data_out`,
  `tie` and `pure_pipeline` documented in `lib/Transforms/Pipelines.h`
  (`getPipelineContract()`).
- **Driver:** run when the imported design contains `black_box`.
- **Tests:** no lit test runs this pass by name. Black boxes with contracts
  are covered by `test/Transforms/fame5-fold.mlir`,
  `test/Transforms/fame5-kept-boxes.mlir` and
  `test/Transforms/find-pipelines.mlir`.

### foldsim-sync-async-resets

- **File:** `lib/Transforms/PrepareNetlist.cpp`. Scope: each `hw.module`.
- **In:** registers with an asynchronous reset.
- **Out:** each becomes a synchronously reset register read through a select
  on the reset. The value is the same in every target cycle: the simulator
  steps one target cycle at a time, with the reset one of the cycle's inputs.
- **Why:** `foldsim::threadModel()` (`lib/Transforms/FAME5.cpp`) refuses
  "asynchronous reset in a threaded model".
- **Driver:** run on the flat design, after `foldsim-clock-gates` (which
  tells a gated synchronous reset from an asynchronous one), in the same
  `foldsim-opt` run as `foldsim-localize-read-addresses`. The register is
  changed in place, so `--snapshot` follows it through the pass.
- **Tests:** no lit test runs this pass by name.

### foldsim-clock-gates

- **File:** `lib/Transforms/ClockGates.cpp`. Scope: the whole module.
- **In:** `seq.clock_gate` ops, and latch-based integrated clock gates as an
  ICG cell's behavioural model imports: `seq.to_clock` of the clock ANDed
  with an `llhd.sig` driven only by `llhd.assign ... if ~clk` (a latch
  transparent while the clock is low).
- **Out:** every register, memory port, clocked DPI call and clock gate a
  gate clocks moves to the gate's source clock with the gate's enable: a
  register's next value selected by it, a synchronous reset ANDed with it
  (an asynchronous one unchanged), a memory port's or a call's enable ANDed
  with it (a read of latency 0 is combinational and left as it is). A module
  clock input that an instance feeds with a gated clock gets an input
  `<clock>_foldsim_enable`, fed by the gate's enable (true at ungated
  instances), and is gated by it inside. The latch's enable is its input as
  it is while the clock is low: what the cell samples at the rising edge.
- **Why:** a folded or cycle-based simulator has one clock;
  `foldsim-extract-models` refuses "clock of a model not from a parent
  input" and the CPU backend a derived clock. A clock gate opens or closes
  the clock for a whole cycle, so it is exactly an enable on that clock.
- **Driver:** always, on the flat design (a gate is local to its module
  once the module is flat), before `foldsim-sync-async-resets`.
- **Refuses:** a gated clock used as a value or leaving its module.
- **Tests:** `test/Transforms/clock-gates.mlir`; end to end against
  Verilator, `test/Driver/cpu-clock-gate.test`.

### foldsim-localize-read-addresses

- **File:** `lib/Transforms/LocalizeReadAddresses.cpp`. Scope: the whole module.
- **In:** the flat design, with classes still instances. Memories read
  asynchronously that CIRCT's `seq-retime-firmem-reads` would make
  synchronous (block RAM).
- **Out:** where such a memory's read address comes from registers inside a
  class instance (a kept boundary), the crossed modules get
  `<output>_foldsim_next` outputs or `<input>_foldsim_next` inputs carrying the
  next value, and the memory's module gets a register of each next value. The
  address is then computed from local registers, so the read can be retimed
  without inlining the class.
- **Options:**

  | Option | Default | Meaning |
  |---|---|---|
  | `mode` | `off` | Memories without a `ram_style` hint: `off` leaves them alone, `auto` takes them too. |
  | `min-bits` | 0 | In `auto` mode, skip unhinted memories of fewer bits. |
  | `verbose` | false | Print how many reads were localized. |

- **Driver:** always run; `--localize-read-addresses auto` with
  `--retime-memory-reads N` sets `mode=auto min-bits=N`.
- **Tests:** `test/Simulation/static-localize-read-addresses.test`,
  `test/Simulation/static-localize-read-addresses-nested.test`.

### foldsim-lane-scan

- **File:** `lib/Transforms/LaneScan.cpp`. Scope: the whole module.
- **In:** the flat top (the unfolded parent of the classes). The instances of
  one module, at least `min-lanes` of them, are *lanes*.
- **Out:** the per-lane glue in the parent (ops that are the same for every
  lane) moves into a new module `<module>_lane_<lane module>`, one instance per
  lane, which becomes a class. Reductions across lanes (XOR/OR/AND/ADD,
  priority chains, indexed selects, carries) become zero-latency chains
  through those instances. The pass prints `lane-scan: cell <name>`; the
  driver reads that line and adds the cell as a class.
- **Options:** `module`, `lanes` (all modules with enough instances if
  empty), `min-lanes` (default 4), `dry-run`.
- **Driver:** `--lane-scan`, `--lane-scan-modules`, `--lane-scan-min`.
- **Tests:** `test/Transforms/lane-scan.mlir`,
  `test/Transforms/lane-scan-rotated.mlir`,
  `test/Simulation/static-lane-scan.test` and the other
  `test/Simulation/static-lane-scan-*.test`.

### foldsim-outline-scopes

- **File:** `lib/Transforms/OutlineScopes.cpp`. Scope: the whole module.
- **In:** a flat module with a generate loop, whose registers are named
  `PREFIX<i>.<...>` after flattening.
- **Out:** each iteration's registers, and the logic whose users are all in
  that iteration, become an instance `PREFIX<i>.NAME` of a new module `NAME`.
  The iterations must be the same logic; an op whose attributes differ between
  iterations stays in the parent and feeds an input. The pass prints
  `outline-scopes: cell NAME (...)`; the driver adds `NAME` as a class.
- **Options:** `scopes`, a list of `MODULE:PREFIX=NAME`.
- **Driver:** `--outline-scopes MODULE:PREFIX=NAME,...`.
- **Tests:** `test/Transforms/outline-scopes.mlir`.

---

## Stage 2: cut the models

### foldsim-remove-dead-state

- **File:** `lib/Transforms/RemoveDeadState.cpp`. Scope: each `hw.module`.
- **In/out:** removes registers, memories and logic that reach no module
  output, instance input or side-effecting op, through any number of
  registers. Canonicalization already removes unused values, but not a
  register in a cycle of its own, such as an unconnected counter.
- **Invariant:** registers and memories with a symbol stay.
- **Statistic:** `removed`.
- **Driver:** always, first in the pipeline (so models are cut with only
  the ports that are read) and again in `OPTIMIZE`.
- **Tests:** `test/Transforms/remove-dead-state.mlir`.

### foldsim-split-array-registers

- **File:** `lib/Transforms/SplitArrayRegisters.cpp`. Scope: each `hw.module`.
- **In:** a register of array type, with no symbol and no preset, read only by
  `hw.array_get` at constant indices.
- **Out:** one register per element (nested arrays level by level). Logic
  that reads one element can then move into a model with
  `foldsim-extract-models absorb-registers`.
- **Options:** `max-elements` (0: any), `modules` (all if empty).
- **Statistic:** `split`.
- **Driver:** `--split-array-registers MODULE,...`.
- **Tests:** `test/Transforms/split-array-registers.mlir`.

### foldsim-memories-to-registers

- **File:** `lib/Transforms/MemoriesToRegisters.cpp`. Scope: the whole module.
- **In:** memories named `<module>:<name>`. `circt-verilog --detect-memories`
  makes a memory of every register array it can, including associative tables
  read at every entry each cycle (a cache's MSHR table). Folded, such a memory
  is copied once per read port.
- **Out:** a register per entry, `<name>_<entry>`. A read at a constant
  address becomes that register; another read becomes a select.
- **Invariant:** only memories with read latency 0 and write latency 1, no
  read-write ports, no initial content and one write clock qualify. Others
  named are left as memories, with a warning.
- **Driver:** `--memory-registers auto|off|REGEX`. With `auto`,
  `memory_registers()` in `tools/foldsim/foldsim.py` lets
  `tools/foldsim/foldsim_storage.py` price both forms.
- **Tests:** `test/Transforms/memories-to-registers.mlir`,
  `test/Simulation/memory-registers.mlir`,
  `test/Driver/memory-registers.test`.

### foldsim-extract-models

- **File:** `lib/Transforms/ExtractModels.cpp`. Scope: the whole module.
- **In:** a flat parent `module` that instantiates the `models` modules.
- **Out:** the instances are removed; the parent gets a port for each value
  it exchanges with them, named `<instance>_<port>`. With `netlist`, the
  parent's own logic becomes `<module>_model` and the parent becomes a
  *netlist* (attribute `foldsim.netlist`) that only instantiates
  `<module>_model` and the models.
- **Invariants:**
  - Clock ports are left out; models take their clock from the simulator.
  - A model's clock must come from a parent input ("clock of a model not
    from a parent input").
  - No inout ports on a model.
  - An output bit that is always the same constant is used as that constant,
    not passed on.
- **Options:**

  | Option | Meaning |
  |---|---|
  | `module` | The parent to cut. |
  | `models` | The class modules. |
  | `netlist` | Keep the parent as a netlist of its own model and the models. |
  | `absorb-logic=N` | Move logic of up to N ops that drives a model input, the same for every instance, into the model. The driver passes `ABSORB_LOGIC = 64`. |
  | `absorb-exclusive` | For these models (globs), an input whose logic is over N ops takes the part that reaches that input alone. |
  | `absorb-registers` | With `absorb-exclusive`: that logic may pass through registers, which move into the model. |
  | `absorb-register-logic` | With `absorb-registers`: the op limit through registers (0: `absorb-logic`'s). |
  | `direct-outputs` | With `netlist`: an output that is only wiring of model outputs, inputs and constants is wired in the netlist directly. |
  | `input-bits` | Inputs for model outputs, as `<instance>_<port>:<hi>:<lo>`, to match an existing interface. |

- **Driver:** one call per module that instantiates classes, innermost first
  (`visit()` in `main()`), always with `netlist`.
- **Tests:** `test/Transforms/extract-models.mlir`,
  `test/Transforms/extract-models-direct-outputs.mlir`,
  `test/Transforms/absorb-exclusive.mlir`,
  `test/Transforms/absorb-registers.mlir`,
  `test/Transforms/absorb-broadcast.mlir`; it is the first step of most
  `test/Transforms/fold-static-*.mlir` tests.

### foldsim-fuse-models

- **File:** `lib/Transforms/FuseModels.cpp`. Scope: the whole module.
- **In:** a netlist from `foldsim-extract-models` with `netlist`, and groups
  `A+B` of models in it.
- **Out:** each `A` instance is paired with the one `B` it exchanges bits
  with, and the pair becomes one instance of a flat model `A_B`. Inputs wired
  only from the partner's outputs are connected inside; the rest become ports
  `<model>_<port>`.
- **Invariants:** both models must use the same clock; every `A` must pair
  with exactly one `B`. The driver rejects a fused class that is not two
  modules ("a fused class is two modules, A+B") or whose modules have
  different parents.
- **Options:** `module`, `groups` (`<A>+<B>`).
- **Driver:** a class written `A+B`.
- **Tests:** `test/Transforms/fuse-models.mlir`.

---

## Stage 3: per-model rewrites

These rewrites are exact and run on every model before it is folded. They
reduce the area or the logic depth of logic that will be replicated or
evaluated many times. Each takes effect only when its driver option is given
a non-zero value.

### foldsim-lower-wide-negation

- **File:** `lib/Transforms/LowerWideNegation.cpp`. Scope: each `hw.module`.
- **Rewrite:** a negation `0 - x` of at least `min-width` bits becomes
  `x ^ (P << 1)`, where `P` is the prefix OR of `x`, built in log2(width)
  stages. A carry chain grows linearly with width; the prefix grows with its
  log. The case it targets is `x & -x`, the lowest set bit of a wide priority
  select.
- **Options:** `min-width` (default 65).
- **Driver:** `--prefix-negate MIN_BITS`.
- **Tests:** `test/Transforms/lower-wide-negation.mlir`,
  `test/Simulation/static-wide-select.test`.

### foldsim-narrow-shift-amounts

- **File:** `lib/Transforms/NarrowShiftAmounts.cpp`. Scope: each `hw.module`.
- **Rewrite:** a shift of at least `min-width` bits by a non-constant amount
  becomes `hi != 0 ? fill : x op zext(lo)`, with `lo` the amount's low
  ceil(log2 width) bits. A split evaluation then carries those bits, not the
  whole amount.
- **Options:** `min-width` (default 17).
- **Driver:** `--narrow-shifts MIN_WIDTH`.
- **Tests:** `test/Transforms/narrow-shift-amounts.mlir`.

### foldsim-compress-add-trees

- **File:** `lib/Transforms/CompressAddTrees.cpp`. Scope: each `hw.module`.
- **Rewrite:** a tree of additions with at least `min-operands` addends (a
  population count written as a tree of two-input adds) becomes a compressor
  tree of full and half adders (CIRCT's `datapath::CompressorTree`) and one
  final addition.
- **Options:** `min-operands` (default 64).
- **Driver:** `--compress-adds MIN_ADDENDS`.
- **Tests:** `test/Transforms/compress-add-trees.mlir`,
  `test/Simulation/static-wide-count.test`.

### foldsim-index-class-inputs

- **File:** `lib/Transforms/IndexClassInputs.cpp`. Scope: the whole module.
- **In:** a model input of type `!hw.array<N x iW>` (N a power of two, at
  least `min-elements`) that the model only reads at computed indices, fewer
  times than it has elements.
- **Out:** each read becomes an output `<input>_index<r>` and an input
  `<input>_at<r>`; the netlist reads the element at that index. A crossbar
  arbiter that reads every bank's data but uses one element then reads one
  element per read.
- **Options:** `module`, `min-elements` (default 4), `min-instances`
  (default 1), `inputs-only` (default true), `max-producers` (default 1),
  `verbose`.
- **Driver:** `--index-class-inputs`, `--index-min-elements`;
  `--index-class-links` sets `inputs-only=false` with
  `--index-max-producers`.
- **Tests:** `test/Transforms/index-class-inputs.mlir`,
  `test/Simulation/static-index-class-inputs.test`,
  `test/Simulation/static-index-class-links.test`.

### OPTIMIZE: the per-model clean-up

The list `OPTIMIZE` in `tools/foldsim/foldsim.py` runs on every model before
the simulator is built. It is not a single pass:

| Pass | From | Purpose |
|---|---|---|
| `hw-expand-array-writes` | CIRCT | A write of one array element becomes a select per element. |
| `beacon-fold-zero-width` | Beacon | Removes zero-width values, which `firtool` cannot emit. |
| `foldsim-remove-dead-state` | Foldsim | As in stage 2, inside each model. |
| `seq-reg-const-prop` | CIRCT | Register constants. |
| `comb-share-adders` | CIRCT | Shared adders. |
| `canonicalize` | MLIR | — |
| `comb-low-bits-narrowing` | CIRCT | Narrowed low bits. |
| `canonicalize` | MLIR | — |
| `foldsim-sort` | Foldsim | Topological order, so CSE can merge duplicates. |
| `cse` | MLIR | — |

The comment above `OPTIMIZE` explains why these matter: once every register
of a model is replicated per thread, a constant register or a shared adder
saves area once per instance.

### foldsim-sort

- **File:** `lib/Transforms/Sort.cpp`. Scope: any op.
- **What:** orders the ops of each block of a graph region topologically,
  the same order as MLIR's `topological-sort`, in O((n + e) log n).
- **Tests:** `test/Transforms/sort.mlir` checks that the output is identical
  to `--topological-sort`.

---

## Stage 4: build the simulator

Exactly one of the next two passes runs. `--static` selects
`foldsim-fold-static`; otherwise the driver runs `foldsim-compose`.
[architecture.md](architecture.md) explains the difference.

### foldsim-compose

- **File:** `lib/Transforms/Compose.cpp`. Scope: the whole module.
- **In:** the netlist `module` from `foldsim-extract-models` with `netlist`.
- **Out:** the module `sim` (default `foldsim_sim`):
  - The netlists it instantiates are inlined; each model's instances are
    threaded into one module (`foldsim::threadModel()` from
    `lib/Transforms/FAME5.cpp`, as `foldsim-fame5` with `clock-enable` and
    `thread-index`).
  - Ports `hostClock`, `hostReset`, and for each netlist port `x` a channel
    `x_valid`, `x_ready`, `x_bits`.
  - A [token fabric](glossary.md#token-fabric): each producer thread has
    `channel-depth` slots; a producer is ready while each reader has read all
    but at most one token.
- **Invariants:** with `nest`, every model must be picked in turn ("nest: the
  nested order is a static order; it needs every model picked in turn
  (ready-schedule=false)").
- **Options:**

  | Option | Default | Meaning |
  |---|---|---|
  | `ready-schedule` | true | Pick a thread whose inputs are all there; false: the next in turn. |
  | `relay` | — | Models, or `<model>:<model>` pairs, whose channels get a relay stage (four slots, every signal registered). |
  | `channel-depth` | 2 | Slots per producer thread, a power of two. |
  | `staged-tokens` | false | Write each token a host cycle after it is taken, forwarded until then. |
  | `banked-tokens` | false | Keep a producer's slots in memory also when a reader selects among producers by thread. |
  | `copies` | — | `<model>:<count>`: several threaded copies, each a contiguous range of instances. |
  | `nest`, `nest-skew`, `nest-control`, `nest-offsets` | off | Nested folding: a thread and its parent's are current together; `nest-control` is `local`, `wired` or `counters`. |
  | `domains` | false | Emit a tree of modules, one per class, nested as the class tree. |
  | `region-loads`, `registered-state`, `commit-select`, `state-stages`, `staged-ram-writes`, `pipeline-multipliers`, `compact-staging`, `fold-pipelines`, `idle-slots`, `pipeline-depth`, `unreverse-addresses`, `read-port-depth`, `eager-depth`, `memory-loads` | — | Passed to the threading of each model; see [`foldsim-fame5`](#foldsim-fame5). |
  | `commit-enable`, `block-state-depth` | — | One-thread models commit by clock enable; deep thread state asks for block RAM. |

- **Driver:** the driver options of the same names (`--schedule ready|in-turn`
  for `ready-schedule`, `--relay`, `--channel-depth`, `--copies`, `--nest`,
  `--domains`, `--registered-state`, ...).
- **Tests:** `test/Transforms/compose.mlir`,
  `test/Transforms/compose-relay.mlir`,
  `test/Transforms/compose-staged.mlir`,
  `test/Transforms/compose-domains.mlir`,
  `test/Transforms/nest-errors.mlir`; Verilator runs in
  `test/Simulation/nest.mlir`, `test/Simulation/nest-siblings.mlir`,
  `test/Simulation/in-turn-threads.mlir`,
  `test/Simulation/staged-tokens.mlir`,
  `test/Simulation/fold-pipelines.mlir` and others;
  `test/Driver/schedule.test`.

### foldsim-fold-static

- **File:** `lib/Transforms/StaticFold.cpp` (the largest file of the project),
  with helpers listed below. Scope: the whole module.
- **In:** the netlist `module` from `foldsim-extract-models` with `netlist`.
- **Out:** the simulator `sim` on a schedule fixed at compile time. A target
  cycle is a [frame](glossary.md#frame) of [II](glossary.md#ii) host cycles;
  in each slot each class's copy evaluates one instance in one pass. The
  netlist's ports are token channels; a frame starts when every input has a
  token and every output has room. The pass prints
  `foldsim-fold-static: II = <n>` and writes the schedule to `report`
  (the driver's `schedule.txt`).
- **Order of work** (`StaticFolder::run()`, called from
  `FoldStaticPass::runOnOperation()`): analyze each class, plan pages,
  storage, state in RAM, scratch, the constant-shell fold, stages and pass
  splits; schedule; choose windows and gates; then, unless `schedule-only`,
  build each copy (`buildCopy`), the simulator (`buildSim`), the SLR groups
  (`extractGroups`) and the domains (`extractDomains`).
- **Invariants and common errors:**
  - Each model has a single clock input ("a model has a single clock input")
    and is a module ("a model must be a module").
  - The netlist is only wiring and models ("not wiring or a model in a
    netlist").
  - Late outputs must not form a combinational loop across classes: "even
    with a ready pass per late output the frame has a cycle: a combinational
    loop through the ports, ..." lists the outputs of the loop.
  - Every glob in an option must match a class (for example
    "registered-links: no class matches '...'").
  - Classes of more than one instance get their fixed-latency pipelines folded
    (`foldPipelines()`, using `lib/Transforms/Pipelines.cpp`).

The pass has more than 200 options, all in `def FoldStatic` in
`include/foldsim/Passes.td`. The driver sets most of them from options of the
same name. The tables below group the ones a new user meets first.

**Schedule shape**

| Option | Default | Meaning |
|---|---|---|
| `copies` | — | `<model>:<count>`: several copies, each a contiguous range of instances. |
| `interleave-copies` | false | Copies take every k-th instance instead. |
| `nest` | false | Instances numbered by their parents'; slot tables driven by a sequencer tree along the class tree. |
| `modulo` | false | Overlap consecutive frames' evaluations. |
| `min-ii` | 0 | With `modulo`: the shortest frame the search starts from. |
| `ready-levels` | `auto` | Split a model's late outputs into ready passes by level: `off`, `auto`, `always`, `rank`. |
| `ready-choice` | — | Give the choice of ready passes instead of searching (from an earlier report). |
| `one-cycle-links` | true | Forward a link's write to a read in the same host cycle. Driver: `--two-cycle-links` turns it off. |
| `overlap-frames` | true | Decide the next frame before this one's outputs are pushed. Driver: `--serial-frames` turns it off. |
| `bubbles` | false | An input `advance`: low puts an idle slot in the frame. |
| `schedule-only` | false | Stop after the schedule; build nothing. |
| `report` | — | File for the schedule. |

**Links between classes**

| Option | Default | Meaning |
|---|---|---|
| `zero-latency-links` | false | A reader takes a shallow late link in its producer's host cycle. |
| `zero-latency-chains` | false | With it, chains of late links across classes in one host cycle. |
| `registered-links` | — | Classes whose links are always taken from the read register. |
| `share-link-writes` | true | Bits several classes read are registered once, then written to each link. |
| `share-links` | false | Outputs driven by the same value are one producer. |
| `compact-links` | false | A link keeps only the producer instances its reader takes. |
| `link-block-depth`, `link-ultra-depth` | 0 | Deep link memories in block RAM or URAM. |
| `link-kinds` | — | `<producer>:<reader>:distributed|block|ultra|hbm` per pair of models. |
| `split-latency`, `split-latency-file` | — | Extra host cycles for classes split across SLRs. |

**State and storage** (see [state_and_memory.md](state_and_memory.md))

| Option | Default | Meaning |
|---|---|---|
| `storage` | — | `<model>:<store>=<kind>`, kind a Vivado `ram_style`: `registers`, `distributed`, `block`, `ultra`. |
| `register-state-entries` | 2 | State of at most this many instances stays in flops. |
| `page` | — | `<model>:<p>`: paged register state moved in and out p host cycles at a time. |
| `state-in-ram` | — | `<glob>[:<min-bits>[:<P>]]`: a class's registers in RAM rows. |
| `state-in-ram-pp` | false | The pass-partitioned form: registers packed into P rows. |
| `virtual-memories` | — | A regex of memories kept in [HBM](glossary.md#hbm) behind the shell's [vmem](glossary.md#vmem) controllers. |
| `vmem-rings` | 0 | A virtual memory's per-instance read buffer as a fixed ring (`VmemRings.cpp`). |
| `vport-engines` | false | Page engines as the shell's static ports ([vport](glossary.md#vport), `foldsim_vport`). |
| `fold-store-ram` | 32768 | Folded pipelines' result stores of at least N bits in block or ultra RAM. |

**Timing** (see [timing_closure.md](timing_closure.md) and
[beacon_integration.md](beacon_integration.md))

| Option | Default | Meaning |
|---|---|---|
| `stage-levels` | 0 | Classes deeper than N estimated levels evaluate over several host cycles, cut by stage registers. |
| `stage-levels-mapped` | — | Size the stages from the depth Beacon maps for this target (`beacon-map` and `beacon-estimate-timing` on one instance). |
| `multicycle` | — | Classes staged without stage registers: capture registers, M host cycles, end registers. |
| `pass-split` | — | `<glob>:<P>[:<S>]`: isomorphic cones run on shared lanes over P passes (`PassSplit.cpp`). |
| `region-bits` | 512 | The most state or link bits one copy of the slot controls drives. |
| `affine-slots` | false | With `modulo`: each copy's passes placed as one affine run (`AffineSlots.cpp`). |
| `slot-segments` | 0 | Slot tables of at most N affine segments become decoders (`SlotSequencer.cpp`). |

**SLRs** (see [multi_slr.md](multi_slr.md))

| Option | Default | Meaning |
|---|---|---|
| `slr-groups` | 0 | Place the copies in at most N SLR groups, each `foldsim_slr<g>`; links between groups registered on both sides. |
| `slr-capacity`, `slr-capacities`, `slr-sites` | — | LUT sites per group and per class. |
| `slr-sll-budget` | 0 | The most bits over any one SLR boundary. |
| `slr-assign` | — | Pin classes to groups, `<class>:<group>`. |
| `slr-serialize` | — | Carry links between groups over k host cycles on a k-th of the wires. |
| `physical-domains` | false | Emit a tree of modules mirroring the class tree (`fs_dom_<class>`). |

**Environment**

| Option | Default | Meaning |
|---|---|---|
| `env-sinks` | — | Netlist outputs no environment token depends on. |
| `spec-groups`, `spec-depth` | — | Inputs offered for both values of a select. |
| `staged-env` | true | The endpoints take a token a host cycle after it is offered. |
| `fold-ports` | — | Netlist port bundles (for example `m_axi_mem_<n>_<field>`) folded into request and response record streams. |

**Constant-shell fold.** A group of options prefixed `csf-` plus
`state-scratch-*`, `link-rings`, `vmem-fixed`, `vmem-sir-engine`,
`vmem-link-engine` and `fold-store-hbm` builds a fold whose on-chip structure
is sized by the device and the class list, not by the instance count
(`vmem-fixed`: "the same netlist structure serves every N"). `csf-mailboxes`
and `csf-ready-copies` are for `schedule-only` runs; `csf-mailbox-builder`
and `csf-ready-cones` build the simulator too.

**Helpers of foldsim-fold-static.** These files are not passes. Each
implements one option of `foldsim-fold-static` and is called from
`lib/Transforms/StaticFold.cpp`:

| File | Option | What it does | Tests |
|---|---|---|---|
| `lib/Transforms/AffineSlots.cpp` | `affine-slots` | Places each group of evaluations as one affine run, the k-th instance at `o + k*P`, so slot tables are a segment per pass (`foldsim::placeAffine()`). | `test/Simulation/static-affine-stride.test` |
| `lib/Transforms/SlotSequencer.cpp` | `slot-segments` | Builds a slot table as arithmetic on the index: range compare, residue compare and shift-add per affine segment. | `test/Simulation/static-slot-segments.test`, `test/Simulation/static-slot-separable.test` |
| `lib/Transforms/PosCounters.cpp` | `slot-segments` | Quotient and remainder registers of the frame position for periods that are not powers of two (`foldsim::currentPosCounters()`). | `test/Simulation/static-slot-segments.test` |
| `lib/Transforms/PassSplit.cpp` | `pass-split` | Folds the lanes of a multicycle copy's logic over P passes. Called by `planPassSplits()`. | `test/Simulation/static-pass-split.test` |
| `lib/Transforms/Pipelines.cpp` | (always, classes of 2+ instances) | Finds fixed-latency pipelines and black-box contracts; also used by `foldsim-fame5` and `foldsim-find-pipelines`. | `test/Transforms/find-pipelines.mlir`, `test/Simulation/fold-pipelines.mlir` |
| `lib/Transforms/VmemRings.cpp` | `vmem-rings` | A virtual memory's per-instance read buffer as a fixed ring of R entries, R set by the schedule's window. | `test/Simulation/static-vmem-ring.test`, `test/Simulation/static-vmem-ring-flight.test` |
| `lib/Transforms/CsfMailboxes.cpp` | `csf-mailbox-builder` | Plans reader-indexed link mailboxes: one row per reader instance, one lane per link (`foldsim::planMailboxes()`). | `test/Simulation/static-csf-mailboxes.test` |
| `lib/Transforms/CsfReadySplit.cpp` | `csf-ready-cones` | Splits a model's late outputs into a stateless ready-cone model `<model>_rc` (`foldsim::splitReadyCones()`). | `test/Simulation/static-csf-ready-cones.test` |

**Tests.** `test/Transforms/fold-static-*.mlir` check the schedule and the
built IR (for example `fold-static-links.mlir`, `fold-static-ready-levels.mlir`,
`fold-static-cycle.mlir`, `fold-static-storage.mlir`,
`fold-static-split-latency.mlir`). `test/Simulation/static-*.test` build the
simulator with the driver, run it with Verilator against the target RTL, and
check it matches, with and without stalls (for example
`static-tree-classes.test`, `static-bubbles.test`, `static-slr.test`,
`static-state-in-ram.mlir`, `static-vmem.test`, `static-physical-domains.test`,
`static-stages-mapped.mlir`). `test/Driver/schedule-only.test` covers
`--schedule-only`.

---

## Stage 5: after the build

### foldsim-merge-memories

- **File:** `lib/Transforms/MergeMemories.cpp`. Scope: each `hw.module`.
- **What:** memories with one unmasked write port and one read port whose
  addresses, enables and clocks are the same values (up to copies) are laid
  side by side in one memory of at most `max-bits` bits. Fewer, fuller RAM
  columns. The description names its use: the constant-shell fold's link
  mailboxes.
- **Options:** `max-bits` (default 512).
- **Driver:** `--csf-merge-links BITS` (0: off).
- **Tests:** `test/Transforms/merge-memories.mlir`,
  `test/Simulation/static-link-uniform-rows.test`,
  `test/Simulation/static-csf-single-bank.test`,
  `test/Driver/link-kind-cost.test`.

### foldsim-split-masked-memories

- **File:** `lib/Transforms/PrepareNetlist.cpp`. Scope: each `hw.module`.
- **What:** a memory masked in 8-bit bytes and wider than 64 bits is split
  into 64-bit memories with 8 mask bits. Each byte is then one block-RAM byte
  lane and the parity bits stay unused.
- **Why** (from `def SplitMaskedMemories`): a block RAM's byte lanes are 9 bits
  wide. A wider byte-masked memory packs a ninth byte into the parity bits;
  on the V80, such columns lost the bits of one RAM half on byte-masked
  writes, which no simulation of the netlist shows.
- **Driver:** always (`SPLIT` in `tools/foldsim/foldsim.py`).
- **Tests:** `test/Transforms/split-masked-memories.mlir`.

### foldsim-replicate-controls

- **File:** `lib/Transforms/ReplicateControls.cpp`. Scope: each `hw.module`.
- **In:** the static fold marks each register it makes as a copy of a slot's
  controls with `foldsim.control` (a region's instance index, a state pass, a
  link group's bank). One such register can drive the address or write enable
  of hundreds to thousands of LUT pins.
- **Out:** each marked register with more than `loads` loads becomes several
  replicas with the same next value, clock, reset and preset, each driving at
  most `loads` loads, in module order. Replicas get `DONT_TOUCH`. The marks are
  removed in any case.
- **Load counting:** a pin per bit; a LUT memory's address, enable or mask
  counts its width times its depth in 32-entry LUTs (the `MemoryLoads.h`
  header of the Beacon submodule).
- **Options:**

  | Option | Default | Meaning |
  |---|---|---|
  | `loads` | 96 | The most loads per marked register or replica; 0: no replication. |
  | `fanout` | 0 | Also replicate every other register with more loads than this. |
  | `fanout-logic` | false | With `fanout`: copy one-LUT logic between the register and its loads too. |

- **Driver:** always with `--static`; `--control-fanout` sets `loads`,
  `--fanout` and `--fanout-logic` the others.
- **Tests:** `test/Transforms/replicate-controls.mlir`,
  `test/Transforms/replicate-controls-mask.mlir`,
  `test/Transforms/replicate-controls-order.mlir`,
  `test/Transforms/replicate-controls-lut-depth.mlir`,
  `test/Transforms/replicate-fanout.mlir`,
  `test/Simulation/static-fanout.test`, `test/Driver/control-fanout.test`.

### foldsim-table-roms

- **File:** `lib/Transforms/TableRoms.cpp`. Scope: each `hw.module`.
- **What:** constant tables of one depth that a module reads at one register
  index (or its replicas) become one table, read at the index's next value
  and registered: a block-RAM ROM (`rom_style` block) instead of a LUT select
  per table.
- **Options:**

  | Option | Default | Meaning |
  |---|---|---|
  | `prefix` | `foldsim_sim` | Only modules whose name starts with this. |
  | `min-depth` | 512 | The fewest entries of a merged table. |
  | `min-bits` | 18432 | The fewest bits of a ROM (a RAMB18). |
  | `max-bits` | 1000000 | The most bits of one ROM (Vivado's variable limit, Synth 8-4556). |
  | `selects` | true | Also reads at a select of the index and a constant. |
  | `verbose` | true | Report each module's ROMs. |

- **Driver:** `--table-roms BITS` (0: off), `--table-roms-min-depth N`.
- **Tests:** `test/Simulation/table-roms.test`.

### foldsim-slr-split

- **File:** `lib/Transforms/SlrSplit.cpp`. Scope: the whole module.
- **In:** a class copy (`<copy>_static` module) too large for one SLR, and a
  map file with one part number per op of its body (or -1 to copy the op into
  every part that reads it). `tools/foldsim/foldsim_slr_split.py --apply-map`
  writes the map from a min-cut of the netlist.
- **Out:** `parts` modules `<module>_p<k>`, instantiated as
  `<prefix><module>_p<k>` (default prefix `fs_split_`), so a floorplan can put
  each part in its own SLR.
- **Invariants:** every value that crosses parts leaves its part from a
  register (a flop, a registered memory read, or an instance output). A
  memory's ports must be in its part. A combinational memory read across parts
  is an error. With the default `crossing=source`, no register is added and no
  cycle changes.
- **Options:**

  | Option | Default | Meaning |
  |---|---|---|
  | `module` | — | The module to split. |
  | `map` | — | The map file. |
  | `parts` | 2 | The number of parts. |
  | `prefix` | `fs_split_` | The parts' instance name prefix. |
  | `copy-logic` | true | Copy logic of another part that a part reads into it. |
  | `crossing` | `source` | `source`: crossings leave from existing registers. `txrx`: a send and a receive register on every crossing, the module retimed around them. |
  | `latency`, `lags`, `align-style`, `slack` | 2, —, `register`, 8 | With `txrx`: output lag, per-output lags file, alignment chain style, memory write slack. |

- **Statistics:** `cut-values`, `cut-bits`, `copied-logic`.
- **Driver:** `--slr-split GLOB:PARTS[:SLR,...]`, with `--slr-split-options`
  for `foldsim_slr_split.py` and `--slr-split-pass` for the pass
  (`slr_split()` in `tools/foldsim/foldsim.py`). A copy split with
  `crossing=txrx` needs the matching `split-latency` in the fold.
- **Tests:** `test/Transforms/slr-split.mlir`,
  `test/Transforms/slr-split-logic.mlir`,
  `test/Transforms/slr-split-memread.mlir`,
  `test/Transforms/slr-split-stages.mlir`,
  `test/Transforms/slr-split-txrx.mlir`,
  `test/Transforms/slr-split-txrx-loop.mlir`,
  `test/Transforms/fold-static-split-latency.mlir`,
  `test/Driver/slr-split-check.test`.

---

## Passes outside the pipeline

### foldsim-merge-bit-slices

- **File:** `lib/Transforms/MergeBitSlices.cpp`. Scope: each `hw.module`.
- **In:** a word computed one bit (or slice) at a time and concatenated
  again: a `comb.concat` whose consecutive operands are muxes with one
  condition, or ands, ors or xors of one width and as many operands.
- **Out:** each such run one operation on the concatenations of its operand
  lists (`mux(c, concat(a_i), concat(b_i))`; an operand the whole run shares
  a `comb.replicate`), the new concatenations rewritten in turn. Only
  operations whose only use is the concatenation, and only where the
  operands of all the concatenations decrease (consecutive extracts of one
  value counting as one), within `max-depth` (16) levels. Exact: bitwise
  operations and the mux distribute over concatenation.
- **Why:** arcilator lowers a concatenation to a shift and an or per operand
  at its full width; llc's instruction selection is superlinear on it (an
  XLEN-64, 32-lane ALU's 2,057-operand concatenation of per-bit muxes into a
  pipe register: llc 221 s, the class 425 s and more).
- **Driver:** `foldsim_cpu.py` runs it on each unit's `pre.mlir`, before
  `foldsim-split-false-loops` (which splits a cycle a merge closes).
- **Tests:** `test/Transforms/merge-bit-slices.mlir`.

### foldsim-split-false-loops

- **File:** `lib/Transforms/SplitFalseLoops.cpp`. Scope: each `hw.module`.
- **In:** a cycle of combinational values that no bit lies on: a vector
  whose part i+1 is computed from its part i (an unrolled iteration over a
  packed array, as the stages of cvfpu's `div_sqrt_top_mvp`).
- **Out:** on each such cycle, an extract of a concatenation, an extract, a
  mux, an and, or or xor, a replicate (within one copy), or of the low bits
  of an add, sub or mul, replaced by the bits it reads of their operands,
  round after round, until no cycle is left. A loop bit by bit is left as it
  is; values on no cycle are not touched.
- **Why:** arcilator orders whole values and refuses such a cycle
  ("combinational loop detected", `ConvertToArcs`).
- **Driver:** `foldsim_cpu.py` runs it on each unit's `pre.mlir` (after
  `hw-aggregate-to-comb` and `foldsim-merge-bit-slices`, before arcilator
  and the batched backend).
- **Tests:** `test/Transforms/split-false-loops.mlir`.

### foldsim-fame5

- **File:** `lib/Transforms/FAME5.cpp`; the function
  `foldsim::threadModel()` declared in `lib/Transforms/FAME5.h` is what
  `foldsim-compose` calls. Scope: the whole module.
- **In:** a flat `hw.module`, the model of one class, with one clock input
  and no asynchronous resets.
- **Out:** a module simulating `threads` instances, one host cycle per thread
  in turn (default name `<model>_threaded_<model>`):
  - every register a memory of one entry per thread;
  - every target port a decoupled channel, `P_sink_{ready,valid,bits}` or
    `P_source_{ready,valid,bits}`;
  - the target clock `hostClock` through a platform `ClockGate`
    (`hw.module.extern @ClockGate(in %I, in %CE, out O)`), or with
    `clock-enable` the host clock with every state element enabled;
  - on `hostReset`, each thread's preset values loaded, one thread per host
    cycle from thread 0.
- **Invariants** (errors in `lib/Transforms/FAME5.cpp`): no inout ports; one
  clock input; registers on the model's clock and without asynchronous reset;
  memories with read latency 0 or 1, write latency 1 and no initial content;
  memories need a power-of-two thread count.
- **Options:**

  | Option | Default | Meaning |
  |---|---|---|
  | `module`, `threads`, `threaded-name` | — | The model, its instance count, the output name. |
  | `port-slices`, `channel-fields` | — | Split a port into channels, or carry ports as fields of one channel. |
  | `clock-channel` | — | One-instance model: the channel its target clock comes on. |
  | `clock-enable` | false | Write state on the host clock when the thread finishes. |
  | `thread-index` | false | Output the current thread on `threadIdx`. |
  | `region-loads` | 0 | Split state into regions of at most this many loads, each with its own registered thread index. |
  | `registered-state` | false | Read thread state a host cycle ahead into registers. |
  | `commit-select` | false | One thread: commit state by a registered select. |
  | `state-stages` | 1 | Host cycles from a thread's edge to its state write (1 or 2). |
  | `staged-ram-writes` | false | Registered-read memories written a host cycle late too. |
  | `pipeline-multipliers` | false | A multiplier's state pipelined at its inputs. |
  | `compact-staging` | false | Staging registers located at the state they stage. |
  | `fold-pipelines` | false | Fixed-latency pipelines simulated by one unthreaded copy and a per-thread result store. |
  | `idle-slots` | false | Idle host cycles instead of forwarding, when too few threads. |
  | `pipeline-depth` | 0 | Split deep state cones over two host cycles. |
  | `unreverse-addresses` | false | Address `[0:N-1]` arrays by index rather than reversed. |
  | `read-port-depth` | 0 | Compute deep registered-read addresses partly a host cycle ahead. |
  | `eager-depth` | 0 | Fire an output eagerly only if its next value (next-state logic and the output's own) is at most this many estimated levels deep. |
  | `memory-loads` | 0 | Split memories and thread state of more than this many loads by bits. |

- **Tests:** `test/Transforms/fame5.mlir` and the other
  `test/Transforms/fame5-*.mlir` (regions, registered state, read-ahead,
  memories, presets, black boxes); `test/Simulation/eager-output.mlir`.

### foldsim-find-pipelines

- **File:** `lib/Transforms/FindPipelines.cpp`, with the analysis in
  `lib/Transforms/Pipelines.cpp`. Scope: the whole module.
- **What:** reports, for each model, the fixed-latency pipelines that
  `fold-pipelines` would simulate without threading: their layers, bits,
  stored result and the estimated cost both ways. Leaves the design as it is.
- **Options:** `models` (`<module>=<threads>`), `staging-registers`
  (default 3).
- **Tests:** `test/Transforms/find-pipelines.mlir`.

## Adding a pass

1. Define it in `include/foldsim/Passes.td`, with a description that states
   why it is exact.
2. Implement it in `lib/Transforms/` and add the file to
   `lib/Transforms/CMakeLists.txt`.
3. Add it to the pipeline in `main()` of `tools/foldsim/foldsim.py`, behind a
   driver option, if users should reach it.
4. Add a FileCheck test under `test/Transforms` and, for anything that
   changes the simulator, a Verilator test under `test/Simulation` that
   checks it against the target RTL. See [CONTRIBUTING.md](../CONTRIBUTING.md).
