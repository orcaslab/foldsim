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

// The foldsim simulator's register map (shell/rtl/foldsim_regs.vh).
// Byte offsets on the kernel's AXI4-Lite control port. 0x040-0x0BF is left
// empty: on the V80 the PCIe block's MSI-X table sits at that offset of the BAR
// the first kernel is mapped at, and answers those accesses itself.

#pragma once

#define FOLDSIM_ID              0x464F4C44u
#define FOLDSIM_VERSION         6u

#define FOLDSIM_REG_ID          0x000u
#define FOLDSIM_REG_VERSION     0x004u
#define FOLDSIM_REG_CTRL        0x008u  // bit 0: the target runs
#define FOLDSIM_REG_STATUS      0x00Cu
#define FOLDSIM_REG_CMD_ADDR    0x010u  // DCR address of the next command
#define FOLDSIM_REG_CMD_DATA    0x014u  // DCR data, or reset cycles
#define FOLDSIM_REG_CMD         0x018u  // write: queue a FOLDSIM_CMD_*
#define FOLDSIM_REG_DCR_RSP     0x01Cu  // the last DCR read's response
#define FOLDSIM_REG_TCYCLES_LO  0x020u  // target cycles since the kernel's reset
#define FOLDSIM_REG_TCYCLES_HI  0x024u
#define FOLDSIM_REG_HCYCLES_LO  0x028u  // host (kernel clock) cycles
#define FOLDSIM_REG_HCYCLES_HI  0x02Cu
#define FOLDSIM_REG_MSTALL_LO   0x030u  // host cycles waiting for device memory
#define FOLDSIM_REG_MSTALL_HI   0x034u
#define FOLDSIM_REG_NUM_CLASSES 0x038u  // classes of threaded models
// The virtual memories' telemetry (foldsim_vmem): write a controller's index to VMEM_TEL_SEL, then read its counters
// at VMEM_TEL(c) (lo, hi: 48 bits). VMEM_TEL_SEL reads [15:0] the controllers, [23:16] the counters each, [31:24] their
// bits; zero on images without them. Counters from the kernel's reset.
#define FOLDSIM_REG_VMEM_TEL_SEL 0x03Cu
#define FOLDSIM_REG_VMEM_TEL(c) (0x448u + 8u * (c))
enum {
  FOLDSIM_VMEM_TEL_RD,      // reads taken
  FOLDSIM_VMEM_TEL_WR,      // writes taken
  FOLDSIM_VMEM_TEL_LOCAL,   // reads answered on chip (host cache, write buffer, known-zero row)
  FOLDSIM_VMEM_TEL_FETCH,   // row fetches (AXI AR)
  FOLDSIM_VMEM_TEL_WB,      // write-backs (AXI AW)
  FOLDSIM_VMEM_TEL_STALL,   // host cycles with no room for the simulator
  FOLDSIM_VMEM_TEL_BUSY,    // host cycles with a read on AXI
  FOLDSIM_VMEM_NUM_TEL
};
#define FOLDSIM_REG_MEM_BASE_LO 0x0C0u  // device address of target address 0
#define FOLDSIM_REG_MEM_BASE_HI 0x0C4u
// [7:0]: idle slots the kernel puts in the simulator's frames, in 256ths of its
// host cycles (pseudo-random). A simulator built without --bubbles keeps it 0.
#define FOLDSIM_REG_BUBBLE      0x0C8u
// The simulator's virtual memories (foldsim --virtual-memories), kept in device
// memory behind the kernel's foldsim_vmem controllers. VMEM_BYTES (read only):
// the bytes they need, 0 for none. VMEM_BASE: where they are, 4 KiB aligned.
// Until its high word is written the simulator issues them nothing and takes
// no step; a write of its low word stops them again and moves the region:
// the controllers finish the requests taken, write the old region's dirty
// rows back to it and forget its rows, STATUS VMEM_MOVE set until they have. VMEM_ZERO (write only, at VMEM_BYTES' offset): 1 says
// the region holds zero in every row the simulator has not written since the
// kernel's reset (as after the runtime cleared it), and lets the controllers
// answer those rows on chip; 0 takes it back, as a reset or a write of
// VMEM_BASE_LO does. The runtime writes 0 before it changes the region.
#define FOLDSIM_REG_VMEM_BYTES   0x0CCu
#define FOLDSIM_REG_VMEM_ZERO    0x0CCu
#define FOLDSIM_REG_VMEM_BASE_LO 0x0D0u
#define FOLDSIM_REG_VMEM_BASE_HI 0x0D4u
#define FOLDSIM_REG_FINISH(c)   (0x100u + 8u * (c))  // threads of class c finished, lo/hi (c < 96)

