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

// foldsim_vmem_rfifo: a FIFO whose head is a register (S28's region
// controller). The entries are a memory of one write port and one read
// port read into the head register (distributed or block RAM: RAM_STYLE);
// a pushed entry reaches the head two cycles later. `used` counts the
// memory's entries (the caller pushes only while used < DEPTH), `count` the
// head too.
module foldsim_vmem_rfifo #(
    parameter W         = 8,
    parameter DEPTH     = 4,
    parameter RAM_STYLE = "distributed",
    // 1: a push into an empty queue (memory empty, the head free or leaving)
    // goes straight to the head register: at the head a cycle later, not two.
    parameter BYPASS    = 0,
    localparam PW       = $clog2(DEPTH)
) (
    input  wire          clk,
    input  wire          push,
    input  wire [W-1:0]  din,
    input  wire          pop,
    output reg           valid,
    output reg  [W-1:0]  dout,
    output wire [PW:0]   used,
    output wire [PW+1:0] count
);
`ifdef SIMULATION
    initial begin
        if (DEPTH < 2 || (DEPTH & (DEPTH - 1)) != 0)
            $error("foldsim_vmem_rfifo: DEPTH must be a power of two of at least 2");
    end
`endif
    reg [PW:0] wp, rp;
`ifdef SIMULATION
    initial begin
        wp    = '0;
        rp    = '0;
        valid = 1'b0;
    end
`endif
    assign used  = wp - rp;
    assign count = (PW+2)'(used) + (PW+2)'(valid);
    wire load = (used != '0) && (!valid || pop);
    wire byp  = (BYPASS != 0) && push && (used == '0) && (!valid || pop);
    wire mpush = push && !byp;
    if (RAM_STYLE == "block") begin : g_block
        (* ram_style = "block" *) reg [W-1:0] mem [DEPTH];
        always @(posedge clk) begin
            if (mpush)
                mem[wp[PW-1:0]] <= din;
            if (load)
                dout <= mem[rp[PW-1:0]];
            else if (byp)
                dout <= din;
        end
    end else begin : g_dist
        (* ram_style = "distributed" *) reg [W-1:0] mem [DEPTH];
        always @(posedge clk) begin
            if (mpush)
                mem[wp[PW-1:0]] <= din;
            if (load)
                dout <= mem[rp[PW-1:0]];
            else if (byp)
                dout <= din;
        end
    end
    always @(posedge clk) begin
        if (mpush)
            wp <= wp + 1'b1;
        if (load)
            rp <= rp + 1'b1;
        if (load || byp)
            valid <= 1'b1;
        else if (pop)
            valid <= 1'b0;
    end
`ifdef SIMULATION
    always @(posedge clk) begin
        if (push && used == (PW+1)'(DEPTH))
            $error("foldsim_vmem_rfifo: overflow");
        if (pop && !valid)
            $error("foldsim_vmem_rfifo: pop while empty");
    end
`endif
endmodule
