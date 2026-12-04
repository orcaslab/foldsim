// N leaves in a chain of late links (`N, 12 by default), as count_chain, but
// the output does not wait for the chain: y adds the second leaf's output,
// through a model of its own (Tap), to a register of the chain's end kept
// in another (Sink). The frame then need not hold the whole chain after
// y's token leaves: with overlapped frames (--modulo) and copies of the
// leaf, the chain's end and the register of it run in the next frame's
// first positions (slots past the frame). The design a run-time instance
// count is checked against with such a schedule: the simulator of the chain
// at its longest, run at a count n >= 2, must match this target built at
// N = n.
`ifndef N
`define N 12
`endif
module Leaf(input logic clk, input logic [7:0] d, output logic [7:0] q);
  logic [7:0] r;
  always_ff @(posedge clk) r <= d;
  assign q = d + r;
endmodule
module Tap(input logic [7:0] a, output logic [7:0] y);
  assign y = a ^ 8'h3c;
endmodule
module Sink(input logic clk, input logic [7:0] d, input logic [7:0] x,
            output logic [7:0] acc);
  always_ff @(posedge clk) acc <= d ^ x;
endmodule
module Top(input logic clk, input logic [7:0] x, output logic [7:0] y);
  logic [7:0] c [`N + 1];
  logic [7:0] acc;
  assign c[0] = x;
  for (genvar i = 0; i < `N; i++) begin : g
    Leaf l(.clk, .d(c[i]), .q(c[i + 1]));
  end
  Sink sink(.clk, .d(c[`N]), .x(x), .acc(acc));
  logic [7:0] t;
  Tap tap(.a(c[2]), .y(t));
  assign y = t + acc;
endmodule