// The memory model: each memory port's timing as a DRAM channel's banks
// (shell/rtl/foldsim_mem_bank.sv). Its settings take effect at the
// next target reset; a reset command's CMD_ADDR is the FOLDSIM_MEM_REFRESH_*
// the target has from that reset on. Times are DRAM clocks.
#define FOLDSIM_REG_MEM_REFRESH 0x0D8u  // read only: the FOLDSIM_MEM_REFRESH_* in effect
#define FOLDSIM_REG_MEM_CAPS    0x0DCu  // read only: FOLDSIM_MEM_CAPS_*
#define FOLDSIM_REG_MEM_CLOCK   0x0E0u  // [15:0] data rate (MT/s), [31:16] core clock (MHz)
#define FOLDSIM_REG_MEM_LATENCY 0x0E4u  // fixed read latency, target cycles
#define FOLDSIM_REG_MEM_QUEUE   0x0E8u  // [15:0] requests in flight (0: slots only),
                                        // [23:16] read queue, [31:24] write queue (bursts)
#define FOLDSIM_REG_MEM_GEOM    0x0ECu  // log2 of: [1:0] pseudo-channels, [3:2] bank groups,
                                        // [5:4] banks per group, [9:6] bursts per row,
                                        // [11:10] bursts per row visit; [12] two-clock ACT
#define FOLDSIM_REG_MEM_WMARK   0x0F0u  // write bursts: [7:0] to writes at, [15:8] back below
#define FOLDSIM_REG_MEM_REFI    0x0F4u  // refresh: DRAM clocks from one to the next
#define FOLDSIM_REG_MEM_RFC     0x0F8u  // refresh: DRAM clocks a refreshed bank may not activate
// VMEM_BYTES' high word (read only): the virtual memories' space past 4 GiB;
// 0 below it, and in kernels without the register (reads of unknown offsets are 0).
#define FOLDSIM_REG_VMEM_BYTES_HI 0x0FCu
#define FOLDSIM_REG_MEM_TIMING(i) (0x400u + 4u * (i))  // FOLDSIM_MEM_T_*, 12 bits each
#define FOLDSIM_REG_MEM_STATS(p, i) (0x800u + 0x40u * (p) + 8u * (i))  // port p's FOLDSIM_MEM_STAT_*, lo/hi (p < 32)
#define FOLDSIM_REG_MEM_AXI(p, i) (0x480u + 0x20u * (p) + 4u * (i))  // port p's FOLDSIM_MEM_AXI_*, 32 bits (p < 24)
#define FOLDSIM_REG_MEM_DBG(p)    (0x780u + 4u * (p))  // port p's stall-reason word, FOLDSIM_MEM_DBG_* (p < 32)

#define FOLDSIM_MEM_REFRESH_OFF  0u
#define FOLDSIM_MEM_REFRESH_BANK 1u  // per bank, the banks in turn
#define FOLDSIM_MEM_REFRESH_ALL  3u  // all banks at once

#define FOLDSIM_MEM_CAPS_PORTS(c)   ((c) & 0xffu)                       // memory ports (at most 32), a channel each
#define FOLDSIM_MEM_CAPS_HORIZON(c) (1u << ((((c) >> 8) & 0xfu) + 4u))  // ring, DRAM clocks
#define FOLDSIM_MEM_CAPS_SLOTS(c)   (((c) >> 12) & 0xffu)               // read slots per port
#define FOLDSIM_MEM_CAPS_TIME_W(c)  ((((c) >> 28) & 0xfu) + 12u)        // timing bits

