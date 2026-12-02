# Timing closure on the V80

This document collects what the V80 images taught about meeting timing and
routing a large folded simulator. Each lesson names the flow file, option or
check that implements it. The last section says when a fix belongs in the
flow and when in the compiler.

The numbers below come from Vivado runs of the 16-SM Vortex images (routed
timing reports and route logs). They show the size of each effect; they are
not targets.

## Before you start

Three facts frame every lesson:

- **A routed image is valid only at the clock it met.** The linker
  configuration's `freqhz` (`foldsim_flow.py cfg`, from `[platform] clock_mhz`
  or `--freq`) is the clock Vivado implements against. If the routed timing
  misses it, the image must run at the clock it did meet.
- **A change to the netlist costs a new gate.** The Verilator gate of a large
  simulator runs for hours to days ([verification_guide.md](verification_guide.md)).
  A change in the flow (constraints, pblocks, directives, clock) leaves the
  netlist and its gates valid.
- **Screen before you build.** Beacon flags paths of 12 logic levels or more
  before synthesis ([beacon_integration.md](beacon_integration.md)). The SLR,
  locality, site and control-set checks run in minutes
  ([multi_slr.md](multi_slr.md), [flow_guide.md](flow_guide.md)).

## 1. Implement at a clock the placement can meet

**What happened.** An image implemented at 150 MHz (6.667 ns) had a placement
whose own estimate was WNS -3.88 ns, about 95 MHz. Vivado's timing-driven
placement and routing then spent effort on a clock it could not reach:
compaction and replication added routing demand, and three routing attempts
never went below 4,660 node overlaps. The same netlist, implemented at
100 MHz (10 ns) with the same directives, routed to 0 node overlaps.

**Lesson.** Implement at the clock the placement can meet, not at the clock
you hope for. A clock that is too fast does not just fail timing; it can make
the design fail routing.

**How.**

- Set the clock in the manifest (`[platform] clock_mhz`) or with
  `foldsim_flow.py cfg --freq` and `foldsim_flow.py ooc-xdc --freq`
  (`freq()` in `tools/foldsim/foldsim_flow.py`).
- Read the placed estimate first: a placement-only image
  (`FOLDSIM_STOP_AFTER=place`, `tools/foldsim/flow/v80/stop_after_hook.tcl`)
  writes `fs_stop_timing_summary.rpt` and `fs_stop_congestion.rpt` without
  routing.
- Run the kernel alone out of context first (`tools/foldsim/flow/v80/ooc.tcl`)
  for the kernel's own paths.

**Where it belongs.** The flow. No netlist change.

## 2. Run the image at the clock it met

A route that ends with negative slack is still a usable image at a lower
clock. Re-time the routed design at the clock it met and write the image at
that clock. Label it with that clock, and treat an image below its planned
clock as correctness-only until a clean one replaces it.

The host enforces the upper bound: `VrtTransport::init()` in
`examples/picorv32-array/host/pico_host.cpp` reads the image's timed rate
(`getMaxFrequency()`), refuses a requested clock above it, and refuses a
clock wizard setting that lands above it.

Post-route physical optimization recovers small, fan-out-driven residuals.
The native hook `tools/foldsim/flow/v80/aved/pre_synth_hook.tcl` enables
`phys_opt_design -directive AggressiveExplore` after routing; its notes record
WNS -0.034 ns without it and 0.000 ns with it on a 300 MHz design. It does not
fix large failures.

## 3. MAX_FANOUT for enables that synthesis merges

**What happened.** The compiler replicates heavily loaded registers. Vivado's
synthesis then merges equivalent registers back into one. In the 16-SM image:

- the RAM rings' read-entry registers (`<ram>_ring_uentry<k>`) of different
  rings were merged: one bit drove 24,241 [LUTRAM](glossary.md#lutram) read-address pins (-0.7 to
  -2.6 ns);
- a pass enable (`pp_pass<p>_en<k>`) was the worst path of a routed image:
  one enable's fan-out to its capture registers' clock enables;
- the vport write-beat select `s_rb` drove 453 loads into the 512-bit write
  data mux (-3.1 ns), and the vport response instance `rsp_inst` reached
  2,600+ end points.

