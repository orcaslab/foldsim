// tb_vmem_reset: the drain-then-reset (shell/rtl/foldsim_afu_reset.sv) of a pooled
// virtual-memory controller as the 16-SM kernel binds it: foldsim_vmem_pool with
// a static port in the controller's place (foldsim_vport_ctl over foldsim_vport),
// its master behind a foldsim_axi_drain gate, on a stressed AXI4 memory
// (axi_stress_mem.sv). One member, driven as a folded simulator drives it (an
// instance issues nothing while its read is pending, every request within the
// room `free` showed; a second member writing rows nobody reads), every answer
// checked against a reference RAM.
//
// +alias=G: first tb_vmem_ctl.sv's directed sequence: instance 0's row 1 written
// once, instance 1's rows 2.. written G times (default 65535; +alias_hot=R rows,
// +alias_wf=1 a read of each), then instance 0 reads row 1 with a write of it in
// the same host cycle. On a static port whose 16-bit write numbers wrap (before
// foldsim 7d74337f) that read never answers and the port takes nothing more:
// the 11-29 card's controller 1. The pool's own reset waits for its FIFOs to
// drain into the controller, which takes nothing: a kernel reset (ap_rst_n)
// leaves it stuck. The test then starts a drain-then-reset: the gate finds
// nothing in flight (the stuck read never reached AR), isolates, and the pool
// resets its controller at once (`hard`); DONE. After it the kernel's region is
// placed again (`zero` low, as foldsim_ctrl's reset leaves it) and random
// traffic must be answered right: the controller works. +nohard: the pool not
// told (hard tied low, the reset an ap_rst_n gives): the controller stays
// stuck and the traffic after it is never answered (FAIL expected).
// Without +alias: random traffic, a sequence in the middle of it, then more.
// Prints "stuck: yes/no", then PASS or the failures.
`timescale 1ns/1ps
module tb;
    parameter DW = 1040, MW = 1, RDW_READ_FIRST = 1, QUEUE = 16, OUTSTANDING = 16, WRITES_OUT = 8, KNOWN_ZERO = 0;
    // Two members (a pool takes two or more); the second only writes, rows
    // nobody reads (another class's state), whenever its room allows.
    localparam N = 2, PIW = 3, IW = 3, MAW_ = 4, AW = IW + MAW_ + 1;
    localparam int MIW [N] = '{IW, IW};
    localparam int MTW [N] = '{0, 0};
    localparam int MAW [N] = '{MAW_, MAW_};
    localparam int MDW [N] = '{DW, DW};
    localparam int MMW [N] = '{MW, MW};
    localparam longint MBASE [N] = '{0, 1 << (IW + MAW_)};
    localparam DB = (DW + 7) / 8 * 8, BYTES = DB / 8;
    localparam RB = (BYTES > 64) ? (1 << $clog2(BYTES)) : 64;
    localparam GF = $clog2(2 * 8 + 1), INST = 1 << IW, ROWS = 1 << MAW_, GROUP = BYTES / MW;
    reg clk = 0;
    always #1 clk = ~clk;
    longint now = 0;
    always @(posedge clk) now <= now + 1;

    // ---- The kernel's reset tree: ap_rst_n, or the sequence (hard) ----
    wire core_reset;
    reg  shell_rst = 1, root = 1, k_reset = 1, hroot = 0, k_hard = 0, nohard = 0;
    always @(posedge clk) begin
        root    <= shell_rst | core_reset;
        k_reset <= root;
        hroot   <= core_reset & ~nohard;
        k_hard  <= hroot;
    end

    reg rd_valid [N], wr_valid [N];
    reg [PIW-1:0] rd_inst [N], wr_inst [N];
    reg [AW-1:0] rd_row [N], wr_row [N];
    reg [DW-1:0] wr_data [N];
    reg [MW-1:0] wr_mask [N];
    wire rsp_valid [N];
    wire [PIW-1:0] rsp_inst;
    wire [DW-1:0] rsp_data;
    wire [GF-1:0] free [N];
    wire moving;
    wire [7*48-1:0] tel;
    reg  zero = 1;
    // The pool's master (s_*), the gate's interconnect side (m_*).
    wire s_awvalid, s_awready, s_wvalid, s_wready, s_wlast, s_bvalid, s_bready, s_arvalid, s_arready, s_rvalid, s_rready;
    wire s_rlast;
    wire [63:0] s_awaddr, s_araddr;
    wire [0:0] s_awid, s_arid, s_bid, s_rid;
    wire [7:0] s_awlen, s_arlen;
    wire [511:0] s_wdata, s_rdata;
    wire [63:0] s_wstrb;
    wire m_awvalid, m_awready, m_wvalid, m_wready, m_wlast, m_bvalid, m_bready, m_arvalid, m_arready, m_rvalid, m_rready;
    wire m_rlast;
    wire [63:0] m_awaddr, m_araddr;
    wire [0:0] m_awid, m_arid, m_bid, m_rid;
    wire [7:0] m_awlen, m_arlen;
    wire [511:0] m_wdata, m_rdata;
    wire [63:0] m_wstrb;

    foldsim_vmem_pool #(.N(N), .PIW(PIW), .AW(AW), .DW(DW), .MW(MW), .MIW(MIW), .MTW(MTW), .MAW(MAW), .MDW(MDW),
        .MMW(MMW), .MBASE(MBASE), .RDW_READ_FIRST(RDW_READ_FIRST), .QUEUE(QUEUE), .AXI_ID_W(1),
        .OUTSTANDING(OUTSTANDING), .KNOWN_ZERO(KNOWN_ZERO), .ROW_BYTES(RB), .WRITES_OUT(WRITES_OUT), .FORWARD(0),
        .VPORT(1), .BYTES(longint'(RB) << AW)
    ) pool (
        .clk(clk), .reset(k_reset), .hard(k_hard), .rd_valid(rd_valid), .rd_inst(rd_inst), .rd_row(rd_row),
        .wr_valid(wr_valid), .wr_inst(wr_inst), .wr_row(wr_row), .wr_data(wr_data), .wr_mask(wr_mask),
        .rsp_valid(rsp_valid), .rsp_inst(rsp_inst), .rsp_data(rsp_data), .free(free), .base(64'h1000_0000),
        .zero(zero), .move(1'b0), .moving(moving),
        .m_awvalid(s_awvalid), .m_awready(s_awready), .m_awaddr(s_awaddr), .m_awid(s_awid), .m_awlen(s_awlen),
        .m_wvalid(s_wvalid), .m_wready(s_wready), .m_wdata(s_wdata), .m_wstrb(s_wstrb), .m_wlast(s_wlast),
        .m_bvalid(s_bvalid), .m_bready(s_bready), .m_bid(s_bid), .m_arvalid(s_arvalid), .m_arready(s_arready),
        .m_araddr(s_araddr), .m_arid(s_arid), .m_arlen(s_arlen), .m_rvalid(s_rvalid), .m_rready(s_rready),
        .m_rdata(s_rdata), .m_rid(s_rid), .m_rlast(s_rlast), .tel(tel));

    wire [1:0] cmd;
    wire g_at, g_ack, g_busy, g_sunk, g_fill;
    // The gate's status through its receiver (foldsim_drain_rx), as the kernel's AFU wires it.
    wire [1:0] r_seen;
    wire       r_at, r_ack, r_busy, r_sunk, r_fill;
    foldsim_drain_rx rx (
        .clk(clk), .cmd(cmd), .g_seen(r_seen), .g_at(r_at), .g_ack(r_ack), .g_busy(r_busy), .g_sunk(r_sunk),
        .g_filled(r_fill), .at(g_at), .ack(g_ack), .busy(g_busy), .sunk(g_sunk), .filled(g_fill));
    foldsim_axi_drain #(.ID_W(1), .DATA_W(512), .QUIET(256)) gate (
        .clk(clk), .ctl_clk(clk), .cmd(cmd), .seen(r_seen), .at(r_at), .ack(r_ack), .busy(r_busy), .sunk(r_sunk),
        .filled(r_fill),
        .s_awvalid(s_awvalid), .s_awready(s_awready), .s_awaddr(s_awaddr), .s_awid(s_awid), .s_awlen(s_awlen),
        .s_wvalid(s_wvalid), .s_wready(s_wready), .s_wdata(s_wdata), .s_wstrb(s_wstrb), .s_wlast(s_wlast),
        .s_bvalid(s_bvalid), .s_bready(s_bready), .s_bid(s_bid),
        .s_arvalid(s_arvalid), .s_arready(s_arready), .s_araddr(s_araddr), .s_arid(s_arid), .s_arlen(s_arlen),
        .s_rvalid(s_rvalid), .s_rready(s_rready), .s_rdata(s_rdata), .s_rlast(s_rlast), .s_rid(s_rid),
        .m_awvalid(m_awvalid), .m_awready(m_awready), .m_awaddr(m_awaddr), .m_awid(m_awid), .m_awlen(m_awlen),
        .m_wvalid(m_wvalid), .m_wready(m_wready), .m_wdata(m_wdata), .m_wstrb(m_wstrb), .m_wlast(m_wlast),
        .m_bvalid(m_bvalid), .m_bready(m_bready), .m_bid(m_bid),
        .m_arvalid(m_arvalid), .m_arready(m_arready), .m_araddr(m_araddr), .m_arid(m_arid), .m_arlen(m_arlen),
        .m_rvalid(m_rvalid), .m_rready(m_rready), .m_rdata(m_rdata), .m_rlast(m_rlast), .m_rid(m_rid));
    int s_pend, s_err;
    axi_stress_mem #(.ID_W(1), .DW(512)) mem (
        .clk(clk), .dead(1'b0),
        .awvalid(m_awvalid), .awready(m_awready), .awaddr(m_awaddr), .awid(m_awid), .awlen(m_awlen),
        .wvalid(m_wvalid), .wready(m_wready), .wdata(m_wdata), .wstrb(m_wstrb), .wlast(m_wlast),
        .bvalid(m_bvalid), .bready(m_bready), .bid(m_bid),
        .arvalid(m_arvalid), .arready(m_arready), .araddr(m_araddr), .arid(m_arid), .arlen(m_arlen),
        .rvalid(m_rvalid), .rready(m_rready), .rdata(m_rdata), .rlast(m_rlast), .rid(m_rid),
        .pending(s_pend), .errors(s_err));

    // ---- The sequencer, its host port; an endpoint that always answers ----
    reg         h_awvalid = 0, h_wvalid = 0, h_bready = 0, h_arvalid = 0, h_rready = 0;
    reg  [15:0] h_awaddr, h_araddr;
    reg  [31:0] h_wdata;
    wire        h_awready, h_wready, h_bvalid, h_arready, h_rvalid;
    wire [31:0] h_rdata;
    wire        c_awvalid, c_wvalid, c_bready, c_arvalid, c_rready;
    wire [11:0] c_awaddr, c_araddr;
    wire [31:0] c_wdata;
    reg         c_bv = 0, c_rv = 0;
    always @(posedge clk) begin
        c_bv <= c_awvalid & c_wvalid & ~c_bv;
        c_rv <= c_arvalid & ~c_rv;
    end
    wire drain_on;
    foldsim_afu_reset #(.GATES(1), .TIMEOUT(100000), .SETTLE_CYCLES(400000), .RESET_CYCLES(16)) seq (
        .clk(clk),
        .s_awvalid(h_awvalid), .s_awready(h_awready), .s_awaddr(h_awaddr), .s_wvalid(h_wvalid), .s_wready(h_wready),
        .s_wdata(h_wdata), .s_bvalid(h_bvalid), .s_bready(h_bready), .s_arvalid(h_arvalid), .s_arready(h_arready),
        .s_araddr(h_araddr), .s_rvalid(h_rvalid), .s_rready(h_rready), .s_rdata(h_rdata),
        .c_awvalid(c_awvalid), .c_awready(c_awvalid & c_wvalid & ~c_bv), .c_awaddr(c_awaddr), .c_wvalid(c_wvalid),
        .c_wready(c_awvalid & c_wvalid & ~c_bv), .c_wdata(c_wdata), .c_bvalid(c_bv), .c_bready(c_bready),
        .c_arvalid(c_arvalid), .c_arready(c_arvalid & ~c_rv), .c_araddr(c_araddr), .c_rvalid(c_rv), .c_rready(c_rready),
        .c_rdata(32'd0), .gate_cmd(cmd), .drain_on(drain_on), .gate_at(g_at), .gate_ack(g_ack), .gate_busy(32'(g_busy)),
        .gate_dirty(g_sunk | g_fill), .core_reset(core_reset), .core_in_reset(k_reset), .progress(1'b1));
    task automatic host_write(input [15:0] a, input [31:0] d);
        @(negedge clk);
        h_awvalid = 1; h_awaddr = a; h_wvalid = 1; h_wdata = d; h_bready = 1;
        while (h_awvalid || h_wvalid) begin
            automatic bit aw = h_awvalid && h_awready, w = h_wvalid && h_wready;
            @(negedge clk);
            if (aw) h_awvalid = 0;
            if (w) h_wvalid = 0;
        end
        while (!h_bvalid) @(negedge clk);
        @(negedge clk); h_bready = 0;
    endtask
    task automatic host_read(input [15:0] a, output [31:0] d);
        @(negedge clk);
        h_arvalid = 1; h_araddr = a; h_rready = 1;
        while (h_arvalid) begin
            automatic bit ar = h_arready;
            @(negedge clk);
            if (ar) h_arvalid = 0;
        end
        while (!h_rvalid) @(negedge clk);
        d = h_rdata;
        @(negedge clk); h_rready = 0;
    endtask

    // ---- The simulator's side ----
    reg stop = 0;
    integer errors = 0, reads = 0, answered = 0, writes = 0, late_reads = 0;
    integer alias_n = 0, alias_hot = 1, alias_wf = 0, al_state = 0, al_cnt = 0;
    bit     after = 0;
    reg [DB-1:0] ram [INST][ROWS];
    reg          known [INST][ROWS];
    reg [DB-1:0] expect_row [INST];
    reg          expect_known [INST];
    reg          pending [INST];
    longint      issued_at [INST];
    function automatic [DB-1:0] merge(input [DB-1:0] old, input [DB-1:0] d, input [MW-1:0] m);
        merge = old;
        for (int j = 0; j < BYTES; ++j)
            if (m[j / GROUP]) merge[j*8 +: 8] = d[j*8 +: 8];
    endfunction
    always @(posedge clk) begin
        if (rsp_valid[0] && !k_reset) begin
            answered <= answered + 1;
            if (!pending[rsp_inst]) begin
                $display("FAIL: an answer for instance %0d with no read", rsp_inst);
                errors = errors + 1;
            end else if (expect_known[rsp_inst] && rsp_data !== expect_row[rsp_inst][DW-1:0]) begin
                if (errors < 5) $display("FAIL: instance %0d answered %h, expected %h (%0s the reset, host cycle %0d)", rsp_inst, rsp_data[31:0],
                                         expect_row[rsp_inst][31:0], after ? "after" : "before", now);
                errors = errors + 1;
            end
            pending[rsp_inst] = 0;
        end
        rd_valid[0] <= 0; wr_valid[0] <= 0;
        wr_valid[1] <= 0;
        if (!k_reset && !stop && (alias_n == 0 || al_state == 4) && free[1] >= GF'(4) && ($urandom % 100) < 30) begin
            reg [DB-1:0] d;
            for (int k = 0; k < DB; k += 32) d[k +: 32] = $urandom;
            wr_valid[1] <= 1; wr_inst[1] <= IW'($urandom); wr_row[1] <= AW'(MAW_'($urandom)); wr_data[1] <= d[DW-1:0];
            wr_mask[1] <= '1;
        end
        if (alias_n > 0 && !k_reset && !stop && free[0] >= GF'(4) && al_state < 3
            && !(al_state == 1 && alias_wf != 0 && pending[1])) begin
            reg [DB-1:0] d;
            reg [IW-1:0] i;
            reg [MAW_-1:0] r;
            for (int k = 0; k < DB; k += 32) d[k +: 32] = $urandom;
            d = DB'(d[DW-1:0]);
            i = (al_state == 1) ? IW'(1) : IW'(0);
            r = (al_state == 1) ? MAW_'(2 + al_cnt % alias_hot) : MAW_'(1);
            if (al_state == 2 || (al_state == 1 && alias_wf != 0)) begin
                rd_valid[0] <= 1; rd_inst[0] <= i; rd_row[0] <= AW'(r);
                pending[i] = 1; reads <= reads + 1; issued_at[i] = now;
                expect_row[i] = ram[i][r]; expect_known[i] = known[i][r];
            end
            wr_valid[0] <= 1; wr_inst[0] <= i; wr_row[0] <= AW'(r); wr_data[0] <= d[DW-1:0]; wr_mask[0] <= '1;
            ram[i][r] = d; known[i][r] = 1;
            writes <= writes + 1;
            if (al_state == 0) al_state = 1;
            else if (al_state == 1) begin
                al_cnt = al_cnt + 1;
                if (al_cnt == alias_n) al_state = 2;
            end else al_state = 3;
        end
        if ((alias_n == 0 || al_state == 4) && !k_reset && !stop && free[0] >= GF'(4) && ($urandom % 100) < 60) begin
            reg [IW-1:0] i;
            reg [MAW_-1:0] r, w;
            reg dr, dw;
            i = IW'($urandom);
            r = MAW_'($urandom); w = MAW_'($urandom);
            if ($urandom % 3 == 0) w = r;
            dr = 1'($urandom % 2); dw = 1'($urandom % 2);
            if (!pending[i] && (dr || dw)) begin
                reg [DB-1:0] d;
                for (int k = 0; k < DB; k += 32) d[k +: 32] = $urandom;
                d = DB'(d[DW-1:0]);
                if (dr) begin
                    rd_valid[0] <= 1; rd_inst[0] <= i; rd_row[0] <= AW'(r);
                    pending[i] = 1; reads <= reads + 1; issued_at[i] = now;
                    expect_row[i] = (dw && w == r && !RDW_READ_FIRST) ? d : ram[i][r];
                    expect_known[i] = (dw && w == r && !RDW_READ_FIRST) ? 1'b1 : known[i][r];
                    if (after) late_reads <= late_reads + 1;
                end
                if (dw) begin
                    wr_valid[0] <= 1; wr_inst[0] <= i; wr_row[0] <= AW'(w); wr_data[0] <= d[DW-1:0]; wr_mask[0] <= '1;
                    ram[i][w] = d; known[i][w] = 1;
                    writes <= writes + 1;
                end
            end
        end
    end

    // The kernel's reset: the reads in flight are never answered; the rows
    // are not known after it (a write absorbed by the gate never reached
    // memory; the region is placed again).
    task automatic forget();
        for (int i = 0; i < INST; ++i) begin
            pending[i] = 0;
            for (int r = 0; r < ROWS; ++r) known[i][r] = 0;
        end
    endtask

    initial begin
        reg [31:0] st;
        bit stuck;
        int seqs = 0;
        void'($value$plusargs("alias=%d", alias_n));
        if ($test$plusargs("alias") && alias_n == 0) alias_n = 65535;
        void'($value$plusargs("alias_hot=%d", alias_hot));
        void'($value$plusargs("alias_wf=%d", alias_wf));
        nohard = $test$plusargs("nohard");
        rd_valid[0] = 0; wr_valid[0] = 0; rd_valid[1] = 0; wr_valid[1] = 0;
        rd_inst[1] = 0; wr_inst[1] = 0; rd_row[1] = 0; wr_row[1] = 0; wr_data[1] = 0; wr_mask[1] = 0;
        for (int i = 0; i < INST; ++i) begin
            pending[i] = 0;
            for (int r = 0; r < ROWS; ++r) begin ram[i][r] = '0; known[i][r] = 1; end
        end
        repeat (4) @(posedge clk);
        shell_rst <= 0;
        wait (free[0] != '0);
        if (alias_n > 0) begin
            wait (al_state == 3);
            // The simulator issues on (the other instances), as a folded
            // simulator does until its room runs out; then the read is
            // answered, or it is stuck: no answer for 50,000 host cycles.
            // (From 200 host cycles on: the pair in the controller first.)
            repeat (200) @(posedge clk);
            al_state = 4;
            fork
                begin wait (!pending[0]); end
                begin repeat (50000) @(posedge clk); end
            join_any
            stuck = pending[0];
        end else begin
            repeat (20000) @(posedge clk);
            stuck = 0;
        end
        $display("stuck: %0s (tel: reads %0d writes %0d head-read waits %0d head-write waits %0d)", stuck ? "yes" : "no",
                 tel[0 +: 48], tel[48 +: 48], tel[144 +: 48], tel[192 +: 48]);
        // A kernel reset (ap_rst_n) first: the pool waits for its FIFOs, which the stuck controller never takes.
        if (stuck) begin
            shell_rst <= 1; repeat (4) @(posedge clk); shell_rst <= 0;
            repeat (20000) @(posedge clk);
            $display("after an ap_rst_n reset: the pool's controller %0s", pool.rst_pend ? "still not reset (stuck)" : "reset");
        end
        // The drain-then-reset, with the simulator's traffic stopped (its target in reset).
        stop = 1;
        repeat (8) @(posedge clk);
        host_write(16'h1004, 32'h1);
        do begin repeat (16) @(posedge clk); host_read(16'h1008, st); end while (st[0] || (st >> 16) == 0);
        $display("sequence: status %h (%0s)", st, st[1] ? "DONE" : st[2] ? "REFUSED" : st[3] ? "UNSETTLED" : "?");
        if (!st[1] || st[4]) errors = errors + 1;
        forget();
        // The region placed again: zero low (foldsim_ctrl's reset), then the simulator's traffic.
        zero <= 0;
        al_state = 4;
        after = 1;
        stop = 0;
        repeat (30000) @(posedge clk);
        stop = 1;
        repeat (3000) @(posedge clk);
        for (int i = 0; i < INST; ++i)
            if (pending[i]) begin
                $display("FAIL: instance %0d's read never answered (after the reset)", i);
                errors = errors + 1;
            end
        if (late_reads < 100) begin $display("FAIL: only %0d reads after the reset", late_reads); errors = errors + 1; end
        errors = errors + s_err;
        $display("%0d reads (%0d answered, %0d after the reset), %0d writes", reads, answered, late_reads, writes);
        if (errors == 0) $display("PASS");
        else $display("FAILED: %0d", errors);
        $finish;
    end
endmodule
