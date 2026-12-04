// mix_flip (a count `N of leaves, a size `DEPTH, a generate flip `BUF that
// puts a buffer class after the chain), where the modules the flip elaborates
// follow the other parameters too: the buffer's xor is a module of its own
// (Xor8) from `HN leaves on, the same logic written in place below that. The
// flip is there at every value of N; which modules it brings is not the same
// at each. With `HD defined its sum is a module too (Add8) from a depth of
// `HD on: a module of logic alone that a SIZE brings at some values.
`ifndef N
`define N 4
`endif
`ifndef DEPTH
`define DEPTH 6
`endif
`ifndef BUF
`define BUF 1
`endif
`ifndef HN
`define HN 3
`endif
module Xor8(input logic [7:0] a, input logic [7:0] b, output logic [7:0] o);
  assign o = a ^ b;
endmodule
`ifdef HD
module Add8(input logic [7:0] a, input logic [7:0] b, output logic [7:0] o);
  assign o = a + b;
endmodule
`endif
module Leaf #(parameter int DEPTH = `DEPTH, localparam int AW = $clog2(DEPTH))
  (input logic clk, input logic [7:0] x, input logic [7:0] d, output logic [7:0] q);
  logic [AW - 1:0] p;
  logic [7:0] r;
  wire rst = x[7:3] == 5'b11111;
  always_ff @(posedge clk) begin
    if (rst) begin
      p <= '0; r <= '0;
    end else begin
      if (d[0] | d[4]) p <= p == AW'(DEPTH - 1) ? '0 : p + 1'b1;
      r <= d ^ {8{p == AW'(DEPTH - 1)}};
    end
  end
  assign q = d + r + 8'(p);
endmodule
module Buf(input logic clk, input logic [7:0] x, input logic [7:0] d, output logic [7:0] q);
  logic [7:0] r, s;
  wire rst = x[7:3] == 5'b11111;
  logic [7:0] t;
  if (`N >= `HN) begin : g_xm
    Xor8 h(.a(s), .b(r), .o(t));
  end else begin : g_xi
    assign t = s ^ r;
  end
  always_ff @(posedge clk) if (rst) begin r <= 0; s <= 8'h3; end else begin r <= d; s <= t; end
`ifdef HD
  if (`DEPTH >= `HD) begin : g_am
    Add8 h(.a(r), .b(s), .o(q));
  end else begin : g_ai
    assign q = r + s;
  end
`else
  assign q = r + s;
`endif
endmodule
module Top(input logic clk, input logic [7:0] x, output logic [7:0] y,
           output logic [7:0] z);
  logic [7:0] c [`N + 1];
  assign c[0] = x;
  for (genvar i = 0; i < `N; i++) begin : g
    Leaf l(.clk, .x, .d(c[i]), .q(c[i + 1]));
  end
  if (`BUF) begin : g_buf
    Buf b(.clk, .x, .d(c[`N]), .q(y));
  end else begin : g_wire
    assign y = c[`N] ^ 8'h5a;
  end
  assign z = c[1];
endmodule
