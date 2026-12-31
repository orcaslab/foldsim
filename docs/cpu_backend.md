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
foldsim --srcs top.f --top Top --out gen --static --models-only Inc Acc
python3 foldsim_cpu.py --models gen/models.mlir --top Top --out cpu
clang++ -std=c++17 -O2 -pthread -Icpu tb.cpp cpu/engine.cpp cpu/units/*/*.o -o tb
```

`--models-only` stops the driver once the classes are extracted, before any
schedule; it writes `gen/models.mlir`, one module per class,
instantiated where the design has it. The classes are the driver's: its
positional classes, `--class-at`, `--class-auto` or a manifest
([driver_reference.md](driver_reference.md)).

`foldsim_cpu.py` options:

| Option | Meaning |
|---|---|
| `--models`, `--top`, `--out` | the extraction, its top module and the output directory |
| `--circt-bin DIR` | the directory with `circt-opt`, `arcilator`, `opt` and `llc` (default `FOLDSIM_CPU_CIRCT_BIN`, else the installation's `libexec/foldsim_cpu`, else `PATH`) |
| `--jobs N` | modules compiled, and their batched classes built, in parallel (default: the CPU count) |
| `--opt`, `--march` | `opt`'s level (`-O3`) and `llc`'s `-mcpu` (`FOLDSIM_CPU_MARCH`, else `native`) |
| `--define NAME=VALUE` | a `#define` written into `fscpu_engine.h`, for the host to read |
| `--batch CLASS`, `--batch-min N`, `--batch-span F`, `--batch-span-1t F`, `--batch-backend MODULE` | batched classes (2.3) |
| `--activity N` | activity-driven evaluation, regions of about N operations (2.4); default 150, 0 off |
| `--cache DIR` | the class cache (default `FOLDSIM_CPU_CACHE`; off when neither is set): see below |

A module is compiled again only when its MLIR changed, so a second run on the
same extraction takes seconds.

A unit's LLVM IR keeps its own functions (`fscpu_u<k>_*`) external and makes
every other function arcilator defines internal: the wrapper of a DPI call,
named after the function's symbol, which every unit that calls the function
would otherwise define.

**Wide integers.** A unit whose LLVM IR holds an integer wider than 4096 bits
(`SLP_MAX_INT_BITS`: a register array held as one value, such as 256 entries
of 74 bits as an `i18944`) is optimized without SLP vectorization
(`-vectorize-slp=false`). `llc` splits each lane of a vector of such values
into words, and at `<128 x i18944>` its SelectionDAG legalization crashes; the
lanes are word operations either way, so the vector saves nothing. The
per-class report marks such a class `SLP off (i<bits>)`.

**The class cache.** A class's compilation is a function of its prepared IR
(its cut MLIR after `circt-opt`, the split of false loops and the unions
erased, the registers written through an index made memories), the tools and
the options alone, so the same class in another build
compiles to the same object: in another output directory, another
configuration of the design (the classes it shares with the first), another
commit (the classes the change left as they were), or on another machine with
the same tools. With a cache directory (`--cache`, `FOLDSIM_CPU_CACHE`) every
class compiled is stored there, and a build takes from it each class an
earlier build compiled; a batched class's backend object (2.3), or its
decline, is kept as well. The output's last cache lines count the hits and
misses and name the classes taken.

- The key is the prepared IR in a canonical form: the unit's index
  (`fscpu_u<k>`) and the symbols of the DPI functions it declares (which the
  import numbers per scope, `@dpi_imul_2832`) replaced by what they stand for
  (the unit, the function's C name). A reused entry is renamed to this build's
  names (`objcopy --redefine-syms` on its objects, the same substitution in its
  text files); its prepared IR must then equal this build's, byte for byte, or
  the class is compiled. The cut MLIR's digest (the same names replaced) is a
  second name of the entry, so a class whose cut MLIR an earlier build
  prepared is taken before it is prepared.
- With it: the content digest (sha256) of each tool, `circt-opt`, `foldsim-opt`,
  `arcilator`, `opt` and `llc` (computed once per installed file and kept in the
  cache), so builds with the tools at other paths share entries; the target
  (`--march`; `native` as the host's CPU name, `llc`'s, and its features); the
  backend's source; `--opt`; the options that change what is compiled from the
  prepared IR (`--mux-cf`, `--no-comb-fn`). A unit's activity object (2.4) is
  kept under the class's key, `--activity` and its profile's lines; the
  several-thread form of a batched class under its own block size. A batched
  class's key adds its instance count and the most instances a block may
  hold, as the backend's `cache_inputs()` sees them (2.3), the backend's name
  and source, its C++ compiler's digest and version, and the
  `FOLDSIM_CPU_BATCH*` knobs.
- Outcomes that are not functions of these inputs are not kept: a backend's
  result it marks `batch.nocache` (2.3: a compiler killed, out of time or
  memory).
- `FOLDSIM_CPU_CACHE_VERIFY=1` takes nothing from the cache: every class is
  compiled and each entry the cache holds for one is checked against it
  (objects up to their string tables, other outputs exactly, the backend's
  `batch.log` report and an activity record's time and arcilator path not at
  all; an alias that names another entry is a mismatch too); a mismatch fails
  the build.
- The store needs no manifest: `o/<kk>/<key>/` the entries (`meta.json` and the
  files; the mtime of `meta.json` is the last use), `a/<kk>/<key>` the aliases,
  `t/` the tools' digests, `tmp/` entries being written. An entry is written
  aside and renamed into place, so builds may share one cache concurrently,
  and a CI job may save and restore the directory whole. `FOLDSIM_CPU_CACHE_MAX`
  caps its size (`5G` by default): past it, the least recently used entries are
  removed. `fsim cache stats|prune` (or `foldsim_cpu_cache.py`) reports on it
  and trims it: `prune --max SIZE` by size, `--unused 7d` by age, `--used-before
  EPOCH` everything a job did not use (its start time).
- For a cache that machines of several CPUs share, compile for a fixed target
  (`FOLDSIM_CPU_MARCH=x86-64-v3`): `native` keys every entry on the host's CPU.

## 2. The simulator

Every module that instantiates others is cut at its instances: an instance's
inputs become outputs of the module and its outputs inputs, so each module
compiles alone, by arcilator, into a function over a state buffer. A
connection between instances is a link, a copy of a port's bytes from one
state buffer to another.

### 2.1 One cycle: an edge and a combinational phase

The engine is cycle-based. Every instance's clock input stays high;
arcilator detects a rising edge against the clock's previous value, which it
keeps in a state slot that the CIRCT this builds on names `<clock>$prev` in
the state file. So one evaluation with that slot set low is one rising edge,
and one with it high only recomputes the outputs. A target cycle is:

1. **the edge** (`edge()`): every instance evaluated once with its previous
   clock low: its registers take their next state from its inputs, then its
   outputs are recomputed;
2. **the combinational phase** (`settle()`): the outputs that depend
   combinationally on inputs (Mealy outputs) settled, in a static order.

`foldsim_cpu.py` analyses each compiled module (`comb_deps`, on the
`pre.mlir` arcilator compiles; conservative: registers, memories of read
latency 1 or more and clocked DPI calls cut a path) for which inputs each
output depends on combinationally, bit by bit: an input is split into
pieces where the slices taken of it begin and end (any other use reads the
whole input), and an output into runs of bits as the concatenations,
slices and copies that make it, each run depending on the input pieces its
value does. A **Moore** run of bits (no such input) is final after the
edge. A **Mealy** run gets a level: one more than the highest level among
the runs of output bits that the links carry into the input pieces it
depends on (an input the environment writes, the top's, is level 0). The
schedule is by runs, not ports, so a port that packs bits of different
paths is no combinational loop where no bit depends on itself: a request
whose fields reach the destination's ready output in the same cycle, but
whose handshake bit, computed from that ready one class further, only the
destination's registers read (a tensor core's operand buffer cut away
from the glue that packs its request). A link is one copy when its last
bits are final, unless a cycle of runs goes through it that its bits do
not close (the cycle reads bits of it final early, the late ones close it):
such a link is copied as bit segments, one per level (where a read run of
its destination depends on bits final before its last), and the levels are
computed again; a cycle that the bits close is a combinational loop. Links
stay whole elsewhere: bit segments cost more per copy than the levels they
would save (Vortex, 4 cores, sgemm: splitting every link of mixed levels
took 3 levels to 2 and ran 4 % slower). The combinational
phase runs **items** (instance, level) in level order: an instance is
evaluated at the level of each of its Mealy outputs that a link or the
environment reads, and only if one of the inputs those outputs depend on
changed since its last evaluation (it is *dirty*). The top is always dirty.

A link is copied once per cycle, when its value is final: from a Moore
output after the edge; from the top's inputs at the start of the phase;
from a Mealy output after its source's item at that output's level. A link
into an input that some read Mealy output of its destination depends on
compares as it copies. Dirtiness is per item: each of an instance's items
has a bit (the eighth and later share one), and a change sets the bits of the
destination's items whose outputs depend on that input. An item evaluates
only if its bit is set; the evaluation computes all outputs, so it clears
every bit of the instance.

An arcilator instance is evaluated in the combinational phase by a function
of its own, `<model>_comb` (`add_eval_variant`): its eval function with the
previous clock's loads the constant high (the edge's code is then
unreachable) and without its stores to the Moore outputs. With its state as
its last edge left it, those outputs already hold what the eval function
would store again; LLVM drops the edge and the logic only the Moore outputs
read, so the phase computes the Mealy outputs alone (Vortex, 1 core, sgemm:
the core model's combinational evaluation 190 -> 100 ns, the phase 990 -> 640
ns a cycle; its tensor core's DPI calls stay). Outside the edge, an
arcilator eval stores only its outputs and the previous clock, so the state
is left as the eval function would leave it. `--no-comb-fn` (or
`FOLDSIM_CPU_COMB_FN=0` when compiling) builds without it,
`FOLDSIM_CPU_COMB_FN=0` at run time uses the eval function in both phases.

**Lazy Mealy outputs.** The edge computes an instance's Mealy outputs from
its new state and the inputs as they are before the phase; if an input of
them changes, the phase computes them again, and the edge's were wasted. A
second variant, `<model>_edge`, is the eval function without its stores to
the outputs that are Mealy in all their bits (a port with a Moore run keeps
its store: a link may read that run after the edge). An instance is *lazy*
when the sampled combinational phases found an input of it changed in at
least 90 % of them (decided with the edge skipping, at cycles 1024, 2048,
..., 65536 and every 65536 after; never the top): its edge is `_edge`, and
its first item is forced to evaluate (no link reads a Mealy output of it
before that item). `FOLDSIM_CPU_LAZY`: 0 never, 1 (default) so, 2 every
instance that has the variant from the start (for tests).

Two refinements keep the phase short:

- **Wires.** An output that is an input as it is (a glue module's wire)
  is not a link source: a link from it takes its value from that input's
  own source, transitively, and a link into an input that only such wires
  use is dropped. Glue modules leave the combinational chains (Vortex,
  1 core: 13 levels become 4, 798 links 410).
- **Rearranged bits.** The same for an output that only rearranges its
  inputs' bits: slices, concatenations, replications and constants (a lift's
  wrapper or a parent's glue repacking an interface's fields). A link from it
  becomes bit segments, each copying a run of bits from where those bits come
  from (followed through further rearrangements), its constant bits set once
  when the simulator starts; a link into an input that only such outputs
  use, none read any more, is dropped, and an instance left with no state,
  no side effect and no output read is never evaluated. Bit segments copy
  within one 64-bit word of each port, so they reach batched instances'
  ports too. FOLDSIM_CPU_REWIRE=0 turns it off. (Vortex, 1 core, classes
  found by discovery: 7 levels become 5 and 9 of 34 instances are never
  evaluated.)
- **Stateless instances.** An instance of a module with no clocked state
  (no op clocked by its clock; a glue module of the hierarchy) and no side
  effect has no edge: its outputs are functions of its inputs, evaluated
  in the combinational phase when those change. Per instance or batched
  (`batch_t::stateless`). Vortex, 1 core: the top, the
  socket, core and issue-slice glue.
- **Quiet instances.** An instance whose model has no effect outside its
  state (no DPI call, print or other side effect; not the top, whose inputs
  the environment writes) skips its edge when its last edge changed none
  of its state bytes and none of its inputs changed since: the edge is a
  function of the state and the inputs, so it would change nothing again.
  While an instance skips, every link into it compares as it copies (a
  change marks it *touched*). Finding out costs a copy of the state before
  the edge and a compare after it, so each instance skips only while that
  pays: from the sampled cycles (every 64th), at cycles 1024, 2048, ...,
  65536 and every 65536 after, it skips if the edges skipped or skippable
  save more than the copies and compares of the others cost (a changed
  decision rebuilds the threads' programs). An instance not skipping has
  plain links and is probed every 1024th cycle: its state after the edge
  before is kept, and a difference before this edge stands for a touched
  input. Vortex, 1 core, sgemm: the data cache banks skip half their
  edges, 0.84 edge evaluations per instance per cycle instead of 1.
  The links from a skipping instance's Moore outputs are not copied after
  an edge that changed none of its state (skipped or evaluated): those
  outputs are functions of the state, so they are as the last copy left
  them (every link is copied at the first edge).
- **Copies.** A link is copied inline, in words (most are a few bytes: a
  library call costs more than the copy). Copies final at the same point
  are grouped by what they wait for (one wait per group), and at run time
  two copies with the same flags whose sources and destinations are
  equally far apart become one when the bytes between are padding the
  destination may take: an arcilator input's up to the next input slot, or
  the rest of a batched port's words when the source is a batched (masked)
  output. This merges the links between batched ports, whose addresses
  only the backend knows. Vortex, 1 core, every class foldsim_cpu_kernels'
  where it pays: 410 links become 331 copies a cycle. Within a group the
  1-byte copies (most of them: valid and ready bits) run first, in two
  compact runs of their own, plain and compared (a compared one sets its
  destination's flags with one 16-bit OR), so that no copy branches on its
  kind or size: 241 of that design's 348 copies a cycle.
- **Batched ticks.** A thread ticks a batched class's instances it owns in
  runs of consecutive instance indices, wherever they are in the hierarchy
  (a multi-core design interleaves the classes), and a granule's instances
  stay on one thread.
- **Refusals.** A module that uses its clock as a value or derives clocks
  is refused, since the engine holds the clock high. A combinational loop
  across instances is refused. So is a module with clocked state but no
  `<clock>$prev` in its state file (an arcilator without the named
  posedge state).

`fscpu_engine.h` declares the interface: `top()` is the top instance's state,
its ports at the offsets of `fscpu_top_ports[]`; `settle()` is the
combinational phase (`settle(false)`: the top's inputs did not change since
the last phase, so the links from them are not copied and the top is
evaluated only if a link into it changed); `edge()` is the edge;
`edge_settle()` is `edge()` then `settle(false)` for an environment that
does not change the inputs between (the other threads then go on to the
combinational phase as each finishes its part of the edge, instead of
waiting for the calling thread to start it); `comb_evals()` and
`edge_evals()` count the combinational and edge evaluations so far. A testbench sets the inputs, calls
`settle()`, reads the outputs and calls `edge()`, as
`test/Driver/Inputs/cpu/tb.cpp` does.

A cycle may have more than one combinational phase: an environment that
changes the top's inputs after reading the outputs (a harness reacting to a
Mealy output in the same cycle) calls `settle()` again, and each phase
settles the outputs from the inputs as they are then. `edge()` settles first
if no phase has run since the last edge. A second phase starts only once
every thread has finished the first, since its evaluations rewrite the
outputs the other threads copy. fsim (`docs/fsim.md`) drives the engine
this way: after a rising edge it settles once (`edge_settle()`), and again
at the next evaluation if the inputs changed.

The simulator is exact: it evaluates the RTL's own logic, extracted by the
same front end as an FPGA simulator, cycle by cycle. `cpu-backend.test`
checks a design whose combinational paths cross every instance of a class
against Verilator on every cycle, per instance and batched.

### 2.2 Threads

`FOLDSIM_CPU_THREADS=T` partitions the instances over T threads (the
calling thread, the environment's, is thread 0 and owns the top). A thread
ticks its own instances and copies every link *into* them, once the source
has produced it: after the source thread's edge (a per-thread stamp) or
after the source's item (a per-item stamp). So threads synchronize point to
point, and the cycle-wide synchronizations are the edge (no instance
ticks before every thread has copied its inputs) and the start of a second
combinational phase in a cycle (2.1). The results do not depend on the
partition.

With T > 1, instances on different threads evaluate at the same time, so
the DPI functions the design imports must be reentrant: no shared mutable
state across instances (thread-local or per-instance state instead), as
with Verilator `--threads`.

| Variable | Meaning |
|---|---|
| `FOLDSIM_CPU_THREADS` | threads (default 1) |
| `FOLDSIM_CPU_CALIBRATE` | the cycles at which the partition is recomputed from the costs sampled until then (every 64th cycle's evaluations are timed); default `4096,65536,1048576`; before the first, an instance's cost is its state size. The partition: by `FOLDSIM_CPU_PARTITION` |
| `FOLDSIM_CPU_PARTITION` | the placement of the instances on the threads: `cost` (largest first, to the least loaded thread), `tree` (whole subtrees on one thread, opened only where balance needs: the links inside a subtree stay on its thread), or `auto` (default): at each recalibration both are computed and, if they differ, run on four alternating windows of cycles (A B B A, each an eighth of the cycles so far, at most 32768) and the one with the least wall time per cycle is kept (the other only if over 2 % faster: a near tie keeps the placement in use); one over 25 % slower after the first two windows decides at once, and keeps its placement through the later recalibrations without a trial. The results do not depend on it. `FOLDSIM_CPU_PARTITION_FRAC`, `_TOL`: the tree's thresholds |
| `FOLDSIM_CPU_PIN` | 1 (default): each worker thread pinned to its own CPU among those allowed: the physical cores of one last-level cache (an AMD CCD) first, then their SMT siblings, then the next cache's, the first left to the calling thread, which is not pinned (it is the environment's: so are the threads it starts, which would otherwise inherit its CPU) but kept off the workers' cores: its allowed CPUs become those of no worker's core (SMT siblings included), else those of no worker (on a worker's sibling it shares that core every cycle: LargeBoom on 4 threads ran 25 % slower in some runs); 0: not pinned. The threads, the calling one included, should leave the process's other busy threads (a runtime's polling thread) CPUs of their own, and one spare: a busy thread on a worker's CPU stalls every cycle |
| `FOLDSIM_CPU_CPUS` | the CPUs to pin to, in order (a list, ranges `a-b`), instead |
| `FOLDSIM_CPU_PROFILE` | 1: at exit, per thread its planned load and phase times; per instance its thread, edge time, combinational evaluations per cycle and time per evaluation; per instance that may skip its edge, the fraction of its edges skipped or skippable, those skipped and whether it skips at the end |
| `FOLDSIM_CPU_SKIP` | 0: no instance skips its edge (2.1, quiet instances); default 1 |
| `FOLDSIM_CPU_COMB_FN` | 0: an arcilator instance evaluated by its eval function in the combinational phase too, not by its `_comb` function, and never lazy (2.1); default 1 |
| `FOLDSIM_CPU_LAZY` | lazy Mealy outputs (2.1): 0 never, 1 (default) per instance from the sampled phases, 2 every instance that can be from the start; `FOLDSIM_CPU_PROFILE` lists the fractions and the decisions |
| `FOLDSIM_CPU_SKIP_MAX_BYTES` | an instance whose state is over this many bytes never skips its edge: its state's copy and compare, even on the sampled cycles that only find out whether skipping pays, would cost more than its edges (a harness's main memory of hundreds of MB); default 1048576 (1 MiB) |

Each of these runtime variables may also be given as `FSIM_<NAME>`
(`FSIM_THREADS`, `FSIM_PROFILE`, ...), the names fsim documents; the
`FSIM_` name wins when both are set.

### 2.3 Batched classes

A class may be compiled by a **batched backend** instead of arcilator: all
its instances in one state, evaluated over ranges (for instance as SIMD
lanes). `foldsim_cpu.py` selects classes with `--batch CLASS` (repeatable;
default `FOLDSIM_CPU_BATCH`, a list) and `--batch-min N` (every class of at
least N instances; `FOLDSIM_CPU_BATCH_MIN`; default 2, multi-instance classes,
as fsim's; 1: every class the backend takes; 0: only the `--batch` ones). The backend is a Python module
(`--batch-backend`, default `FOLDSIM_CPU_BATCH_BACKEND`, else
`foldsim_cpu_kernels`), found beside `foldsim_cpu.py` or on `PYTHONPATH`;
if `--batch-min` alone selected classes and the module is absent, nothing is
batched. For each selected class, after arcilator compiled it, the engine
calls:

```python
backend.build(name=<module>, unit=<k>, instances=<n>, unit_dir='<out>/units/<k>',
              pre_mlir='<unit_dir>/pre.mlir', state_json='<unit_dir>/state.json',
              tool=<f(tool name) -> path of circt-opt/arcilator/opt/llc>, opt='-O3', march='native'
              [, lanes_max=<m>])
```

`lanes_max` (passed if `build` takes it) is the largest `granule` the class
may have: the engine ticks a granule's instances on one thread, so a
granule across subtrees ties them together whatever the placement, and the
tree placement (2.2, `FOLDSIM_CPU_PARTITION`) keeps subtrees on threads.
With consecutive instances (unit order) in blocks of `lanes_max`, every
block lies within one subtree of at most `--batch-span` of the design
(default `FOLDSIM_CPU_BATCH_SPAN`, else 0.25: no block spans the subtrees a
tree placement on 4 threads separates; 1: no limit); a subtree's weight is
its modules' text, their instances cut out. Vortex with 4 cores: the
classes with one instance per core are blocks of one (scalar code, granule
1) instead of 4 lanes across the cores, which held every core's instances of
the class on one thread under the tree placement (sgemm, 4 threads: 2.6 s
against 1.3 s under the cost placement).

On one thread no placement separates anything, and a class's instances are
best in as few blocks as its lanes allow: where `--batch-span-1t` (default
`FOLDSIM_CPU_BATCH_SPAN_1T`, else 1: no limit) gives a class other blocks
than `--batch-span`, it is built in both forms (the second in
`units/<k>/mt`, linked as `units/<k>/batch_mt.o` with its symbols renamed
`fscpu_b<k>t_*`; when `--batch-span` caps blocks at 1 lane, the 1-lane object
compiled during the one-thread build is reused directly by symbol renaming), each form's engine is generated in a namespace of its own
in `engine.cpp`, and `fscpu_engine` makes the one the thread count asks for
at start (`FOLDSIM_CPU_THREADS` 1: the one-thread form). Rocket with 4 cores:
the tile class in one block of 4 lanes on one thread, 31 % faster than per
instance; on 4 threads, per instance, as fast as before.

It returns False to decline (the class stays per instance), or True after
writing `<unit_dir>/batch.json` and `<unit_dir>/batch.o`. A result that
depends on more than its inputs (a compile or check killed, out of time or
out of memory: the machine's load decided) is marked by
`<unit_dir>/batch.nocache`; the class cache does not keep it. A backend may define
`cache_inputs(instances, lanes_max)`: a JSON value of what its `build()` makes of
the two (foldsim_cpu_kernels: the forms it tries, the instances a block holds,
the check's instance count), the class cache's key of them; without it the
key holds both as they are. The simulator links
`units/*/*.o` (arcilator's `m.o` stays: a backend may call
`fscpu_u<k>_eval`). `batch.o` defines, for the class's unit number `k`:

```c
extern "C" {
  size_t    fscpu_b<k>_bytes(uint32_t n);                          // the class's state for n instances
  void      fscpu_b<k>_init(void* st, uint32_t n);                 // initial values (arcilator's initial function)
  void      fscpu_b<k>_tick(void* st, uint32_t lo, uint32_t hi);   // rising edge of instances [lo,hi): registers
                                                                   // take their next state from the current
                                                                   // inputs, then the outputs are recomputed
  void      fscpu_b<k>_comb(void* st, uint32_t lo, uint32_t hi);   // outputs recomputed from the state and the
                                                                   // current inputs; no register update
  uint64_t* fscpu_b<k>_port(void* st, uint32_t inst, uint32_t port, uint32_t word);
                                                                   // word `word` (bits 64w..64w+63, little
                                                                   // endian) of port `port` of instance inst
}
```

`batch.json`:

```json
{"module": "<name>", "granule": 16, "strided": false,
 "ports": [{"name": "<port>", "bits": 33, "dir": "in", "words": 1}, ...],
 "mealy": [[<out port index>, [<in port index>, ...]], ...]}
