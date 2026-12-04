// A frozen copy of shell/rtl/foldsim_prof.sv at version 1 (the high half's read popped the word), for
// test/Simulation/shell-profile-wide.test only: the failure a card's wide reads made of it, reproduced.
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
//   - A read of PROF_WORD_HI pops the head (a read is one strobe of
//     foldsim_axil_split, so one pop); a host reads PROF_WORD_LO first,
//     then PROF_WORD_HI. A read while the FIFO is empty is 0 and pops
//     nothing; PROF_WORDS counts the pops since the kernel's reset, so that
//     a host can tell it missed none.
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
    parameter SNAP       = 0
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
    localparam DEPTH = 1 << DEPTH_LOG2;
    localparam AW = DEPTH_LOG2;

    // ---- Settings ----
    reg                 enable_r, trace_r;
    reg [TICK_BITS-1:0] mask_r, phase_r;
    reg [31:0]          popped;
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
    wire         rd_hi = rd & (ra == 12'(`FOLDSIM_REG_PROF_WORD_HI - `FOLDSIM_REG_PROF_BASE));
    // (The ring, while on, takes every word: an MMIO pop then pops nothing.)
    wire         ring_take;
    reg          ring_on;
    wire         pop   = (rd_hi & cur_v & ~ring_on) | ring_take;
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
        end else begin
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
                rdata <= {8'(`FOLDSIM_PROF_MAGIC), 8'(DEPTH_LOG2), 8'd1, 8'(TICK_BITS)};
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
            default:;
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
