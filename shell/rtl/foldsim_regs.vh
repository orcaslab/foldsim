// Copyright © 2019-2023
//
// Licensed under the Apache License, Version 2.0 (the "License");
// you may not use this file except in compliance with the License.
// You may obtain a copy of the License at
// http://www.apache.org/licenses/LICENSE-2.0
//
// Unless required by applicable law or agreed to in writing, software
// distributed under the License is distributed on an "AS IS" BASIS,
// WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
// See the License for the specific language governing permissions and
// limitations under the License.

// The foldsim simulator's register map, as sw/common/foldsim_regs.h gives it to
// the runtime. Byte offsets on s_axi_control; unlisted offsets read zero.
//
// 0x040-0x0BF is left empty: on the V80 the PCIe block's MSI-X table sits at
// that offset of the BAR the first kernel is mapped at, and answers those
// accesses itself.

`ifndef FOLDSIM_REGS_VH
`define FOLDSIM_REGS_VH

`define FOLDSIM_ID              32'h464F4C44
`define FOLDSIM_VERSION         32'd6

`define FOLDSIM_REG_ID          12'h000
`define FOLDSIM_REG_VERSION     12'h004
`define FOLDSIM_REG_CTRL        12'h008
`define FOLDSIM_REG_STATUS      12'h00C
`define FOLDSIM_REG_CMD_ADDR    12'h010
`define FOLDSIM_REG_CMD_DATA    12'h014
`define FOLDSIM_REG_CMD         12'h018
`define FOLDSIM_REG_DCR_RSP     12'h01C
`define FOLDSIM_REG_TCYCLES_LO  12'h020
`define FOLDSIM_REG_TCYCLES_HI  12'h024
`define FOLDSIM_REG_HCYCLES_LO  12'h028
`define FOLDSIM_REG_HCYCLES_HI  12'h02C
`define FOLDSIM_REG_MSTALL_LO   12'h030
`define FOLDSIM_REG_MSTALL_HI   12'h034
`define FOLDSIM_REG_NUM_CLASSES 12'h038
// The virtual memories' telemetry (foldsim_vmem `tel`): a write of
// VMEM_TEL_SEL picks a controller ([15:0]); a read gives [15:0] the
// controllers, [23:16] the counters each, [31:24] their bits (0: none).
// VMEM_TEL + 8 * c: the picked controller's counter c, low word then high.
`define FOLDSIM_REG_VMEM_TEL_SEL 12'h03C
`define FOLDSIM_REG_MEM_BASE_LO 12'h0C0
`define FOLDSIM_REG_MEM_BASE_HI 12'h0C4
`define FOLDSIM_REG_BUBBLE      12'h0C8
// The simulator's virtual memories (foldsim --virtual-memories): the bytes of
// device memory they need, and where the runtime placed them. VMEM_ZERO, a
// write at VMEM_BYTES' offset: [0] the region holds zero in every row the
// simulator has not written since the kernel's reset (1), or not (0, as after
// a reset or a write of VMEM_BASE_LO). A write of VMEM_BASE_LO moves the region:
// the controllers finish what the simulator asked of the old one and write its
// dirty rows back there; STATUS bit 4 is set until they have.
`define FOLDSIM_REG_VMEM_BYTES  12'h0CC
`define FOLDSIM_REG_VMEM_ZERO   12'h0CC
`define FOLDSIM_REG_VMEM_BASE_LO 12'h0D0
`define FOLDSIM_REG_VMEM_BASE_HI 12'h0D4
// The memory model (sw/common/foldsim_regs.h has the fields).
`define FOLDSIM_REG_MEM_REFRESH 12'h0D8
`define FOLDSIM_REG_MEM_CAPS    12'h0DC
`define FOLDSIM_REG_MEM_CLOCK   12'h0E0
`define FOLDSIM_REG_MEM_LATENCY 12'h0E4
`define FOLDSIM_REG_MEM_QUEUE   12'h0E8
`define FOLDSIM_REG_MEM_GEOM    12'h0EC
`define FOLDSIM_REG_MEM_WMARK   12'h0F0
`define FOLDSIM_REG_MEM_REFI    12'h0F4
`define FOLDSIM_REG_MEM_RFC     12'h0F8
// VMEM_BYTES' high word (read only): the virtual memories' space past 4 GiB
// (static ports of 64 SMs: 5.9 GiB); 0 below, and in kernels without it.
`define FOLDSIM_REG_VMEM_BYTES_HI 12'h0FC
// Per class c: the host cycles a thread of it finished its target cycle, up
// to 96 classes.
`define FOLDSIM_REG_FINISH_BASE 12'h100
// The bank model's DRAM timings, a word each, and per memory port p its
// counters, 64-bit each, from FOLDSIM_REG_MEM_STATS + 0x40 * p: the upper
// half of the map, up to 32 ports.
`define FOLDSIM_REG_MEM_TIMING  12'h400
`define FOLDSIM_REG_VMEM_TEL    12'h448
`define FOLDSIM_REG_MEM_STATS   12'h800
// Port p's device-memory telemetry (foldsim_mem axi_stats), eight 32-bit
// words from FOLDSIM_REG_MEM_AXI + 0x20 * p, for p < 24.
`define FOLDSIM_REG_MEM_AXI     12'h480
// Port p's stall-reason word (foldsim_mem dbg) at FOLDSIM_REG_MEM_DBG + 4 * p,
// for p < 32: just past the device-memory telemetry of 24 ports.
`define FOLDSIM_REG_MEM_DBG     12'h780

// FoldScout's configuration registers (foldsim_cfg.sv): the simulator's
// run-time inputs (foldsim_sim.vh FOLDSIM_CFG_*), in a kernel whose simulator
// has them, from FOLDSIM_REG_CFG_BASE of the control port (16 address bits;
// the endpoint above decodes 12, so on a kernel without the block these
// offsets alias the first 4 KiB: CFG_INFO then reads FOLDSIM_ID, not
// FOLDSIM_CFG_MAGIC in its top byte).
//   CFG_INFO     (read) [15:0] the inputs, [23:16] the block's version (1),
//                [31:24] FOLDSIM_CFG_MAGIC.
//   CFG_CTRL     [0] hold: values may be written (HELD at once, whether
//                the target takes steps or not); from the next target
//                cycle on, if one comes, the target is in reset. Clearing it
//                applies the values written, without waiting for a target
//                cycle: the kernel's target side (the simulator, the memory
//                endpoints once their masters are quiet, the virtual
//                memories' controllers and static ports, the control
//                endpoint's tokens and current command) is reset with the
//                new values, and the target's reset counted from its start;
//                the
//                virtual memories' region is then not placed (VMEM_BASE to
//                be written again, VMEM_ZERO taken back), as after the
//                kernel's reset. APPLYING clears once every controller has
//                drained: device memory is then the host's to restore.
//   CFG_STATUS   (read) [0] HELD: hold is set, values may be written;
//                [1] APPLYING; [2] ERROR, sticky: a value written was
//                ignored, [3] because hold was not set (or a value was
//                being applied), [4] because it was not legal; [5]
//                TARGET_HELD: a target cycle in reset has come since hold
//                (a report: a simulator that takes no step never gives
//                one). A write of 1 clears each of [4:2].
//   CFG_APPLIES  (read) the configurations applied since the kernel's reset.
//   CFG_VALUE(i) input i's value, as written (the simulator has it from the
//                next apply on); the reset value is its DEFAULT.
//   CFG_DESC(i)  (read) input i's descriptor, four words: [7:0] its bits,
//                [11:8] its FOLDSIM_CFG_KIND_*, [23:16] the values it lists
//                (0: a range), [31:24] the first of them in CFG_LIST; then
//                its least and its most legal value, and its DEFAULT (the
//                design as elaborated, the built maximum).
//   CFG_LIST(k)  (read) the listed values, a size's keys.
`define FOLDSIM_REG_CFG_BASE     16'h3000
`define FOLDSIM_REG_CFG_INFO     16'h3000
`define FOLDSIM_REG_CFG_CTRL     16'h3004
`define FOLDSIM_REG_CFG_STATUS   16'h3008
`define FOLDSIM_REG_CFG_APPLIES  16'h300C
`define FOLDSIM_REG_CFG_VALUE(i) (16'h3100 + 16'(4 * (i)))
`define FOLDSIM_REG_CFG_DESC(i)  (16'h3200 + 16'(16 * (i)))
`define FOLDSIM_REG_CFG_LIST(k)  (16'h3800 + 16'(4 * (k)))
`define FOLDSIM_CFG_MAGIC        8'hC5
`define FOLDSIM_CFG_KIND_COUNT   4'd0
`define FOLDSIM_CFG_KIND_LATENCY 4'd1
`define FOLDSIM_CFG_KIND_CHAIN   4'd2
`define FOLDSIM_CFG_KIND_SIZE    4'd3
`define FOLDSIM_CFG_KIND_INPUT   4'd4

// The kernel's drain-then-reset (foldsim_afu_reset): the 32 bytes at 0x1000,
// past the 4 KiB the control endpoint decodes. A kernel without them reads
// its first registers there (0x1000 reads FOLDSIM_ID, not FOLDSIM_RST_ID),
// and the two words a host writes here fall on read-only registers of
// theirs: RST_CTRL on VERSION, RST_WDOG on STATUS. Every read of the block is
// free of side effects (a status query never starts, stops or clears
// anything); only writes of RST_CTRL and RST_WDOG act. The map is fixed: a
// host (the runtime, a card runner, vrtd) may rely on it.
//   RST_CTRL    write: [0] start a sequence; [1] clear the watchdog; [2] PARK:
//               a sequence that ends with the masters isolated (DONE and
//               [7]), before a design load; the next [0] reopens them.
//   RST_STATUS  [0] a sequence runs; [1] DONE: the last one drained, reset
//               and reopened the kernel; [2] REFUSED: a master did not drain,
//               nothing was reset and the masters stay quiesced; [3]
//               UNSETTLED: reset, but the kernel did not go quiet: its masters
//               stay isolated; [4] DIRTY: answers were dropped or write beats
//               filled (load a new image before the next run); [5] DRAINED
//               now: no master has a transaction in flight; [6] the watchdog
//               fired; [7] the masters are isolated; [11:8] the sequence's
//               step; [12] ACTIVE: the kernel still issued requests when the
//               sequence closed (it runs on after its reset; DONE all the
//               same); [13] a host access the control endpoint never
//               answered was answered here (sticky); [31:16] sequences ended
//               (DONE, REFUSED or UNSETTLED).
//   RST_WDOG    [15:0] the watchdog's limit, host cycles / 65,536 without a
//               target cycle (0: off); reads [31:16] that count now.
//   RST_GATES   the masters gated; RST_BUSY, bit g: master g (m_axi_mem_g,
//               m_axi_hbm_p at 24 + p) has transactions in flight; RST_REFUSED:
//               RST_BUSY when the last sequence was refused; RST_CYCLES: the
//               host cycles the last sequence took.
`define FOLDSIM_RST_ID           32'h46525354
`define FOLDSIM_REG_RST_ID       16'h1000
`define FOLDSIM_REG_RST_CTRL     16'h1004
`define FOLDSIM_REG_RST_STATUS   16'h1008
`define FOLDSIM_REG_RST_WDOG     16'h100C
`define FOLDSIM_REG_RST_GATES    16'h1010
`define FOLDSIM_REG_RST_BUSY     16'h1014
`define FOLDSIM_REG_RST_REFUSED  16'h1018
`define FOLDSIM_REG_RST_CYCLES   16'h101C
// The device-memory masters' windows (foldsim_afu_reset, beside the gates):
// master i (m_axi_mem_i) sends every address it is given plus MWIN(i), so
// that a card whose masters reach separate memory banks (an XRT card's HBM
// pseudo-channels, a master bound to each) can send each master's traffic to
// the bank the runtime placed its buffer in. All zero when the kernel is
// configured (every master at the addresses it computes, as without
// windows), unless the kernel was built with defaults for the virtual
// memories' region masters (the flow's [platform] mem_window_stride: region
// master j at mem_window_first + j strides, read back here as any window);
// no reset changes them. A runtime that sets them writes them before it
// places anything a master reaches (target memory, the virtual memories'
// region).
// (A kernel without the reset block reads FOLDSIM_ID at RST_ID and has none.)
//   MWIN_INFO  read only: [7:0] the masters with a window, [15:8] the memory
//              ports' masters (m_axi_mem_0 on), [23:16] the virtual memories'
//              region masters (next), [31:24] the masters after them (the
//              profile ring's). The direct HBM masters in the kernel's
//              clock (m_axi_hbm_<p>, FOLDSIM_HBM_KCLK: the virtual memories'
//              lanes) have the windows after those, m_axi_hbm_<p> window
//              [15:8] + [23:16] + [31:24] + p, where all fit (counted in
//              [7:0]; none otherwise).
//   MWIN(i)    master i's offset, low word then high: 4 KiB aligned (bits
//              [11:0] read zero and are ignored when written).
`define FOLDSIM_REG_MWIN_INFO    16'h1020
`define FOLDSIM_REG_MWIN(i)      (16'h1100 + 16'(8 * (i)))
`define FOLDSIM_MWIN_MAX         32

// The profile stream's registers (foldsim_prof.sv, FOLDSIM_PROFILE): in a
// kernel whose simulator was built with --profile (foldsim_sim.vh
// FOLDSIM_PROF_TICK_BITS), from FOLDSIM_REG_PROF_BASE of the control port (a
// kernel without them aliases these offsets onto the first 4 KiB, as for
// CFG_INFO: PROF_INFO then reads FOLDSIM_ID, not FOLDSIM_PROF_MAGIC in its
// top byte). The stream is the simulator's prof_* words (64 bits; a record a
// header word and its payload words), held in a FIFO of words the host pops.
//   PROF_INFO    (read) [7:0] the simulator's tick bits (Wt), [15:8] the
//                block's version (2: the pop by a write), [23:16] log2 of
//                the FIFO's words,
//                [31:24] FOLDSIM_PROF_MAGIC.
//   PROF_CTRL    [0] enable: the simulator samples rows (prof_enable).
//                [1] trace: the simulator sends its trace records (C6,
//                trace_enable; a simulator with records: FOLDSIM_PROF_TRACE).
//   PROF_MASK    prof_mask, PROF_PHASE prof_phase (their low Wt bits): a row
//                is sampled at target cycle T when ((T ^ phase) & mask) == 0.
//                The three are meant to change only while the target takes
//                no step (foldsim_prof.sv: what a change at a stop gives).
//                Reset values: enable 0, mask all ones, phase 0.
//   PROF_STATUS  (read) [0] a word is in the FIFO, [1] LOST (the simulator's
//                prof_lost: a row was dropped since the simulator's reset),
//                [31:8] the words in the FIFO.
//   PROF_LOST    (read) the rows dropped (prof_lost_count).
//   PROF_WORD_LO (read) the FIFO's head word's low half; PROF_WORD_HI its
//                high half (0 while the FIFO is empty). No read has a side
//                effect: the card's control path reads more than the
//                register asked for.
//   PROF_WORDS   (read) the words popped since the kernel's reset; (write)
//                that count plus one pops the head (any other value, as a
//                write the path repeats, pops nothing).
// The kernel's reset resets all of it; the simulator side's reset (FoldScout's
// apply: foldsim_cfg) empties the FIFO with the simulator, the settings kept.
`define FOLDSIM_REG_PROF_BASE    16'h2000
`define FOLDSIM_REG_PROF_INFO    16'h2000
`define FOLDSIM_REG_PROF_CTRL    16'h2004
`define FOLDSIM_REG_PROF_MASK    16'h2008
`define FOLDSIM_REG_PROF_PHASE   16'h200C
`define FOLDSIM_REG_PROF_STATUS  16'h2010
`define FOLDSIM_REG_PROF_LOST    16'h2014
`define FOLDSIM_REG_PROF_WORD_LO 16'h2018
`define FOLDSIM_REG_PROF_WORD_HI 16'h201C
`define FOLDSIM_REG_PROF_WORDS   16'h2020
`define FOLDSIM_PROF_MAGIC       8'h50
// C6, the ring in device memory (foldsim_prof_ring.sv; a kernel built with
// FOLDSIM_PROF_RING): RING_CTRL [0] on (zeroes WP and RP; set while the target
// takes no step and the FIFO is empty), read [1] the kernel has a ring;
// RING_BASE_LO/HI its device address (4 KiB aligned); RING_LOG2 its 64-bit
// words, log2 (9 to 30); RING_WP (read) words written and acknowledged since
// it was turned on (mod 2^32); RING_RP (host) words the host has read.
`define FOLDSIM_REG_PROF_RING_CTRL    16'h2030
`define FOLDSIM_REG_PROF_RING_BASE_LO 16'h2034
`define FOLDSIM_REG_PROF_RING_BASE_HI 16'h2038
`define FOLDSIM_REG_PROF_RING_LOG2    16'h203C
`define FOLDSIM_REG_PROF_RING_WP      16'h2040
`define FOLDSIM_REG_PROF_RING_RP      16'h2044
// C10, a held simulator's state (FOLDSIM_PROF_HOLD_AT: a simulator built with
// --hold-at; FOLDSIM_PROF_SNAP: with --snapshot-port, its readout on the
// stream as records of kind 6). Without them each reads 0 and a write does
// nothing.
//   PROF_HOLD_CTRL     [0] enable: the simulator holds itself once it has
//                      started HOLD_AT frames (target cycles since its reset),
//                      at that frame boundary (hold_at_enable); read [1] held
//                      now (hold_at_held), [2] PRESENT (FOLDSIM_PROF_HOLD_AT).
//                      Clearing enable lets it go on. Reset: 0.
//   PROF_HOLD_AT_LO/HI the frame count to hold at (hold_at_cycle, 64 bits);
//                      at or below FRAMES: held at the next boundary. Set
//                      before enable (or while it is clear). Reset: 0.
//   PROF_FRAMES_LO/HI  (read) the frames the simulator has started since its
//                      reset (hold_at_frames; LO then HI while it is held).
//   PROF_SNAP_CTRL     write [0] 1: the readout starts (snap_start, a host
//                      cycle; only while held: it takes the stores' read
//                      ports); read [0] the last readout is done (snap_done),
//                      [2] PRESENT (FOLDSIM_PROF_SNAP). Its words come on the
//                      stream (FIFO or ring) as records of kind 6.
`define FOLDSIM_REG_PROF_HOLD_CTRL    16'h2048
`define FOLDSIM_REG_PROF_HOLD_AT_LO   16'h204C
`define FOLDSIM_REG_PROF_HOLD_AT_HI   16'h2050
`define FOLDSIM_REG_PROF_FRAMES_LO    16'h2054
`define FOLDSIM_REG_PROF_FRAMES_HI    16'h2058
`define FOLDSIM_REG_PROF_SNAP_CTRL    16'h205C
// C7, host values (FOLDSIM_PROF_HIN_BITS: a simulator with a window the host
// sets, foldsim_cycles = "host"; its input prof_hin, the names' bounds packed
// as foldsim_sim.json profile.host_inputs gives them), and C9 (FOLDSIM_PROF_ASSERT:
// a simulator built with --profile-assert-stop). Without them each reads 0 and
// a write does nothing. No read has a side effect; a write repeated by the
// card's control path does what it did once.
//   PROF_HIN_INFO      (read) [15:0] prof_hin's bits (0: none), [16] LATE: the
//                      simulator's prof_hin_late, sticky until its reset (a
//                      value applied after an instance had reached a cycle it
//                      moved in or out of a window: the counts of that window
//                      are then not exact).
//   PROF_HIN_CTRL      write [0] 1: APPLY: prof_hin takes the staged words, all
//                      in one host cycle (a value of several words never
//                      reaches the simulator in part); read [0] the staged
//                      words are the value applied.
//   PROF_ASSERT        (read) [0] FAILED: the simulator's prof_assert, sticky
//                      until its reset (an assert failed; the simulator holds
//                      itself, prof_hold), [1] PRESENT (FOLDSIM_PROF_ASSERT).
//   PROF_HIN_WORD(i)   the staged value's word i (bits 32i+31 .. 32i), i < 32;
//                      applied by PROF_HIN_CTRL. Reads give the staged word.
// The kernel's reset sets the staged and applied value to 0; the simulator
// side's reset keeps them (the host's, as the settings above).
`define FOLDSIM_REG_PROF_HIN_INFO     16'h2060
`define FOLDSIM_REG_PROF_HIN_CTRL     16'h2064
`define FOLDSIM_REG_PROF_ASSERT       16'h2068
`define FOLDSIM_REG_PROF_HIN_WORD(i)  (16'h2080 + 16'(4 * (i)))

`define FOLDSIM_CMD_NONE        3'd0
`define FOLDSIM_CMD_DCR_WRITE   3'd1
`define FOLDSIM_CMD_DCR_READ    3'd2
`define FOLDSIM_CMD_START       3'd3
`define FOLDSIM_CMD_RESET       3'd4

`endif // FOLDSIM_REGS_VH