`KEEP` and `DONT_TOUCH` do not stop the merge.

**Lesson.** Tell synthesis the fan-out bound. `MAX_FANOUT` makes Vivado
replicate after the merge.

**How.** `tools/foldsim/flow/v80/kernel_fanout.xdc` holds the constraints, as
synthesis constraints of the kernel's out-of-context run:

| Nets (regular expression) | `MAX_FANOUT` |
|---|---:|
| `.*pp_pass[0-9]+_en[0-9]+` (pass enables of `--state-in-ram-pp`) | 512 |
| `.*_ring_uentry[0-9]+...` (RAM ring read entries) | 512 |
| `.*g_vport\.vport/rsp_inst...` | 256 |
| `.*g_vport\.vport/port/s_rb...` | 64 |

512 is the compiler's own bound: `foldsim-fold-static` makes a copy of each
pass enable per 512 register bits it enables (`kPassEnableBits` in
`lib/Transforms/StaticFold.cpp`). The image flow of the target design adds this
file to the kernel's synthesis constraints; the hooks in this repository do
not add it on their own.

On the compiler side, besides the pass-enable copies,
`foldsim-replicate-controls` (`lib/Transforms/ReplicateControls.cpp`) makes
replicas of other heavily loaded registers. `--control-fanout`
bounds the slot controls' loads, `--fanout` every other register's, and
`--fanout-logic` copies the one-LUT decode with each replica. Those options
are right; synthesis undoes them, so the fix is a flow constraint.

**Where it belongs.** The flow. The compiler already makes the replicas.

## 4. Keep the control block's hierarchy, and place escaped cells

**What happened.** The kernel is synthesized with `-flatten_hierarchy
rebuilt`, which moves logic across instance boundaries. Synthesis moved the
simulator's virtual-memory room logic (a compare and an AND per controller)
into the kernel's control block `inst/ctrl`. No SLR group owns that block, so
the floorplan did not assign those cells. The placer put 97 of them in SLR0,
while their sources and loads were in SLR2: four SLR crossings in one
combinational path, -3.148 ns at 9.524 ns.

**Lesson.** The floorplan assigns hierarchies. Logic that synthesis moves out
of an assigned hierarchy escapes it.

**How.** Two files, both in `tools/foldsim/flow/v80/`:

- `kernel_fanout.xdc` sets `KEEP_HIERARCHY SOFT` on cells whose `REF_NAME`
  matches `foldsim_ctrl*`, so synthesis stops moving simulator logic into the
  control block.
- `escape_pblock.tcl` (proc `fs_escape_pblock`) runs before `place_design`. It
  puts each kernel leaf outside every `fs_pblock_SLR<n>` into the pblock most
  of its neighbours share, over up to 8 passes. It needs the hard pblocks of
  `FOLDSIM_SLR_PBLOCKS=1` ([multi_slr.md](multi_slr.md)). In the 16-SM image
  it assigned over a thousand leaves in about a minute.

**Where it belongs.** The flow. No netlist change.

## 5. Pin the shell's control path beside its NoC port

