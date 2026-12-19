# The kernel shell

The [shell](glossary.md#shell) is the fixed RTL that sits around a generated
simulator and turns it into an FPGA [kernel](glossary.md#kernel). It gives the
simulator its surroundings: a host control port, a model of the target's
memory, controllers for state kept in [HBM](glossary.md#hbm), and a safe way to
reset the kernel. The shell is target-agnostic. A design joins it through the
ports the compiler generates and a small control binding in its
[manifest](glossary.md#manifest).

This document describes the RTL in `shell/rtl` at this commit: what each module
does, the register map the host sees, and the AXI rules the shell keeps. For
where simulated state lives and how the virtual-memory controllers are chosen,
see [state_and_memory.md](state_and_memory.md). For the host side, see
[host_runtime.md](host_runtime.md). For running an image on the card, see
[v80_bringup.md](v80_bringup.md).

## Contents

- [Files](#files)
- [How the pieces fit](#how-the-pieces-fit)
- [The kernel top: foldsim_afu](#the-kernel-top-foldsim_afu)
- [Token endpoints](#token-endpoints)
- [The control endpoint](#the-control-endpoint)
- [Register map](#register-map)
- [The target's control port](#the-targets-control-port)
- [The host-memory endpoint](#the-host-memory-endpoint)
- [The memory endpoint](#the-memory-endpoint)
- [Virtual-memory controllers and static ports](#virtual-memory-controllers-and-static-ports)
- [The drain-then-reset](#the-drain-then-reset)
- [AXI rules the shell keeps](#axi-rules-the-shell-keeps)
- [Tests](#tests)
- [Build and install](#build-and-install)

## Files

`rtl/kernel` in the repository is a symbolic link to `shell/rtl`. The build
copies the same files to `bin/rtl/kernel` beside the tools
(`tools/foldsim/CMakeLists.txt`), and `shell/CMakeLists.txt` stages the whole
shell as `share/foldsim/shell`.

| File | Module | Role |
|---|---|---|
| `shell/rtl/foldsim_afu.sv.in` | `foldsim_afu` | The kernel top, a template filled in per design by `foldsim_flow.py afu`. |
| `shell/rtl/foldsim_regs.vh` | (macros) | The register map, for the RTL. |
| `shell/include/foldsim_regs.h` | (macros) | The same register map, for a host runtime, with field helpers. |
| `shell/rtl/foldsim_token.sv` | `foldsim_token_in`, `foldsim_token_out` | One token per channel per target cycle. |
| `shell/rtl/foldsim_ctrl.sv` | `foldsim_ctrl` | The control endpoint: AXI4-Lite registers, the command queue, the target's control inputs. |
| `shell/rtl/foldsim_mem.sv` | `foldsim_mem` | The memory endpoint: one target AXI4 port, timed as a DRAM channel. |
| `shell/rtl/foldsim_mem_bank.sv` | `foldsim_mem_bank` | The DRAM bank model inside the memory endpoint. |
| `shell/rtl/foldsim_mem_bmap.sv` | `foldsim_mem_bmap` | The bank model's calendars, as bitmaps in distributed RAM. |
| `shell/rtl/foldsim_mem_par.sv` | `foldsim_mem_par` | Folded memory ports: the unfolded reference (one endpoint per port behind record streams). |
| `shell/rtl/foldsim_mem_ser.sv` | `foldsim_mem_ser` | Folded memory ports: per-port channels to record streams. |
| `shell/rtl/foldsim_mem_fold.sv` | `foldsim_mem_fold` | Folded memory ports: one endpoint threaded over all ports, one AXI master. |
| `shell/rtl/foldsim_mem_xrsp.sv` | `foldsim_mem_xrsp` | Folded memory ports: the response stage on the simulator's side. |
| `shell/rtl/foldsim_mem_pcdemux.sv` | `foldsim_mem_pcdemux` | One master onto several, by HBM pseudo-channel. |
| `shell/rtl/foldsim_mem_rec.vh` | (macros) | The record layout of the folded memory ports. |
| `shell/rtl/foldsim_vmem.sv` | `foldsim_vmem` | A virtual-memory controller (state rows in device memory). |
| `shell/rtl/foldsim_vmem_group.sv` | `foldsim_vmem_group` | Several virtual memories of one class copy on one controller. |
| `shell/rtl/foldsim_vmem_pool.sv` | `foldsim_vmem_pool` | Virtual memories of any classes of an SLR group on one controller. |
| `shell/rtl/foldsim_vmem_share.sv` | `foldsim_vmem_share` | Several controllers on one device-memory master. |
| `shell/rtl/foldsim_vmem_stripe.sv` | `foldsim_vmem_stripe` | One controller's rows interleaved over several masters. |
| `shell/rtl/foldsim_vmem_engine.sv` | `foldsim_vmem_engine` | A fixed-latency engine of the fixed virtual-memory shell. |
| `shell/rtl/foldsim_vmem_seq.sv` | `foldsim_vmem_seq` | The decoded request program of one such engine. |
| `shell/rtl/foldsim_vmem_adapter.sv`, `foldsim_vmem_lsw.sv`, `foldsim_vmem_csw.sv`, `foldsim_vmem_rfifo.sv`, `foldsim_vmem_s28.vh` | | The hierarchical, region-local virtual-memory path (`--vmem-controller s28`). |
| `shell/rtl/foldsim_vport.sv` | `foldsim_vport` | A static port: one AXI4 master that carries the requests the schedule placed on it. |
| `shell/rtl/foldsim_vport_ctl.sv` | `foldsim_vport_ctl` | A static port behind a controller's interface (`--vmem-controller vport`). |
| `shell/rtl/foldsim_vport_mux.sv` | `foldsim_vport_mux` | Several static ports on one master. |
| `shell/rtl/foldsim_hbm_bridge.sv` | `foldsim_hbm_bridge` | A 512-bit master in the kernel clock to a 256-bit port in another clock. |
| `shell/rtl/foldsim_axi_drain.sv` | `foldsim_axi_drain` | A drain gate on one AXI4 master. |
| `shell/rtl/foldsim_drain_rx.sv` | `foldsim_drain_rx` | The sequencer's registered receiver of one gate's status. |
| `shell/rtl/foldsim_afu_reset.sv` | `foldsim_afu_reset` | The drain-then-reset sequencer, the RST register block and the host's control port. |
| `shell/rtl/foldsim_tctl.sv` | `foldsim_tctl` | The target's own AXI4-Lite control port, behind the window `0x8000`–`0xFFFF`. |
| `shell/rtl/foldsim_hmem.sv` | `foldsim_hmem` | The host-memory endpoint: the target's AXI4 master to host memory, at a fixed target latency. |

## How the pieces fit

The figure shows a kernel with a few memory ports and virtual memories. Every
AXI4 master leaves the kernel through a drain gate. The host's control port
enters through the drain-then-reset sequencer, which answers its own block and
forwards the rest to the control endpoint.

```mermaid
flowchart LR
    host["Host (AXI4-Lite)<br/>s_axi_control"] --> rst["foldsim_afu_reset<br/>RST block 0x1000-0x101F"]
    rst -->|"other offsets"| ctrl["foldsim_ctrl<br/>registers, command queue"]
    ctrl -->|"control tokens<br/>reset, DCR, start"| sim["foldsim_sim<br/>(generated simulator)"]
    sim -->|"busy, DCR response,<br/>profile_finish"| ctrl
    sim <-->|"memory-port channels"| mem["foldsim_mem<br/>(or foldsim_mem_fold)"]
    ctrl -->|"target reset token,<br/>bank-model settings"| mem
    sim <-->|"vm&lt;k&gt; / vp&lt;p&gt; / ve&lt;k&gt; ports"| vmem["foldsim_vmem, _group, _pool,<br/>foldsim_vport, foldsim_vmem_engine"]
    mem --> g1["foldsim_axi_drain"]
    vmem --> g2["foldsim_axi_drain"]
    g1 --> m1["m_axi_mem_&lt;i&gt;"]
    g2 --> m2["m_axi_mem_&lt;i&gt; or m_axi_hbm_&lt;p&gt;"]
    rst -.->|"gate_cmd"| g1
    rst -.->|"gate_cmd"| g2
    rst -.->|"core_reset"| sim
```

A [target cycle](glossary.md#target-cycle) is one clock of the simulated
design. A [host cycle](glossary.md#host-cycle) is one clock of the kernel. The
simulator needs many host cycles per target cycle; their ratio is
[H](glossary.md#h). The endpoints work in target cycles: each takes one
[token](glossary.md#token) on each input channel and gives one on each output
channel per target cycle.

## The kernel top: foldsim_afu

`shell/rtl/foldsim_afu.sv.in` is a template. `foldsim_flow.py afu`
(`tools/foldsim/foldsim_flow.py`) fills its `@...@` markers with the design's
control binding: the `[platform.control]` section of the manifest names the
target ports the control endpoint drives (reset, start, `csr_req.valid`, `rw`,
`addr`, `data`) and reads (`csr_rsp.valid`, `data`, `busy`). A name written
`!name` binds an active-low port. A role left out is tied off.

The generated `foldsim_afu.sv` includes two headers:

- `foldsim_sim.vh`, written by the `foldsim` driver: the simulator's classes,
  its virtual memories, static ports and engines.
- `foldsim_kernel.vh`, written by `foldsim_flow.py kernel-vh` (with
  `tools/foldsim/flow/v80/vmem_ports.py` for the virtual memories' masters):
  the memory ports and their masters.

### Ports

| Port | Width | Meaning |
|---|---|---|
| `ap_clk`, `ap_rst_n` | 1 | The kernel clock and the shell's active-low reset. |
| `s_axi_control_*` | 32-bit data, `C_S_AXI_CONTROL_ADDR_WIDTH` (16) address | The host's AXI4-Lite control port. `rresp` and `bresp` are always `2'b00` (OKAY). |
| `m_axi_mem_<i>_*` | 512-bit data, 64-bit address | Device-memory masters: one per memory port of the target (or one for folded ports), then the virtual memories' masters. |
| `hbm_clk`, `m_axi_hbm_<p>_*` | 256-bit data | Only with `FOLDSIM_VPORT_DIRECT`: a static port bound straight to an HBM channel, in the static region's clock. |
| `m_axi_host_*` | the target's data width, 64-bit address | Only with `FOLDSIM_HOST_PORT`: the host-memory endpoint's master. The card links it to its host tag. |

### Configuration macros

The main switches, all read by `foldsim_afu.sv.in`:

| Macro | From | Effect |
|---|---|---|
| `FOLDSIM_MEM_PORTS`, `FOLDSIM_MEM_CH_SHIFT`, `FOLDSIM_MEM_ID_W`, `FOLDSIM_MEM_REPEAT<n>` | `foldsim_kernel.vh` | The target's memory ports, their address interleave and AXI id width. |
| `FOLDSIM_MEM_MASTERS` | `foldsim_kernel.vh` | The memory ports' device-memory masters. Must equal the port count, or the PC demux's count for folded ports. |
| `FOLDSIM_MEM_SPEC` | `foldsim_kernel.vh` | Speculative read depth of the memory endpoint (0, 1 or 2). |
| `FOLDSIM_PORTS` | `foldsim_sim.vh` | The simulator folds its memory ports: one threaded endpoint, `foldsim_mem_fold`. |
| `FOLDSIM_MEM_PC_DEMUX` | `foldsim_kernel.vh` | The folded endpoint spreads over this many masters, by HBM pseudo-channel. |
| `FOLDSIM_NUM_CLASSES` | `foldsim_sim.vh` | Classes of threaded models: one `profile_finish` bit and one FINISH counter each. |
| `FOLDSIM_ADVANCE` | `foldsim_sim.vh` | The simulator has an `advance` input (`--bubbles`): the BUBBLE register is live. |
| `FOLDSIM_VMEM_COUNT`, `FOLDSIM_VMEM_GROUPS`, `FOLDSIM_VMEM_POOLS` | `foldsim_sim.vh` | Virtual memories, and how they share controllers. |
| `FOLDSIM_VMEM_MASTERS`, `FOLDSIM_VMEM_ON_PORTS` | `foldsim_kernel.vh` | Fewer masters than controllers: controllers share them through `foldsim_vmem_share`. |
| `FOLDSIM_VMEM_VPORT` | `foldsim_sim.vh` | A static port (`foldsim_vport_ctl`) takes each controller's place. |
| `FOLDSIM_VPORTS`, `FOLDSIM_VPORT_DIRECT` | `foldsim_sim.vh`, `foldsim_kernel.vh` | Static ports, and whether they bind straight to HBM channels. |
| `FOLDSIM_VENGINES` | `foldsim_sim.vh` | Fixed engines (`foldsim_vmem_engine`). |
| `FOLDSIM_VMEM_CACHE_ROWS`, `FOLDSIM_VMEM_FORWARD`, `FOLDSIM_VMEM_KNOWN_ZERO`, `FOLDSIM_VMEM_OUTSTANDING` | either | Controller parameters (host cache, write-buffer forwarding, known-zero bits, reads in flight). |

### Reset tree

`foldsim_afu` registers its reset twice. A root register takes
`~ap_rst_n | core_reset`; a second register with `max_fanout = 256` drives
every block. Vivado replicates it by fanout and places the copies by their
loads. Every block sees reset in the same host cycle. `core_reset` is the
drain-then-reset's request (see below). A second tree, `reset_hard`, carries
only `core_reset` to the virtual memories' pools and groups.

## Token endpoints

`shell/rtl/foldsim_token.sv` holds the two token ends every endpoint uses.

- `foldsim_token_in` takes one token on an input channel and keeps it until
  the endpoint finishes its target cycle (`finish`). `ready` is `~got`.
- `foldsim_token_out` offers one token while `ok` is high, until it is taken.
  `valid` is `~fired & ok`.

`valid` and `ready` depend only on the endpoint's own state, never on the
simulator's handshake. The simulator may therefore connect them to its models
combinationally. With `STAGED = 1`, `have` and `done` count a token from the
host cycle after it was taken, so an endpoint's `finish` starts at its own
registers.

## The control endpoint

`foldsim_ctrl` (`shell/rtl/foldsim_ctrl.sv`) is the host's view of the
simulator. It holds the AXI4-Lite registers and drives the target's control
inputs as token channels.

- **The target runs free.** The endpoint gives the target a token on each
  control channel every target cycle while `CTRL` bit 0 is set. Clearing it
  stops the tokens, so the target stops at a cycle boundary.
- **Commands.** The host queues commands in a FIFO of `QUEUE` (16) entries:
  a DCR write, a DCR read, a start or a target reset. It writes `CMD_ADDR`
  and `CMD_DATA`, then writes the opcode to `CMD`. Each command applies to the
  target for one target cycle, in order, from the cycle after it reaches the
  head of the queue. A reset command lasts `CMD_DATA` target cycles (at least
  one).
- **Busy.** `STATUS` bit 0 covers everything queued or in flight: queued
  commands, the current command, a start not yet answered, the target's own
  `busy` output, a memory endpoint that is not idle and reset cycles left. A
  host that reads it clear has every effect of what it asked for.
- **Start and busy.** A folded target may take the control tokens of later
  cycles before it gives an earlier cycle's outputs. The endpoint therefore
  counts output cycles and accepts only a `busy` from the start's cycle or a
  later one as the answer to a start (`start_cycle`, `out_cycles`). The test
  `test/Simulation/ctrl-start-busy.test` checks this at output lags of 0 to 4
  cycles.
- **DCR responses.** A DCR read's response is kept in `DCR_RSP`, and
  `STATUS` bit 2 says it has arrived. Queuing a new DCR read clears the bit.
- **Kernel reset.** On the kernel's own reset, the endpoint resets the target
  for `RESET_CYCLES` (64) target cycles and sets `CTRL` bit 0.
- **Counters.** The endpoint counts target cycles, host cycles, host cycles
  with a memory stall, and, per class, the host cycles in which a thread of
  that class finished its target cycle (the simulator's `profile_finish`
  bits).
- **Memory reset tokens.** Each memory endpoint gets the target's reset as a
  token per target cycle (`mem_reset_*`), so it resets its side of the port
  in step with the target.

The command opcodes (`shell/include/foldsim_regs.h`):

| Opcode | Name | `CMD_ADDR` | `CMD_DATA` |
|---|---|---|---|
| 1 | `FOLDSIM_CMD_DCR_WRITE` | DCR address | DCR data |
| 2 | `FOLDSIM_CMD_DCR_READ` | DCR address | unused |
| 3 | `FOLDSIM_CMD_START` | unused | unused |
| 4 | `FOLDSIM_CMD_RESET` | the refresh mode from this reset on (`FOLDSIM_MEM_REFRESH_*`) | reset cycles |

Writes to `CMD` while the queue is full are dropped. A host waits for
`STATUS` bit 1 (`FOLDSIM_STATUS_FULL`) to clear before it queues, as
`Host::command` in `examples/picorv32-array/host/pico_host.cpp` does.

## Register map

All offsets are byte offsets on `s_axi_control`. Registers are 32-bit words:
the byte bits of an address and the write strobes are ignored. An offset not
listed reads zero. `FOLDSIM_REG_VERSION` is 8 at this commit (7: the target window TGT; 8: the memory endpoint takes AXI4 INCR bursts).

The window `0x040`–`0x0BF` is empty on purpose. On the V80, the PCIe block's
MSI-X table sits at that offset of the BAR that the first kernel is mapped at,
and it answers those accesses itself (`shell/include/foldsim_regs.h`).

The control endpoint decodes 12 address bits (4 KiB). The blocks past that
window are answered beside it:

| Block | Offsets | Answered by | In a kernel |
|---|---|---|---|
| RST | `0x1000`–`0x101F` | `foldsim_afu_reset` (drain-then-reset) | always |
| MWIN | `0x1020`, `0x1100`–`0x11FF` | `foldsim_afu_reset` (the masters' windows) | always |
| PROF | `0x2000`–`0x205F` | `foldsim_prof` (profile stream; `foldsim_prof_ring` for the ring) | whose simulator was built with `--profile` (`FOLDSIM_PROF_TICK_BITS`) |
| TGT | `0x8000`–`0xFFFF` (`FOLDSIM_REG_TGT_BASE`) | `foldsim_tctl`: the target's own AXI4-Lite port, at offset minus `0x8000` | whose target has an `axil` binding (`FOLDSIM_TGT_AXIL`) |

`foldsim_afu_reset` answers RST and forwards the rest; `foldsim_axil_split`
then divides PROF from the control endpoint. A kernel without a block
aliases its offsets onto the first 4 KiB, so a host checks each block's ID or
magic word first (`RST_ID`, `PROF_INFO` bits 31:24). The map is
in `shell/rtl/foldsim_regs.vh` and `shell/include/foldsim_regs.h`.

### Control and counters

| Offset | Name | Access | Meaning |
|---|---|---|---|
| `0x000` | `ID` | R | `0x464F4C44` (`FOLDSIM_ID`, "FOLD"). |
| `0x004` | `VERSION` | R | Register map version, `8`. |
| `0x008` | `CTRL` | R/W | Bit 0: the target runs (tokens flow). Set at kernel reset. |
| `0x00C` | `STATUS` | R | Bit 0 `BUSY`, bit 1 `FULL` (command queue full), bit 2 `RSP` (a DCR read has its response), bit 3 `MEM_ERR` (the target made a burst), bit 4 `VMEM_MOVE` (a virtual-memory region move is under way). |
| `0x010` | `CMD_ADDR` | R/W | DCR address of the next command. |
| `0x014` | `CMD_DATA` | R/W | DCR data, or reset cycles. |
| `0x018` | `CMD` | W | Queue a `FOLDSIM_CMD_*`. |
| `0x01C` | `DCR_RSP` | R | The last DCR read's response. |
| `0x020`, `0x024` | `TCYCLES_LO`, `_HI` | R | Target cycles since the kernel's reset. |
| `0x028`, `0x02C` | `HCYCLES_LO`, `_HI` | R | Host (kernel clock) cycles since the kernel's reset. |
| `0x030`, `0x034` | `MSTALL_LO`, `_HI` | R | Host cycles a memory endpoint stalled waiting for device memory. |
| `0x038` | `NUM_CLASSES` | R | Classes of threaded models. |
| `0x03C` | `VMEM_TEL_SEL` | R/W | Write: pick a controller for telemetry (bits 15:0). Read: bits 15:0 controllers, 23:16 counters each (7), 31:24 counter bits (48); zero without telemetry. |
| `0x0C0`, `0x0C4` | `MEM_BASE_LO`, `_HI` | R/W | Device address of target address 0. Reset value `0x40_0000_0000`. |
| `0x0C8` | `BUBBLE` | R/W | Bits 7:0: idle slots put in the frames, in 256ths of host cycles. Stays 0 unless the simulator was built with `--bubbles`. |
| `0x0CC` | `VMEM_BYTES` (read) / `VMEM_ZERO` (write) | R / W | Read: bytes of device memory the virtual memories need, low word (0 for none). Write bit 0: the region holds zero in every row not written since the kernel's reset. |
| `0x0D0`, `0x0D4` | `VMEM_BASE_LO`, `_HI` | R/W | The virtual memories' region, 4 KiB aligned. A write of the low word moves the region and turns the memories off; a write of the high word turns them on. |
| `0x0FC` | `VMEM_BYTES_HI` | R | High word of `VMEM_BYTES` (regions past 4 GiB). |
| `0x100 + 8c` | `FINISH(c)` | R | Class `c`'s finish count, low then high word (48 bits, `c` < 96). |

`STATUS` bit 3 (`MEM_ERR`) is the memory endpoint's `error`: a burst AXI4
forbids (across 4 KiB, or a WLAST off its AW burst's last beat), or any burst
on an endpoint built with `SPEC` 1 or 2, sets the bit (see below).

### Virtual-memory region protocol

`foldsim_ctrl` (block `g_vmem`) implements a small protocol on `VMEM_BASE`
and `VMEM_ZERO`:

1. Until `VMEM_BASE_HI` has been written, the simulator sees no room in its
   virtual memories and issues them nothing (`vmem_on` low, `free` 0 in
   `foldsim_afu`).
2. A write of `VMEM_BASE_LO` stops them again and moves the region. The
   controllers finish the requests already taken, write the old region's
   dirty rows back to it and forget its rows. `STATUS` bit 4 is set until they
   are done. The write also clears `VMEM_ZERO`.
3. `VMEM_ZERO` = 1 says that every row not written since the kernel's reset
   is zero, as after the runtime cleared the region. The controllers may then
   answer those rows on chip. A reset or a write of `VMEM_BASE_LO` takes it
   back.

The runtime writes `VMEM_ZERO` = 0 before it changes the region. The order
`shell/test/foldsim_vport/tb.sv` uses is: `VMEM_BASE_LO` (the move), the clear,
`VMEM_ZERO`, then `VMEM_BASE_HI`.

### Memory model settings

These set the DRAM bank model of every memory endpoint (`foldsim_mem_bank`).
They take effect at the next target reset. Times are DRAM clocks.

| Offset | Name | Access | Meaning | Reset value |
|---|---|---|---|---|
| `0x0D8` | `MEM_REFRESH` | R | The `FOLDSIM_MEM_REFRESH_*` in effect: 0 off, 1 per bank, 3 all banks. Set by a reset command's `CMD_ADDR`. | 0 |
| `0x0DC` | `MEM_CAPS` | R | What the endpoints were built with: bits 7:0 ports, 11:8 ring size (log2 − 4), 19:12 read slots per port, 31:28 timing bits − 12. | from `foldsim_afu` |
| `0x0E0` | `MEM_CLOCK` | R/W | Bits 15:0 data rate (MT/s), 31:16 core clock (MHz). | 800 MT/s, 400 MHz |
| `0x0E4` | `MEM_LATENCY` | R/W | Fixed read latency, target cycles. | 0 |
| `0x0E8` | `MEM_QUEUE` | R/W | Bits 15:0 requests in flight (0: slots only), 23:16 read queue, 31:24 write queue. | 0, 32, 32 |
| `0x0EC` | `MEM_GEOM` | R/W | log2 of: 1:0 pseudo-channels, 3:2 bank groups, 5:4 banks per group, 9:6 bursts per row, 11:10 bursts per row visit; bit 12 two-clock ACT. | 1, 2, 2, 5, 2, ACT 1 |
| `0x0F0` | `MEM_WMARK` | R/W | Write bursts: 7:0 turn to writes at, 15:8 back below. | 26, 7 |
| `0x0F4` | `MEM_REFI` | R/W | Refresh interval. | 0 |
| `0x0F8` | `MEM_RFC` | R/W | Clocks a refreshed bank may not activate. | 0 |
| `0x400 + 4i` | `MEM_TIMING(i)` | R/W | Timing `i`, 12 bits, in the order of the `FOLDSIM_MEM_T_*` enum: `BL`, `CCDS`, `CCDL`, `CL`, `CWL`, `RCDRD`, `RCDWR`, `RP`, `RAS`, `RC`, `RTP`, `WR`, `RRDS`, `RRDL`, `FAW`, `WTRS`, `WTRL`, `RTW_EXTRA` (18 words). | HBM2 at 800 MT/s (`MEM_T_RESET` in `foldsim_ctrl.sv`) |

### Telemetry windows

| Offset | Name | Meaning |
|---|---|---|
| `0x448 + 8c` | `VMEM_TEL(c)` | The selected controller's counter `c` (48 bits, low then high word): reads taken, writes taken, reads answered on chip, row fetches (AR), write-backs (AW), host cycles with no room, host cycles with a read on AXI (`FOLDSIM_VMEM_TEL_*`). The kernel registers the selection, so read a few cycles after writing `VMEM_TEL_SEL`. |
| `0x480 + 0x20p + 4i` | `MEM_AXI(p, i)` | Port `p`'s device-memory counters, 32 bits, `p` < 24: AR, R, AW, W, B handshakes, host cycles with no R while reads are in memory, host cycles with R offered and not taken, and occupancy (`FOLDSIM_MEM_AXI_*`). |
| `0x780 + 4p` | `MEM_DBG(p)` | Port `p`'s stall-reason word, `p` < 32 (`FOLDSIM_MEM_DBG_*`): why its target cycle has not finished. |
| `0x800 + 0x40p + 8i` | `MEM_STATS(p, i)` | Port `p`'s bank-model counters, 64 bits each, `p` < 32: reads, writes, row hits, misses, conflicts, latency, refreshes, full (`FOLDSIM_MEM_STAT_*`). |

### The RST block (drain-then-reset)

The 32 bytes at `0x1000`–`0x101F` belong to `foldsim_afu_reset`. Every read
of the block is free of side effects: a status query never starts, stops or
clears anything. Only writes of `RST_CTRL` and `RST_WDOG` act. The map is
fixed, so any host may rely on it (`shell/rtl/foldsim_regs.vh`).

| Offset | Name | Access | Meaning |
|---|---|---|---|
| `0x1000` | `RST_ID` | R | `0x46525354` (`FOLDSIM_RST_ID`, "FRST"). |
| `0x1004` | `RST_CTRL` | W | Bit 0 (`FOLDSIM_RST_GO`): start a sequence. Bit 1 (`FOLDSIM_RST_WDOG_CLEAR`): clear the watchdog. Bit 2 (`FOLDSIM_RST_PARK`): a sequence that ends after SETTLE with the masters still isolated (`DONE` and `ISOLATED`), before a design load or at the host's exit ([host_runtime.md](host_runtime.md#timeouts-and-recovery)). Reads 0. |
| `0x1008` | `RST_STATUS` | R | See the next table. |
| `0x100C` | `RST_WDOG` | R/W | Bits 15:0: the watchdog's limit, in units of 65,536 host cycles without a target cycle (0: off). Reads bits 31:16: that count now. |
| `0x1010` | `RST_GATES` | R | The number of gated masters. |
| `0x1014` | `RST_BUSY` | R | Bit `g`: master `g` has transactions in flight. Masters `m_axi_mem_<g>` are bits 0 up; `m_axi_hbm_<p>` is bit 24 + `p`. |
| `0x1018` | `RST_REFUSED` | R | `RST_BUSY` as it was when the last sequence was refused. |
| `0x101C` | `RST_CYCLES` | R | Host cycles the last sequence took. |

`RST_STATUS` fields (`FOLDSIM_RST_STATUS_*` in `shell/include/foldsim_regs.h`;
assembled as `status` in `foldsim_afu_reset`):

| Bits | Name | Meaning |
|---|---|---|
| 0 | `BUSY` | A sequence runs. |
| 1 | `DONE` | The last sequence drained, reset and reopened the kernel. |
| 2 | `REFUSED` | A master did not drain. Nothing was reset; the masters stay quiesced. |
| 3 | `UNSETTLED` | Reset, but the kernel did not go quiet. Its masters stay isolated. |
| 4 | `DIRTY` | Answers were dropped or write beats filled. Load a new image before the next run. |
| 5 | `DRAINED` | Now: no master has a transaction in flight. |
| 6 | `WDOG` | The watchdog fired (sticky until cleared). |
| 7 | `ISOLATED` | The masters are isolated (the gates answer for the interconnect). |
| 11:8 | `STEP` | The sequence's state (0 idle, 1 quiesce, 3 hold, 4 reset, 5 settle, 6 close, 7 reopen). |
| 12 | `ACTIVE` | The kernel still issued requests when the sequence closed. It runs on after its reset; DONE all the same. |
| 13 | `CTL_LOST` | A host access the control endpoint never answered was answered here (sticky). |
| 31:16 | `COUNT` | Sequences ended (DONE, REFUSED or UNSETTLED). |

### The masters' windows (MWIN)

`foldsim_afu_reset` also holds a window for each device-memory master
`m_axi_mem_<i>`. The master sends every address it computes plus its window,
added at its drain gate. A card whose masters reach separate banks at
separate addresses, such as an XRT card's HBM pseudo-channels, uses them to
send each master's traffic to the bank the host put its buffer in
([hbm_bandwidth.md](hbm_bandwidth.md#xrt-cards-one-pseudo-channel-per-master)).

| Offset | Name | Access | Meaning |
|---|---|---|---|
| `0x1020` | `MWIN_INFO` | R | Bits 7:0: masters with a window. 15:8: the memory ports' masters (`m_axi_mem_0` on). 23:16: the virtual memories' region masters (next). 31:24: the masters after them (the profile ring's). |
| `0x1100 + 8i` | `MWIN(i)` | R/W | Master `i`'s window, low word then high, 4 KiB aligned: bits 11:0 read zero and are ignored when written. `i` < 32 (`FOLDSIM_MWIN_MAX`). |

The windows are zero when the kernel is configured, and no reset changes them.
A host that never writes them, such as the V80's, sees every master at the
addresses it computes. A kernel built with `[platform] mem_window_stride`
is configured with its region masters' windows a stride apart instead
(`foldsim_afu_reset` parameter `MWIN_DEFAULT`, from `FOLDSIM_MEM_WINDOW_FIRST`
and `FOLDSIM_MEM_WINDOW_STRIDE` in `foldsim_kernel.vh`): region master *j*
reads `first` + *j* · `stride` until the host writes it, or 0 when its bit of
`FOLDSIM_MEM_WINDOW_MASTERS` is clear
([hbm_bandwidth.md](hbm_bandwidth.md#default-windows-one-pseudo-channel-per-master-without-the-host)). A host that uses them writes them before it places
anything a master reaches (the target's memory, the virtual memories'
region). The direct masters `m_axi_hbm_<p>` have no window.

**Kernels without the block.** A kernel built before the drain-then-reset has
no RST block. Its control endpoint decodes only 12 address bits, so offsets
`0x1000` and up alias its first registers: `0x1000` reads `FOLDSIM_ID`, not
`FOLDSIM_RST_ID`. The two words a host writes in the block fall on read-only
registers there: `RST_CTRL` on `VERSION`, `RST_WDOG` on `STATUS`. A host
therefore reads `RST_ID` first and uses the block only if it reads
`0x46525354`.

### The PROF block (profile stream)

The words at `0x2000` belong to `foldsim_prof`, in a kernel whose simulator was
built with `--profile`. The stream is the simulator's 64-bit `prof_*` words: a
record is a header word and its payload words (`tools/foldsim/foldsim_profile.py`
decodes them). The words wait in a FIFO that the host pops, or, in a kernel
built with `--profile-ring`, go on to a ring in device memory. With no room,
rows are dropped and counted (`LOST`); a simulator built with `--profile-stall`
holds the target instead.

No read of these registers has a side effect: a card's control path may read
more than the register asked for (T2's did: a read of `PROF_STATUS` read the
rest of its 16-byte window, `PROF_WORD_HI` too). The host reads the head word
(`PROF_WORD_LO`, `PROF_WORD_HI`) and pops it by writing `PROF_WORDS` with the
pops so far plus one; `foldsim_prof_drain(read, write, words, max)` in
`shell/include/foldsim_prof.h` does so.

| Offset | Name | Access | Meaning |
|---|---|---|---|
| `0x2000` | `PROF_INFO` | R | Bits 7:0: the simulator's tick bits (Wt). 15:8: the block's version (2: the pop by a write; version 1's read of `PROF_WORD_HI` popped, and `foldsim_prof_drain` refuses it by name). 23:16: log2 of the FIFO's words. 31:24: `0x50` (`FOLDSIM_PROF_MAGIC`). |
| `0x2004` | `PROF_CTRL` | R/W | Bit 0: enable, the simulator samples rows. Bit 1: trace, the simulator sends its trace records (a simulator with records: `FOLDSIM_PROF_TRACE`). Reset 0. |
| `0x2008` | `PROF_MASK` | R/W | The low Wt bits: a row is sampled at target cycle T when `((T ^ PHASE) & MASK) == 0`. Reset all ones. |
| `0x200C` | `PROF_PHASE` | R/W | The low Wt bits. Reset 0. |
| `0x2010` | `PROF_STATUS` | R | Bit 0: a word is in the FIFO. Bit 1: `LOST`, a row was dropped since the simulator's reset. Bits 31:8: the words in the FIFO. |
| `0x2014` | `PROF_LOST` | R | The rows dropped since the simulator's reset. |
| `0x2018` | `PROF_WORD_LO` | R | The FIFO's head word, low half. |
| `0x201C` | `PROF_WORD_HI` | R | Its high half (0 while the FIFO is empty). |
| `0x2020` | `PROF_WORDS` | R/W | Read: the words popped since the kernel's reset. Write: that count plus one pops the head word; any other value (a repeated write) pops nothing, nor does a write while the FIFO is empty. |
| `0x2030` | `PROF_RING_CTRL` | R/W | Bit 0: on (zeroes `RING_WP` and `RING_RP`). Read bit 1: the kernel has a ring. |
| `0x2034` | `PROF_RING_BASE_LO` | R/W | The ring's device address, low word (4 KiB aligned). |
| `0x2038` | `PROF_RING_BASE_HI` | R/W | Its high word. |
| `0x203C` | `PROF_RING_LOG2` | R/W | log2 of the ring's 64-bit words, 9 to 30. |
| `0x2040` | `PROF_RING_WP` | R | Words written and acknowledged since the ring was turned on (mod 2^32). |
| `0x2044` | `PROF_RING_RP` | R/W | Words the host has read (mod 2^32). The writer never overwrites a word not read: a full ring backs up into the FIFO. |
| `0x2048` | `PROF_HOLD_CTRL` | R/W | Bit 0: enable, the simulator holds itself once it has started `PROF_HOLD_AT` frames (target cycles since its reset), at that frame boundary (`--hold-at`). Read bit 1: held now. Read bit 2: the kernel has the hold (`FOLDSIM_PROF_HOLD_AT`). Reset 0. |
| `0x204C` | `PROF_HOLD_AT_LO` | R/W | The frames to hold after, low word. At or below `PROF_FRAMES` (already started): held at the next boundary. Reset 0. |
| `0x2050` | `PROF_HOLD_AT_HI` | R/W | Its high word. |
| `0x2054` | `PROF_FRAMES_LO` | R | The frames the simulator has started since its reset, low word (read `LO` then `HI` while it is held). |
| `0x2058` | `PROF_FRAMES_HI` | R | Their high word. |
| `0x205C` | `PROF_SNAP_CTRL` | R/W | Write bit 0: the readout of the simulator's state starts (`--snapshot-port`; only while held). Read bit 0: the last readout is done. Read bit 2: the kernel has the readout (`FOLDSIM_PROF_SNAP`). |
| `0x2060` | `PROF_HIN_INFO` | R | Bits 15:0: the bits of the simulator's host values (`prof_hin`, C7; 0: none). Bit 16: LATE, sticky from the simulator's reset (`prof_hin_late`): a change moved a cycle some instance had already reached into or out of a host window. |
| `0x2064` | `PROF_HIN_CTRL` | R/W | Write bit 0: APPLY, the staged words become the simulator's `prof_hin` at once (all bits in one host cycle). Writing it again applies the same value. Read bit 0: the staged value is the applied one. Reset 0 (both values 0). |
| `0x2068` | `PROF_ASSERT` | R | Bit 0: an assert of the design failed (C9, `--profile-assert-stop`; the simulator's sticky `prof_assert`, from its reset). Bit 1: the kernel has it (`FOLDSIM_PROF_ASSERT`). |
| `0x2080` + 4i | `PROF_HIN_WORD(i)` | R/W | Word i (bits 32i up) of the staged value, i < 32 (`prof_hin` is at most 1024 bits). Reads back the staged word. |

Change `PROF_CTRL`, `PROF_MASK`, `PROF_PHASE` and turn the ring on only while
the target takes no step (stopped), and the ring only with the FIFO empty.
The kernel's reset resets the block. The ring's master is `m_axi_mem_<i>` after every other master, gated
by the drain-then-reset like them (its bit `i` of `RST_GATES`/`RST_BUSY`; with
direct `m_axi_hbm_<p>` ports, which have bits 24 and up, the build refuses a
ring at `i` ≥ 24).

A state snapshot (C10) is taken through this block. A simulator built with
`--hold-at` holds itself (its `prof_hold`, which the kernel ANDs into
`advance`) once it has started `PROF_HOLD_AT` frames: the hold is raised only
when the frame decision stands at a frame's boundary, so the last frame has
taken every position and the next has not started (a bubble raised mid-frame
would stop it half way), and `PROF_FRAMES` then reads exactly `PROF_HOLD_AT`.
Clearing the enable, or moving `PROF_HOLD_AT` on, lets it go on. A simulator
also built with `--snapshot-port` reads its stores out while held, from a
write of `PROF_SNAP_CTRL`, onto its own profile stream as records of kind 6
(between the other records, never inside one; through the FIFO or the ring):
a header {6, the source the JSON lists with `"kind": 6`, the record's number
in the sweep, its words (at most 64), the frames started (low 20 bits)} and
the words in `snapshot_port.json`'s order. `foldsim_profile.py snapshot`
takes a sweep from the stream, `foldsim_snapshot.py replay` turns it into the
design's state and replays it (`shell/include/foldsim_prof.h`:
`foldsim_prof_hold_at`, `foldsim_prof_snap_start`; `shell/test/foldsim_snap`).
Without the switches the simulator is unchanged and these registers read 0.

Host values (C7) and the assert state (C9) are read and set through this
block, too. A host window (`foldsim_cycles = "host"`) counts the target
cycles in [lo, hi), where the bounds are the simulator's input `prof_hin`.
Its layout is `foldsim_sim.json` `profile.host_inputs`: each window's `_lo`
and `_hi` field, each a target cycle's tick bits. The host writes the value
into `PROF_HIN_WORD`s, which only stage it, and then writes APPLY. Every bit
reaches the simulator in the same host cycle, so a window is never half
changed. A value applied while the target takes no step is exact. A value
applied while it runs is exact as long as no instance had reached a cycle
the change moves into or out of a window (the bounds of an empty window move
no cycle). Otherwise the simulator raises LATE, and the counts of that run
are not the design's. With `--profile-assert-stop` (needs `--bubbles`), the
first failing assert sets `PROF_ASSERT` bit 0 (sticky until the
simulator's reset) and holds the simulator (its `prof_hold`) from the next
host cycle; passes already started finish, so TCYCLES may stop a few cycles
after the failing one. The exact instance and target cycle of the first
failure are on the stream (`foldsim_profile.py asserts --cycles`; sample
every cycle, `PROF_MASK` 0, to have a row at it). No read of these registers has a side effect. A kernel
whose block predates them (version 2 without them) reads 0 at their
addresses: no host values, no assert. The host side is
`shell/include/foldsim_prof.h`: `foldsim_prof_hin_bits`,
`foldsim_prof_hin_put`, `foldsim_prof_hin_set`, `foldsim_prof_hin_late`
and `foldsim_prof_assert`; the test is `shell/test/foldsim_hin` (lit
`test/Simulation/shell-profile-host.test`).

A hold is exact when the environment speculates, too (`--axi-spec=D`, spec
groups; design D's recipe, also with `--announced-env` and `--lane-scan`).
There an AXI port's R/AR/AW/W inputs for target cycle t are offered before
the fires of the D cycles before are known: each token holds a value for
every combination of those fires (2^D lanes), and the simulator loads the lane
its own committed fires select. So at a hold of F frames the tokens of frames
after F may already sit in its input queues (`<input>_held`, at II 2 two
frames' worth), carrying values of fires that never happen beside the one
that will. None of that is target state:
- the queues belong to the sequencer, not to the target, and the snapshot
  map does not name them;
- a frame's value is loaded only when the frame starts, and the hold starts
  no frame after F;
- the lane a frame loads is chosen by that frame's own committed fires.
So the state at F is the design's, and the run after the hold continues as if
there had been none. `test/Simulation/static-snapshot-spec.test` checks this
end to end, under stalls, bubbles, late answers and missing announcements, at
several F. The harness's environment speculates as the kernel's endpoints do
(`foldsim_replay.cpp` `+spec`, from `<out>/snapshot_spec.json`, written with
the snapshot switches). One combination is refused: `--snapshot-restore`
with spec groups ([limitations.md](limitations.md) section 10).

#### Trace records on the stream (C6) and their compact form (C6c)

A design that marks trace records (`foldsim_kind = "trace"` / `"field:<record>"`,
or a tap file's `[[trace]]`) has a source a record a copy
(`foldsim_sim.json` `profile.traces`). While `PROF_CTRL` bit 1 is set, each
instance's state pass in which the record's valid holds queues the record
(`--trace-depth` entries a source), and a wrap mark when the instance's
target cycle wraps (T = 0), so the host counts the wraps.

**Full form (kind 2, v1).** A header {kind 2 [63:60], source [59:48],
instance [47:28], bit 27: entries of this source were dropped before this
one, payload words [26:20], T [19:0] = the record's target cycle + 1 modulo
2^Wt} and the payload words (the fields from bit 0, least significant word
first); a mark is the header alone at T = 0.

**Compact form (kind 7, `foldsim --trace-compact`).** A user switch; without
it the simulator and the stream are v1's, byte for byte. A source's records
leave in batches: a batch is a bit string, most significant bit first, over
whole 64-bit words:

    header  kind 7 (4 bits), source (12), lost (1), key (K)
    slot    1, record (1: a record, 0: a wrap mark), difference (D, signed), payload (P)   -- a record each
    end     0, then zeros to the word's end

The key is {T, instance} (T << (K - Wt) | instance, K = Wt + the bits of the
copy's instance index). The header holds the first record's key (its slot's
difference is 0); each later slot's key is the one before plus its
difference, modulo 2^K: the target cycle and the instance are implied by the
order of the fold's state passes (consecutive instances, then the next
cycle, are a difference of 1). The JSON gives each compact source's
`compact` {`key_bits` K, `delta_bits` D, `slot_bits` 2 + D + P} and
`profile.trace_batch`. D is `--trace-delta-bits` (default 8), at most K and
at most 62 - P; a source whose record has more than 61 payload bits keeps
the full form (named in the build's log). The drain reads one entry a host
cycle into a shared packer and puts out at most one word a host cycle, so a
batch's records cost (2 + D + P) / 64 words each instead of
1 + ceil(P / 64).

A batch ends, and the next entry starts a new one with its key in full, when
the entry was preceded by a loss (its header's lost bit: the loss is placed
exactly), when its difference does not fit D bits, when the source's queue
is momentarily empty, or after `--trace-batch` records (default 16; the
other sources wait at most that long for the stream). Every batch is
self-contained: no decoding state crosses a batch, so the resynchronisation
is at every batch. Words are never lost after the drain (the FIFO and the
ring hold the simulator back by `prof_ready`), so a lost entry (a full
queue without `--profile-stall`) costs only its own record; as in v1, the
records after it are dated modulo 2^Wt only (a dropped wrap mark would make
the epoch unknowable), which `foldsim_trace.py decode` refuses by name
unless `--lossy`.

`foldsim_trace.py decode` and `prints`, and `foldsim_profile.py` (its
records walk a batch as one record by the JSON's layout), read both forms;
decoding the compact stream gives exactly the rows of the full one.

What it costs and saves (development measurements, Verilator and Beacon versal
unrouted): on a chain of N leaves with a 48-bit record every cycle a leaf and a
sparse 32-bit one, the stream's words a target cycle fall from 9.0 / 18.0 / 36.0
to 5.9 / 9.5 / 18.2 at N = 4 / 8 / 16 (at N = 1 the records leave one a batch,
2 words each, as in v1); II and block RAM are unchanged, the packer costs about
300 to 430 LUTs and 160 flip-flops, and about 20 LUTs more a compact source.
The drain still reads one record a host cycle, so a target cycle costs at
least as many host cycles as it has records. Not done: holding a batch open
for records yet to come (batches of one when the stream is not the bound),
and records over 61 payload bits in batches (they keep the full form).

## The target's control port

A target with its own AXI4-Lite slave (a GPU's command processor, say) gets
it bound to the kernel's control port. The `[platform.control]` key `axil`
names its prefix; with no control table at all the flow looks for
`s_axi_ctrl` by name. Its data must be 32 bits wide.

`foldsim_tctl` (`shell/rtl/foldsim_tctl.sv`) sits between
`foldsim_afu_reset` and the rest of the control path. The kernel's control
address grows to 16 bits for it (`A_ADDR_W`), and accesses at
`FOLDSIM_REG_TGT_BASE` (`0x8000`) and above go to the target, at their offset
in the window. Every other access passes on unchanged to the control
endpoint, so the shell's own registers and the CSR binding keep working.

- **One access at a time.** The host's port takes one read and one write;
  the next waits for the answer. This is all a control path needs and it
  keeps the endpoint small.
- **Free-running when idle.** With no access in flight the endpoint gives the
  target's AXI4-Lite channels an idle token each target cycle without
  holding the target back: the target runs at the rate the other endpoints
  allow.
- **Lockstep during an access.** When an access arrives, the endpoint
  finishes the target cycle it is in, waits until the target's outputs have
  caught up with its inputs, and then drives the access one target cycle at
  a time, taking every output token before the next input. AXI's handshakes
  therefore happen in the same target cycles they would in the real design:
  VALID is never withdrawn, and READY is seen in the cycle it was given.
- **Timeout.** A target slave can take many target cycles to answer, so the
  control port's timeout grows to `1 << 18` host cycles with the window
  (`CTL_TIMEOUT` of `foldsim_afu_reset`). A target that never answers still
  gets an OKAY and zero, as every other access does.

From the host (`shell/include/foldsim_regs.h`):

```c
reg_write(FOLDSIM_REG_TGT(0x1000), value);   // target offset 0x1000
```

## The host-memory endpoint

A target with an AXI4 master to host memory (a GPU's command processor
fetching commands and copying buffers) gets it bound to the host-memory
endpoint. `[platform] host` names the master's prefix (default
`m_axi_host`); a target without it has none.

`foldsim_hmem` (`shell/rtl/foldsim_hmem.sv`) is an AXI4 slave toward the
target and an AXI4 master, `m_axi_host`, toward the platform. The two sides
are decoupled:

- **Target time.** The endpoint answers in target cycles. A read's first
  beat is due `[platform] host_latency` (default 64) target cycles after its
  AR; a write's B is due that many cycles after its last W. Bursts of up to
  `[platform] host_burst` (default 64, 16 to 256) beats are taken. The
  target sees the same timing on every platform and every run, whatever the
  real host link does.
- **Host time.** Requests go out on `m_axi_host` as soon as the endpoint has
  room for their data: a read is issued only when its whole burst fits in
  the read buffer (two bursts), a write's data is sent only after its AW.
  When a due answer has not come back from the host yet, the endpoint holds
  the target cycle (it gives no output token) until it has; this is a stall
  of the simulator, not of the target.
- **Order.** All requests use one id, so answers come back in order; the
  endpoint answers the target in the order it asked, with the target's ids.
- **Drain.** `m_axi_host` leaves the kernel through a drain gate like every
  other master (`DRN_HST`), so the drain-then-reset covers it.
- **Errors.** A burst longer than the read buffer sets `STATUS`'s memory
  error, as the memory endpoint does.

The card links `m_axi_host` to its host tag: `foldsim_flow.py cfg` drops
`--no-host` when the kernel has a host port (the V80's `cfg`), and
`gen_platform.py --emit xrt-link --host` binds it on an XRT card (the U55C's
`HOST[0]`, its XDMA slave bridge). The V80 refuses its `HOST` tag (reads
through its QDMA slave bridge never complete on the compute shell), so a V80
kernel's host master lands on its staged tag (`HBM8`), and the host runtime
stages host memory there. In emulation
(`shell/emul/foldsim_emul.cpp`) the master is served from the process's
own memory: its addresses are host pointers, as in the native XRT
emulation.

## The memory endpoint

`foldsim_mem` (`shell/rtl/foldsim_mem.sv`) is one AXI4 memory port of the
target, as a token endpoint.

- **Data.** The target's data lives in device memory at `MEM_BASE` plus the
  target address. A read goes to memory the target cycle the target makes it.
  A write goes once it has both its AW and its W.
- **Timing.** Timing is a DRAM channel's banks (`foldsim_mem_bank`), cycle
  for cycle the C++ model `DramBankAxi` in `shell/model/dram_bank_model.h`.
  Each read holds a slot; responses leave in the order their data departs.
  Every output is a function of the model's state, so all are offered at the
  start of a target cycle.
- **Waiting.** A target cycle that would offer a response memory has not yet
  returned does not finish until it has. This moves host cycles only; the
  target sees the model's timing.
- **Ordering.** Until memory has acknowledged a write, a read of its block
  and a later write of it wait, so every later request sees the write.
- **Bursts.** With `SPEC` 0 the endpoint takes AXI4 INCR bursts of AxLEN
  0..255 (its channels carry no AxBURST or AxSIZE: every burst is INCR, of
  `DATA_W`-bit beats), as the U55C's HBM ports do. Each beat is a read or
  write of its own block, to the bank model and to device memory alike, so a
  burst is timed as the beats it is made of, and a single beat exactly as
  before (the unit tests show the single-beat traffic of every setup
  unchanged, cycle for cycle, host cycles included):
  - An AR (AW) burst takes its first beat in its handshake's cycle, as a
    single beat does, and the rest one a target cycle after it, each as soon
    as a single beat would be taken then (a read slot and room; a write slot
    and room). AR's (AW's) ready stays low until the burst's last beat is in.
  - Every W beat is one W: the n-th W beat and the n-th AW beat form a write
    (W may lead its AW, as before). B answers a burst once, when the write of
    its last beat is acknowledged; the endpoint takes the acknowledgements of
    its other beats itself, one a target cycle.
  - R returns each id's beats in request order, RLAST on a burst's last: the
    bank model answers reads in the order their data departs, so while an id
    has a burst's beat in flight, an answer to any read of the id carries the
    id's oldest read (its data, RLAST), and the read answered takes that
    read's place. The k-th beat of an id leaves with the id's k-th answer; a
    burst's last beat once all its beats have departed. Ids with no burst in
    flight keep R as before. While a burst's beat is in flight, R's data is
    offered a host cycle into each target cycle (host time only).
  - A burst across a 4 KiB boundary, or a W beat whose WLAST is not its AW
    beat's last, sets `error` (`STATUS` bit 3), goes nowhere, and from the next
    cycle the endpoint is ready for nothing. Verilator runs print the cause.
  With `SPEC` 1 or 2 the endpoint takes single-beat transactions only, and any
  burst sets `error` in the same way. (The folded ports' threaded endpoint,
  `foldsim_mem_fold`, is made from a snapshot of `foldsim_mem` by
  `portfold_gen.sh`: it takes bursts once made from this one.)
- **Target reset.** A target cycle in reset takes no request. It finishes
  once memory has answered every transaction from before it. It drops the
  model's state and `error`. A response from before a reset never reaches the
  target after it.

Parameters that change the endpoint's structure: `SLOTS` (read slots, 32 in
`foldsim_afu`), `HLOG2` (a ring of 2^`HLOG2` DRAM clocks, 9), `STAGED`,
`CH_SHIFT` (the target's ports interleave its address space by block) and
`SPEC` (0, 1 or 2: the endpoint offers R and AR's ready for either value of
the previous cycle's R fire, so the simulator can pick one late).

### The bank model

`foldsim_mem_bank` (`shell/rtl/foldsim_mem_bank.sv`) makes the same decisions
as `DramBankModel` in `shell/model/dram_bank_model.h`, the normative model.
Each request is scheduled once: its precharge, activate and column commands
are placed at the first DRAM clocks that every JEDEC constraint allows. Banks
keep rows open. The calendars are bitmaps over a ring of DRAM clocks in
distributed RAM (`foldsim_mem_bmap`); placing a command is a first-free search
over 64 clocks per host cycle. Refresh, when on, takes a precharge and a REF
every `MEM_REFI` clocks, per bank in turn or on all banks at once. The DRAM
clocks of a target cycle run in host cycles while the target evaluates it.

### Folded memory ports

A target with many memory ports can have them folded into one endpoint
(`FOLDSIM_PORTS`). The simulator then exchanges records instead of per-port
channels: one REQ record (14 fields) and one RSP record (11 fields) per port
and target cycle, laid out in `shell/rtl/foldsim_mem_rec.vh`.

| Module | Role |
|---|---|
| `foldsim_mem_fold` | One endpoint threaded PORTS ways (the FAME-5 output of `foldsim_mem`, made by `tools/foldsim/flow/v80/portfold_gen.sh`) and one AXI4 master. Every port is a register, so the endpoint may sit in another SLR than the simulator. Two slots per port cover every record in flight; a record for a full port sets a sticky `error`. |
| `foldsim_mem_xrsp` | The response stage beside the simulator: takes the pushed RSP records into registers and offers them with a per-port ready. |
| `foldsim_mem_pcdemux` | Spreads the folded endpoint's one master over `FOLDSIM_MEM_PC_DEMUX` masters by HBM pseudo-channel (`(addr - base) >> PC_SHIFT`), so the endpoint can sit in the SLR whose ports reach those channels. Answers return in request order. |
| `foldsim_mem_par` | The reference: PORTS unfolded `foldsim_mem` endpoints behind the same record streams. |
| `foldsim_mem_ser` | Turns a simulator's per-port channels into the record streams. |

The folded endpoint is exact by construction. A port's endpoint state lives
in its thread, its surroundings in its own buffers, and the shared master's
back-pressure only delays the host cycle a port's target cycle finishes on
(`shell/rtl/foldsim_mem_fold.sv`).

## Virtual-memory controllers and static ports

These modules keep simulated state in device memory (HBM on the V80). The
choice between them is a compiler option; see
[state_and_memory.md](state_and_memory.md). In short:

| Module | Used for | Key behaviour |
|---|---|---|
| `foldsim_vmem` | One [virtual memory](glossary.md#vmem) (`--virtual-memories`) | Rows of every instance in device memory behind a 512-bit AXI4 master. Host cache, write buffer, hazard table, known-zero bits. The simulator never waits for it: it issues only when `free` allows, and takes a bubble while a read is pending. |
| `foldsim_vmem_group` | `--vmem-group copy` or `N` | Several memories of one class copy share one controller. |
| `foldsim_vmem_pool` | `--vmem-group slr[:K[~]]`, `pool[:K[~]]` | The memories of every class of an SLR group (or of the design) share one controller, with per-member row descriptors. With `VPORT`, a member's request moves only its own beats. |
| `foldsim_vport_ctl` | `--vmem-controller vport` | A static port in a controller's place: one AXI id, in order, counter fences, a zero fill after reset instead of known-zero bits. With `VAR_LEN`, each request carries its own burst length (`rd_len`, `wr_len`: beats − 1; 0 the whole row). |
| `foldsim_vport` | Static ports (`--vport-engines`) | One master that carries every request the schedule placed on it, in issue order. |
| `foldsim_vmem_engine`, `foldsim_vmem_seq` | `--vmem-sir-engine`, `--vmem-link-engine` | A fixed-latency pipe: a read issued at step q lands at step q + L. Sized by the device, never by the instance count. |
| `foldsim_vmem_share` | `FOLDSIM_VMEM_MASTERS`, `FOLDSIM_VMEM_ON_PORTS` | N controllers on one master; ids pass through and a FIFO per id routes answers back. |
| `foldsim_vmem_stripe` | `--stream-stripe S` | One controller's rows interleaved over S masters by an XOR hash; answers in request order. |
| `foldsim_vport_mux` | | N static ports on one master, each its own AXI id. |
| `foldsim_hbm_bridge` | | A 512-bit master in the kernel clock to a 256-bit port in another clock: an asynchronous FIFO per channel and a 2:1 width change. Tested on its own (`test/Simulation/hbm-bridge.test`); `foldsim_afu.sv.in` does not instantiate it. |

**Direct static ports.** With `FOLDSIM_VPORT_DIRECT` (manifest
`[platform] hbm_direct`), each static port has its own master
`m_axi_hbm_<p>`, 256 bits wide in `hbm_clk`, the static region's clock. The
linker wires it to its HBM channel's `HBM_AXI` port. `foldsim_vport` then
crosses clocks itself (`ASYNC`).

**Lanes.** With `FOLDSIM_VMEM_DIRECT` (manifest `[platform] hbm_vmem`, a flow built with `-DFOLDSIM_HBM_LANES=ON`), a
`foldsim_vport_ctl` controller with `LANES` = *N* > 0 stripes its rows over *N*
direct masters: beat *j* of row *r* (its index in the image) on lane
(*j* + *r*) mod *N* (`LANE_ROTATE` = 1, the default; 0: *j* mod *N*), so
narrow requests spread over the lanes. Each lane is its own
`foldsim_vport` (`NEED_IN`, its own write-number table) with a beat FIFO
(`foldsim_vport_lfifo`), and a combiner returns answers in request order.
`LANE_FIXED` = 1 gives each lane a fixed aperture (`LANE_BASE`, a packed
vector, lane *l* at bits *l*·64) that the lane zero-fills itself after reset.
`LANE_FIXED` = 0 places lane *l* at `base` + *l*·span in the controller's
region. `LANE_ASYNC` = 1 puts each lane's AXI side at 256 bits in `m_clk`
(`hbm_clk`, or `ap_clk` itself with `FOLDSIM_HBM_KCLK`; the AFU then sets
`LANE_SAME_CLOCK`, `foldsim_vport`'s `SAME_CLOCK`, and the lane's request and
beat FIFOs and its B and release counts cross without their two synchronizer
flops, two host cycles less each); otherwise 512 bits in `clk`. The module is card-neutral:
the flow binds its masters to channels. `foldsim_vmem_pool` passes lanes
through.

**Region layout.** One region holds all of a kernel's device-memory state.
`foldsim_afu` computes its size, `VMEM_BYTES`, as the virtual memories' bytes,
then the static ports' (`FOLDSIM_VPORT_REGION_BYTES`), then the fixed
engines' (`FOLDSIM_VENGINE_REGION_BYTES`). Each controller's part starts at
`VMEM_BASE` plus its own `FOLDSIM_VMEM_<k>_BASE` (or `FOLDSIM_VPORT<p>_BASE`,
`FOLDSIM_VENGINE<k>_BASE`).

**Reset and moves.** Every controller carries the AXI transactions it has
issued through a kernel reset to their end. A reset drops reads not yet on
AXI, finishes every write already taken, writes dirty lines back and only
then returns `free` (`shell/rtl/foldsim_vmem.sv`). A region move does the
same against the old region but keeps the simulator's state.

## The drain-then-reset

### Why the kernel resets itself

A kernel needs a reset that is safe for the device-memory interconnect
whatever it is doing, including when the target or a memory controller is
stuck. The [V80](glossary.md#v80)'s [SLASH](glossary.md#slash)
[static shell](glossary.md#static-shell) does not give one:

- **No firewall or timeout on the control path.** The host's path to a
  kernel's AXI4-Lite port has no AXI firewall and no timeout. A host read
  that the kernel never answers never completes, and on the V80 host such a
  read can take the host down (`shell/rtl/foldsim_afu_reset.sv`, header).
- **The decoupler covers little.** The shell's partial-reconfiguration
  decoupler covers only the [reconfigurable module](glossary.md#rm)'s direct
  HBM AXI ports, and it is held only until the device's end of startup. The
  module's [NoC](glossary.md#noc) connections, which carry the `MEM` memory
  every image uses and the host's control path, are never decoupled.
- **The shell's reset does not drain.** The shell asserts `ap_rst_n` when it
  reprograms the kernel clock: at every open and before every design write.
  It does not drain the kernel first. A kernel reset with transactions in
  flight leaves the interconnect waiting for beats or receiving answers no
  one asked for, and a design load over masters with transactions in flight
  is what resets the host (`shell/rtl/foldsim_axi_drain.sv`,
  `shell/rtl/foldsim_afu_reset.sv`).
- **The target reset needs a live target.** The control endpoint's
  `FOLDSIM_CMD_RESET` is a token the target takes. A stuck target takes none.

So the kernel drains and resets itself, on the host's request. The fixes that
belong in the static shell (a firewall in the static region, isolation of the
NoC connections during reconfiguration) need a new static shell in the card's
flash; [limitations.md](limitations.md) lists them.

### The pieces

- **One gate per master.** `foldsim_afu` puts a `foldsim_axi_drain` between
  every AXI4 master (memory ports, virtual-memory masters, direct HBM ports)
  and the interconnect (macro `FOLDSIM_DRAIN_GATE`). On the kernel's side the
  master is named `fs_axi_<name>_*`; on the interconnect's side it is the
  kernel's `m_axi_<name>_*` port.
- **One receiver per gate.** `foldsim_drain_rx` registers the gate's status
  in the sequencer's clock and only then combines it. A gate's `at` and
  `ack` count only while the command it has seen (`seen`) equals the command
  the sequencer drives (`cmd`). A gate that has not yet taken a new command
  cannot answer it with the old one's status.
- **One sequencer.** `foldsim_afu_reset` drives the gates' command
  (`gate_cmd`), the kernel's `core_reset` and the RST register block. It also
  carries the host's control port to `foldsim_ctrl`.

The gate's control interface is register to register: `cmd` enters through a
register and every status output leaves one. A gate may therefore sit in
another [SLR](glossary.md#slr) than the sequencer, beside the master it gates.
With `ASYNC = 1` (the direct HBM ports in `hbm_clk`), `cmd` and the status
cross clocks through two flops each.

### Gate modes

The command is Gray coded so it crosses clocks a bit at a time:
`PASS` `00` → `QUIESCE` `01` → `ABSORB` `11` → `CLOSE` `10` → `PASS`
(`localparam` in both `foldsim_axi_drain` and `foldsim_afu_reset`).

| Mode | What the gate does | `ack` when |
|---|---|---|
| `PASS` | Wires. Only an AND of each valid and ready with a registered pass bit is added. | at `PASS` |
| `QUIESCE` | No new AR or AW leaves. An offered VALID is never withdrawn. Writes already begun on the interconnect side finish: the AW owed to a W burst, the W burst owed to an AW, the rest of a burst. R and B still reach the master. | drained: every AR has its last R and every AW its B, counted per id (low id bits, up to 16 classes), no burst in progress, nothing offered |
| `ABSORB` | Entered only drained. The interconnect side is cut. The gate answers the master as a slave would: each AR with its beats (OKAY, data undefined), each write with its B. | the master has issued nothing for `QUIET` (1,024) cycles |
| `CLOSE` | The gate finishes what it took and takes nothing new. | done |

Two fallbacks keep a stuck master from holding the interconnect in
`QUIESCE`:

- A W burst the master does not finish within `FILL_AFTER` (4,096) cycles is
  finished by the gate with its remaining beats and no byte enabled. That is
  legal and writes nothing. The gate reports `filled`.
- R or B the master does not take within `SINK_AFTER` (4,096) cycles are
  taken by the gate and dropped. The gate reports `sunk`. The kernel's AXI
  side then lost answers, and only a new image makes it whole.

Either sets `DIRTY` in `RST_STATUS`.

### The sequence

```mermaid
stateDiagram-v2
    [*] --> IDLE
    IDLE --> QUIESCE: RST_CTRL GO (gates PASS)
    IDLE --> HOLD: RST_CTRL GO (gates already isolated)
    QUIESCE --> HOLD: all gates drained
    QUIESCE --> IDLE: TIMEOUT, REFUSED (nothing reset)
    HOLD --> RESET: control port idle
    RESET --> SETTLE: RESET_CYCLES and gates absorbing
    RESET --> IDLE: TIMEOUT, UNSETTLED
    SETTLE --> CLOSE: quiet, or SETTLE_CYCLES (ACTIVE)
    SETTLE --> IDLE: PARK, quiet or SETTLE_CYCLES, DONE (isolated)
    CLOSE --> REOPEN: gates done
    CLOSE --> IDLE: SETTLE_CYCLES, UNSETTLED (isolated)
    REOPEN --> IDLE: gates passing, DONE
```

`foldsim_afu_reset` runs these steps (state names `S_*` in the module):

1. **QUIESCE.** All gates quiesce. Once every gate reports drained, for four
   consecutive cycles, go to HOLD. If they do not drain within `TIMEOUT`
   (2^20 host cycles), the sequence ends `REFUSED`: nothing is reset and the
   gates stay quiescing. `RST_REFUSED` names the masters still busy. A design
   load stays unsafe while `DRAINED` is low.
2. **HOLD.** The host's accesses to the control endpoint are held; the one in
   flight finishes.
3. **RESET.** `core_reset` rises for at least `RESET_CYCLES` (64) host cycles,
   until every gate absorbs. (If they do not within `TIMEOUT`, the sequence
   ends `UNSETTLED`; the code notes that none should fail to.)
   It drives the kernel's reset tree and the hard reset of the virtual
   memories' pools and groups: their controllers reset at once, without first
   draining their FIFOs into them. The gates go to `ABSORB` and answer the
   masters from now on, never before: a kernel still running would take their
   answers for memory's.
4. **SETTLE.** The kernel comes out of reset. Its controllers finish their
   reset drains against the gates. When all is quiet, or after
   `SETTLE_CYCLES` (2^20) with the kernel still issuing, go to CLOSE. In the
   second case `ACTIVE` is set.
5. **CLOSE.** The gates finish what they took and take nothing new. What the
   kernel offers after this goes to the interconnect as new requests after
   REOPEN. If a gate is not done within `SETTLE_CYCLES` (a write the kernel
   never finishes), the sequence ends `UNSETTLED` with the masters isolated.
   A design load is then safe, but the kernel is not clean.
6. **REOPEN.** The gates pass again. The sequence ends `DONE`.

A write of `RST_CTRL` bit 0 while a sequence runs is ignored. A new sequence
after `UNSETTLED` starts at HOLD and resets the kernel again, still isolated.
The host knows a sequence has ended when `RST_STATUS` bits 31:16 have moved.

### The control port always answers

The host's control port reaches `foldsim_ctrl` only through
`foldsim_afu_reset`, one access at a time:

- An access in the RST block is answered by `foldsim_afu_reset` itself.
- An access never goes to the control endpoint while the kernel is in reset
  (`core_in_reset`, whatever reset it is). One in flight when a reset comes is
  answered by `foldsim_afu_reset`.
- An access the control endpoint leaves unanswered for `CTL_TIMEOUT` (4,096)
  host cycles is answered by `foldsim_afu_reset`. A read then returns all
  ones, and `RST_STATUS` bit 13 (`CTL_LOST`) is set. When the endpoint's late
  answer arrives, it is dropped.

A host access therefore always ends, even when the control endpoint is dead.

### No reset of its own

Nothing in `foldsim_axi_drain`, `foldsim_drain_rx` or `foldsim_afu_reset` has
a reset input. None of them takes `ap_rst_n`. Every register starts at zero
(idle, `PASS`, nothing in flight) when the kernel is configured. A sequence,
the masters' isolation and the gates' counts of transactions in flight
therefore survive the shell's clock changes. The rest of the kernel still
resets on `ap_rst_n`, through the reset tree.

### The zero hold

A virtual-memory controller that finds `zero` high when a reset starts writes
zeros over its image after the reset's drain. The reset has just cleared the
region base, so those writes would land at device addresses near 0.
`foldsim_afu` therefore holds `vmem_zero` low while the gates are not passing
(`vmem_zero = vmem_zero_ctl & ~drn_on`). After a drain-then-reset, the host
places and clears the region again.

### The watchdog

`RST_WDOG` counts host cycles since the target last finished a target cycle
(`progress`: the first memory port's reset token taken). Past the limit it
sets `RST_STATUS` bit 6. It only reports; it never starts a sequence.

### What it does not cover

The drain-then-reset makes a hung kernel safe to reset and to reprogram as
long as the interconnect still answers the kernel's outstanding requests. It
cannot protect a host access made while the partition is being reconfigured,
and it cannot reach the static shell's NoC endpoints. See
[limitations.md](limitations.md) and [v80_bringup.md](v80_bringup.md).

## AXI rules the shell keeps

| Rule | Where |
|---|---|
| An offered VALID is never withdrawn; the decision to offer is registered and changes only between offers. | `foldsim_axi_drain` (QUIESCE) |
| W may lead its AW; a gate finishes a begun burst in either order. | `foldsim_axi_drain`, `foldsim_hbm_bridge` |
| A burst is finished with no byte enabled rather than cut. | `foldsim_axi_drain` (`FILL_AFTER`) |
| Every controller carries its AXI transactions through a kernel reset to their end. Nothing on the AXI side of a controller, share, stripe or mux is reset. | `foldsim_vmem`, `foldsim_vmem_group`, `foldsim_vmem_pool`, `foldsim_vmem_share`, `foldsim_vmem_stripe`, `foldsim_vport`, `foldsim_vport_mux` |
| A read never reaches AR before the B of an earlier write of its row (AXI orders no read after a write). | `foldsim_vmem` (hazard table), `foldsim_vport` (fences), `foldsim_vmem_engine` (every earlier write) |
| Answers of one id come in request order; routing relies only on that. | `foldsim_vmem_share`, `foldsim_mem_pcdemux`, `foldsim_vmem_stripe` |
| W is offered as soon as its AW is on the master, not after AWREADY. | `foldsim_vmem_share` |
| A burst never crosses 4 KiB. | `foldsim_vmem` (row layout), `foldsim_vport` (bursts join only within one 4 KiB page) |
| The memory endpoint's bursts are INCR within 4 KiB, with WLAST on the last beat; any other is an error and reaches memory in no part (with `SPEC` 1 or 2, any burst). Device memory sees single beats only. | `foldsim_mem` |
| The control port answers OKAY; it never leaves an access unanswered. | `foldsim_afu` (`rresp`, `bresp`), `foldsim_afu_reset` (`CTL_TIMEOUT`) |
| Registers are whole words; byte bits and strobes are not decoded. | `foldsim_ctrl` |

## Tests

The shell's own unit tests run with `check-foldsim-shell`
(`shell/test/Makefile`, driven by `shell/CMakeLists.txt`). Many shell modules
also have lit tests under `test/Simulation`, run by `check-foldsim`. Both need
Verilator.

| Test | What it checks |
|---|---|
| `shell/test/foldsim_mem/main.cpp` | `foldsim_mem` against `DramBankAxi` (`shell/model/dram_bank_model.h`), per endpoint configuration (`VARIANTS` in the Makefile): outputs equal per target cycle, data and ids right, reset with transactions in flight, bursts rejected. |
| `shell/test/foldsim_vmem_engine/tb.sv` | Two `foldsim_vmem_engine`s on one `foldsim_vmem_share`, against a step-ordered reference, with memory latencies and stalls. |
| `shell/test/foldsim_vport/tb.sv` | `foldsim_vport`'s region base as the runtime places it, and a move with writes queued. |
| `shell/test/foldsim_mem_xstage/tb.sv` | `foldsim_mem_fold` + `foldsim_mem_xrsp` against `foldsim_mem_par`. Needs a threaded endpoint snapshot, so it is not part of `all`. |
| `test/Simulation/afu-drain-reset.test` | The drain-then-reset on three masters into stressed memories: DONE, REFUSED, DIRTY (mid-burst and stuck R/B), the watchdog, a dead control endpoint, shell resets at random, a gate in its own clock; and mutated gates that must fail. |
| `test/Simulation/vmem-reset.test` | The drain-then-reset of a pooled controller (`foldsim_vmem_pool` with `foldsim_vport_ctl`) behind a gate. |
| `test/Simulation/vport-lanes.test` | `foldsim_vport_ctl` with 1 to 4 lanes, region and fixed apertures, both clockings, against a reference RAM with stalls, resets in flight and zero toggles; the elaboration guard. |
| `test/Simulation/tctl-hmem.test` | `foldsim_tctl` and `foldsim_hmem` around a model target that takes tokens at random and lags its outputs: register reads and writes through the window and past it, write-then-readback bursts of 1 to 16 beats into a stressed memory, at several lags and stalls; a mutant whose R comes early and one without lockstep must fail. |
| `test/Driver/flow-afu-gpu.test` | `foldsim_flow.py kernel-vh`, `afu` and `cfg` on a GPU-style target (`ap_rst_n`, `s_axi_ctrl`, `m_axi_host`, `interrupt`): the bindings by name, the macros, the sinks, the host master's link. `test/Driver/flow-xrt-link.test` checks `xrt-link --host`. |
| `test/Simulation/ctrl-start-busy.test` | `STATUS.BUSY` across a start with target output lag 0 to 4. |
| `test/Simulation/ctrl-vmem-bytes.test` | `VMEM_BYTES` and `VMEM_BYTES_HI` past 4 GiB. |
| `test/Simulation/hbm-bridge.test` | `foldsim_hbm_bridge` at several clock ratios with random stalls. |
| `test/Simulation/vmem-controller.test`, `vmem-pool.test`, `vmem-share.test`, `vmem-stripe.test`, `vmem-engine.test`, `vport.test`, `vport-ctl.test` | The virtual-memory controllers and static ports. |

From the repository's `README.md`, all suites at once:

```sh
ninja -C build check-foldsim check-foldsim-shell check-beacon
```

From `shell/test/Makefile`, the shell's tests on their own:

```sh
make [VERILATOR=<verilator>] [BUILD_DIR=<dir>] [-j]   build and run them all
make run-<variant>                                     one of them
```

## Build and install

- `shell/CMakeLists.txt` stages `shell/rtl`, `shell/include`, `shell/emul`,
  `shell/model` and `shell/test` into `share/foldsim/shell` in the build
  tree, and installs them there.
- `tools/foldsim/CMakeLists.txt` also copies `rtl/kernel` (the shell RTL) to
  `bin/rtl/kernel` beside the tools, and installs it there.
- `foldsim_flow.py kernel-srcs` writes the kernel's source list: the shell,
  the simulator, the generated top and, where used, the folded and threaded
  memory endpoints. It adds `foldsim_axi_drain.sv`, `foldsim_drain_rx.sv` and
  `foldsim_afu_reset.sv` when the shell has them.

See [flow_guide.md](flow_guide.md) for the whole image flow.
