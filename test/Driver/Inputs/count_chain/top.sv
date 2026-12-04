// N leaves in a chain of late links, N a parameter of the design (`N, 4 by
// default): each leaf's output depends on its input in the same cycle, the
// first leaf reads the input and the output is the last leaf's. The design a
// run-time instance count is checked against: the simulator of the chain at
// its longest, run at a count n, must match this target built at N = n.
`ifndef N
`define N 4
`endif
module Leaf(input logic clk, input logic [7:0] d, output logic [7:0] q);
  logic [7:0] r;
  always_ff @(posedge clk) r <= d;
  assign q = d + r;
endmodule
module Top(input logic clk, input logic [7:0] x, output logic [7:0] y);
  logic [7:0] c [`N + 1];
  assign c[0] = x;
  for (genvar i = 0; i < `N; i++) begin : g
    Leaf l(.clk, .d(c[i]), .q(c[i + 1]));
  end
  assign y = c[`N];
endmodule
