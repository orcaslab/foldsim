# Beacon integration

[Beacon](glossary.md#beacon) counts the logic levels of every
register-to-register path of an elaborated CIRCT netlist, the way Vivado
counts them on an FPGA family, and counts the LUTs, flip-flops, RAMs and DSPs
the netlist maps to. It runs in seconds to minutes, where a synthesis run
takes hours. foldsim uses it in four ways:

1. inside the compiler, to size a fold's pipeline stages from mapped depth;
2. inside the fold-degree search, as an optional area model;
3. as a screen of a generated simulator before Vivado;
4. for routing terms (fanout and SLR crossings) on placed builds.

This page describes each, names the code, and states which thresholds are
enforced by code and which are review policy.

Beacon lives in its own repository and is a git submodule of foldsim at
`third_party/beacon`. File paths below that start with `third_party/beacon/`
are inside that submodule, at the commit the submodule pins. Its own design
document is `third_party/beacon/docs/beacon.md`.

## How foldsim links Beacon

- The top-level `CMakeLists.txt` adds `third_party/beacon` as a
  subdirectory. It stops with `third_party/beacon is missing: git submodule
  update --init` if the submodule is not checked out.
- `foldsim-opt` registers Beacon's passes beside foldsim's and CIRCT's
  (`tools/foldsim-opt/foldsim-opt.cpp`: `beacon::registerBeaconPasses()`).
  Any Beacon pass can therefore run inside a `foldsim-opt` pipeline, on any
  foldsim netlist.
- Beacon's driver `beacon`, its pass runner `beacon-opt` and its Python tools
  (`beacon_terms.py`, `beacon_summary.py`, `beacon_db.py`) are built into the
  same `bin` directory as foldsim's tools (the comment in
  `tools/foldsim/CMakeLists.txt`).
- `ninja -C build check-beacon` runs Beacon's own tests (the repository's
  `README.md`).

The Beacon passes foldsim uses:

| Pass | Source | What it does |
|---|---|---|
| `beacon-map` | `third_party/beacon/lib/Beacon/Beacon.cpp` | maps a netlist to a target's cells (LUTs, carry blocks); with `area`, for area |
| `beacon-estimate-timing` | `third_party/beacon/lib/Beacon/EstimateTiming.cpp` | the logic levels of every end point; also paths, port depths and SLR crossings |
| `beacon-estimate-area` | `third_party/beacon/lib/Beacon/EstimateArea.cpp` | LUTs, flip-flops, memories and DSPs per instance |
| `beacon-fold-zero-width` | `third_party/beacon/lib/Beacon/EstimateTiming.cpp` | zero-width values become constants |

The target for the V80 is `versal`, the default of both estimate passes
(`target` option in `third_party/beacon/include/beacon/Passes.td`).

## 1. In the compiler: staging by mapped depth

### Zero-width values

The driver's per-model optimization pipeline, `OPTIMIZE` in
`tools/foldsim/foldsim.py`, starts with `hw.module(beacon-fold-zero-width)`.
An import keeps zero-width values where a parameter sizes a field to nothing,
and `firtool` emits neither their compares nor their constants. This is a
clean-up, not a measurement.

### `--stage-levels-mapped`

A class whose state cone is deep can be evaluated over several host cycles,
cut by stage registers (`--stage-levels N`; `foldsim-fold-static`
`stage-levels`). By default the cut uses foldsim's own estimate of each
operation's levels (`stageOpLevels` in `lib/Transforms/StaticFold.cpp`: an
adder a LUT and a carry chain of 8-bit blocks, a wide AND/OR/XOR a LUT6 tree,
a two- or three-input choice half a level).

With `--stage-levels-mapped TARGET` (pass option `stage-levels-mapped`), the
fold maps one instance of each class's model with Beacon instead
(`beacon-map` and `beacon-estimate-timing` on that model; the option text in
`include/foldsim/Passes.td`). A class whose mapped depth fits
`--stage-levels` is not staged. A deeper one takes at most
`ceil(depth / stage-levels) - 1` stages, its cuts placed by the estimate,
balanced over them. Use `versal` for the V80.

The test `test/Simulation/static-stages-mapped.mlir` runs the same chain
with and without it:

```sh
foldsim-opt %S/Inputs/stage_mux_chain.mlir --pass-pipeline="builtin.module(foldsim-extract-models{module=Top models=Leaf netlist},foldsim-fold-static{module=Top stage-levels=6})" -o %t.est.mlir
foldsim-opt %S/Inputs/stage_mux_chain.mlir --pass-pipeline="builtin.module(foldsim-extract-models{module=Top models=Leaf netlist},foldsim-fold-static{module=Top stage-levels=6 stage-levels-mapped=versal})" -o %t.map.mlir
```

(RUN lines, shortened by their FileCheck pipes.)

### The zero-latency link depth limit

