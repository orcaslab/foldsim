// `C cores in a chain (3 by default), each a chain of `N leaves (4 by
// default) and logic of its own: a register of the last leaf's output and
// the core's input, added to that output. A core's input is the core
// before's output (the first one's the design's input); y is the last
// core's output, z the first core's. Nested: the leaves are children of the
// cores, `N of them under each. The design nested run-time instance counts
// are checked against: the simulator built at the largest N (and C), run at
// a count n of leaves a core (and c of cores), must match this target built
// at N = n (and C = c).
// A variant foldscout.test has refused: with EXTRA the top has a leaf of its
// own after the last core.
`ifndef N
`define N 4
`endif
`ifndef C
`define C 3
`endif
module Leaf(input logic clk, input logic [7:0] d, output logic [7:0] q);
  logic [7:0] r;
  always_ff @(posedge clk) r <= d;
  assign q = d + r;
endmodule
module Core(input logic clk, input logic [7:0] x, output logic [7:0] o);
  logic [7:0] c [`N + 1];
  logic [7:0] acc;
  assign c[0] = x;
  for (genvar i = 0; i < `N; i++) begin : g
    Leaf l(.clk, .d(c[i]), .q(c[i + 1]));
  end
  always_ff @(posedge clk) acc <= c[`N] ^ x;
  assign o = acc + c[`N];
endmodule
module Top(input logic clk, input logic [7:0] x, output logic [7:0] y,
           output logic [7:0] z);
  logic [7:0] w [`C + 1];
  assign w[0] = x;
  for (genvar k = 0; k < `C; k++) begin : k
    Core core(.clk, .x(w[k]), .o(w[k + 1]));
  end
`ifdef EXTRA
  Leaf extra(.clk, .d(w[`C]), .q(y));
`else
  assign y = w[`C];
`endif
  assign z = w[1];
endmodule
