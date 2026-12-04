// FOLDSIM_PROFILE C9 under a run-time instance count: N leaves (`N, a define) in a chain, as Driver/Inputs/
// prof_count, with asserts instead of hand-written observers: built at N = 8 and run at a count n, the simulator
// reports the failures of the chain at N = n (Verilator's, --assert) and nothing of a leaf past n. PRINTS adds a
// print in each leaf (C9 c, under a run-time count).
`ifndef N
`define N 4
`endif
module Leaf(input logic clk, input logic rst, input logic [7:0] d, output logic [7:0] q);
  logic [7:0] r;
  always_ff @(posedge clk) begin
    r <= rst ? 8'd0 : d;
    if (!rst) a_lo: assert (q[2:0] != 3'd5);
  end
  assign q = d + r;
  a_hi: assert property (@(posedge clk) disable iff (rst) q[7:5] != 3'd6);
`ifdef PRINTS
  // (C9 c: a print in each leaf.)
  always_ff @(posedge clk) if (!rst && q[1:0] == 2'd0) $display("leaf q=%h d=%0d r=%b", q, d, r[2:0]);
`endif
endmodule
module Top(input logic clk, input logic rst, input logic [7:0] x, output logic [7:0] y);
  logic [7:0] c [`N + 1];
  assign c[0] = x;
  for (genvar i = 0; i < `N; i++) begin : g
    Leaf l(.clk, .rst, .d(c[i]), .q(c[i + 1]));
  end
  assign y = c[`N];
endmodule
