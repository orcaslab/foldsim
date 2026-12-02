# Glossary

The terms the foldsim documentation uses, in alphabetical order. Each entry
says what the term means in this code base and names the file that defines
or uses it. Terms in *italics* inside an entry have their own entry.

Jump to:
[AFU](#afu) ·
[BRAM](#bram) ·
[Beacon](#beacon) ·
[Bubble](#bubble) ·
[Card H](#card-h) ·
[Class](#class) ·
[Constant-shell fold](#constant-shell-fold) ·
[Control set](#control-set) ·
[Copy](#copy) ·
[DCR](#dcr) ·
[Drain-then-reset](#drain-then-reset) ·
[Early and late outputs](#early-and-late-outputs) ·
[Environment sink](#environment-sink) ·
[EXACT](#exact) ·
[FAME-5](#fame-5) ·
[Fit gate](#fit-gate) ·
[Frame](#frame) ·
[Gate](#gate) ·
[H](#h) ·
[HBM](#hbm) ·
[Host cache](#host-cache) ·
[Host cycle](#host-cycle) ·
[II](#ii) ·
[Kernel](#kernel) ·
[Link](#link) ·
[LKG](#lkg) ·
[LUTRAM](#lutram) ·
[Manifest](#manifest) ·
[MATCH](#match) ·
[Memory endpoint](#memory-endpoint) ·
[Model](#model) ·
[Netlist](#netlist) ·
[NoC](#noc) ·
[ns per target cycle](#ns-per-target-cycle) ·
[Pass](#pass) ·
[Pblock](#pblock) ·
[Pipeline contract](#pipeline-contract) ·
[Read register](#read-register) ·
[Region](#region) ·
[RM](#rm) ·
[RP](#rp) ·
[Shell](#shell) ·
[SLASH](#slash) ·
[SLL](#sll) ·
[SLR](#slr) ·
[SLR group](#slr-group) ·
[Slot](#slot) ·
[Stall](#stall) ·
[State gap](#state-gap) ·
[State home](#state-home) ·
[Static port](#static-port) ·
[Static shell](#static-shell) ·
[Target cycle](#target-cycle) ·
[Thread](#thread) ·
[Token](#token) ·
[Token fabric](#token-fabric) ·
[URAM](#uram) ·
[V80](#v80) ·
[vmem](#vmem) ·
[vport](#vport)

---

### AFU

Accelerator functional unit: the top module of the FPGA *kernel* that holds
the simulator and its *shell*. foldsim's template is
`shell/rtl/foldsim_afu.sv.in`; `tools/foldsim/foldsim_flow.py` fills it in
for one design. See [shell.md](shell.md).

### BRAM

Block RAM: the FPGA's 36 Kbit dual-port RAM blocks. foldsim keeps the
per-instance state of a *class* in block RAM when it is too large for
*LUTRAM* and fits the *state gap* rules. The pricing is in
`tools/foldsim/foldsim_storage.py` (`bram36`). See
[state_and_memory.md](state_and_memory.md).

### Beacon

The pre-synthesis estimator foldsim uses for logic levels and area. It is a
git submodule (`third_party/beacon`) built with foldsim. Its passes
(`beacon-estimate-timing`, `beacon-estimate-area`, `beacon-map`) run inside
`foldsim-opt`. See [beacon_integration.md](beacon_integration.md).

### Bubble

A *host cycle* on which the simulator may not advance, so the static
schedule inserts an idle *slot*. The driver option is `--bubbles`
(`tools/foldsim/foldsim.py`); the shell's `FOLDSIM_REG_BUBBLE` register
(`shell/include/foldsim_regs.h`) sets it at run time. The demo gate runs with
and without bubbles. See [verification_guide.md](verification_guide.md).

### Card H

*H* measured on the FPGA card: the host-cycle counter divided by the
target-cycle counter that the control endpoint keeps
(`FOLDSIM_REG_HCYCLES_LO/HI` and `FOLDSIM_REG_TCYCLES_LO/HI` in
`shell/include/foldsim_regs.h`). It includes every stall the device memory
adds. See [results.md](results.md).

### Class

A module of the design whose instances are simulated by shared hardware. You
name classes on the `foldsim` command line or in the *manifest*. `A+B` fuses
two modules of the same parent into one class (`foldsim-fuse-models`). A
class may contain other classes. See [architecture.md](architecture.md) and
[driver_reference.md](driver_reference.md).

### Constant-shell fold

A set of options of `foldsim-fold-static` whose on-chip structures are sized
by the device and the class list, not by the number of instances: the
`csf-*` options in `include/foldsim/Passes.td` and `--vmem-fixed` in
`tools/foldsim/foldsim.py`. Helpers: `lib/Transforms/CsfMailboxes.cpp` and
`lib/Transforms/CsfReadySplit.cpp`. See [passes.md](passes.md).

### Control set

The clock enable and set/reset signals shared by a group of flip-flops or
LUT-RAM cells. A slice holds one control set, so many distinct write enables
waste slices. `tools/foldsim/foldsim_ctrl_check.py` counts a netlist's
LUT-RAM write-enable control sets per *SLR group* against a calibration
(`tools/foldsim/calibrations/ctrl-sets-*.json`). See
[cost_model.md](cost_model.md).

### Copy

One physical instance of a *class*'s logic on the FPGA. A copy simulates
several instances of the class in turn, one *thread* per instance.
`--copies` sets the number of copies per class and `--copies auto` lets
`tools/foldsim/foldsim_degree.py` choose it. See
[architecture.md](architecture.md).

### DCR

Device configuration register: the target's own configuration-register
bus. The control endpoint `shell/rtl/foldsim_ctrl.sv` drives it from the
host registers `FOLDSIM_REG_CMD_ADDR`, `FOLDSIM_REG_CMD_DATA` and
`FOLDSIM_REG_CMD` (`shell/include/foldsim_regs.h`).

### Drain-then-reset

The kernel's own safe reset, started by the host through the RST block at
0x1000–0x101F (`FOLDSIM_REG_RST_*` in `shell/include/foldsim_regs.h`, ID
word `FRST`). A gate on every AXI master (`shell/rtl/foldsim_axi_drain.sv`)
first lets its transactions finish, then the sequencer
(`shell/rtl/foldsim_afu_reset.sv`) resets the kernel and reopens the gates.
None of it uses the platform reset `ap_rst_n`. See [shell.md](shell.md) and
[v80_bringup.md](v80_bringup.md).

### Early and late outputs

An early output of a *model* depends only on its state, so it can be
computed at the producer's state *pass* and written for the next *frame*. A
late output depends on an input of the same cycle or on memory read data,
so it must be written in its own frame before its readers run. Defined in
`def FoldStatic` (`include/foldsim/Passes.td`); the `late` field in
`lib/Transforms/StaticFold.cpp`.

### Environment sink

An output of the design's top that no token of the simulator depends on,
for example a debug port. The driver option `--env-sinks`
(`tools/foldsim/foldsim.py`) names them so the simulator does not wait for
them.

### EXACT

The verdict of a target application run on a foldsim simulator: the
application passed, and its instruction count and target-cycle count equal
the unfolded RTL's (the reference) exactly. EXACT is a target-project verdict
(for Vortex: instructions and cycles of the run); foldsim's own gate prints
*MATCH*. See [verification_guide.md](verification_guide.md) and
[results.md](results.md).

### FAME-5

The FPGA-accelerated simulation technique foldsim implements: one physical
copy of a unit simulates many target instances, one per host cycle in turn,
with each instance's state kept in a memory indexed by the thread. The
threading pass is `foldsim-fame5` (`lib/Transforms/FAME5.cpp`); the static
form is `foldsim-fold-static` (`lib/Transforms/StaticFold.cpp`). See
[architecture.md](architecture.md).

### Fit gate

The check, before Vivado, that a simulator fits its *region*: resources
counted per SLR and per copy against the device, with floor, median and
upper-bound estimates. `tools/foldsim/foldsim_fit_bound.py` and
`tools/foldsim/foldsim_fitdb.py`. See [cost_model.md](cost_model.md).

### Frame

The *host cycles* that simulate one *target cycle* in a statically
scheduled simulator. A frame is *II* host cycles long; in each *slot* of it
each class copy evaluates one instance. Defined in `def FoldStatic`
(`include/foldsim/Passes.td`).

### Gate

A run that compares a folded simulator with the unfolded RTL, cycle by
cycle or by application result. foldsim's gate is
`tools/foldsim/foldsim_gate.py` (Verilator, both designs, every output on
every target cycle); the demo's is `examples/picorv32-array/gate.sh`. See
[verification_guide.md](verification_guide.md).

### H

Host cycles per target cycle, measured over a run. With no stalls H equals
*II*; memory stalls and *bubbles* make it larger. The gate prints it
(`SIM <n> cycles in <m> host cycles, H <x>` in
`tools/foldsim/foldsim_gate.py`) and `tools/foldsim/foldsim_h_check.py`
checks it against II. See also *Card H*.

### HBM

High-bandwidth memory: the stacked DRAM on the V80. The simulated design's
own memory and, for large designs, the simulator's state (*vmem*) live in
it. The shell reaches it through AXI ports on the *NoC*. See
[state_and_memory.md](state_and_memory.md).

### Host cache

A virtual-memory controller's direct-mapped, write-back cache of rows in
block RAM, sized by `CACHE_ROWS` (`shell/rtl/foldsim_vmem.sv`) and
`--vmem-cache-rows` (`tools/foldsim/foldsim.py`).

### Host cycle

One cycle of the FPGA clock that runs the simulator (the kernel clock). The
shell counts them in `FOLDSIM_REG_HCYCLES_LO/HI`
(`shell/include/foldsim_regs.h`).

### II

Initiation interval: the number of host cycles in one *frame*, fixed at
compile time by `foldsim-fold-static`. The compiler prints it
(`foldsim-fold-static: II = 6` for the demo). It is the best-case *H*. See
[architecture.md](architecture.md).

### Kernel

The user logic an FPGA platform loads and runs; on the V80 under *SLASH*,
the contents of the reconfigurable module (*RM*). For foldsim it is the
*AFU*: the simulator, its shell and the drain-then-reset.

### Link

The memory that holds a producer class's output for its readers in a
static fold, indexed by producer instance, with one bank for this frame and
one for the next. Defined in `def FoldStatic`
(`include/foldsim/Passes.td`).

### LKG

Last known good: the most recent image of a configuration that passed on the
card. A new image of the same configuration has to match or beat it before
it replaces it. It is a release practice, not a code feature; see
[CONTRIBUTING.md](../CONTRIBUTING.md).

### LUTRAM

Distributed RAM built from the FPGA's LUTs. It reads combinationally, so it
holds a class copy's per-instance registers when they are small. See
[state_and_memory.md](state_and_memory.md).

### Manifest

A TOML file that holds a design's whole recipe for `foldsim`: sources,
classes, environment sinks, memory policy and platform binding. Read by
`tools/foldsim/foldsim_manifest.py`; passed with `--manifest`. Example:
`examples/picorv32-array/pico_array.toml`. See
[driver_reference.md](driver_reference.md).

### MATCH

The verdict of `tools/foldsim/foldsim_gate.py compare`: the simulator's
outputs equal the reference RTL's on every compared target cycle
(`MATCH <n> cycles`).

### Memory endpoint

The shell module that turns a target AXI memory port into a DRAM channel
with timing: `shell/rtl/foldsim_mem.sv`, with the bank model
`shell/rtl/foldsim_mem_bank.sv` and its C++ reference
`shell/model/dram_bank_model.h`. See [shell.md](shell.md).

### Model

A module that is simulated as one unit: a class's logic cut out of its
parent, or a parent's own logic around its classes. `foldsim-extract-models`
(`lib/Transforms/ExtractModels.cpp`) makes them; the parent's model is
named `<module>_model`.

### Netlist

A parent module cut down to instances of models, marked with the attribute
`foldsim.netlist`. Produced by `foldsim-extract-models`; consumed by
`foldsim-compose` and `foldsim-fold-static`.

### NoC

Network on chip: the Versal device's hardened interconnect. On the V80 the
kernel reaches HBM and the host reaches the kernel's registers through it.
`tools/foldsim/flow/v80/noc_ports.py` binds kernel ports to NoC paths the
shell already has.

### ns per target cycle

Simulation speed: 1,000 × H / f, with f the kernel clock in MHz. It is the
wall-clock time the FPGA spends on one target cycle. Lower is faster. See
[results.md](results.md).

### Pass

One evaluation of an instance by its class copy in a frame. The state pass
writes the instance's next state; a ready pass writes only the outputs that
depend on the same cycle's inputs. Defined in `def FoldStatic`
(`include/foldsim/Passes.td`).

### Pblock

A Vivado placement constraint that keeps a set of cells inside a rectangle
of the device. foldsim's V80 flow makes one per *SLR group*
(`tools/foldsim/flow/v80/floorplan.tcl`, `domain_pblocks.tcl`). See
[multi_slr.md](multi_slr.md).

### Pipeline contract

The attributes that tell foldsim a black box is a fixed-latency pipeline
(`black_box`, `fixed_latency`, `clock`, `clock_enable`, `data_in`,
`data_out`, `tie`, `pure_pipeline`), defined in
`lib/Transforms/Pipelines.h`. Such a black box is simulated by one
unthreaded instance of itself. See [porting_a_design.md](porting_a_design.md).

### Read register

The register a class copy loads an instance's state or link value into at
the instance's *slot*. Every input of a copy is a read register. Defined in
`def FoldStatic` (`include/foldsim/Passes.td`).

### Region

The part of the FPGA the kernel may use: on the V80 under *SLASH*, the
dynamic region of the shell, per SLR. Its resources are listed in
`tools/foldsim/foldsim_v80_slr.json` and `foldsim_v80_asl9_slr.json`
(`--slr-region v80`).

### RM

Reconfigurable module: the design loaded into a reconfigurable partition by
partial reconfiguration. On the V80 the foldsim kernel is the RM of the
SLASH shell.

### RP

Reconfigurable partition: the area of the device that partial
reconfiguration rewrites. The *RM* lives in it; the *static shell* is
outside it.

### Shell

Two meanings, kept apart in these docs:
- **foldsim's kernel shell**, `shell/rtl`: the control endpoint, memory
  endpoints, token plumbing, virtual-memory controllers and the
  drain-then-reset around a simulator. See [shell.md](shell.md).
- **The platform shell**, SLASH on the V80: the static design that
  connects the kernel to PCIe, the NoC and HBM. See *Static shell*.

### SLASH

The V80 platform foldsim images run on: a static shell, a linker that
builds kernel images against it, a daemon (`vrtd`) and a host library
(`libvrt`). It lives outside this repository. See
[v80_bringup.md](v80_bringup.md).

### SLL

Super long line: a wire between two adjacent *SLRs*. Their number per
boundary is fixed, so the signals a fold sends across SLRs must fit the
budget. `tools/foldsim/foldsim_sll_check.py` counts them. See
[multi_slr.md](multi_slr.md).

### SLR

Super logic region: one die of a multi-die FPGA. The V80 has three, SLR0 to
SLR2, with 18,870 SLLs at each boundary; the SLASH static region owns most of
SLR0 (`about` in `tools/foldsim/foldsim_v80_slr.json`). Crossing between SLRs
costs delay and SLLs. See [multi_slr.md](multi_slr.md).

### SLR group

A module `foldsim_slr<g>` that holds the class copies and links the
compiler assigned to one SLR, so the floorplan can keep it whole
(`slr-groups` in `include/foldsim/Passes.td`; `write_slr_level()` in
`tools/foldsim/foldsim.py` writes the logic outside the groups).

### Slot

One host cycle of a *frame*, in which a class copy evaluates one instance.
The order of slots is fixed at compile time; `lib/Transforms/SlotSequencer.cpp`
builds the counters that drive them.

### Stall

A host cycle on which a channel's valid or ready is held low by the
environment: memory not answering, or the gate test bench's random
`+stall=<percent>`. Stalls make *H* larger than *II* but must not change the
result.

### State gap

The host cycles between an instance's state read and its write in a class
copy. Block or ultra RAM can hold register state only with a gap of at least
`BLOCK_STATE_GAP` (`tools/foldsim/foldsim_storage.py`).

### State home

Where a class's per-instance state lives: flip-flops, LUTRAM, block RAM,
ultra RAM, or HBM through *vmem*. `--state auto` chooses it per class, and
`--state-home {any,onchip,hybrid}` limits the choice
(`tools/foldsim/foldsim.py`, `tools/foldsim/foldsim_degree.py`). See
[state_and_memory.md](state_and_memory.md).

### Static port

A simulator memory port bound to one AXI master that carries the requests
the schedule placed on it, in issue order: `shell/rtl/foldsim_vport.sv`.
Also called a *vport*.

### Static shell

The part of the platform design that partial reconfiguration does not
change: on the V80, SLASH's PCIe, NoC, HBM and management logic. Changing it
means writing a new flash image to the card. See
[limitations.md](limitations.md).

### Target cycle

One clock cycle of the simulated design. The shell counts them in
`FOLDSIM_REG_TCYCLES_LO/HI` (`shell/include/foldsim_regs.h`).

### Thread

One instance of a class as its copy sees it: the copy's state memories have
one entry per thread, and the copy runs each thread in turn
(`threads` in `def FAME5`, `include/foldsim/Passes.td`).

### Token

One target cycle's value on a channel between models, with valid and ready
handshakes, so a model can run ahead or wait without losing cycles. Defined
in `def Compose` and `def FAME5` (`include/foldsim/Passes.td`).

### Token fabric

The set of token channels `foldsim-compose` builds between threaded models
(`lib/Transforms/Compose.cpp`): two slots per producer thread and a
counter per reader. A statically scheduled simulator replaces most of it by
*links*. See [architecture.md](architecture.md).

### URAM

Ultra RAM: the 288 Kbit RAM blocks of UltraScale+ and Versal devices.
foldsim uses them for large per-instance state and links, with one copy per
read port where needed (`splitUltraReadPorts` in
`lib/Transforms/StaticFold.cpp`).

### V80

The AMD Alveo V80 card (a Versal HBM device) that foldsim's FPGA images
run on, under *SLASH*. Its platform descriptor is
`tools/foldsim/flow/platform/platforms/v80.toml`. See
[v80_bringup.md](v80_bringup.md).

### vmem

Virtual memory: simulator state kept in HBM instead of on chip, reached
through virtual-memory controllers in the shell (`shell/rtl/foldsim_vmem.sv`
and the `foldsim_vmem_*` modules). See
[state_and_memory.md](state_and_memory.md).

### vport

See *Static port*. The controller is `shell/rtl/foldsim_vport.sv`, with
`foldsim_vport_ctl.sv` and `foldsim_vport_mux.sv`.
