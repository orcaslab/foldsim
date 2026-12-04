// count_two (a chain of `N leaves, then a chain of `M nodes) where a count's
// own logic brings an RTL module at some of its values only: the top's sum
// of the two chains' ends is a module of its own (Add8) from `HM nodes on,
// the same logic written in place below that. M moves a count that is
// nowhere none, so it is a count, not a generate flip: one simulator with a
// count input a model, checked against this target built at N = n and M = m.
`ifndef N
`define N 4
`endif
`ifndef M
`define M 3
`endif
`ifndef HM
`define HM 3
`endif
module Add8(input logic [7:0] a, input logic [7:0] b, output logic [7:0] o);
  assign o = a + b;
endmodule
module Leaf(input logic clk, input logic [7:0] d, output logic [7:0] q);
  logic [7:0] r;
  always_ff @(posedge clk) r <= d;
  assign q = d + r;
endmodule
module Node(input logic clk, input logic [7:0] d, output logic [7:0] q,
            output logic [7:0] p);
  logic [7:0] r;
  always_ff @(posedge clk) r <= d ^ 8'h5a;
  assign q = d ^ {r[3:0], r[7:4]};
  assign p = r;
endmodule
module Top(input logic clk, input logic [7:0] x, output logic [7:0] y,
           output logic [7:0] z);
  logic [7:0] c [`N + 1];
  logic [7:0] b [`M + 1];
  logic [7:0] p [`M];
  assign c[0] = x;
  for (genvar i = 0; i < `N; i++) begin : g
    Leaf l(.clk, .d(c[i]), .q(c[i + 1]));
  end
  assign b[0] = c[`N];
  for (genvar i = 0; i < `M; i++) begin : h
    Node n(.clk, .d(b[i]), .q(b[i + 1]), .p(p[i]));
  end
  assign y = b[`M];
  if (`M >= `HM) begin : g_am
    Add8 s(.a(c[`N]), .b(p[0]), .o(z));
  end else begin : g_ai
    assign z = c[`N] + p[0];
  end
endmodule
