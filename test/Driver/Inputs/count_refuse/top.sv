// Chains of `N leaves (4 by default) that a run-time instance count does not
// take, one a macro (static-runtime-counts.test: each refused by name):
//   BACK     each leaf also reads the next leaf's register: a later one,
//            which a count may leave out;
//   IDS      each leaf has its place as a constant input and gives it as an
//            output, a constant of each instance, and y is the last leaf's;
//   READERS  two readers (a model of two instances), one reading the last
//            leaf: taken, also with copies of the leaves (the one reader
//            moving takes its own source by the count);
//   READERS2 both readers read the last leaf: taken without copies of the
//            leaves, refused with them.
`ifndef N
`define N 4
`endif
module Leaf(input logic clk, input logic [7:0] d, input logic [7:0] b,
            input logic [7:0] id,
            output logic [7:0] q, output logic [7:0] me, output logic [7:0] p);
  logic [7:0] r;
  always_ff @(posedge clk) r <= d ^ b;
  assign q = d + r;
  assign me = id;
  assign p = r;
endmodule
module Reader(input logic clk, input logic [7:0] d, output logic [7:0] q);
  logic [7:0] r;
  always_ff @(posedge clk) r <= d;
  assign q = r;
endmodule
module Top(input logic clk, input logic [7:0] x, output logic [7:0] y);
  logic [7:0] c [`N + 1];
  logic [7:0] me [`N];
  logic [7:0] p [`N + 1];
  assign c[0] = x;
  assign p[`N] = 8'd0;
  for (genvar i = 0; i < `N; i++) begin : g
`ifdef BACK
    Leaf l(.clk, .d(c[i]), .b(p[i + 1]), .id(8'(i)), .q(c[i + 1]), .me(me[i]), .p(p[i]));
`else
    Leaf l(.clk, .d(c[i]), .b(8'd0), .id(8'(i)), .q(c[i + 1]), .me(me[i]), .p(p[i]));
`endif
  end
`ifdef IDS
  assign y = c[`N] ^ me[`N - 1];
`elsif READERS
  logic [7:0] t [2];
  for (genvar j = 0; j < 2; j++) begin : r
    Reader rd(.clk, .d(c[`N] + 8'(j)), .q(t[j]));
  end
  assign y = t[0] ^ t[1];
`elsif READERS2
  logic [7:0] t [2];
  for (genvar j = 0; j < 2; j++) begin : r
    Reader rd(.clk, .d(c[`N]), .q(t[j]));
  end
  assign y = t[0] + t[1];
`else
  assign y = c[`N];
`endif
endmodule