enum {
  FOLDSIM_MEM_T_BL, FOLDSIM_MEM_T_CCDS, FOLDSIM_MEM_T_CCDL, FOLDSIM_MEM_T_CL, FOLDSIM_MEM_T_CWL,
  FOLDSIM_MEM_T_RCDRD, FOLDSIM_MEM_T_RCDWR, FOLDSIM_MEM_T_RP, FOLDSIM_MEM_T_RAS, FOLDSIM_MEM_T_RC,
  FOLDSIM_MEM_T_RTP, FOLDSIM_MEM_T_WR, FOLDSIM_MEM_T_RRDS, FOLDSIM_MEM_T_RRDL, FOLDSIM_MEM_T_FAW,
  FOLDSIM_MEM_T_WTRS, FOLDSIM_MEM_T_WTRL, FOLDSIM_MEM_T_RTW_EXTRA, FOLDSIM_MEM_NUM_TIMINGS
};

enum {
  FOLDSIM_MEM_STAT_READS, FOLDSIM_MEM_STAT_WRITES, FOLDSIM_MEM_STAT_HITS, FOLDSIM_MEM_STAT_MISSES,
  FOLDSIM_MEM_STAT_CONFLICTS, FOLDSIM_MEM_STAT_LATENCY, FOLDSIM_MEM_STAT_REFRESHES,
  FOLDSIM_MEM_STAT_FULL, FOLDSIM_MEM_NUM_STATS
};
// Device-memory telemetry per port (32-bit, from reset): AR / R / AW / W / B handshakes, host cycles with no R while
// reads are in memory, host cycles with R offered and not taken, and the occupancy now ([7:0] reads queued for memory,
// [15:8] reads in memory, [23:16] writes in memory, [31:24] write data held).
enum {
  FOLDSIM_MEM_AXI_AR, FOLDSIM_MEM_AXI_R, FOLDSIM_MEM_AXI_AW, FOLDSIM_MEM_AXI_W, FOLDSIM_MEM_AXI_B,
  FOLDSIM_MEM_AXI_R_STARVE, FOLDSIM_MEM_AXI_R_WAIT, FOLDSIM_MEM_AXI_OCC, FOLDSIM_MEM_NUM_AXI
};
// A port's stall-reason word (foldsim_mem dbg), as of the host cycle before it is read: why the target cycle has not
// finished. Reads zero on images without it.
#define FOLDSIM_MEM_DBG_R_OK        (1u << 0)   // R's data is in for every candidate offered
#define FOLDSIM_MEM_DBG_BANK_DONE   (1u << 1)   // the bank model's DRAM clocks of the cycle are done
#define FOLDSIM_MEM_DBG_HAVE_ALL    (1u << 2)   // every input token is in
#define FOLDSIM_MEM_DBG_DONE_ALL    (1u << 3)   // every output token is taken
#define FOLDSIM_MEM_DBG_FULL_WAIT   (1u << 4)   // a write waits for memory's room
#define FOLDSIM_MEM_DBG_DRAIN_WAIT  (1u << 5)   // a reset cycle waits for memory
#define FOLDSIM_MEM_DBG_RREADY_IN   (1u << 6)   // R's ready the bank model needs is in
#define FOLDSIM_MEM_DBG_STALL       (1u << 7)
#define FOLDSIM_MEM_DBG_C_VALID(w)  (((w) >> 8) & 0xfu)    // the R candidates offered
#define FOLDSIM_MEM_DBG_C_ARR(w)    (((w) >> 12) & 0xfu)   // those whose data is in
#define FOLDSIM_MEM_DBG_A_STATE(w)  (((w) >> 16) & 0x7u)   // the clock engine's state
#define FOLDSIM_MEM_DBG_STATE(w)    (((w) >> 19) & 0xfu)   // the reservations engine's state
#define FOLDSIM_MEM_DBG_WAIT_LAG    (1u << 23)  // the clock waits for the reservations' lag
#define FOLDSIM_MEM_DBG_WAIT_ROOM   (1u << 24)  // the clock waits for buffer room
#define FOLDSIM_MEM_DBG_CAUGHT      (1u << 25)  // the reservations have caught up with the clock
#define FOLDSIM_MEM_DBG_LAG_NEG     (1u << 26)
#define FOLDSIM_MEM_DBG_INGRESS     (1u << 27)  // the ingress queue holds a request
#define FOLDSIM_MEM_DBG_HEAD_ROOM   (1u << 28)  // its head has room in its buffer
#define FOLDSIM_MEM_DBG_NO_CREDIT   (1u << 29)  // no DRAM-clock credit left this cycle
#define FOLDSIM_MEM_DBG_FAST_ROOM   (1u << 30)  // the fast path waits for room
#define FOLDSIM_MEM_DBG_ERROR       (1u << 31)

