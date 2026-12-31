# fsim: a cycle-based RTL simulation engine

fsim compiles a SystemVerilog design into a C++ model that a harness drives
the way it drives a Verilator model: one field per top port, `eval()` after
the inputs change, `final()` at the end. It is built on Foldsim's CPU backend
(`cpu_backend.md`): each class of the design is compiled once by arcilator,
every instance has its own state, and a cycle is one edge plus as many
combinational phases as the harness needs.

fsim is a tool of its own, beside `foldsim`, with its own command line. It
knows nothing about any particular design: it finds a design's classes in
the imported hierarchy (2.1). An
optional manifest, in Foldsim's manifest format, only overrides what it
finds.

## 1. Command line

```
fsim build --top <module> [-f sources.f] [-F sources.f] [files...]
           [-D NAME[=V]] [-I dir] [-y dir] [--format auto|sv|firrtl]
           [--dpi file.cpp ...] [--cflags FLAGS]
           --out <dir> [--jobs N] [--manifest overrides.toml] [--force]
fsim info <dir> [--cflags | --ldflags]
```

**A FIRRTL circuit** (Chisel's output) is a source of its own: one `.fir`
file, or a `.fir.mlir` file in the FIRRTL dialect, and nothing else.
`--format firrtl` says so whatever the file is named; `--format auto` (the
default) takes one source ending in `.fir` or `.fir.mlir` as FIRRTL, any
other sources as SystemVerilog, and refuses the two together. A FIRRTL
circuit is not preprocessed: the extraction lowers it with firtool
(`firtool` in `--circt-bin`; driver_reference.md, "A FIRRTL circuit"), its
modules, deduplicated by FIRRTL's own dedup, the groups discovery picks the
classes from, as hw-dedup's are on the Verilog import. `--top` is the
circuit's main module; defines and include directories are refused.

**Sources**, as a Verilog simulator takes them:

| Option | Meaning |
|---|---|
| `files...` | sources, in order |
| `-f LIST` | a source list; its paths are relative to the current directory |
| `-F LIST` | a source list; its paths are relative to the list |
| `+incdir+D`, `+define+N=V` | in a list: an include directory, a define |
| `-D NAME[=V]` | a define |
| `-I DIR` | an include directory |
| `-y DIR` | a library directory: each of its `.v`/`.sv` files is a source (the first of a name wins) and it is an include directory |

An explicit file wins over a library file of the same name; two explicit
files of one name are an error.

**Build options:**

| Option | Meaning |
|---|---|
| `--top M` | the top module (required) |
| `--out DIR` | the output directory (required) |
| `--manifest F` | overrides of discovery (2.1): `[classes] modules` (classes forced), `exclude` (definitions never a discovered class), `discover` (`false`: the manifest's classes and lift units only), `nest`, `reuse_min`, `split_parts`, `split_min` (discovery's thresholds), `split_policy` (`"cost"`, the default, or `"even"`: 2.1); `[lift] units` (a unit with a `port=` promotion is lifted before the import, `foldsim-lift`; any other unit needs no lift and is left out, a class named after its wrapper, `U__lift` or `U__lift_<set>`, being the definition `U`); `[rtl] max_generate_steps`, `max_unroll_trip_count`. Every other section is ignored |
| `--no-discover` | no discovery (`FSIM_DISCOVER=0`): the manifest's classes and lift units only; without a manifest, every module is inlined into the top's class |
| `--max-generate-steps N`, `--max-unroll-trip-count N` | the front end's bounds on a generate loop's blocks (slang; default 4194304) and on the iterations of a loop it unrolls (the import; default 8192). They guard against runaway loops; the manifest's `[rtl]` values win |
| `--dpi FILE` | C/C++ source of DPI functions, compiled into the library with `--cflags` |
| `--jobs N` | parallel jobs (default: the CPUs this process may run on) |
| `--circt-bin DIR` | `circt-verilog` and the import's tools (default `CIRCT_BIN`, else `PATH`) |
| `--cpu-circt-bin DIR` | `circt-opt`, `arcilator`, `opt` and `llc` of the backend (default `FSIM_CIRCT_BIN` or `FOLDSIM_CPU_CIRCT_BIN`, else the Foldsim installation's) |
| `--lift-python PY` | a Python with pyslang, for a manifest lift unit with a `port=` promotion (default `LIFT_PYTHON`, else `python3`); nothing else needs one |
| `--cxx`, `--opt`, `--march` | the C++ compiler (default `CXX`, else `c++`), and the optimization level (`-O3`) and target CPU (`FOLDSIM_CPU_MARCH`, else `native`) of the backend, the engine and the adapter |
| `--format F` | the sources' language: `sv`, `firrtl`, or `auto` (default; above) |
| `--batch-min N` | batch every class of at least N instances where the batched backend pays (`cpu_backend.md` 2.3); default 2 (multi-instance classes), 1: every class, 0: none (`FSIM_BATCH_MIN`) |
| `--activity N` | activity-driven evaluation (`cpu_backend.md` 2.4): each unbatched class with state also compiled with its logic in regions of about N operations, each evaluated only if a value it reads changed; the engine picks, per instance, the faster of the two objects at run time. Default 150 (`FSIM_ACTIVITY_REGION`); 0: off. An arcilator without the activity pass (stock CIRCT) builds as with 0, with a warning |
| `--no-checks` | erase the clocked procedures' prints and immediate assertions instead of evaluating them (2.2; `FSIM_CHECKS=0`) |
| `--force` | rebuild even if nothing changed |

`FOLDSIM_CPU_CACHE=DIR` (and `FOLDSIM_CPU_CACHE_MAX`) in the environment gives the backend a class cache
shared between builds: a class another build compiled (another output directory, configuration, commit or
machine with the same tools) is taken from it, not compiled again (`cpu_backend.md` 1). `fsim cache stats
[DIR]` reports on it, `fsim cache prune [DIR] [--max SIZE] [--unused DURATION] [--used-before EPOCH]` trims it.
Machines of several CPUs share one only with a fixed target (`FOLDSIM_CPU_MARCH=x86-64-v3`).

The same store keeps whole models. A build keeps its library, header and description under a digest
of what the model is a function of: the options above that change it, every tool by content (the
Foldsim scripts and binaries, `circt-verilog`, the backend's tools, the runtime), the C++ compiler, the
target (`native`: the host's CPU features) and the environment's `FOLDSIM_*`/`FSIM_*` build knobs, with
the sources. A later build of the same design in any directory takes the model from the store and runs
none of the steps below. It is found two ways:
- Before the preprocessor runs, by the sources as they are: each file, the files it includes (found
  as the preprocessor finds them, the including file's directory first, conditional includes counted)
  and the defines.
- After it, by the sources as preprocessed. This is the only way when an include names a macro.

A build in the same directory with nothing changed is up to date before the preprocessor, by the same
digest. fsim's own objects (the engine, the adapter, the runtime, `--dpi` sources) are kept by their
preprocessed source, compiler and flags: a design whose classes changed but whose instances and links
did not reuses its engine. `FOLDSIM_CPU_CACHE_VERIFY=1` builds every model and object and checks the
store's entry against it.

`fsim info DIR` prints a built model's classes (instances, state size,
batched or not, discovered or forced by the manifest), the lift units, and
build times; `--cflags` and `--ldflags` print what a harness compiles and
links with.

## 2. Outputs

| File | Contents |
|---|---|
| `<top>_model.h` | `class <top>Model`: one public field per port, `eval()`, `final()`, `cycles()` |
| `libmodel.a` | the engine, every class's compiled code, the model class, the DPI sources |
| `fsim.json` | the build's stamp, the harness's flags, the ports, per class its instances, unit, state size and whether it is batched, the schedule's statistics (links copied per cycle, combinational levels) and each step's time |
| `work/` | the intermediate files: preprocessed sources, `gen/discovery.json`, `models.mlir`, the backend's output, logs |

A harness compiles with `fsim info DIR --cflags` (`-I<dir>
-I<prefix>/share/fsim/include`) and links `libmodel.a` with `-pthread`.

The build is stamped: a digest of the preprocessed sources, the manifest,
the DPI sources and flags, the backend options, the environment's build knobs
(`FOLDSIM_CPU_*`, `FOLDSIM_*`, `FSIM_*` but the run-time ones) and the tools'
identities.
A build whose stamp is unchanged does nothing (`fsim: <top>: up to date`).

The steps (for a FIRRTL circuit, no preprocessing: the extraction lowers it
with firtool): the sources are preprocessed (`circt-verilog -E`, in parallel),
modport qualifiers are stripped from interface ports (`I.m p` becomes
`I p`: the import turns modport-qualified ports into signals arcilator
cannot compile), the classes are discovered on the imported design and
extracted (`foldsim --models-only --discover`, with the manifest's classes and
lift units), the backend compiles them (`foldsim_cpu.py`), and the model class
is generated (`fsim_ports.py`).

### 2.1 Class discovery

Discovery runs on the design as the import leaves it, in the same import:
circt-verilog's lowering ends with `hw-dedup`, which merges the modules that
are equal up to the constants only prints and assertions read (a constant
used that way becomes a `dedup_const*` input, each instance passing its own
value). `foldsim-discovery-stats` then reports, per module, what discovery
chooses from, and `foldsim_discover.py` picks the classes; they are written to
`work/gen/discovery.json` with every group considered, its size, and why it
is or is not a class. `fsim info` lists the classes it found. Nothing in it is
design-specific, and it needs no pyslang.

1. **Groups.** Each module is a group: its instances are its `hw.instance`
   uses through the hierarchy. The import elaborates every parameter set of a
   definition into a module of its own, and hw-dedup merges those whose logic
   is the same, so two instances share a module exactly when their logic is
   the same up to debug constants: an `INSTANCE_ID` string passed down with
   `$sformatf`, a bank number only in messages and assertions, a parameter
   this configuration does not use, a constant that folds away (`x ^ 0`).
   Parameter sets of other definitions with the same logic merge too. A
   class is named by its module (the first of the group, `VX_cache_bank`,
   `VX_cache_bank_1731`); a name in a list that is no module (`exclude`, the
   manifest's classes) stands for every module of that definition.
2. **Size.** A group's size is the ops of its module and of every module
   below it (an instance one op): the logic the backend compiles, with its
   loops unrolled and its untaken branches gone.
3. **Classes.** A group needs state (a register, a memory, a clocked call
   or LLHD left at or below it) and no `inout` port: a group without state
   would only add combinational outputs to settle. Then:
   - **shared**: outermost groups first, a group whose instances are at least
     two per instance of the class around them (or of the design) and each
     at least `reuse_min` ops (default 720) is a class: its logic is
     compiled once instead of once per instance. A part a class has once per
     instance stays in it;
   - **split**, by cost (`split_policy = "cost"`, the default): the set of
     subtrees to cut that costs the simulator least per cycle while it keeps
     every unit (the design's own logic, or a class's, without the classes
     inside it) about within the bound, `1/split_parts` of all units
     (default 16) and at least `split_min` ops (default 1440): the backend
     compiles the units side by side and the threads share them out. A cut
     costs an instance to tick and its links (its boundary ports, as
     written: the import's lowering splits a struct port into its fields, a
     vector an interface drives by parts into its parts, and adds a
     `<port>_in` input where a module reads back an output it drives; each
     counts as the one port it came from, `foldsim-moore-to-hw{sv-ports}`
     recording the ports before the lowering), one more
     instance if it holds classes, and, if some of its outputs follow its
     inputs in the same cycle (Mealy outputs), the evaluations of its unit in
     the combinational phase, each one its logic and the calls of DPI imports
     its combinational logic makes (`sim.func.dpi.call` without a clock; a
     call costs what the op count does not see: ~25 ns, `FOLDSIM_DPI_NS`, 0
     leaves calls out); a unit over the bound costs its excess. The
     Mealy outputs come from the module's combinational dependencies (each
     value and the inputs it follows in the same cycle, through its
     instances' summaries; registers and clocked memory ports cut; an
     output that follows only the read-back of a registered output is not
     Mealy).
     A dynamic program over the hierarchy finds the cheapest set exactly, of
     the subtrees with state of at least `reuse_min` ops or with DPI calls in
     their combinational logic (Vortex: the TCU, whose dot product's call
     would otherwise run at every evaluation of the core's unit), except the glue
     around a shared class's instances: a subtree that holds such instances
     but no subtree of at least `split_min` ops without them (a cache around
     its banks, a cluster around its sockets) is not cut, since its unit
     would be the logic that spreads requests over them and gathers their
     responses, in series with them (one more combinational level). So the
     cuts fall on functional units (narrow, registered boundaries), not on
     containers whose own logic would be glue between their parts, and a
     large unit that only costly cuts would divide stays whole;
   - **split**, even (`split_policy = "even"`): while a unit is over the
     bound, the subtree with state that cuts the largest such unit most
     evenly, both parts at least `split_min` ops, becomes a class.

The thresholds were first set in syntax nodes of the SV (6000 and 12000);
on Vortex (c1, c4, a100) a group's ops are 0.12 of its nodes (0.10 to 0.14
for the groups that were classes), so they are 720 and 1440 ops, and the
cost model's per-size terms are scaled the same way.

A class may hold classes (the extraction runs with `--nest` when one does).
The manifest overrides discovery: `[classes] modules` are classes whatever
discovery finds, `exclude` removes definitions from it, and `discover =
false` turns it off. `[lift] units` are for a `port=` promotion only: a
parameter that changes a unit's logic (a functional instance ID) made an
input, so that its instances share a class. The lift (`foldsim-lift`,
pyslang) rewrites the sources before the import; nothing on the imported
design makes such a merge, hw-dedup merging only modules whose differences
are read by prints and assertions. A unit without `port=` needs no lift
(interface ports are flattened by the import, label parameters and parameter
sets are hw-dedup's): it is left out, and a class the manifest names after its
wrapper (`U__lift`, `U__lift_<set>`) is the definition `U`, each of its
modules a class.

### 2.2 Prints and assertions

The prints and immediate assertions of the clocked procedures (an
`always_ff`, or an `always` clocked on one rising edge) and of the initial
procedures whose branches are decided by constants (parameter checks, such
as a `STATIC_ASSERT` macro's) are evaluated as Verilator (`--assert`)
evaluates them:

- `$display` and `$write` print their message (`%d %h %x %b %o %c %s %t %m`,
  widths, the `0` and `-` flags; `$time` is the harness's `sc_time_stamp()`,
  Verilator's convention, else 0);
- `$info` and `$warning` print `[<time>] %Warning: <file>:<line>: <scope>:
  <message>` (`-Info`), and the run goes on;
- `$error`, `$fatal` (an `assert (c) else $error(...)` is an `$error` where
  `c` is false) and an immediate `assert` or `assume` without an action
  (`'assert' failed.`) print `[<time>] %Error: <file>:<line>: Assertion
  failed in <scope>: <message>` (`%Fatal`), then `%Error: <path>:<line>:
  Verilog $stop` and `Aborting...`, and end the process with exit status 1,
  as Verilator's `$stop` at its error limit does.

The import (`foldsim-sim-checks`, `foldsim-sim-checks-calls`) makes the
records of each clocked procedure one clocked DPI call of the model, made at
the clock edge where the procedure would print or fail, with the values of the
cycle before it, and with its records' messages in the import's report; an
initial procedure's records are decided at the import (their branches and
arguments evaluated) and those that fire are made once per instance, at the
model's first evaluation (as Verilator runs initial blocks), in the
hierarchy's preorder;
fsim generates the call's host side from the report (`work/fsim_checks.cpp`,
`fsim_checks.h`) and prints a summary: `fsim: checks: N records in M
procedures [and K at the start] (by task); not evaluated: ...`. A procedure's records print in
source order; the order of two procedures firing in one cycle is the
engine's. The sources' files and lines are kept through the preprocessing
(`circt-verilog -E --line-directives`): a check in a macro is located on the
line the macro is used on (where the use spans several lines, its first;
Verilator gives its last).

The differences with Verilator: `<scope>` and `%m` of a clocked procedure's
check are the module that holds it, not the instance's path (a class's
instances share their code); an initial procedure's is the instance's path
(`Top.u1`; Verilator: `TOP.Top.u1`); a
`%s` of a string that is not a constant (a parameter the import's dedup made
a port) prints `?`; the `0` and `-` flags of a format string written in a
macro (`%05d`) are not read (the import does not keep them; the literal is
read from the sources, and a macro's expansion is not there). Not evaluated,
and counted in the summary: prints and assertions of other procedures
(final, combinational: the import gives them no edge; an initial procedure
whose branches or arguments read the design),
deferred and concurrent assertions, covers, `$fwrite` and `$fflush`.
A FIRRTL circuit's printf, assert and stop are erased (`--no-checks` there).
Evaluated checks cost a DPI call per firing record and keep the logic their
arguments read.

## 3. The model class

The port fields:

| Port | Field |
|---|---|
| the clock (the port the top's state names `<clock>$prev` for) | `uint8_t` |
| up to 8, 16, 32, 64 bits | `uint8_t`, `uint16_t`, `uint32_t`, `uint64_t` |
| wider | `fsim::Wide<W>`: 32-bit words, least significant first (`operator[]`, `data()`) |
| an unpacked array | `fsim::Unpacked<T, N>` of the element's type; index i is the element the source declares at index i, for ascending (`[N]`, `[0:N-1]`) and descending (`[N-1:0]`) ranges |

The import keeps only an unpacked array's element count, not its range, so
for every array port of more than one element the build asks the import for
it: `fsim_ports.py ranges` binds a probe into the top, a module whose
parameters are the port's `$left` and `$right`, imports the design with it
(`circt-verilog --import-only -g`, each parameter a `dbg.variable`) and reads
the bounds back (`work/port_ranges.sv`, `work/port_ranges.mlir`). It runs
beside the backend. (A CIRCT whose import recorded each port's declared range
would make it unnecessary.)

### 3.1 The adapter contract

`eval()` reads every input field and compares it with what the engine last
saw, then:

- **a rising clock edge** (the clock field 1, and 0 at the previous
  `eval()`): the inputs are settled if any changed, the engine ticks every
  instance, the outputs are settled again, and every output field is
  written;
- **anything else** (the falling edge, or inputs changed with no clock
  change): if an input changed, the outputs are settled from the new inputs
  and every output field is written; otherwise nothing.

The first `eval()` only records the clock: it is not an edge, as in
Verilator. So between two evaluations the output fields hold what Verilator
would show: after a rising edge, the registers' new values and every output
that depends on them; after inputs change, the combinational outputs that
depend on them. A harness that reads an output after the rising edge, then
writes inputs from it before the next edge (a memory model answering a
request), sees the same values in the same cycles as with Verilator.

DPI functions link as with Verilator: the design's imports are called with
the same C signatures (`svdpi.h` types), and the library defines weak
`svGetScope`, `svSetScope`, `svGetNameFromScope` and `svGetScopeFromName`
(one scope, named after the top).

### 3.2 Memories

A harness can load a memory of the design before the run (a program into a
test harness's main memory) and read it at the end, as it would a
Verilator memory made public:

```cpp
TopModel* m = new TopModel;
fsim::Memory mem = m->memory("mem.srams.mem_ext");  // path from the top
for (uint64_t i = 0; i < words; ++i) memcpy(mem.at(i), image + 8 * i, 8);
```

`memory(path)` finds a memory by its path: the instance names from the top
and the memory's name, `.` between, as Verilator names the same memory
(`TestHarness__DOT__mem__DOT__srams__DOT__mem_ext__DOT__Memory`); for a
FIRRTL circuit, the memory module's instance (`<mem>_ext`) is the last name.
`num_memories()` and `memory_path(i)` list them. An `fsim::Memory` is the
storage itself: element `i` is `bytes()` bytes at `at(i)`, `stride` bytes
apart, least significant byte first. It is empty (`!mem`) for a path that is
not a memory, and for a memory of a batched class's instance (`--batch-min`).
Load before the first `eval()`: the engine may skip the edge of an instance
it found quiet (none of its state changed), and a write it did not see
would not wake it. Reading between evaluations is always safe. (The backend
compiles every instance with arcilator's `--observe-memories`, so that each
memory is named in its state file.)

### 3.3 Run time

| Variable | Meaning |
|---|---|
| `FSIM_THREADS` | threads (default 1), the calling thread included; with more than one, the DPI functions must be reentrant. Leave the harness's own busy threads CPUs of their own, and one spare: Vortex's rtlsim, whose runtime polls on a thread, runs best with 10 on 12 CPUs (with 11 or 12, a thread the scheduler places on a worker's CPU stalls every cycle) |
| `FSIM_STATS` | 1: at exit, the cycles, the speed, the threads, the evaluations per instance per cycle and the placement |
| `FSIM_PROFILE` | 1: at exit, the per-thread and per-instance profile (`cpu_backend.md` 2.2) |
| `FSIM_PIN`, `FSIM_CPUS` | worker-thread pinning (default on: one last-level cache first); the calling thread is not pinned, but kept off the workers' cores |
| `FSIM_SKIP`, `FSIM_SKIP_MAX_BYTES`, `FSIM_CALIBRATE` | edge skipping of quiet instances (none over the state size given: default 1 MiB), and the partition's recalibration cycles |
| `FSIM_ACTIVITY` | with `--activity`: 0 the plain objects only, 1 (default) per instance the faster as sampled, 2 the activity objects (`cpu_backend.md` 2.4) |
| `FSIM_PARTITION` | the instances' placement on the threads: `auto` (default: cost and tree tried at each recalibration, the faster kept), `cost` or `tree` (`cpu_backend.md` 2.2) |

Each is also read as `FOLDSIM_CPU_<NAME>`; the `FSIM_` name wins.

## 4. Limits

- **One clock, rising edges only.** The harness's clock field drives one
  engine edge per rising transition; the engine holds every instance's clock
  high and ticks it through `<clock>$prev`, so a module that uses its clock
  as a value or derives clocks is refused by the backend.
- **2-state.** There is no X or Z; registers without a reset start at 0,
  where Verilator randomizes them (`--x-initial unique`). Results agree
  with Verilator for a design whose state is defined by its reset.
- **No waveform, no SAIF.** There is no trace. Use Verilator to trace or
  debug. Prints and immediate assertions of clocked procedures are
  evaluated (2.2); the rest of the design's prints and checks is not.
- **The front end's limits.** A DPI call inside `always_ff` is not lowered
  by the import (call it from combinational logic with output arguments, as
  Verilator-style RTL usually does).

## 5. Tests

`test/Driver/fsim.test` drives Verilator's model and fsim's from one harness
(`test/Driver/Inputs/fsim/tb.cpp`) and compares every output after every
evaluation: unpacked arrays in both directions, a 70-bit port, Mealy outputs
fed back into inputs in the same cycle, a DPI call, a class of four chained
instances; on one, two and three threads, and with that class batched.

`test/Driver/fsim-firrtl.test` builds a model from a FIRRTL circuit
(`Inputs/firrtl/top.fir`): two modules of one logic under two names, which
FIRRTL's dedup makes one class of four instances chained through a Mealy
output, registers with and without a reset, memories of read latency 1 (with
a write mask) and 0, a 70-bit port, and a printf, an assert and a stop; the
same harness drives Verilator's model of firtool's SystemVerilog for the
circuit, and both agree after every evaluation, on one, two and three
threads, with the manifest's class and with discovery alone; it loads both
memories before the first evaluation (`memory`, and a Verilator config
making them public) and prints them at the end.

`test/Driver/fsim-checks.test` runs prints and immediate assertions on
fsim and on Verilator (`--assert`) from one harness (`Inputs/fsim_checks`):
`$display` and `$write` of each format (a 70-bit value in hex and decimal, a
signed value, a character), a `$warning`, an `$error` in an assertion's else
written in a macro, an assert without an action, and initial procedures (a
print in two instances of one module, a parameter check that holds and one
that fails), in a class of two instances and in the top; the outputs match
but for the scope, and a failed assertion ends both runs with status 1.
`test/Driver/sim-checks-initial.test` checks the import's evaluation of
initial parameter checks (arithmetic, `$clog2`, `**`, a string compare, a
conditional): which fire, with which argument values, per instance in the
hierarchy's preorder, and that a branch on a design value is left out.

`test/Driver/fsim-discover.test` builds a design with no class named
(`Inputs/discover`): labels merged by the import (one class of four), two
parameter sets, interface ports nested in a class, a large single instance
split off (even cuts), and a parameter in a message that is not a label; Verilator's model
and fsim's agree after every evaluation, on one thread and on three.
`test/Driver/discover-cost.test` checks where the split classes fall
(`Inputs/discover/cost.sv`): even cuts take a container of three units whose
ready output follows its input; by cost the units with registered outputs
are cut, and of two subtrees of one size the registered one rather than the
one whose output follows its input; fsim's model with those classes matches
Verilator's.
`test/Driver/discover-groups.test` checks discovery's groups one by one: a
parameter unused, read by a hierarchical name, in an assertion's condition or
its action, reaching only a branch never elaborated; groups without state;
an unpacked port; `--exclude`; and the `dedup_const` debug input of a module
imported with its prints. `test/Transforms/discovery-stats.mlir` checks what
foldsim-discovery-stats reports (Mealy outputs through registers, memories and
instances, inout ports, external modules), and
`test/Transforms/discovery-stats-sv-ports.mlir` its count of the ports as
written (split ports, an output's read-back).
