// A mix of a count, a generate flip and a size: `N leaves in a chain (a
// count), each with a pointer that walks `DEPTH places (a size: its wrap and its
// bits follow DEPTH); and `BUF (0, 1), which
// puts a buffer class after the chain or the top's own logic in its place
// (a flip: another circuit at each value). z is the first leaf's result.
`ifndef N
`define N 4
`endif
`ifndef DEPTH
`define DEPTH 6
`endif
`ifndef BUF
`define BUF 1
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
  if (`BUF) begin : g_buf
    Buf b(.clk, .x, .d(c[`N]), .q(y));
  end else begin : g_wire
    assign y = c[`N] ^ 8'h5a;
  end
  assign z = c[1];
endmodule
