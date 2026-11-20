// (top_m.sv: as top.sv, but q2 reads the RAM: the second ready pass reads it;
// static-vmem-ready-levels.)
// Two leaves, each with two late outputs that read no memory (q1, q2: the
// inputs mixed with a register, combinationally) and crossed: each leaf needs
// the other's late output before its own state pass, so the class has a
// ready pass. The RAM's read register feeds the register s alone.
module Leaf(input logic clk, input logic [7:0] d1, input logic [7:0] d2,
            output logic [7:0] q1, output logic [7:0] q2);
  logic [7:0] ram [16];
  logic [7:0] rd, s;
  always_ff @(posedge clk) begin
    if (d1[0]) ram[d1[7:4]] <= d2;
    rd <= ram[d2[3:0]];
    s <= s + rd + d1;
  end
  assign q1 = s ^ d1;
  assign q2 = rd + d2;   // (top_m: a late output reads the RAM)
endmodule
module Top(input logic clk, input logic [7:0] x, output logic [7:0] y);
  logic [7:0] a1, a2, b1, b2;
  Leaf l0(.clk, .d1(x), .d2(b2), .q1(a1), .q2(a2));
  Leaf l1(.clk, .d1(a1), .d2(x ^ 8'h5a), .q1(b1), .q2(b2));
  assign y = b1 ^ a2;
endmodule
