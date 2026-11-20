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

// foldsim_vmem_seq: the decoded request program of one engine of the fixed
// virtual-memory shell (VMEM): which member reads or writes at a step, and
// its beat address. No table: each member is an arithmetic progression of
// the frame's positions, decoded by counters.
//
// Member m issues COUNT[m] requests a frame; request k occupies the BEATS[m]
// positions FIRST[m] + k * PERIOD[m] + j (j < BEATS[m]), each moving beat
// BASE[m] + k * STRIDE[m] + j. PERIOD[m] >= BEATS[m]. The compiler places
// the members of an engine so that no two reads (no two writes) share a
// position; this module ORs them (an overlap is the compiler's bug, flagged
// by `clash` in simulation).
//
// Sizes: per member, a phase counter (PERIOD), a request counter (COUNT)
// and an address register (the beat address): widths log2 of the frame,
// of the instance count and of the region. M and the lane width are the
// design's (its class and member list), never its instance count.
module foldsim_vmem_seq #(
    parameter M      = 4,
    parameter PW     = 16,                  // position bits (the frame II)
    parameter KW     = 16,                  // request-count bits
    parameter BW     = 26,                  // beat address bits
    parameter LANE   = 512,
    parameter [M-1:0]    RD     = '0,       // 1: a read member, 0: a write member
    parameter [M*PW-1:0] FIRST  = '0,
    parameter [M*PW-1:0] PERIOD = '0,
    parameter [M*KW-1:0] COUNT  = '0,
    parameter [M*8-1:0]  BEATS  = '0,
    parameter [M*BW-1:0] BASE   = '0,
    parameter [M*BW-1:0] STRIDE = '0
) (
    input  wire              clk,
    input  wire              reset,
    input  wire              step,
    input  wire [PW-1:0]     pos,            // the step's frame position
    input  wire [LANE-1:0]   wdata [M],      // write members' beats (their copies' output)
    output wire              rd_valid,
    output wire [BW-1:0]     rd_beat,
    output wire              wr_valid,
    output wire [BW-1:0]     wr_beat,
    output wire [LANE-1:0]   wr_data,
    output wire [M-1:0]      active,
    output wire              clash
);
    wire [M-1:0]  rv, wv;
    wire [BW-1:0] ra [M];
    wire [BW-1:0] wa [M];
    wire [LANE-1:0] wd [M];
    for (genvar m = 0; m < M; ++m) begin : g_m
        localparam [PW-1:0] F = FIRST[m*PW +: PW];
        localparam [PW-1:0] P = PERIOD[m*PW +: PW];
        localparam [KW-1:0] C = COUNT[m*KW +: KW];
        localparam [7:0]    B = BEATS[m*8 +: 8];
        localparam [BW-1:0] A = BASE[m*BW +: BW];
        localparam [BW-1:0] S = STRIDE[m*BW +: BW];
        reg  [PW-1:0] ph;       // position within the request's period
        reg  [KW-1:0] k;        // requests begun this frame
        reg  [BW-1:0] ak;       // BASE + k * STRIDE
        reg           on;       // between FIRST and the last request's end
        // A frame starts at position 0; the member starts at FIRST.
        wire start = (pos == F);
        wire act   = on && (ph < PW'(B));
        always @(posedge clk) begin
            if (reset) begin
                on <= 1'b0; ph <= '0; k <= '0; ak <= A;
            end else if (step) begin
                if (start) begin
                    // The first request's position 0 is this step.
                    if (P == PW'(1)) begin
                        on <= (C > KW'(1)); ph <= '0; k <= KW'(1); ak <= A + S;
                    end else begin
                        on <= (C != 0); ph <= PW'(1); k <= '0; ak <= A;
                    end
                end else if (on) begin
                    if (ph == P - 1'b1) begin
                        ph <= '0;
                        ak <= ak + S;
                        if (k == C - 1'b1) on <= 1'b0;
                        k <= k + 1'b1;
                    end else begin
                        ph <= ph + 1'b1;
                    end
                end
            end
        end
        // (At FIRST itself the member is active with ph 0, k 0.)
        wire a_now = start ? (C != 0) : act;
        wire [BW-1:0] beat = start ? A : (ak + BW'(ph));
        assign rv[m] = RD[m] && a_now;
        assign wv[m] = !RD[m] && a_now;
        assign ra[m] = rv[m] ? beat : '0;
        assign wa[m] = wv[m] ? beat : '0;
        assign wd[m] = wv[m] ? wdata[m] : '0;
        assign active[m] = a_now;
    end
    // OR of the members (at most one read and one write a position).
    function automatic [BW-1:0] or_a(input logic [BW-1:0] x [M]);
        or_a = '0;
        for (int i = 0; i < M; ++i) or_a = or_a | x[i];
    endfunction
    function automatic [LANE-1:0] or_d(input logic [LANE-1:0] x [M]);
        or_d = '0;
        for (int i = 0; i < M; ++i) or_d = or_d | x[i];
    endfunction
    assign rd_valid = |rv;
    assign wr_valid = |wv;
    assign rd_beat  = or_a(ra);
    assign wr_beat  = or_a(wa);
    assign wr_data  = or_d(wd);
    assign clash    = ($countones(rv) > 1) || ($countones(wv) > 1);
endmodule
