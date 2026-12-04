// count_tail's chain with a reset and an observer: N leaves in a chain of
// late links (`N, 12 by default), y the second leaf's output (through Tap)
// plus a register of the chain's end (Sink). Overlapped (--modulo, copies of
// the leaf), the chain's end and Sink run in the next frame's first
// positions (slots past the frame): the first frame since the reset has no
// frame before, and none of its tail passes runs. In each leaf an
// accumulator of an event, which the target does not read.
`ifndef N
`define N 12
`endif
module Leaf(input logic clk, input logic rst, input logic [7:0] d, output logic [7:0] q);
  logic [7:0] r;
  always_ff @(posedge clk) r <= rst ? 8'd0 : d;
  assign q = d + r;
  logic [15:0] foldsim_obs_acc__big;
  always_ff @(posedge clk) foldsim_obs_acc__big <= foldsim_obs_acc__big + 16'(q[7] & ~d[0] & ~rst);
endmodule
module Tap(input logic [7:0] a, output logic [7:0] y);
  assign y = a ^ 8'h3c;
endmodule
module Sink(input logic clk, input logic rst, input logic [7:0] d, input logic [7:0] x,
            output logic [7:0] acc);
  always_ff @(posedge clk) acc <= rst ? 8'd0 : d ^ x;
endmodule
module Top(input logic clk, input logic rst, input logic [7:0] x, output logic [7:0] y);
  logic [7:0] c [`N + 1];
  logic [7:0] acc;
  assign c[0] = x;
  for (genvar i = 0; i < `N; i++) begin : g
    Leaf l(.clk, .rst, .d(c[i]), .q(c[i + 1]));
  end
  Sink sink(.clk, .rst, .d(c[`N]), .x(x), .acc(acc));
  logic [7:0] t;
  Tap tap(.a(c[2]), .y(t));
  assign y = t + acc;
endmodule
