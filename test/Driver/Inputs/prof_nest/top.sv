// `C cores in a chain (3 by default), each a chain of `N leaves (4 by
// default) and logic of its own, as Driver/Inputs/count_cores, with a reset
// and observers written by hand: in each leaf an accumulator and a
// high-water mark, in each core an accumulator of its own logic's event, in
// the top an accumulator. Nested run-time instance counts (--nest
// --runtime-counts Leaf:1,Core_model:1): the simulator built at the largest
// N and C, run at n leaves a core and c cores, must report the observers of
// this target built at N = n and C = c, and none of a leaf or core past them.
`ifndef N
`define N 4
`endif
`ifndef C
`define C 3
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
module Core(input logic clk, input logic rst, input logic [7:0] x, output logic [7:0] o);
  logic [7:0] c [`N + 1];
  logic [7:0] acc;
  assign c[0] = x;
  for (genvar i = 0; i < `N; i++) begin : g
    Leaf l(.clk, .rst, .d(c[i]), .q(c[i + 1]));
  end
  always_ff @(posedge clk) acc <= rst ? 8'd0 : c[`N] ^ x;
  assign o = acc + c[`N];
  logic [15:0] foldsim_obs_acc__odd;
  always_ff @(posedge clk) foldsim_obs_acc__odd <= foldsim_obs_acc__odd + 16'(o[0] & ~rst);
endmodule
module Top(input logic clk, input logic rst, input logic [7:0] x, output logic [7:0] y);
  logic [7:0] w [`C + 1];
  assign w[0] = x;
  for (genvar k = 0; k < `C; k++) begin : k
    Core core(.clk, .rst, .x(w[k]), .o(w[k + 1]));
  end
  assign y = w[`C];
  logic [15:0] foldsim_obs_acc__top;
  always_ff @(posedge clk) foldsim_obs_acc__top <= foldsim_obs_acc__top + 16'(y[1] & ~rst);
endmodule