// The kernel's drain-then-reset (foldsim_afu_reset), 0x1000-0x101F (foldsim_regs.vh has the fields). A kernel without
// it reads FOLDSIM_ID at FOLDSIM_REG_RST_ID; the words written here fall on its read-only VERSION and STATUS.
#define FOLDSIM_RST_ID              0x46525354u
#define FOLDSIM_REG_RST_ID          0x1000u
#define FOLDSIM_REG_RST_CTRL        0x1004u  // write: FOLDSIM_RST_GO, FOLDSIM_RST_WDOG_CLEAR, FOLDSIM_RST_PARK
#define FOLDSIM_REG_RST_STATUS      0x1008u
#define FOLDSIM_REG_RST_WDOG        0x100Cu  // [15:0] limit (65,536 host cycles); reads [31:16] the count now
#define FOLDSIM_REG_RST_GATES       0x1010u
#define FOLDSIM_REG_RST_BUSY        0x1014u
#define FOLDSIM_REG_RST_REFUSED     0x1018u
#define FOLDSIM_REG_RST_CYCLES      0x101Cu
// The device-memory masters' windows (foldsim_regs.vh): master i adds MWIN(i) (4 KiB aligned) to every address. They
// read zero when the kernel is configured, or the kernel's defaults for its region masters ([platform]
// mem_window_stride), until the host writes them.
#define FOLDSIM_REG_MWIN_INFO       0x1020u
#define FOLDSIM_REG_MWIN(i)         (0x1100u + 8u * (i))
#define FOLDSIM_MWIN_MAX            32u
#define FOLDSIM_MWIN_N(w)           ((w) & 0xffu)          // masters with a window
#define FOLDSIM_MWIN_PORTS(w)       (((w) >> 8) & 0xffu)   // the memory ports' masters, first
#define FOLDSIM_MWIN_REGION(w)      (((w) >> 16) & 0xffu)  // the virtual memories' region masters, next
#define FOLDSIM_MWIN_AFTER(w)       (((w) >> 24) & 0xffu)  // the masters after them (the profile ring's)
// (The direct HBM masters m_axi_hbm_<p> with windows: window PORTS + REGION + AFTER + p, up to N.)
#define FOLDSIM_RST_GO              0x1u
#define FOLDSIM_RST_WDOG_CLEAR      0x2u
#define FOLDSIM_RST_PARK            0x4u  // a sequence ending with the masters isolated (before a design load)
#define FOLDSIM_RST_STATUS_BUSY      (1u << 0)
#define FOLDSIM_RST_STATUS_DONE      (1u << 1)
#define FOLDSIM_RST_STATUS_REFUSED   (1u << 2)
#define FOLDSIM_RST_STATUS_UNSETTLED (1u << 3)
#define FOLDSIM_RST_STATUS_DIRTY     (1u << 4)
#define FOLDSIM_RST_STATUS_DRAINED   (1u << 5)
#define FOLDSIM_RST_STATUS_WDOG      (1u << 6)
#define FOLDSIM_RST_STATUS_ISOLATED  (1u << 7)
#define FOLDSIM_RST_STATUS_STEP(s)   (((s) >> 8) & 0xfu)
#define FOLDSIM_RST_STATUS_ACTIVE    (1u << 12)
#define FOLDSIM_RST_STATUS_CTL_LOST  (1u << 13)  // a control-endpoint access timed out (answered here)
#define FOLDSIM_RST_STATUS_COUNT(s)  ((s) >> 16)

