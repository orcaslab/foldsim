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

// FOLDSIM_PROFILE: the control port's split between the control endpoint and
// the profile stream's registers (foldsim_prof.sv), for a kernel whose
// simulator is built with --profile (foldsim_sim.vh FOLDSIM_PROF_TICK_BITS).
// Its address map: docs/shell.md, foldsim_regs.vh.

// The kernel's control port split between the control endpoint (offsets
// of the first 4 KiB, as AXI4-Lite) and the profile stream's registers
// (foldsim_prof.sv, the 4 KiB page from FOLDSIM_REG_PROF_BASE: p_*): a
// write's strobe, and a read's strobe whose data comes the host cycle after.
// One access at a time: a write once both its address and data are in, a
// read once its address is.
module foldsim_axil_split #(
    parameter ADDR_W = 16
) (
    input  wire              clk,
    input  wire              reset,

    input  wire              s_awvalid,
    output wire              s_awready,
    input  wire [ADDR_W-1:0] s_awaddr,
    input  wire              s_wvalid,
    output wire              s_wready,
    input  wire [31:0]       s_wdata,
    output wire              s_bvalid,
    input  wire              s_bready,
    input  wire              s_arvalid,
    output wire              s_arready,
    input  wire [ADDR_W-1:0] s_araddr,
    output wire              s_rvalid,
    input  wire              s_rready,
    output wire [31:0]       s_rdata,

    output wire              m_awvalid,
    input  wire              m_awready,
    output wire [11:0]       m_awaddr,
    output wire              m_wvalid,
    input  wire              m_wready,
    output wire [31:0]       m_wdata,
    input  wire              m_bvalid,
    output wire              m_bready,
    output wire              m_arvalid,
    input  wire              m_arready,
    output wire [11:0]       m_araddr,
    input  wire              m_rvalid,
    output wire              m_rready,
    input  wire [31:0]       m_rdata,

    output wire              p_wr,
    output wire [11:0]       p_wa,
    output wire [31:0]       p_wdata,
    output wire              p_rd,
    output wire [11:0]       p_ra,
    input  wire [31:0]       p_rdata
);
    // (Outside the profile page (FOLDSIM_REG_PROF_BASE's 4 KiB) and past the
    // endpoint's 4 KiB,
    // nothing answers: writes are dropped, reads are zero. The kernel's
    // drain-then-reset block, at 0x1000, sits in front of this one and
    // answers its own.)
    /* verilator lint_off UNUSEDSIGNAL */
    reg [ADDR_W-1:0] aw_a, ar_a;
    /* verilator lint_on UNUSEDSIGNAL */
    reg        aw_got, w_got, ar_got;
    reg [31:0] w_d;
    // A write: 1 to the endpoint (address and data offered, then its
    // response passed on), 2 to the block (its response); a read likewise.
    reg [1:0]  wst, rst;
    reg        m_aw_done, m_w_done;
    reg        p_rd_r, c_rv;
    wire       w_hi = (aw_a >> 12) != 0, r_hi = (ar_a >> 12) != 0;
    wire       w_prof = (aw_a >> 12) == (`FOLDSIM_REG_PROF_BASE >> 12),
               r_prof = (ar_a >> 12) == (`FOLDSIM_REG_PROF_BASE >> 12);

    assign s_awready = ~aw_got;
    assign s_wready  = ~w_got;
    assign s_arready = ~ar_got;
    assign m_awvalid = (wst == 2'd1) & ~m_aw_done;
    assign m_wvalid  = (wst == 2'd1) & ~m_w_done;
    assign m_awaddr  = aw_a[11:0];
    assign m_wdata   = w_d;
    assign m_bready  = (wst == 2'd1) & m_aw_done & m_w_done & s_bready;
    assign s_bvalid  = ((wst == 2'd1) & m_aw_done & m_w_done & m_bvalid) | (wst == 2'd2);
    assign p_wr      = (wst == 2'd0) & aw_got & w_got & w_prof;
    assign p_wa      = aw_a[11:0];
    assign p_wdata   = w_d;
    assign m_arvalid = (rst == 2'd1);
    assign m_araddr  = ar_a[11:0];
    assign m_rready  = (rst == 2'd2) & s_rready;
    assign s_rvalid  = ((rst == 2'd2) & m_rvalid) | ((rst == 2'd3) & c_rv);
    assign s_rdata   = (rst == 2'd3) ? (p_rd_r ? p_rdata : 32'd0) : m_rdata;
    assign p_rd      = (rst == 2'd0) & ar_got & r_prof;
    assign p_ra      = ar_a[11:0];

    always @(posedge clk) begin
        if (reset) begin
            aw_got <= 1'b0;
            w_got  <= 1'b0;
            ar_got <= 1'b0;
            wst    <= 2'd0;
            rst    <= 2'd0;
            c_rv   <= 1'b0;
        end else begin
            if (s_awvalid & s_awready) begin
                aw_got <= 1'b1;
                aw_a   <= s_awaddr;
            end
            if (s_wvalid & s_wready) begin
                w_got <= 1'b1;
                w_d   <= s_wdata;
            end
            case (wst)
            2'd0: if (aw_got & w_got) begin
                wst       <= w_hi ? 2'd2 : 2'd1;
                m_aw_done <= 1'b0;
                m_w_done  <= 1'b0;
            end
            2'd1: begin
                if (m_awvalid & m_awready) m_aw_done <= 1'b1;
                if (m_wvalid & m_wready)   m_w_done  <= 1'b1;
                if (s_bvalid & s_bready) begin
                    wst    <= 2'd0;
                    aw_got <= 1'b0;
                    w_got  <= 1'b0;
                end
            end
            default: if (s_bready) begin
                wst    <= 2'd0;
                aw_got <= 1'b0;
                w_got  <= 1'b0;
            end
            endcase
            // Reads: 1 the endpoint's address, 2 its data; 3 the block's.
            case (rst)
            2'd0: if (ar_got) begin
                rst    <= r_hi ? 2'd3 : 2'd1;
                p_rd_r <= r_prof;
                c_rv   <= 1'b0;
            end
            2'd1: if (m_arready) rst <= 2'd2;
            2'd2: if (m_rvalid & s_rready) begin
                rst    <= 2'd0;
                ar_got <= 1'b0;
            end
            default: begin
                c_rv <= 1'b1;
                if (c_rv & s_rready) begin
                    rst    <= 2'd0;
                    ar_got <= 1'b0;
                end
            end
            endcase
            if (s_arvalid & s_arready) begin
                ar_got <= 1'b1;
                ar_a   <= s_araddr;
            end
        end
    end
endmodule
