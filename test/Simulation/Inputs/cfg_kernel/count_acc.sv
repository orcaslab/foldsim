// A chain of `N leaves (4 by default) as count_chain's, but each keeps an
// accumulator that only the reset clears: the input's idle cycles before a
// run leave it as it was, so a leaf's state at a run's start is the reset's
// and nothing else. The design the target's reset is checked against
// between configurations (shell-config.test): a row of instances that ran
// under the previous configuration holds its sums, which a run at the next
// one must not see.
`ifndef N
`define N 4
`endif
module Leaf(input logic clk, input logic rst, input logic [7:0] d, output logic [7:0] q);
  logic [7:0] r;
  always_ff @(posedge clk)
    if (rst)
      r <= '0;
    else
      r <= r + d;
  assign q = d ^ r;
endmodule
module Top(input logic clk, input logic rst, input logic [7:0] x, output logic [7:0] y);
  logic [7:0] c [`N + 1];
  assign c[0] = x;
  for (genvar i = 0; i < `N; i++) begin : g
    Leaf l(.clk, .rst, .d(c[i]), .q(c[i + 1]));
  end
  assign y = c[`N];
endmodule
