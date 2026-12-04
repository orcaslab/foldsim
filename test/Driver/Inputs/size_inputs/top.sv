// A size whose logic reads ANOTHER INPUT of its model at another value: `N
// leaves in a chain (a count), each with a pointer that walks `DEPTH places
// (a size: its wrap and its bits follow DEPTH) and two data inputs, the
// chain's (d) and the design's input turned round (e); which of the two a
// leaf registers follows DEPTH (d from a depth of `HD on, e below it) -- a
// table of fields read at a place that follows the parameter. The two
// elaborations are one logic but for which input stands at that place.
// z is the first leaf's result.
`ifndef N
`define N 4
`endif
`ifndef DEPTH
`define DEPTH 6
`endif
`ifndef HD
`define HD 5
`endif
module Leaf #(parameter int DEPTH = `DEPTH, localparam int AW = $clog2(DEPTH))
  (input logic clk, input logic [7:0] x, input logic [7:0] d, input logic [7:0] e,
   output logic [7:0] q);
  logic [AW - 1:0] p;
  logic [7:0] r;
  wire rst = x[7:3] == 5'b11111;
  wire [7:0] pick = (DEPTH >= `HD) ? d : e;
  always_ff @(posedge clk) begin
    if (rst) begin
      p <= '0; r <= '0;
    end else begin
      if (d[0] | d[4]) p <= p == AW'(DEPTH - 1) ? '0 : p + 1'b1;
      r <= pick ^ {8{p == AW'(DEPTH - 1)}};
    end
  end
  assign q = d + r + 8'(p) + {e[3:0], 4'b0};
endmodule
module Top(input logic clk, input logic [7:0] x, output logic [7:0] y,
           output logic [7:0] z);
  logic [7:0] c [`N + 1];
  assign c[0] = x;
  for (genvar i = 0; i < `N; i++) begin : g
    Leaf l(.clk, .x, .d(c[i]), .e({x[2:0], x[7:3]} ^ 8'(i)), .q(c[i + 1]));
  end
  assign y = c[`N];
  assign z = c[1];
endmodule
