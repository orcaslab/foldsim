// tb_afu_windows: the region masters' default windows in a generated kernel top (foldsim_afu around
// vport_stub.py's simulator with three virtual memories: m_axi_mem_0 the memory port's master, m_axi_mem_1..3 the
// region masters), through the host's control port. WIN_FIRST / WIN_STRIDE: the manifest's [platform]
// mem_window_first / mem_window_stride (0 and 0 for a kernel without them); WIN_MASTERS: the region masters with a
// window (FOLDSIM_MEM_WINDOW_MASTERS; default all).
//   - MWIN_INFO: 4 windows, 1 memory-port master, 3 region masters;
//   - configured: the memory port's window 0, region master j's WIN_FIRST + j WIN_STRIDE (0 without a window), read
//     back;
//   - every master's AW and AR address at the kernel's ports is its controller's address plus its window, the region
//     placed (VMEM_BASE) or not;
//   - the host writes a window: it reads back and its master's addresses follow, the others' stay;
//   - a reset of the kernel (ap_rst_n, as the shell gives at a design load) changes no window.
// Prints PASS or the failures.
`timescale 1ns/1ps
`ifndef WIN_MASTERS
`define WIN_MASTERS 3'b111
`endif
`include "foldsim_regs.vh"
module tb;
    reg clk = 0, rst_n = 0;
    always #2 clk = ~clk;

    reg         awvalid = 0, wvalid = 0, bready = 1, arvalid = 0, rready = 1;
    reg  [15:0] awaddr = 0, araddr = 0;
    reg  [31:0] wdata = 0;
    wire        awready, wready, bvalid, arready, rvalid;
    wire [31:0] rdata;

    // (The masters' inputs are left open: the stand-in simulator issues nothing.)
    foldsim_afu dut (
        .ap_clk (clk), .ap_rst_n (rst_n),
        .s_axi_control_awvalid (awvalid), .s_axi_control_awready (awready), .s_axi_control_awaddr (awaddr),
        .s_axi_control_wvalid (wvalid), .s_axi_control_wready (wready), .s_axi_control_wdata (wdata),
        .s_axi_control_wstrb (4'hf), .s_axi_control_bvalid (bvalid), .s_axi_control_bready (bready),
        .s_axi_control_arvalid (arvalid), .s_axi_control_arready (arready), .s_axi_control_araddr (araddr),
        .s_axi_control_rvalid (rvalid), .s_axi_control_rready (rready), .s_axi_control_rdata (rdata));

    int errors = 0;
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

    logic [63:0] win [4];
`define MASTER(i) \
        if (dut.m_axi_mem_``i``_awaddr !== dut.fs_axi_mem_``i``_awaddr + win[i] \
                || dut.m_axi_mem_``i``_araddr !== dut.fs_axi_mem_``i``_araddr + win[i]) begin \
            $display("FAIL %s: m_axi_mem_%0d AW 0x%016x AR 0x%016x, its controller's 0x%016x and 0x%016x, window 0x%016x", \
                     when, i, dut.m_axi_mem_``i``_awaddr, dut.m_axi_mem_``i``_araddr, dut.fs_axi_mem_``i``_awaddr, \
                     dut.fs_axi_mem_``i``_araddr, win[i]); \
            errors++; \
        end
    task automatic check(input string when);
        logic [31:0] lo, hi;
        for (int i = 0; i < 4; ++i) begin
            rd(`FOLDSIM_REG_MWIN(i), lo);
            rd(`FOLDSIM_REG_MWIN(i) + 16'd4, hi);
            if ({hi, lo} !== win[i]) begin
                $display("FAIL %s: MWIN(%0d) reads 0x%016x, not 0x%016x", when, i, {hi, lo}, win[i]);
                errors++;
            end
        end
        `MASTER(0) `MASTER(1) `MASTER(2) `MASTER(3)
    endtask

    initial begin
        logic [31:0] v;
        logic [2:0] on = `WIN_MASTERS;
        win[0] = '0;
        for (int j = 0; j < 3; ++j)
            win[1 + j] = on[j] ? `WIN_FIRST + 64'(j) * `WIN_STRIDE : 64'd0;
        repeat (20) @(posedge clk);
        rst_n = 1;
        repeat (200) @(posedge clk);
        rd(`FOLDSIM_REG_MWIN_INFO, v);
        if (v !== 32'h0003_0104) begin
            $display("FAIL MWIN_INFO 0x%08x", v);
            errors++;
        end
        check("configured");
        // The region placed (the controllers given their base): the windows as before.
        wr(16'(`FOLDSIM_REG_VMEM_BASE_LO), 32'h8000_0000);
        wr(16'(`FOLDSIM_REG_VMEM_BASE_HI), 32'h0000_0040);
        repeat (50) @(posedge clk);
        check("the region placed");
        // A window written by the host.
        wr(`FOLDSIM_REG_MWIN(2) + 16'd4, 32'h0000_0012);
        wr(`FOLDSIM_REG_MWIN(2), 32'h3456_7fff);
        win[2] = 64'h0000_0012_3456_7000;
        check("a window written");
        // The kernel's reset: the windows stay (the region's base does not: placed again after it).
        @(negedge clk) rst_n = 0;
        repeat (20) @(posedge clk);
        rst_n = 1;
        repeat (200) @(posedge clk);
        check("after a reset");
        if (errors == 0) $display("PASS");
        $finish;
    end
endmodule
