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

// N virtual memories of any classes behind one controller (foldsim --vmem-group
// slr: the memories of an SLR group): a request queue and per-member row
// descriptors in front of foldsim_vmem (or foldsim_vport_ctl).
//
// Each member keeps the port contract of a controller of its own, as in
// foldsim_vmem_group: its read and write of a host cycle (one FIFO entry, the
// read's and the write's instances apart: an off-chip page column reads one
// instance's page and writes another's), its responses tagged with the
// instance, its own `free` (twice its free entries but one). The entries leave
// one a cycle, round robin, while the controller has room.
//
// The members differ in classes, instance counts, rows, data and mask widths.
// Each has a descriptor: its instance bits MIW (of which the top MTW are a tag
// of its own, a vmem-rings image's: returned, not part of the address), its row
// bits MAW, data bits MDW, mask bits MMW and the first controller row of its
// block MBASE. Member m's row r of instance i is controller row
// MBASE[m] | (i << MAW[m]) | r: a block of 2^(MIW - MTW + MAW) rows, aligned
// (the compiler places the blocks largest first), so the controller sees one
// instance (INSTANCES 1) and its rows are disjoint across members. Every
// guarantee of the controller holds per row, so per (member, instance, row).
// The member and its whole instance (its tag included) ride in the
// controller's tag (TAGW = clog2(N) + PIW): the answer goes to that member
// with that instance. The controller's rows are the widest member's bytes; a
// member's data is zero-extended to DW bits, and its mask enables its own bytes
// (all of them with a whole-row enable) and the padding above (written as zeros,
// never read). With foldsim_vport_ctl (VPORT) a member's request moves only its
// own beats, ceil(MDW/512) of the row's (its read's burst, and its write's):
// a pool of narrow and wide members (a 32-bit and a 3200-bit memory) spends
// on each request its member's beats, not the widest member's -- the beats of
// a controller's one AXI master are the pool's bandwidth. The beats above a
// member's own are padding, never read, so not written either.
//
// Reset and moves are foldsim_vmem_group's: a reset drains the FIFOs' writes
// into the controller (their reads dropped) and then resets the controller;
// free stays 0 until its drain ends. A move holds the base, drains the FIFOs
// against the old region, and starts the controller's move once no member
// issued for QUIET cycles.
module foldsim_vmem_pool #(
    // Members.
    parameter N              = 2,
    // The ports' instance bits: the widest member's (a member's are its low
    // MIW bits).
    parameter PIW            = 8,
    // The controller's row bits: every member's block.
    parameter AW             = 10,
    // The controller's row data and mask bits (DW/8 byte enables, or 1).
    parameter DW             = 512,
    parameter MW             = DW / 8,
    // Each member's descriptor.
    parameter int MIW [N]    = '{default: PIW},
    parameter int MTW [N]    = '{default: 0},
    parameter int MAW [N]    = '{default: 1},
    parameter int MDW [N]    = '{default: DW},
    parameter int MMW [N]    = '{default: MW},
    parameter longint MBASE [N] = '{default: 0},
    parameter RDW_READ_FIRST = 1,
    parameter QUEUE          = 32,
    parameter AXI_ID_W       = 4,
    parameter OUTSTANDING    = 16,
    // foldsim_vmem READ_IDS (its controller; a static port reads on id 0).
    parameter READ_IDS       = 0,
    parameter CACHE_ROWS     = 0,
    parameter KNOWN_ZERO     = 1,
    parameter KZ_SHIFT       = 0,
    parameter ROW_BYTES      = (((DW + 7) / 8) > 64) ? (1 << $clog2((DW + 7) / 8)) : 64,
    parameter WRITES_OUT     = 128,
    parameter HAZARD_BITS    = $clog2(QUEUE + WRITES_OUT) + 3,
    parameter SEQ_W          = 16,
    parameter FORWARD        = 1,
    // FIFO entries per member, a power of two of at least 8.
    parameter FIFO           = 8,
    parameter TELEMETRY      = 1,
    // The controller: foldsim_vmem (0), or foldsim_vport_ctl (its zero fill
    // covering the image's BYTES bytes).
    parameter VPORT          = 0,
    parameter longint BYTES  = 0,
    // (VPORT) The controller's rows striped over LANES masters l_*
    // (foldsim_vport_ctl LANES, LANE_ASYNC, LANE_SAME_CLOCK, LANE_FIXED, LANE_BASE, RCAP); 0:
    // the one master m_*.
    parameter LANES          = 0,
    parameter LANE_ASYNC     = 0,
    parameter LANE_SAME_CLOCK = 0,
    parameter LANE_FIXED     = 0,
    parameter [64*64-1:0] LANE_BASE = '0,
    parameter RCAP           = 64,
    localparam NL            = (LANES > 0) ? LANES : 1,
    localparam LAXW          = (LANE_ASYNC != 0) ? 256 : 512,
    localparam GF            = $clog2(2 * FIFO + 1)
) (
    input  wire                        clk,
    input  wire                        reset,
    // With reset, the kernel's drain-then-reset (foldsim_afu_reset): the
    // FIFOs' requests are dropped and the controller is reset at once, without
    // first draining them into it, so a controller that takes nothing (stuck)
    // is reset too. What the controller then issues on its way through the
    // reset is answered by the gates in front of the kernel's masters.
    input  wire                        hard,

    input  wire                        rd_valid [N],
    input  wire [PIW-1:0]              rd_inst  [N],
    input  wire [AW-1:0]               rd_row   [N],
    input  wire                        wr_valid [N],
    input  wire [PIW-1:0]              wr_inst  [N],
    input  wire [AW-1:0]               wr_row   [N],
    input  wire [DW-1:0]               wr_data  [N],
    input  wire [MW-1:0]               wr_mask  [N],

    output wire                        rsp_valid [N],
    output wire [PIW-1:0]              rsp_inst,
    output wire [DW-1:0]               rsp_data,

    output reg  [GF-1:0]               free [N],

    input  wire [63:0]                 base,
    input  wire                        zero,
    input  wire                        move,
    output wire                        moving,

    output wire                        m_awvalid,
    input  wire                        m_awready,
    output wire [63:0]                 m_awaddr,
    output wire [AXI_ID_W-1:0]         m_awid,
    output wire [7:0]                  m_awlen,
    output wire                        m_wvalid,
    input  wire                        m_wready,
    output wire [511:0]                m_wdata,
    output wire [63:0]                 m_wstrb,
    output wire                        m_wlast,
    input  wire                        m_bvalid,
    output wire                        m_bready,
    input  wire [AXI_ID_W-1:0]         m_bid,
    output wire                        m_arvalid,
    input  wire                        m_arready,
    output wire [63:0]                 m_araddr,
    output wire [AXI_ID_W-1:0]         m_arid,
    output wire [7:0]                  m_arlen,
    input  wire                        m_rvalid,
    output wire                        m_rready,
    input  wire [511:0]                m_rdata,
    input  wire [AXI_ID_W-1:0]         m_rid,
    input  wire                        m_rlast,

    // (LANES) The lanes' masters (foldsim_vport_ctl's l_*), in m_clk where
    // LANE_ASYNC.
    /* verilator lint_off UNUSEDSIGNAL */
    input  wire                        m_clk,
    output wire [NL-1:0]               l_awvalid,
    input  wire [NL-1:0]               l_awready,
    output wire [NL*64-1:0]            l_awaddr,
    output wire [NL*8-1:0]             l_awlen,
    output wire [NL-1:0]               l_wvalid,
    input  wire [NL-1:0]               l_wready,
    output wire [NL*LAXW-1:0]          l_wdata,
    output wire [NL*LAXW/8-1:0]        l_wstrb,
    output wire [NL-1:0]               l_wlast,
    input  wire [NL-1:0]               l_bvalid,
    output wire [NL-1:0]               l_bready,
    output wire [NL-1:0]               l_arvalid,
    input  wire [NL-1:0]               l_arready,
    output wire [NL*64-1:0]            l_araddr,
    output wire [NL*8-1:0]             l_arlen,
    input  wire [NL-1:0]               l_rvalid,
    output wire [NL-1:0]               l_rready,
    input  wire [NL*LAXW-1:0]          l_rdata,
    input  wire [NL-1:0]               l_rlast,
    /* verilator lint_on UNUSEDSIGNAL */

    output wire [7*48-1:0]             tel
);
    localparam TW    = (N > 1) ? $clog2(N) : 1;
    // The controller's tag: the member and its whole instance; one instance.
    localparam CT    = TW + PIW;
    localparam FW    = $clog2(QUEUE + 1);
    localparam PW    = $clog2(FIFO);
    localparam CW    = $clog2(FIFO + 1);
    localparam QUIET = 15;

