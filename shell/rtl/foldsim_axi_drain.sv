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

// One of the kernel's AXI4 masters, gated for the kernel's drain-then-reset
// (foldsim_afu_reset): between the kernel's master (s_*) and the device
// memory's interconnect (m_*). A reset of the kernel with a transaction of
// its masters in flight leaves the interconnect waiting for beats or taking
// answers no one asked for (on the V80, a NoC NMU that never completes; a
// partial reconfiguration over it can reset the host). The gate drains its
// master first, then stands in for the interconnect while the kernel resets.
//
// The sequencer drives `cmd`, Gray coded so that it crosses clocks a bit at a
// time: PASS 00 -> QUIESCE 01 -> ABSORB 11 -> CLOSE 10 -> PASS.
//  - PASS: wires. Nothing is added to the master's paths but an AND of each
//    valid and ready with a registered pass bit.
//  - QUIESCE: no new AR or AW leaves the master; an offered VALID is never
//    withdrawn (AXI4 A3.2.1: the decision is registered and changes only
//    between offers). Writes already begun on the interconnect side finish:
//    the AW owed to a W burst begun or offered, the W burst owed to an AW
//    taken or offered, the rest of a burst (AXI4 lets W lead its AW). R and B
//    still go to the master. The gate is drained once every AR has had its
//    last R and every AW its B, counted per id (the id's low bits, up to 16
//    classes), with no burst in progress and nothing offered. Two fallbacks
//    keep a stuck master from holding the interconnect: a burst the master
//    does not finish for FILL_AFTER cycles is finished by the gate (its
//    remaining beats with no byte enabled: legal, and they write nothing),
//    and R or B the master does not take for SINK_AFTER cycles are taken by
//    the gate and dropped (`sunk`): the kernel's AXI side then lost answers,
//    and only a new image makes it whole again.
//  - ABSORB (entered only drained): the interconnect side is cut (nothing
//    offered; R and B taken and dropped, though none is owed: a platform
//    may hand out strays while it loads a design) and the gate answers the
//    master as a slave would: each AR, one at a time, with its beats (OKAY,
//    the data undefined), each write with its B, W before its AW or after.
//    The kernel resets behind it, and whatever its controllers still issue
//    on their way through the reset is answered, so their AXI side stays in
//    step. `ack` holds once the master has issued nothing for QUIET cycles.
//  - CLOSE: the gate finishes what it took (a write's beats, its B, a read's
//    beats) and takes nothing new; `ack` once done. Then PASS: an offer the
//    master holds goes to the interconnect as a new one.
//
// `ack` is the gate at the command it has seen (`seen`) with that mode's
// condition met (PASS: at it; QUIESCE: drained; ABSORB: quiet; CLOSE: done),
// `at` the gate at `seen`, held low for a few cycles after every change so a
// value of the mode before never reads as one of the new. The sequencer takes
// `at` and `ack` only while `seen` is its `cmd` (foldsim_drain_rx). The
// control interface is register to register: `cmd` enters through a register
// and every status output leaves one, so a gate may sit in another SLR than
// its sequencer, beside the master it gates (each master's AXI paths pass
// through it combinationally). ASYNC: clk is not the sequencer's (ctl_clk):
// cmd crosses into clk, the status into ctl_clk, through two flops each.
//
// Nothing here has a reset. The shell resets the kernel (ap_rst_n) when it
// reprograms the kernel clock, at every open and before every design write,
// and a drain and its isolation must survive that; the interconnect side's
// counters must too, since the controllers carry their transactions through
// a reset. Every register starts at zero (PASS, nothing in flight) when the
// kernel is configured.
module foldsim_axi_drain #(
    parameter ID_W       = 1,
    parameter DATA_W     = 512,
    parameter ADDR_W     = 64,
    parameter ASYNC      = 0,
    // Transactions in flight per id class: wider than the master ever has.
    parameter COUNT_W    = 12,
    // AW lengths kept for the fill: AWs taken ahead of their W bursts.
    parameter LEN_DEPTH  = 16,
    parameter FILL_AFTER = 4096,
    parameter SINK_AFTER = 4096,
    parameter QUIET      = 1024
) (
    input  wire                clk,
    input  wire                ctl_clk,

    input  wire [1:0]          cmd,
    // In ctl_clk, registered: the command the gate has seen, and its state at
    // that command (the sequencer compares `seen` with its `cmd`).
    output wire [1:0]          seen,
    output wire                at,
    output wire                ack,
    // In ctl_clk: transactions in flight on the interconnect side; answers
    // dropped (sunk) or beats filled since the gate left PASS.
    output wire                busy,
    output wire                sunk,
    output wire                filled,

    input  wire                s_awvalid,
    output wire                s_awready,
    input  wire [ADDR_W-1:0]   s_awaddr,
    input  wire [ID_W-1:0]     s_awid,
    input  wire [7:0]          s_awlen,
    input  wire                s_wvalid,
    output wire                s_wready,
    input  wire [DATA_W-1:0]   s_wdata,
    input  wire [DATA_W/8-1:0] s_wstrb,
    input  wire                s_wlast,
    output wire                s_bvalid,
    input  wire                s_bready,
    output wire [ID_W-1:0]     s_bid,
    input  wire                s_arvalid,
    output wire                s_arready,
    input  wire [ADDR_W-1:0]   s_araddr,
    input  wire [ID_W-1:0]     s_arid,
    input  wire [7:0]          s_arlen,
    output wire                s_rvalid,
    input  wire                s_rready,
    output wire [DATA_W-1:0]   s_rdata,
    output wire                s_rlast,
    output wire [ID_W-1:0]     s_rid,

    output wire                m_awvalid,
    input  wire                m_awready,
    output wire [ADDR_W-1:0]   m_awaddr,
    output wire [ID_W-1:0]     m_awid,
    output wire [7:0]          m_awlen,
    output wire                m_wvalid,
    input  wire                m_wready,
    output wire [DATA_W-1:0]   m_wdata,
    output wire [DATA_W/8-1:0] m_wstrb,
    output wire                m_wlast,
    input  wire                m_bvalid,
    output wire                m_bready,
    input  wire [ID_W-1:0]     m_bid,
    output wire                m_arvalid,
    input  wire                m_arready,
    output wire [ADDR_W-1:0]   m_araddr,
    output wire [ID_W-1:0]     m_arid,
    output wire [7:0]          m_arlen,
    input  wire                m_rvalid,
    output wire                m_rready,
    input  wire [DATA_W-1:0]   m_rdata,
    input  wire                m_rlast,
    input  wire [ID_W-1:0]     m_rid
);
    localparam [1:0] PASS = 2'b00, QUIESCE = 2'b01, ABSORB = 2'b11, CLOSE = 2'b10;
    localparam IDC = (ID_W < 4) ? ID_W : 4;
    localparam NC  = 1 << IDC;
    localparam LW  = 16;
    localparam LDW = (LEN_DEPTH > 1) ? $clog2(LEN_DEPTH) : 1;
    localparam FCW = $clog2(FILL_AFTER + 1);
    localparam SCW = $clog2(SINK_AFTER + 1);
    localparam QW  = $clog2(QUIET + 1);

    // ---- The command, in clk ----
    wire [1:0] cmd_s;
    if (ASYNC != 0) begin : g_cmd_sync
        (* ASYNC_REG = "TRUE" *) reg [1:0] c0, c1;
