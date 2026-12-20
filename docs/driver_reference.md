# The `foldsim` driver

`foldsim` turns a SystemVerilog design into a simulator. It is a Python
script, `tools/foldsim/foldsim.py`, installed as `bin/foldsim`. It runs
CIRCT's importer and tools and foldsim's own passes (through `foldsim-opt`),
and writes the simulator as SystemVerilog.

This page covers the command line, the classes, the copies, the source-list
format, the [manifest](glossary.md#manifest), the outputs and the exit codes.
The driver has about 330 options. This page groups the ones a new user needs.
For the full list, with each option's help text, run:

```sh
foldsim --help
```

(`test/Driver/help.test` runs it as `env COLUMNS=1000 foldsim --help`, so its
output does not depend on the terminal width.) The options are defined in
`build_parser` in `tools/foldsim/foldsim.py`; the pass options they map to
are in `include/foldsim/Passes.td`.

## Usage

The two forms, from the docstring of `tools/foldsim/foldsim.py`:

```
foldsim --srcs <srcs.f> --top <top> --out <dir> [--circt-bin <dir>]
        [--foldsim-bin <dir>] <class> [<class> ...]
foldsim --manifest <design.toml> --out <dir> [<option> ...]
```

A typical command line, from the repository's `README.md`:

```bash
foldsim --srcs design.f --top Top --out gen --circt-bin $CIRCT/bin \
  Unit A+B Socket
```

Each positional argument is a [class](glossary.md#class). `--srcs` or `--src`,
`--top` and `--out` are required, on the command line or in the manifest;
`main` stops with `<option> is required (on the command line or in the
manifest)` otherwise.

Where the tools come from (`main` in `tools/foldsim/foldsim.py`):

| Tool | Found as |
|---|---|
| `circt-verilog`, `circt-opt`, `firtool` | in `--circt-bin` if given, else on `PATH` (`firtool` also imports a FIRRTL circuit) |
| `foldsim-opt` | in `--foldsim-bin` if given, else beside the driver if a `foldsim-opt` is there, else on `PATH` |

The driver prints every command it runs on stderr, prefixed by `+`
(`run` in `tools/foldsim/foldsim.py`).

## Two kinds of simulator

The driver builds one of two simulators. The choice is `--static`.

| | Default (no `--static`) | `--static` |
|---|---|---|
| Pass | `foldsim-compose` (`lib/Transforms/Compose.cpp`) | `foldsim-fold-static` (`lib/Transforms/StaticFold.cpp`) |
| Schedule | each threaded model picks its next [thread](glossary.md#thread) at run time (`--schedule ready` or `in-turn`) | a [frame](glossary.md#frame) of host cycles per target cycle, fixed at compile time |
| Between models | the [token fabric](glossary.md#token-fabric): channels with valid and ready | links, read at fixed [slots](glossary.md#slot) of the frame |
| Options that apply | the token fabric's (`--channel-depth`, `--staged-tokens`, `--relay`, `--registered-state`, ...) | the static fold's (`--copies auto`, `--state`, `--storage`, `--slr-groups`, `--bubbles`, ...) |
| Used by | small designs and tests | the example in `examples/picorv32-array` and every FPGA image |

The help of `--static` says it directly: "the options of the token fabric do
not apply". Many options check this and stop if `--static` is missing, for
example `--copies auto needs --static`, `--state needs --static`,
`--storage needs --static` and `--page needs --static` (all in `main`).

[architecture.md](architecture.md) explains both models. The rest of this page
assumes `--static`, as every image does.

## Classes

A class is a module whose instances are folded: each class becomes one
threaded copy (or several, see [Copies](#copies)) that simulates all its
instances in turn. Everything outside the classes is flattened into the
parent's model, one thread.

You name classes in four ways. They can be combined.

| Form | Example | Effect | Code |
|---|---|---|---|
| A module name, positional | `Unit` | every instance of module `Unit` is a class instance | `main` |
| A fused pair, positional | `A+B` | two modules with the same parent, instances paired and simulated as one model | `foldsim-fuse-models`, `lib/Transforms/FuseModels.cpp` |
| An instance-path glob | `--class-at TAG@GLOB` | instances whose path (names joined by `.`) matches `GLOB` become a class named `TAG` (or `TAG_<k>`, one per parameter set) | `class_at` in `tools/foldsim/foldsim.py` |
| Discovered | `--discover` | the import merges the modules equal up to debug constants (`hw-dedup`), `foldsim-discovery-stats` reports each module's instances, size, state and boundary, and `foldsim_discover.py` picks the classes; they join those named (a name that is no module: every module of that definition), nested when one holds another ([fsim.md](fsim.md#21-class-discovery)) | `discover_classes` in `tools/foldsim/foldsim.py`, `tools/foldsim/foldsim_discover.py`, `lib/Transforms/DiscoveryStats.cpp` |
| Automatic | `--class-auto N[:OPS[:deep]]` | each group of at least `N` instances a generate loop makes of one module (at least `OPS` operations, default 40) becomes a class `autoK` | `class_auto` in `tools/foldsim/foldsim.py` |

`--discover` takes these options:

| Option | Effect |
|---|---|
| `--discover-exclude D` | never a class of definition (or module) `D` (repeatable) |
| `--discover-reuse-min OPS` | a shared class's least size in ops (default `foldsim_discover.py`'s) |
| `--discover-split` / `--no-discover-split` | also cut a unit too large for one compile into classes of one instance (default: only with `--models-only`, where they compile in parallel; a folded image gains nothing from a class of one instance) |
| `--discover-split-parts N`, `--discover-split-min OPS`, `--discover-split-policy cost\|even` | the split classes' bound (`1/N` of the design, at least `OPS`) and policy |

`<out>/discovery.json` says why each group of instances is or is not a
class. A manifest's class list remains an optional override.

`--lift-unit U[:drop=P,...][;port=P,...][;sets]` gives unit `U` plain-port
boundaries before the import (`foldsim-lift` into `<out>/lift`, pyslang;
`--lift-python PYTHON`, default `FOLDSIM_LIFT_PYTHON`, else `LIFT_PYTHON`,
else the driver's). Discovery needs no lift; `port=` (a functional instance ID
made an input, so the instances share a class) is the lift's alone.

Rules the driver enforces (messages from `main`):

- A fused class is exactly two modules: `a fused class is two modules, A+B`.
- Both modules of a fused class must have the same parent:
  `A+B: not instantiated by the same module`.
- A named class whose module the design does not have (a unit this
  configuration leaves out) is skipped with a note on stderr,
  `foldsim: class <name>: no module in this design, skipped`, as a
  `--class-at` glob with no instance is: one class list serves every
  configuration of a design.
- Every class must be instantiated under the top:
  `classes not in <top>: <names>`.
- With no classes at all, the whole target is one model of one thread,
  unthreaded (the positional argument's help: "none: the whole target one model
  of one thread, unthreaded").

Why fuse? Two models that exchange signals combinationally in both directions
would need a round trip through the fabric each target cycle. Fused, the
exchange takes a thread one host cycle (the driver's docstring).

`--class-at` glob forms (from its help): `inner:GLOB` takes only an instance
with no match below it; `nest:GLOB` takes a class whose own instances are
searched too (a class that holds classes). The first matching spec takes an
instance. `--class-at` is repeatable and its order matters.

Classes can nest: a class may contain other classes. `main` cuts each module
that holds class instances into a netlist, innermost first
(`foldsim-extract-models`, `lib/Transforms/ExtractModels.cpp`). `--nest` folds
nested classes so that a thread and its parent's thread are current together.
See [architecture.md](architecture.md) on hierarchical folding.

Interface ports. A class must have plain ports. The import flattens a
module's SystemVerilog interface ports into plain ports, one per signal, so
any module can be a class. `foldsim-lift`
(`tools/foldsim/flow/lift_boundaries.py`) writes plain-port wrappers into the
sources themselves; see [porting_a_design.md](porting_a_design.md#interface-ports).

## Copies

A class of `n` instances is folded by default into one physical
[copy](glossary.md#copy) with `n` threads. More copies cut the frame and cost
area: each copy simulates about `n/k` instances.

| Option | Meaning | Code |
|---|---|---|
| `--copies <model>:<count>,...` | fold these models into this many copies each | passed to `foldsim-compose` and `foldsim-fold-static` as `copies=` |
| `--copies auto` | with `--static`: the fastest choice within `--lut-budget`, reported in `<out>/degree.txt` | `choose_copies` in `tools/foldsim/foldsim.py`, `tools/foldsim/foldsim_degree.py` |
| `--lut-budget N` | with `--copies auto`: the most LUTs the simulator may take (0: any) | |
| `--degree-calibration F` | with `--copies auto`: the builds that calibrate the estimate; default `foldsim_v80.json`, `none` for none | |
| `--degree-estimator` | `foldsim_cost.py` (default) or `beacon-area` | see [cost_model.md](cost_model.md) and [beacon_integration.md](beacon_integration.md) |
| `--degree-max-points N` | schedule every choice up to N (default 256), else search them | |
| `--routability` / `--no-routability` | with `--copies auto`: the pick must also route (default on) | `tools/foldsim/foldsim_storage.py` |
| `--storage auto` | with `--copies auto`: a RAM kind per state store chosen with the fold degree | `--storage auto needs --copies auto` |

The copies of a class are named after it: copy `j > 0` of class `C` is
`C_copy<j>` (the help of `--slr-assign`).

`--copies auto` stops with `--copies auto: no choice that places ... within
<budget>` when nothing fits (`choose_copies`). The search and its cost terms
are described in [cost_model.md](cost_model.md#the-fold-degree-search---copies-auto).

## The source list

`--srcs <file>` names a source list. The format, from `read_srcs` in
`tools/foldsim/foldsim.py`:

- Tokens are separated by whitespace. `//` starts a comment to the end of the
  line.
- `+define+<macro>[=<value>]` adds a define. Several may be chained in one
  token: `+define+A+B=2`.
- `+incdir+<dir>` adds an include directory. Several may be chained.
- `-f <list>` includes another list whose paths are used as written.
- `-F <list>` includes another list whose paths are relative to that list's
  directory.
- Any other token starting with `+` or `-` stops the driver:
  `<list>: unsupported option <token> in a source list`.
- Everything else is a source file.
- A list that includes itself stops the driver:
  `<list>: source list includes itself`.

After the list, the driver appends `--define`, `--incdir` and `--src`, each
repeatable, in that order (`main`).

`--rewrite '{"file": F, "from": A, "to": B}'` reads source `F` from a copy in
`<out>/rewritten` with every `A` replaced by `B`. `A` must occur. It is for a
construct the importer does not lower: the design itself stays unchanged
(`rewrite_sources`).

Importer limits passed to `circt-verilog`:

| Option | Meaning |
|---|---|
| `--max-generate-steps N` | slang's generate-loop step limit (`-Xslang=--max-generate-steps`) |
| `--max-unroll-trip-count N` | the most iterations of a process loop it unrolls (its default: 1024) |

The driver imports with fixed flags, in `main`: `--ir-hw --top=<top>
--allow-use-before-declare --allow-hierarchical-const
--ignore-uninstantiated-modules --detect-memories --preserve-unpacked-ports`.

## The manifest

A manifest is one TOML (or JSON, by extension) file that holds a design's
whole recipe: its RTL, classes, environment sinks, memory policy, platform
binding and any other driver option. The loader is
`tools/foldsim/foldsim_manifest.py`. `foldsim --manifest <file>` reads it.

The rules, from the docstring and `defaults` in `foldsim_manifest.py`:

- Every key of a section is a driver option, by its long name with `_` or
  `-`. The section that holds a key is only for the reader, with the renames
  below.
- A list becomes the option repeated, if the option repeats (`--class-at`), or
  else its items joined by `,`. A table `{k = v}` becomes `k:v` joined by `,`.
  `true` sets a switch; `false` leaves it (or gives `--no-X` for an
  `--X`/`--no-X` pair).
- Strings may use `${VAR}`, from `--manifest-var VAR=VALUE`, then the
  environment. `${MANIFEST_DIR}` is the manifest's own directory. An unset
  variable stops the driver.
- `srcs`, `files` and `incdirs` are relative to the manifest.
- The command line overrides the manifest. A list option given on the command
  line, or the positional classes, replaces the manifest's whole list
  (`parse_args`).
- `[design] format` must be `1` (`FORMAT`).
- A key that is not a driver option stops the driver:
  `manifest <file> [<section>] <key>: no driver option <dest>`.

Renamed keys (`RENAMES`):

| Manifest key | Driver option |
|---|---|
| `[design] top` | `--top` |
| `[rtl] srcs` | `--srcs` |
| `[rtl] files` | `--src` |
| `[rtl] incdirs` | `--incdir` |
| `[rtl] defines` | `--define` |
| `[classes] modules` | the positional classes |
| `[classes] at` | `--class-at` |
| `[env] sinks` | `--env-sinks` |
| `[memory] virtual` | `--virtual-memories` |

Keys the driver ignores (`FLOW_SECTIONS`, `FLOW_KEYS`): the `[flow]` and
`[lift]` sections, `[design] name`, `description` and `format`, and the
platform keys the image flow reads: `[platform] clock_mhz`, `device`,
`kernel`, `adapter`, `mem_ports`, `mem_id_width`, `mem_channel_shift`,
`vmem_masters`, `vmem_cache_rows_kernel` and `control`. These belong to
`foldsim_flow.py`; see [flow_guide.md](flow_guide.md).

Run options never belong in a manifest (`RUN_DESTS`): `--out`, `--circt-bin`,
`--foldsim-bin`, `--manifest`, `--manifest-var`, `--manifest-dump` and
`--jobs`.

A worked example, the manifest of the test design `tree-arb`
(`test/Driver/Inputs/manifest/tree-arb.toml`):

```toml
[design]
format = 1
name = "tree-arb"
top = "Top"

[rtl]
srcs = "../tree-arb/top.f"

[classes]
modules = ["root+Bank"]
at = ["sl@*.slice", "root@inner:arb", "root@inner:*.join_arb"]

[options]
static = true
zero_latency_links = true
zero_latency_chains = true

[flow]
clock = "clk"
```

Three helpers, all exercised in `test/Driver`:

```sh
foldsim --manifest %S/Inputs/manifest/tree-arb.toml --out %t/g --manifest-dump > %t/manifest.json
python3 %foldsim_tools/foldsim_manifest.py from-argv --name tree-arb -- --srcs %S/Inputs/tree-arb/top.f --top Top --static --zero-latency-links --zero-latency-chains --class-at 'sl@*.slice' --class-at 'root@inner:arb' --class-at 'root@inner:*.join_arb' 'root+Bank' > %t/rt.toml
```

(`%S`, `%t` and `%foldsim_tools` are lit substitutions: the test's directory,
a scratch path and the build's `bin`.)

- `--manifest-dump` prints every option, the manifest applied, as JSON, and
  exits 0.
- `foldsim_manifest.py from-argv` writes the manifest of a command line.
- `foldsim_manifest.py get <manifest> <section>.<key>` prints one value, for
  a Makefile.

## The most-used options

All are in `build_parser` in `tools/foldsim/foldsim.py`, and `foldsim --help`
prints each one's full help text. "Pass" names the
pass option the driver passes them to, documented in
`include/foldsim/Passes.td`.

### Schedule and links (`--static`)

| Option | Meaning | Pass |
|---|---|---|
| `--static` | a statically scheduled simulator: every target cycle a frame of host cycles fixed at compile time | `foldsim-fold-static` |
| `--zero-latency-links` | a reader may take a shallow late link in its producer's own host cycle | `zero-latency-links` |
| `--zero-latency-chains` | with `--zero-latency-links`: every late link, chaining across models within a host cycle | `zero-latency-chains` |
| `--registered-links CLASS,...` | these classes' links are always taken from the read register | `foldsim-fold-static` |
| `--two-cycle-links` | no forwarding into link reads | |
| `--modulo` | overlap consecutive frames when the next frame is shorter | `modulo` |
| `--min-ii N` | with `--modulo`: the shortest frame | `min-ii` |
| `--bubbles` | add an input `advance`; a host cycle it is low puts an idle slot in the frame | |
| `--short-lead` | decide a frame three host cycles before its first slot, not four | |
| `--schedule-only` | stop once the schedule is chosen; write `<out>/schedule.txt`, no simulator | `schedule-only` |
| `--env-sinks A,B` | outputs of the top that no endpoint token depends on (they close no round trip through the environment) | |
| `--unstaged-env` | the endpoints take a token in the host cycle it is offered | |

### Staging deep logic

| Option | Meaning |
|---|---|
| `--stage-levels N` | a class whose state cone is deeper than N estimated levels evaluates over several host cycles, cut by stage registers |
| `--stage-levels-mapped TARGET` | size the stages from the logic mapped to Beacon's `TARGET` cells (`versal` for the V80); see [beacon_integration.md](beacon_integration.md) |
| `--stage-levels-class CLASS:N\|CLASS:off,...` | per-class override of `--stage-levels` |
| `--multicycle CLASS[:M],...` | with `--stage-levels`: these classes evaluate over M host cycles without stage registers; writes `<out>/foldsim_multicycle.xdc` |

### State and memory

| Option | Meaning |
|---|---|
| `--state auto` | where each class's state lives (on chip, paged on chip, or in [HBM](glossary.md#hbm)), priced; choice in `<out>/state.txt`. See [state_and_memory.md](state_and_memory.md) |
| `--storage <model>:<store>=<kind>,...` | the RAM kind of each folded state store: `registers`, `distributed`, `block`, `ultra` |
| `--page P\|MODEL:P,...` or `auto` | paged register state |
| `--virtual-memories REGEX` | keep these registered-read memories outside the simulator, behind the kernel's [vmem](glossary.md#vmem) controllers in HBM |
| `--vmem-controller vmem\|vport\|s28` | the kernel's controller for each virtual memory (default `vmem`) |
| `--vmem-group copy\|N\|auto[:M]\|slr[:K[~]]\|pool[:K[~]]` | which virtual memories share a controller: a copy's, N at a time, M in all, pools per SLR group (`slr`) or for the design (`pool`), K per read-during-write order, with `~` K only for the busiest and the rest by load ([hbm_bandwidth.md](hbm_bandwidth.md)) |
| `--vmem-weights JSON` | with `--vmem-group auto`, `slr` or `pool`: each memory's expected accesses per instance, by port `vm<k>` or memory name (default 1) |
| `--vmem-cache-rows ...` | the controllers' host caches |
| `--retime-memory-reads MIN_BITS` | memories read asynchronously at a register-only address are read through a register instead (exact) |
| `--memory-registers auto\|off\|REGEX` | memories kept as registers, a register an entry; choice in `<out>/memory_registers.txt` |
| `--table-roms BITS` | constant tables read at one register index as one block ROM |

### SLRs and the region

| Option | Meaning |
|---|---|
| `--region JSON\|v80\|auto` | the dynamic region the simulator is checked against (default `auto`: `--slr-region` if given, else the V80 region unless the manifest's `[platform] device` is not an `xcv80` part) |
| `--slr-groups` | the copies in groups, each in an [SLR](glossary.md#slr); writes `<out>/foldsim_floorplan.tcl` |
| `--slr-region JSON\|v80` | the region's SLRs, unequal; one group per SLR (`tools/foldsim/foldsim_v80_slr.json` for `v80`) |
| `--slr-count N`, `--slr-assign C:G,...` | the number of groups (default 3); classes pinned to a group |
| `--slr-policy guide\|strict` | default `guide`: a copy that crosses an SLR boundary is a warning; physical refusals fail |
| `--sll-check` | also fail on the SLR check's other refusals |

See [multi_slr.md](multi_slr.md).

### Area and fanout

| Option | Meaning |
|---|---|
| `--control-fanout N` | the most loads a copy of the slot controls drives before it is replicated (default 96) |
| `--fanout N` | the same for every other register (default 0: none) |
| `--narrow-shifts MIN_WIDTH` | shift amounts narrowed to `ceil(log2 width)` bits (default 17) |
| `--compress-adds`, `--prefix-negate`, `--balance-mux` | exact rewrites of wide sums, negations and mux chains before folding |

### The token fabric (without `--static`)

| Option | Meaning |
|---|---|
| `--schedule ready\|in-turn` | how each threaded model picks its next thread |
| `--channel-depth N` | slots per producer thread of each channel (default 2) |
| `--staged-tokens`, `--relay`, `--memory-loads N` | token storage and timing options of `foldsim-compose` |
| `--registered-state`, `--state-stages N`, `--region-loads N`, `--fold-pipelines`, ... | threading options passed to `foldsim-fame5` |

## A FIRRTL circuit

A design written in Chisel (or any FIRRTL generator) is taken as the FIRRTL
circuit it compiles to: one `.fir` file (FIRRTL text) or `.fir.mlir` file
(the FIRRTL dialect), as the only source. `--format firrtl` says so whatever
the file is named; `--format auto` (the default) takes one source ending in
`.fir` or `.fir.mlir` as FIRRTL and anything else as SystemVerilog, and
refuses a FIRRTL file among other sources.

The driver lowers the circuit with `firtool --ir-hw --lower-to-core
--disable-annotation-unknown` (`firtool` from `--circt-bin`): the core
dialects, the modules kept as the circuit has them (firtool inlines only
what the circuit asks it to) and deduplicated by FIRRTL's own dedup, so that
each module is one group of instances of the same logic, as the Verilog
import's `hw-dedup` makes them. Memories are `seq.firmem`. An annotation
firtool does not know (a generator's own: a register map, an SRAM
description) is ignored, as chipyard's flow does. Then
`foldsim-firrtl-to-hw` drops prints, assertions, covers and stops, as the
Verilog import does, and the rest of the flow is the same: discovery,
classes, extraction, backends.

`--top` must be the circuit's main module. A define, an include directory,
`--lift-unit`, `--rewrite`, `--events` / `--profile` and `--snapshot` work
on Verilog sources and are refused with a FIRRTL circuit.

## What the driver runs

The order, from `main` in `tools/foldsim/foldsim.py`:

```mermaid
flowchart TD
  A[source list, --src, --define, --incdir] --> B[circt-verilog: design.mlir]
  A2[a FIRRTL circuit, --format firrtl] --> B2[firtool --ir-hw --lower-to-core, foldsim-firrtl-to-hw: design.mlir]
  B --> B3[foldsim-forward-clocks]
  B2 --> B3
  B3 --> C{black_box modules?}
  C -- yes --> D[foldsim-black-boxes]
  C -- no --> E
  D --> E[class-at and class-auto options: class modules]
  E --> H[circt-opt: flatten all but the classes, then foldsim-clock-gates, foldsim-sync-async-resets, foldsim-localize-read-addresses, then seq-retime-firmem-reads: flat.mlir]
  H --> I[foldsim-lane-scan, foldsim-outline-scopes, if asked]
  I --> J[foldsim-extract-models per module with classes and foldsim-fuse-models for A+B]
  J --> K{static option?}
  K -- yes --> L[foldsim-fold-static, foldsim-split-masked-memories, foldsim-replicate-controls, foldsim-table-roms]
  K -- no --> M[foldsim-compose, foldsim-split-masked-memories]
  L --> N[firtool: foldsim_sim.sv]
  M --> N
  N --> O[foldsim_sim.json, foldsim_sim.vh]
  O --> P[with --static and a region: the SLR check, foldsim_sll_check.py]
```

Each pass is described in [passes.md](passes.md).

## Outputs

All in `--out`. The first three are always written.

| File | What | Written by |
|---|---|---|
| `foldsim_sim.sv` | the simulator: module `foldsim_sim`, with `hostClock`, `hostReset`, a channel per target port (`<port>_valid`, `_ready`, `_bits`), and a `profile_finish` bit per class; an `advance` input with `--bubbles` | `firtool` in `main` |
| `foldsim_sim.json` | `top`, `threads` (each class's thread count, in the order of the `profile_finish` bits) and `ports` (name, direction, width); more keys when the design has virtual memories, static ports or multicycle classes | `main` |
| `foldsim_sim.vh` | defines for the kernel shell: `FOLDSIM_NUM_CLASSES`, `FOLDSIM_ADVANCE` (with `--bubbles`), `FOLDSIM_PORTS*` (folded memory ports), `FOLDSIM_VPORTS`, virtual-memory and engine defines | `main` |
| `foldsim_sim.mlir` | the simulator before `firtool` | `foldsim-opt` |
| `design.mlir`, `flat.mlir` | the import, and the design flat but for its classes | `circt-verilog`, `circt-opt` |
| `memories.rpt` | what `seq-retime-firmem-reads` did with each memory | `circt-opt` |
| `schedule.txt` | the static schedule, with its `II = N` line | `foldsim-fold-static` |
| `models.mlir` | the models before folding (with `--copies auto`, `--slr-groups`, a region, or `--schedule-only`) | `foldsim-opt` |
| `degree.txt` | the `--copies auto` choice | `foldsim_degree.py` |
| `state.txt`, `state.json` | the `--state auto` choice | `foldsim_degree.py` |
| `memory_registers.txt` | the `--memory-registers` choice | `memory_registers` |
| `foldsim_floorplan.tcl` | each SLR group's assignment, for the implementation flow (with `--slr-groups`) | `write_slr_groups` and following |
| `foldsim_multicycle.xdc` | the multicycle paths (with `--multicycle`) | `write_multicycle_xdc` |
| `sll/sll.txt`, `sll/sll.json` | the SLR check's report (with `--static` and a region) | `tools/foldsim/foldsim_sll_check.py` |
| `rewritten/` | the sources `--rewrite` changed | `rewrite_sources` |
| `lane_scan.txt` | the lane-scan report (with `--lane-scan`) | `main` |

The target clock is not a port of `foldsim_sim`. One token on each channel is
one [target cycle](glossary.md#target-cycle). The host clock is `hostClock`.
The target's reset is an ordinary input channel, like any other target input.

## Log lines worth knowing

| Line | Meaning |
|---|---|
| `foldsim-fold-static: II = N` | the static frame is N host cycles |
| `foldsim: <model> xN, ...` | threads per model, from `foldsim_sim.json` |
| `foldsim: SLL check: ...: OK: ...` (or `WARN`, `REFUSE`) | the SLR check's verdict line, the last such line of `foldsim_sll_check.py`'s output |
| `foldsim: WARNING: the SLL check refuses this netlist ...` | a refusal that is a warning without `--sll-check` |
| `foldsim: discovered N classes[, nested] (...)` | the classes `--discover` found |
| `foldsim: class-auto: ...` | one line per group `--class-auto` found |

## Exit codes

The driver does not define its own exit codes. They come from Python
(`sys.exit`, `argparse`) and from the tools it runs.

| Exit status | When | Where |
|---|---|---|
| 0 | the simulator and its files were written; also `--manifest-dump`, and `--schedule-only` when a schedule was found | `main`, `foldsim_manifest.parse_args` |
| 1 | a check in the driver failed: the message goes to stderr (`sys.exit(<message>)`). Examples: a bad option combination, `classes not in <top>`, a manifest error, `foldsim: no schedule` (with `--schedule-only`), `--copies auto: no choice that places ...`, `foldsim: error: the SLR check refuses this netlist: ...` | `main` and its helpers |
| 1 | a tool it ran failed (`circt-verilog`, `foldsim-opt`, `firtool`): `run` raises `CalledProcessError`, so Python prints a traceback that names the command, after that tool's own error | `run` |
| 2 | a command-line syntax error from `argparse` (`ap.error`), for example a missing `--top` or a bad `--vport-copy-queue` | `main` |

To find the failing step, read the last `+` line before the error: it is the
command that failed. Tests that check failures use lit's `not`, which accepts
any non-zero status (for example `test/Driver/schedule-only.test` and
`test/Driver/generate-steps.test`).