With `--zero-latency-links`, a reader may take a producer's late output in
the producer's own host cycle, which chains the two models' logic into one
path. `lib/Transforms/StaticFold.cpp` allows it only when the producer's
output depth plus the reader's input depth plus 3 (the link's source choice
and the read register's bypass) is at most `kZeroLinkLevels`, which is 12.
The comment calls it "the Beacon's gate". These depths are foldsim's
estimates, not Beacon's mapping. With `--zero-latency-chains` this check is
replaced by the chain cuts of `chainCuts`.

## 2. Area for the fold-degree search

`--copies auto` prices each class's area to choose its number of copies
(see [cost_model.md](cost_model.md#the-fold-degree-search---copies-auto)).
`--degree-estimator` picks the model:

| Value | Model |
|---|---|
| `foldsim_cost.py` (default) | foldsim's IR cost model, with the calibrations fitted on it |
| `beacon-area` | Beacon's area |

With `beacon-area`, `_beacon_estimates` in `tools/foldsim/foldsim_degree.py`
runs `beacon-map{target=versal area}` and `beacon-estimate-area` (with its
`modules=` table) on the models, through `foldsim-opt`. Per class it keeps
the mapping's logic LUTs before Beacon's device scale (`lut`, which the
calibration factor scales), the vendor cores' LUTs (`lut_ip`), the device
scale (`scale`), the flip-flops, and the state's LUT RAM at each power-of-two
instance count.

Calibrations remember their estimator (`build_estimator`). Area factors
fitted on the other estimator are not used, and the driver says so. From
`test/Driver/degree.test`:

```sh
foldsim --srcs top.f --top Top --out %t/beacon --static --copies auto --degree-estimator beacon-area Leaf
```

and its expected message:

```
foldsim_degree: the area factors of full_lkg, ... were fitted on another estimator than the one in use (beacon-area) and are not used: LUTs at the estimator scale
```

The same option exists on `foldsim_degree.py calibrate` and `state-fit`
(`--estimator`).

## 3. Screening a simulator before Vivado

A generated simulator is a CIRCT netlist (`<out>/foldsim_sim.mlir`), so
Beacon can screen it directly. Each class copy is a module named after its
class with `_static` (`Leaf_static` in the tests).

### With the passes

From `test/Simulation/static-multicycle.test`:

```sh
foldsim-opt %t/plain/foldsim_sim.mlir --pass-pipeline='builtin.module(beacon-estimate-timing{top=Leaf_static report=-})' -o /dev/null
foldsim-opt %t/m6/foldsim_sim.mlir --pass-pipeline='builtin.module(beacon-estimate-timing{top=Leaf_static output=%t/m6/ep.csv report=-})' -o /dev/null
```

and from `test/Simulation/static-stages-mapped.mlir`, mapping first:

```sh
foldsim-opt %t.mem1u.mlir --pass-pipeline='builtin.module(beacon-map{carry-block-size=8},beacon-estimate-timing{output= report=- top=Leaf_static})' -o /dev/null
```

`report=-` prints the summary. `output=<file>` writes the end-point table,
one row per end point bit with its deepest path's `levels`, `start` and
`end` (and more columns; `third_party/beacon/docs/beacon.md` §5).

### With the `beacon` driver

For a whole design, Beacon's driver maps, counts and keeps a run directory.
From its usage text (`third_party/beacon/tools/beacon/beacon.py`):

```
beacon run gen/design.mlir runs/full
beacon summarize runs/full --min-levels 12
beacon paths runs/full --unit lsu_unit
beacon diff runs/parent runs/change --min-levels 8
```

`summarize` groups the deep end points by RTL unit; `paths` prints each deep
path op by op; `diff` compares a change with its parent revision.

### Multicycle classes: `foldsim_mc_judge.py`

A class folded with `--multicycle CLASS[:M]` evaluates over `M` host
cycles, from capture registers to end registers. A path between them has `M`
host cycles, so its levels count as `ceil(levels / M)`.
`tools/foldsim/foldsim_mc_judge.py` applies that to a Beacon end-point table:

```
foldsim_mc_judge.py <endpoints.csv> <foldsim_sim.json> [--min-levels N]
```

It reads `foldsim_sim.json`'s `multicycle` list (each copy's register prefix
and `M`), judges every end point, and prints:

- the end points by judged levels per allowed host cycle;
- the deepest, as `judged levels, levels, host cycles, end <- start`;
- `at or above N levels per host cycle: <count>`, with `N` from
  `--min-levels` (default 12);
- `OUTSIDE THE CONSTRAINTS: ...` for a path that ends at an end register
  but starts elsewhere, or starts at a capture register and ends elsewhere.

The exit status is 1 only for a path outside the constraints. The count at or
above `--min-levels` is a report, not a failure. From the test:

```sh
python3 %S/../../tools/foldsim/foldsim_mc_judge.py %t/m6/ep.csv %t/m6/foldsim_sim.json --min-levels 7
```

### SLR crossings

`beacon-estimate-timing` has a `crossings=` option: a table of every cell
bit read across a partition boundary, with the levels on the driver side and
the load side (`third_party/beacon/include/beacon/Passes.td`). With `port-modules` set to the
SLR groups' modules, it shows which crossings carry logic. foldsim's own
check of the same property, on the netlist, is
`tools/foldsim/foldsim_xcheck.py` (every edge between SLR groups
registered); see [multi_slr.md](multi_slr.md).

## 4. Routing terms and the period fit

Levels alone miss two things that set the period of a folded design: the
fanout of the slot controls, which address and enable every LUT of a
region's stores, and SLR crossings. Beacon's `third_party/beacon/tools/beacon/beacon_terms.py`
(installed beside foldsim's tools) fits a timing estimate
per end point from its levels, its path's largest fanout and its SLR
changes, on placed V80 builds:

```
beacon_terms.py fit <sample.tsv>[=<period ns>] ... -o <calibration.json> [--crossings count|flag]
beacon_terms.py score <screen dir> --calibration <json> [--schedule schedule.txt --slr-region <json|v80>]
                              [--period-ns 5.0] [--top N]
```

`score` reads a Beacon run directory and, with foldsim's `schedule.txt` and
region file, counts an SLR change between groups and one more where a group
exceeds its SLR's capacity.

foldsim's fold-degree search also uses a screen as a depth term in its
period fit: `screen_depth` in `tools/foldsim/foldsim_degree.py` takes log2
of the number of end points at `DEPTH_LEVELS` (14) levels or more in the
screen's `endpoints.csv` (`foldsim_degree.py calibrate --screen <dir>` and
`explore --screen <dir>`).

## What is enforced, and what is policy

The "12 levels" number appears in several places. They do different things.

| Where | Threshold | Effect | Kind |
|---|---|---|---|
| `lib/Transforms/StaticFold.cpp`, `kZeroLinkLevels` | 12 estimated levels | a zero-latency link is taken in the producer's host cycle only if the chained depth (+3) fits; else it is read a host cycle later | code: changes the schedule |
| `tools/foldsim/foldsim_mc_judge.py`, `--min-levels` | 12 by default | counts end points at or above it per allowed host cycle | code: report only; exit 1 only for paths outside the multicycle constraints |
| `beacon summarize`, `beacon paths` (`third_party/beacon/tools/beacon/beacon.py`) | `--min-levels` 12 by default | which end points are listed | code: report only |
| `beacon-estimate-timing` `path-levels` | 12 by default | which paths are printed op by op | code: report only |
| `beacon diff` | `--fix-levels` 12 | exit 1 when a register reaches 12 levels from below, or a new one is at 12; also when one is `--fail-delta` (4) levels deeper | code: a gate on a change |
| `third_party/beacon/docs/beacon.md` §1 (submodule) | ≥ 12 a fix list, ≥ 8 a watch list | Beacon's report categories | Beacon's documented convention |
| `tools/foldsim/foldsim_degree.py`, `DEPTH_LEVELS` | 14 | the period fit's depth term | code: a model input |
| a simulator screen with end points at ≥ 12 levels | 12 | treat each as a finding to fix, or to justify in writing, before an image is queued for Vivado | **review policy**, not enforced by `foldsim` or `check-foldsim` |

Nothing in `foldsim` or its test suite refuses a netlist for its logic
depth. The driver writes the simulator whatever its depth. The screen is a
step of the flow that the person queuing an image runs and reads. See
[timing_closure.md](timing_closure.md) for how deep end points were fixed on
the V80 images, and the repository's `CONTRIBUTING.md` for the rule as it
applies to changes.

A deep end point is not always a real problem. Beacon counts levels; it does
not see wires, so it does not predict slack (`third_party/beacon/docs/beacon.md` §1). Vivado
may retime a deep path, and a multicycle path has more than one host cycle.
A finding is closed by one of:

- a change that removes it (a stage cut, a register, a narrower select);
- a multicycle constraint that covers it, checked by `foldsim_mc_judge.py`;
- evidence that it closes timing: an out-of-context Vivado run of that unit
  at the target clock.

## A screening recipe

Before an image:

1. Generate the simulator (`foldsim ... --static`), keeping
   `<out>/foldsim_sim.mlir`.
2. Run `beacon-estimate-timing` on it (whole design, or one copy module with
   `top=<class>_static`), with `output=` for the end-point table.
3. If the design has multicycle classes, run `foldsim_mc_judge.py` on the
   table and `foldsim_sim.json`; it must exit 0.
4. List the end points at 12 levels or more. Fix them, or write down why
   each one is acceptable.
5. Check the SLR crossings are registered: `foldsim_xcheck.py
   <foldsim_sim.mlir>` exits 0.
6. Then the fit gate ([cost_model.md](cost_model.md)), and only then Vivado.

The kernel shell around the simulator (`shell/rtl`) is RTL too, and is
screened the same way when it changes.
