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

// foldsim_mem_pcdemux: one AXI4 master (the target memory's endpoint: one
// id, answers in request order) onto NPM masters by HBM pseudo-channel, so
// the endpoint can sit in the SLR whose ports reach those PCs (a port k of
// SLR0/SLR1 reaches PCs k, k+4, ...: the target's memory, PCs 0-3 from the
// HBM base, needs its four).
//  * AR and AW go to master ((addr - base) >> PC_SHIFT) mod NPM (the target
//    address's PC: the endpoint adds the base), each through a queue of its
//    own (all must have room: the readies don't wait on the address); W follows its AW's master, in AW order (a queue of the
//    masters the AWs went to; a W beat waits for its AW).
//  * R and B come back in request order: a queue of each read's master and
//    beats (each write's master) names the master whose answer is next; only
//    that master's R (B) is taken, a burst beat by beat to its last. Each
//    master answers its own requests in order (one id), so the next answer
//    always comes.
// The endpoint uses one id (its answers come in request order): every
// request goes out with id 0. NPM 1 passes everything through. Not reset:
// the AFU drains the endpoint's requests before a reset, and the queues
// stay paired with the answers still to come.
module foldsim_mem_pcdemux #(
    parameter NPM      = 4,
    parameter PC_SHIFT = 30,
    // Reads and writes in flight (the order queues' entries).
    parameter RDEPTH   = 64,
    parameter WDEPTH   = 64,
    parameter AW       = 64,
    parameter DW       = 512,
    parameter ID_W     = 1,
    localparam MW      = (NPM > 1) ? $clog2(NPM) : 1
) (
    input  wire                 clk,
    input  wire                 reset,
    // The target memory's base (its PC 0).
    input  wire [AW-1:0]        base,

    // From the endpoint (one id; no rlast: it counts its beats).
    input  wire                 s_awvalid,
    output wire                 s_awready,
    input  wire [AW-1:0]        s_awaddr,
    input  wire [7:0]           s_awlen,
    input  wire                 s_wvalid,
    output wire                 s_wready,
    input  wire [DW-1:0]        s_wdata,
    input  wire [DW/8-1:0]      s_wstrb,
    input  wire                 s_wlast,
    output wire                 s_bvalid,
    input  wire                 s_bready,
    input  wire                 s_arvalid,
    output wire                 s_arready,
    input  wire [AW-1:0]        s_araddr,
    input  wire [7:0]           s_arlen,
    output wire                 s_rvalid,
    input  wire                 s_rready,
    output wire [DW-1:0]        s_rdata,

    // To the device-memory masters.
    output wire                 m_awvalid [NPM],
    input  wire                 m_awready [NPM],
    output wire [AW-1:0]        m_awaddr  [NPM],
    output wire [ID_W-1:0]      m_awid    [NPM],
    output wire [7:0]           m_awlen   [NPM],
    output wire                 m_wvalid  [NPM],
    input  wire                 m_wready  [NPM],
    output wire [DW-1:0]        m_wdata   [NPM],
    output wire [DW/8-1:0]      m_wstrb   [NPM],
    output wire                 m_wlast   [NPM],
    input  wire                 m_bvalid  [NPM],
    output wire                 m_bready  [NPM],
    output wire                 m_arvalid [NPM],
    input  wire                 m_arready [NPM],
    output wire [AW-1:0]        m_araddr  [NPM],
    output wire [ID_W-1:0]      m_arid    [NPM],
    output wire [7:0]           m_arlen   [NPM],
    input  wire                 m_rvalid  [NPM],
    output wire                 m_rready  [NPM],
    input  wire [DW-1:0]        m_rdata   [NPM],
    input  wire                 m_rlast   [NPM]
);
`ifdef SIMULATION
    initial begin
        if (NPM < 1 || (NPM & (NPM - 1)) != 0)
            $error("foldsim_mem_pcdemux: NPM must be a power of two");
    end
`endif
    if (NPM == 1) begin : g_pass
        assign m_awvalid[0] = s_awvalid; assign s_awready = m_awready[0];
        assign m_awaddr[0]  = s_awaddr;  assign m_awlen[0] = s_awlen; assign m_awid[0] = '0;
        assign m_wvalid[0]  = s_wvalid;  assign s_wready = m_wready[0];
        assign m_wdata[0]   = s_wdata;   assign m_wstrb[0] = s_wstrb; assign m_wlast[0] = s_wlast;
        assign s_bvalid     = m_bvalid[0]; assign m_bready[0] = s_bready;
        assign m_arvalid[0] = s_arvalid; assign s_arready = m_arready[0];
        assign m_araddr[0]  = s_araddr;  assign m_arlen[0] = s_arlen; assign m_arid[0] = '0;
        assign s_rvalid     = m_rvalid[0]; assign m_rready[0] = s_rready;
        assign s_rdata      = m_rdata[0];
        /* verilator lint_off UNUSEDSIGNAL */
        wire unused = m_rlast[0] | reset | clk | (|base);
        /* verilator lint_on UNUSEDSIGNAL */
    end else begin : g_demux
        localparam RPW = $clog2(RDEPTH);
        localparam WPW = $clog2(WDEPTH);
        localparam LW = PC_SHIFT + MW;
        // base, registered: quasi-static (set before a run), and the demux
        // may sit in another SLR than the control that drives it.
        reg  [AW-1:0] base_q;
        always @(posedge clk)
            base_q <= base;
        wire [LW-1:0] ar_off = s_araddr[LW-1:0] - base_q[LW-1:0];
        wire [LW-1:0] aw_off = s_awaddr[LW-1:0] - base_q[LW-1:0];
        wire [MW-1:0] ar_m = ar_off[PC_SHIFT +: MW];
        wire [MW-1:0] aw_m = aw_off[PC_SHIFT +: MW];

        // Order queues: each read's master (its beats come from the R side),
        // each write's master for W and for B.
        wire          ro_valid, wo_valid, bo_valid;
        wire [MW-1:0] ro_m, wo_m, bo_m;
        wire [RPW:0]  ro_used;
        wire [WPW:0]  wo_used, bo_used;
        /* verilator lint_off UNUSEDSIGNAL */
        wire [RPW+1:0] ro_count;
        wire [WPW+1:0] wo_count, bo_count;
        /* verilator lint_on UNUSEDSIGNAL */
        wire          ro_pop, wo_pop, bo_pop;

        // Per master: AR and AW queues (registered heads, the masters' outputs).
        wire [NPM-1:0] arq_room, awq_room;
        assign s_arready = (&arq_room) && 32'(ro_used) < RDEPTH - 1;
        assign s_awready = (&awq_room) && 32'(wo_used) < WDEPTH - 1 && 32'(bo_used) < WDEPTH - 1;
        wire           ar_take = s_arvalid && s_arready;
        wire           aw_take = s_awvalid && s_awready;
        for (genvar m = 0; m < NPM; ++m) begin : g_m
            wire [AW+7:0] ar_dout, aw_dout;
            wire          ar_v, aw_v;
            wire [2:0]    ar_used, aw_used;
            /* verilator lint_off UNUSEDSIGNAL */
            wire [3:0]    ar_count, aw_count;
            /* verilator lint_on UNUSEDSIGNAL */
            foldsim_vmem_rfifo #(.W(AW + 8), .DEPTH(4)) arq (
                .clk(clk), .push(ar_take && ar_m == MW'(m)), .din({s_arlen, s_araddr}),
                .pop(ar_v && m_arready[m]), .valid(ar_v), .dout(ar_dout), .used(ar_used), .count(ar_count));
            foldsim_vmem_rfifo #(.W(AW + 8), .DEPTH(4)) awq (
                .clk(clk), .push(aw_take && aw_m == MW'(m)), .din({s_awlen, s_awaddr}),
                .pop(aw_v && m_awready[m]), .valid(aw_v), .dout(aw_dout), .used(aw_used), .count(aw_count));
            assign arq_room[m] = (ar_used < 3'd3);
            assign awq_room[m] = (aw_used < 3'd3);
            assign m_arvalid[m] = ar_v;
            assign {m_arlen[m], m_araddr[m]} = ar_dout;
            assign m_arid[m] = '0;
            assign m_awvalid[m] = aw_v;
            assign {m_awlen[m], m_awaddr[m]} = aw_dout;
            assign m_awid[m] = '0;
            // W: the beat to the master of the oldest AW without its data.
            assign m_wvalid[m] = s_wvalid && wo_valid && wo_m == MW'(m);
            assign m_wdata[m]  = s_wdata;
            assign m_wstrb[m]  = s_wstrb;
            assign m_wlast[m]  = s_wlast;
            // B and R: only the master whose answer is next.
            assign m_bready[m] = s_bready && bo_valid && bo_m == MW'(m);
            assign m_rready[m] = s_rready && ro_valid && ro_m == MW'(m);
        end
        assign s_wready = wo_valid && m_wready[wo_m];
        assign wo_pop   = s_wvalid && s_wready && s_wlast;
        assign s_bvalid = bo_valid && m_bvalid[bo_m];
        assign bo_pop   = s_bvalid && s_bready;
        assign s_rvalid = ro_valid && m_rvalid[ro_m];
        assign s_rdata  = m_rdata[ro_m];
        assign ro_pop   = s_rvalid && s_rready && m_rlast[ro_m];

        foldsim_vmem_rfifo #(.W(MW), .DEPTH(RDEPTH)) ro (
            .clk(clk), .push(ar_take), .din(ar_m), .pop(ro_pop), .valid(ro_valid), .dout(ro_m), .used(ro_used), .count(ro_count));
        foldsim_vmem_rfifo #(.W(MW), .DEPTH(WDEPTH)) wo (
            .clk(clk), .push(aw_take), .din(aw_m), .pop(wo_pop), .valid(wo_valid), .dout(wo_m), .used(wo_used), .count(wo_count));
        foldsim_vmem_rfifo #(.W(MW), .DEPTH(WDEPTH)) bo (
            .clk(clk), .push(aw_take), .din(aw_m), .pop(bo_pop), .valid(bo_valid), .dout(bo_m), .used(bo_used), .count(bo_count));
        /* verilator lint_off UNUSEDSIGNAL */
        wire unused = reset | (|s_araddr) | (|s_awaddr) | (|base_q) | (|ar_off) | (|aw_off);
        /* verilator lint_on UNUSEDSIGNAL */
    end
endmodule
