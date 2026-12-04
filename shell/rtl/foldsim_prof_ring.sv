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

// The profile stream's ring in device memory (FOLDSIM_PROFILE, C6 bulk path;
// foldsim --profile-ring: FOLDSIM_PROF_RING). foldsim_prof's FIFO hands its
// words here instead of to MMIO pops while the ring is on; they are written,
// in stream order, to a ring of 2^LOG2 64-bit words at `base` (a buffer the
// host allocated in device memory, 4 KiB aligned) through an AXI4 master of
// the kernel's own (write channels only). The host reads [rp, wp) by DMA and
// hands the words back by writing rp; the stream is linear across the ring's
// wrap (a record may straddle it: the host concatenates).
//
//   - Word n (counted from the ring's enable) goes to lane n mod LANES of
//     beat (n / LANES) mod 2^(LOG2 - log2 LANES): one beat a write (awlen 0,
//     one id), its strobes on the lanes it carries. A beat not full when the
//     stream pauses (IDLE host cycles with no word) is written as far as it
//     goes; the rest of its lanes follow in later writes of the same beat (no
//     padding: the stream stays as the simulator sent it).
//   - `wp` counts the words whose writes were acknowledged (bresp, in order:
//     one id): the host reads up to it. A word is taken from the FIFO only
//     while the ring has room for it (taken - rp < 2^LOG2 - 1, registered), so the writer
//     never overwrites a word the host has not handed back; a full ring backs
//     up into the FIFO and from there into the simulator (its queues drop
//     rows, counted, or --profile-stall holds the target).
//   - Counters are 32 bits, modulo 2^32 (LOG2 <= 30).
//   - Enable, base and size change only while the target takes no step and
//     the FIFO is empty (the host's rule); turning the ring on zeroes the
//     counters (wp = rp = 0).
module foldsim_prof_ring #(
    parameter DATA_W = 512,
    parameter ADDR_W = 64,
    parameter ID_W   = 1,
    // Host cycles without a word after which a part beat is written.
    parameter IDLE   = 16
) (
    input  wire              clk,
    input  wire              reset,
    // The settings (foldsim_prof's registers).
    input  wire              on,
    input  wire [63:0]       base,
    input  wire [4:0]        log2,
    input  wire [31:0]       rp,
    output reg  [31:0]       wp,
    // The FIFO's head: `take` pops it.
    input  wire              cur_v,
    input  wire [63:0]       cur,
    output wire              take,
    // The master (write channels; reads tied off by the kernel's top).
    output reg               awvalid,
    input  wire              awready,
    output reg  [ADDR_W-1:0] awaddr,
    output wire [ID_W-1:0]   awid,
    output wire [7:0]        awlen,
    output reg               wvalid,
    input  wire              wready,
    output wire [DATA_W-1:0] wdata,
    output wire [DATA_W/8-1:0] wstrb,
    output wire              wlast,
    input  wire              bvalid,
    output wire              bready
);
    localparam LANES = DATA_W / 64;
    localparam LB = $clog2(LANES);
    if (LANES < 2 || (1 << LB) != LANES) begin : g_lanes
        $error("foldsim_prof_ring: DATA_W is 64 times a power of two, at least 128");
    end
    assign awid  = '0;
    assign awlen = 8'd0;
    assign wlast = 1'b1;
    assign bready = 1'b1;

    // Words taken (in the beat being built or issued), the lane the next one
    // takes, the lanes of the beat not yet written (from `lo`).
    reg  [31:0]           taken;
    reg  [DATA_W-1:0]     beat;
    reg  [LANES-1:0]      fill;   // lanes taken and not yet written
    reg  [7:0]            idle;
    // The write's data: a copy of the beat as issued, so the next words are
    // taken while it is written (a word every host cycle); its strobes the
    // lanes it carries.
    reg  [DATA_W-1:0]     wbuf;
    reg  [LANES-1:0]      strb;
    assign wdata = wbuf;
    for (genvar g = 0; g < LANES; g = g + 1) begin : g_strb
        assign wstrb[8 * g +: 8] = {8{strb[g]}};
    end
    // Writes in flight: words each carries (in order), and their count.
    localparam OUT_LOG2 = 4;
    reg  [LB:0]           outw [1 << OUT_LOG2];
    reg  [OUT_LOG2-1:0]   oh, ot;
    reg  [OUT_LOG2:0]     on_fly;
    wire [LB-1:0]         lane = taken[LB-1:0];
    wire                  busy = awvalid | wvalid;  // a write not yet handed over
    wire [31:0]           size = 32'd1 << log2;
    // Room for a word: registered, a word short of the ring (taken grows by
    // at most one a host cycle, rp only grows), off the FIFO's pop path.
    reg                   room;
    // A beat is written once its last lane is taken, or the stream has paused.
    wire                  full_beat = fill[LANES-1];
    wire                  flush = (fill != '0) & (full_beat | idle >= 8'(IDLE));
    wire                  issue = on & ~busy & flush & (on_fly != (OUT_LOG2 + 1)'(1 << OUT_LOG2));
    // A word is taken while the beat has a free lane, or as the full beat is
    // issued (the word starts the next one: lane 0).
    assign take = on & cur_v & room & (~full_beat | issue);
    // The beat being written: the last word taken's (fill is not empty).
    wire [31:0]           beat_no = (taken - 32'd1) >> LB;

    integer i;
    reg [LB:0] cnt;
    always @* begin
        cnt = '0;
        for (i = 0; i < LANES; i = i + 1)
            cnt = cnt + (LB + 1)'(fill[i]);
    end

    always @(posedge clk) begin
        if (reset | ~on) begin
            taken   <= '0;
            room    <= 1'b0;
            wp      <= '0;
            fill    <= '0;
            idle    <= '0;
            awvalid <= 1'b0;
            wvalid  <= 1'b0;
            oh      <= '0;
            ot      <= '0;
            on_fly  <= '0;
        end else begin
            room <= (taken - rp) < size - 32'd1;
            if (take) begin
                beat[64 * lane +: 64] <= cur;
                fill[lane]            <= 1'b1;
                taken                 <= taken + 32'd1;
                idle                  <= '0;
            end else if (idle != 8'hff)
                idle <= idle + 8'd1;
            if (issue) begin
                awvalid <= 1'b1;
                awaddr  <= ADDR_W'(base + (64'((beat_no & ((size >> LB) - 32'd1))) << (LB + 3)));
                wvalid  <= 1'b1;
                wbuf    <= beat;
                strb    <= fill;
                outw[ot] <= cnt;
                ot       <= ot + 1'b1;
                // A full beat is done with; a part one keeps its place (its
                // next lanes follow in a later write of the same beat). A
                // word taken in the same host cycle is the beat's only lane.
                fill <= take ? (LANES)'(1) << lane : '0;
            end
            if (awvalid & awready)
                awvalid <= 1'b0;
            if (wvalid & wready)
                wvalid <= 1'b0;
            if (bvalid) begin
                wp <= wp + 32'(outw[oh]);
                oh <= oh + 1'b1;
            end
            on_fly <= on_fly + (OUT_LOG2 + 1)'(issue) - (OUT_LOG2 + 1)'(bvalid);
        end
    end
endmodule
