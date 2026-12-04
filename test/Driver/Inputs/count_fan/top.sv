// N leaves that are not one chain of late links, N a parameter of the design
// (`N, 4 by default): each leaf registers its neighbour's registered output
// plus the input (an early link from leaf to leaf, so the leaves need not
// follow one another in the frame, and copies of the model evaluate several
// in one position), and gives a late output of the input. y is the last
// leaf's register; z adds the first leaf's late output to the last one's: a
// reader of the model's first instance, which stays, and of its last, which
// moves with the count. The design a run-time instance count is checked
// against, as count_chain.
`ifndef N
`define N 4
`endif
module Leaf(input logic clk, input logic [7:0] d, input logic [7:0] e,
            output logic [7:0] q, output logic [7:0] s);
  logic [7:0] r;
  always_ff @(posedge clk) r <= d + e;
  assign q = r;
  assign s = e ^ r;
endmodule
module Top(input logic clk, input logic [7:0] x, output logic [7:0] y,
           output logic [7:0] z);
  logic [7:0] c [`N + 1];
  logic [7:0] s [`N];
  assign c[0] = x;
  for (genvar i = 0; i < `N; i++) begin : g
    Leaf l(.clk, .d(c[i]), .e(x), .q(c[i + 1]), .s(s[i]));
  end
  assign y = c[`N];
  assign z = s[0] + s[`N - 1];
endmodule