```

The contract:

- `ports` are the module's ports by their names in `pre.mlir`, the clock
  excluded; a port is indexed by its position in the list. A port the
  backend leaves out is an input nothing reads (its links are dropped); an
  output the links need must be there.
- `st` is 64-byte aligned, `bytes(n)` long, zeroed before `init`. The
  addresses `port` returns are stable after `init`; the engine resolves them
  once. A port's words beyond its bits read as 0: the engine writes inputs
  masked, and expects outputs masked. Where an instance's words of a port
  are consecutive (`port(st, i, p, w) == port(st, i, p, 0) + w`), a link
  is one copy of the port's bytes, as between arcilator states: the bytes
  of its last word past them are never written (zero since `init`'s
  zeroing); otherwise one masked copy per word.
- `tick` and `comb` touch only the state, inputs and outputs of the
  instances in `[lo,hi)`. The engine calls them concurrently on disjoint
  ranges from different threads, each range a whole number of `granule`
  instances (default 1) except at the end; `comb` is also called on parts
  of a granule, always from the thread owning that granule: in the
  combinational phase, a level's items of one granule's consecutive
  instances are one call over the range of those whose inputs changed (a
  full granule takes the backend's vector code; one call per instance ran
  its scalar remainder per lane, a quarter of SmallBoom 4-core's
  instructions), the clean ones between recomputing their outputs as they
  were.
- `strided` (default false) states that instance `i`'s state is the
  `bytes(1)` bytes at `st + i * bytes(1)`, its ports included, and that
  `tick(st, i, i+1)` touches nothing else. An instance of such a class
  whose module has no side effect skips its edge as an arcilator instance
  does (2.1, quiet instances): it is ticked alone, and its state copied
  before and compared after when that pays.
- `mealy` lists, per output that depends combinationally on inputs, those
  inputs (conservatively); the engine adds its own analysis of `pre.mlir`
  (an input listed that the analysis does not find counts as the whole
  port on every bit of the output; where both find it, the analysis's
  bits stand: the backend computes the same function).
  A port the engine does not find as Mealy in either is treated as Moore:
  final after `tick`.
- The edge calls `tick` on every instance once per cycle, then copies the
  links; the combinational phase calls `comb` on a dirty instance at each
  of its levels. Results must equal arcilator's for the same module,
  cycle by cycle.

`foldsim_cpu_kernels.py`, the default backend, translates a class into C++
(scalar code per instance, or vector blocks of instances), checks it in
lockstep against the class's arcilator model, and keeps it only if its code
per instance is smaller than the arcilator model's eval function's (its
`_comb` and `_edge` variants, pruned copies, not counted)
by half (`FOLDSIM_CPU_BATCH_MARGIN`, default 0.5): an instance's in-situ cost
follows the size of the code it runs, fetched cold once a cycle, and the
criterion does not depend on the build machine's load, so two builds of a
design make the same engine. The margin is there because a block runs all of
its code every cycle, where arcilator's model runs the regions whose inputs
changed and the mux arms taken: Rocket's data TLB, two lanes at 0.75 of
arcilator's code per instance, ran 60 % slower in situ; the multi-core
designs' classes of 4 to 16 lanes, 0.1 to 0.45, faster. A vector form's code per instance is the code a full block
runs (its `tick` and `comb` over all the lanes, functions of their own)
divided by the instances it holds: one vector instruction serves them all.
`batch.log` also gives the instructions per instance on the same paths.
A block of two lanes must be below 0.4 of arcilator's code
(`FOLDSIM_CPU_BATCH_MARGIN2`, default 0.6): it runs whenever either of its
instances is busy, and its vector code serves two only (Rocket with 2 cores:
its FP units, IntToFP and the FMA pipe, two lanes at 0.48, ran 3 % slower
than per instance).

The limit of the rule is activity, which code size does not show. An
arcilator instance whose inputs did not change and whose last edge changed
nothing skips its edge (the engine's edge skipping), and its activity object
runs only the regions whose inputs changed; a block runs whenever any of its
lanes is busy, and a link into it is a copy per lane (its ports are rows of
all the lanes). A class idle most cycles therefore costs less per instance
than as a block, whatever its code size: with the same program, Rocket's data
TLB (4 lanes at 0.31 of arcilator's code) ran 7 % slower batched in Rocket
with 2 cores, and its FP units 10 % slower with 4 cores, where their
arcilator instances skip 87 to 100 % of their edges; SmallBoom's instruction
TLB, the same structure at the same ratio but busy every cycle, is 15 %
faster batched with 4 cores. Which classes are idle depends on the workload,
so the build does not guess it.
A block's data is what it touches each cycle, so the translator keeps it
small: a register's lanes are stored at its words' size (a 1-bit register
of 4 lanes is 4 bytes, not 32; ports stay 64-bit words, the links'
interface); a register's next value is stored into the register itself
where no later stage of the edge reads it (no temporary and no commit copy;
a register that holds is not written); and every value is stored, spilled
to the next stage or consumed right after it is computed, so few values are
live at once and the vector loop's register spills stay small. SmallBoom
with 4 cores, one thread: the tile's edge stack frame from 117 KB to 55 KB,
L1 data misses 57 % fewer, 20 % faster than the previous kernels; LargeBoom
with 4 cores 6 to 11 %, Rocket with 4 cores 11 % faster.
The translator takes FIRRTL's state as arcilator lowers it: registers with a
synchronous reset, memories with or without a write mask, read-write ports. `FOLDSIM_CPU_BATCH_FORCE=1` keeps every class that passes
the lockstep test. The lockstep test runs `FOLDSIM_CPU_BATCH_CHECK` cycles
(default 2000); `FOLDSIM_CPU_BATCH_TIME=N` also times both models over N
cycles, for `batch.log` only (off by default: it decides nothing and was most
of the test's time). The test drives and compares the ports' words from
tables in a loop, not a statement per word: a class with thousands of port
words (a Vortex cache cluster: 7,607 in, 7,962 out) otherwise made a function
of 30,000 lines that `clang -O1` took 10 minutes over. Emitted C++ over
`FOLDSIM_CPU_BATCH_MAX_CPP_MB` (default 4.2 MB) or
`FOLDSIM_CPU_BATCH_MAX_CPP_LINES` (default 85000 lines) is declined before
compiling, and `clang++` compiles are bounded by
`FOLDSIM_CPU_BATCH_COMPILE_TIMEOUT` (default 90 s; timeout marks
`batch.nocache` and falls back to `arcilator`).

A class's backend is built as soon as its arcilator model is compiled, the
classes side by side over `--jobs` (largest first) and a class's forms side
by side, so the batched classes add about one class's build to the stage,
not their sum.

`foldsim_cpu_batch_ref.py` is the reference backend: the class's arcilator
instances behind this interface, each with its ports as 64-bit words beside
its state. It is not faster than the per-instance engine; it checks the
engine's batched path (exact by construction) and is the reference a SIMD
backend can be compared against, port by port.

Limits today:

- one clock domain: a module with two clocks, or an instance clocked by
  another signal than its parent's clock, is refused (clock gates are
  enables by then: `foldsim-clock-gates`);
- the four tools come from the CIRCT foldsim is built on, whose IR the
  driver writes: the installation carries them in `libexec/foldsim_cpu` when
  that CIRCT has all four (`arcilator` is built with it by default);
  otherwise `--circt-bin` names them. The cycle-based engine needs an
  arcilator that names the previous clock state (`<clock>$prev`).

### 2.4 Activity-driven evaluation

`--activity N` (fsim: `--activity N`; default 150, 0 off) gives each
arcilator unit that has state, unless its class is batched, a second object: the unit's model
through `arcilator --activity --activity-region-size=N`
(`arc-activity`, a pass of the CIRCT fork that runs after the state
lowering; a stock arcilator does not have it, and the build then goes on
without activity objects, as with `--activity 0`, after a warning). The pass cuts the model's logic into regions of about N
operations and puts each under a flag of its own (a state `act$<n>`, a byte:
1 clean, 0 dirty): a dirty region runs and marks itself clean; a clean one
is skipped. What dirties a region is a change of a value it reads:

- a state (register, memory, output, Moore or Mealy) that a region writes
  is written only if the new value differs, and then the flags of the
  regions that read it are cleared;
- a value one region computes and another reads is either recomputed by the
  reader (a short pure expression of state reads) or kept in a state of its
  own, compared and invalidated like any other;
- an input is compared with a shadow copy at the start of the model (or of
  the clock edge, if only the edge reads it).

A region is clean only if running it again would write the same values and
have no side effect; so operations with side effects (a DPI call that is not
pure, a memory write port's enable) run every cycle, unflagged, and so do
the conditions of the clock edge. A region whose only work is its flag is
removed. Zeroed state is all dirty, so the initial state and reset are
evaluated in full.

The activity object's functions are named `fscpu_u<k>a_*` (with a `_comb`
variant; there is no `_edge` variant: a region an edge ran is clean, so the
combinational phase would not run it again to store an output the edge left
out); its state is the unit's with the activity states after it, every state
of the unit at the same offset (checked at build time). `act.json` in the
unit's directory records the options, the state bytes and the flags' byte
range. An instance runs with either object on its one state buffer: to
switch to the activity object the engine clears the flags (everything
dirty); the plain object ignores the activity states.

Which object an instance runs is the engine's choice, per instance, as for
lazy outputs, from the timed cycles (every 64th) and with both objects
measured in the same phase of the run. From cycle 1024 an instance runs its
choice (at first its plain object) and tests the other one on some of the
timed cycles: two cycles before such a cycle it switches to the other
object (the activity object's first evaluation after a switch evaluates
every region, so it is not the one timed) and back after it. After 16 tests
it compares the two objects' time per timed cycle since its last decision,
the other's from its tests and its choice's from the timed cycles between
them, and switches if the other is below 98 % of its choice by two standard
errors (a timed cycle's cost varies: an instance that skips some edges
costs little on those). A test comes every 2 timed cycles at first; a
decision that keeps the choice doubles that period, up to 32 (a test every
2048 cycles), a switch brings it back to 2. A busy unit (most regions dirty
every cycle: the compares and flag stores are pure overhead) stays on its
plain object; one whose activity is low runs a fraction of its logic.
(Comparing a probe of one object with the other's cost in an earlier window
measures them in different phases of the run, a busy one against an idle
one, and switches instances back and forth a window at a time.)

| Variable | Meaning |
|---|---|
| `FOLDSIM_CPU_ACTIVITY_REGION` | build: `--activity`'s default (150 if unset; 0: off); fsim: `FSIM_ACTIVITY_REGION` |
| `FOLDSIM_CPU_ACTIVITY_BRANCHLESS` | build: N applies a change that clears at most N flags without a branch (arcilator `--activity-branchless`); default 0, every change behind a branch |
| `FOLDSIM_CPU_ACTIVITY_STATS` | build: 1 adds per-region execution counters (`act$n<region>$w<ops>`) and per-change counters (`act$c<k>$<what>$t<targets>`) to the activity objects' state, for a profile; slower |
| `FOLDSIM_CPU_ACTIVITY_PROFILE` | run time, in an engine built with `FOLDSIM_CPU_ACTIVITY_STATS=1`: FILE receives, per activity class, each region's executions per cycle over its instances (lines `<class> <pre.mlir digest> <region> <rate>`); build: a unit whose class and `pre.mlir` digest have lines in FILE leaves the regions at or above `FOLDSIM_CPU_ACTIVITY_HOT_RATE` ungated (arcilator `--activity-profile`); the region size must match the profiled build. Units without lines are built as without a profile |
| `FOLDSIM_CPU_ACTIVITY_HOT_RATE` | build, with `FOLDSIM_CPU_ACTIVITY_PROFILE`: the rate (executions per cycle) from which a region stays ungated: it runs every evaluation without its flag and its compares; default 0.9 |
| `FOLDSIM_CPU_ACTIVITY` | run time: 0 plain objects only, 1 (default) per instance as sampled, 2 the activity object wherever there is one; `FOLDSIM_CPU_PROFILE` lists per instance both costs (its last decision's), its choices changed, its tests and its choice at the end |

The results do not depend on these: `test/Driver/cpu-activity.test` and
`fsim-activity.test` compare every mode and region size with the plain
engine and with Verilator.

## 3. The host

`shell/cpu/foldsim_cpu_host.cpp` implements `foldsim::foldsim_emul`
(`include/foldsim_emul.h`) around the compiled target: the control endpoint's
registers and command queue (`rtl/foldsim_ctrl.sv`, [shell.md](shell.md)),
and per memory port an AXI4 slave timed by the bank model
(`model/dram_bank_model.h`, `DramBankAxi`) over one device memory. Build it
with the simulator:

```sh
clang++ -std=c++17 -O2 -fPIC -shared -I$SHELL/include -I$SHELL/model -Icpu \
  $SHELL/cpu/foldsim_cpu_host.cpp cpu/engine.cpp cpu/units/*/*.o -pthread -o libtarget.so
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

The target runs only while the host is accessed, each register access up to
`FOLDSIM_CPU_MMIO_CYCLES` target cycles (16 by default), and only while the
platform has work: a reset and as many cycles after its release as it held
the target (a target's busy may lag the release), a command, a start or a
DCR read the target has not answered, the target busy, a memory channel with
a transaction in flight. An idle platform holds its cycle: the target's time
is the device's, not the host's. A command queued while the platform works
is taken on the first cycle it is idle (a reset at once) and drives the
target on the cycle it is taken. Every launch so starts on a cycle that the
device and the commands before it fix, counted from the reset's release,
where the bank models' DRAM clocks start too. A DRAM clock that is no
multiple of the core clock then meets every launch at the same phase,
whatever the host's polling rate, and a lock-step host that keeps the same
contract (Vortex's rtlsim does) counts the same cycles. A target that needs a
command while it is busy waits for its idle here. `FOLDSIM_CPU_STATS=1` prints
the target cycles, the speed, the evaluations per instance per cycle (the
edge ones, at most one, plus the combinational ones) and the threads at
exit.
