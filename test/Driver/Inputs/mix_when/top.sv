// A flip that is there only at some values of a count: `N leaves in a chain,
// and `BUF (0, 1) puts a buffer class after the chain -- from three leaves
// on only; with fewer, BUF changes nothing. The flip is then no enable of
// its own beside the count: refused by name, or, as one enable of N and BUF
// together (--enables), every combination's design built.
`ifndef N
`define N 4
`endif
`ifndef BUF
`define BUF 1
`endif
module Leaf(input logic clk, input logic [7:0] x, input logic [7:0] d, output logic [7:0] q);
  logic [7:0] r;
  wire rst = x[7:3] == 5'b11111;
  always_ff @(posedge clk) if (rst) r <= 0; else r <= d;
  assign q = d + r;
endmodule
module Buf(input logic clk, input logic [7:0] x, input logic [7:0] d, output logic [7:0] q);
  logic [7:0] r, s;
  wire rst = x[7:3] == 5'b11111;
  always_ff @(posedge clk) if (rst) begin r <= 0; s <= 8'h3; end else begin r <= d; s <= s ^ r; end
  assign q = r + s;
endmodule
module Top(input logic clk, input logic [7:0] x, output logic [7:0] y,
           output logic [7:0] z);
  logic [7:0] c [`N + 1];
  assign c[0] = x;
  for (genvar i = 0; i < `N; i++) begin : g
    Leaf l(.clk, .x, .d(c[i]), .q(c[i + 1]));
  end
  if (`BUF && `N >= 3) begin : g_buf
    Buf b(.clk, .x, .d(c[`N]), .q(y));
  end else begin : g_wire
    assign y = c[`N] ^ 8'h5a;
  end
  assign z = c[1];
endmodule
