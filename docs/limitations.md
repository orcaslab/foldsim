# Limitations and open issues

This page lists what the release does not do yet, or does only in part. Each
item says what the limit is, where it comes from in the code or the
platform, and what to do about it today. The verified results are in
[results.md](results.md).

| # | Limit | Kind |
|---|---|---|
| 1 | The 16-SM simulator is slow while its state lives in HBM | performance |
| 2 | No release 16-SM image has run on the card yet | validation |
| 3 | One 16-SM card run froze (`demo`) | open bug |
| 4 | SLR2 is the crowded SLR on the V80 | capacity |
| 5 | The SLASH static shell cannot protect against a hung kernel | platform |
| 6 | The drain-then-reset has limits of its own | platform |
| 7 | Kernels built before the drain-then-reset have no RST block | compatibility |
| 8 | `foldsim --help` fails | tooling bug |
| 9 | Smaller tooling and repository limits | tooling |

## 1. The 16-SM simulator is slow while its state lives in HBM

**What.** At 16 SMs the class state does not fit on chip next to the class
copies, so it lives in [HBM](glossary.md#hbm) behind the virtual-memory
controllers ([vmem](glossary.md#vmem)). The compiler's
[II](glossary.md#ii) is 2,240, but the measured [H](glossary.md#h) is about
44,700 to 54,400 host cycles per target cycle on the card, 20 to 24 times
the II. At 100 MHz that is about 0.45 to 0.54 ms per target cycle. The 4-
and 8-SM simulators keep their state on chip and run at H = II
([results.md](results.md)).

**Why.** Every [frame](glossary.md#frame) reads and writes the state of
every instance. With the state in HBM, the frame waits for that traffic.
The Verilator gate of the same netlist, with a fixed memory latency of 100
cycles, shows the same H (44,149), so the cost is in the simulator's memory
traffic and not in the card.

**What the code does about it.**
- `tools/foldsim/foldsim_h_check.py` does not enforce its H bound when the
  simulator has virtual memories (`FOLDSIM_VMEM_COUNT` in
  `foldsim_sim.vh`): HBM stalls depend on the workload and the latency.
- `--state auto` and `--state-home {any,onchip,hybrid}`
  (`tools/foldsim/foldsim.py`) choose where each class's state lives.
  `onchip` never moves state to HBM; it trades speed for on-chip space
  ([state_and_memory.md](state_and_memory.md)).
- `tools/foldsim/foldsim_hybrid_h.py` projects the H of a hybrid state
  plan per SLR region from measured HBM bandwidth, before a build
  ([cost_model.md](cost_model.md)).

**Today.** Expect a 16-SM image with state in HBM to be a correctness
vehicle, not a fast one. Choose `--state-home onchip` when the state fits.

## 2. No release 16-SM image has run on the card yet

**What.** The 16-SM card results in [results.md](results.md) come from an
image built before the release's last shell change, the
[drain-then-reset](glossary.md#drain-then-reset) gate on every AXI master
(`shell/rtl/foldsim_axi_drain.sv`, `shell/rtl/foldsim_afu_reset.sv`). Its
netlist and kernel passed a Verilator gate (EXACT, H 44,149).

A 16-SM image of the release kernel is being implemented. It passed the
pre-Vivado checks, and its routed timing at 10 ns met the clock, but its
route did not yet converge (routing overlaps in a LUTRAM- and URAM-dense
area, see [timing_closure.md](timing_closure.md) §7). It has not run on the
card.

**Today.** The 4- and 8-SM results and the release Verilator gates hold at
the release commit. For 16 SMs, the card evidence is the older image's.

## 3. One 16-SM card run froze

**What.** In the 16-SM card series, the Vortex `demo` application did not
finish: the host's launch timeout ended the run. The other 31 runs of the
same image were EXACT. The cause is not yet diagnosed.

**Today.** A kernel that stops answering is a hung kernel. Follow the stop
rules of [v80_bringup.md](v80_bringup.md): no further card action until the
kernel is drained and reset or the card is power-cycled. The image of item
2 has the drain-then-reset; the image that froze does not (item 7).

## 4. SLR2 is the crowded SLR on the V80

**What.** The kernel's region is not the same size in each
[SLR](glossary.md#slr). From `tools/foldsim/foldsim_v80_slr.json`:

| SLR | LUTs | LUTRAM LUTs | RAMB36 | URAM |
|---|---:|---:|---:|---:|
| SLR2 | 707,808 | 353,904 | 975 | 496 |
| SLR1 | 665,952 | 332,976 | 1,044 | 511 |
| SLR0 | 261,120 | 130,560 | 396 | 204 |

The static shell owns most of SLR0. SLR2 is the largest, but it also holds
every HBM [NoC](glossary.md#noc) port of the kernel, the shell's fixed HBM
read-data routes and the shell's host-control SmartConnect. In the 16-SM
images the largest [SLR group](glossary.md#slr-group) and the memory
logic all land there, and that is where routing fails first
([timing_closure.md](timing_closure.md) §5 and §7).

**What the code does about it.**
- The [fit gate](glossary.md#fit-gate) prices each SLR against `margin`
  (0.85 of its LUTs in both region files) and checks SLLs against
  `sll_per_boundary` (18,870) ([cost_model.md](cost_model.md),
  [multi_slr.md](multi_slr.md)).
- `tools/foldsim/foldsim_ctrl_check.py` counts LUT-RAM control sets per SLR
  group, the cause of routing overlaps in dense groups.
- `--slr-fill`, `--slr-ram-fill` and `--slr-assign`
  (`tools/foldsim/foldsim.py`) put less in a crowded SLR.

**Today.** Watch the densest SLR, not the region total. A LUTRAM- and
URAM-dense group can fail routing while its LUT count fits.

## 5. The SLASH static shell cannot protect against a hung kernel

**What.** On the V80, foldsim images run as the reconfigurable module
([RM](glossary.md#rm)) of the [SLASH](glossary.md#slash)
[static shell](glossary.md#static-shell). That shell, unlike a shell with
AXI firewalls on the user region, gives a hung kernel no protection:

- **No firewall and no timeout on the control path.** A host read of a
  kernel register that is never answered never completes. On the V80 host
  such a read can bring the host down.
- **The decoupler covers only the direct HBM ports.** The shell's
  partial-reconfiguration decoupler covers the RM's direct HBM AXI ports
  and is held only until the device finishes its first configuration. The
  RM's NoC connections (the `MEM` memory and the host's control path) are
  never decoupled.
- **Clock changes reset the kernel without draining it.** The shell's
  clock changes, at a design write, at a client's exit and when a device is
  opened, pulse `ap_rst_n` into the kernel with no drain first.

**What needs a new static shell.** These fixes change the static region,
so they need a new flash image on the card:
- a firewall or AXI timeout in the static region on the host's control path
  (the only fix that also covers an access made *during* a reconfiguration);
- NoC-side isolation of the RM's NoC connections beyond the quiesce built
  into the partial bitstream;
- a decoupler that software drives around a design write.

**What does not.** Some fixes need no flash:
- The kernel drains and resets itself (this repository: the
  drain-then-reset, [shell.md](shell.md)).
- An AXI firewall with a timeout inside the RM, on the control path.
- A daemon that refuses to program over a live kernel and does not park the
  clock of an undrained one.
- A device open that does not program the clock.

The last three are SLASH changes, outside this repository.

**Today.** Until a SLASH release carries them, the stop rules in
[v80_bringup.md](v80_bringup.md) apply: never program over a hung kernel,
and stop every card action after the first failed design write.

## 6. The drain-then-reset has limits of its own

The drain-then-reset (`shell/rtl/foldsim_afu_reset.sv`, RST block at
0x1000–0x101F, ID `FRST`) makes a hung kernel safe to reset and to
reprogram, with these limits ([shell.md](shell.md)):

- **It needs the interconnect to answer.** It waits for the kernel's
  outstanding requests to end. If the NoC never answers them, the sequence
  ends `REFUSED` (`RST_STATUS` bit 2): nothing is reset, and
  `RST_REFUSED` names the busy masters.
- **`DIRTY` needs a new image.** When a gate had to drop answers or fill
  write beats to finish, the sequence sets `DIRTY` (bit 4). Load a new
  image before the next run.
- **`UNSETTLED` keeps the masters isolated.** If the kernel does not go
  quiet after its reset, the gates stay closed (bit 3).
- **It cannot cover the reconfiguration itself.** A host access made while
  the partition is being reconfigured, and the static shell's own NoC
  endpoints, are out of its reach (item 5).
- **The watchdog only reports.** `RST_WDOG` sets `RST_STATUS` bit 6 when
  the target stops making progress. It never starts a sequence; the host
  decides.

## 7. Kernels built before the drain-then-reset have no RST block

**What.** A kernel built from shell sources without
`foldsim_afu_reset.sv` has no RST block. At its offsets the register file
aliases other registers: 0x1000 reads `FOLDSIM_ID` (0x464F4C44, "FOLD")
instead of `FOLDSIM_RST_ID` (0x46525354, "FRST"), and writes to the RST
control and watchdog offsets land on read-only registers
([shell.md](shell.md)).

**Today.** Before using the drain-then-reset, read `FOLDSIM_REG_RST_ID`
(0x1000) and check it is `FOLDSIM_RST_ID`
(`shell/include/foldsim_regs.h`). If it is not, the kernel cannot reset
itself: a hung one needs the card power-cycled.

## 8. `foldsim --help` fails

**What.** At the release commit, `foldsim --help` stops with a Python
`TypeError`. The help text of `--state-region-budget` in `build_parser()`
(`tools/foldsim/foldsim.py`) contains a bare `%`, which `argparse` reads as
a format directive.

**Today.** Read the options in `build_parser()`, or use
[driver_reference.md](driver_reference.md). Every other option works; only
the help output fails. The fix is to write `%%` in that help string.

## 9. Smaller tooling and repository limits

- **Platforms.** `tools/foldsim/foldsim_flow.py` builds images only for the
  V80. The other descriptors under `tools/foldsim/flow/platform/platforms/`
  are not used by foldsim's flow ([flow_guide.md](flow_guide.md)).
- **Two emulator copies.** `shell/emul/foldsim_emul.cpp` is the emulator
  with stressed memory (`FOLDSIM_EMUL_STALL`, `FOLDSIM_EMUL_MEM_JITTER`,
  `FOLDSIM_EMUL_SEED`). `tools/foldsim/flow/emul/foldsim_emul.cpp` is an
  older copy without it, and the example's `host/build.sh emul` builds that
  one ([host_runtime.md](host_runtime.md)).
- **Shell modules the AFU template does not instantiate.**
  `foldsim_hbm_bridge`, `foldsim_vport_mux` and `foldsim_vmem_seq` in
  `shell/rtl` are not used by `shell/rtl/foldsim_afu.sv.in`.
  `foldsim_hbm_bridge` and `foldsim_vmem_stripe` have their own tests
  under `test/Simulation`.
- **Memory ports.** The root `README.md` says a target has up to 8 AXI4
  memory ports. The flow accepts 1, 2, 4, 8, 16 or 32
  (`[platform] mem_ports`, checked in `tools/foldsim/foldsim_flow.py`), and the shell's capability register allows up to 32
  (`FOLDSIM_MEM_CAPS_PORTS` in `shell/include/foldsim_regs.h`).
- **One clock per class.** A class's model must be flat with one clock
  input (`def FAME5` in `include/foldsim/Passes.td`); asynchronous resets
  are turned into synchronous ones first (`foldsim-sync-async-resets`).
  See [porting_a_design.md](porting_a_design.md).
- **Logic depth is screened, not enforced.** No foldsim tool refuses a
  netlist for its logic depth. The rule that 12 levels or more is a finding
  to fix before Vivado is a review rule
  ([beacon_integration.md](beacon_integration.md),
  [CONTRIBUTING.md](../CONTRIBUTING.md)).
