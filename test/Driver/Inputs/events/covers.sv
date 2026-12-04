// FOLDSIM_PROFILE: a design with covers (`define COV) and without: built without --profile they are the same.
module Leaf (input logic clk, input logic rst, input logic [3:0] d, output logic [3:0] q);
  logic [3:0] s;
  always_ff @(posedge clk) begin
    s <= rst ? 4'd0 : s + d;
`ifdef COV
    if (!rst) c0: cover (s == 4'd3 && d[0]);
`endif
  end
`ifdef COV
  c1: cover property (@(posedge clk) disable iff (rst) s[1] && d[2]);
`endif
  assign q = s ^ d;
endmodule
module Top (input logic clk, input logic rst, input logic [3:0] d, output logic [3:0] q);
  logic [3:0] c [3];
  assign c[0] = d;
  for (genvar i = 0; i < 2; i++) begin : u
    Leaf l (.clk, .rst, .d(c[i]), .q(c[i + 1]));
  end
  assign q = c[2];
endmodule