`ifdef SIMULATION
    initial begin
        if (N < 2)
            $error("foldsim_vmem_pool: N must be at least 2 (one memory takes foldsim_vmem)");
        if (FIFO < 8 || (FIFO & (FIFO - 1)) != 0)
            $error("foldsim_vmem_pool: FIFO must be a power of two of at least 8");
        for (integer m = 0; m < N; ++m) begin
            if (MDW[m] < 1 || MDW[m] > DW || MAW[m] < 1 || MIW[m] < 1 || MIW[m] > PIW || MTW[m] < 0
                || MTW[m] >= MIW[m])
                $error("foldsim_vmem_pool: member %0d's widths out of range", m);
            if (MMW[m] != 1 && (MW == 1 || MMW[m] * 8 != MDW[m]))
                $error("foldsim_vmem_pool: member %0d's mask must be 1 or MDW/8 byte enables", m);
            if ((MBASE[m] % (64'(1) << (MIW[m] - MTW[m] + MAW[m]))) != 0
                || MBASE[m] + (64'(1) << (MIW[m] - MTW[m] + MAW[m])) > (64'(1) << AW))
                $error("foldsim_vmem_pool: member %0d's block must be aligned and in the image", m);
        end
    end
`endif

    // ---- The controller's side ----
    wire              c_rd, c_wr;
    wire [CT:0]       c_rinst, c_winst;
    wire [AW-1:0]     c_rrow, c_wrow;
    wire [DW-1:0]     c_wdata;
    wire [MW-1:0]     c_wmask;
    wire              c_rsp_valid;
    wire [CT:0]       c_rsp_inst;
    wire [FW-1:0]     c_free;
    wire              c_moving;
    reg               c_reset;
    wire              c_move;
    wire [63:0]       c_base;

    reg               rst_pend, c_drain, mv_pend, mv_tail;
    reg  [3:0]        mv_cnt;
    reg  [63:0]       base_q;
