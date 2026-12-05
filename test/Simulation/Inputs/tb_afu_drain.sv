// tb_afu_drain: the kernel's drain-then-reset (shell/rtl/foldsim_afu_reset.sv) with
// three masters behind foldsim_axi_drain gates (shell/rtl/foldsim_axi_drain.sv),
// each on its own stressed AXI4 memory (axi_stress_mem.sv: ready low at random,
// answers late, in order per id), and the host's control port in front of a
// stand-in control endpoint the kernel's reset clears.
//
// The masters are the kernel's: bursts of 1 to 8 beats on 4 ids, W before its AW
// at random (+wfirst), R and B ready at random. Each reads back what it wrote:
// a read whose AR reached memory is checked against the master's reference
// (a write's lines updated at its B, if it reached memory with no beat filled).
// The kernel's reset clears the masters' requests (they issue nothing during
// it) but not their AXI side: what they offered stays offered.
//
// The host starts +seqs sequences at random times with traffic running, and
// reads and writes the endpoint's registers all along: every access must end,
// with the endpoint's value unless a reset cleared it. +shell=N: N shell resets
// (ap_rst_n) at random, the kernel's reset tree only (the gates and the
// sequencer have none).
//
// +scenario=
//   run      every sequence DONE, not DIRTY; at isolation no master has a
//            transaction in memory; while isolated memory sees no request.
//   refuse   master 1's memory stops answering with reads in flight: REFUSED,
//            the busy mask names it, the kernel not reset, no new request
//            reaches any memory; it answers again: the next sequence is DONE.
//   midburst master 0 stops in the middle of a write burst (and never sends
//            its rest): the gate fills the burst (no byte enabled), DONE and
//            DIRTY; memory got the whole burst, the filled lines unchanged.
//   stuckr   master 2 stops taking R and B with reads in flight: the gate
//            takes and drops them, DONE and DIRTY.
//   wdog     the target stops finishing cycles: the watchdog fires at its limit.
// -DASYNC_GATE: master 2's gate in a clock of its own (ASYNC).
// Prints PASS or the failures.
`timescale 1ns/1ps
module tb_master #(
    parameter ID_W = 2, parameter DW = 512, parameter M = 0, parameter longint BASE = 64'h1000_0000
) (
    input  wire              clk,
    input  wire              reset,       // the kernel's
    input  wire              stop,        // issue nothing new
    input  wire              freeze_w,    // stop sending W beats (mid-burst)
    input  wire              no_ready,    // stop taking R and B
    input  wire              real_ar,     // this cycle's AR handshake reaches memory
    input  wire              real_aw,
    input  wire              unknown,     // forget the reference (a sequence began)
    output reg               awvalid, input wire awready, output reg [63:0] awaddr, output reg [ID_W-1:0] awid,
    output reg [7:0]         awlen,
    output reg               wvalid, input wire wready, output reg [DW-1:0] wdata, output reg [DW/8-1:0] wstrb,
    output reg               wlast,
    input  wire              bvalid, output reg bready, input wire [ID_W-1:0] bid,
    output reg               arvalid, input wire arready, output reg [63:0] araddr, output reg [ID_W-1:0] arid,
    output reg [7:0]         arlen,
    input  wire              rvalid, output reg rready, input wire [DW-1:0] rdata, input wire rlast,
    input  wire [ID_W-1:0]   rid,
    output int               errors,
    output int               checked,
    output int               out_r,
    output int               out_w
);
    localparam LINES = 64, NI = 1 << ID_W, LB = DW / 8;
    int wfirst = 0;
    initial begin
        void'($value$plusargs("wfirst=%d", wfirst));
        awvalid = 0; wvalid = 0; arvalid = 0; bready = 0; rready = 0; errors = 0; checked = 0; out_r = 0; out_w = 0;
    end
    reg [DW-1:0] ref_l [LINES];
    reg          known [LINES];
    int          busy_l [LINES];      // requests in flight on the line
    typedef struct { int line; int beats; bit real_; bit chk; } rd_t;
    typedef struct { int line; int beats; bit real_; } wr_t;
    rd_t rq [NI][$];
    wr_t wq [NI][$];
    int  rbeat [NI];
    // The writes' W bursts queued, and AWs waiting to be offered.
    reg [DW-1:0] wbeats[$];
    reg          wlasts[$];
    typedef struct { int line; int len; int id; } aw_t;
    aw_t awq[$];
    reg [DW-1:0] wdat [NI][$][$];  // a write's data by line, for the reference at its B
    initial begin
        for (int l = 0; l < LINES; ++l) begin known[l] = 1; ref_l[l] = '0; busy_l[l] = 0; end
        for (int i = 0; i < NI; ++i) rbeat[i] = 0;
    end
    function automatic [DW-1:0] rnd();
        for (int k = 0; k < DW; k += 32) rnd[k +: 32] = $urandom;
    endfunction
    always @(posedge clk) begin
        if (unknown)
            for (int l = 0; l < LINES; ++l) known[l] = 0;
        rready <= !no_ready && ($urandom % 100) < 80;
        bready <= !no_ready && ($urandom % 100) < 80;
        // ---- Answers ----
        if (rvalid & rready) begin
            rd_t r;
            if (rq[rid].size() == 0) begin
                $display("FAIL: master %0d: R for id %0d with no read", M, rid); errors = errors + 1;
            end else begin
                r = rq[rid][0];
                if (r.chk && known[r.line + rbeat[rid]] && busy_l[r.line + rbeat[rid]] == 1
                    && rdata !== ref_l[r.line + rbeat[rid]]) begin
                    if (errors < 5) $display("FAIL: master %0d: line %0d read %h, expected %h", M, r.line + rbeat[rid],
                                             rdata[31:0], ref_l[r.line + rbeat[rid]][31:0]);
                    errors = errors + 1;
                end else if (r.chk) checked = checked + 1;
                if (rlast != (rbeat[rid] == r.beats - 1)) begin
                    $display("FAIL: master %0d: RLAST at beat %0d of %0d", M, rbeat[rid], r.beats); errors = errors + 1;
                end
                rbeat[rid] = rbeat[rid] + 1;
                if (rlast) begin
                    for (int k = 0; k < r.beats; ++k) busy_l[r.line + k] = busy_l[r.line + k] - 1;
                    void'(rq[rid].pop_front());
                    rbeat[rid] = 0;
                    out_r = out_r - 1;
                end
            end
        end
        if (bvalid & bready) begin
            wr_t w;
            if (wq[bid].size() == 0) begin
                $display("FAIL: master %0d: B for id %0d with no write", M, bid); errors = errors + 1;
            end else begin
                w = wq[bid].pop_front();
                for (int k = 0; k < w.beats; ++k) begin
                    ref_l[w.line + k] = wdat[bid][0][k];
                    if (!w.real_) known[w.line + k] = 0;
                    busy_l[w.line + k] = busy_l[w.line + k] - 1;
                end
                void'(wdat[bid].pop_front());
                out_w = out_w - 1;
            end
        end
        // ---- Handshakes ----
        if (arvalid & arready) begin
            rq[arid][$].real_ = real_ar;
            rq[arid][$].chk = rq[arid][$].chk & real_ar;
            arvalid <= 0;
        end
        if (awvalid & awready) begin
            wq[awid][$].real_ = real_aw;
            awvalid <= 0;
        end
        if (wvalid & wready) begin
            wvalid <= 0;
        end
        // ---- New requests (none in the kernel's reset, none stopped) ----
        if (!reset && !stop && !(arvalid & ~arready) && !arvalid && ($urandom % 100) < 30) begin
            int l, n, id;
            bit ok;
            n = 1 + int'($urandom % 8);
            l = int'($urandom % (LINES - n + 1));
            id = int'($urandom % NI);
            ok = 1;
            for (int k = 0; k < n; ++k) if (busy_l[l + k] != 0) ok = 0;
            if (ok) begin
                for (int k = 0; k < n; ++k) busy_l[l + k] = busy_l[l + k] + 1;
                rq[id].push_back('{l, n, 0, 1});
                arvalid <= 1; araddr <= BASE + 64'(l * LB); arid <= ID_W'(id); arlen <= 8'(n - 1);
                out_r = out_r + 1;
            end
        end
        if (!reset && !stop && awq.size() == 0 && wbeats.size() == 0 && ($urandom % 100) < 30) begin
            int l, n, id;
            bit ok;
            n = 1 + int'($urandom % 8);
            l = int'($urandom % (LINES - n + 1));
            id = int'($urandom % NI);
            ok = 1;
            for (int k = 0; k < n; ++k) if (busy_l[l + k] != 0) ok = 0;
            if (ok) begin
                automatic reg [DW-1:0] d[$];
                for (int k = 0; k < n; ++k) begin
                    reg [DW-1:0] x;
                    x = rnd();
                    busy_l[l + k] = busy_l[l + k] + 1;
                    d.push_back(x);
                    wbeats.push_back(x);
                    wlasts.push_back(k == n - 1);
                end
                wdat[id].push_back(d);
                wq[id].push_back('{l, n, 1});
                awq.push_back('{l, n - 1, id});
                out_w = out_w + 1;
            end
        end
        // The AW: at once, or after its W burst began (+wfirst).
        if (!awvalid && awq.size() && (wfirst == 0 || ($urandom % 100) < 20)) begin
            aw_t a;
            a = awq.pop_front();
            awvalid <= 1; awaddr <= BASE + 64'(a.line * LB); awid <= ID_W'(a.id); awlen <= 8'(a.len);
        end
        if (!wvalid && wbeats.size() && !freeze_w && ($urandom % 100) < 70) begin
            wvalid <= 1; wdata <= wbeats.pop_front(); wlast <= wlasts.pop_front(); wstrb <= '1;
        end
    end
endmodule

module tb;
    localparam ID_W = 2, DW = 512, G = 3;
    reg clk = 0, clk2 = 0;
    always #1 clk = ~clk;
    always #1.7 clk2 = ~clk2;
    longint now = 0;
    always @(posedge clk) now <= now + 1;

    string scenario = "run";
    int seqs = 6, shells = 0, errors = 0, host_ops = 0, host_resets = 0;

    // ---- The kernel's reset tree (the AFU's): ap_rst_n or the sequence ----
    wire core_reset;
    reg  shell_rst = 0, root = 1, k_reset = 1;
    always @(posedge clk) begin
        root    <= shell_rst | core_reset;
        k_reset <= root;
    end

    // ---- Masters, gates, memories ----
    wire [1:0] cmd;
    wire [G-1:0] g_at, g_ack, g_busy, g_sunk, g_fill;
    reg  [G-1:0] stop_m = 0, freeze_w = 0, no_ready = 0, dead = 0;
    reg          unknown = 0;
    // A stray answer on a gate's interconnect side (an R beat with RLAST, a B)
    // that no request of its asked for: what an XRT card's platform hands a
    // parked kernel while it loads a design over it.
    reg  [G-1:0] stray = 0;
    int          m_err [G], m_chk [G], m_out_r [G], m_out_w [G], s_err [G], s_pend [G];
`define AXI_WIRES(p) \
    wire p``awvalid, p``awready, p``wvalid, p``wready, p``wlast, p``bvalid, p``bready, p``arvalid, p``arready; \
    wire p``rvalid, p``rready, p``rlast; \
    wire [63:0] p``awaddr, p``araddr; wire [ID_W-1:0] p``awid, p``arid, p``bid, p``rid; \
    wire [7:0] p``awlen, p``arlen; wire [DW-1:0] p``wdata, p``rdata; wire [DW/8-1:0] p``wstrb;
    for (genvar g = 0; g < G; ++g) begin : m
        `AXI_WIRES(s_)
        `AXI_WIRES(m_)
