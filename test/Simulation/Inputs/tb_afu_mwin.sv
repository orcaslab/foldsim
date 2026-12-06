// tb_afu_mwin: the device-memory masters' windows of the kernel's drain-then-reset block
// (shell/rtl/foldsim_afu_reset.sv, FOLDSIM_REG_MWIN_INFO / FOLDSIM_REG_MWIN(i)), through the host's control port, with
// a stand-in control endpoint behind it that answers every access with its address.
//   - configured zero: every window reads 0 and drives 0; with defaults (-DDFL: MWIN_DEFAULT for masters 1 to 3,
//     as a kernel's region masters a stride apart), each reads and drives its default (bits [11:0] zero) before any
//     write, the host's writes replace them (zero among them) and a default written again reads back;
//   - MWIN_INFO reads the kernel's parameter (0 in a kernel without windows: -DNO_WIN);
//   - each window written low then high word, in random order and values, reads back with bits [11:0] zero and
//     drives {value[63:12], 12'b0} on its master's bits, every other master's unchanged; a master past MWIN reads 0
//     and drives 0, writes to it change nothing;
//   - the reset block's registers still answer (RST_ID), and the endpoint still gets every other address, among them
//     the ones next to the windows' (0x1040, 0x1200, 0x0100).
//   - a drain-then-reset (RST_CTRL GO: the kernel's reset) leaves every window as it was.
// Prints PASS or the failures.
`timescale 1ns/1ps
`include "foldsim_regs.vh"
module tb;
`ifdef NO_WIN
    localparam MWIN = 0;
`else
    localparam MWIN = 5;
`endif
    localparam [31:0] INFO = 32'h0102_0205;
`ifdef DFL
    // Masters 1 to 3 a GiB apart from 0x40_4000_0000, master 2's with bits set in every word and below 4 KiB.
    localparam [64*`FOLDSIM_MWIN_MAX-1:0] DFLT = {{(`FOLDSIM_MWIN_MAX - 4){64'd0}}, 64'h0000_0040_c000_0000,
                                                  64'hfedc_ba98_7654_3fff, 64'h0000_0040_4000_0000, 64'd0};
`else
    localparam [64*`FOLDSIM_MWIN_MAX-1:0] DFLT = '0;
