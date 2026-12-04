// Three units and N leaves (`N, 8 by default), leaf i reading unit i mod 3
// and the units reading an output of leaf 0 (its input, through logic): the netlist's op
// order (foldsim-sort's) then takes the leaves grouped by the unit they
// read (g_0, g_3, g_6, g_1, ...), not in their generate index, so a run-time
// count of the leaves numbers them by name (the elaboration's order) to
// keep the leaves the design built with n of them has.
`ifndef N
`define N 8
`endif
module Unit(input logic clk, input logic [7:0] seed, input logic [7:0] in,
            output logic [7:0] out);
  always_ff @(posedge clk) out <= in ^ seed;
endmodule
module Leaf(input logic clk, input logic [7:0] d, input logic [7:0] e,
            output logic [7:0] q, output logic [7:0] p);
  always_ff @(posedge clk) q <= d + e;
  assign p = d ^ 8'h5a;
endmodule
module Top(input logic clk, input logic [7:0] x, output logic [7:0] y);
  logic [7:0] o [3];
  logic [7:0] q [`N];
  logic [7:0] p [`N];
  for (genvar i = 0; i < 3; i++) begin : u
    Unit m(.clk, .seed(8'(i * 37 + 1)), .in(p[0]), .out(o[i]));
  end
  for (genvar i = 0; i < `N; i++) begin : g
    Leaf l(.clk, .d(x), .e(o[i % 3]), .q(q[i]), .p(p[i]));
  end
  assign y = p[0] ^ q[`N-1];
endmodule
