// Observers declared in generate blocks: the import joins the scope to the
// name by `.` (g_on.foldsim_obs_acc__ev, g_e[1].foldsim_obs_max__v), and the
// last component after the last `/` or `.` follows the name rule. With
// -DMISNAMED a register named like an observer but not by the rule.
module Leaf(input logic clk, input logic rst, input logic [7:0] d, output logic [7:0] q);
  logic [7:0] r;
  always_ff @(posedge clk) r <= rst ? 8'd0 : d;
  assign q = d + r;
  if (1) begin : g_on
    logic [9:0] foldsim_obs_acc__ev;
    always_ff @(posedge clk) foldsim_obs_acc__ev <= foldsim_obs_acc__ev + 10'(!rst & q[7] & ~d[0]);
  end
  for (genvar i = 0; i < 2; i++) begin : g_e
    logic [7:0] foldsim_obs_max__v;
    always_ff @(posedge clk) if (!rst && r[i] && q > foldsim_obs_max__v) foldsim_obs_max__v <= q;
  end
`ifdef MISNAMED
  logic [3:0] foldsim_obs_bad;
  always_ff @(posedge clk) foldsim_obs_bad <= foldsim_obs_bad + 4'(d[1]);
`endif
endmodule
module Top(input logic clk, input logic rst, input logic [7:0] x, output logic [7:0] y);
  logic [7:0] a, b;
  Leaf l0(.clk, .rst, .d(x), .q(a));
  Leaf l1(.clk, .rst, .d(a), .q(b));
  Leaf l2(.clk, .rst, .d(b), .q(y));
endmodule
