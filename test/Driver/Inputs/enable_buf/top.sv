// A parameter that flips a generate condition (BUF = 0, 1): with BUF a
// buffer (a class with a memory and the entries' valid bits) sits between a
// producer and a consumer class; without it the top's own logic connects
// them. The producer and the consumer are the same at both values.
`ifndef BUF
`define BUF 1
`endif
module Prod(input logic clk, input logic rst, input logic [7:0] x, output logic [7:0] q);
  logic [7:0] acc;
  always_ff @(posedge clk) if (rst) acc <= 0; else acc <= acc + x;
  assign q = acc ^ x;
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
endmodule
module Cons(input logic clk, input logic rst, input logic [7:0] d, output logic [7:0] y);
  logic [7:0] r;
  always_ff @(posedge clk) if (rst) r <= 8'h5; else r <= r + d;
  assign y = r;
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
endmodule
