// N leaves in a chain of late links, N a parameter of the design (`N, 4 by
// default), as Driver/Inputs/count_chain, with a reset and with observers
// written by hand: in each leaf an accumulator of an event and a high-water
// mark, in the top an accumulator. The design a profile under a run-time
// instance count is checked against: the simulator of the chain at its
// longest, run at a count n, must report the observers of this target built
// at N = n, and of no leaf past it.
`ifndef N
`define N 4
`endif
module Leaf(input logic clk, input logic rst, input logic [7:0] d, output logic [7:0] q);
  logic [7:0] r;
  always_ff @(posedge clk) r <= rst ? 8'd0 : d;
  assign q = d + r;
  logic [15:0] foldsim_obs_acc__big;
  logic [7:0] foldsim_obs_max__sum;
  always_ff @(posedge clk) begin
    foldsim_obs_acc__big <= foldsim_obs_acc__big + 16'(q[7] & ~d[0] & ~rst);
    if (q > foldsim_obs_max__sum && !rst) foldsim_obs_max__sum <= q;
  end
endmodule
module Top(input logic clk, input logic rst, input logic [7:0] x, output logic [7:0] y);
  logic [7:0] c [`N + 1];
  assign c[0] = x;
  for (genvar i = 0; i < `N; i++) begin : g
    Leaf l(.clk, .rst, .d(c[i]), .q(c[i + 1]));
  end
  assign y = c[`N];
  logic [15:0] foldsim_obs_acc__odd;
  always_ff @(posedge clk) foldsim_obs_acc__odd <= foldsim_obs_acc__odd + 16'(y[0] & ~rst);
endmodule