`ifdef ASYNC_GATE
        localparam ASYNC = (g == 2);
`else
        localparam ASYNC = 0;
`endif
        wire gclk = ASYNC ? clk2 : clk;
        tb_master #(.ID_W(ID_W), .DW(DW), .M(g)) mst (
            .clk(gclk), .reset(k_reset), .stop(stop_m[g]), .freeze_w(freeze_w[g]), .no_ready(no_ready[g]),
            .real_ar(m_arvalid & m_arready), .real_aw(m_awvalid & m_awready), .unknown(unknown),
            .awvalid(s_awvalid), .awready(s_awready), .awaddr(s_awaddr), .awid(s_awid), .awlen(s_awlen),
            .wvalid(s_wvalid), .wready(s_wready), .wdata(s_wdata), .wstrb(s_wstrb), .wlast(s_wlast),
            .bvalid(s_bvalid), .bready(s_bready), .bid(s_bid),
            .arvalid(s_arvalid), .arready(s_arready), .araddr(s_araddr), .arid(s_arid), .arlen(s_arlen),
            .rvalid(s_rvalid), .rready(s_rready), .rdata(s_rdata), .rlast(s_rlast), .rid(s_rid),
            .errors(m_err[g]), .checked(m_chk[g]), .out_r(m_out_r[g]), .out_w(m_out_w[g]));
        // The gate's status through its receiver (foldsim_drain_rx), as the kernel's AFU wires it.
        wire [1:0] r_seen;
        wire       r_at, r_ack, r_busy, r_sunk, r_fill;
        foldsim_drain_rx rx (
            .clk(clk), .cmd(cmd), .g_seen(r_seen), .g_at(r_at), .g_ack(r_ack), .g_busy(r_busy), .g_sunk(r_sunk),
            .g_filled(r_fill), .at(g_at[g]), .ack(g_ack[g]), .busy(g_busy[g]), .sunk(g_sunk[g]), .filled(g_fill[g]));
        // The sequencer takes a gate's answer only for the command it drives: whenever it sees `at` or `ack`, a
        // gate in its clock is at that command (an old command's answer taken for a new one would let it reset the
        // kernel behind a gate still draining).
        if (!ASYNC) begin : g_chk
            always @(posedge clk)
                if (!k_reset && (g_at[g] || g_ack[g]) && gate.mode != cmd) begin
                    if (errors < 5) $display("FAIL: master %0d's gate answers command %0d at mode %0d", g, cmd, gate.mode);
                    errors = errors + 1;
                end
        end
        foldsim_axi_drain #(.ID_W(ID_W), .DATA_W(DW), .ASYNC(ASYNC), .FILL_AFTER(256), .SINK_AFTER(256), .QUIET(64)) gate (
            .clk(gclk), .ctl_clk(clk), .cmd(cmd), .seen(r_seen), .at(r_at), .ack(r_ack), .busy(r_busy), .sunk(r_sunk),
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
        wire mm_rvalid, mm_rlast, mm_bvalid;
        assign m_rvalid = mm_rvalid | stray[g];
        assign m_rlast  = mm_rlast | stray[g];
        assign m_bvalid = mm_bvalid | stray[g];
        axi_stress_mem #(.ID_W(ID_W), .DW(DW), .NAME($sformatf("mem%0d", g))) mem (
            .clk(gclk), .dead(dead[g]),
            .awvalid(m_awvalid), .awready(m_awready), .awaddr(m_awaddr), .awid(m_awid), .awlen(m_awlen),
            .wvalid(m_wvalid), .wready(m_wready), .wdata(m_wdata), .wstrb(m_wstrb), .wlast(m_wlast),
            .bvalid(mm_bvalid), .bready(m_bready), .bid(m_bid),
            .arvalid(m_arvalid), .arready(m_arready), .araddr(m_araddr), .arid(m_arid), .arlen(m_arlen),
            .rvalid(mm_rvalid), .rready(m_rready), .rdata(m_rdata), .rlast(mm_rlast), .rid(m_rid),
            .pending(s_pend[g]), .errors(s_err[g]));
        // While isolated, memory sees no request.
        always @(posedge gclk)
            if (gate.mode[1] && (m_arvalid || m_awvalid || m_wvalid)) begin
                $display("FAIL: master %0d offers memory a request while isolated", g); errors = errors + 1;
            end
        // No new read is offered to memory while the gate blocks.
        always @(posedge gclk)
            if (gate.blocked && m_arvalid && !gate.ar_off) begin
                $display("FAIL: master %0d: a new read offered while blocked", g); errors = errors + 1;
            end
        // Entering isolation: memory owes the master nothing.
        always @(posedge gclk)
            if (gate.mode == 2'b11 && gate.mode_q == 2'b01 && s_pend[g] != 0) begin
                $display("FAIL: master %0d isolated with %0d transactions in memory", g, s_pend[g]); errors = errors + 1;
            end
    end

    // ---- The host's control port, and the stand-in endpoint ----
    reg         s_awvalid = 0, s_wvalid = 0, s_bready = 0, s_arvalid = 0, s_rready = 0;
    reg  [15:0] s_awaddr, s_araddr;
    reg  [31:0] s_wdata;
    wire        s_awready, s_wready, s_bvalid, s_arready, s_rvalid;
    wire [31:0] s_rdata;
    wire        c_awvalid, c_wvalid, c_bready, c_arvalid, c_rready;
    reg         c_awready = 0, c_wready = 0, c_bvalid = 0, c_arready = 0, c_rvalid = 0;
    wire [11:0] c_awaddr, c_araddr;
    wire [31:0] c_wdata;
    reg  [31:0] c_rdata;
    reg         progress = 0;
    foldsim_afu_reset #(.GATES(G), .TIMEOUT(20000), .SETTLE_CYCLES(40000), .RESET_CYCLES(16), .CTL_TIMEOUT(200)) dut (
        .clk(clk),
        .s_awvalid(s_awvalid), .s_awready(s_awready), .s_awaddr(s_awaddr), .s_wvalid(s_wvalid), .s_wready(s_wready),
        .s_wdata(s_wdata), .s_bvalid(s_bvalid), .s_bready(s_bready), .s_arvalid(s_arvalid), .s_arready(s_arready),
        .s_araddr(s_araddr), .s_rvalid(s_rvalid), .s_rready(s_rready), .s_rdata(s_rdata),
        .c_awvalid(c_awvalid), .c_awready(c_awready), .c_awaddr(c_awaddr), .c_wvalid(c_wvalid), .c_wready(c_wready),
        .c_wdata(c_wdata), .c_bvalid(c_bvalid), .c_bready(c_bready), .c_arvalid(c_arvalid), .c_arready(c_arready),
        .c_araddr(c_araddr), .c_rvalid(c_rvalid), .c_rready(c_rready), .c_rdata(c_rdata),
        .gate_cmd(cmd), .gate_at(&g_at), .gate_ack(&g_ack), .gate_busy(32'(g_busy)), .gate_dirty(|{g_sunk, g_fill}),
        .core_reset(core_reset), .core_in_reset(k_reset), .progress(progress));

    // The endpoint: 16 registers, cleared by the kernel's reset; it answers 1
    // to 6 cycles late, and loses an access in flight when reset (as
    // foldsim_ctrl does).
    reg [31:0] creg [16];
    reg        c_dead = 0;   // the endpoint stops answering (+scenario=ctldead)
    bit        poke_off = 0; // no background endpoint traffic (around the dead window)
    reg        c_aw = 0, c_w = 0, c_ar = 0;
    reg [11:0] c_awa, c_ara;
    reg [31:0] c_wd;
    int        c_wait = 0;
    always @(posedge clk) begin
        if (k_reset) begin
            for (int i = 0; i < 16; ++i) creg[i] <= 0;
            c_aw <= 0; c_w <= 0; c_ar <= 0; c_bvalid <= 0; c_rvalid <= 0; c_awready <= 0; c_wready <= 0;
            c_arready <= 0;
        end else begin
            c_awready <= ~c_aw; c_wready <= ~c_w; c_arready <= ~c_ar & ~c_rvalid;
            if (c_awvalid & c_awready) begin c_aw <= 1; c_awa <= c_awaddr; end
            if (c_wvalid & c_wready) begin c_w <= 1; c_wd <= c_wdata; end
            if (c_aw && c_w && !c_bvalid && !c_dead && ($urandom % 4) == 0) begin
                creg[c_awa[5:2]] <= c_wd; c_aw <= 0; c_w <= 0; c_bvalid <= 1;
            end
            if (c_bvalid & c_bready) c_bvalid <= 0;
            if (c_arvalid & c_arready) begin c_ar <= 1; c_ara <= c_araddr; end
            if (c_ar && !c_rvalid && !c_dead && ($urandom % 4) == 0) begin
                c_rvalid <= 1; c_rdata <= creg[c_ara[5:2]]; c_ar <= 0;
            end
            if (c_rvalid & c_rready) c_rvalid <= 0;
        end
    end

    // One host access at a time: the threads take turns.
    bit host_lock = 0;
    task automatic lock();
        while (host_lock) @(posedge clk);
        host_lock = 1;
    endtask
    // (Driven and sampled at the falling edge: a ready seen there is taken at
    // the next rising one.)
    task automatic host_write(input [15:0] a, input [31:0] d);
        longint t0;
        lock();
        t0 = now;
        @(negedge clk);
        s_awvalid = 1; s_awaddr = a; s_wvalid = 1; s_wdata = d; s_bready = 1;
        while (s_awvalid || s_wvalid) begin
            automatic bit aw = s_awvalid && s_awready, w = s_wvalid && s_wready;
            @(negedge clk);
            if (aw) s_awvalid = 0;
            if (w) s_wvalid = 0;
        end
        while (!s_bvalid) begin
            @(negedge clk);
            if (now - t0 > 1000) begin $display("FAIL: a host write to 0x%h never answered", a); errors++; host_lock = 0; return; end
        end
        @(negedge clk); s_bready = 0;
        host_ops++;
        host_lock = 0;
    endtask
    task automatic host_read(input [15:0] a, output [31:0] d);
        longint t0;
        lock();
        t0 = now;
        @(negedge clk);
        s_arvalid = 1; s_araddr = a; s_rready = 1;
        while (s_arvalid) begin
            automatic bit ar = s_arready;
            @(negedge clk);
            if (ar) s_arvalid = 0;
        end
        while (!s_rvalid) begin
            @(negedge clk);
            if (now - t0 > 1000) begin $display("FAIL: a host read of 0x%h never answered", a); errors++; d = 0; host_lock = 0; return; end
        end
        d = s_rdata;
        @(negedge clk); s_rready = 0;
        host_ops++;
        host_lock = 0;
    endtask

    // The host's endpoint traffic: a register written, then read back.
    int k_resets = 0;
    always @(posedge clk) if (root && !k_reset) k_resets <= k_resets + 1;
    reg host_busy = 0;
    task automatic endpoint_poke();
        reg [31:0] v, got;
        int r, kr;
        r = int'($urandom % 16);
        v = $urandom;
        kr = k_resets;
        host_write(16'(r * 4), v);
        host_read(16'(r * 4), got);
        // (A kernel reset between them clears the register, or answers the
        // access in its place: all ones.)
        if (got !== v && kr == k_resets && got !== 32'hFFFF_FFFF && !k_reset && !root) begin
            $display("FAIL: endpoint register %0d read %h after writing %h", r, got, v); errors++;
        end
    endtask

    // A sequence: started, then its STATUS once the count moved.
    task automatic sequence_(output [31:0] st, input [31:0] ctl = 32'h1);
        reg [31:0] s0;
        longint t0;
        host_read(16'h1008, s0);
        host_write(16'h1004, ctl);
        t0 = now;
        do begin
            repeat (8) @(posedge clk);
            host_read(16'h1008, st);
            if (now - t0 > 400000) begin $display("FAIL: a sequence never ended (status %h)", st); errors++; return; end
        end while ((st >> 16) == (s0 >> 16) || st[0]);
    endtask

    task automatic forget();
        unknown <= 1; repeat (6) @(posedge clk); unknown <= 0;
    endtask
    initial begin
        reg [31:0] st, id, busy;
        int n_done = 0;
        void'($value$plusargs("scenario=%s", scenario));
        void'($value$plusargs("seqs=%d", seqs));
        void'($value$plusargs("shell=%d", shells));
        repeat (4) @(posedge clk);
        shell_rst <= 0;
        repeat (4) @(posedge clk);
        host_read(16'h1000, id);
        if (id != 32'h46525354) begin $display("FAIL: RST_ID reads %h", id); errors++; end
        host_read(16'h1010, id);
        if (id != G) begin $display("FAIL: RST_GATES reads %0d", id); errors++; end
        // Progress: a target cycle every few host cycles, until wdog stops it.
        fork forever begin @(posedge clk); progress <= (now % 3 == 0) && scenario != "wdog"; end join_none
        // Endpoint traffic all along, and shell resets at random.
        fork forever begin repeat ($urandom % 50) @(posedge clk); if (!poke_off) endpoint_poke(); end join_none
        fork begin
            for (int i = 0; i < shells; ++i) begin
                repeat (3000 + $urandom % 20000) @(posedge clk);
                shell_rst <= 1; repeat (4) @(posedge clk); shell_rst <= 0;
            end
        end join_none
        repeat (3000) @(posedge clk);
        if (scenario == "run") begin
            // Odd sequences: the kernel goes quiet after its reset (the
            // masters stop until the sequence ends): DONE, not ACTIVE. Even
            // ones: it runs on: DONE and ACTIVE, the masters' requests answered
            // by the gates, then by memory again after the gates reopen.
            for (int i = 0; i < seqs; ++i) begin
                repeat (2000 + $urandom % 6000) @(posedge clk);
                forget();
                if (i % 2) fork begin wait (k_reset); stop_m <= '1; end join_none
                sequence_(st);
                stop_m <= '0;
                if (st[3:1] != 3'b001 || st[4] || st[12] != !(i % 2)) begin
                    $display("FAIL: sequence %0d ended with status %h (want DONE, clean, %0sACTIVE)", i, st,
                             (i % 2) ? "not " : ""); errors++;
                end else n_done++;
                if ((st >> 16) != i + 1) begin $display("FAIL: sequence count %0d after %0d", st >> 16, i + 1); errors++; end
            end
        end else if (scenario == "refuse") begin
            repeat (3000) @(posedge clk);
            // Memory 1 stops with the master's requests in flight.
            wait (s_pend[1] > 2);
            dead[1] <= 1;
            repeat (50) @(posedge clk);
            forget();
            sequence_(st);
            host_read(16'h1018, busy);
            if (st[3:1] != 3'b010 || busy != 32'b010 || k_resets != 0) begin
                $display("FAIL: refused: status %h busy %b kernel resets %0d (want REFUSED, master 1, none)",
                         st, busy, k_resets); errors++;
            end else n_done++;
            repeat (5000) @(posedge clk);
            dead[1] <= 0;
            sequence_(st);
            if (st[3:1] != 3'b001) begin $display("FAIL: after recovery: status %h (want DONE)", st); errors++; end
            else n_done++;
        end else if (scenario == "park") begin
            // PARK (RST_CTRL bit 2) with the traffic running: DONE with the
            // masters isolated; a shell reset (a design load) while parked,
            // the masters issuing all along: memory sees none of it (the
            // isolation check above); then GO: reset again behind the gates,
            // closed and reopened, DONE, no longer isolated; traffic after it
            // is checked against memory.
            for (int i = 0; i < seqs; ++i) begin
                repeat (2000 + $urandom % 6000) @(posedge clk);
                forget();
                sequence_(st, 32'h4);
                if (st[3:1] != 3'b001 || st[4] || !st[7]) begin
                    $display("FAIL: park %0d ended with status %h (want DONE, clean, isolated)", i, st); errors++;
                end else n_done++;
                repeat (500 + $urandom % 3000) @(posedge clk);
                forget();
                shell_rst <= 1; repeat (3) @(posedge clk);
                // The platform's stray answers through the load: the gates
                // isolated, nothing asked them (the interconnect side's
                // counters must not take them: a reopened gate busy for good).
                stray <= '1; @(posedge clk2); @(posedge clk2); stray <= '0;
                repeat (5) @(posedge clk); shell_rst <= 0;
                repeat (500 + $urandom % 3000) @(posedge clk);
                host_read(16'h1008, st);
                if (!st[7]) begin $display("FAIL: park %0d: not isolated after the shell reset (status %h)", i, st); errors++; end
                forget();
                sequence_(st);
                if (st[3:1] != 3'b001 || st[4] || st[7]) begin
                    $display("FAIL: after park %0d: status %h (want DONE, clean, open)", i, st); errors++;
                end else n_done++;
                host_read(16'h1018, busy);
                if (busy != 0) begin $display("FAIL: after park %0d: busy %b (want none)", i, busy); errors++; end
            end
        end else if (scenario == "midburst") begin
            // Master 0 stops after the first beat of a long burst.
            repeat (2000) @(posedge clk);
            wait (m[0].s_wvalid && m[0].s_wready && !m[0].s_wlast);
            freeze_w[0] <= 1; stop_m[0] <= 1;
            repeat (100) @(posedge clk);
            forget();
            sequence_(st);
            if (st[3:1] != 3'b001 || !st[4]) begin
                $display("FAIL: midburst: status %h (want DONE and DIRTY)", st); errors++;
            end else n_done++;
            freeze_w[0] <= 0; stop_m[0] <= 0;
        end else if (scenario == "stuckr") begin
            repeat (2000) @(posedge clk);
            wait (m_out_r[2] > 2);
            no_ready[2] <= 1; stop_m[2] <= 1;
            repeat (100) @(posedge clk);
            forget();
            sequence_(st);
            if (st[3:1] != 3'b001 || !st[4]) begin
                $display("FAIL: stuckr: status %h (want DONE and DIRTY)", st); errors++;
            end else n_done++;
        end else if (scenario == "ctldead") begin
            // The endpoint stops answering: every access still ends (reads all
            // ones), the status says so; it answers again: values read back.
            reg [31:0] v;
            repeat (1000) @(posedge clk);
            poke_off = 1;
            repeat (200) @(posedge clk);
            c_dead = 1;
            repeat (300) @(posedge clk);
            host_read(16'h0008, v);
            if (v !== 32'hFFFF_FFFF) begin $display("FAIL: ctldead: a read of the dead endpoint gave %h", v); errors++; end
            host_write(16'h0008, 32'h1234);
            host_read(16'h1008, st);
            if (!st[13]) begin $display("FAIL: ctldead: status %h without the lost-access bit", st); errors++; end
            repeat (2000) @(posedge clk);
            // (The endpoint's stale answer to the abandoned access drains first.)
            c_dead = 0;
            repeat (100) @(posedge clk);
            // The endpoint's values read back again (the stale answers dropped).
            host_write(16'h0010, 32'hCAFE0001);
            host_read(16'h0010, v);
            if (v !== 32'hCAFE0001) begin $display("FAIL: ctldead: after recovery read %h", v); errors++; end
            poke_off = 0;
            sequence_(st);
            if (st[3:1] != 3'b001) begin $display("FAIL: ctldead: sequence status %h (want DONE)", st); errors++; end
            else n_done++;
        end else if (scenario == "wdog") begin
            host_write(16'h100C, 32'd1);
            repeat (60000) @(posedge clk);
            host_read(16'h1008, st);
            if (st[6]) begin $display("FAIL: wdog: fired before its limit"); errors++; end
            repeat (10000) @(posedge clk);
            host_read(16'h1008, st);
            if (!st[6]) begin $display("FAIL: wdog: did not fire past its limit (status %h)", st); errors++; end
            host_write(16'h1004, 32'h2);
            host_read(16'h1008, st);
            if (st[6]) begin $display("FAIL: wdog: not cleared"); errors++; end
            else n_done++;
        end
        // Traffic after the last sequence: the kernel works again (a master
        // that lost answers or beats stays stopped: only a new image would
        // make it whole).
        stop_m <= (scenario == "midburst") ? 3'b001 : (scenario == "stuckr") ? 3'b100 : 3'b000;
        repeat (20000) @(posedge clk);
        stop_m <= '1;
        repeat (3000) @(posedge clk);
        for (int g = 0; g < G; ++g) begin
            errors += m_err[g] + s_err[g];
            if (scenario == "run" && m_chk[g] < 50) begin
                $display("FAIL: master %0d checked only %0d reads", g, m_chk[g]); errors++;
            end
        end
        $display("sequences %0d ok, host accesses %0d, kernel resets %0d, checked reads %0d %0d %0d", n_done, host_ops,
                 k_resets, m_chk[0], m_chk[1], m_chk[2]);
        if (errors == 0) $display("PASS");
        else $display("FAILED: %0d", errors);
        $finish;
    end
    initial begin
        #4000000;
        $display("FAIL: timeout");
        $finish;
    end
endmodule