`endif
    reg clk = 0;
    always #2 clk = ~clk;

    reg         awvalid = 0, wvalid = 0, bready = 1, arvalid = 0, rready = 1;
    reg  [15:0] awaddr = 0, araddr = 0;
    reg  [31:0] wdata = 0;
    wire        awready, wready, bvalid, arready, rvalid;
    wire [31:0] rdata;
    wire        c_awvalid, c_wvalid, c_arvalid, c_bready, c_rready;
    wire [15:0] c_awaddr, c_araddr;
    wire [31:0] c_wdata;
    reg         c_bvalid = 0, c_rvalid = 0;
    reg  [31:0] c_rdata = 0;
    wire [64*`FOLDSIM_MWIN_MAX-1:0] mwin;
    wire [1:0]  gate_cmd;
    wire        drain_on, core_reset;

    foldsim_afu_reset #(.ADDR_W (16), .C_ADDR_W (16), .GATES (1), .TIMEOUT (64), .SETTLE_CYCLES (64),
                        .MWIN (MWIN), .MWIN_INFO (INFO),
                        .MWIN_DEFAULT (DFLT)) dut (
        .clk (clk),
        .s_awvalid (awvalid), .s_awready (awready), .s_awaddr (awaddr), .s_wvalid (wvalid), .s_wready (wready),
        .s_wdata (wdata), .s_bvalid (bvalid), .s_bready (bready), .s_arvalid (arvalid), .s_arready (arready),
        .s_araddr (araddr), .s_rvalid (rvalid), .s_rready (rready), .s_rdata (rdata),
        .c_awvalid (c_awvalid), .c_awready (1'b1), .c_awaddr (c_awaddr), .c_wvalid (c_wvalid), .c_wready (1'b1),
        .c_wdata (c_wdata), .c_bvalid (c_bvalid), .c_bready (c_bready), .c_arvalid (c_arvalid), .c_arready (1'b1),
        .c_araddr (c_araddr), .c_rvalid (c_rvalid), .c_rready (c_rready), .c_rdata (c_rdata),
        .gate_cmd (gate_cmd), .drain_on (drain_on), .gate_at (1'b1), .gate_ack (1'b1), .gate_busy (32'd0),
        .gate_dirty (1'b0), .core_reset (core_reset), .core_in_reset (1'b0), .progress (1'b1), .mwin (mwin));

    // The stand-in endpoint: a write answered a cycle after both halves came, a read with its address.
    int c_writes = 0;
    reg [15:0] c_last_wa = 0;
    reg c_aw_seen = 0, c_w_seen = 0;
    always @(posedge clk) begin
        c_bvalid <= 1'b0;
        c_rvalid <= 1'b0;
        if (c_awvalid) begin c_aw_seen <= 1'b1; c_last_wa <= c_awaddr; end
        if (c_wvalid) c_w_seen <= 1'b1;
        if ((c_aw_seen | c_awvalid) && (c_w_seen | c_wvalid) && !c_bvalid) begin
            c_bvalid  <= 1'b1;
            c_aw_seen <= 1'b0;
            c_w_seen  <= 1'b0;
            c_writes  <= c_writes + 1;
        end
        if (c_arvalid) begin
            c_rvalid <= 1'b1;
            c_rdata  <= {16'hC0DE, c_araddr};
        end
    end

    int errors = 0;
    int resets = 0;
    always @(posedge clk)
        if (core_reset) resets <= resets + 1;
    task automatic wr(input [15:0] a, input [31:0] d);
        @(negedge clk);
        awvalid = 1; awaddr = a; wvalid = 1; wdata = d;
        do @(posedge clk); while (!(awready && wready));
        @(negedge clk);
        awvalid = 0; wvalid = 0;
        while (!bvalid) @(negedge clk);
        @(negedge clk);
    endtask
    task automatic rd(input [15:0] a, output [31:0] d);
        @(negedge clk);
        arvalid = 1; araddr = a;
        do @(posedge clk); while (!arready);
        @(negedge clk);
        arvalid = 0;
        while (!rvalid) @(negedge clk);
        d = rdata;
        @(negedge clk);
    endtask
    task automatic expect32(input string what, input [31:0] got, input [31:0] want);
        if (got !== want) begin
            $display("FAIL %s: 0x%08x, not 0x%08x", what, got, want);
            errors++;
        end
    endtask

    logic [63:0] ref_w [`FOLDSIM_MWIN_MAX];
    task automatic check_all(input string when);
        logic [31:0] lo, hi;
        for (int i = 0; i < `FOLDSIM_MWIN_MAX; ++i) begin
            if (mwin[64 * i +: 64] !== ref_w[i]) begin
                $display("FAIL %s: master %0d drives 0x%016x, not 0x%016x", when, i, mwin[64 * i +: 64], ref_w[i]);
                errors++;
            end
            rd(`FOLDSIM_REG_MWIN(i), lo);
            rd(`FOLDSIM_REG_MWIN(i) + 16'd4, hi);
            expect32($sformatf("%s: MWIN(%0d) low", when, i), lo, ref_w[i][31:0]);
            expect32($sformatf("%s: MWIN(%0d) high", when, i), hi, ref_w[i][63:32]);
        end
    endtask

    initial begin
        logic [31:0] v;
        logic [63:0] x;
        int i, n0;
        for (int k = 0; k < `FOLDSIM_MWIN_MAX; ++k)
            ref_w[k] = (k < MWIN) ? {DFLT[64 * k + 12 +: 52], 12'd0} : '0;
        repeat (4) @(posedge clk);
        check_all("configured");
`ifdef DFL
        if (ref_w[1] != 64'h0000_0040_4000_0000 || ref_w[2] != 64'hfedc_ba98_7654_3000 || ref_w[0] != '0) begin
            $display("FAIL the test's defaults");
            errors++;
        end
        // A window written zero, then its default again, the others at their defaults.
        wr(`FOLDSIM_REG_MWIN(2), 32'd0);
        wr(`FOLDSIM_REG_MWIN(2) + 16'd4, 32'd0);
        ref_w[2] = '0;
        check_all("a default cleared");
        wr(`FOLDSIM_REG_MWIN(2) + 16'd4, 32'hfedc_ba98);
        wr(`FOLDSIM_REG_MWIN(2), 32'h7654_3abc);
        ref_w[2] = 64'hfedc_ba98_7654_3000;
        check_all("a default written again");
`endif
        rd(`FOLDSIM_REG_MWIN_INFO, v);
        expect32("MWIN_INFO", v, (MWIN != 0) ? INFO : 32'd0);
        rd(`FOLDSIM_REG_RST_ID, v);
        expect32("RST_ID", v, `FOLDSIM_RST_ID);
        // Random windows, words in random order; masters past MWIN (up to the address range's 32) unchanged.
        for (int r = 0; r < 200; ++r) begin
            i = $urandom_range(0, `FOLDSIM_MWIN_MAX - 1);
            x = {$urandom, $urandom};
            if ($urandom_range(0, 1)) begin
                wr(`FOLDSIM_REG_MWIN(i), x[31:0]);
                wr(`FOLDSIM_REG_MWIN(i) + 16'd4, x[63:32]);
            end else begin
                wr(`FOLDSIM_REG_MWIN(i) + 16'd4, x[63:32]);
                wr(`FOLDSIM_REG_MWIN(i), x[31:0]);
            end
            if (i < MWIN) ref_w[i] = {x[63:12], 12'd0};
            if (r % 50 == 49) check_all($sformatf("after write %0d", r));
        end
        // The endpoint still gets everything else; the windows' writes never reach it.
        n0 = c_writes;
        rd(16'h1040, v);
        expect32("0x1040 (the endpoint's)", v, 32'hC0DE_1040);
        rd(16'h1200, v);
        expect32("0x1200 (the endpoint's)", v, 32'hC0DE_1200);
        rd(16'h0100, v);
        expect32("0x0100 (the endpoint's)", v, 32'hC0DE_0100);
        wr(16'h1200, 32'h1234);
        if (c_writes != n0 + 1 || c_last_wa != 16'h1200) begin
            $display("FAIL a write of 0x1200 did not reach the endpoint (%0d writes, last 0x%04x)", c_writes - n0, c_last_wa);
            errors++;
        end
        check_all("end");
        // A drain-then-reset (the kernel's reset, core_reset) changes no window: the host's values and the
        // defaults never written stay.
        resets = 0;
        wr(`FOLDSIM_REG_RST_CTRL, 32'd1);
        v = 32'd1;
        for (int k = 0; k < 2000 && v[1:0] != 2'b10; ++k)
            rd(`FOLDSIM_REG_RST_STATUS, v);
        if (v[1:0] != 2'b10 || resets == 0) begin
            $display("FAIL the drain-then-reset: status 0x%08x, %0d reset cycles", v, resets);
            errors++;
        end
        check_all("after a drain-then-reset");
        if (errors == 0) $display("PASS");
        $finish;
    end
endmodule
