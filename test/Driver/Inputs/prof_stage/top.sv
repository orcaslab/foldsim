// prof_late's chain of three leaves (late links, an accumulator and a
// high-water mark in each), and in the top a register whose next value is
// deep logic over the last leaf's late output: the top's model is a class of
// one instance that stage-levels stages too. Its observers: an accumulator
// of an event of that late input and a high-water mark of the register.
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
  logic [7:0] a, b, c, s, t;
  Leaf l0(.clk, .rst, .d(x), .q(a));
  Leaf l1(.clk, .rst, .d(a), .q(b));
  Leaf l2(.clk, .rst, .d(b), .q(c));
  always_ff @(posedge clk) begin
    s <= rst ? 8'd0 : ((s * 8'd13) + (c * 8'd29)) ^ ((t * 8'd7) + c);
    t <= rst ? 8'd0 : t + (c * 8'd3);
  end
  assign y = c ^ s;
  logic [15:0] foldsim_obs_acc__odd;
  logic [7:0] foldsim_obs_max__s;
  always_ff @(posedge clk) begin
    foldsim_obs_acc__odd <= foldsim_obs_acc__odd + 16'(c[0] & ~rst);
    if (s > foldsim_obs_max__s && !rst) foldsim_obs_max__s <= s;
  end
`ifdef DEEP_OBS
  // (An observer deeper than the target's logic: a high-water mark of the
  // next value of `s` times `t`, compared there -- what the build without
  // observers does not map: stage-levels-mapped maps the target alone.)
  logic [15:0] foldsim_obs_max__deep;
  wire [15:0] snext = 16'(((s * 8'd13) + (c * 8'd29)) ^ ((t * 8'd7) + c)) * {8'd0, t};
  always_ff @(posedge clk) if (snext > foldsim_obs_max__deep && !rst) foldsim_obs_max__deep <= snext;
`endif
endmodule
