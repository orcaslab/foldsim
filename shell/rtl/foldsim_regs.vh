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

// The kernel's drain-then-reset (foldsim_afu_reset): the 32 bytes at 0x1000,
// past the 4 KiB the control endpoint decodes. A kernel without them reads
// its first registers there (0x1000 reads FOLDSIM_ID, not FOLDSIM_RST_ID),
// and the two words a host writes here fall on read-only registers of
// theirs: RST_CTRL on VERSION, RST_WDOG on STATUS. Every read of the block is
// free of side effects (a status query never starts, stops or clears
// anything); only writes of RST_CTRL and RST_WDOG act. The map is fixed: a
// host (the runtime, a card runner, vrtd) may rely on it.
//   RST_CTRL    write: [0] start a sequence; [1] clear the watchdog.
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

`define FOLDSIM_CMD_NONE        3'd0
`define FOLDSIM_CMD_DCR_WRITE   3'd1
`define FOLDSIM_CMD_DCR_READ    3'd2
`define FOLDSIM_CMD_START       3'd3
`define FOLDSIM_CMD_RESET       3'd4

`endif // FOLDSIM_REGS_VH