`ifdef SIMULATION
    initial begin
        rst_pend = 1'b0;
        c_drain  = 1'b0;
        mv_pend  = 1'b0;
        mv_tail  = 1'b0;
        c_reset  = 1'b0;
    end
`endif

    // A row's beats, and each member's own (VPORT: its requests' bursts).
    localparam RBEATS = ((DW + 7) / 8 * 8 + 511) / 512;
    localparam LLW    = $clog2(RBEATS + 1);
    /* verilator lint_off UNUSEDSIGNAL */
    function automatic int member_beats(input int m);
        member_beats = ((MDW[m] + 7) / 8 * 8 + 511) / 512;
    endfunction
    /* verilator lint_on UNUSEDSIGNAL */

    // ---- The members' FIFOs, their heads in the controller's terms ----
    wire [N-1:0]      push, nonempty, many, grant_pop;
    wire [CW-1:0]     cnt_next [N];
    reg  [N-1:0]      grant;
    wire              room_ok = (c_free >= FW'(2));
    wire              drop_rd = reset | rst_pend;
    wire [PIW-1:0]    h_rinst [N], h_winst [N];
    wire              h_rd    [N], h_wr [N];
    wire [AW-1:0]     h_rrow  [N], h_wrow [N];
    wire [DW-1:0]     h_wdata [N];
    wire [MW-1:0]     h_wmask [N];

    for (genvar m = 0; m < N; ++m) begin : g_member
        localparam I  = MIW[m];
        localparam IA = MIW[m] - MTW[m];
        localparam A  = MAW[m];
        localparam D  = MDW[m];
        localparam K  = MMW[m];
        localparam EW = 2 + 2 * I + 2 * A + D + K;
        reg  [EW-1:0] mem [FIFO];
        reg  [PW-1:0] wp, rp;
        reg  [CW-1:0] cnt;
`ifdef SIMULATION
        initial begin
            wp  = '0;
            rp  = '0;
            cnt = '0;
        end
`endif
        assign push[m]      = rd_valid[m] | wr_valid[m];
        assign grant_pop[m] = grant[m] & room_ok & ~c_reset;
        always @(posedge clk) begin
            if (push[m]) begin
                mem[wp] <= {rd_valid[m], wr_valid[m], rd_inst[m][I-1:0], wr_inst[m][I-1:0],
                            rd_row[m][A-1:0], wr_row[m][A-1:0], wr_data[m][D-1:0], wr_mask[m][K-1:0]};
                wp <= wp + 1'b1;
            end
            // (A hard reset drops every entry, this cycle's included; the
            // RAM's write stays the push alone.)
            if (hard)
                rp <= wp + PW'(push[m]);
            else if (grant_pop[m])
                rp <= rp + 1'b1;
            cnt <= hard ? '0 : cnt_next[m];
        end
        assign cnt_next[m] = cnt + CW'(push[m]) - CW'(grant_pop[m]);
        assign nonempty[m] = (cnt != '0);
        assign many[m]     = (cnt > CW'(1));
        wire [EW-1:0] h = mem[rp];
        wire [I-1:0]  ri, wi;
        wire [A-1:0]  rrow, wrow;
        wire [K-1:0]  mask = h[K-1:0];
        assign {h_rd[m], h_wr[m], ri, wi, rrow, wrow} = h[EW-1 -: 2 + 2 * I + 2 * A];
        assign h_rinst[m] = PIW'(ri);
        assign h_winst[m] = PIW'(wi);
        // The descriptor: the block's base, the instance (its tag left out)
        // above the row.
        assign h_rrow[m]  = AW'(MBASE[m]) | (AW'(ri[IA-1:0]) << A) | AW'(rrow);
        assign h_wrow[m]  = AW'(MBASE[m]) | (AW'(wi[IA-1:0]) << A) | AW'(wrow);
        assign h_wdata[m] = DW'(h[K +: D]);
        if (MW == 1) begin : g_row_en
            assign h_wmask[m] = MW'(mask);
        end else if (K == 1) begin : g_whole
            assign h_wmask[m] = '1;
            /* verilator lint_off UNUSEDSIGNAL */
            wire unused_mask = mask;
            /* verilator lint_on UNUSEDSIGNAL */
        end else begin : g_bytes
            assign h_wmask[m] = ~MW'(0) << K | MW'(mask);
        end
        /* verilator lint_off UNUSEDSIGNAL */
        wire unused = (|wr_data[m]) | (|rd_row[m]) | (|wr_row[m]) | (|wr_mask[m]) | (|rd_inst[m])
                    | (|wr_inst[m]);
        /* verilator lint_on UNUSEDSIGNAL */

`ifdef SIMULATION
        always @(posedge clk) begin
            if (push[m] & (cnt == CW'(FIFO)) & ~grant_pop[m])
                $error("foldsim_vmem_pool: member %0d's FIFO overflows", m);
            if (grant[m] & ~nonempty[m])
                $error("foldsim_vmem_pool: member %0d granted while empty", m);
        end
`endif
    end

    wire block = reset | rst_pend | c_reset | c_drain | move | mv_pend | c_moving;
    always @(posedge clk) begin
        for (integer m = 0; m < N; ++m)
            free[m] <= (block | (cnt_next[m] == CW'(FIFO))) ? '0 : GF'(2 * (FIFO - 1 - 32'(cnt_next[m])));
    end

    // ---- The grant, a cycle ahead: round robin (foldsim_vmem_group's) ----
    reg  [N-1:0] after_q;
    wire [N-1:0] want, left;
    for (genvar m = 0; m < N; ++m) begin : g_want
        assign want[m] = many[m] | (nonempty[m] & ~grant[m]) | push[m];
        assign left[m] = (cnt_next[m] != '0);
    end
    function automatic [N-1:0] lowest(input [N-1:0] x);
        for (integer i = 0; i < N; ++i)
            lowest[i] = x[i] & ~(|(x & N'((N'(1) << i) - 1'b1)));
    endfunction
    function automatic [N-1:0] above(input [N-1:0] x);
        for (integer i = 0; i < N; ++i)
            above[i] = |(x & N'((N'(1) << i) - 1'b1));
    endfunction
    wire [N-1:0] hi     = want & after_q;
    wire         any_hi = |hi;
    wire [N-1:0] pick   = any_hi ? lowest(hi) : lowest(want);
    wire [N-1:0] next   = any_hi ? above(hi) : above(want);
`ifdef SIMULATION
    initial begin
        grant   = '0;
        after_q = '0;
    end
`endif
    always @(posedge clk) begin
        grant <= hard ? '0 : pick;
        if (|want)
            after_q <= next;
    end

    // ---- The granted entry, to the controller ----
    reg              s_rd, s_wr;
    reg [TW-1:0]     s_tag;
    reg [PIW-1:0]    s_rinst, s_winst;
    reg [AW-1:0]     s_rrow, s_wrow;
    reg [DW-1:0]     s_wdata;
    reg [MW-1:0]     s_wmask;
    reg [LLW-1:0]    s_len;
    always @(*) begin
        s_rd    = 1'b0;
        s_wr    = 1'b0;
        s_tag   = '0;
        s_rinst = '0;
        s_winst = '0;
        s_rrow  = '0;
        s_wrow  = '0;
        s_wdata = '0;
        s_wmask = '0;
        s_len   = '0;
        for (integer m = 0; m < N; ++m) begin
            if (grant[m]) begin
                s_len   = s_len   | LLW'(member_beats(m) - 1);
                s_rd    = s_rd    | h_rd[m];
                s_wr    = s_wr    | h_wr[m];
                s_tag   = s_tag   | TW'(m);
                s_rinst = s_rinst | h_rinst[m];
                s_winst = s_winst | h_winst[m];
                s_rrow  = s_rrow  | h_rrow[m];
                s_wrow  = s_wrow  | h_wrow[m];
                s_wdata = s_wdata | h_wdata[m];
                s_wmask = s_wmask | h_wmask[m];
            end
        end
    end
    wire go = room_ok & ~c_reset;
    assign c_rd    = s_rd & go & ~drop_rd;
    assign c_wr    = s_wr & go;
    // {tag: member, instance; the controller's one instance, 0}
    assign c_rinst = {s_tag, s_rinst, 1'b0};
    assign c_winst = {s_tag, s_winst, 1'b0};
    assign c_rrow  = s_rrow;
    assign c_wrow  = s_wrow;
    assign c_wdata = s_wdata;
    assign c_wmask = s_wmask;

    // ---- Reset: drain the FIFOs' writes, then reset the controller ----
    wire drained_next = (left == '0);
    always @(posedge clk) begin
        c_reset  <= hard | ((reset | rst_pend) & drained_next);
        rst_pend <= ~hard & (reset | (rst_pend & ~c_reset));
        if (c_reset)
            c_drain <= 1'b1;
        else if (c_free == FW'(QUEUE))
            c_drain <= 1'b0;
    end

    // ---- Moves: drain the FIFOs, then move the controller ----
    wire empty  = (nonempty == '0);
    wire mv_go  = mv_pend & empty & (mv_cnt == 4'(QUIET)) & ~c_moving;
    always @(posedge clk) begin
        if (reset | rst_pend | c_reset)
            mv_pend <= 1'b0;
        else if (mv_go)
            mv_pend <= 1'b0;
        else if (move & ~c_drain)
            mv_pend <= 1'b1;
        if (move | (|push))
            mv_cnt <= '0;
        else if (mv_cnt != 4'(QUIET))
            mv_cnt <= mv_cnt + 1'b1;
    end
    assign c_move = mv_go | (move & c_drain);
    always @(posedge clk)
        mv_tail <= c_moving;
    assign moving = mv_pend | c_move | c_moving | mv_tail;

    wire hold = reset | rst_pend | move | mv_pend;
    always @(posedge clk)
        if (~hold)
            base_q <= base;
    assign c_base = hold ? base_q : base;

    // ---- Responses: to the member of the tag, with its instance ----
    wire [TW-1:0] rsp_tag = c_rsp_inst[CT -: TW];
    for (genvar m = 0; m < N; ++m) begin : g_rsp
        assign rsp_valid[m] = c_rsp_valid & (rsp_tag == TW'(m)) & ~(reset | rst_pend);
    end
    assign rsp_inst = c_rsp_inst[PIW:1];
    /* verilator lint_off UNUSEDSIGNAL */
    wire unused_rsp = c_rsp_inst[0];
    /* verilator lint_on UNUSEDSIGNAL */

    if (VPORT != 0) begin : g_vport
    foldsim_vport_ctl #(
        .IW             (1),
        .AW             (AW),
        .DW             (DW),
        .MW             (MW),
        .RDW_READ_FIRST (RDW_READ_FIRST),
        .QUEUE          (QUEUE),
        .AXI_ID_W       (AXI_ID_W),
        .OUTSTANDING    (OUTSTANDING),
        .INSTANCES      (1),
        .KNOWN_ZERO     (KNOWN_ZERO),
        .KZ_SHIFT       (KZ_SHIFT),
        .ROW_BYTES      (ROW_BYTES),
        .TAGW           (CT),
        .WRITES_OUT     (WRITES_OUT),
        .TELEMETRY      (TELEMETRY),
        .BYTES          (BYTES),
        .VAR_LEN        (1),
        .LANES          (LANES),
        .LANE_ASYNC     (LANE_ASYNC),
        .LANE_SAME_CLOCK (LANE_SAME_CLOCK),
        .LANE_FIXED     (LANE_FIXED),
        .LANE_BASE      (LANE_BASE),
        .RCAP           (RCAP)
    ) vport (
        .clk       (clk),
        .reset     (c_reset),
        .rd_valid  (c_rd),
        .rd_inst   (c_rinst),
        .rd_row    (c_rrow),
        .rd_len    (s_len),
        .wr_valid  (c_wr),
        .wr_inst   (c_winst),
        .wr_row    (c_wrow),
        .wr_data   (c_wdata),
        .wr_mask   (c_wmask),
        .wr_len    (s_len),
        .rsp_valid (c_rsp_valid),
        .rsp_inst  (c_rsp_inst),
        .rsp_data  (rsp_data),
        .free      (c_free),
        .base      (c_base),
        .zero      (zero),
        .move      (c_move),
        .moving    (c_moving),
        .m_awvalid (m_awvalid),
        .m_awready (m_awready),
        .m_awaddr  (m_awaddr),
        .m_awid    (m_awid),
        .m_awlen   (m_awlen),
        .m_wvalid  (m_wvalid),
        .m_wready  (m_wready),
        .m_wdata   (m_wdata),
        .m_wstrb   (m_wstrb),
        .m_wlast   (m_wlast),
        .m_bvalid  (m_bvalid),
        .m_bready  (m_bready),
        .m_bid     (m_bid),
        .m_arvalid (m_arvalid),
        .m_arready (m_arready),
        .m_araddr  (m_araddr),
        .m_arid    (m_arid),
        .m_arlen   (m_arlen),
        .m_rvalid  (m_rvalid),
        .m_rready  (m_rready),
        .m_rdata   (m_rdata),
        .m_rid     (m_rid),
        .m_rlast   (m_rlast),
        .m_clk     (m_clk),
        .l_awvalid (l_awvalid), .l_awready (l_awready), .l_awaddr (l_awaddr), .l_awlen (l_awlen),
        .l_wvalid  (l_wvalid),  .l_wready  (l_wready),  .l_wdata  (l_wdata),  .l_wstrb (l_wstrb),
        .l_wlast   (l_wlast),   .l_bvalid  (l_bvalid),  .l_bready (l_bready),
        .l_arvalid (l_arvalid), .l_arready (l_arready), .l_araddr (l_araddr), .l_arlen (l_arlen),
        .l_rvalid  (l_rvalid),  .l_rready  (l_rready),  .l_rdata  (l_rdata),  .l_rlast (l_rlast),
        .tel       (tel)
    );

    end else begin : g_vmem
    if (LANES != 0) begin : g_no_lanes
        $error("foldsim_vmem_pool: lanes need the static-port controller (VPORT)");
    end
    assign l_awvalid = '0; assign l_awaddr = '0; assign l_awlen = '0; assign l_wvalid = '0;
    assign l_wdata = '0; assign l_wstrb = '0; assign l_wlast = '0; assign l_bready = '0;
    assign l_arvalid = '0; assign l_araddr = '0; assign l_arlen = '0; assign l_rready = '0;
    /* verilator lint_off UNUSEDSIGNAL */
    wire unused_len = |s_len;      // (foldsim_vmem: whole rows)
    /* verilator lint_on UNUSEDSIGNAL */
    foldsim_vmem #(
        .IW             (1),
        .AW             (AW),
        .DW             (DW),
        .MW             (MW),
        .RDW_READ_FIRST (RDW_READ_FIRST),
        .QUEUE          (QUEUE),
        .AXI_ID_W       (AXI_ID_W),
        .OUTSTANDING    (OUTSTANDING),
        .READ_IDS       (READ_IDS),
        .INSTANCES      (1),
        .CACHE_ROWS     (CACHE_ROWS),
        .KNOWN_ZERO     (KNOWN_ZERO),
        .KZ_SHIFT       (KZ_SHIFT),
        .ROW_BYTES      (ROW_BYTES),
        .TAGW           (CT),
        .WRITES_OUT     (WRITES_OUT),
        .HAZARD_BITS    (HAZARD_BITS),
        .SEQ_W          (SEQ_W),
        .FORWARD        (FORWARD),
        .TELEMETRY      (TELEMETRY)
    ) vmem (
        .clk       (clk),
        .reset     (c_reset),
        .rd_valid  (c_rd),
        .rd_inst   (c_rinst),
        .rd_row    (c_rrow),
        .wr_valid  (c_wr),
        .wr_inst   (c_winst),
        .wr_row    (c_wrow),
        .wr_data   (c_wdata),
        .wr_mask   (c_wmask),
        .rsp_valid (c_rsp_valid),
        .rsp_inst  (c_rsp_inst),
        .rsp_data  (rsp_data),
        .free      (c_free),
        .base      (c_base),
        .zero      (zero),
        .move      (c_move),
        .moving    (c_moving),
        .m_awvalid (m_awvalid),
        .m_awready (m_awready),
        .m_awaddr  (m_awaddr),
        .m_awid    (m_awid),
        .m_awlen   (m_awlen),
        .m_wvalid  (m_wvalid),
        .m_wready  (m_wready),
        .m_wdata   (m_wdata),
        .m_wstrb   (m_wstrb),
        .m_wlast   (m_wlast),
        .m_bvalid  (m_bvalid),
        .m_bready  (m_bready),
        .m_bid     (m_bid),
        .m_arvalid (m_arvalid),
        .m_arready (m_arready),
        .m_araddr  (m_araddr),
        .m_arid    (m_arid),
        .m_arlen   (m_arlen),
        .m_rvalid  (m_rvalid),
        .m_rready  (m_rready),
        .m_rdata   (m_rdata),
        .m_rid     (m_rid),
        .m_rlast   (m_rlast),
        .tel       (tel)
    );

    end

endmodule