**What happened.** The [RM](glossary.md#rm)'s host-control SmartConnect
(`top_i/slash/smartconnect_0`) sits in the shell part of the dynamic region,
outside the kernel. In a full image the placer put it far from its NoC slave
unit in SLR2. The worst path of that image was one LUT and 11.8 ns of route,
-1.715 ns at 10 ns: the shell's path, not foldsim's, limited the image to
about 85 MHz. Adding the SmartConnect to `fs_pblock_SLR2` removed it from the
worst paths. A shell with a control firewall (`ctl_fw*` cells) gets the same
treatment.

**Lesson.** When the routed timing report's worst path is a shell cell far
from its fixed NoC port, pin that cell to the port's SLR.

**How.** In the implementation, before placement, add the cells to the SLR2
pblock that `floorplan.tcl` made (`add_cells_to_pblock` on
`fs_pblock_SLR2`). This repository has no script for it; the target's
implementation script does it.

Do not pin by default. The native hook's notes
(`tools/foldsim/flow/v80/aved/pre_synth_hook.tcl`) record that confining the
SmartConnects to SLR2 measured worse on a small kernel without a floorplan
(WNS -0.326 ns against -0.260 ns free). Pin only when the report shows the
path.

**Where it belongs.** The flow.

## 6. Every SLR crossing flop to flop

**What happened.** Kernel logic that crossed SLRs through logic failed
timing: a region status reached the control block unregistered across SLRs
(7.75 ns of route), and later a crossing was driven by a 36-input AND
reduction (`mem_fold_ep/idle`) and another by a RAM output
(`mem_pcdemux/s_wstrb`, 64 bits).

**Lesson.** Every signal that crosses an SLR boundary leaves a register and
enters a register, with only wire between. Check it before Vivado: an image
build should run an SLR-crossing preflight on the elaborated kernel and refuse
any crossing that is not flop to flop.

**How.** In this repository:

- `tools/foldsim/foldsim_locality.py` checks the generated simulator (rule L2:
  unregistered crossings; rule L3: global fan-out), [multi_slr.md](multi_slr.md).
- The shell modules that may sit an SLR away register their boundaries. The
  folded endpoint's response stage `shell/rtl/foldsim_mem_xrsp.sv` takes every
  record into a register beside the simulator ("the one crossing of the RSP
  stream, endpoint to here, is flop to flop"). The drain gate
  `shell/rtl/foldsim_axi_drain.sv` has a register-to-register control
  interface, and `shell/rtl/foldsim_drain_rx.sv` registers each gate's status
  on the sequencer's side.
- `foldsim_flow.py floorplan` pins the response stage `mem_fold_rsp` with the
  simulator level and the PC demux's drain gates `drain_m<k>` beside the
  demux, so the one crossing of each of those paths stays the registered one
  ([flow_guide.md](flow_guide.md)).
- The SLR group options (`--slr-group-own`, `--slr-group-env`,
  `--slr-group-reset`, `--slr-cross-select`, `--slr-cross-cofactor`, ...)
  remove logic in front of the simulator's own crossings
  ([multi_slr.md](multi_slr.md)).

The kernel-level preflight on Vivado's elaboration is part of the target's
image tooling, not of this repository.

**Where it belongs.** The compiler or the shell RTL: a crossing gets a register
in the design, not a constraint.

## 7. Routing congestion in LUTRAM- and URAM-dense regions

[URAM](glossary.md#uram) is the 288 Kb UltraRAM block.

**What happened.** The large images do not fail on logic depth. They fail
when the router cannot converge:

- A 16-SM floorplan filled its SLR2 pblock to 97 % of its slices while the
  region as a whole used 55 % of its LUTs. SLR2 also holds every HBM NoC port
  and the shell's fixed HBM read-data routes, which run down into the region
  from the top of the SLR.
- Keep-out areas inside the full SLR made it worse: they compressed the same
  logic into fewer sites, and node overlaps grew.
- A later route ended with 22,825 node overlaps (43,906 nets with routing
  errors) at a positive WNS of +0.448 ns at 10 ns: a routing failure, not a
  timing one. The placed global congestion level was 6. The hotspot was in
  SLR group 0, which the floorplan put in SLR2: the compute-slice and
  operand-collector copies, a window at 43 to 64 % LUTRAM and 50 to 84 % URAM
  use, with pin-dense CLBs.

**Lesson.** A LUTRAM- and URAM-dense group can be unroutable while its LUT
count fits. Watch the dense SLR, not the region total.

**How, in the flow (no netlist change):**

- Implement at a reachable clock (lesson 1); it was the change that made the
  first 16-SM image route.
- Try router and placer directives aimed at the case: `route_design
  -directive AlternateCLBRouting` targets pin-dense CLBs; `place_design
  -directive SSI_SpreadLogic_high` trades slack for spreading. Use
  `FOLDSIM_IMPL_STRATEGY` (`tools/foldsim/flow/v80/pre_synth_hook.tcl`) or a
  resume from the placed checkpoint. These are candidates; they are not yet
  proven on the 16-SM release image ([limitations.md](limitations.md)).
- Read `fs_stop_congestion.rpt` from a placement-only run before paying for a
  route.

**How, in the compiler (a new netlist and a new gate):**

- Count LUT-RAM control sets per SLR group before synthesis:
  `tools/foldsim/foldsim_ctrl_check.py <foldsim_sim.sv>`. Every 64-entry LUT
  RAM bank has its own write enable, a control set that uses the few CNODEs of
  its interconnect tile; too many small ones fail routing with overlaps on
  `CNODE_OUTS_*`. The check warns past 6 % and refuses past 8 % of a group's
  slices (`--warn`, `--refuse`).
- Put less in the crowded group: `--slr-fill`, `--slr-ram-fill` and
  `--slr-assign` ([multi_slr.md](multi_slr.md)).
- Move state out of LUTRAM: the state-home options put stores in block or
  ultra RAM, or in HBM ([state_and_memory.md](state_and_memory.md)).

## 8. RAM cascades and clock regions

**What happened.** Two placements failed in the placer: a 64-high URAM
cascade in SLR0, whose region columns are 24 sites high (Place 30-8312), and
four 16-high URAM cascades in SLR0, whose rows are two 12-row clock-region
halves (Place 30-8361). The per-SLR URAM totals fitted.

**Lesson.** A cascade needs consecutive free sites in one column, inside one
clock region. Totals do not show it.

**How.** `tools/foldsim/foldsim_site_check.py` packs every cascade into the
region's RAM columns before Vivado ([multi_slr.md](multi_slr.md)). The region
files cap URAM cascades (`uram_cascade_max`, 8).

**Where it belongs.** The compiler (memory shapes and cascade heights) or the
synthesis settings; check before the build either way.

## 9. Logic depth

Beacon screens every end point of the kernel before synthesis. A path of 12
levels or more is a finding to fix or to accept in writing with its reason
([beacon_integration.md](beacon_integration.md)). The 16-SM kernel's deepest
end points (13 levels) were all inside the folded memory endpoint, whose
out-of-context run closed at 5 ns; they were accepted on that evidence, and
the drain-then-reset added none.

## Flow or compiler?

| Symptom | First fix | Where |
|---|---|---|
| Placement estimate far below the target clock | Lower the implementation clock | flow: `[platform] clock_mhz`, `--freq` |
| Small negative slack after routing | Post-route `phys_opt_design`; run at the clock met | flow: `aved/pre_synth_hook.tcl` |
| One register drives thousands of pins, though the compiler replicated it | `MAX_FANOUT` | flow: `kernel_fanout.xdc` |
| A register the compiler never replicated drives thousands of pins | `--fanout`, `--control-fanout` | compiler: `foldsim-replicate-controls` |
| Simulator cells placed outside their SLR group | `KEEP_HIERARCHY SOFT`, `escape_pblock.tcl` | flow |
| A shell cell far from its fixed NoC port | pin it to that SLR's pblock | flow (target script) |
| A crossing with logic before or after it | register it | compiler or shell RTL |
| A copy that does not fit its SLR | more copies, paging, state home, `--slr-split` | compiler |
| Routing overlaps in a dense SLR | directives, then fewer control sets or less in the group | flow first, then compiler |
| A RAM cascade that does not fit a column | cascade cap, memory shape | compiler or synthesis settings |
| 12 or more logic levels | pipeline or retime the path | compiler or shell RTL |

The rule behind the table: a flow fix keeps the netlist, its Verilator gate
and its card results valid. Try it first when it can work. A compiler fix is
the real fix for a structural problem (an unregistered crossing, a copy too
large, too many control sets), and it needs a new gate before the image is
trusted ([verification_guide.md](verification_guide.md)).

## Related documents

- [flow_guide.md](flow_guide.md): the image flow and its hooks.
- [multi_slr.md](multi_slr.md): SLR groups, the floorplan and the SLR checks.
- [beacon_integration.md](beacon_integration.md): the logic-depth screen.
- [cost_model.md](cost_model.md): fit before the build.
- [results.md](results.md): the clocks the released images reached.