// FoldScout's configuration registers (shell/rtl/foldsim_cfg.sv), in a kernel whose simulator has run-time inputs
// (instance counts, pipeline latencies, reset chains' depths, sizes, inputs: foldsim_sim.json `foldscout`, whose
// `inputs` are input i in order). From FOLDSIM_REG_CFG_BASE of the control port (16 address bits). A kernel without
// them: the control endpoint decodes 12 bits, so CFG_INFO reads FOLDSIM_ID there; FOLDSIM_CFG_PRESENT tells.
//
// A configuration: set CFG_CTRL hold and wait for CFG_STATUS HELD (at once: no target cycle is needed, so a simulator
// that takes no step -- one refusing a value, stalled, waiting on memory -- is configured all the same; the target is
// in reset from its next cycle, TARGET_HELD); write the values; clear hold, which applies them, again needing no target
// cycle (the kernel's target side reset with them, as the
// kernel's reset does: the simulator, the memory endpoints, the control endpoint's tokens and current command; the
// target's reset counted again from its start; the virtual memories' controllers and static ports reset too, their
// dirty rows written back); wait for APPLYING to clear (every controller drained). Device memory then holds what the
// previous configuration left: restore the target's image as after the kernel's reset, and, with virtual memories or
// static ports, place their region again (VMEM_BASE_LO, VMEM_BASE_HI; VMEM_ZERO once it is clear), since the apply
// unplaces it as the kernel's reset does; then STATUS BUSY covers the target's reset. A value written while the
// target is not held, or one not legal, is ignored and sets ERROR with its cause.
#define FOLDSIM_REG_CFG_BASE      0x3000u
#define FOLDSIM_REG_CFG_INFO      0x3000u  // read: [15:0] inputs, [23:16] version, [31:24] FOLDSIM_CFG_MAGIC
#define FOLDSIM_REG_CFG_CTRL      0x3004u  // [0] hold the target in reset; clearing it applies the values
#define FOLDSIM_REG_CFG_STATUS    0x3008u  // read: FOLDSIM_CFG_STATUS_*; write 1s to clear ERROR and its causes
#define FOLDSIM_REG_CFG_APPLIES   0x300Cu  // read: configurations applied since the kernel's reset
#define FOLDSIM_REG_CFG_VALUE(i)  (0x3100u + 4u * (i))   // input i's value (the next apply's), i < 64
#define FOLDSIM_REG_CFG_DESC(i, w) (0x3200u + 16u * (i) + 4u * (w))  // input i's descriptor word w (read)
#define FOLDSIM_REG_CFG_LIST(k)   (0x3800u + 4u * (k))   // listed value k (read), k < 256
#define FOLDSIM_CFG_MAGIC         0xC5u
#define FOLDSIM_CFG_PRESENT(info) (((info) >> 24) == FOLDSIM_CFG_MAGIC)
#define FOLDSIM_CFG_INPUTS(info)  ((info) & 0xffffu)
#define FOLDSIM_CFG_CTRL_HOLD     0x1u
#define FOLDSIM_CFG_STATUS_HELD      0x1u   // hold is set: values may be written
#define FOLDSIM_CFG_STATUS_APPLYING  0x2u   // the values are being applied
#define FOLDSIM_CFG_STATUS_ERROR     0x4u   // sticky: a value written was ignored, because
#define FOLDSIM_CFG_STATUS_NOT_HELD  0x8u   //   hold was not set (or a value was being applied),
#define FOLDSIM_CFG_STATUS_RANGE     0x10u  //   or it was not legal
#define FOLDSIM_CFG_STATUS_TARGET_HELD 0x20u  // a target cycle in reset has come since hold (a report only)
// Descriptor words: 0 FOLDSIM_CFG_DESC_*(w0), 1 least legal value, 2 most, 3 default (the design as elaborated).
#define FOLDSIM_CFG_DESC_WIDTH(w)   ((w) & 0xffu)          // bits
#define FOLDSIM_CFG_DESC_KIND(w)    (((w) >> 8) & 0xfu)    // FOLDSIM_CFG_KIND_*
#define FOLDSIM_CFG_DESC_NVALUES(w) (((w) >> 16) & 0xffu)  // listed values (0: any in the range)
#define FOLDSIM_CFG_DESC_VOFF(w)    (((w) >> 24) & 0xffu)  // the first in CFG_LIST
enum {
  FOLDSIM_CFG_KIND_COUNT,    // count_<model>: the model's instances
  FOLDSIM_CFG_KIND_LATENCY,  // latency_<model>_fold<k>: a folded pipeline's latency, target cycles
  FOLDSIM_CFG_KIND_CHAIN,    // latency_<model>_chain<c>: a reset chain group's depth
  FOLDSIM_CFG_KIND_SIZE,     // param_<NAME>: a size parameter's value, one of those listed
  FOLDSIM_CFG_KIND_INPUT     // <model>_<input>, or a port of its own: an input's value
};

