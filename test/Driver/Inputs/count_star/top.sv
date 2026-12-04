// N leaves side by side, N a parameter of the design (`N, 4 by default):
// each reads the input, and the output is the sum of all of them. The top's
// own logic reads every leaf, so it is not the same logic at another N: a
// design a run-time instance count does not express (foldscout refuses it).
`ifndef N
`define N 4
`endif
module Leaf(input logic clk, input logic [7:0] d, output logic [7:0] q);
  logic [7:0] r;
  always_ff @(posedge clk) r <= d;
  assign q = d + r;
endmodule
module Top(input logic clk, input logic [7:0] x, output logic [7:0] y);
  logic [7:0] q [`N];
  for (genvar i = 0; i < `N; i++) begin : g
    Leaf l(.clk, .d(x + 8'(i)), .q(q[i]));
  end
  always_comb begin
    y = '0;
    for (int i = 0; i < `N; i++) y += q[i];
  end
endmodule
