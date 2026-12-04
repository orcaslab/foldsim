// tb_ctrl_soon.sv: foldsim_ctrl's announcement of its next tokens (ANNOUNCED, foldsim --announced-env): `soon` in
// the host cycle the endpoint finishes a target cycle, every channel's valid in the host cycle after, also when the
// host stops the endpoint (CTRL's run) in between; the readies are random (+close=<percent> of the host cycles
// each). A stop holds from the target cycle after the one announced: no token is offered beyond it, and a restart
// offers again. With ANNOUNCED 0: no `soon`, and a stop offers nothing from the next host cycle on.
`timescale 1ns/1ps
`include "foldsim_regs.vh"
module tb;
    parameter ANNOUNCED = 1;
    reg clk = 0, reset = 1;
    always #1 clk = ~clk;
    reg aw = 0, w = 0, ar = 0; reg [11:0] awaddr = 0, araddr = 0; reg [31:0] wdata = 0;
    wire awready, wready, arready, bvalid, rvalid; wire [31:0] rdata;
    wire [6:0] valid; reg [6:0] ready = '0; wire soon;
    foldsim_ctrl #(.ANNOUNCED(ANNOUNCED)) dut (
        .clk(clk), .reset(reset),
        .s_awvalid(aw), .s_awready(awready), .s_awaddr(awaddr), .s_wvalid(w), .s_wready(wready), .s_wdata(wdata),
        .s_bvalid(bvalid), .s_bready(1'b1), .s_arvalid(ar), .s_arready(arready), .s_araddr(araddr),
        .s_rvalid(rvalid), .s_rready(1'b1), .s_rdata(rdata),
        .mem_base(), .mem_clock(), .mem_latency(), .mem_queue(), .mem_geom(), .mem_wmark(), .mem_timing(), .mem_refresh(),
        .mem_refi(), .mem_rfc(), .bubble(), .vmem_base(), .vmem_on(), .vmem_zero(), .vmem_move(), .vmem_moving(1'b0),
        .vmem_tel_sel(), .vmem_tel('0), .mem_stats('0), .mem_axi('0), .mem_dbg('0), .mem_idle(1'b1), .mem_error(1'b0),
        .mem_stall(1'b0), .profile_finish('0), .mem_reset_valid(valid[6]), .mem_reset_ready(ready[6]), .mem_reset_bits(),
        .reset_valid(valid[0]), .reset_ready(ready[0]), .reset_bits(), .dcr_req_valid_valid(valid[1]),
        .dcr_req_valid_ready(ready[1]), .dcr_req_valid_bits(), .dcr_req_rw_valid(valid[2]), .dcr_req_rw_ready(ready[2]),
        .dcr_req_rw_bits(), .dcr_req_addr_valid(valid[3]), .dcr_req_addr_ready(ready[3]), .dcr_req_addr_bits(),
        .dcr_req_data_valid(valid[4]), .dcr_req_data_ready(ready[4]), .dcr_req_data_bits(), .start_valid(valid[5]),
        .start_ready(ready[5]), .start_bits(), .soon(soon), .dcr_rsp_valid_valid(1'b1),
        .dcr_rsp_valid_ready(), .dcr_rsp_valid_bits(1'b0), .dcr_rsp_data_valid(1'b1), .dcr_rsp_data_ready(),
        .dcr_rsp_data_bits('0), .busy_valid(1'b1), .busy_ready(), .busy_bits(1'b0),
        .cfg_hold(1'b0), .cfg_treset(1'b0), .cfg_held());
    task automatic wr(input [11:0] a, input [31:0] d);
        @(posedge clk); aw <= 1; w <= 1; awaddr <= a; wdata <= d;
        do @(posedge clk); while (!(awready && wready)); aw <= 0; w <= 0;
        while (!bvalid) @(posedge clk);
    endtask
    integer close = 0, err = 0, cycles = 0, soons = 0, stopped = 0, quiet = 0;
    reg soon_q = 0; reg [6:0] taken = '0;
    wire run = dut.run;
    always @(posedge clk) begin
        ready <= '0;
        for (integer i = 0; i < 7; ++i) ready[i] <= ($urandom_range(99) >= close);
    end
    // A target cycle: every channel's token taken once. `taken` follows the endpoint's.
    wire [6:0] fire = valid & ready;
    wire       last = &(taken | fire) & |fire;
    always @(posedge clk) if (!reset) begin
        soon_q <= soon;
        if (soon_q && !(&valid)) begin $display("FAIL: announced tokens not offered (valid %b)", valid); err = err + 1; end
        if (|(fire & taken)) begin $display("FAIL: a channel's token offered twice in a cycle"); err = err + 1; end
        taken <= last ? '0 : (taken | fire);
        if (last) cycles <= cycles + 1;
        if (soon) soons <= soons + 1;
        if (ANNOUNCED == 0 && soon) begin $display("FAIL: soon without ANNOUNCED"); err = err + 1; end
        // Stopped, and past the cycle that was owed: nothing is offered.
        if (!run) begin
            stopped <= stopped + 1;
            if (stopped > 40 && |valid) begin $display("FAIL: tokens offered while stopped"); err = err + 1; end
            if (stopped > 40) quiet <= quiet + 1;
        end else stopped <= 0;
    end
    initial begin
        void'($value$plusargs("close=%d", close));
        repeat (8) @(posedge clk); reset <= 0;
        repeat (400) @(posedge clk);
        for (integer k = 0; k < 40; ++k) begin
            repeat ($urandom_range(7)) @(posedge clk);
            wr(`FOLDSIM_REG_CTRL, 32'd0);
            repeat (60 + $urandom_range(5)) @(posedge clk);
            wr(`FOLDSIM_REG_CTRL, 32'd1);
            repeat (30 + $urandom_range(9)) @(posedge clk);
        end
        if (cycles < 100) begin $display("FAIL: only %0d cycles", cycles); err = err + 1; end
        if (ANNOUNCED != 0 && soons < 100) begin $display("FAIL: only %0d announcements", soons); err = err + 1; end
        if (quiet < 400) begin $display("FAIL: stops not seen"); err = err + 1; end
        if (err == 0) $display("PASS %0d cycles, %0d announced", cycles, soons);
        $finish;
    end
    initial begin #2000000; $display("FAIL: timeout"); $finish; end
endmodule
