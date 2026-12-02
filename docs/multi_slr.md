# Folding across SLRs

The V80 is a stacked-silicon device: three [SLRs](glossary.md#slr) (super
logic regions) joined by a limited number of [SLL](glossary.md#sll) wires
(super long lines). A path that crosses from one SLR to the next pays
nanoseconds of route, and each boundary has a fixed budget of SLLs. A large
simulator fills all three SLRs, so foldsim plans where each part goes before
Vivado does.

This document covers the SLR groups, how links between them are registered,
the floorplan, the checks that judge a plan, and how to split a class copy
that is too large for one SLR.

## The region

The kernel does not get the whole device. It lives in the dynamic
[region](glossary.md#region) of the [SLASH](glossary.md#slash) compute shell,
and the [static shell](glossary.md#static-shell) owns most of SLR0. A region
file describes what each SLR offers. foldsim ships two:

- `tools/foldsim/foldsim_v80_slr.json`: the V80 compute shell's region
  (`foldsim --slr-region v80` and `--region v80` read it).
- `tools/foldsim/foldsim_v80_asl9_slr.json`: the same region for a static shell
  with HBM NoC ports in every SLR, plus that shell's measured HBM calibration
  (`hbm_calibration`).

The SLRs of `foldsim_v80_slr.json`:

| SLR | LUTs | LUTRAM LUTs | RAMB36 | URAM288 |
|---|---:|---:|---:|---:|
| SLR2 | 707,808 | 353,904 | 975 | 496 |
| SLR1 | 665,952 | 332,976 | 1,044 | 511 |
| SLR0 | 261,120 | 130,560 | 396 | 204 |

Other keys of a region file:

| Key | Value in `foldsim_v80_slr.json` | Meaning |
|---|---|---|
| `margin` | 0.85 | The fraction of an SLR a group may fill. |
| `sll_per_boundary` | 18,870 | SLLs between two adjacent SLRs. |
| `sll_margin` | 0.85 | The fraction of those SLLs a plan may use. |
| `sites_per_lut` | 1.455 | Converts placed LUTs to the LUT sites the fold-degree model counts. |
| `placed_per_synthesized`, `netlist_*_scale`, `netlist_scales` | | Scales from counted netlist resources to synthesized and placed ones ([cost_model.md](cost_model.md)). |
| `placement` | | The placement model of `foldsim_sll_check.py` (fill per SLR and for the region, cut copies). |
| `kernel` | | The kernel shell's own resources beside the simulator. |
| `noc` | | The shell's memory NoC ports per SLR (`flow/v80/noc_ports.py`). |
| `uram_cascade_max` | 8 | The longest URAM cascade the flow builds. |

Where the memory enters the NoC matters. In `foldsim_v80_slr.json`'s `noc`
section all 8 HBM ports (`hbm_vnoc_00..07`) are in SLR2, SLR1 has DDR4 ports
and SLR0 none. In `foldsim_v80_asl9_slr.json`, SLR0 and SLR1 also have four
HBM ports each, tagged `MEM_SLR0_0..3` and `MEM_SLR1_0..3`.

## SLR groups

`foldsim --static --slr-groups` places the class [copies](glossary.md#copy)
in SLR groups. The pass option is `slr-groups` of `foldsim-fold-static`
(`include/foldsim/Passes.td`): "Place the classes (each copy its own) in at
most this many SLR groups, each kept whole in one SLR: the assignment within
slr-capacity with the shortest frame, then the fewest link bits between
groups."

Each group is a module instance `foldsim_slr<g>` of the simulator: its class
copies, their logic and the links read into them. Logic outside the groups is
the *simulator level*: the frame decision, the token channels' queues and the
readiness registers (`write_slr_level()` in `tools/foldsim/foldsim.py`).

```mermaid
flowchart LR
  subgraph SLR2
    G0["foldsim_slr0<br/>class copies + links read into them"]
    LV["simulator level<br/>(--slr-level)"]
  end
  subgraph SLR1
    G1["foldsim_slr1"]
  end
  subgraph SLR0
    G2["foldsim_slr2"]
  end
  G0 -- "registered link<br/>(1 host cycle)" --> G1
  G1 -- "registered link" --> G2
  LV -- "registered control" --> G0
  LV -- "registered control" --> G1
```

The diagram shows one possible plan. Group numbers do not name SLRs: group 0
can sit in SLR2.

### How a link crosses

A link between groups is taken a host cycle later. It is registered in its
producer's group and read into its consumer's, never in the producer's host
cycle (`slr-groups`, `Passes.td`). The schedule accounts for that cycle, so
the simulator stays [exact](glossary.md#exact).

`test/Driver/slr-groups.test` shows it on a chain of three leaves:

```sh
foldsim --srcs top.f --top Top --out %t/split --static --copies Leaf:3 --slr-groups --slr-count 2 --slr-assign Leaf:0,Leaf_copy1:1,Leaf_copy2:1 Leaf
```

The driver reports the plan, for example
`slr links registered: 1 of 3 links, 8 of 24 bits`.

Options that shape the crossings (each is a `foldsim` option that passes the
named `foldsim-fold-static` option; all keep the simulator's values exact):

| Option | Effect |
|---|---|
| `--slr-hop-registers` | A link between groups *k* > 1 SLRs apart is registered once per boundary, *k* host cycles. Without it, one register whose route crosses every boundary. |
| `--slr-adjacent` | No link between groups more than one SLR apart (needs a region). |
| `--slr-serialize [GLOB:]K,...` | A link carried over *K* host cycles on a *K*-th of the wires. `auto[:KMAX]` picks *K* per class. |
| `--slr-serial-receive` | Each serialized chunk lands in a register in the reader's group first. |
| `--slr-link-rams` | Links may be block or ultra RAM too, in their reader's group. |
| `--slr-group-vmem` | Each virtual memory's ring is built in its class's group. |
| `--slr-group-control` | Each class's sequencer, slot tables and their register chains are built in its group. |
| `--slr-group-own OPS` | A level register a group reads is replicated into that group with its next-value cone (up to `OPS` ops). |
| `--slr-group-home` | A level register that reads one group's outputs alone moves into that group. |
| `--slr-group-cut` | A value past `--slr-group-own`'s limit is computed two host cycles ahead and registered at both ends. |
| `--slr-group-env` | Each environment channel enters through one register stage in the level and one per group. |
| `--slr-group-reset` | The simulator's reset is registered in each group and in the level. |
| `--slr-group-local OPS` | Each group computes the level's combinational values it reads from their registers. |
| `--slr-group-ports`, `--slr-group-outputs` | Folded port bundles and unfolded outputs are built in the group that produces them. |
| `--slr-cross-select`, `--slr-cross-cofactor K` | Remove logic in front of a crossing: a select registered a host cycle ahead; a register input expanded over the few one-bit values it reads from another SLR. |
| `--advance-partials` | The frame decision's AND retimed into per-group partials. |

The full text of each option is its help string in `build_parser()`
(`tools/foldsim/foldsim.py`); `foldsim --help` fails at this release
([limitations.md](limitations.md), [driver_reference.md](driver_reference.md)).

### How groups are chosen

The driver searches assignments of copies to groups (`slr_options()` in
`tools/foldsim/foldsim.py` prices each copy). Inputs:

| Option | Meaning |
|---|---|
| `--slr-count N` | The most groups (the V80: 3). |
| `--slr-capacity` | A group's most LUT sites. Default: the V80 region's, with margin, over `--slr-count`. |
| `--slr-region JSON` | Unequal SLRs from a region file (`v80` for the bundled one): one group per SLR, each within its own SLR's capacity and assigned to that SLR by name. Replaces `--slr-count` and `--slr-capacity`. |
| `--slr-fill FRAC`, `--slr-ram-fill FRAC` | The fraction of each SLR's LUTs, and of its URAM and RAMB36, a group may fill. |
| `--slr-charge-links` | Judge each group in every resource with what it holds besides its copies: link storage, state RAMs, `--slr-level-reserve`, `--slr-vmem-charge`. |
| `--slr-glue-measured JSON` | Charge each class its share of an earlier build's group glue (`foldsim_slr_glue.py`). |
| `--slr-sites JSON` | Each copy's LUTs measured on a generated netlist instead of the estimate. |
| `--slr-sll-measured JSON` | Measured ports between the level and the classes from an earlier build. |
| `--slr-kept K` | The assignments (fewest link bits) scheduled to find the shortest frame; default 8. |
| `--slr-assign CLASS:GROUP,...` | Pin classes to groups. Copy *j* > 0 of a class is `<class>_copy<j>`. |
| `--sll-check` | Also fail on the SLR check's non-straddle refusals; groups then keep the boundary budget (`sll_per_boundary x sll_margin`) in link bits. |

### The level and the memory endpoint

`--slr-level auto|G|none` puts the simulator level and the shell environment
beside group *G* (`slr_level_group()`, `write_slr_level()` in
`tools/foldsim/foldsim.py`). `auto` takes the group of the region's SLR with
the most HBM NoC ports. Left to the placer (`none`, the default), the level
lands wherever there is room, and every control and token path may cross the
device.

`--mem-endpoint-slr SLR` pins the folded memory endpoint (`mem_fold_ep`) and
its PC demux (`mem_pcdemux`) in one SLR, beside the target model, on that
SLR's own HBM ports. `foldsim_sim.vh` then says `FOLDSIM_MEM_ENDPOINT_SLR`,
and `foldsim_flow.py cfg` binds the endpoint's 4 masters to
`MEM_<SLR>_0..3` ([flow_guide.md](flow_guide.md)). No target-memory path then
crosses an SLR.

With a region that names HBM tags, the driver also writes
`<out>/foldsim_sp.txt`: each group's HBM ports in its own SLR
(`write_slr_memory_ports()`), so that no memory traffic crosses an SLR
boundary on SLL wires.

## A class copy stays in one SLR

A copy split over an SLR boundary pays a crossing on paths that lie wholly
inside it (`tools/foldsim/flow/v80/floorplan.tcl`, header). Inside a copy, a
path between two registers is short and the schedule gives it one host cycle;
a boundary in the middle adds SLL delay that the schedule does not expect. So
the plan keeps every copy whole, and the checks report a copy that is not.

What happens when a copy does not fit an SLR depends on `--slr-policy`
(`slr_guide()` and `slr_rule()` in `tools/foldsim/foldsim.py`):

| Policy | A straddling copy | Other refusals (region fill, memories, SLLs past a boundary) |
|---|---|---|
| `guide` (default) | A warning: `GUIDE` lines name each straddling copy, its resources, the SLRs it spreads over, the projected SLLs per boundary and a suggested assignment. `foldsim_sim.sv` is kept. | fail |
| `strict` | An error. `foldsim_sim.sv` is renamed `foldsim_sim.sv.slr-refused`. Only `--allow-slr-straddle REASON` overrides it, and the reason is recorded in `<out>/SLR_STRADDLE_APPROVED` and `foldsim_sim.json`. | fail with `--sll-check`, else warn |

The cure for a copy that does not fit is in the recipe: more copies of the
class (each with fewer threads), paging, or a different state home
([state_and_memory.md](state_and_memory.md)). When none of those is enough,
split the copy at its registers (next section).

## Splitting a copy at its registers

`foldsim --static --slr-split GLOB:PARTS[:SLR,...]` splits each copy that
matches `GLOB` into `PARTS` modules, one per SLR:

1. `tools/foldsim/foldsim_slr_split.py` computes a min-cut of the copy's
   netlist with Mt-KaHyPar (`pip install mtkahypar`; `--slr-split-python`
   names the Python that has it). The cut never crosses a combinational memory
   read. Registers that only depend on themselves and the global fold
   controls (counters and their decodes) are replicated into every part.
2. The `foldsim-slr-split` pass (`lib/Transforms/SlrSplit.cpp`) applies the
   map. Each part `<prefix><module>_p<k>` is instantiated in the copy's place.
   Every value that crosses parts leaves its part from a register: a flop, a
   memory's registered read or an instance output. No register is added and
   no cycle changes (`crossing=source`, the default). With
   `crossing=txrx`, every crossing gets a send and a receive register, the
   copy is retimed around them, and its outputs come `latency` host cycles late:
   the fold must then be given the same `--split-latency`.
3. The driver assigns each part to the SLR named in order (default
   `SLR2,SLR1,SLR0`) in `<out>/foldsim_floorplan.tcl`.

`foldsim_slr_split.py` alone is an analysis: it reports the parts' resources,
the cut bits per boundary and the projected SLLs for three cut variants, and
changes nothing. The pass's tests are `test/Transforms/slr-split*.mlir`.

## The floorplan

The driver writes `<out>/foldsim_floorplan.tcl` when it makes groups or
splits. For each group it sets `USER_SLR_ASSIGNMENT` on the instance
`foldsim_slr<g>`: a group name `fs_slr<g>` (the placer picks the SLR), or the
SLR's name (`SLR<n>`) with `--slr-region`. From
`test/Driver/slr-groups.test`:

```
set c [get_cells -quiet -hierarchical foldsim_slr0]
set_property USER_SLR_ASSIGNMENT fs_slr0 $c
```

`tools/foldsim/flow/v80/floorplan.tcl` applies it to the synthesized design
before `opt_design` (from `pre_opt_hook.tcl` in the image, and from `ooc.tcl`
for an out-of-context run):

- It sources the floorplan named by `FOLDSIM_FLOORPLAN` and finds every cell
  with an `fs_*` or `SLR*` assignment.
- `USER_SLR_ASSIGNMENT` is a hint. The placer may break it when a group is
  near its SLR's capacity. With `FOLDSIM_SLR_PBLOCKS=1`, each group assigned to
  a physical SLR is also held by a hard [pblock](glossary.md#pblock) (`fs_slr_pblock`): the
  enclosing pblock's sites in that SLR, or the whole SLR. There is one pblock
  per SLR and enclosing pblock (`fs_pblock_<SLR>`), shared by every cell
  assigned there.
- It writes `floorplan.txt` (each cell, its SLR and pblock), fails if the
  floorplan matches no cell, and warns when it finds fewer copies than the
  floorplan names.

`foldsim_flow.py floorplan` adds the kernel shell's own pins to the same file
([flow_guide.md](flow_guide.md)). `foldsim_pin_copies.py <gen dir>
--assignment <sll.json | CLASS:SLR,...>` writes a floorplan that pins each
copy (`<class>_copy`) to an SLR from a given assignment, under the marker line
`# foldsim pinned copies`.

### Physical domains

`--physical-domains` emits the simulator as a tree of modules that mirrors the
class tree: a class's domain `fs_dom_<class>` holds its copies, controls,
incoming links and child domains. `--domain-pblocks` then writes
`<out>/foldsim_domain_pblocks.tcl`, and `flow/v80/domain_pblocks.tcl` gives
each SLR group's root domains their own stripes of the SLR, sized by their
measured demand. These are soft pblocks: the placer may spill a cell rather
than fail. `--domain-pblock-axis` picks row bands (`y`, the default, ordered by
where each domain's crossings go) or column stripes (`x`). `--domain-merge-lut
N` merges small classes into their parent's domain.

### Escaped cells

The floorplan assigns hierarchies. Synthesis with
`-flatten_hierarchy rebuilt` can move boundary logic across instance
boundaries, into a hierarchy that no group owns. Those cells escape the
floorplan, and the placer may put them in the wrong SLR, between a source and
its loads in another SLR.

`tools/foldsim/flow/v80/escape_pblock.tcl` (proc `fs_escape_pblock`) fixes
this after `opt_design` and before placement, with no netlist change. For each
unassigned leaf under `FS_ESCAPE_ROOT` it counts the `fs_pblock_SLR*` of its
neighbours on nets of fan-out up to 64. A leaf joins a pblock when at least a
third of its neighbours are assigned and at least two thirds of those share
that pblock. It repeats up to 8 passes, so chains of escaped cells fill in
from their assigned ends. It needs the hard pblocks of
`FOLDSIM_SLR_PBLOCKS=1`.

`flow/v80/kernel_fanout.xdc` prevents one known case at the source: it sets
`KEEP_HIERARCHY SOFT` on `foldsim_ctrl*`, so synthesis no longer moves
simulator logic into the control block.

## Checks

Run these on a generation before any Vivado run.

### foldsim_sll_check.py: fit and SLLs

`foldsim_sll_check.py <gen dir>` decides whether an existing netlist places
over the region's SLRs and how many SLLs each boundary takes, without
regenerating it (its usage text). The driver runs it after the fold when a
region is given (`--region`, default `auto`: the V80 region unless the
manifest names another part); the report is `<out>/sll/sll.txt`.

It counts each copy's resources on the generated netlist (`foldsim_sim.mlir`)
and checks, in order:

1. every copy fits whole in the `--copy-cap` SLR (default `any`) times the
   region's margin;
2. the design fits the region at the placer's fill;
3. an assignment of whole copies to the SLRs exists; where none does, the
   largest copies are left out and counted as cut;
4. each boundary's SLLs as placed: link wires, each cut copy's own cut
   (Rent's rule), and the simulator level and kernel. Past the boundary's SLLs
   is a refusal; past the budget (`sll_per_boundary x sll_margin`) or with a
   copy cut, a warning.

Exit 0 is OK or WARN, 1 a refusal, 2 an error. `--json` writes the copies'
resources, the assignment (`assignment`), the copies that fit no SLR whole
(`over`), the cut ones (`cuts`) and each SLR's capacity (`caps`).
`--vmem-engines` chooses where the virtual-memory controllers are assumed to
sit (`placer`, `nmu`, `local`, `auto`, `flat`, `slr`). With `--floorplan` it
judges a pinned floorplan.

### foldsim_locality.py: registered crossings

A design that fits can still fail routing if signals cross SLRs through
logic. `foldsim_locality.py <gen dir>` checks that every signal that leaves an
SLR leaves it from a register and enters the next SLR into a register (its
docstring). It reads the simulator level, the groups and the domains as a
graph and applies three rules:

| Rule | Finding |
|---|---|
| L1 copies | A copy larger than every SLR, or one the fit check cut: REFUSE. A copy larger than a quarter of the smallest SLR it fits: WARN. |
| L2 unregistered crossings | A pin whose combinational cone reaches a leaf in another SLR without a register at both ends: REFUSE. Copies joined by such paths must sit in one SLR; a cluster past every SLR's margin: REFUSE. |
| L3 global fanout | A level register or kernel port whose loads span SLRs with no per-region register stage: REFUSE through logic, WARN register to registered pins. |

Exit 0 is OK or WARN, 1 REFUSE, 2 error. The report is `<out>/locality.txt`.
From `test/Driver/locality-check.test`:

```sh
python3 %foldsim_tools/foldsim_locality.py %t/z --assign Leaf:SLR1,Top_model:SLR1,Leaf_copy1:SLR1,Leaf_copy2:SLR1 --slr-region %S/Inputs/slr-copy-cap/region-pin.json --out %t/l1
```

### foldsim_site_check.py: RAM columns

The per-SLR totals can pass while a memory cannot be placed. A URAM or block
RAM cascade is vertical, in consecutive sites of one RAM column that the
region owns, and on the V80 it does not cross a clock-region boundary.
`foldsim_site_check.py <gen dir> --sll <sll.txt>` packs every cascade of each
SLR into that SLR's runs of free sites, the way the legalizer must (its
docstring). It reads the region's RAM sites from the shell's `impl.xdc`
(`--xdc`) and the device map `tools/foldsim/foldsim_v80_ram_sites.json`.
`--uram-cap N` and `--bram-cap N` model a synthesis cap on cascade height.
The last line is the verdict, `site check: OK|REFUSE: ...`.

### foldsim_slr_glue.py: the groups' own logic

`foldsim_slr_glue.py <gen dir> [--region R.json] [-o glue.json]` attributes
each SLR group module's own logic (link selects, serializers, sequencers,
crossing registers, rings) to the classes placed in it. Its JSON feeds
`--slr-glue-measured` in the next generation.

## Related documents

- [flow_guide.md](flow_guide.md): where the floorplan enters the image flow.
- [timing_closure.md](timing_closure.md): what to do when an image with a
  good plan still misses timing or fails routing.
- [cost_model.md](cost_model.md): the resource model behind the checks.
- [state_and_memory.md](state_and_memory.md): virtual memories and their
  controllers, which the plan also places.
