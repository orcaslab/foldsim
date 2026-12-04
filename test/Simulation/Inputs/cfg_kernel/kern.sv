// Kern: a FoldScout design behind the kernel's control endpoint (as
// examples/picorv32-array's pico_v80 is pico_array's), for the shell's
// configuration registers (shell-config.test). `Top` is one of the
// parameterized designs of Driver/Inputs (count_chain, latency_pipe,
// size_fifo) or count_acc.sv, its input `XW bits and its output `YW bits
// wide; with TOP_RST it also takes the kernel's reset (the target's).
//   host_req (write): addr 0 the target cycles a run takes (200 at the
//                     reset), addr 1 the first of them its sum takes (0).
//   go:               starts a run: x is a hash of the run's cycle, the
//                     sum folds y in from that cycle on.
//   host_req (read):  answered the next cycle on host_rsp: addr 0 the sum,
//                     1 the run's cycles, 2 the last y.
//   running:          a run is under way.
// Out of a run x is `IDLE_X (a FIFO's reset in size_fifo), so that the
// design's state at a run's start is what the reset and idle cycles leave,
// whenever the host starts it; in a run, the hash's bits of `X_MASK (no
// FIFO reset). m_axi_mem_0 is idle.
`ifndef IDLE_X
`define IDLE_X 0
`endif
`ifndef X_MASK
`define X_MASK '1
`endif
module Kern #(
  parameter ID_W   = 4,
  parameter ADDR_W = 64,
  parameter DATA_W = 512
) (
  input  logic                clk,
  input  logic                rst,
  input  logic                host_req_valid,
  input  logic                host_req_write,
  input  logic [11:0]         host_req_addr,
  input  logic [31:0]         host_req_data,
  input  logic                go,
  output logic                host_rsp_valid,
  output logic [31:0]         host_rsp_data,
  output logic                running,
  output logic                m_axi_mem_0_awvalid,
  input  logic                m_axi_mem_0_awready,
  output logic [ADDR_W-1:0]   m_axi_mem_0_awaddr,
  output logic [ID_W-1:0]     m_axi_mem_0_awid,
  output logic [7:0]          m_axi_mem_0_awlen,
  output logic                m_axi_mem_0_wvalid,
  input  logic                m_axi_mem_0_wready,
  output logic [DATA_W-1:0]   m_axi_mem_0_wdata,
  output logic [DATA_W/8-1:0] m_axi_mem_0_wstrb,
  output logic                m_axi_mem_0_wlast,
  input  logic                m_axi_mem_0_bvalid,
  output logic                m_axi_mem_0_bready,
  input  logic [ID_W-1:0]     m_axi_mem_0_bid,
  input  logic [1:0]          m_axi_mem_0_bresp,
  output logic                m_axi_mem_0_arvalid,
  input  logic                m_axi_mem_0_arready,
  output logic [ADDR_W-1:0]   m_axi_mem_0_araddr,
  output logic [ID_W-1:0]     m_axi_mem_0_arid,
  output logic [7:0]          m_axi_mem_0_arlen,
  input  logic                m_axi_mem_0_rvalid,
  output logic                m_axi_mem_0_rready,
  input  logic [DATA_W-1:0]   m_axi_mem_0_rdata,
  input  logic                m_axi_mem_0_rlast,
  input  logic [ID_W-1:0]     m_axi_mem_0_rid,
  input  logic [1:0]          m_axi_mem_0_rresp
);
  logic [31:0] len, from, cnt, sum;
  logic [`YW-1:0] y, last;
  logic [31:0] h;
  always_comb begin
    h = cnt * 32'h9e3779b9;
    h ^= h >> 15;
    h *= 32'h2c1b3c6d;
    h ^= h >> 12;
  end
  wire [`XW-1:0] x = running ? h[`XW-1:0] & `XW'(`X_MASK) : `XW'(`IDLE_X);
`ifdef TOP_RST
  Top core(.clk(clk), .rst(rst), .x(x), .y(y));
`else
  Top core(.clk(clk), .x(x), .y(y));
`endif
  always_ff @(posedge clk) begin
    if (rst) begin
      len            <= 32'd200;
      from           <= 32'd0;
      cnt            <= '0;
      sum            <= '0;
      last           <= '0;
      running        <= 1'b0;
      host_rsp_valid <= 1'b0;
      host_rsp_data  <= '0;
    end else begin
      if (host_req_valid && host_req_write && !running) begin
        if (host_req_addr == 12'd0) len <= host_req_data;
        if (host_req_addr == 12'd1) from <= host_req_data;
      end
      if (go && !running) begin
        running <= 1'b1;
        cnt     <= '0;
        sum     <= '0;
      end else if (running) begin
        cnt  <= cnt + 32'd1;
        last <= y;
        if (cnt >= from)
          sum <= {sum[26:0], sum[31:27]} ^ 32'(y) ^ cnt;
        if (cnt + 32'd1 == len)
          running <= 1'b0;
      end
      host_rsp_valid <= host_req_valid && !host_req_write;
      case (host_req_addr)
        12'd0:   host_rsp_data <= sum;
        12'd1:   host_rsp_data <= cnt;
        12'd2:   host_rsp_data <= 32'(last);
        default: host_rsp_data <= '0;
      endcase
    end
  end
  // The idle memory master.
  assign m_axi_mem_0_awvalid = 1'b0;
  assign m_axi_mem_0_awaddr  = '0;
  assign m_axi_mem_0_awid    = '0;
  assign m_axi_mem_0_awlen   = '0;
  assign m_axi_mem_0_wvalid  = 1'b0;
  assign m_axi_mem_0_wdata   = '0;
  assign m_axi_mem_0_wstrb   = '0;
  assign m_axi_mem_0_wlast   = 1'b0;
  assign m_axi_mem_0_bready  = 1'b1;
  assign m_axi_mem_0_arvalid = 1'b0;
  assign m_axi_mem_0_araddr  = '0;
  assign m_axi_mem_0_arid    = '0;
  assign m_axi_mem_0_arlen   = '0;
  assign m_axi_mem_0_rready  = 1'b1;
  wire unused = &{1'b0, m_axi_mem_0_awready, m_axi_mem_0_wready, m_axi_mem_0_bvalid, m_axi_mem_0_bid,
                  m_axi_mem_0_bresp, m_axi_mem_0_arready, m_axi_mem_0_rvalid, m_axi_mem_0_rdata,
                  m_axi_mem_0_rlast, m_axi_mem_0_rid, m_axi_mem_0_rresp};
endmodule
