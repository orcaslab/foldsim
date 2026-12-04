// Driver/Inputs/enable_buf (a parameter that flips a generate condition, BUF
// = 0, 1: with BUF a buffer class sits between a producer and a consumer
// class) with observers written by hand in every class and in the top: the
// design a profile under a run-time enable is checked against.
`ifndef BUF
`define BUF 1
`endif
module Prod(input logic clk, input logic rst, input logic [7:0] x, output logic [7:0] q);
  logic [7:0] acc;
  always_ff @(posedge clk) if (rst) acc <= 0; else acc <= acc + x;
  assign q = acc ^ x;
  logic [11:0] foldsim_obs_acc__lo;
  always_ff @(posedge clk) foldsim_obs_acc__lo <= foldsim_obs_acc__lo + 12'(x[0] & ~rst);
endmodule
module Buf(input logic clk, input logic rst, input logic [7:0] d, output logic [7:0] q);
  logic [7:0] m [4];
  logic [3:0] ok;
  logic [1:0] w;
  always_ff @(posedge clk) begin
    if (rst) begin w <= 0; ok <= 0; end else begin w <= w + 1; ok[w] <= 1'b1; end
    m[w] <= d;
  end
  assign q = (ok[w + 2'd1] ? m[w + 2'd1] : 8'h0) + d;
  logic [11:0] foldsim_obs_acc__hit;
  always_ff @(posedge clk) foldsim_obs_acc__hit <= foldsim_obs_acc__hit + 12'(ok[w + 2'd1] & d[1] & ~rst);
endmodule
module Cons(input logic clk, input logic rst, input logic [7:0] d, output logic [7:0] y);
  logic [7:0] r;
  always_ff @(posedge clk) if (rst) r <= 8'h5; else r <= r + d;
  assign y = r;
  logic [7:0] foldsim_obs_max__d;
  always_ff @(posedge clk) if (d > foldsim_obs_max__d && !rst) foldsim_obs_max__d <= d;
endmodule
module Top(input logic clk, input logic rst, input logic [7:0] x, output logic [7:0] y);
  logic [7:0] p, m;
  Prod pr(.clk, .rst, .x, .q(p));
`ifdef DUO
  // Two buffers in a row, the second with BUF only: one instance of the
  // class is of both values, one of BUF = 1 alone.
  logic [7:0] m0;
  Buf b0(.clk, .rst, .d(p), .q(m0));
  if (`BUF) begin : g_buf
    Buf b(.clk, .rst, .d(m0), .q(m));
  end else begin : g_wire
    assign m = m0 + 8'd3;
  end
`else
  if (`BUF) begin : g_buf
    Buf b(.clk, .rst, .d(p), .q(m));
  end else begin : g_wire
    assign m = p + 8'd3;
  end
`endif
  Cons c(.clk, .rst, .d(m), .y);
  logic [11:0] foldsim_obs_acc__top;
  always_ff @(posedge clk) foldsim_obs_acc__top <= foldsim_obs_acc__top + 12'(m[3] & ~rst);
endmodule