`ifdef SIMULATION
        initial begin
            c0 = '0;
            c1 = '0;
        end
`endif
        always @(posedge clk) begin
            c0 <= cmd;
            c1 <= c0;
        end
        assign cmd_s = c1;
    end else begin : g_cmd
        // Registered on entry: the sequencer may be an SLR away.
        reg [1:0] c0;
`ifdef SIMULATION
        initial c0 = '0;
`endif
        always @(posedge clk)
            c0 <= cmd;
        assign cmd_s = c0;
    end

    reg [1:0] mode;
    // The interconnect side drained, and nothing more can leave (registered).
    reg       drained;
    wire      rsp_empty;
    wire      iso = mode[1];

    // ---- The interconnect side: handshakes and what is in flight ----
    wire ar_fire = m_arvalid & m_arready;
    wire r_end   = m_rvalid & m_rready & m_rlast;
    wire aw_fire = m_awvalid & m_awready;
    wire w_fire  = m_wvalid & m_wready;
    wire b_fire  = m_bvalid & m_bready;

    reg [COUNT_W-1:0] rd_n [NC], wr_n [NC];
    reg               w_inb;      // a W burst in progress
    reg [LW-1:0]      aw_lead;    // AWs taken minus W bursts begun
    reg               ar_off, aw_off, w_off;   // an offer not taken last cycle
    reg               blocked;    // no new request leaves (mode, a cycle late)
    wire w_start   = w_fire & ~w_inb;
    wire lead_neg  = aw_lead[LW-1];
    wire lead_zero = (aw_lead == '0);
    wire lead_pos  = ~lead_neg & ~lead_zero;
    wire lead_m1   = (aw_lead == '1);
`ifdef SIMULATION
    initial begin
        for (int c = 0; c < NC; ++c) begin
            rd_n[c] = '0;
            wr_n[c] = '0;
        end
        w_inb   = 1'b0;
        aw_lead = '0;
        ar_off  = 1'b0;
        aw_off  = 1'b0;
        w_off   = 1'b0;
        blocked = 1'b0;
        mode    = PASS;
        drained = 1'b0;
    end
`endif
    // Isolated (ABSORB, CLOSE: entered only drained, nothing leaves) nothing
    // is in flight, and an answer the interconnect gives then is a stray: an
    // XRT card's platform hands a parked kernel R and B no request asked for
    // while it loads a design over it. It is taken and dropped; counted, it
    // would take a count below zero, and the gate, reopened, would stay busy
    // for good (the next drain REFUSED, the next load hung).
    for (genvar c = 0; c < NC; ++c) begin : g_cnt
        always @(posedge clk) begin
            if (iso) begin
                rd_n[c] <= '0;
                wr_n[c] <= '0;
            end else begin
                rd_n[c] <= rd_n[c] + COUNT_W'(ar_fire && (32'(m_arid[IDC-1:0]) == c))
                                   - COUNT_W'(r_end && (32'(m_rid[IDC-1:0]) == c));
                wr_n[c] <= wr_n[c] + COUNT_W'(aw_fire && (32'(m_awid[IDC-1:0]) == c))
                                   - COUNT_W'(b_fire && (32'(m_bid[IDC-1:0]) == c));
            end
        end
    end
    reg cnt_zero;
    always @(*) begin
        cnt_zero = 1'b1;
        for (int c = 0; c < NC; ++c)
            if (rd_n[c] != '0 || wr_n[c] != '0)
                cnt_zero = 1'b0;
    end
    always @(posedge clk) begin
        if (w_fire)
            w_inb <= ~m_wlast;
        aw_lead <= aw_lead + LW'(aw_fire) - LW'(w_start);
        ar_off  <= m_arvalid & ~m_arready;
        aw_off  <= m_awvalid & ~m_awready;
        w_off   <= m_wvalid & ~m_wready;
        blocked <= (mode != PASS);
        // Drained: nothing in flight or owed, nothing offered, and blocked a
        // cycle already, so nothing can be offered next cycle either.
        drained <= (mode != PASS) & blocked & cnt_zero & lead_zero & ~w_inb
                 & ~m_arvalid & ~m_awvalid & ~m_wvalid;
    end

    // ---- The pass bits (registers only behind them) ----
    wire aw_owed = lead_neg | (lead_zero & w_off & ~w_inb);
    wire w_owed  = lead_pos | (lead_zero & aw_off);
    wire ar_pass = ~blocked | ar_off;
    wire aw_pass = ~blocked | aw_off | aw_owed;
    wire w_pass  = ~blocked | w_off | w_inb | w_owed;

    // ---- The fill: the lengths of the AWs ahead of their bursts, oldest
    // first, and the burst in progress (its length, known unless its AW came
    // after its first beat, and its beats so far) ----
    reg [7:0]     lf [LEN_DEPTH];
    reg [LDW-1:0] lf_wp, lf_rp;
    reg [LDW:0]   lf_n;
    reg           lf_lost;    // an AW's length not kept: no fill until resynchronized
    reg [7:0]     cur_len, w_beats;
    reg           cur_known;
    reg           fill, fv, fl;
    reg [FCW-1:0] fill_wait;
