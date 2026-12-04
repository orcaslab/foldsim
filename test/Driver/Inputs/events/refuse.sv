// FOLDSIM_PROFILE C1: covers that are not one value a target cycle, refused by name (`define SHAPE picks one).
module Leaf (input logic clk, input logic rst, input logic v, input logic r, output logic q);
  logic s;
`ifndef ASYNC
  always_ff @(posedge clk) s <= v;
`endif
`ifdef SEQ
  seq: cover property (@(posedge clk) v ##1 r);
`elsif NEG
  neg: cover property (@(negedge clk) v);
`elsif ASYNC
  always_ff @(posedge clk or posedge rst) if (rst) s <= 0; else begin s <= v; arst: cover (v && r); end
`endif
  assign q = s;
endmodule
module Top (input logic clk, input logic rst, input logic [1:0] v, input logic [1:0] r, output logic [1:0] q);
  Leaf a (.clk, .rst, .v(v[0]), .r(r[0]), .q(q[0]));
  Leaf b (.clk, .rst, .v(v[1]), .r(r[1]), .q(q[1]));
endmodule
