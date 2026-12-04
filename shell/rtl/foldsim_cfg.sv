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

// FoldScout's configuration registers: the simulator's run-time inputs
// (instance counts, pipeline latencies, reset chains' depths, sizes and
// inputs: foldsim_sim.vh FOLDSIM_CFG_*), one 32-bit register each, with a
// descriptor each, in the kernel's control space from FOLDSIM_REG_CFG_BASE
// (see foldsim_regs.vh). A kernel whose simulator has no run-time inputs has
// none of this: the kernel's top instantiates it only with FOLDSIM_CFG_COUNT.
//
// A configuration changes only while the block holds the target, and the
// simulator sees it change only through a reset of the kernel's target side.
// Neither needs the target to make progress: a simulator that takes no step
// (a run-time input's value it refuses, a stall, a wait on memory) is held,
// written and applied to all the same.
//
//   - CFG_CTRL bit 0 (hold) holds the target: CFG_STATUS HELD at once, and
//     the control endpoint gives reset tokens from the next target cycle on
//     (cfg_hold; CFG_STATUS TARGET_HELD once a held cycle has come: only a
//     report, as the target may take no step).
//   - A value is taken only while HELD and nothing is being applied, and
//     only if legal (its range, or one of the values a size lists); any
//     other write of a value is ignored and sets ERROR (sticky, with its
//     cause: NOT_HELD or RANGE).
//   - Clearing hold applies the values, in steps that wait for no target
//     cycle, only for the device-memory side:
//       1. The simulator side is held in reset from now to step 4
//          (sim_reset: the simulator, the control endpoint's token ends and
//          current command, the bubbles), and the simulator's inputs (value)
//          take the written values as it does; the virtual memories'
//          controllers and the static ports are reset for SOFT_CYCLES host
//          cycles (vm_reset): each finishes the writes it took, writes its
//          dirty rows back and answers nothing from before it (its drain).
//       2. Wait until every controller has drained (`drained`) and the
//          memory endpoints' masters have had no transaction in flight for
//          QUIET host cycles (`mem_quiet`): with the simulator in reset no
//          request reaches them, so what they had goes out and is answered.
//       3. The memory endpoints are reset for SOFT_CYCLES host cycles
//          (ep_reset), as the kernel's reset resets them.
//       4. The simulator side leaves its reset: every channel between it and
//          the endpoints starts again at its first token, and the control
//          endpoint counts the target's reset again from its start.
//     CFG_STATUS APPLYING is set until then. The virtual memories' region is
//     then not placed (as after the kernel's reset): device memory is the
//     host's to restore and place again.
//
// So the simulator's inputs never change while it runs, nor in a frame: they
// change while the simulator itself is in reset, and the target sees the new
// configuration from a reset of its own on. (What the simulator's state then
// is: "State between configurations" in README.md's FoldScout section.)
module foldsim_cfg #(
    parameter N = 1,
    // Per input i (at [i*W +: W], W the field's width): its bits, kind
    // (FOLDSIM_CFG_KIND_*), least and most legal value, reset default (the
    // design as elaborated), and the values it lists (a size's: NVALUES of
    // them, from VALUES' VOFF-th; 0: a range).
    parameter [N*8-1:0]  WIDTH   = '0,
    parameter [N*4-1:0]  KIND    = '0,
    parameter [N*32-1:0] MIN     = '0,
    parameter [N*32-1:0] MAX     = '0,
    parameter [N*32-1:0] DEFAULT = '0,
    parameter [N*8-1:0]  NVALUES = '0,
    parameter [N*8-1:0]  VOFF    = '0,
    parameter NV_TOTAL = 0,
    parameter [((NV_TOTAL > 0) ? NV_TOTAL : 1)*32-1:0] VALUES = '0,
    // Host cycles the target side's reset lasts.
    parameter SOFT_CYCLES = 8
) (
    input  wire          clk,
    input  wire          reset,

    // The block's registers, as foldsim_axil_split decodes them: a write of
    // `wa` (a byte offset from FOLDSIM_REG_CFG_BASE), and a read of `ra`
    // whose data is `rdata` the host cycle after.
    input  wire          wr,
    input  wire [11:0]   wa,
    input  wire [31:0]   wdata,
    input  wire          rd,
    input  wire [11:0]   ra,
    output reg  [31:0]   rdata,

    // The simulator's run-time inputs: input i at value[32*i +: its bits].
    output wire [N*32-1:0] value,

    // The control endpoint (foldsim_ctrl CFG): the hold, and whether the
    // current target cycle is a held reset cycle (a report only).
    output wire          hold,
    input  wire          held,
    // The memory endpoints' masters have no transaction in flight; every
    // virtual memory controller and static port has drained (1: none).
    input  wire          mem_quiet,
    input  wire          drained,
    // The apply's resets: the simulator side, the virtual memories'
    // controllers and static ports, the memory endpoints.
    output wire          sim_reset,
    output wire          vm_reset,
    output wire          ep_reset
);
    if (N < 1 || N > 64 || NV_TOTAL > 256) begin : g_size
        $error("foldsim_cfg: 1 to 64 inputs and at most 256 listed values");
    end
    localparam NV = (NV_TOTAL > 0) ? NV_TOTAL : 1;
    localparam SW = $clog2(SOFT_CYCLES + 1);
    localparam QUIET = 16;

    // The values written (applied at the next apply) and the values the
    // simulator has, each of its input's bits (a legal value fits them).
    wire [31:0]  val [N];
    reg          take;          // a legal value written while held: val[v_idx]
    reg          load;          // the apply: cur from val
    reg          hold_r;
    reg          applying;
    // The apply's step (1: the controllers' reset, 2: the wait, 3: the
    // endpoints' reset; 0 outside), its count of host cycles, and the host
    // cycles the endpoints' masters have been quiet.
    reg [1:0]    step;
    reg [SW-1:0] soft_n;
    reg [4:0]    quiet_n;
    reg          err, err_held, err_range;
    reg [31:0]   applies;

    for (genvar i = 0; i < N; ++i) begin : g_value
        localparam W = (WIDTH[8*i +: 8] >= 32 || WIDTH[8*i +: 8] == 0) ? 32 : 32'(WIDTH[8*i +: 8]);
        reg [W-1:0] v, c;
        always @(posedge clk) begin
            if (reset) begin
                v <= W'(DEFAULT[32*i +: 32]);
                c <= W'(DEFAULT[32*i +: 32]);
            end else begin
                if (take && 32'(v_idx) == i)
                    v <= W'(v_data);
                if (load)
                    c <= v;
            end
        end
        assign val[i] = 32'(v);
        assign value[32*i +: 32] = 32'(c);
    end
    assign hold      = hold_r | applying;
    assign sim_reset = applying;
    assign vm_reset  = (step == 2'd1);
    assign ep_reset  = (step == 2'd3);

    // ---- A write of a value: checked the host cycle after ----
    reg         v_wr;
    reg [5:0]   v_idx;
    reg [31:0]  v_data;
    wire [7:0]  v_n    = NVALUES[8*v_idx +: 8];
    wire [7:0]  v_off  = VOFF[8*v_idx +: 8];
    wire [31:0] v_min  = MIN[32*v_idx +: 32];
    wire [31:0] v_max  = MAX[32*v_idx +: 32];
    reg         v_listed;
    always @(*) begin
        v_listed = 1'b0;
        for (integer k = 0; k < NV; ++k)
            if (k >= 32'(v_off) && k < 32'(v_off) + 32'(v_n) && v_data == VALUES[32*k +: 32])
                v_listed = 1'b1;
    end
`ifdef FOLDSIM_CFG_UNCHECKED
    // (A test's kernel only: every value taken, so that the simulator can be
    // given one it refuses -- a size's value not listed -- and the protocol
    // shown to recover from it.)
    wire v_legal = 1'b1 | v_listed | (v_data >= v_min && v_data <= v_max);
`else
    wire v_legal = (v_n != 0) ? v_listed : (v_data >= v_min && v_data <= v_max);
`endif
    wire v_index = (32'(v_idx) < N);

    always @(posedge clk) begin
        if (reset) begin
            hold_r    <= 1'b0;
            applying  <= 1'b0;
            step      <= 2'd0;
            soft_n    <= '0;
            quiet_n   <= '0;
            err       <= 1'b0;
            err_held  <= 1'b0;
            err_range <= 1'b0;
            applies   <= '0;
            v_wr      <= 1'b0;
            take      <= 1'b0;
            load      <= 1'b0;
        end else begin
            v_wr   <= 1'b0;
            take   <= 1'b0;
            load   <= 1'b0;
            if (wr) begin
                case (wa)
                12'(`FOLDSIM_REG_CFG_CTRL - `FOLDSIM_REG_CFG_BASE): begin
                    hold_r <= wdata[0];
                    // Releasing the hold applies the values.
                    if (hold_r && !wdata[0] && !applying) begin
                        applying <= 1'b1;
                        step     <= 2'd1;
                        soft_n   <= SW'(SOFT_CYCLES);
                        load     <= 1'b1;
                    end
                end
                12'(`FOLDSIM_REG_CFG_STATUS - `FOLDSIM_REG_CFG_BASE): begin
                    if (wdata[2]) err <= 1'b0;
                    if (wdata[3]) err_held <= 1'b0;
                    if (wdata[4]) err_range <= 1'b0;
                end
                default:;
                endcase
                if (wa >= 12'(`FOLDSIM_REG_CFG_VALUE(0) - `FOLDSIM_REG_CFG_BASE)
                    && wa < 12'(`FOLDSIM_REG_CFG_VALUE(64) - `FOLDSIM_REG_CFG_BASE)) begin
                    v_wr   <= 1'b1;
                    v_idx  <= 6'((wa - 12'(`FOLDSIM_REG_CFG_VALUE(0) - `FOLDSIM_REG_CFG_BASE)) >> 2);
                    v_data <= wdata;
                end
            end
            // A value is taken while held and nothing is being applied, and
            // only a legal one; else ignored, with the cause.
            if (v_wr && v_index) begin
                if (!(hold_r && !applying)) begin
                    err      <= 1'b1;
                    err_held <= 1'b1;
                end else if (!v_legal) begin
                    err       <= 1'b1;
                    err_range <= 1'b1;
                end else begin
                    take <= 1'b1;
                end
            end
            // The apply's steps (above).
            quiet_n <= !mem_quiet ? 5'd0 : (quiet_n == 5'(QUIET)) ? quiet_n : quiet_n + 1'b1;
            case (step)
            2'd1, 2'd3: begin
                soft_n <= soft_n - 1'b1;
                if (soft_n == 1)
                    step <= (step == 2'd1) ? 2'd2 : 2'd0;
                if (soft_n == 1 && step == 2'd3) begin
                    applying <= 1'b0;
                    applies  <= applies + 32'd1;
                end
            end
            // (The controllers' room is 0 from their reset on until their
            // drain ends: `drained` is low when the wait starts, the kernel's
            // top registering vm_reset.)
            2'd2: if (drained && quiet_n == 5'(QUIET)) begin
                step   <= 2'd3;
                soft_n <= SW'(SOFT_CYCLES);
            end
            default:;
            endcase
        end
    end

    // ---- Reads ----
    // Input i's descriptor: its bits, kind, listed values and their first
    // (FOLDSIM_REG_CFG_DESC), least, most, default.
    /* verilator lint_off UNUSEDSIGNAL */
    wire [11:0] r_doff = ra - 12'(`FOLDSIM_REG_CFG_DESC(0) - `FOLDSIM_REG_CFG_BASE);
    wire [11:0] r_voff = ra - 12'(`FOLDSIM_REG_CFG_VALUE(0) - `FOLDSIM_REG_CFG_BASE);
    wire [11:0] r_loff = ra - 12'(`FOLDSIM_REG_CFG_LIST(0) - `FOLDSIM_REG_CFG_BASE);
    /* verilator lint_on UNUSEDSIGNAL */
    wire [5:0]  r_idx  = r_doff[9:4];
    wire [5:0]  r_vidx = r_voff[7:2];
    wire [7:0]  r_lidx = r_loff[9:2];
    wire        r_in   = (32'(r_idx) < N);
    always @(posedge clk) begin
        if (rd) begin
            rdata <= 32'd0;
            case (ra)
            12'(`FOLDSIM_REG_CFG_INFO - `FOLDSIM_REG_CFG_BASE):
                rdata <= {8'(`FOLDSIM_CFG_MAGIC), 8'd1, 16'(N)};
            12'(`FOLDSIM_REG_CFG_CTRL - `FOLDSIM_REG_CFG_BASE):
                rdata <= {31'd0, hold_r};
            12'(`FOLDSIM_REG_CFG_STATUS - `FOLDSIM_REG_CFG_BASE):
                rdata <= {26'd0, held & hold_r, err_range, err_held, err, applying, hold_r};
            12'(`FOLDSIM_REG_CFG_APPLIES - `FOLDSIM_REG_CFG_BASE):
                rdata <= applies;
            default:;
            endcase
            if (ra >= 12'(`FOLDSIM_REG_CFG_VALUE(0) - `FOLDSIM_REG_CFG_BASE)
                && ra < 12'(`FOLDSIM_REG_CFG_VALUE(64) - `FOLDSIM_REG_CFG_BASE)
                && 32'(r_vidx) < N)
                rdata <= val[r_vidx];
            if (ra >= 12'(`FOLDSIM_REG_CFG_DESC(0) - `FOLDSIM_REG_CFG_BASE)
                && ra < 12'(`FOLDSIM_REG_CFG_DESC(64) - `FOLDSIM_REG_CFG_BASE) && r_in)
                case (r_doff[3:2])
                2'd0: rdata <= {VOFF[8*r_idx +: 8], NVALUES[8*r_idx +: 8], 4'd0, KIND[4*r_idx +: 4],
                                WIDTH[8*r_idx +: 8]};
                2'd1: rdata <= MIN[32*r_idx +: 32];
                2'd2: rdata <= MAX[32*r_idx +: 32];
                default: rdata <= DEFAULT[32*r_idx +: 32];
                endcase
            if (ra >= 12'(`FOLDSIM_REG_CFG_LIST(0) - `FOLDSIM_REG_CFG_BASE)
                && ra < 12'(`FOLDSIM_REG_CFG_LIST(256) - `FOLDSIM_REG_CFG_BASE) && 32'(r_lidx) < NV_TOTAL)
                rdata <= VALUES[32*r_lidx +: 32];
        end
    end
endmodule

// The kernel's control port split between the control endpoint (offsets
// of the first 4 KiB, as AXI4-Lite) and the register blocks of 4 KiB pages:
// the configuration registers (from FOLDSIM_REG_CFG_BASE: c_*) and the
// profile stream's (foldsim_prof.sv, from FOLDSIM_REG_PROF_BASE: p_*); each
// a write's strobe, and a read's strobe whose data comes the host cycle
// after. A kernel without one of the
// blocks ties its side off (its rdata 0). One access at a time: a write once
// both its address and data are in, a read once its address is.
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

    output wire              c_wr,
    output wire [11:0]       c_wa,
    output wire [31:0]       c_wdata,
    output wire              c_rd,
    output wire [11:0]       c_ra,
    input  wire [31:0]       c_rdata,

    output wire              p_wr,
    output wire [11:0]       p_wa,
    output wire [31:0]       p_wdata,
    output wire              p_rd,
    output wire [11:0]       p_ra,
    input  wire [31:0]       p_rdata
);
    // (Outside the blocks' pages (FOLDSIM_REG_CFG_BASE's and
    // FOLDSIM_REG_PROF_BASE's 4 KiB each) and past the endpoint's 4 KiB,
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
    reg        c_rd_r, p_rd_r, c_rv;
    wire       w_hi = (aw_a >> 12) != 0, r_hi = (ar_a >> 12) != 0;
    wire       w_cfg = (aw_a >> 12) == (`FOLDSIM_REG_CFG_BASE >> 12),
               r_cfg = (ar_a >> 12) == (`FOLDSIM_REG_CFG_BASE >> 12);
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
    assign c_wr      = (wst == 2'd0) & aw_got & w_got & w_cfg;
    assign c_wa      = aw_a[11:0];
    assign c_wdata   = w_d;
    assign p_wr      = (wst == 2'd0) & aw_got & w_got & w_prof;
    assign p_wa      = aw_a[11:0];
    assign p_wdata   = w_d;
    assign m_arvalid = (rst == 2'd1);
    assign m_araddr  = ar_a[11:0];
    assign m_rready  = (rst == 2'd2) & s_rready;
    assign s_rvalid  = ((rst == 2'd2) & m_rvalid) | ((rst == 2'd3) & c_rv);
    assign s_rdata   = (rst == 2'd3) ? (c_rd_r ? c_rdata : p_rd_r ? p_rdata : 32'd0) : m_rdata;
    assign c_rd      = (rst == 2'd0) & ar_got & r_cfg;
    assign c_ra      = ar_a[11:0];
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
                c_rd_r <= r_cfg;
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

// A device-memory master with nothing in flight (`quiet`): every read
// answered to its last beat, every write's data sent and its B back, and
// no request offered. From the master's own handshakes, at the kernel's
// reset only (it watches the AXI side, which no target-side reset clears).
module foldsim_axi_quiet (
    input  wire clk,
    input  wire reset,
    input  wire arvalid, input wire arready,
    input  wire rvalid,  input wire rready,  input wire rlast,
    input  wire awvalid, input wire awready,
    input  wire wvalid,  input wire wready,  input wire wlast,
    input  wire bvalid,  input wire bready,
    output wire quiet
);
    // Reads without their last beat; writes without their B, by address
    // and by last data beat.
    reg [15:0] n_r, n_aw, n_w;
    wire ar_hs = arvalid & arready, r_end = rvalid & rready & rlast;
    wire aw_hs = awvalid & awready, w_end = wvalid & wready & wlast;
    wire b_hs  = bvalid & bready;
    always @(posedge clk) begin
        if (reset) begin
            n_r  <= '0;
            n_aw <= '0;
            n_w  <= '0;
        end else begin
            n_r  <= n_r + 16'(ar_hs) - 16'(r_end);
            n_aw <= n_aw + 16'(aw_hs) - 16'(b_hs);
            n_w  <= n_w + 16'(w_end) - 16'(b_hs);
        end
    end
    assign quiet = (n_r == '0) & (n_aw == '0) & (n_w == '0) & ~arvalid & ~awvalid & ~wvalid;
endmodule
