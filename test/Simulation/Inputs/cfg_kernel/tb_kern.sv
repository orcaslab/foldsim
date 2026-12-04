// Kern (kern.sv) as RTL, the reference of shell-config.test: the design built
// at the configuration's parameters (-D), reset for 64 cycles as the control
// endpoint resets it, a few idle cycles, then a run of the default length
// started as the endpoint's start command does. Prints `+cfg=<text>` and the
// run's sum, the line the host program checks the kernel's run against.
module tb;
  logic clk = 0, rst = 1, go = 0;
  logic rsp_valid, running;
  logic [31:0] rsp_data;
  Kern dut(.clk(clk), .rst(rst), .host_req_valid(1'b0), .host_req_write(1'b0), .host_req_addr(12'd0),
           .host_req_data(32'd0), .go(go), .host_rsp_valid(rsp_valid), .host_rsp_data(rsp_data),
           .running(running),
           .m_axi_mem_0_awvalid(), .m_axi_mem_0_awready(1'b0), .m_axi_mem_0_awaddr(), .m_axi_mem_0_awid(),
           .m_axi_mem_0_awlen(), .m_axi_mem_0_wvalid(), .m_axi_mem_0_wready(1'b0), .m_axi_mem_0_wdata(),
           .m_axi_mem_0_wstrb(), .m_axi_mem_0_wlast(), .m_axi_mem_0_bvalid(1'b0), .m_axi_mem_0_bready(),
           .m_axi_mem_0_bid('0), .m_axi_mem_0_bresp('0), .m_axi_mem_0_arvalid(), .m_axi_mem_0_arready(1'b0),
           .m_axi_mem_0_araddr(), .m_axi_mem_0_arid(), .m_axi_mem_0_arlen(), .m_axi_mem_0_rvalid(1'b0),
           .m_axi_mem_0_rready(), .m_axi_mem_0_rdata('0), .m_axi_mem_0_rlast(1'b0), .m_axi_mem_0_rid('0),
           .m_axi_mem_0_rresp('0));
  task automatic tick();
    #1 clk = 1;
    #1 clk = 0;
  endtask
  string cfg;
  initial begin
    if (!$value$plusargs("cfg=%s", cfg))
      cfg = "-";
    repeat (64) tick();
    rst = 0;
    repeat (8) tick();
    go = 1;
    tick();
    go = 0;
    while (running) tick();
    $display("%s %08x", cfg, dut.sum);
    $finish;
  end
endmodule