`ifdef SIMULATION
    initial begin
        lf_wp     = '0;
        lf_rp     = '0;
        lf_n      = '0;
        lf_lost   = 1'b0;
        cur_len   = '0;
        w_beats   = '0;
        cur_known = 1'b0;
        fill      = 1'b0;
        fv        = 1'b0;
        fl        = 1'b0;
        fill_wait = '0;
    end
`endif
    // An AW taken ahead of its burst; a burst begun whose AW came first.
    wire pair_now = aw_fire & w_start & lead_zero;
    wire push_len = aw_fire & ~lead_neg & ~pair_now;
    wire pop_len  = w_start & lead_pos;
    always @(posedge clk) begin
        if (lead_zero & ~w_inb & ~aw_fire & ~w_fire) begin
            // Nothing ahead or in progress: the lengths are in step again.
            lf_rp   <= lf_wp;
            lf_n    <= '0;
            lf_lost <= 1'b0;
        end else begin
            if (push_len) begin
                if (lf_n == (LDW + 1)'(LEN_DEPTH) && !pop_len) begin
                    lf_lost <= 1'b1;
                end else begin
                    lf[lf_wp] <= m_awlen;
                    lf_wp     <= lf_wp + 1'b1;
                end
            end
            if (pop_len && lf_n != '0)
                lf_rp <= lf_rp + 1'b1;
            lf_n <= lf_n + (LDW + 1)'(push_len && !(lf_n == (LDW + 1)'(LEN_DEPTH) && !pop_len))
                         - (LDW + 1)'(pop_len && lf_n != '0);
        end
        if (w_start) begin
            w_beats <= 8'd1;
            if (pair_now) begin
                cur_len   <= m_awlen;
                cur_known <= 1'b1;
            end else if (pop_len && !lf_lost && lf_n != '0) begin
                cur_len   <= lf[lf_rp];
                cur_known <= 1'b1;
            end else begin
                cur_known <= 1'b0;
            end
        end else begin
            if (w_fire)
                w_beats <= w_beats + 8'd1;
            // The AW of the burst in progress, after its first beat.
            if (aw_fire && lead_m1 && w_inb) begin
                cur_len   <= m_awlen;
                cur_known <= 1'b1;
            end
        end
    end
    // The next beat the gate can supply, and whether it ends its burst.
    wire       fill_ok   = w_inb ? cur_known : (lead_pos & ~lf_lost & (lf_n != '0));
    wire [7:0] fill_len  = w_inb ? cur_len : lf[lf_rp];
    wire       fill_last = w_inb ? (w_beats == fill_len) : (fill_len == 8'd0);
    always @(posedge clk) begin
        if (mode != QUIESCE) begin
            fill      <= 1'b0;
            fill_wait <= '0;
        end else if (!fill) begin
            // W owed, nothing offered, for FILL_AFTER cycles: the gate takes W
            // over (from the next cycle, with nothing offered in between).
            if ((lead_pos | w_inb) & ~m_wvalid & ~w_off) begin
                if (fill_wait == FCW'(FILL_AFTER))
                    fill <= 1'b1;
                else
                    fill_wait <= fill_wait + 1'b1;
            end else begin
                fill_wait <= '0;
            end
        end
        // A filled beat is offered from a register and held until taken; the
        // next is decided after the trackers took this one.
        if (!fill || (fv && m_wready)) begin
            fv <= 1'b0;
        end else if (!fv && fill_ok && (lead_pos | w_inb)) begin
            fv <= 1'b1;
            fl <= fill_last;
        end
    end

    // ---- The sink: R or B the master does not take, taken and dropped ----
    reg           sink;
    reg [SCW-1:0] sink_wait;
`ifdef SIMULATION
    initial begin
        sink      = 1'b0;
        sink_wait = '0;
    end
`endif
    always @(posedge clk) begin
        if (mode != QUIESCE) begin
            sink      <= 1'b0;
            sink_wait <= '0;
        end else if (!sink) begin
            if (((m_rvalid & ~m_rready) | (m_bvalid & ~m_bready)) & ~(m_rvalid & m_rready) & ~b_fire) begin
                if (sink_wait == SCW'(SINK_AFTER))
                    sink <= 1'b1;
                else
                    sink_wait <= sink_wait + 1'b1;
            end else begin
                sink_wait <= '0;
            end
        end
    end

    // ---- The responder (ABSORB, CLOSE) ----
    reg            r_busy, a_v, w_in, b_v;
    reg [ID_W-1:0] r_id, a_id, b_id;
    reg [7:0]      r_left;
    reg [3:0]      w_done;    // whole W bursts not yet paired with an AW (a new one begun below 7)
`ifdef SIMULATION
    initial begin
        r_busy = 1'b0;
        a_v    = 1'b0;
        w_in   = 1'b0;
        b_v    = 1'b0;
        w_done = '0;
    end
`endif
    wire r_arready = (mode == ABSORB) & ~r_busy;
    wire r_awready = ((mode == ABSORB) | ((mode == CLOSE) & (w_done != '0))) & ~a_v;
    wire r_wready  = w_in | ((mode == ABSORB) & (w_done < 4'd7)) | ((mode == CLOSE) & a_v & (w_done == '0));
    wire ar_take   = iso & s_arvalid & r_arready;
    wire aw_take   = iso & s_awvalid & r_awready;
    wire w_take    = iso & s_wvalid & r_wready;
    wire b_go      = a_v & (w_done != '0) & (~b_v | s_bready);
    always @(posedge clk) begin
        if (ar_take) begin
            r_busy <= 1'b1;
            r_id   <= s_arid;
            r_left <= s_arlen;
        end else if (r_busy & s_rready) begin
            r_busy <= (r_left != 8'd0);
            r_left <= r_left - 8'd1;
        end
        if (w_take)
            w_in <= ~s_wlast;
        w_done <= w_done + 4'(w_take & s_wlast) - 4'(b_go);
        if (aw_take) begin
            a_v  <= 1'b1;
            a_id <= s_awid;
        end else if (b_go) begin
            a_v  <= 1'b0;
        end
        if (b_go) begin
            b_v  <= 1'b1;
            b_id <= a_id;
        end else if (s_bready) begin
            b_v  <= 1'b0;
        end
    end
    assign rsp_empty = ~r_busy & ~a_v & ~w_in & (w_done == '0) & ~b_v;

    // ---- The mode ----
    reg [QW-1:0] qcnt;
    reg [1:0]    mode_q;
    reg [2:0]    hold;
    reg          at_r, ack_r, sunk_r, filled_r;
    reg [1:0]    seen_r;   // the command at_r and ack_r answer
`ifdef SIMULATION
    initial begin
        seen_r   = PASS;
        qcnt     = '0;
        mode_q   = PASS;
        hold     = '0;
        at_r     = 1'b0;
        ack_r    = 1'b0;
        sunk_r   = 1'b0;
        filled_r = 1'b0;
    end
`endif
    wire quiet = (qcnt == QW'(QUIET));
    wire cond  = (mode == PASS) | ((mode == QUIESCE) & drained) | ((mode == ABSORB) & quiet)
               | ((mode == CLOSE) & rsp_empty);
    always @(posedge clk) begin
        case (mode)
        PASS:    if (cmd_s == QUIESCE) mode <= QUIESCE;
        QUIESCE: if (cmd_s == PASS) mode <= PASS;
                 else if (cmd_s == ABSORB && drained) mode <= ABSORB;
        ABSORB:  if (cmd_s == CLOSE) mode <= CLOSE;
        default: if (cmd_s == PASS && rsp_empty) mode <= PASS;
                 else if (cmd_s == ABSORB) mode <= ABSORB;
        endcase
        if (mode != ABSORB || s_arvalid || s_awvalid || s_wvalid || !rsp_empty)
            qcnt <= '0;
        else if (!quiet)
            qcnt <= qcnt + 1'b1;
        mode_q <= mode;
        seen_r <= cmd_s;
        hold   <= (mode != mode_q) ? 3'd7 : ((hold != '0) ? hold - 3'd1 : '0);
        at_r   <= (mode == cmd_s) & (mode == mode_q) & (hold == '0);
        ack_r  <= (mode == cmd_s) & (mode == mode_q) & (hold == '0) & cond;
        // The fallbacks' marks, from leaving PASS on.
        if (mode == PASS) begin
            sunk_r   <= 1'b0;
            filled_r <= 1'b0;
        end else begin
            if (sink & (m_rvalid | m_bvalid))
                sunk_r <= 1'b1;
            if (fill & fv)
                filled_r <= 1'b1;
        end
    end
    wire busy_c = ~(cnt_zero & lead_zero & ~w_inb);

    // ---- Status, in ctl_clk, from registers: `at` and `ack` with the command
    // they answer (`seen`), so the sequencer does not take an old command's
    // answer for a new one ----
    reg busy_q;
`ifdef SIMULATION
    initial busy_q = 1'b0;
`endif
    always @(posedge clk)
        busy_q <= busy_c;
    if (ASYNC != 0) begin : g_st_sync
        (* ASYNC_REG = "TRUE" *) reg [6:0] s0, s1;
`ifdef SIMULATION
        initial begin
            s0 = '0;
            s1 = '0;
        end
`endif
        always @(posedge ctl_clk) begin
            s0 <= {seen_r, at_r, ack_r, busy_q, sunk_r, filled_r};
            s1 <= s0;
        end
        assign {seen, at, ack, busy, sunk, filled} = s1;
    end else begin : g_st
        /* verilator lint_off UNUSEDSIGNAL */
        wire unused_ctl_clk = ctl_clk;
        /* verilator lint_on UNUSEDSIGNAL */
        assign {seen, at, ack, busy, sunk, filled} = {seen_r, at_r, ack_r, busy_q, sunk_r, filled_r};
    end

    // ---- The paths ----
    assign m_arvalid = s_arvalid & ar_pass;
    assign m_araddr  = s_araddr;
    assign m_arid    = s_arid;
    assign m_arlen   = s_arlen;
    assign s_arready = iso ? r_arready : (m_arready & ar_pass);
    assign s_rvalid  = iso ? r_busy : (m_rvalid & ~sink);
    assign s_rdata   = m_rdata;
    assign s_rlast   = iso ? (r_left == 8'd0) : m_rlast;
    assign s_rid     = iso ? r_id : m_rid;
    assign m_rready  = s_rready | sink | iso;

    assign m_awvalid = s_awvalid & aw_pass;
    assign m_awaddr  = s_awaddr;
    assign m_awid    = s_awid;
    assign m_awlen   = s_awlen;
    assign s_awready = iso ? r_awready : (m_awready & aw_pass);
    assign m_wvalid  = fill ? fv : (s_wvalid & w_pass);
    assign m_wdata   = s_wdata;
    assign m_wstrb   = fill ? '0 : s_wstrb;
    assign m_wlast   = fill ? fl : s_wlast;
    assign s_wready  = iso ? r_wready : (m_wready & w_pass & ~fill);
    assign s_bvalid  = iso ? b_v : (m_bvalid & ~sink);
    assign s_bid     = iso ? b_id : m_bid;
    assign m_bready  = s_bready | sink | iso;

`ifdef SIMULATION
    reg stray_seen;
    initial stray_seen = 1'b0;
    always @(posedge clk) begin
        if (mode == ABSORB && mode_q == QUIESCE && !cnt_zero)
            $error("foldsim_axi_drain: absorbing with transactions in flight");
        if (iso && (m_rvalid || m_bvalid) && !stray_seen) begin
            $display("foldsim_axi_drain: %m: a stray answer from the interconnect while isolated (dropped)");
            stray_seen <= 1'b1;
        end
    end
`endif
endmodule
