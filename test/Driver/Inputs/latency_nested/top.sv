// Two units, each a class holding a leaf class: a unit's own logic (its
// model, `Unit_model`, one instance in the netlist `Unit`, which itself has
// two) is a product followed by `L stages of delay alone.
`ifndef L
`define L 8
`endif
module Leaf(input logic clk, input logic [15:0] a, output logic [15:0] q);
  always_ff @(posedge clk) q <= a + 16'd3;
endmodule
module Unit(input logic clk, input logic [15:0] a, input logic [15:0] b,
            output logic [15:0] p);
  logic [`L - 1:0][15:0] s;
  logic [15:0] q;
  Leaf leaf(.clk, .a(a), .q(q));
  always_ff @(posedge clk) s <= {s[`L - 2:0], 16'(q * b + (a >> 3))};
  assign p = s[`L - 1];
endmodule
module Top(input logic clk, input logic [15:0] x, output logic [15:0] y);
  logic [15:0] p [2];
  for (genvar i = 0; i < 2; i++) begin : g
    Unit u(.clk, .a(x + 16'(i)), .b(x ^ 16'(i * 77 + 5)), .p(p[i]));
  end
  logic [15:0] r;
  always_ff @(posedge clk) r <= p[0] ^ p[1];
  assign y = r;
endmodule
