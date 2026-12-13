# Architecture

This document explains how Foldsim turns a SystemVerilog design into a
simulator that runs on an FPGA, and the model of computation behind it. It is
for engineers who know RTL, FPGAs and Verilator but have not read this code.

Each section names the files that implement what it describes. The passes are
covered one by one in [passes.md](passes.md). Where the simulated state lives
is in [state_and_memory.md](state_and_memory.md), the FPGA shell around the
simulator in [shell.md](shell.md), and folding across SLRs in
[multi_slr.md](multi_slr.md).

## 1. What Foldsim builds

The *target* is the design you want to simulate, for example a GPU. The *host*
is the FPGA the simulator runs on. One [target cycle](glossary.md#target-cycle)
of the design takes several [host cycles](glossary.md#host-cycle) of the FPGA.
In exchange, the simulator needs far less logic than the design itself, so a
design that does not fit on the FPGA as RTL fits as a simulator.

The saving comes from replication. A GPU has many identical cores; a core has
identical execution units. Foldsim simulates each set of identical instances
with one physical piece of logic that evaluates the instances one after
another. This is the [FAME-5](glossary.md#fame-5) model: one copy of the logic,
many threads of state. Foldsim calls it *folding*.

The result is *cycle-exact*: on every target cycle, the simulator's outputs
equal the outputs of the unfolded RTL. [verification_guide.md](verification_guide.md)
explains how that is checked.

The driver `tools/foldsim/foldsim.py` (installed as `foldsim`) runs the whole
compile. Its output is three files (`main()` in `tools/foldsim/foldsim.py`):

| File | Content |
|---|---|
| `foldsim_sim.sv` | The simulator, module `foldsim_sim`: a channel per target port and a `profile_finish` bit per class. |
| `foldsim_sim.json` | The simulator's ports and each class's thread count. |
| `foldsim_sim.vh` | Defines for the kernel shell: `FOLDSIM_NUM_CLASSES`, `FOLDSIM_ADVANCE` when the simulator takes idle slots, and the memory ports' and virtual memories' parameters. |

## 2. Terms

These terms are used in every other document. The [glossary](glossary.md)
repeats them.

| Term | Meaning |
|---|---|
| [Class](glossary.md#class) | A module whose instances are folded together. You name the classes on the command line or in the [manifest](glossary.md#manifest). |
| Instance | One instance of a class's module in the target design. |
| [Model](glossary.md#model) | The flat logic of one class, cut out of its parent (`foldsim-extract-models`). The parent's own logic is a model too, `<module>_model`. |
| [Thread](glossary.md#thread) | One instance's state inside a folded model. A class of N instances has N threads. |
| [Copy](glossary.md#copy) | One physical copy of a model's logic. By default a class has one copy that runs all its threads. More copies make the simulator faster and larger. |
| [Frame](glossary.md#frame) | In the static simulator, the host cycles that simulate one target cycle. |
| [Slot](glossary.md#slot) | One host cycle of a frame, as seen by one copy: the copy evaluates one instance in it. |
| [II](glossary.md#ii) | Initiation interval: the frame length in host cycles, fixed by the compiler. |
| [H](glossary.md#h) | Host cycles per target cycle, as measured. H is at least II. |

## 3. The compile flow

`main()` in `tools/foldsim/foldsim.py` runs CIRCT's tools and `foldsim-opt`
(`tools/foldsim-opt/foldsim-opt.cpp`) in this order:

```mermaid
flowchart TD
  A["SystemVerilog sources<br/>(--srcs / manifest [rtl])"] -->|circt-verilog --ir-hw| B["design.mlir<br/>HW, Comb, Seq dialects"]
  B -->|foldsim-black-boxes,<br/>--class-at / --class-auto| C["design with classes marked"]
  C -->|circt-opt --hw-flatten-modules<br/>classes kept as instances| D["flat.mlir"]
  D -->|foldsim-clock-gates,<br/>foldsim-sync-async-resets,<br/>foldsim-localize-read-addresses,<br/>seq-retime-firmem-reads,<br/>foldsim-lane-scan, foldsim-outline-scopes| E["flat design, final classes"]
  E -->|foldsim-extract-models,<br/>foldsim-fuse-models<br/>innermost class first| F["netlist of models"]
  F -->|per-model rewrites and OPTIMIZE| G["optimized models"]
  G -->|"--static: foldsim-fold-static<br/>else: foldsim-compose"| H["foldsim_sim.mlir"]
  H -->|"foldsim-split-masked-memories,<br/>foldsim-replicate-controls, ..."| I["foldsim_sim.mlir (final)"]
  I -->|firtool| J["foldsim_sim.sv"]
```

The steps are:

1. **Import.** `circt-verilog --ir-hw` elaborates the sources into the HW,
   Comb and Seq dialects of CIRCT, with `--detect-memories` so register arrays
   become memories.
2. **Mark the classes.** Classes come from the command line, from a manifest
   (`tools/foldsim/foldsim_manifest.py`), from `--class-at TAG@GLOB` (instances
   picked by path, `class_at()` in `tools/foldsim/foldsim.py`) or from
   `--class-auto` (generate-loop groups found automatically, `class_auto()`).
3. **Flatten.** Every module is inlined into the top except the classes, which
   stay as instances (`publish()` and the `circt-opt --hw-flatten-modules` call
   in `main()`).
4. **Cut models.** For each module that instantiates classes, innermost first,
   `foldsim-extract-models` with `netlist` cuts the class instances out and
   leaves a *netlist*: a module that only instantiates the parent's own model
   and the class models, wired as the RTL wired them.
5. **Optimize each model.** Exact rewrites that reduce area or logic depth
   before the logic is replicated per thread (the `OPTIMIZE` list in
   `tools/foldsim/foldsim.py`).
6. **Build the simulator.** Either `foldsim-compose` (section 5) or
   `foldsim-fold-static` (section 6).
7. **Emit Verilog.** `firtool` writes `foldsim_sim.sv`.

[passes.md](passes.md) describes each step's pass in order, with its options
and tests. [driver_reference.md](driver_reference.md) covers the command line.

## 4. Classes and models

A class is a module. `foldsim-extract-models` (`lib/Transforms/ExtractModels.cpp`)
removes its instances from the flat parent and gives the parent a port for
everything it exchanges with them, named `<instance>_<port>`. With `netlist`,
the parent's own logic becomes the model `<module>_model`, and the parent
becomes a netlist that instantiates `<module>_model` and the class models.
The pass description is in `include/foldsim/Passes.td` (`def ExtractModels`).

Three refinements matter for real designs:

- **Constants stay out of channels.** An instance output bit that is always the
  same constant is used as a constant by the parent, not passed as a channel.
- **Glue moves into the class.** With `absorb-logic=N` (the driver passes
  `ABSORB_LOGIC = 64`), small logic in the parent that drives a model input is
  computed inside the model instead. With `absorb-exclusive` and
  `absorb-registers`, a per-port select and its pipeline register move into
  the class too (driver options `--absorb-exclusive`, `--absorb-registers`).
- **Fused classes.** A class written `A+B` is two modules of the same parent.
  `foldsim-fuse-models` (`lib/Transforms/FuseModels.cpp`) pairs each `A` with
  the `B` it talks to and makes one model `A_B`. A combinational path from `A`
  through `B` and back is then inside one model, so a thread follows it in one
  host cycle.

A model must be flat, have one clock, and have no asynchronous resets.
`threadModel()` in `lib/Transforms/FAME5.cpp` rejects a model with an
asynchronous reset ("asynchronous reset in a threaded model"), a register on
another clock, or an initialized memory. The driver runs
`foldsim-clock-gates` first, which turns clock gates into enables on their
source clock, then `foldsim-sync-async-resets`, which turns asynchronous
resets into synchronous ones with the same value in every cycle
(`lib/Transforms/PrepareNetlist.cpp`). [porting_a_design.md](porting_a_design.md)
lists the rules a design must follow.

## 5. FAME-5 threading and the token fabric

Without `--static`, the driver builds the simulator with `foldsim-compose`
(`lib/Transforms/Compose.cpp`). This is the classic FAME-5 form: each class is
a threaded model, and the models talk over a
[token fabric](glossary.md#token-fabric) of latency-insensitive channels.

### 5.1 Threading one model

`foldsim::threadModel()` in `lib/Transforms/FAME5.cpp` (also run alone as the
pass `foldsim-fame5`) turns a model of one instance into a model of N threads:

- Every register becomes a memory with one entry per thread, read at the
  current thread and written on the target clock.
- Every target port becomes a decoupled channel. An input `P` becomes
  `P_sink_{ready,valid,bits}`; an output becomes `P_source_{ready,valid,bits}`.
- A thread finishes its target cycle once every input is valid and every
  output has fired. An output that does not depend combinationally on an
  input fires early, with the next cycle's value.
- The target clock is the host clock through a `ClockGate` the platform
  provides, enabled when the current thread finishes. With `clock-enable`
  (which `foldsim-compose` uses), the host clock itself drives the state, with
  every register and memory port enabled at the finish.
- On `hostReset`, each thread's registers take their preset values, one
  thread per host cycle.

The options of `foldsim-fame5` (`region-loads`, `registered-state`,
`state-stages`, `fold-pipelines` and others) trade host cycles for timing.
They are listed in [passes.md](passes.md#foldsim-fame5).

### 5.2 The token fabric

`foldsim-compose` threads every class (one module per class, `<class>_threaded`)
and builds every channel between them in the module `foldsim_sim`. The
fabric's rules, from `def Compose` in `include/foldsim/Passes.td`:

- Each model output and each netlist input is a *producer* of
  [tokens](glossary.md#token). Every producer thread has two slots, written in
  turn (`channel-depth`, default 2).
- Each input that reads a producer counts the tokens it has read. The producer
  is ready while every reader has read all but at most one token. This is a
  two-entry latency-insensitive channel with fan-out: a model's output reaches
  its readers on the next host cycle.
- An input is valid when all of its producers have a token for it.
- Each threaded model picks its next thread either as the next whose inputs are
  all there (`ready-schedule`, driver `--schedule ready`) or simply the next in
  turn (`--schedule in-turn`).
- `relay` adds a registered stage on chosen channels, so every signal between
  two models is a register (for timing across a long distance).

```mermaid
flowchart LR
  ENV["shell<br/>(environment)"] -- "x_valid / x_ready / x_bits" --> P0
  subgraph SIM["foldsim_sim"]
    P0["top model<br/>(1 thread)"] -- "token channel<br/>2 slots per thread" --> C1["class A copy<br/>(N threads)"]
    C1 -- "token channel" --> C2["class B copy<br/>(M threads)"]
    C2 -- "token channel" --> P0
  end
  P0 -- "y_valid / y_ready / y_bits" --> ENV
```

Because every channel is latency-insensitive, the simulator stays exact for
any host-side stall: a thread simply waits. H then depends on the run: a copy
that runs N threads needs at least N host cycles per target cycle, and stalls
add more.

## 6. The static schedule

With `--static`, the driver runs `foldsim-fold-static`
(`lib/Transforms/StaticFold.cpp`) instead. The file's header says it in one
line: "a target cycle is a frame of II host cycles, and in each slot of a
frame each class's copy evaluates one of its instances in one pass. Nothing is
decided at run time but whether the next frame starts."

This is the form the FPGA images use. The example design sets it in its
manifest (`static = true` in `examples/picorv32-array/pico_array.toml` and
`examples/picorv32-array/pico_v80.toml`).

### 6.1 Copies, passes and links

From `def FoldStatic` in `include/foldsim/Passes.td`:

- **A copy** is the class's logic once. The class's registers become memories
  with one entry per instance. At an instance's slot, its entries are read into
  *read registers*; the logic computes from them, and the result is written
  back at the memory's write port. A class of one instance keeps plain
  registers, enabled at its slot.
- **Passes.** Each instance is evaluated in one or more passes per frame. The
  *state pass* writes the instance's next state. A *ready pass* writes no state
  and only computes the outputs that depend on this frame's inputs (below).
- **Links.** A *link* holds a producer's output for its readers. It is a memory
  indexed by producer instance, with banks for this frame and the next.
- **Environment.** The netlist's own inputs and outputs stay token channels
  (`<port>_valid`, `_ready`, `_bits`). A frame starts when every input has its
  token and every output has room. The shell drives these channels
  ([shell.md](shell.md)).

### 6.2 Early and late outputs

The compiler sorts each class output by what it depends on:

- An **early** output depends only on the model's state. It is written into
  its link at the producer's state pass, with its next value, into the bank of
  the next frame. Any reader can take it anywhere in the next frame.
- A **late** output depends on an input in the same target cycle, or on a
  memory's read data. It must be written in its own frame, at a pass placed
  before its readers. That pass is a ready pass, or the state pass itself.

Late outputs order the evaluations within a frame. If late outputs form a
combinational loop through several classes, no order exists and the pass
fails with "even with a ready pass per late output the frame has a cycle"
(`lib/Transforms/StaticFold.cpp`). The `ready-levels` option (driver
`--ready-levels`) can split a model's late outputs into several ready passes
by logic level before that happens.

### 6.3 The registered-output contract

The rule that follows, stated in `def FoldStatic`: **each model must register
its outputs.** An output that depends on the model's inputs in the same cycle
is a "ready", and it costs schedule length. In practice:

- A class whose outputs all come from registers is cheapest: its outputs are
  early and impose no order inside the frame.
- Each late output adds a ready pass or forces the state pass to wait for the
  inputs it depends on. Chains of late outputs across classes lengthen the
  frame.
- `zero-latency-links` (driver `--zero-latency-links`) lets a reader take a
  shallow late link in its producer's own host cycle, around its read register.
  `zero-latency-chains` extends this to chains of links across classes.
  `registered-links` (driver `--registered-links`) turns it off for classes
  whose late outputs end a deep path.

So choose class boundaries where the RTL already has registers. The compiler
matches the RTL as written; it does not move a target register to make an
output early.

### 6.4 One frame

The table shows one possible frame, as an illustration only. Two classes,
`A` with 4 instances and `B` with 2, each with one copy. `B` reads only early
outputs of `A`, written in the frame before, so `B`'s passes may go anywhere
in the frame. The compiler fixes every entry at compile time; the real
schedule is printed to `schedule.txt` (option `report`).

| Host cycle in frame | Copy of A | Copy of B |
|---|---|---|
| 0 | state pass, instance 0 | state pass, instance 0 |
| 1 | state pass, instance 1 | idle |
| 2 | state pass, instance 2 | state pass, instance 1 |
| 3 | state pass, instance 3 | idle |

With 4 slots, II is 4. The next frame starts at host cycle 4 if every
environment input has its token.

### 6.5 Shortening the frame

Several options of `foldsim-fold-static` shorten or reshape the frame. Each is
a driver option of the same name ([driver_reference.md](driver_reference.md)):

| Option | Effect |
|---|---|
| `copies=<model>:<count>` | Several copies of a class, each simulating a contiguous range of its instances (`interleave-copies`: every k-th instance). |
| `modulo` | Overlaps consecutive frames: a slot past the frame runs in the next frame's, so the frame is bounded by each copy's evaluations and the cross-frame dependences. |
| `affine-slots`, `slot-segments` | Place each copy's passes as affine runs, so the slot tables become small decoders whose size does not grow with the instance count. |
| `stage-levels`, `stage-levels-mapped` | A class whose logic is deeper than N levels evaluates over several host cycles, cut by stage registers. `stage-levels-mapped` sizes the stages from [Beacon](glossary.md#beacon)'s mapped depth ([beacon_integration.md](beacon_integration.md)). |
| `bubbles` | An input `advance`: a host cycle where it is low inserts an idle slot. Used when data is off chip. |

`--copies auto` picks the copies with the fold-degree search in
`tools/foldsim/foldsim_degree.py`, priced by the cost model
([cost_model.md](cost_model.md)).

## 7. II and H

**II** is what the compiler promises. `foldsim-fold-static` prints it as
`foldsim-fold-static: II = <n>` (`lib/Transforms/StaticFold.cpp`) and writes it
to the head of `schedule.txt`. The README's quick start shows `II = 6` for four
PicoRV32 tiles folded into one copy.

**H** is what a run measures: total host cycles divided by target cycles. With
no stalls and no bubbles, H equals II. In the README's demo, H is 6.00 without
stalls and rises to 8.61 with random stalls and bubbles on the host-side
channels (`examples/picorv32-array/gate.sh`, expected output in `README.md`).

`tools/foldsim/foldsim_h_check.py` compares a gate's measured H with
`max(II, projection)`. The projection comes from `--state auto`
("H at most N" in the compile log). A gate H more than 1 % over is reported as
`OVER`. With virtual memories in [HBM](glossary.md#hbm), stalls depend on the
workload, so the bound is only reported.

The simulator's speed follows from H and the host clock:

    ns per target cycle = H × (1000 / host clock in MHz)

For example, H 128 at 200 MHz is 640 ns per target cycle. [results.md](results.md)
lists measured values.

## 8. Hierarchical folding

Real designs nest replication: a GPU has SMs, an SM has cores, a core has
execution units. Foldsim folds every level, not only the leaves. A class may
contain other classes.

```mermaid
flowchart TD
  TOP["top netlist<br/>Top_model (1 thread)"] --> SM["class: SM<br/>N instances"]
  SM --> SMM["SM netlist<br/>SM_model"]
  SMM --> CORE["class: core<br/>4 per SM"]
  CORE --> COREM["core netlist<br/>core_model"]
  COREM --> EU["class: execution unit<br/>K per core"]
```

The class names in the figure are an example, not names from the code.

How it works, step by step:

1. **Innermost first.** `main()` in `tools/foldsim/foldsim.py` orders the
   modules that instantiate classes so that a child comes before its parent
   (the `visit()` helper). For each, it adds one `foldsim-extract-models` with
   `netlist`. A netlist can be cut out of its own parent in turn, because the
   parent's other instances stay valid (`def ExtractModels`).
2. **Netlists inline.** `foldsim-compose` and `foldsim-fold-static` inline the
   netlists a netlist instantiates. Every model of every level becomes a class
   of the one simulator, with the instance count of the whole design (4 cores
   per SM times N SMs is 4N core threads).
3. **Nested numbering.** With `nest` (driver `--nest`), each class's instances
   are numbered by their parents'. In `foldsim-compose`, the thread current on
   a host cycle is a child of its parent's current thread, a fixed offset
   earlier. In `foldsim-fold-static`, the slot tables are driven by a
   sequencer tree along the class tree, each class's sequencer a register from
   its parent's (`def FoldStatic`, option `nest`).
4. **Physical hierarchy.** `physical-domains` (driver `--physical-domains`)
   emits the static simulator as a tree of modules that mirrors the class tree:
   the domain `<sim>_dom_<class>` holds the class's copies, its controls, the
   links read into it and its children's domains. Each domain is a placement
   unit. `foldsim-compose` has the same idea as `domains`.

To mark nested classes from paths, use `--class-at nest:GLOB` (a class whose
own instances are searched too) or `--class-auto N:OPS:deep`. The test
`test/Simulation/static-tree-classes.test` folds an arbiter tree by level;
`test/Simulation/nest.mlir` checks nested folding in `foldsim-compose`.

With `nest`, the static fold's control follows the same tree: each class's
sequencer is a register loaded from its parent's, rather than one flat table
for every class.

## 9. Where state lives

Every register of a class becomes a per-instance store. Where that store lives
decides the simulator's area and speed:

- In flip-flops, distributed RAM ([LUTRAM](glossary.md#lutram)), block RAM or
  [URAM](glossary.md#uram) on chip (`storage`, driver `--storage`).
- In pages moved in and out of RAM (`page`).
- In [HBM](glossary.md#hbm), behind the shell's virtual-memory controllers
  ([vmem](glossary.md#vmem)), with `virtual-memories`. A slot whose read has
  not returned waits in a bubble.

`--state auto` picks a home for each class ([state-home](glossary.md#state-home)).
All of this is in [state_and_memory.md](state_and_memory.md).

## 10. Multiple SLRs

A large FPGA such as the [V80](glossary.md#v80) is several dies
([SLRs](glossary.md#slr)) joined by a limited number of super long lines
([SLLs](glossary.md#sll)). With `slr-groups` (driver `--slr-groups`), the
static fold places each class copy, whole, in one group, and registers every
link between groups on both sides. A copy too large for one SLR can be split
at its registers by `foldsim-slr-split`. See [multi_slr.md](multi_slr.md).

## 11. Source map

| Concept | Where |
|---|---|
| Driver, pass order | `tools/foldsim/foldsim.py` (`main()`, `OPTIMIZE`) |
| Pass definitions and options | `include/foldsim/Passes.td` |
| Cutting models | `lib/Transforms/ExtractModels.cpp`, `lib/Transforms/FuseModels.cpp` |
| FAME-5 threading | `lib/Transforms/FAME5.cpp`, `lib/Transforms/FAME5.h` |
| Token fabric | `lib/Transforms/Compose.cpp` |
| Static schedule | `lib/Transforms/StaticFold.cpp` and its helpers (`AffineSlots.cpp`, `SlotSequencer.cpp`, `PosCounters.cpp`, `PassSplit.cpp`, `Pipelines.cpp`, `VmemRings.cpp`, `CsfMailboxes.cpp`, `CsfReadySplit.cpp`) |
| Optimizer tool | `tools/foldsim-opt/foldsim-opt.cpp` |
| Measured H against II | `tools/foldsim/foldsim_h_check.py` |
| Example design | `examples/picorv32-array` |

## See also

- [passes.md](passes.md): every pass, in pipeline order.
- [getting_started.md](getting_started.md): build and run the example.
- [verification_guide.md](verification_guide.md): how exactness is shown.
- [glossary.md](glossary.md): the terms.
