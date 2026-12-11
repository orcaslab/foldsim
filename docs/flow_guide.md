# Flow guide: from a design to an FPGA image

This guide follows a design from its [manifest](glossary.md#manifest) to an
image for the AMD Alveo [V80](glossary.md#v80). [cards.md](cards.md) says which
steps are the same on other cards and walks through an XRT card (U55C). It names the script behind each
step and the checks to run before Vivado is started.

Read [getting_started.md](getting_started.md) first: it builds foldsim and runs
the Verilator demo. This guide assumes a design that already folds and passes
its Verilator [gate](glossary.md#gate) ([verification_guide.md](verification_guide.md)).

## What the flow is

foldsim splits an image flow in two:

- **The design-independent steps** live in this repository:
  `tools/foldsim/foldsim_flow.py` and the scripts under `tools/foldsim/flow/`.
  They write the [kernel](glossary.md#kernel)'s headers, its top module, its
  source list, the linker configuration and the floorplan.
- **The design's own steps** stay with the design: generating its sources, its
  target wrapper and its image Makefile. The module docstring of
  `tools/foldsim/foldsim_flow.py` says so: "The design's own steps (generating
  its sources ...; its target wrapper, the AXI adapter binding) stay the
  design's." Vortex's glue, for example, is in its own repository (see the
  root `README.md`, section "The shell").

The linker that turns the packaged kernel into a V80 image is the
[SLASH](glossary.md#slash) linker (`slashkit`). It is not part of this
repository. foldsim gives it a configuration file and Tcl hooks.

```mermaid
flowchart TD
  M["manifest (TOML)<br/>+ RTL sources"] --> L["foldsim_flow.py lift<br/>(optional: interface-port units)"]
  L --> G["foldsim --manifest<br/>gen/: foldsim_sim.sv, .vh, .json,<br/>foldsim_floorplan.tcl, schedule.txt"]
  M --> G
  G --> C["checks before Vivado<br/>SLL / locality / site / fit / Beacon / Verilator gate"]
  C --> KV["foldsim_flow.py kernel-vh<br/>foldsim_kernel.vh"]
  C --> AF["foldsim_flow.py afu<br/>foldsim_afu.sv"]
  KV --> KS["foldsim_flow.py kernel-srcs<br/>kernel_srcs.f"]
  AF --> KS
  PF["flow/v80/portfold_gen.sh<br/>(folded memory ports only)"] --> KS
  KS --> PK["flow/v80/package_ip.tcl<br/>(+ ooc-xdc clock)"]
  G --> FP["foldsim_flow.py floorplan"]
  M --> CFG["foldsim_flow.py cfg<br/>linker config"]
  PK --> LK["SLASH linker (slashkit)<br/>+ flow/v80/pre_synth_hook.tcl"]
  CFG --> LK
  FP --> LK
  LK --> IMG["image (.vbin)"]
```

## Inputs: the manifest

A target manifest is one TOML file that holds a design's whole recipe:
its RTL, its [classes](glossary.md#class), its memory policy and its platform
binding (`tools/foldsim/foldsim_manifest.py`, module docstring). Most keys are
options of the `foldsim` driver ([driver_reference.md](driver_reference.md)).
A few keys belong to the flow, and the driver ignores them: the set
`FLOW_KEYS` and the sections `FLOW_SECTIONS` (`[flow]`, `[lift]`) in
`tools/foldsim/foldsim_manifest.py`.

The example `examples/picorv32-array/pico_v80.toml` is a complete V80
manifest: four PicoRV32 tiles behind the kernel's control endpoint and one idle
AXI4 memory port.

The `[platform]` keys that `foldsim_flow.py` reads. The `hbm_*` keys are the
direct-HBM lane flow's: a foldsim built without `-DFOLDSIM_HBM_LANES=ON` (the
default) refuses each by name. Turn it on for heavy HBM load (2.1x on design H
at 16 leaves), not for light load (about 11 % slower), and on the V80 only
with the asl12 shell
([hbm_bandwidth.md](hbm_bandwidth.md#lanes-one-controller-over-several-channels)).

| Key | Read by | Meaning |
|---|---|---|
| `mem_ports` | `mem_ports()` | The kernel's memory ports: 1, 2, 4, 8, 16 or 32. Any other value is an error. |
| `mem_id_width` | `kernel_vh()` | AXI ID width of the target's memory ports. Required by `kernel-vh`. |
| `mem_channel_shift` | `kernel_vh()` | Channel shift of the memory ports (default 0), written as `FOLDSIM_MEM_CH_SHIFT`. |
| `axi_spec` | `kernel_vh()` | The memory endpoint's AXI speculation depth, written as `FOLDSIM_MEM_SPEC`. Looked up in `[platform]`, then `[options]`, then `[memory]`. |
| `hbm_direct` | `vports()` | A list of HBM channels (0 to 63, distinct), one per static port of the simulator (`FOLDSIM_VPORTS` in `foldsim_sim.vh`). Without it the static ports share the virtual-memory masters. |
| `hbm_vmem` | `vmem_lanes()` | A list of HBM channels (0 to 63, distinct, none of `hbm_direct`'s) free for the virtual memories' controllers. Each `foldsim_vport_ctl` controller (`--vmem-controller vport` with `--vmem-group`: a pool or a memory alone) then stripes its rows over its own direct masters, its *lanes*, in place of its `m_axi_mem` master. Without it, nothing changes. |
| `hbm_mhz` | `vmem_lanes()` | The HBM ports' clock in MHz for the lane count (default 250, the asl12 static region's clock). |
| `hbm_clock` | `hbm_kclk()` | `"static"` (default): direct masters 256 bits wide in `hbm_clk`, bound `:DIRECT`. `"kernel"`: 256 bits in `ap_clk`, bound as any kernel master; the linker's SmartConnect crosses the clock only, not the width (`FOLDSIM_HBM_KCLK`). Use `"kernel"` with a SLASH linker that cannot bind `:DIRECT`; its root SmartConnects are 256 bits on both sides (a 512-bit master hangs the port), and `cfg()` also asks for its clock-converter root (`hbm_port_root=cdc`). A lane then moves half a 512-bit beat a kernel cycle. |
| `hbm_vmem_lanes` | `vmem_lanes()` | At most this many lanes a controller (default: a lane per 512-bit beat of its row). |
| `hbm_kernel_width` | `hbm_kernel_width()` | With `hbm_clock = "kernel"`: the direct masters' width. `256` (default): for an interconnect that converts the clock only, as the SLASH linker's root SmartConnect. `512`: for one that converts the width too, as an XRT card's HBM switch. The masters are then 512 bits in `ap_clk` with no crossing logic (`FOLDSIM_HBM_KCLK_512`), a lane moves a whole beat a kernel cycle, and the round trip is shorter. Refused with `hbm_clock = "static"`. |
| `hbm_vmem_windows` | `hbm_vmem_windows()` | `true` for an XRT card: every lane's region at 0, moved into its own bank by its window, which the host sets ([hbm_bandwidth.md](hbm_bandwidth.md#lanes-one-controller-over-several-channels)). Needs `hbm_clock = "kernel"`. Default `false`: the V80's apertures. |
| `mem_read_ids` | `mem_read_ids()` | The read ids a virtual memory's controller takes in turn at most (`FOLDSIM_MEM_READ_IDS`, the default of the kernel's `C_M_AXI_MEM_READ_IDS`). `1` for single-thread ports into memory, such as the U55C's. Default 0: all of the id width's. |
| `axi_cache`, `axi_prot` | `axi_attrs()` | Integers (0..15, 0..7), given together. Every device-memory master then also drives its memory attributes `m_axi_mem_<i>_{aw,ar}cache` and `_{aw,ar}prot`, constant (`FOLDSIM_AXI_ATTRS`), for a platform whose ports take them from the kernel. The KV260 ([cards.md](cards.md#a-zynq-soc-kv260)): `axi_cache = 3` (normal non-cacheable bufferable), `axi_prot = 2` (non-secure; a Zynq UltraScale+ PS port reads a transaction without AxPROT as secure). Default: no such ports, as an XRT or SLASH kernel's. |
| `mem_window_stride`, `mem_window_first` | `mem_windows()` | Bytes, 4 KiB aligned, default 0. The region masters' windows when the kernel is configured: region master *j* starts at `mem_window_first` + *j* · `mem_window_stride`, so each virtual-memory master works in memory of its own (1 GiB apart on the V80: an HBM pseudo-channel each) under a host that never writes the windows. A master with a controller that does not answer every never-written row on chip keeps window 0; refused when none can have one ([hbm_bandwidth.md](hbm_bandwidth.md#default-windows-one-pseudo-channel-per-master-without-the-host)). |
| `clock_mhz` | `freq()` | The kernel clock in MHz. `--freq` on the command line overrides it. |
| `device` | `cfg()` | The FPGA part. Default `DEVICE = 'xcv80-lsva4737-2MHP-e-S'`. |
| `control` | `binding()` | The table that binds the control endpoint's roles to target ports (below). |

The keys `kernel`, `adapter`, `vmem_masters` and `vmem_cache_rows_kernel` are
also flow keys (`FLOW_KEYS`). `foldsim_flow.py` does not read them from the
manifest; a design's Makefile reads them with
`foldsim_manifest.py get <manifest> <section>.<key>`. The number of
virtual-memory masters reaches `foldsim_flow.py` as `--vmem-masters`.

### The control binding

`[platform.control]` names the target ports that the kernel's control endpoint
(`shell/rtl/foldsim_ctrl.sv`) drives and reads. The roles are the list `ROLES`
in `tools/foldsim/foldsim_flow.py`:

| Role | Endpoint port | Direction |
|---|---|---|
| `reset` | `reset` | endpoint drives |
| `csr_req.valid`, `.rw`, `.addr`, `.data` | `dcr_req_valid`, `dcr_req_rw`, `dcr_req_addr`, `dcr_req_data` | endpoint drives |
| `start` | `start` | endpoint drives |
| `csr_rsp.valid`, `.data` | `dcr_rsp_valid`, `dcr_rsp_data` | endpoint reads |
| `busy` | `busy` | endpoint reads |

Rules, from `binding()` and `afu()`:

- A value is a target port name. A leading `!` binds an active-low port; only
  one-bit roles may be active low.
- A role left out is tied off: a sink for what the endpoint drives, a constant
  0 token for what it reads.
- `csr_addr_width` (default 12) and `csr_data_width` (default 32) set the
  widths. Each bound port must exist in `foldsim_sim.json` with that width.
- At least one role must be bound.
- Without `[platform.control]` (no manifest), each role binds the target port
  of its endpoint port's name where `foldsim_sim.json` has one, and the CSR
  widths are those ports' widths (`control()`).

The section in `pico_v80.toml`:

```toml
[platform.control]
reset = "rst"
start = "go"
busy = "running"
csr_addr_width = 12
csr_data_width = 32
csr_req = { valid = "host_req_valid", rw = "host_req_write", addr = "host_req_addr", data = "host_req_data" }
csr_rsp = { valid = "host_rsp_valid", data = "host_rsp_data" }
```

## The steps

`foldsim_flow.py` has one sub-command per step. Its usage, from the module
docstring of `tools/foldsim/foldsim_flow.py`:

```
foldsim_flow.py lift --manifest <m> --srcs <srcs.f> --out <dir> [--python <pyslang python>]
foldsim_flow.py kernel-vh --manifest <m> --gen <gen dir> [--cache-rows N] [--vmem-masters N]
foldsim_flow.py afu --manifest <m> --gen <gen dir> [-o <foldsim_afu.sv>]
foldsim_flow.py kernel-srcs --gen <gen dir> [--rtl-dir D] [--threaded D] [--afu F] [-o <kernel_srcs.f>]
foldsim_flow.py cfg --manifest <m> --gen <gen dir> [--freq MHz] [--vmem-masters N] [-o <config.cfg>]
foldsim_flow.py ooc-xdc --manifest <m> [--freq MHz]
```

`main()` also accepts `floorplan` (described below). Any manifest value can be
overridden with `--set SEC.KEY=JSON`, for example `--set platform.mem_ports=4`.
`python3 foldsim_flow.py --help` lists the options.

### 1. lift (optional)

`lift()` runs `tools/foldsim/flow/lift_boundaries.py` on the design's sources
with the units listed in `[lift] units`. Each unit gets a plain-port boundary,
so that a module with SystemVerilog interface ports can be a class. A unit the
configuration has no instance of (a tensor unit, an L2 cache the build leaves
out) is skipped with a note on stderr, as a class with no instance is: one
manifest serves every configuration of the design. It writes
`<out>/srcs.f`, the driver's source list. It needs a Python with `pyslang`
(`--python`).

### 2. Generate the simulator

`foldsim --manifest <design.toml> --out <gen>` builds the simulator
([driver_reference.md](driver_reference.md)). The flow reads these outputs of
the generation directory:

| File | Used by |
|---|---|
| `foldsim_sim.sv` | the kernel source list |
| `foldsim_sim.vh` | `kernel-vh`, `kernel-srcs`, `cfg`, `floorplan` (the `` `define`` lines: `FOLDSIM_PORTS`, `FOLDSIM_VPORTS`, `FOLDSIM_VMEM_COUNT`, `FOLDSIM_VENGINES`, `FOLDSIM_MEM_ENDPOINT_SLR`, ...) |
| `foldsim_sim.json` | `afu` (port names and widths) |
| `foldsim_floorplan.tcl` | `floorplan`, and the implementation's `pre_opt_hook.tcl` (written with `--slr-groups`, [multi_slr.md](multi_slr.md)) |

### 3. kernel-vh: the kernel header

`kernel_vh()` writes `foldsim_kernel.vh`, which `shell/rtl/foldsim_afu.sv.in`
includes. It holds:

- `FOLDSIM_MEM_PORTS`, `FOLDSIM_MEM_CH_SHIFT`, `FOLDSIM_MEM_ID_W`;
- `FOLDSIM_MEM_MASTERS`: the memory ports' own device-memory masters, one per
  port, or one in all when the simulator folds its ports (`FOLDSIM_PORTS`);
- `FOLDSIM_MEM_REPEAT0..3(f,s)`: macros that list the masters, 8 per line
  (Verilator accepts at most 40,000 tokens on a line);
- `FOLDSIM_MEM_SPEC` when `axi_spec` is set;
- with `mem_window_stride` or `mem_window_first`: `FOLDSIM_MEM_WINDOW_FIRST`
  and `FOLDSIM_MEM_WINDOW_STRIDE`, the region masters' default windows, and
  `FOLDSIM_MEM_WINDOW_MASTERS` (a bit per region master) when some keep
  window 0;
- with `hbm_direct`: `FOLDSIM_VPORT_DIRECT`, each static port's HBM channel
  (`FOLDSIM_VPORT<p>_HBM`) and aperture address (`FOLDSIM_VPORT<p>_ADDR`);
- with `hbm_vmem`: `FOLDSIM_VMEM_DIRECT`, each controller's lane count and lane
  apertures (`FOLDSIM_VMEM_G<g>_LANES`, `FOLDSIM_VMEM_G<g>_LANE_BASES`, lane *l*
  at bits *l*·64), `FOLDSIM_HBM_MASTERS`, `FOLDSIM_HBM_MHZ`, and
  `FOLDSIM_HBM_KCLK` for `hbm_clock = "kernel"`;
- then the virtual memories' part, printed by `flow/v80/vmem_ports.py`
  (below).

A static port's aperture is `HBM_BASE` (0x40_0000_0000) plus the pseudo-channel
pair's GiB plus 512 MiB for an odd channel (`kernel_vh()`). A port whose region
does not fit its 512 MiB is refused (`vports()`).

**Lanes.** `vmem_lanes()` chooses each controller's lane count from
`foldsim_sim.json` (`vmem_groups`: `load_members`, each member's requests a
frame and 512-bit beats a request). Beat *j* of a request on row *r* goes to
lane (*j* + *r*) mod *N* (the row's rotation, `foldsim_vport_ctl`
`LANE_ROTATE`), so a lane carries *b*/*N* beats of a request on average,
and narrow requests spread over the lanes instead of all starting on lane 0. A lane
moves `rate` = min(1, 256 · `hbm_mhz` / (512 · kernel MHz)) beats a host cycle
(0.5 with `hbm_clock = "kernel"`),
and a controller takes one request a host cycle. A controller's host cycles a
frame are the larger of its requests and a lane's beats over `rate`.
Every controller gets one lane, the busiest first; the rest go to the busiest
controller while more lanes shorten it; channels still spare then go where
more lanes shorten a request's fullest lane (ceil(*b*/*N*) beats, its answer's
latency). Channels go even first, then odd.
`kernel-vh` writes the choice to `foldsim_vmem_lanes.json` in the gen directory,
and `cfg` reuses it, so both agree even at different `--freq`.

### 4. afu: the kernel top

`afu()` fills the template `shell/rtl/foldsim_afu.sv.in` with the control
binding: it replaces `@CSR_ADDR_W@`, `@CSR_DATA_W@`, `@CONTROL_CHANNELS@`,
`@CONTROL_SIM@` and `@CONTROL_CTRL@`, and fails if a marker is left. The
result is `foldsim_afu.sv`, the module `foldsim_afu`. [shell.md](shell.md)
describes what is inside it.

### 5. kernel-srcs: the source list

`kernel_srcs()` writes the kernel's source list: include directories, the
simulator, the shell files in `KERNEL_FILES`, then the files the simulator
needs:

| Condition (in `foldsim_sim.vh`) | Files added |
|---|---|
| `FOLDSIM_PORTS` (folded memory ports) | `foldsim_mem_threaded.sv` (from `--threaded`), `foldsim_mem_fold.sv`, `foldsim_vmem_rfifo.sv`, `foldsim_mem_pcdemux.sv`, and `foldsim_mem_xrsp.sv` when present |
| `FOLDSIM_VPORTS` or `FOLDSIM_VMEM_VPORT` | `foldsim_vport.sv`, plus `foldsim_vport_ctl.sv` for `FOLDSIM_VMEM_VPORT` |
| `FOLDSIM_VENGINES` | `foldsim_vmem_engine.sv` |
| always, when the shell has them | `foldsim_axi_drain.sv`, `foldsim_drain_rx.sv`, `foldsim_afu_reset.sv` (the [drain-then-reset](glossary.md#drain-then-reset)) |

`foldsim_ctrl.sv` and the generated top come last. The shell directory is
`--rtl-dir`, or `rtl/kernel` beside the tools (`RTL_DIRS`).

### 6. portfold_gen.sh: the threaded memory endpoint

A simulator that folds its memory ports needs the memory endpoint
(`shell/rtl/foldsim_mem.sv` with its DRAM bank model) threaded once per port.
`tools/foldsim/flow/v80/portfold_gen.sh <out dir> <threads> [ID_W DATA_W CH_SHIFT SPEC]`
builds it: `circt-verilog`, `circt-opt` (flatten), `foldsim-opt`
`foldsim-fame5{threads, thread-index, clock-enable}`, then `firtool`. It writes
`<out>/foldsim_mem_threaded.sv` and `<out>/REV` (the tool revisions and
commands). Run it once into a frozen directory; the kernel build reads that
directory and never runs the compiler. It needs `CIRCT_BIN` and `FOLDSIM_OPT`.
`RAM_HINTS` sets a `ram_style` on named memories; `FAME5_OPTS` adds
`foldsim-fame5` options.

### 7. floorplan

`floorplan()` takes the generation's `foldsim_floorplan.tcl` and adds the
kernel shell's own pins:

- the folded endpoint's response stage (`mem_fold_rsp`, in shells with
  `foldsim_mem_xrsp.sv`) in the SLR of the simulator level, when the
  generation pins the level (`--slr-level`);
- the drain gates of the PC demux's masters (`drain_m<k>`) beside the demux.

Both keep the one SLR crossing of those paths flop to flop. Each pin is
written once. [multi_slr.md](multi_slr.md) explains the floorplan itself.

### 8. Package the kernel

`tools/foldsim/flow/v80/package_ip.tcl` packages `foldsim_afu` as an IP-XACT
component for the linker:

```
vivado -mode batch -source package_ip.tcl -tclargs <krnl_name> <vcs_file> <build_dir> <part> [no-vendor-ip] [ooc-xdc=<file>]
```

(usage text from the script). `<vcs_file>` is a source list in the
`kernel-srcs` format. `no-vendor-ip` skips the Xilinx floating-point cores for
a kernel that instantiates none; otherwise `TOOL_DIR`'s `xilinx_ip_gen.tcl`
generates them. `ooc-xdc=<file>` gives the kernel's out-of-context synthesis
its clock; `foldsim_flow.py ooc-xdc` writes that file (one `create_clock` on
`ap_clk` at the kernel period). Without it the IP is synthesized
unconstrained.

### 9. cfg: the linker configuration

`cfg()` calls `flow/platform/gen_platform.py --flow=aved --emit=cfg` and
returns a SLASH linker configuration (`emit_cfg()` in `gen_platform.py`):

- `shell=compute`;
- `nk=foldsim_afu:1:foldsim_afu_0`;
- one `sp=foldsim_afu_0.m_axi_mem_<i>:MEM` line per device-memory master
  (the count comes from `vmem_ports.py --masters`);
- with `hbm_direct`: one `sp=...m_axi_hbm_<i>:HBM<k>:DIRECT` line per static
  port and `clk=...hbm_clk:STATIC`;
- with `hbm_vmem`: one `sp=...m_axi_hbm_<i>:HBM<k>` line per lane, with
  `:DIRECT` and the `hbm_clk` line only for `hbm_clock = "static"`;
- with `hbm_vmem` and `hbm_clock = "kernel"`: `[user_region]`
  `hbm_port_root=cdc`, the SLASH linker's clock converter (async FIFOs)
  rather than a root SmartConnect on each single-master HBM port: a shorter
  round trip that closes timing at the port's clock without register slices
  (a linker without the option ignores the key);
- `[clock]` with `freqhz=<MHz x 1,000,000>`.

When the simulator pins its folded memory endpoint to an SLR
(`FOLDSIM_MEM_ENDPOINT_SLR`) and the ports have 4 masters, `cfg()` rewrites
master *k* to `MEM_<SLR>_<k>`, that SLR's own HBM port.

`freqhz` is the clock the image is implemented and run at. Pick a clock the
placement can meet ([timing_closure.md](timing_closure.md)).

### 10. Link and implement

The SLASH linker builds the image. foldsim attaches its hooks through
`--pre-synth-tcls` (`tools/foldsim/flow/v80/pre_synth_hook.tcl`):

- It sources the native pre-synthesis hook (`flow/v80/aved/pre_synth_hook.tcl`),
  which enables post-route `phys_opt_design -directive AggressiveExplore`
  and, after it, `route_design -finalize` (`flow/v80/aved/post_route_finalize.tcl`).
  Routing and that optimisation can leave LUT-RAM address pins with an implicit
  hold-fix annotation that bitgen's DRC refuses (IMUX-1). The finalize step
  sets it, and changes nothing otherwise. Timing and run-time comparisons with
  images built before it should note the change.
- It turns on global retiming for the kernel's synthesis runs.
- With `FOLDSIM_FLOORPLAN` set, it attaches `flow/v80/pre_opt_hook.tcl` to
  `impl_1` before `opt_design`. That hook sources `flow/v80/floorplan.tcl`
  and fails if `FOLDSIM_FLOORPLAN` is missing in the run.

Environment variables the hooks read:

| Variable | Read by | Effect |
|---|---|---|
| `FOLDSIM_FLOORPLAN` | `pre_synth_hook.tcl`, `pre_opt_hook.tcl`, `floorplan.tcl` | The floorplan Tcl to apply before `opt_design`. |
| `FOLDSIM_SLR_PBLOCKS` | `floorplan.tcl` | `1`: hold each SLR-assigned group in a hard pblock (`fs_pblock_<SLR>`). |
| `FOLDSIM_DOMAIN_PBLOCKS` | `domain_pblocks.tcl` | Data for physical-domain pblocks when the file is run alone. |
| `FOLDSIM_IMPL_STRATEGY` | `pre_synth_hook.tcl` | Replaces the shell's implementation strategy. |
| `FOLDSIM_STOP_AFTER` | `pre_synth_hook.tcl`, `stop_after_hook.tcl` | `place` or `phys_opt`: stop after that step, write its checkpoint and `fs_stop_*.rpt`. |
| `FOLDSIM_AFU_SYNTH_PRE` | `pre_synth_hook.tcl` | A Tcl file sourced before the kernel's `synth_design` (for example to cap its threads). |
| `FOLDSIM_AFU_FLATTEN` | `pre_synth_hook.tcl` | Overrides the kernel synthesis' `-flatten_hierarchy` (off unless set). |
| `FS_ESCAPE_ROOT` | `escape_pblock.tcl` | The kernel instance whose escaped leaves are placed (default `top_i/slash/foldsim_afu_0/inst`). |

Two more files serve timing closure and are added by a design's image flow,
not by the hooks: `flow/v80/kernel_fanout.xdc` (synthesis constraints of the
kernel) and `flow/v80/escape_pblock.tcl` (a `place_design` pre-step).
[timing_closure.md](timing_closure.md) says when to use them.

## Platform descriptors

`tools/foldsim/flow/platform/platforms/*.toml` hold one card each: `u200`,
`u250`, `u280`, `u50`, `u55c`, `v80`, `vck5000`, `versal` and `zynquplus`.
`gen_platform.py` resolves a card and emits a make fragment, a linker
configuration or other artifacts (its module docstring). The script and the
descriptors are shared with the Vortex project; `gen_config.py` holds the
small TOML reader they use (`TinyTOML`).

`foldsim_flow.py cfg` always calls `gen_platform.py --flow=aved`, and
`emit_cfg()` refuses a card of the `xrt` flow. An XRT card (the U55C) is
linked with `gen_platform.py --emit xrt-link` instead: see
[cards.md](cards.md) for that flow. The V80 descriptor (`platforms/v80.toml`) records:

| Section | Facts |
|---|---|
| `[card]` | flow `aved`, family `versal`, part `xcv80-lsva4737-2MHP-e-S` |
| `[memory]` | one merged master, base `0x4000000000`, tag `MEM` (a 32 GB window through the HBM NoC) |
| `[host]` | tag `HBM8`; tag `HOST` refused: reads through the QDMA slave bridge never complete on the compute shell |
| `[control]` | `axil_block_bytes = 16`: a 16-byte AXI-Lite block answers only if all four words decode |
| `[clock]` | `kernel_mhz = 300` (the descriptor's default; `foldsim_flow.py cfg` passes its own `--kernel-mhz`) |

## The V80 flow files

| File | Role |
|---|---|
| `flow/v80/pre_synth_hook.tcl` | Attaches the hooks and run properties (above). |
| `flow/v80/pre_opt_hook.tcl` | Before `opt_design`: the native pre-opt hook, then `floorplan.tcl`. |
| `flow/v80/aved/pre_synth_hook.tcl`, `aved/pre_opt_hook.tcl` | The native flow's hooks: post-route `phys_opt_design -directive AggressiveExplore`, a hierarchical utilization report. |
| `flow/v80/floorplan.tcl` | Applies `foldsim_floorplan.tcl`; optional hard pblocks per SLR; writes `floorplan.txt`. |
| `flow/v80/domain_pblocks.tcl` | Soft pblocks for physical domains (`--physical-domains --domain-pblocks`). |
| `flow/v80/escape_pblock.tcl` | Puts kernel leaves that escaped the floorplan into the pblock of their neighbours. |
| `flow/v80/kernel_fanout.xdc` | `MAX_FANOUT` on nets synthesis merges; `KEEP_HIERARCHY SOFT` on `foldsim_ctrl`. |
| `flow/v80/stop_after_hook.tcl` | Placement-only images (`FOLDSIM_STOP_AFTER`). |
| `flow/v80/ooc.tcl` | The kernel alone, out of context: synthesis, placement and routing at the kernel clock. |
| `flow/v80/package_ip.tcl` | Packages the kernel as an IP-XACT component. |
| `flow/v80/portfold_gen.sh` | The threaded memory endpoint for folded ports. |
| `flow/v80/vmem_ports.py` | The virtual memories' part of `foldsim_kernel.vh`, and the master counts. |
| `flow/v80/noc_ports.py` | Reads a static shell's NoC solution: the region's memory NoC ports per SLR. |

## NoC and virtual-memory ports

### The shell's NoC ports

On a Versal DFX shell, the [NoC](glossary.md#noc) paths that cross the
boundary of the reconfigurable partition are fixed by the
[static shell](glossary.md#static-shell). Each NoC master unit (NMU) in the
partition keeps the site the shell gave it; a [kernel](glossary.md#kernel)
that places it elsewhere fails `opt_design` with DRC HDPR-122
(`flow/v80/noc_ports.py`, module docstring).

`noc_ports.py <top_wrapper.ncr>` reads the shell's NoC solution and prints,
for each NMU of the partition, its site, its SLR, the memories it reaches and
the NoC compiler's read latency. With `--json` it writes the `noc` section of
a region file such as `tools/foldsim/foldsim_v80_slr.json`. That section is
what the SLR planner and the SLL check use to place virtual-memory controllers
near the memory ([multi_slr.md](multi_slr.md)).

### The virtual memories' masters

A simulator with [virtual memories](glossary.md#vmem) (`foldsim
--virtual-memories`) keeps state in HBM behind `foldsim_vmem` controllers
([state_and_memory.md](state_and_memory.md)). `flow/v80/vmem_ports.py`
decides how those controllers reach device memory and prints the header
macros (its module docstring):

- By default each controller gets its own master, as many as fit beside the
  memory ports' masters, at most `MAX_MASTERS` (32) in all.
- With `--vmem-masters M` and fewer masters than controllers, controller *k*
  shares master *k mod M* through `foldsim_vmem_share`.
- With no master left, controllers share the memory ports' masters
  (`FOLDSIM_VMEM_ON_PORTS`).
- Grouped memories (`--vmem-group`) count groups, not memories.
- Static ports not bound to HBM channels, and fixed engines
  (`FOLDSIM_VENGINES`), are controllers too, numbered after the memories'.
- With per-SLR groups (`--vmem-slr-groups`), masters are split over the
  groups, and `--floorplan` prints the Tcl that puts each controller and its
  master's share in its group's SLR.

`--masters` prints the kernel's master count (used by `cfg`) and
`--port-masters` the memory ports' own count.

## Checking an image before Vivado

An image costs hours of Vivado. Each check below takes minutes and answers one
question. Run them on the generation before the build:

| Question | Tool | Doc |
|---|---|---|
| Does each class copy fit an SLR, and how many SLLs does each boundary take? | `foldsim_sll_check.py` (run by the driver with `--region`) | [multi_slr.md](multi_slr.md) |
| Does every signal that leaves an SLR leave it from a register? | `foldsim_locality.py` | [multi_slr.md](multi_slr.md) |
| Can each RAM cascade be placed in the region's RAM columns? | `foldsim_site_check.py` | [multi_slr.md](multi_slr.md) |
| Does the fold fit in every resource, on bounds? | `foldsim_fit_bound.py`, `foldsim_cost.py` | [cost_model.md](cost_model.md) |
| How many LUT-RAM control sets per SLR group? | `foldsim_ctrl_check.py` | [timing_closure.md](timing_closure.md) |
| Is any path 12 logic levels or deeper? | Beacon | [beacon_integration.md](beacon_integration.md) |
| Is the simulator cycle-exact to the RTL? | the Verilator gate, `foldsim_h_check.py` | [verification_guide.md](verification_guide.md) |

Two cheaper Vivado runs come before a full image:

- **The kernel alone, out of context.** `flow/v80/ooc.tcl` synthesizes,
  places and routes `foldsim_afu` at the kernel clock, with the image's
  clock uncertainty (0.200 ns) and its floorplan. Usage, from the script:

  ```
  vivado -mode batch -source ooc.tcl -tclargs <kernel_srcs.f> <part> <period_ns> [no-vendor-ip]
  ```

  It writes utilization, timing, logic-level and high-fanout reports and
  `times.txt`.
- **A placement-only image.** Set `FOLDSIM_STOP_AFTER=place` (or
  `phys_opt`). `stop_after_hook.tcl` writes the placed checkpoint, the timing
  summary, per-SLR and per-pblock utilization and the congestion report, then
  stops the run. A placement tells whether a floorplan fits and how far its
  paths reach, without the routing time.

## Checking a finished image

After implementation:

1. Read the routed timing. The image is valid only at a clock its routed
   timing meets. If the build missed its `freqhz`, do not run it at that
   clock: re-time the routed design at the clock it met and write the image at
   that clock.
2. Check the floorplan took effect: `floorplan.txt` lists each assigned cell
   and its SLR (or pblock). `floorplan.tcl` prints a `CRITICAL WARNING` when it
   finds fewer copies than the floorplan names, and fails when it matches none.
3. On the card, the host refuses a kernel clock above the image's timed rate
   (`VrtTransport::init()` in `examples/picorv32-array/host/pico_host.cpp`
   compares against `getMaxFrequency()`). [v80_bringup.md](v80_bringup.md)
   covers the card.

## Examples from the test suite

The lit tests under `test/Driver` run every sub-command on small stubs. These
lines come from `test/Driver/flow-vport-direct.test`; `%foldsim_tools` is the
build's `bin` directory, `%S` the test's directory and `%t` a scratch directory:

```sh
python3 %foldsim_tools/foldsim_flow.py kernel-vh --manifest %S/Inputs/flow/vport32.toml --gen %t/gen -o %t/gen/foldsim_kernel.vh
python3 %foldsim_tools/foldsim_flow.py afu --manifest %S/Inputs/flow/vport32.toml --gen %t/gen --rtl-dir %S/../../shell/rtl -o %t/gen/foldsim_afu.sv
python3 %foldsim_tools/foldsim_flow.py kernel-srcs --gen %t/gen --rtl-dir %S/../../shell/rtl -o %t/srcs.f
python3 %foldsim_tools/foldsim_flow.py cfg --manifest %S/Inputs/flow/vport32.toml --gen %t/gen -o %t/link.cfg
```

And the floorplan step, from `test/Driver/flow-endpoint-slr.test`:

```sh
python3 %foldsim_tools/foldsim_flow.py floorplan --manifest %t/m.toml --gen %t/ep --rtl-dir %S/../../shell/rtl -o %t/ep/fp.tcl
```

Other flow tests: `flow-afu.test` (the control binding and its errors),
`flow-kernel-vh.test`, `flow-vport-mem.test`, `flow-vport-mem-many.test`,
`flow-vmem-pool.test` and `flow-vengine-mem.test`.

## Related documents

- [multi_slr.md](multi_slr.md): SLR groups, the floorplan and the SLR checks.
- [timing_closure.md](timing_closure.md): what to do when an image misses
  timing or fails routing.
- [shell.md](shell.md): the kernel shell the flow wraps around the simulator.
- [v80_bringup.md](v80_bringup.md): running the image on the card.
- [cards.md](cards.md): the parts shared by every card, and an XRT (U55C) image.
- [hbm_bandwidth.md](hbm_bandwidth.md): how the virtual memories' traffic reaches HBM, and what limits it.
