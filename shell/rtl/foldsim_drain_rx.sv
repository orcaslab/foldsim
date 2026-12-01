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

// The sequencer's side of one drain gate's status (foldsim_axi_drain): the
// gate sits beside the master it gates, which may be an SLR away from the
// sequencer (foldsim_afu_reset), so its status arrives in registers here (the
// read side of a long wire), and only then is it combined. `at` and `ack`
// count only while the command the gate answers (`seen`) is the one the
// sequencer drives now (`cmd`): a gate that has not yet taken a new command
// does not answer it with the old one's. In the sequencer's clock (clk = the
// gate's ctl_clk).
module foldsim_drain_rx (
    input  wire       clk,
    input  wire [1:0] cmd,
    // The gate's registered status.
    input  wire [1:0] g_seen,
    input  wire       g_at,
    input  wire       g_ack,
    input  wire       g_busy,
    input  wire       g_sunk,
    input  wire       g_filled,
    // To the sequencer.
    output wire       at,
    output wire       ack,
    output wire       busy,
    output wire       sunk,
    output wire       filled
);
    reg [1:0] seen_q;
    reg       at_q, ack_q, busy_q, sunk_q, filled_q;
`ifdef SIMULATION
    initial begin
        seen_q   = '0;
        at_q     = 1'b0;
        ack_q    = 1'b0;
        busy_q   = 1'b0;
        sunk_q   = 1'b0;
        filled_q = 1'b0;
    end
`endif
    always @(posedge clk) begin
        seen_q   <= g_seen;
        at_q     <= g_at;
        ack_q    <= g_ack;
        busy_q   <= g_busy;
        sunk_q   <= g_sunk;
        filled_q <= g_filled;
    end
    assign at     = at_q & (seen_q == cmd);
    assign ack    = ack_q & (seen_q == cmd);
    assign busy   = busy_q;
    assign sunk   = sunk_q;
    assign filled = filled_q;
endmodule
