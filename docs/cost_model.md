# Cost model and fit gate

A Vivado run of a large fold takes many hours and tens of gigabytes. foldsim
therefore estimates, before Vivado, whether a fold fits its FPGA
[region](glossary.md#region) and how fast it will run. This page describes
those estimates: the area model, the fold-degree and state-home searches
that use it, the [fit gate](glossary.md#fit-gate) that gives a verdict, and
the calibration files that tie them to real builds.

Logic depth (timing) is the other half of the screen before Vivado. It is
done by Beacon and is described in [beacon_integration.md](beacon_integration.md).
The per-SLR placement and SLL check is described in [multi_slr.md](multi_slr.md).

## The pieces

| Tool | Role | Used by |
|---|---|---|
| `tools/foldsim/foldsim_cost.py` | the IR area model: LUTs, flip-flops, memories and DSPs of each module of an MLIR file | everything below |
| `tools/foldsim/foldsim_storage.py` | which RAM kind each state store takes, and the routability term | `--storage auto`, `--copies auto`, `--state auto` |
| `tools/foldsim/foldsim_degree.py` | the fold-degree search (`--copies auto`) and the state-home choice (`--state auto`); calibration of both | the driver |
| `tools/foldsim/foldsim_fitdb.py` | the fit calibration database: counted netlists against synthesized ones | `foldsim_fit_bound.py --fit` |
| `tools/foldsim/foldsim_fit_bound.py` | the fit gate: a verdict on bounds, per resource, for the design and per class copy | before an image, and after its synthesis |
| `tools/foldsim/foldsim_sll_check.py` | the SLR check: whole copies assigned to SLRs, SLLs per boundary | the driver, after every static fold with a region |
| `tools/foldsim/foldsim_ctrl_check.py` | the LUT-RAM write-enable control sets per SLR group | before an image |
| `tools/foldsim/foldsim_v80_slr.json` | the V80 compute shell's dynamic region per SLR | `--region v80`, `--slr-region v80`, the checks |

```mermaid
flowchart LR
  N[foldsim_sim.mlir or models.mlir] --> C[foldsim_cost.py: count and estimate]
  C --> D[foldsim_degree.py: copies auto, state auto]
  C --> F[foldsim_fitdb.py count]
  F --> B[foldsim_fit_bound.py: PASS / WARN / REFUSE]
  DB[(fit database: synthesized builds)] --> B
  R[foldsim_v80_slr.json: region per SLR] --> B
  R --> S[foldsim_sll_check.py: SLR check]
  C --> S
  V[Vivado synthesis report] --> B2[foldsim_fit_bound.py --synthesis: post-synthesis gate]
```

## The area model: `foldsim_cost.py`

`foldsim_cost.py` is a per-operation LUT6 model, an estimate, not synthesis
(its docstring). Its main functions:

| Function | What it does |
|---|---|
| `parse` | reads the `hw.module`s of an MLIR file and prices each operation |
| `lut_cost` | LUTs of one operation, by kind and width |
| `mem_cost`, `mem_parts` | a memory's cost as Vivado infers it: distributed RAM or block RAM by depth and read latency, or the `ram_style` given |
| `lutram_cost`, `bram_blocks`, `uram_count` | LUT RAM, RAMB36 and URAM288 counts |
| `mod_totals` | sums a module and its children; black boxes from the `BLACKBOX` table |

Wiring operations cost nothing (the `FREE` set: extracts, concatenations,
constants, bitcasts and so on). Registers are flip-flops.

Vendor floating-point cores appear as black boxes. Their cost per instance is
a fixed table, `BLACKBOX`, measured by synthesizing the cores for the V80:

| Core | LUTs | FFs | DSPs |
|---|---|---|---|
| `xil_fma` | 966 | 1,084 | 2 |
| `xil_fdiv` | 1,476 | 1,389 | 0 |
| `xil_fsqrt` | 897 | 841 | 0 |
| `xil_fmul` | 90 | 260 | 2 |
| `xil_fadd` | 260 | 500 | 0 |

`foldsim_cost.py` is a library. It has no command line of its own.

## Resources priced

Every verdict prices five resources, per region and per SLR
(`foldsim_fit_bound.py`, `foldsim_fitdb.py`):

| Resource | Counted as |
|---|---|
| LUT | logic LUTs (from `foldsim_cost`) plus distributed-RAM LUTs plus black boxes |
| LUTRAM | distributed-RAM LUTs, as `foldsim_cost` prices them (`lutram`) and at the least the primitives hold them (`lutram_lb`: RAM32M16 / RAM64M8 packing) |
| FF | register bits |
| URAM288 | by each memory's `ram_style` |
| RAMB36 | by each memory's `ram_style` (a RAMB18 is half) |

DSPs are counted but are not part of the verdict.

What can hold a state store (`foldsim_storage.py` docstring):

| Kind (`ram_style`) | Capacity per primitive | Ports | Read |
|---|---|---|---|
| `registers` | one flop a bit | any | any |
| `distributed` | a LUT: 64 x 1 (SLICEM) | one write, a LUT per read port | any |
| `block` | RAMB36: 512 x 72 ... 32K x 1, or half (18K) | two (a write and a read) | registered |
| `ultra` | URAM288: 4K x 72 | two | registered |

A register store reads combinationally, so it can take block or ultra RAM
only if it is read a host cycle early, which needs a state gap of 4. A
memory read combinationally takes neither (`foldsim_storage.py`). Extra read
ports are extra copies of the RAM, as Vivado builds them.

## The region: `foldsim_v80_slr.json`

The V80's compute shell leaves a dynamic region to the kernel. It is unequal
across the three [SLRs](glossary.md#slr): the [static shell](glossary.md#static-shell)
owns most of SLR0. `tools/foldsim/foldsim_v80_slr.json` holds it (its
`slrs` list):

| SLR | LUTs | LUTRAM LUTs | RAMB36 | URAM |
|---|---|---|---|---|
| SLR2 | 707,808 | 353,904 | 975 | 496 |
| SLR1 | 665,952 | 332,976 | 1,044 | 511 |
| SLR0 | 261,120 | 130,560 | 396 | 204 |

Other keys used by the checks:

| Key | Value | Meaning (from the file's `about`) |
|---|---|---|
| `margin` | 0.85 | the share of an SLR's LUTs a group may fill and still route at 200 MHz |
| `sites_per_lut` | 1.455 | LUT sites per placed LUT, for `foldsim_degree`'s site count |
| `sll_per_boundary` | 18,870 | super long lines between adjacent SLRs |
| `sll_margin` | 0.85 | the share of SLLs the fold's link bits may take |
| `netlist_lut_scale`, `netlist_lutram_scale`, `netlist_ff_scale` | 1.0, 0.896, 0.851 | synthesized per counted, for a class copy's module |
| `placed_per_synthesized` | LUT 1.02, LUTRAM 0.98, FF 0.99 | placed per synthesized |
| `kernel` | LUT 155,000, FF 65,000, ... | the kernel shell beside the simulator |
| `uram_cascade_max` | 8 | the longest URAM cascade |

`tools/foldsim/foldsim_v80_asl9_slr.json` is the same kind of file for
another shell configuration. Pass a different file with `--region` or
`--slr-region` for another device or shell.

## The fold-degree search (`--copies auto`)

A class of `n` instances folded into `k` copies costs `k` copies of its logic
and `k` stores of its state, each about `n/k` instances deep. More copies
mean a shorter frame and more area. `--copies auto` searches every choice of
`k` per class (`choose_copies` in `tools/foldsim/foldsim.py`, which calls
`tools/foldsim/foldsim_degree.py`). For each choice, from the docstring of
`foldsim_degree.py`:

| Term | How it is found |
|---|---|
| II | exact: the scheduler's own (`foldsim-fold-static` `schedule-only`) |
| LUTs | the area model of each class, calibrated per class against Vivado's hierarchical utilization of a build |
| sites | LUT sites the placer needs, distributed RAM weighted, against the V80 dynamic region |
| period | a fit of the routed period against the largest copy's LUTs and, with a logic screen of every build, the netlist's depth |
| storage | with `--storage auto`, a kind per state store against the region's sites, RAMB36 and URAM288 (`foldsim_storage.py`) |
| routes | the routability term (`foldsim_storage.py`): the router's congestion fitted on V80 builds against LUTs, block RAMs and the SLRs they spread over |

A simulated cycle takes II times the period. The search reports the Pareto
front of nanoseconds per simulated cycle against LUTs, and picks the fastest
point that places within `--lut-budget`. The choice is written to
`<out>/degree.txt`. With more choices than `--degree-max-points` (default
256), the space is searched instead of enumerated.

The docstring is explicit about the limits: "The model ranks and prunes; it
does not promise a clock: retiming and routing dominate the period."

### The area estimator

`--degree-estimator` picks the LUT model behind the search
(`set_estimator` and `ESTIMATORS` in `foldsim_degree.py`):

| Value | Model | Default |
|---|---|---|
| `foldsim_cost.py` | the IR cost model, with the calibrations fitted on it | yes |
| `beacon-area` | Beacon's `beacon-estimate-area` on the `versal` target (`AREA_TARGET`), through `_beacon_estimates` | no |

A calibration build records the estimator it was fitted on
(`build_estimator`). Factors fitted on the other estimator are not used, and
the driver says so. See [beacon_integration.md](beacon_integration.md#2-area-for-the-fold-degree-search).

## The state-home choice (`--state auto`)

`--state auto` decides where each class's state lives: on chip (flops,
distributed, block or ultra RAM), paged on chip, or in HBM as virtual
memories (`choose_state` in `tools/foldsim/foldsim.py`, `foldsim_degree.py`
`state`). It picks the least state off chip that lets the fold place and
route on the region at the shortest frame, with H projected, and writes the
choice to `<out>/state.txt`. The log line
`state auto: frame <f> (II <ii>), H at most <N>` is the projection that
`foldsim_h_check.py` checks the gate against
([verification_guide.md](verification_guide.md#layer-3-the-h-check)).

Its budgets (options in `build_parser`):

| Option | Default | Meaning |
|---|---|---|
| `--state-copy-budget FRAC[:SLR]` | 0.75 | a class copy's LUTs at most this share of the smallest SLR it may sit in |
| `--state-region-budget FRAC` | 0.65 | the whole region's LUTs at most this share |
| `--state-calibration JSON\|none` | `tools/foldsim/calibrations/state-v80-s26b-20261115.json` | the area model's calibration to synthesized LUTs |
| `--hbm-calibration JSON`, `--hbm-mode busy\|alone` | none | the HBM rates and round trip the card measured, in place of the assumed ones |

[state_and_memory.md](state_and_memory.md) explains the state homes
themselves.

## The fit gate: `foldsim_fit_bound.py`

The fit gate decides whether a fold can fit its region on **bounds**, not on
a point estimate, in every resource, for the whole design and for each class
copy against the SLRs (its docstring). Its input can be at three levels,
cheapest first:

| Input | What it counts |
|---|---|
| `--schedule schedule.txt` | the link storage the compiler decided; a floor only |
| `<gen dir>` (or `--count count.json`) | the generated netlist `foldsim_sim.mlir`, counted: every storage primitive by kind, and `foldsim_cost`'s logic LUTs |
| `--fit fit.json` | adds the calibration database's measured-per-counted ratios: min, median and max over the designs synthesized so far, and the kernel beside the simulator |

### Bounds

| Bound | Meaning |
|---|---|
| floor | without `--fit`: storage that cannot be anything else (distributed RAM read combinationally, deeper than 64, `lutram_forced`), URAM288 by `ram_style` times 0.99. With `--fit`: the count times the least measured/counted ratio of any design, the kernel at its least |
| median | the count times the designs' median ratio |
| ucb | the count times the greatest measured/counted ratio of any design, the kernel at its greatest |

A class copy is priced at the copy fit's ratios for its own module and at
the design's for the links read into it (placed with it).

### Verdicts

The first that applies, per resource (the docstring). The exit status is 1
on any REFUSE and 0 otherwise.

| Verdict | When | What to do |
|---|---|---|
| `REFUSE IMPOSSIBLE` | the design's floor of LUT, LUTRAM or FF is above the region's capacity, or URAM or RAMB36 above `memory_fill` of it; or a copy's URAM or RAMB36 is above the largest SLR's | change the recipe |
| `REFUSE LIKELY` | the median estimate is above `fill` of the region (LUT, LUTRAM, FF) or above `memory_fill` (URAM, RAMB36) | change the recipe |
| `REFUSE` | the SLL check's refusal (`--sll`), or its projection times `1 + --sll-error` past a boundary's SLLs | see [multi_slr.md](multi_slr.md) |
| `WARN UNPROVEN` | the design's ucb is above the region's capacity, or above `memory_fill` | an image may start, gated after synthesis |
| `WARN` | the design's ucb is above `fill`, or a copy's logic ucb is above the largest SLR's margin | an image may start, gated after synthesis |
| `PASS` | otherwise | an image may start; still gated after synthesis |

### The post-synthesis gate

`--synthesis <report>` replaces the bounds with the measured AFU and copies
from a synthesis' hierarchical utilization report
(`report_utilization -hierarchical`). An image that started on a WARN must
pass this check before placement. It is the cheap stop between a synthesis
and a place-and-route that would fail.

### Examples from the test suite

`test/Driver` runs the gate on a small netlist:

```sh
python3 %foldsim_tools/foldsim_fit_bound.py %S/Inputs/fit-bound --slr-region %S/Inputs/fit-bound/region.json | FileCheck %s --check-prefix=FLOOR
python3 %foldsim_tools/foldsim_fit_bound.py --count %t/count.json --fit %t/fit.json --slr-region %S/Inputs/fit-bound/region.json | FileCheck %s --check-prefix=CAL
```

## The calibration database: `foldsim_fitdb.py`

Every synthesis or placement report of a generated simulator is set against
the same netlist's count, so that a verdict carries error bars measured on
the designs built so far (its docstring). Three commands:

| Command | What it does |
|---|---|
| `count <gen dir> [--json F]` | the counted resources of each class copy and of the simulator level. Counted, not estimated, except `foldsim_cost`'s logic LUTs. Link memories and registers count with the copy that reads them |
| `ingest --db DB --name N <gen dir> <report> [--stage synth\|placed] [--family F]` | adds one build: the count of its netlist and, from Vivado's hierarchical utilization report, each `<copy>_copy` instance's measured resources, the simulator's (`sim`) and the AFU's (`foldsim_afu_0`). The kernel beside the simulator is the AFU less the simulator. The same name and stage again replace the entry |
| `fit --db DB [--out F] [--stage synth] [--min-luts 20000]` | measured per counted, per resource, over whole designs, single copies, the simulator level and the kernel: n, min, median, max, and a leave-one-design-out check |

The database is a JSON line per build. It holds no device or design
knowledge: any design folded by foldsim and synthesized for any target can be
ingested. From the test suite:

```sh
python3 %foldsim_tools/foldsim_fitdb.py count %S/Inputs/fit-bound --json %t/count.json | FileCheck %s --check-prefix=COUNT
python3 %foldsim_tools/foldsim_fitdb.py ingest --db %t/db.jsonl --name d1 %S/Inputs/fit-bound %S/Inputs/fit-bound/hier.rpt | FileCheck %s --check-prefix=INGEST
python3 %foldsim_tools/foldsim_fitdb.py fit --db %t/db.jsonl --min-design-luts 0 --min-luts 0 --out %t/fit.json | FileCheck %s --check-prefix=FIT
```

## Control sets

`tools/foldsim/foldsim_ctrl_check.py <foldsim_sim.sv>` counts the control
sets a simulator's LUT memories cost, per SLR group, before synthesis. Each
64-entry bank of a distributed RAM has its own write enable, and each write
enable is a control set. On Versal, control sets reach the CLE's control
pins through a few interconnect nodes shared with every flip-flop enable and
reset nearby. A design with many small control sets runs out of those nodes
in dense parts of an SLR and fails routing with node overlaps, whatever its
LUT or SLL use (the script's docstring).

| Option | Default | Meaning |
|---|---|---|
| `--slices SLR=N,...` | | each SLR group's slices, from the region |
| `--warn F` | 0.06 | WARN past this share of a group's slices |
| `--refuse F` | 0.08 | REFUSE past this share |
| `--max-total N` | 10,000 | REFUSE past this many control sets in the whole design |
| `--calibration JSON --family F` | | a design family's own total limit and verdict, from its built images (`tools/foldsim/calibrations/ctrl-sets-20261118.json`) |

It returns 1 on REFUSE and 0 otherwise. Flip-flop clock enables are not
counted.

## Calibration files

| File | Fitted on | Used by | Refresh with |
|---|---|---|---|
| `tools/foldsim/foldsim_v80.json` | routed V80 builds: area and period per build | `--copies auto` (`--degree-calibration`, default) | `foldsim_degree.py calibrate` |
| `tools/foldsim/foldsim_v80_route.csv` | out-of-context V80 builds: LUTs, LUTRAM, RAMB36, URAM, routed or not, congestion | the routability term | `foldsim_storage.py route-points`, then `fit-route` |
| `tools/foldsim/calibrations/state-v80-*.json` | a post-synthesis build's state outcome | `--state auto` (`--state-calibration`) | `foldsim_degree.py state-fit` |
| `tools/foldsim/calibrations/ctrl-sets-*.json` | built images per design family | `foldsim_ctrl_check.py --calibration` | edit from new routed or failed images |
| `tools/foldsim/calibrations/hbm-*.json` | HBM rates and round trips the card measured | `--hbm-calibration`, `foldsim_hybrid_h.py --hbm` | measure on the card |
| `tools/foldsim/calibrations/vortex_families.json` | Vortex's class families | `foldsim_degree.py` whole-design calibrations (`cal_factors`) | |
| fit database (`.jsonl`, yours) | your synthesized builds | `foldsim_fit_bound.py --fit` | `foldsim_fitdb.py ingest`, then `fit` |

`tools/foldsim/calibrations/check.py` checks that a whole-design calibration
reproduces the synthesis it was fitted on, within `--tol` (default 3 %).
The `fit*.py` scripts beside it are the fitting scripts for those files.

The commands, from each tool's usage text:

```
foldsim_degree.py calibrate --models <models.mlir> --schedule <schedule.txt>
    --util <routed_util_hier.rpt> --timing <routed_timing_summary.rpt>
    --period <ns> --name <build> --out <calibration.json> [--screen <dir>]
foldsim_degree.py fit --calibration <calibration.json>
foldsim_degree.py state-fit --state JSON --hier RPT --out OUT [--netlist MLIR]
foldsim_storage.py fit-route [--points POINTS]
```

### When to refresh

- After every Vivado build of a foldsim netlist, ingest its synthesis report
  into the fit database. The verdict's error bars come only from builds you
  ingested.
- When the compiler changes what it builds (a new store kind, a new link
  form), the old ratios may no longer hold. Refit, and check the
  leave-one-design-out line of `foldsim_fitdb.py fit`.
- When you move to another device or shell, write a new region file. The
  V80 values above do not transfer.

## How the pieces gate an image

The order a careful flow follows before Vivado:

1. Generate with `--static` and a region. The SLR check runs inside the
   driver (`<out>/sll/sll.txt`).
2. Run `foldsim_fit_bound.py` on the generation, with `--fit` and `--sll`.
   Stop on REFUSE.
3. Run `foldsim_ctrl_check.py` on `foldsim_sim.sv`. Stop on REFUSE.
4. Screen the logic depth with Beacon ([beacon_integration.md](beacon_integration.md)).
5. Start the image. After synthesis, run `foldsim_fit_bound.py --synthesis`
   before placement.

[flow_guide.md](flow_guide.md) shows where these sit in the image flow, and
[timing_closure.md](timing_closure.md) what happens after placement.
