// Four units, each a pipeline of `L stages (6 by default) that adds one at
// every stage: the function it computes depends on L, so the design at
// another L is not this one with stages of delay (foldscout refuses it).
`ifndef L
`define L 6
`endif
module Unit(input logic clk, input logic [15:0] a, output logic [15:0] p);
  logic [`L - 1:0][15:0] s;
  always_ff @(posedge clk) begin
    s[0] <= a;
    for (int i = 1; i < `L; i++) s[i] <= s[i - 1] + 16'd1;
  end
  assign p = s[`L - 1];
endmodule
module Top(input logic clk, input logic [15:0] x, output logic [15:0] y);
  logic [15:0] p [4];
  for (genvar i = 0; i < 4; i++) begin : g
    Unit u(.clk, .a(x + 16'(i)), .p(p[i]));
  end
  logic [15:0] r;
  always_ff @(posedge clk) r <= (p[0] ^ p[1]) + (p[2] ^ p[3]);
  assign y = r;
endmodule
