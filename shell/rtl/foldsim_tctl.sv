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

// The target's AXI4-Lite control port (foldsim_flow.py's [platform.control]
// axil binding): the host's accesses to the target window
// (FOLDSIM_REG_TGT_BASE up: the upper half of the kernel's control port)
// become AXI4-Lite transactions on the target's own port, in target cycles.
// Every other access passes on (m_*) to the blocks behind it.
//
// The host side takes one access at a time (the drain-then-reset block in
// front of it already does). A window write offers AW and W from the same
// target cycle, holds each until the target's ready, then waits for B; a
// window read offers AR, then waits for R. The host's access ends with the
// target's answer: B, or R's data. The target's port address is the host's
// offset into the window; every byte is written (the kernel's control port
// carries no strobes); BRESP and RRESP are not passed on.
//
// The endpoint runs free while no transaction is under way: it offers the
// target every cycle's tokens (no valid, ready high) and takes the target's
// outputs as they come, a folded target taking control tokens ahead of its
// outputs. A transaction runs in lockstep: it starts at a cycle whose outputs
// are the next to come (every cycle offered before it answered), and each of
// its cycles is offered only once the cycle before has answered, so a valid
// drops the cycle after the target took it, as AXI requires.
module foldsim_tctl #(
    // The host's address bits on this port, and the window it decodes:
    // addresses with bit ADDR_W-1 set (FOLDSIM_REG_TGT_BASE on a 16-bit port).
    parameter ADDR_W   = 16,
    // The address bits passed on with the other accesses.
    parameter M_ADDR_W = ADDR_W,
    // The target port's address and data widths.
    parameter T_ADDR_W = 16,
    parameter T_DATA_W = 32
) (
    input  wire                  clk,
    input  wire                  reset,

    // The host's accesses, one at a time.
    input  wire                  s_awvalid,
    output wire                  s_awready,
    input  wire [ADDR_W-1:0]     s_awaddr,
    input  wire                  s_wvalid,
    output wire                  s_wready,
    input  wire [31:0]           s_wdata,
    output wire                  s_bvalid,
    input  wire                  s_bready,
    input  wire                  s_arvalid,
    output wire                  s_arready,
    input  wire [ADDR_W-1:0]     s_araddr,
    output wire                  s_rvalid,
    input  wire                  s_rready,
    output wire [31:0]           s_rdata,

    // Accesses outside the window, passed on.
    output wire                  m_awvalid,
    input  wire                  m_awready,
    output wire [M_ADDR_W-1:0]   m_awaddr,
    output wire                  m_wvalid,
    input  wire                  m_wready,
    output wire [31:0]           m_wdata,
    input  wire                  m_bvalid,
    output wire                  m_bready,
    output wire                  m_arvalid,
    input  wire                  m_arready,
    output wire [M_ADDR_W-1:0]   m_araddr,
    input  wire                  m_rvalid,
    output wire                  m_rready,
    input  wire [31:0]           m_rdata,

    // The target's port as channels of the simulator. Its inputs: the
    // endpoint's outputs.
    output wire                  awvalid_valid, input wire awvalid_ready, output wire                  awvalid_bits,
    output wire                  awaddr_valid,  input wire awaddr_ready,  output wire [T_ADDR_W-1:0]   awaddr_bits,
    output wire                  wvalid_valid,  input wire wvalid_ready,  output wire                  wvalid_bits,
    output wire                  wdata_valid,   input wire wdata_ready,   output wire [T_DATA_W-1:0]   wdata_bits,
    output wire                  wstrb_valid,   input wire wstrb_ready,   output wire [T_DATA_W/8-1:0] wstrb_bits,
    output wire                  bready_valid,  input wire bready_ready,  output wire                  bready_bits,
    output wire                  arvalid_valid, input wire arvalid_ready, output wire                  arvalid_bits,
    output wire                  araddr_valid,  input wire araddr_ready,  output wire [T_ADDR_W-1:0]   araddr_bits,
    output wire                  rready_valid,  input wire rready_ready,  output wire                  rready_bits,
    // Its outputs: the endpoint's inputs.
    input  wire                  awready_valid, output wire awready_ready, input wire                 awready_bits,
    input  wire                  wready_valid,  output wire wready_ready,  input wire                 wready_bits,
    input  wire                  bvalid_valid,  output wire bvalid_ready,  input wire                 bvalid_bits,
    input  wire                  bresp_valid,   output wire bresp_ready,   input wire [1:0]           bresp_bits,
    input  wire                  arready_valid, output wire arready_ready, input wire                 arready_bits,
    input  wire                  rvalid_valid,  output wire rvalid_ready,  input wire                 rvalid_bits,
    input  wire                  rdata_valid,   output wire rdata_ready,   input wire [T_DATA_W-1:0]  rdata_bits,
    input  wire                  rresp_valid,   output wire rresp_ready,   input wire [1:0]           rresp_bits
);
    localparam OW = ADDR_W - 1;

    // ---- The host's side ----
    reg              aw_got, w_got, ar_got;
    reg [ADDR_W-1:0] aw_a, ar_a;
    reg [31:0]       w_d;
    // A write or a read: 0 none, 1 passed on (m_*), 2 in the target.
    reg [1:0]        wst, rst;
    reg              m_aw_done, m_w_done, m_ar_done;
    reg              t_bv, t_rv;
    reg [31:0]       t_rd;
    wire             w_win = aw_a[ADDR_W-1], r_win = ar_a[ADDR_W-1];

    assign s_awready = ~aw_got;
    assign s_wready  = ~w_got;
    assign s_arready = ~ar_got & (rst == 2'd0);
    assign m_awvalid = (wst == 2'd1) & ~m_aw_done;
    assign m_wvalid  = (wst == 2'd1) & ~m_w_done;
    assign m_awaddr  = aw_a[M_ADDR_W-1:0];
    assign m_wdata   = w_d;
    assign m_bready  = (wst == 2'd1) & m_aw_done & m_w_done & s_bready;
    assign s_bvalid  = ((wst == 2'd1) & m_aw_done & m_w_done & m_bvalid) | ((wst == 2'd2) & t_bv);
    assign m_arvalid = (rst == 2'd1) & ~m_ar_done;
    assign m_araddr  = ar_a[M_ADDR_W-1:0];
    assign m_rready  = (rst == 2'd1) & m_ar_done & s_rready;
    assign s_rvalid  = ((rst == 2'd1) & m_ar_done & m_rvalid) | ((rst == 2'd2) & t_rv);
    assign s_rdata   = (rst == 2'd2) ? t_rd : m_rdata;

    // ---- The target's side ----
    // The transaction under way (act: a write if is_wr), and the valids it
    // still offers. lag: target cycles offered whose outputs have not come.
    reg              act, is_wr, aw_p, w_p, ar_p;
    reg [T_ADDR_W-1:0] t_addr;
    reg [T_DATA_W-1:0] t_wdata;
    reg [15:0]       lag;
    // A window access waiting for the target (a write first).
    wire             want_w = (wst == 2'd2) & ~t_bv;
    wire             want_r = (rst == 2'd2) & ~t_rv;
    wire             want   = (want_w | want_r) & ~act;

    localparam NO = 9;
    localparam NI = 8;
    wire [NO-1:0] o_ready = {rready_ready, araddr_ready, arvalid_ready, bready_ready, wstrb_ready, wdata_ready,
                             wvalid_ready, awaddr_ready, awvalid_ready};
    reg  [NO-1:0] fired;
    // A cycle with some of its tokens taken (mid) is offered to its end, its
    // tokens unchanged.
    wire          mid = |fired;
    wire          ok  = act ? (lag == 16'd0) : (~want | mid);
    wire [NO-1:0] o_valid = {NO{ok}} & ~fired;
    wire [NO-1:0] o_done  = fired | ({NO{ok}} & o_ready);
    wire          finish  = ok & (&o_done);

    assign {rready_valid, araddr_valid, arvalid_valid, bready_valid, wstrb_valid, wdata_valid, wvalid_valid,
            awaddr_valid, awvalid_valid} = o_valid;
    assign awvalid_bits = act & is_wr & aw_p;
    assign awaddr_bits  = t_addr;
    assign wvalid_bits  = act & is_wr & w_p;
    assign wdata_bits   = t_wdata;
    assign wstrb_bits   = '1;
    assign bready_bits  = 1'b1;
    assign arvalid_bits = act & ~is_wr & ar_p;
    assign araddr_bits  = t_addr;
    assign rready_bits  = 1'b1;

    // A transaction's cycle answers once its tokens are all taken: the
    // outputs wait in the token ends until then, so the registers it offers
    // hold to the cycle's end.
    wire [NI-1:0] have;
    wire          finish_in = (&have) & (~act | (lag != 16'd0) | finish);
    wire          awready_i, wready_i, bvalid_i, arready_i, rvalid_i;
    wire [1:0]    bresp_i, rresp_i;
    wire [T_DATA_W-1:0] rdata_i;
    foldsim_token_in #(1)        i_awready (clk, reset, awready_valid, awready_ready, awready_bits, finish_in, have[0], awready_i);
    foldsim_token_in #(1)        i_wready  (clk, reset, wready_valid,  wready_ready,  wready_bits,  finish_in, have[1], wready_i);
    foldsim_token_in #(1)        i_bvalid  (clk, reset, bvalid_valid,  bvalid_ready,  bvalid_bits,  finish_in, have[2], bvalid_i);
    foldsim_token_in #(2)        i_bresp   (clk, reset, bresp_valid,   bresp_ready,   bresp_bits,   finish_in, have[3], bresp_i);
    foldsim_token_in #(1)        i_arready (clk, reset, arready_valid, arready_ready, arready_bits, finish_in, have[4], arready_i);
    foldsim_token_in #(1)        i_rvalid  (clk, reset, rvalid_valid,  rvalid_ready,  rvalid_bits,  finish_in, have[5], rvalid_i);
    foldsim_token_in #(T_DATA_W) i_rdata   (clk, reset, rdata_valid,   rdata_ready,   rdata_bits,   finish_in, have[6], rdata_i);
    foldsim_token_in #(2)        i_rresp   (clk, reset, rresp_valid,   rresp_ready,   rresp_bits,   finish_in, have[7], rresp_i);
    /* verilator lint_off UNUSEDSIGNAL */
    wire unused = |{bresp_i, rresp_i};
    /* verilator lint_on UNUSEDSIGNAL */

    // A transaction starts at a cycle boundary with every cycle offered
    // answered: the next outputs are its first cycle's.
    wire start = want & ~mid & (lag == 16'd0);
    // The outputs of a transaction's cycle: lockstep, so those of the cycle
    // its registers offered.
    wire step  = act & finish_in;
    wire w_end = step & is_wr & ~aw_p & ~w_p & bvalid_i;
    wire r_end = step & ~is_wr & ~ar_p & rvalid_i;

    always @(posedge clk) begin
        if (reset) begin
            aw_got <= 1'b0;
            w_got  <= 1'b0;
            ar_got <= 1'b0;
            wst    <= 2'd0;
            rst    <= 2'd0;
            t_bv   <= 1'b0;
            t_rv   <= 1'b0;
            act    <= 1'b0;
            fired  <= '0;
            lag    <= 16'd0;
        end else begin
            // Host: a write once both its address and data are in.
            if (s_awvalid & s_awready) begin
                aw_got <= 1'b1;
                aw_a   <= s_awaddr;
            end
            if (s_wvalid & s_wready) begin
                w_got <= 1'b1;
                w_d   <= s_wdata;
            end
            if (wst == 2'd0 && aw_got && w_got) begin
                wst       <= w_win ? 2'd2 : 2'd1;
                m_aw_done <= 1'b0;
                m_w_done  <= 1'b0;
            end
            if (wst == 2'd1) begin
                if (m_awvalid & m_awready) m_aw_done <= 1'b1;
                if (m_wvalid & m_wready)   m_w_done  <= 1'b1;
            end
            if (s_bvalid & s_bready) begin
                wst    <= 2'd0;
                t_bv   <= 1'b0;
                aw_got <= 1'b0;
                w_got  <= 1'b0;
            end
            if (s_arvalid & s_arready) begin
                ar_got <= 1'b1;
                ar_a   <= s_araddr;
            end
            if (rst == 2'd0 && ar_got) begin
                rst       <= r_win ? 2'd2 : 2'd1;
                m_ar_done <= 1'b0;
            end
            if (m_arvalid & m_arready)
                m_ar_done <= 1'b1;
            if (s_rvalid & s_rready) begin
                rst    <= 2'd0;
                t_rv   <= 1'b0;
                ar_got <= 1'b0;
            end

            // Target: the tokens of the cycle offered, and its outputs.
            if (finish)
                fired <= '0;
            else
                fired <= fired | (o_valid & o_ready);
            lag <= lag + 16'(finish) - 16'(finish_in);
            if (start) begin
                act     <= 1'b1;
                is_wr   <= want_w;
                aw_p    <= want_w;
                w_p     <= want_w;
                ar_p    <= ~want_w;
                t_addr  <= T_ADDR_W'(want_w ? aw_a[OW-1:0] : ar_a[OW-1:0]);
                t_wdata <= T_DATA_W'(w_d);
            end
            if (step) begin
                aw_p <= aw_p & ~awready_i;
                w_p  <= w_p & ~wready_i;
                ar_p <= ar_p & ~arready_i;
            end
            if (w_end) begin
                act  <= 1'b0;
                t_bv <= 1'b1;
            end
            if (r_end) begin
                act  <= 1'b0;
                t_rv <= 1'b1;
                t_rd <= 32'(rdata_i);
            end
        end
    end
endmodule
