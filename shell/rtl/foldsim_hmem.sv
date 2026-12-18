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

// The host-memory endpoint (foldsim_flow.py's [platform] host binding): the
// target's AXI4 master into host memory (m_axi_host in a Vortex GPU: its
// command ring, its DMA's host side), answered in target cycles from the
// kernel's own AXI4 master m_axi_host, which the card links where the host's
// buffers are (host memory through the card's slave bridge, or a device-memory
// staging area the runtime keeps in step with it).
//
// In target time it is a fixed-latency memory: a read's first beat LATENCY
// target cycles after its AR, then one beat a cycle as the target takes them,
// in order; a write's B LATENCY cycles after its last W beat (and its AW);
// INCR bursts up to BURST beats; ids answered in order, whatever they are.
// AWREADY, WREADY and ARREADY are low only while its queues are full. The
// kernel's master carries each burst as the target issued it, with one id,
// read data buffered (BUF beats, a burst's room reserved before its AR goes
// out), writes passed on as their beats come; a target cycle that owes the
// target a beat or a B the kernel's memory has not answered yet waits for it,
// so the target's timing never depends on the host's. RRESP and BRESP are
// OKAY (the kernel's masters pass no response codes); a read longer than BUF
// beats sets `error` and is never answered.
//
// It runs in lockstep with the target, as the memory endpoints do: a cycle
// ends when its every token is taken and every output of the target's is in.
// The target's own reset is not seen here: the target issues nothing while
// in reset, and the kernel's reset (the shell's, a drain-then-reset) clears
// this endpoint with the target.
module foldsim_hmem #(
    parameter ID_W     = 1,
    parameter DATA_W   = 512,
    parameter ADDR_W   = 64,
    parameter M_ID_W   = 1,
    parameter LATENCY  = 64,
    parameter BURST    = 64,
    parameter BUF      = 2 * BURST,
    parameter RQ       = 4,
    parameter WQ       = 4,
    parameter WBUF     = BURST
) (
    input  wire                  clk,
    input  wire                  reset,
    output reg                   error,
    // Bursts and beats in flight (for STATUS's idle).
    output wire                  idle,

    // The target's port as channels of the simulator. Its outputs: the
    // endpoint's inputs.
    input  wire awvalid_valid, output wire awvalid_ready, input wire                awvalid_bits,
    input  wire awaddr_valid,  output wire awaddr_ready,  input wire [ADDR_W-1:0]   awaddr_bits,
    input  wire awid_valid,    output wire awid_ready,    input wire [ID_W-1:0]     awid_bits,
    input  wire awlen_valid,   output wire awlen_ready,   input wire [7:0]          awlen_bits,
    input  wire wvalid_valid,  output wire wvalid_ready,  input wire                wvalid_bits,
    input  wire wdata_valid,   output wire wdata_ready,   input wire [DATA_W-1:0]   wdata_bits,
    input  wire wstrb_valid,   output wire wstrb_ready,   input wire [DATA_W/8-1:0] wstrb_bits,
    input  wire wlast_valid,   output wire wlast_ready,   input wire                wlast_bits,
    input  wire arvalid_valid, output wire arvalid_ready, input wire                arvalid_bits,
    input  wire araddr_valid,  output wire araddr_ready,  input wire [ADDR_W-1:0]   araddr_bits,
    input  wire arid_valid,    output wire arid_ready,    input wire [ID_W-1:0]     arid_bits,
    input  wire arlen_valid,   output wire arlen_ready,   input wire [7:0]          arlen_bits,
    input  wire rready_valid,  output wire rready_ready,  input wire                rready_bits,
    input  wire bready_valid,  output wire bready_ready,  input wire                bready_bits,
    // Its inputs: the endpoint's outputs.
    output wire awready_valid, input wire awready_ready, output wire               awready_bits,
    output wire wready_valid,  input wire wready_ready,  output wire               wready_bits,
    output wire arready_valid, input wire arready_ready, output wire               arready_bits,
    output wire rvalid_valid,  input wire rvalid_ready,  output wire               rvalid_bits,
    output wire rdata_valid,   input wire rdata_ready,   output wire [DATA_W-1:0]  rdata_bits,
    output wire rlast_valid,   input wire rlast_ready,   output wire               rlast_bits,
    output wire rid_valid,     input wire rid_ready,     output wire [ID_W-1:0]    rid_bits,
    output wire rresp_valid,   input wire rresp_ready,   output wire [1:0]         rresp_bits,
    output wire bvalid_valid,  input wire bvalid_ready,  output wire               bvalid_bits,
    output wire bid_valid,     input wire bid_ready,     output wire [ID_W-1:0]    bid_bits,
    output wire bresp_valid,   input wire bresp_ready,   output wire [1:0]         bresp_bits,

    // The kernel's master.
    output wire                  m_awvalid,
    input  wire                  m_awready,
    output wire [63:0]           m_awaddr,
    output wire [M_ID_W-1:0]     m_awid,
    output wire [7:0]            m_awlen,
    output wire                  m_wvalid,
    input  wire                  m_wready,
    output wire [DATA_W-1:0]     m_wdata,
    output wire [DATA_W/8-1:0]   m_wstrb,
    output wire                  m_wlast,
    input  wire                  m_bvalid,
    output wire                  m_bready,
    output wire                  m_arvalid,
    input  wire                  m_arready,
    output wire [63:0]           m_araddr,
    output wire [M_ID_W-1:0]     m_arid,
    output wire [7:0]            m_arlen,
    input  wire                  m_rvalid,
    output wire                  m_rready,
    input  wire [DATA_W-1:0]     m_rdata
);
    if (BUF < BURST || (RQ & (RQ - 1)) != 0 || (WQ & (WQ - 1)) != 0 || (BUF & (BUF - 1)) != 0
        || (WBUF & (WBUF - 1)) != 0) begin : g_params
        $error("foldsim_hmem: BUF >= BURST, and RQ, WQ, BUF, WBUF powers of two");
    end
    localparam RQW = $clog2(RQ), WQW = $clog2(WQ), BW = $clog2(BUF), WBW = $clog2(WBUF);

    // ---- The target cycle ----
    reg  [31:0] tcyc;

    // Reads: the target's bursts (rq: id, last beat, due cycle) and the
    // kernel's ARs not yet out (par: address, last beat).
    reg  [ID_W-1:0]   rq_id  [RQ];
    reg  [7:0]        rq_len [RQ];
    reg  [31:0]       rq_due [RQ];
    reg  [RQW-1:0]    rq_h, rq_t;
    reg  [RQW:0]      rq_n;
    reg  [ADDR_W-1:0] par_a  [RQ];
    reg  [7:0]        par_l  [RQ];
    reg  [RQW-1:0]    par_h, par_t;
    reg  [RQW:0]      par_n;
    reg  [7:0]        rbeat;
    // The read data, BUF beats; rb_res: beats reserved (ARs out, beats not
    // yet taken by the target).
    reg  [DATA_W-1:0] rbuf [BUF];
    reg  [BW-1:0]     rb_h, rb_t;
    reg  [BW:0]       rb_n, rb_res;

    // Writes: the target's bursts (wq: id), their B's due cycles (bq, at
    // each last beat), the kernel's AWs not yet out (paw), the bursts whose
    // AW is out and whose beats are still going (plen), the beats (wbuf),
    // and the kernel's Bs not yet given the target (pb_n).
    reg  [ID_W-1:0]   wq_id  [WQ];
    reg  [WQW-1:0]    wq_h, wq_t;
    reg  [WQW:0]      wq_n;
    reg  [31:0]       bq_due [WQ];
    reg  [WQW-1:0]    bq_h, bq_t;
    reg  [WQW:0]      bq_n;
    reg  [ADDR_W-1:0] paw_a  [WQ];
    reg  [7:0]        paw_l  [WQ];
    reg  [WQW-1:0]    paw_h, paw_t;
    reg  [WQW:0]      paw_n;
    reg  [7:0]        plen   [WQ];
    reg  [WQW-1:0]    pl_h, pl_t;
    reg  [WQW:0]      pl_n;
    reg  [7:0]        pwbeat;
    reg  [DATA_W-1:0] wb_d [WBUF];
    reg  [DATA_W/8-1:0] wb_s [WBUF];
    reg  [WBW-1:0]    wb_h, wb_t;
    reg  [WBW:0]      wb_n;
    reg  [WQW:0]      pb_n;

    // ---- This cycle's outputs: functions of the registers alone ----
    wire r_due = (rq_n != 0) && ($signed(tcyc - rq_due[rq_h]) >= 0);
    wire b_due = (bq_n != 0) && (wq_n != 0) && ($signed(tcyc - bq_due[bq_h]) >= 0);
    // A beat or a B owed and not yet in from the kernel's memory: the cycle
    // waits.
    wire ok    = ~(r_due & (rb_n == 0)) & ~(b_due & (pb_n == 0));

    localparam NO = 11;
    localparam NI = 14;
    wire [NO-1:0] o_ready = {bresp_ready, bid_ready, bvalid_ready, rresp_ready, rid_ready, rlast_ready, rdata_ready,
                             rvalid_ready, arready_ready, wready_ready, awready_ready};
    wire [NO-1:0] o_valid, o_done;
    wire [NI-1:0] have;
    wire          finish = ok & (&o_done) & (&have);
    for (genvar i = 0; i < NO; ++i) begin : g_out
        foldsim_token_out o (clk, reset, o_valid[i], o_ready[i], ok, finish, o_done[i]);
    end
    assign {bresp_valid, bid_valid, bvalid_valid, rresp_valid, rid_valid, rlast_valid, rdata_valid, rvalid_valid,
            arready_valid, wready_valid, awready_valid} = o_valid;
    assign awready_bits = (wq_n != (WQW+1)'(WQ));
    assign wready_bits  = (wb_n != (WBW+1)'(WBUF)) & (bq_n != (WQW+1)'(WQ));
    assign arready_bits = (rq_n != (RQW+1)'(RQ));
    assign rvalid_bits  = r_due;
    assign rdata_bits   = rbuf[rb_h];
    assign rlast_bits   = (rbeat == rq_len[rq_h]);
    assign rid_bits     = rq_id[rq_h];
    assign rresp_bits   = 2'b00;
    assign bvalid_bits  = b_due;
    assign bid_bits     = wq_id[wq_h];
    assign bresp_bits   = 2'b00;

    wire                awvalid, wvalid, wlast, arvalid, rready, bready;
    wire [ADDR_W-1:0]   awaddr, araddr;
    wire [ID_W-1:0]     awid, arid;
    wire [7:0]          awlen, arlen;
    wire [DATA_W-1:0]   wdata;
    wire [DATA_W/8-1:0] wstrb;
    foldsim_token_in #(1)        i_awvalid (clk, reset, awvalid_valid, awvalid_ready, awvalid_bits, finish, have[0],  awvalid);
    foldsim_token_in #(ADDR_W)   i_awaddr  (clk, reset, awaddr_valid,  awaddr_ready,  awaddr_bits,  finish, have[1],  awaddr);
    foldsim_token_in #(ID_W)     i_awid    (clk, reset, awid_valid,    awid_ready,    awid_bits,    finish, have[2],  awid);
    foldsim_token_in #(8)        i_awlen   (clk, reset, awlen_valid,   awlen_ready,   awlen_bits,   finish, have[3],  awlen);
    foldsim_token_in #(1)        i_wvalid  (clk, reset, wvalid_valid,  wvalid_ready,  wvalid_bits,  finish, have[4],  wvalid);
    foldsim_token_in #(DATA_W)   i_wdata   (clk, reset, wdata_valid,   wdata_ready,   wdata_bits,   finish, have[5],  wdata);
    foldsim_token_in #(DATA_W/8) i_wstrb   (clk, reset, wstrb_valid,   wstrb_ready,   wstrb_bits,   finish, have[6],  wstrb);
    foldsim_token_in #(1)        i_wlast   (clk, reset, wlast_valid,   wlast_ready,   wlast_bits,   finish, have[7],  wlast);
    foldsim_token_in #(1)        i_arvalid (clk, reset, arvalid_valid, arvalid_ready, arvalid_bits, finish, have[8],  arvalid);
    foldsim_token_in #(ADDR_W)   i_araddr  (clk, reset, araddr_valid,  araddr_ready,  araddr_bits,  finish, have[9],  araddr);
    foldsim_token_in #(ID_W)     i_arid    (clk, reset, arid_valid,    arid_ready,    arid_bits,    finish, have[10], arid);
    foldsim_token_in #(8)        i_arlen   (clk, reset, arlen_valid,   arlen_ready,   arlen_bits,   finish, have[11], arlen);
    foldsim_token_in #(1)        i_rready  (clk, reset, rready_valid,  rready_ready,  rready_bits,  finish, have[12], rready);
    foldsim_token_in #(1)        i_bready  (clk, reset, bready_valid,  bready_ready,  bready_bits,  finish, have[13], bready);

    // The handshakes of the cycle that ends.
    wire t_ar = finish & arvalid & arready_bits;
    wire t_aw = finish & awvalid & awready_bits;
    wire t_w  = finish & wvalid & wready_bits;
    wire t_r  = finish & r_due & rready;
    wire t_b  = finish & b_due & bready;
    wire t_rl = t_r & rlast_bits;

    // ---- The kernel's master ----
    // An AR goes out once its burst's beats have room.
    wire [31:0] ar_beats = 32'(par_l[par_h]) + 32'd1;
    assign m_arvalid = (par_n != 0) && (32'(rb_res) + ar_beats <= 32'(BUF));
    assign m_araddr  = 64'(par_a[par_h]);
    assign m_arlen   = par_l[par_h];
    assign m_arid    = '0;
    assign m_rready  = 1'b1;
    wire   k_ar      = m_arvalid & m_arready;
    wire   k_r       = m_rvalid;
    assign m_awvalid = (paw_n != 0) && (pl_n != (WQW+1)'(WQ));
    assign m_awaddr  = 64'(paw_a[paw_h]);
    assign m_awlen   = paw_l[paw_h];
    assign m_awid    = '0;
    wire   k_aw      = m_awvalid & m_awready;
    // A burst's beats once its AW is out.
    assign m_wvalid  = (wb_n != 0) && (pl_n != 0);
    assign m_wdata   = wb_d[wb_h];
    assign m_wstrb   = wb_s[wb_h];
    assign m_wlast   = (pwbeat == plen[pl_h]);
    wire   k_w       = m_wvalid & m_wready;
    assign m_bready  = 1'b1;
    wire   k_b       = m_bvalid;

    assign idle = (rq_n == 0) & (wq_n == 0) & (bq_n == 0) & (wb_n == 0) & (pb_n == 0);

    always @(posedge clk) begin
        if (reset) begin
            error  <= 1'b0;
            tcyc   <= 32'd0;
            rq_h   <= '0; rq_t  <= '0; rq_n  <= '0;
            par_h  <= '0; par_t <= '0; par_n <= '0;
            rb_h   <= '0; rb_t  <= '0; rb_n  <= '0; rb_res <= '0;
            rbeat  <= 8'd0;
            wq_h   <= '0; wq_t  <= '0; wq_n  <= '0;
            bq_h   <= '0; bq_t  <= '0; bq_n  <= '0;
            paw_h  <= '0; paw_t <= '0; paw_n <= '0;
            pl_h   <= '0; pl_t  <= '0; pl_n  <= '0;
            pwbeat <= 8'd0;
            wb_h   <= '0; wb_t  <= '0; wb_n  <= '0;
            pb_n   <= '0;
        end else begin
            if (finish)
                tcyc <= tcyc + 32'd1;

            // Reads.
            if (t_ar) begin
                rq_id[rq_t]   <= arid;
                rq_len[rq_t]  <= arlen;
                rq_due[rq_t]  <= tcyc + 32'(LATENCY);
                rq_t          <= rq_t + 1'b1;
                par_a[par_t]  <= araddr;
                par_l[par_t]  <= arlen;
                par_t         <= par_t + 1'b1;
                if (32'(arlen) + 32'd1 > 32'(BUF))
                    error <= 1'b1;
            end
            rq_n  <= rq_n + (RQW+1)'(t_ar) - (RQW+1)'(t_rl);
            par_n <= par_n + (RQW+1)'(t_ar) - (RQW+1)'(k_ar);
            if (k_ar)
                par_h <= par_h + 1'b1;
            if (k_r) begin
                rbuf[rb_t] <= m_rdata;
                rb_t       <= rb_t + 1'b1;
            end
            if (t_r) begin
                rb_h  <= rb_h + 1'b1;
                rbeat <= t_rl ? 8'd0 : rbeat + 8'd1;
            end
            if (t_rl)
                rq_h <= rq_h + 1'b1;
            rb_n   <= rb_n + (BW+1)'(k_r) - (BW+1)'(t_r);
            rb_res <= rb_res + (k_ar ? (BW+1)'(ar_beats) : '0) - (BW+1)'(t_r);

            // Writes.
            if (t_aw) begin
                wq_id[wq_t]   <= awid;
                wq_t          <= wq_t + 1'b1;
                paw_a[paw_t]  <= awaddr;
                paw_l[paw_t]  <= awlen;
                paw_t         <= paw_t + 1'b1;
            end
            if (t_w) begin
                wb_d[wb_t] <= wdata;
                wb_s[wb_t] <= wstrb;
                wb_t       <= wb_t + 1'b1;
                if (wlast) begin
                    bq_due[bq_t] <= tcyc + 32'(LATENCY);
                    bq_t         <= bq_t + 1'b1;
                end
            end
            if (t_b) begin
                wq_h <= wq_h + 1'b1;
                bq_h <= bq_h + 1'b1;
            end
            wq_n  <= wq_n + (WQW+1)'(t_aw) - (WQW+1)'(t_b);
            bq_n  <= bq_n + (WQW+1)'(t_w & wlast) - (WQW+1)'(t_b);
            paw_n <= paw_n + (WQW+1)'(t_aw) - (WQW+1)'(k_aw);
            if (k_aw) begin
                paw_h      <= paw_h + 1'b1;
                plen[pl_t] <= paw_l[paw_h];
                pl_t       <= pl_t + 1'b1;
            end
            if (k_w) begin
                wb_h   <= wb_h + 1'b1;
                pwbeat <= m_wlast ? 8'd0 : pwbeat + 8'd1;
                if (m_wlast)
                    pl_h <= pl_h + 1'b1;
            end
            pl_n <= pl_n + (WQW+1)'(k_aw) - (WQW+1)'(k_w & m_wlast);
            wb_n <= wb_n + (WBW+1)'(t_w) - (WBW+1)'(k_w);
            pb_n <= pb_n + (WQW+1)'(k_b) - (WQW+1)'(t_b);
        end
    end
endmodule