// The profile stream's registers (shell/rtl/foldsim_prof.sv), in a kernel whose simulator was built with --profile
// (FOLDSIM_PROFILE; foldsim_sim.json `profile`). From FOLDSIM_REG_PROF_BASE of the control port. A kernel without
// them: PROF_INFO aliases FOLDSIM_REG_ID; FOLDSIM_PROF_PRESENT tells. The stream is the simulator's 64-bit words (a
// record a header word and its payload words: tools/foldsim/foldsim_profile.py), kept in a FIFO the host pops by
// MMIO (shell/include/foldsim_prof.h).
//
// Sampling: a row of every instance at each target cycle T with ((T ^ PHASE) & MASK) == 0, T counted from the
// simulator's reset (the kernel's, or a FoldScout apply's). Set MASK, PHASE and CTRL enable while the target takes no
// step (stopped: FOLDSIM_REG_CTRL 0; or held: FOLDSIM_REG_CFG_CTRL hold). The cut of the cycle the target stopped in
// (T = TCYCLES + 1, TCYCLES as it stopped) may then lack instances that took their state pass of it before they
// waited for the control endpoint's tokens; every row is exact all the same, and counters are cumulative. The
// simulator never stalls for the stream: with the FIFO full, rows are dropped and counted (LOST).
#define FOLDSIM_REG_PROF_BASE     0x2000u
#define FOLDSIM_REG_PROF_INFO     0x2000u  // read: [7:0] tick bits, [15:8] version, [23:16] log2 FIFO words, [31:24] magic
#define FOLDSIM_REG_PROF_CTRL     0x2004u  // [0] enable sampling, [1] trace records
#define FOLDSIM_REG_PROF_MASK     0x2008u  // prof_mask (low tick bits); reset: all ones
#define FOLDSIM_REG_PROF_PHASE    0x200Cu  // prof_phase (low tick bits); reset: 0
#define FOLDSIM_REG_PROF_STATUS   0x2010u  // read: FOLDSIM_PROF_STATUS_*
#define FOLDSIM_REG_PROF_LOST     0x2014u  // read: rows dropped since the simulator's reset
#define FOLDSIM_REG_PROF_WORD_LO  0x2018u  // read: the head word's low half
#define FOLDSIM_REG_PROF_WORD_HI  0x201Cu  // read: its high half (0 when empty); no read pops (version 2)
#define FOLDSIM_REG_PROF_WORDS    0x2020u  // read: words popped since the kernel's reset; write that + 1: pop the head
#define FOLDSIM_PROF_MAGIC        0x50u
#define FOLDSIM_PROF_PRESENT(info)    (((info) >> 24) == FOLDSIM_PROF_MAGIC)
#define FOLDSIM_PROF_TICK_BITS(info)  ((info) & 0xffu)
#define FOLDSIM_PROF_VERSION(info)    (((info) >> 8) & 0xffu)
#define FOLDSIM_PROF_POP_VERSION      2u  // from it, no read pops: a write of PROF_WORDS (pops + 1) does
#define FOLDSIM_PROF_DEPTH_LOG2(info) (((info) >> 16) & 0xffu)
#define FOLDSIM_PROF_CTRL_ENABLE      0x1u
#define FOLDSIM_PROF_CTRL_TRACE       0x2u  // C6: trace records (trace_enable)
// C6: the ring in device memory (foldsim_prof_ring.sv, a kernel with FOLDSIM_PROF_RING): see foldsim_regs.vh.
#define FOLDSIM_REG_PROF_RING_CTRL    0x2030u  // [0] on (zeroes WP, RP), read [1] the kernel has a ring
#define FOLDSIM_REG_PROF_RING_BASE_LO 0x2034u
#define FOLDSIM_REG_PROF_RING_BASE_HI 0x2038u
#define FOLDSIM_REG_PROF_RING_LOG2    0x203Cu  // log2 of its 64-bit words, 9 to 30
#define FOLDSIM_REG_PROF_RING_WP      0x2040u  // (read) words written and acknowledged, mod 2^32
#define FOLDSIM_REG_PROF_RING_RP      0x2044u  // (host) words read, mod 2^32
#define FOLDSIM_PROF_RING_ON          0x1u
#define FOLDSIM_PROF_RING_PRESENT     0x2u
// C10: a held simulator's state (a simulator built with --hold-at; its readout, --snapshot-port, on the stream as
// records of kind 6: foldsim_profile.py snapshot). See foldsim_regs.vh.
#define FOLDSIM_REG_PROF_HOLD_CTRL    0x2048u  // [0] hold at HOLD_AT frames; read [1] held, [2] present
#define FOLDSIM_REG_PROF_HOLD_AT_LO   0x204Cu  // the frames (target cycles) to hold after, 64 bits
#define FOLDSIM_REG_PROF_HOLD_AT_HI   0x2050u
#define FOLDSIM_REG_PROF_FRAMES_LO    0x2054u  // (read) frames started since the simulator's reset
#define FOLDSIM_REG_PROF_FRAMES_HI    0x2058u
#define FOLDSIM_REG_PROF_SNAP_CTRL    0x205Cu  // write [0] start the readout (held only); read [0] done, [2] present
// C7 host values (a simulator with a host window: its input prof_hin) and C9 assert state (--profile-assert-stop):
// see foldsim_regs.vh. No read has a side effect; APPLY written twice applies the same staged value.
#define FOLDSIM_REG_PROF_HIN_INFO     0x2060u  // read: [15:0] prof_hin's bits (0: none), [16] LATE (sticky)
#define FOLDSIM_REG_PROF_HIN_CTRL     0x2064u  // write [0] apply the staged words; read [0] staged == applied
#define FOLDSIM_REG_PROF_ASSERT       0x2068u  // read: [0] an assert failed (sticky), [1] present
#define FOLDSIM_REG_PROF_HIN_WORD(i)  (0x2080u + 4u * (i))  // the staged value's word i, i < 32
#define FOLDSIM_PROF_HIN_MAX_WORDS    32u
#define FOLDSIM_PROF_HIN_BITS(info)   ((info) & 0xffffu)
#define FOLDSIM_PROF_HIN_LATE         0x10000u
#define FOLDSIM_PROF_HIN_APPLY        0x1u
#define FOLDSIM_PROF_HIN_APPLIED      0x1u
#define FOLDSIM_PROF_ASSERT_FAILED    0x1u
#define FOLDSIM_PROF_ASSERT_PRESENT   0x2u
#define FOLDSIM_PROF_HOLD_ENABLE      0x1u
#define FOLDSIM_PROF_HOLD_HELD        0x2u
#define FOLDSIM_PROF_HOLD_PRESENT     0x4u
#define FOLDSIM_PROF_SNAP_START       0x1u
#define FOLDSIM_PROF_SNAP_DONE        0x1u
#define FOLDSIM_PROF_SNAP_PRESENT     0x4u
#define FOLDSIM_PROF_STATUS_AVAIL     0x1u  // a word is in the FIFO
#define FOLDSIM_PROF_STATUS_LOST      0x2u  // a row was dropped since the simulator's reset
#define FOLDSIM_PROF_STATUS_WORDS(s)  ((s) >> 8)  // the words in the FIFO


#define FOLDSIM_STATUS_BUSY     0x1u  // queued, running, or memory in flight
#define FOLDSIM_STATUS_FULL     0x2u  // the command queue is full
#define FOLDSIM_STATUS_RSP      0x4u  // a DCR read has its response
#define FOLDSIM_STATUS_MEM_ERR  0x8u  // the target made a burst
#define FOLDSIM_STATUS_VMEM_MOVE 0x10u // the virtual memories' region move is under way

#define FOLDSIM_CMD_DCR_WRITE   1u
#define FOLDSIM_CMD_DCR_READ    2u
#define FOLDSIM_CMD_START       3u
#define FOLDSIM_CMD_RESET       4u
