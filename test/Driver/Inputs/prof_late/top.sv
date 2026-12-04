// Three leaves in a chain of late links (each leaf's output depends on its
// input in the same cycle), with observers written by hand: in each leaf an
// accumulator of an event and a high-water mark, and an accumulator in the
// top. The target reads none of them.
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
  logic [7:0] a, b;
  Leaf l0(.clk, .rst, .d(x), .q(a));
  Leaf l1(.clk, .rst, .d(a), .q(b));
  Leaf l2(.clk, .rst, .d(b), .q(y));
  logic [15:0] foldsim_obs_acc__odd;
  always_ff @(posedge clk) foldsim_obs_acc__odd <= foldsim_obs_acc__odd + 16'(y[0] & ~rst);
endmodule
