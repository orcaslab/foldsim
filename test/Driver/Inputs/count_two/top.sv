// Two models whose instance counts are parameters of the design: a chain of
// `N leaves (4 by default) from the input, then a chain of `M nodes (3 by
// default) from the last leaf. y is the last node's output; z adds the last
// leaf's to the first node's register. The first node, an instance of one
// counted model, reads the last leaf, which moves with the other's count;
// the top's model reads the ends of both. The design two run-time instance
// counts are checked against: the simulator built at the largest N and M,
// run at counts n and m, must match this target built at N = n and M = m.
`ifndef N
`define N 4
`endif
`ifndef M
`define M 3
`endif
module Leaf(input logic clk, input logic [7:0] d, output logic [7:0] q);
  logic [7:0] r;
  always_ff @(posedge clk) r <= d;
  assign q = d + r;
endmodule
module Node(input logic clk, input logic [7:0] d, output logic [7:0] q,
            output logic [7:0] p);
  logic [7:0] r;
  always_ff @(posedge clk) r <= d ^ 8'h5a;
  assign q = d ^ {r[3:0], r[7:4]};
  assign p = r;
endmodule
module Top(input logic clk, input logic [7:0] x, output logic [7:0] y,
           output logic [7:0] z);
  logic [7:0] c [`N + 1];
  logic [7:0] b [`M + 1];
  logic [7:0] p [`M];
  assign c[0] = x;
  for (genvar i = 0; i < `N; i++) begin : g
    Leaf l(.clk, .d(c[i]), .q(c[i + 1]));
  end
  assign b[0] = c[`N];
  for (genvar i = 0; i < `M; i++) begin : h
    Node n(.clk, .d(b[i]), .q(b[i + 1]), .p(p[i]));
  end
  assign y = b[`M];
  assign z = c[`N] + p[0];
endmodule
