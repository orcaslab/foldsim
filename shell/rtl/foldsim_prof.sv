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

`include "foldsim_regs.vh"

// The profile stream's registers (FOLDSIM_PROFILE): the simulator's sampling
// inputs (prof_enable, prof_mask, prof_phase) and a FIFO of the 64-bit words
// of its profile stream (prof_valid / prof_ready / prof_bits: a record a
// header word and its payload words, tools/foldsim/foldsim_profile.py) that
// the host pops by MMIO, in the kernel's control space from
// FOLDSIM_REG_PROF_BASE (see foldsim_regs.vh). A kernel whose simulator was
// built without --profile has none of this: the kernel's top instantiates it
// only with FOLDSIM_PROF_TICK_BITS (foldsim_sim.vh).
//
//   - The settings are registers that drive the simulator's inputs
//     directly. The simulator reads them at every instance's state pass, so
//     they are meant to change only while the target takes no step (the
//     interface's rule): stopped (the control endpoint's CTRL run bit
//     clear), held (FoldScout's CFG_CTRL hold) or in the simulator's reset.
//     The block does not enforce it: a stopped simulator may already have
//     taken some instances' state passes of the cycle it stopped in (those
//     before its first read of the endpoint's tokens in the frame), so a
//     change at a stop can leave that one cut without those instances' rows;
//     a change while it runs, the cut of the cycle it lands in. Every row
//     that is sent is exact either way, and the counters are cumulative
//     (a missing row costs time resolution, never counts). Holding a change
//     back to a point the block could tell is safe would need the
//     simulator's frame boundaries, which the kernel does not see.
//   - The reset values: enable 0 (a kernel samples nothing until the host
//     says so), mask all ones (a sample only at T == phase: the longest
//     period), phase 0.
//   - The FIFO takes a word whenever it has room: prof_ready = not full.
//     The simulator never stalls for the stream (v1): with the FIFO full its
//     own queues fill and it drops whole rows, counting them (prof_lost,
//     prof_lost_count; PROF_STATUS LOST, PROF_LOST). So a host that drains
//     too slowly loses rows, never words of a row: the stream stays
//     decodable.
//   - The FIFO is a RAM of 2^DEPTH_LOG2 words (block RAM: one write and one
//     registered read port) and two registers in front of it (the head and
//     the word after it), fetched into ahead, so the head is always the
//     oldest word, a pop costs no wait and a word can leave every host cycle
//     (the ring). Words = RAM + the fetch in flight + the two registers.
//   - Reads have no side effect (version 2): the card's control path reads
//     more than the register asked for (a read in the window of PROF_STATUS
//     to PROF_WORD_HI was seen to read PROF_WORD_HI too, T2 card run
//     1203_042935), so a pop on a read lost words there. A host reads
//     PROF_WORD_LO and PROF_WORD_HI (0 when the FIFO is empty), then pops
//     the head by WRITING PROF_WORDS with the pops so far plus one: a write
//     of any other value pops nothing, so a write the path repeats pops
//     once. PROF_WORDS (read) counts the pops since the kernel's reset.
//   - The kernel's reset resets the block. The simulator side's reset
//     (`sim_reset`: the kernel's, or a FoldScout apply's tgt_reset)
//     empties the FIFO too, as the simulator restarts its target cycles
//     and its own queues: a run after it starts from an empty stream, its
//     ticks from 0. The settings and PROF_WORDS are kept (the host's own).
//   - C10 (HOLD_AT: a simulator built with --hold-at): PROF_HOLD_CTRL's
//     enable and PROF_HOLD_AT drive hold_at_enable and hold_at_cycle; the
//     simulator holds itself (prof_hold, ANDed into `advance` by the kernel's
//     top) at the frame boundary after HOLD_AT frames, exactly: PROF_FRAMES
//     reads its frames started (hold_at_frames), HOLD_CTRL [1] hold_at_held.
//     (SNAP: with --snapshot-port) a write of PROF_SNAP_CTRL [0] pulses
//     snap_start for a host cycle: the simulator, held, sweeps its stores
//     onto its own profile stream (records of kind 6, in this FIFO and the
//     ring like every other record); [0] of a read is snap_done. Without
//     them the registers read 0 and their ports are tied off. The kernel's
//     reset clears them; the simulator side's leaves them (a hold set
//     before a FoldScout apply holds the run after it).
//   - C7 (HIN_BITS: a simulator with a host window, its input prof_hin):
//     the host stages the value word by word (PROF_HIN_WORD) and applies it
//     (PROF_HIN_CTRL [0]): prof_hin takes all of it in one host cycle, so the
//     simulator never sees a value in part; a repeated apply gives the same
//     value. PROF_HIN_INFO [16] is the simulator's prof_hin_late. C9 (ASSERT:
//     --profile-assert-stop): PROF_ASSERT [0] is its sticky prof_assert.
//     Without them the registers read 0 and the ports are tied off. The
//     kernel's reset zeroes the staged and applied value; the simulator
//     side's keeps them.
module foldsim_prof #(
    // The simulator's tick bits (foldsim_sim.vh FOLDSIM_PROF_TICK_BITS): the
    // width of prof_mask and prof_phase.
    parameter TICK_BITS  = 16,
    // log2 of the FIFO's words in RAM.
    parameter DEPTH_LOG2 = 10,
    // C6 bulk path (FOLDSIM_PROF_RING): the ring in device memory
    // (foldsim_prof_ring) on the master below; 0: none (the master's ports
    // are left unconnected).
    parameter RING       = 0,
    parameter DATA_W     = 512,
    parameter ADDR_W     = 64,
    parameter ID_W       = 1,
    // C10: the simulator's hold_at_* ports (FOLDSIM_PROF_HOLD_AT) and its
    // readout's start / done (FOLDSIM_PROF_SNAP); 0: none.
    parameter HOLD_AT    = 0,
    parameter SNAP       = 0,
    // C7: prof_hin's bits (FOLDSIM_PROF_HIN_BITS; 0: none, the port is 1 bit
    // and unused); C9: the simulator's prof_assert (FOLDSIM_PROF_ASSERT).
    parameter HIN_BITS   = 0,
    parameter ASSERT     = 0,
    localparam HIN_W     = HIN_BITS > 0 ? HIN_BITS : 1
) (
    input  wire          clk,
    input  wire          reset,
    // The simulator side's reset (the simulator's hostReset).
    input  wire          sim_reset,

    // The block's registers, as foldsim_axil_split decodes them: a write of
    // `wa` (a byte offset from FOLDSIM_REG_PROF_BASE), and a read of `ra`
    // whose data is `rdata` the host cycle after.
    input  wire          wr,
    input  wire [11:0]   wa,
    /* verilator lint_off UNUSEDSIGNAL */
    input  wire [31:0]   wdata,
    /* verilator lint_on UNUSEDSIGNAL */
    input  wire          rd,
    input  wire [11:0]   ra,
    output reg  [31:0]   rdata,

    // The simulator's profile ports.
    output wire                 prof_enable,
    // C6: the simulator's trace_enable (PROF_CTRL bit 1; a simulator with
    // trace records, FOLDSIM_PROF_TRACE, reads it; else unconnected).
    output wire                 trace_enable,
    output wire [TICK_BITS-1:0] prof_mask,
    output wire [TICK_BITS-1:0] prof_phase,
    input  wire                 prof_valid,
    output wire                 prof_ready,
    input  wire [63:0]          prof_bits,
    input  wire                 prof_lost,
    input  wire [31:0]          prof_lost_count,

    // C10 (HOLD_AT, SNAP; else unconnected or tied).
    output wire                 hold_at_enable,
    output wire [63:0]          hold_at_cycle,
    input  wire                 hold_at_held,
    input  wire [63:0]          hold_at_frames,
    output wire                 snap_start,
    input  wire                 snap_done,

    // C7 (HIN_BITS) and C9 (ASSERT; else unconnected or tied).
    output wire [HIN_W-1:0]     prof_hin,
    input  wire                 prof_hin_late,
    input  wire                 prof_assert,

    // The ring's master (RING; write channels).
    output wire                 m_awvalid,
    input  wire                 m_awready,
    output wire [ADDR_W-1:0]    m_awaddr,
    output wire [ID_W-1:0]      m_awid,
    output wire [7:0]           m_awlen,
    output wire                 m_wvalid,
    input  wire                 m_wready,
    output wire [DATA_W-1:0]    m_wdata,
    output wire [DATA_W/8-1:0]  m_wstrb,
    output wire                 m_wlast,
    input  wire                 m_bvalid,
    output wire                 m_bready
);
    if (TICK_BITS < 1 || TICK_BITS > 32 || DEPTH_LOG2 < 1 || DEPTH_LOG2 > 22) begin : g_size
        $error("foldsim_prof: 1 to 32 tick bits, a FIFO of 2^1 to 2^22 words");
    end
    if (HIN_BITS < 0 || HIN_BITS > 32 * 32) begin : g_hin_size
        $error("foldsim_prof: prof_hin of at most 32 words (PROF_HIN_WORD)");
    end
    localparam DEPTH = 1 << DEPTH_LOG2;
    localparam AW = DEPTH_LOG2;

    // ---- Settings ----
    reg                 enable_r, trace_r;
    reg [TICK_BITS-1:0] mask_r, phase_r;
    reg [63:0]          ring_base;
    reg [4:0]           ring_log2;
    reg [31:0]          ring_rp;
    wire [31:0]         ring_wp;
    assign prof_enable = enable_r;
    assign trace_enable = trace_r;
    assign prof_mask   = mask_r;
    assign prof_phase  = phase_r;
    reg                 hold_en_r, snap_go;
    reg [63:0]          hold_at_r;
    assign hold_at_enable = HOLD_AT != 0 && hold_en_r;
    assign hold_at_cycle  = HOLD_AT != 0 ? hold_at_r : 64'd0;
    assign snap_start     = SNAP != 0 && snap_go;
    // C7: the staged value and the one applied (prof_hin), whole words.
    localparam HIN_WORDS = (HIN_W + 31) / 32;
    reg [32*HIN_WORDS-1:0] hin_staged, hin_applied;
    assign prof_hin = HIN_BITS > 0 ? hin_applied[HIN_W-1:0] : '0;
    wire [4:0] hin_word = 5'((wa - 12'(`FOLDSIM_REG_PROF_HIN_WORD(0) - `FOLDSIM_REG_PROF_BASE)) >> 2);
    wire [4:0] hin_rword = 5'((ra - 12'(`FOLDSIM_REG_PROF_HIN_WORD(0) - `FOLDSIM_REG_PROF_BASE)) >> 2);
    wire hin_wa = wa >= 12'(`FOLDSIM_REG_PROF_HIN_WORD(0) - `FOLDSIM_REG_PROF_BASE)
                  && wa < 12'(`FOLDSIM_REG_PROF_HIN_WORD(32) - `FOLDSIM_REG_PROF_BASE) && wa[1:0] == 2'd0;
    wire hin_ra = ra >= 12'(`FOLDSIM_REG_PROF_HIN_WORD(0) - `FOLDSIM_REG_PROF_BASE)
                  && ra < 12'(`FOLDSIM_REG_PROF_HIN_WORD(32) - `FOLDSIM_REG_PROF_BASE) && ra[1:0] == 2'd0;

    // ---- The FIFO ----
    (* ram_style = "block" *) reg [63:0] mem [DEPTH];
    reg [AW-1:0] wp, rp;
    reg [AW:0]   n_ram;          // words in the RAM, not yet fetched
    reg [63:0]   ram_q;          // the RAM's registered read
    reg          f_v;            // ram_q holds a word fetched the host cycle before
    reg [63:0]   hd, hd2;        // the head, and the word after it
    reg          hd_v, hd2_v;    // (hd2_v only with hd_v)
    wire         f_reset = reset | sim_reset;
    // The oldest word: the head, else the word arriving from the RAM.
    wire         cur_v = hd_v | f_v;
    wire [63:0]  cur   = hd_v ? hd : ram_q;
    // The MMIO pop: a write of PROF_WORDS with the pops so far plus one.
    reg [31:0]   popped;
    wire         wr_pop = wr & (wa == 12'(`FOLDSIM_REG_PROF_WORDS - `FOLDSIM_REG_PROF_BASE))
                          & (wdata == popped + 32'd1);
    // (The ring, while on, takes every word: an MMIO pop then pops nothing.)
    wire         ring_take;
    reg          ring_on;
    wire         pop   = (wr_pop & cur_v & ~ring_on) | ring_take;
    wire         push  = prof_valid & prof_ready;
    // The next word fetched while at most one word stays out of the RAM (the
    // registers and the word on its way hold two).
    wire [1:0]   out_n = 2'(hd_v) + 2'(hd2_v) + 2'(f_v) - 2'(pop);
    wire         fetch = (n_ram != 0) & (out_n < 2'd2);
    assign prof_ready  = (n_ram != (AW + 1)'(DEPTH));
    /* verilator lint_off UNUSEDSIGNAL */
    wire [31:0]  words = 32'(n_ram) + 32'(f_v) + 32'(hd_v) + 32'(hd2_v);
    /* verilator lint_on UNUSEDSIGNAL */

    always @(posedge clk) begin
        if (push)
            mem[wp] <= prof_bits;
        if (fetch)
            ram_q <= mem[rp];
    end

    always @(posedge clk) begin
        if (f_reset) begin
            wp    <= '0;
            rp    <= '0;
            n_ram <= '0;
            f_v   <= 1'b0;
            hd_v  <= 1'b0;
            hd2_v <= 1'b0;
        end else begin
            if (push)
                wp <= wp + 1'b1;
            if (fetch)
                rp <= rp + 1'b1;
            n_ram <= n_ram + (AW + 1)'(push) - (AW + 1)'(fetch);
            f_v   <= fetch;
            // The words out of the RAM, in order: the head, the word after
            // it, the one arriving (two at most); a pop takes the first.
            if (pop) begin
                if (hd2_v) begin
                    hd    <= hd2;
                    hd2_v <= 1'b0;
                end else if (hd_v & f_v) begin
                    hd    <= ram_q;
                end else begin
                    hd_v  <= 1'b0;
                end
            end else if (f_v) begin
                if (hd_v) begin
                    hd2   <= ram_q;
                    hd2_v <= 1'b1;
                end else begin
                    hd    <= ram_q;
                    hd_v  <= 1'b1;
                end
            end
        end
    end

    // ---- Writes, and the pops counted ----
    always @(posedge clk) begin
        if (reset) begin
            enable_r <= 1'b0;
            trace_r  <= 1'b0;
            mask_r   <= '1;
            phase_r  <= '0;
            popped   <= '0;
            ring_on  <= 1'b0;
            ring_base <= '0;
            ring_log2 <= 5'd9;
            ring_rp  <= '0;
            hold_en_r <= 1'b0;
            hold_at_r <= '0;
            snap_go  <= 1'b0;
            hin_staged  <= '0;
            hin_applied <= '0;
        end else begin
            if (HIN_BITS > 0 && wr && hin_wa && 32'(hin_word) < HIN_WORDS)
                hin_staged[32*hin_word +: 32] <= wdata;
            if (HIN_BITS > 0 && wr && wa == 12'(`FOLDSIM_REG_PROF_HIN_CTRL - `FOLDSIM_REG_PROF_BASE) && wdata[0])
                hin_applied <= hin_staged;
            snap_go <= 1'b0;
            if (wr)
                case (wa)
                12'(`FOLDSIM_REG_PROF_CTRL - `FOLDSIM_REG_PROF_BASE):  {trace_r, enable_r} <= wdata[1:0];
                12'(`FOLDSIM_REG_PROF_MASK - `FOLDSIM_REG_PROF_BASE):  mask_r   <= TICK_BITS'(wdata);
                12'(`FOLDSIM_REG_PROF_PHASE - `FOLDSIM_REG_PROF_BASE): phase_r  <= TICK_BITS'(wdata);
                12'(`FOLDSIM_REG_PROF_RING_CTRL - `FOLDSIM_REG_PROF_BASE): begin
                    ring_on <= wdata[0] & (RING != 0);
                    ring_rp <= '0;
                end
                12'(`FOLDSIM_REG_PROF_RING_BASE_LO - `FOLDSIM_REG_PROF_BASE): ring_base[31:0]  <= wdata;
                12'(`FOLDSIM_REG_PROF_RING_BASE_HI - `FOLDSIM_REG_PROF_BASE): ring_base[63:32] <= wdata;
                12'(`FOLDSIM_REG_PROF_RING_LOG2 - `FOLDSIM_REG_PROF_BASE):
                    ring_log2 <= wdata[4:0] < 5'd9 ? 5'd9 : (wdata[4:0] > 5'd30 ? 5'd30 : wdata[4:0]);
                12'(`FOLDSIM_REG_PROF_RING_RP - `FOLDSIM_REG_PROF_BASE): ring_rp <= wdata;
                12'(`FOLDSIM_REG_PROF_HOLD_CTRL - `FOLDSIM_REG_PROF_BASE):  hold_en_r <= wdata[0];
                12'(`FOLDSIM_REG_PROF_HOLD_AT_LO - `FOLDSIM_REG_PROF_BASE): hold_at_r[31:0]  <= wdata;
                12'(`FOLDSIM_REG_PROF_HOLD_AT_HI - `FOLDSIM_REG_PROF_BASE): hold_at_r[63:32] <= wdata;
                12'(`FOLDSIM_REG_PROF_SNAP_CTRL - `FOLDSIM_REG_PROF_BASE):  snap_go   <= wdata[0];
                default:;
                endcase
            if (pop & ~ring_on)
                popped <= popped + 32'd1;
        end
    end

    // ---- Reads ----
    always @(posedge clk) begin
        if (rd) begin
            rdata <= 32'd0;
            case (ra)
            12'(`FOLDSIM_REG_PROF_INFO - `FOLDSIM_REG_PROF_BASE):
                rdata <= {8'(`FOLDSIM_PROF_MAGIC), 8'(DEPTH_LOG2), 8'd2, 8'(TICK_BITS)};
            12'(`FOLDSIM_REG_PROF_CTRL - `FOLDSIM_REG_PROF_BASE):
                rdata <= {30'd0, trace_r, enable_r};
            12'(`FOLDSIM_REG_PROF_MASK - `FOLDSIM_REG_PROF_BASE):
                rdata <= 32'(mask_r);
            12'(`FOLDSIM_REG_PROF_PHASE - `FOLDSIM_REG_PROF_BASE):
                rdata <= 32'(phase_r);
            12'(`FOLDSIM_REG_PROF_STATUS - `FOLDSIM_REG_PROF_BASE):
                rdata <= {words[23:0], 6'd0, prof_lost, cur_v};
            12'(`FOLDSIM_REG_PROF_LOST - `FOLDSIM_REG_PROF_BASE):
                rdata <= prof_lost_count;
            12'(`FOLDSIM_REG_PROF_WORD_LO - `FOLDSIM_REG_PROF_BASE):
                rdata <= cur_v ? cur[31:0] : 32'd0;
            12'(`FOLDSIM_REG_PROF_WORD_HI - `FOLDSIM_REG_PROF_BASE):
                rdata <= cur_v ? cur[63:32] : 32'd0;
            12'(`FOLDSIM_REG_PROF_WORDS - `FOLDSIM_REG_PROF_BASE):
                rdata <= popped;
            12'(`FOLDSIM_REG_PROF_RING_CTRL - `FOLDSIM_REG_PROF_BASE):
                rdata <= {30'd0, RING != 0, ring_on};
            12'(`FOLDSIM_REG_PROF_RING_BASE_LO - `FOLDSIM_REG_PROF_BASE):
                rdata <= ring_base[31:0];
            12'(`FOLDSIM_REG_PROF_RING_BASE_HI - `FOLDSIM_REG_PROF_BASE):
                rdata <= ring_base[63:32];
            12'(`FOLDSIM_REG_PROF_RING_LOG2 - `FOLDSIM_REG_PROF_BASE):
                rdata <= 32'(ring_log2);
            12'(`FOLDSIM_REG_PROF_RING_WP - `FOLDSIM_REG_PROF_BASE):
                rdata <= ring_wp;
            12'(`FOLDSIM_REG_PROF_RING_RP - `FOLDSIM_REG_PROF_BASE):
                rdata <= ring_rp;
            12'(`FOLDSIM_REG_PROF_HOLD_CTRL - `FOLDSIM_REG_PROF_BASE):
                rdata <= {29'd0, HOLD_AT != 0, HOLD_AT != 0 && hold_at_held, hold_at_enable};
            12'(`FOLDSIM_REG_PROF_HOLD_AT_LO - `FOLDSIM_REG_PROF_BASE):
                rdata <= hold_at_cycle[31:0];
            12'(`FOLDSIM_REG_PROF_HOLD_AT_HI - `FOLDSIM_REG_PROF_BASE):
                rdata <= hold_at_cycle[63:32];
            12'(`FOLDSIM_REG_PROF_FRAMES_LO - `FOLDSIM_REG_PROF_BASE):
                rdata <= HOLD_AT != 0 ? hold_at_frames[31:0] : 32'd0;
            12'(`FOLDSIM_REG_PROF_FRAMES_HI - `FOLDSIM_REG_PROF_BASE):
                rdata <= HOLD_AT != 0 ? hold_at_frames[63:32] : 32'd0;
            12'(`FOLDSIM_REG_PROF_SNAP_CTRL - `FOLDSIM_REG_PROF_BASE):
                rdata <= {29'd0, SNAP != 0, 1'b0, SNAP != 0 && snap_done};
            12'(`FOLDSIM_REG_PROF_HIN_INFO - `FOLDSIM_REG_PROF_BASE):
                rdata <= {15'd0, HIN_BITS > 0 && prof_hin_late, 16'(HIN_BITS)};
            12'(`FOLDSIM_REG_PROF_HIN_CTRL - `FOLDSIM_REG_PROF_BASE):
                rdata <= {31'd0, HIN_BITS > 0 && hin_staged == hin_applied};
            12'(`FOLDSIM_REG_PROF_ASSERT - `FOLDSIM_REG_PROF_BASE):
                rdata <= {30'd0, ASSERT != 0, ASSERT != 0 && prof_assert};
            default:
                if (HIN_BITS > 0 && hin_ra && 32'(hin_rword) < HIN_WORDS)
                    rdata <= hin_staged[32*hin_rword +: 32];
            endcase
        end
    end

    // ---- The ring (C6) ----
    if (RING != 0) begin : g_ring
        foldsim_prof_ring #(.DATA_W (DATA_W), .ADDR_W (ADDR_W), .ID_W (ID_W)) ring (
            .clk (clk), .reset (reset), .on (ring_on), .base (ring_base), .log2 (ring_log2),
            .rp (ring_rp), .wp (ring_wp), .cur_v (cur_v), .cur (cur), .take (ring_take),
            .awvalid (m_awvalid), .awready (m_awready), .awaddr (m_awaddr), .awid (m_awid), .awlen (m_awlen),
            .wvalid (m_wvalid), .wready (m_wready), .wdata (m_wdata), .wstrb (m_wstrb), .wlast (m_wlast),
            .bvalid (m_bvalid), .bready (m_bready));
    end else begin : g_no_ring
        assign ring_take = 1'b0;
        assign ring_wp   = '0;
        assign {m_awvalid, m_awaddr, m_awid, m_awlen, m_wvalid, m_wdata, m_wstrb, m_wlast, m_bready} = '0;
    end
endmodule
