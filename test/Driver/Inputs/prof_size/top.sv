// Three leaves in a chain, each with a counter that wraps at `DEPTH (a power
// of two, 16 by default: its bits and its compare constant follow DEPTH), and
// observers written by hand whose events depend on it: an accumulator of the
// wraps and the high-water mark of a sum. The design a profile under a
// run-time size is checked against: one simulator for a range of DEPTH, run
// at a depth d, must report the observers of this target built at DEPTH = d.
`ifndef DEPTH
`define DEPTH 16
`endif
module Leaf #(parameter int DEPTH = `DEPTH, localparam int AW = $clog2(DEPTH))
  (input logic clk, input logic rst, input logic [7:0] d, output logic [7:0] q);
  logic [7:0] r;
  logic [AW:0] cnt;
  wire wrap = cnt == (AW + 1)'(DEPTH - 1);
  always_ff @(posedge clk) begin
    r <= rst ? 8'd0 : d;
    cnt <= rst || wrap ? '0 : cnt + (AW + 1)'(d[0]);
  end
  assign q = d + r + 8'(cnt);
  logic [15:0] foldsim_obs_acc__wraps;
  logic [7:0] foldsim_obs_max__sum;
  always_ff @(posedge clk) begin
    foldsim_obs_acc__wraps <= foldsim_obs_acc__wraps + 16'(wrap & ~rst);
    if (q > foldsim_obs_max__sum && !rst) foldsim_obs_max__sum <= q;
  end
endmodule
module Top(input logic clk, input logic rst, input logic [7:0] x, output logic [7:0] y);
  logic [7:0] a, b;
  Leaf l0(.clk, .rst, .d(x), .q(a));
  Leaf l1(.clk, .rst, .d(a), .q(b));
  Leaf l2(.clk, .rst, .d(b), .q(y));
  logic [15:0] foldsim_obs_acc__odd;
  always_ff @(posedge clk) foldsim_obs_acc__odd <= foldsim_obs_acc__odd + 16'(y[0] & ~rst);
endmodule
