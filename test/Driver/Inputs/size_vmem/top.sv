// Four leaves in a chain, each with a RAM of `DEPTH rows (a power of two, 16
// by default) read through a register, as Inputs/vmem with the rows a
// parameter: a leaf writes its input at the row of its high bits when bit 0
// is set, and reads the row of its low bits. The design a run-time size of a
// virtual memory is checked against: with the RAM kept outside the simulator
// (--virtual-memories), a smaller depth uses the first rows of each
// instance's region, and the controller is the largest depth's.
`ifndef DEPTH
`define DEPTH 16
`endif
module Leaf #(parameter int DEPTH = `DEPTH, localparam int AW = $clog2(DEPTH))
  (input logic clk, input logic [7:0] d, output logic [7:0] q);
  logic [7:0] ram [DEPTH];
  logic [7:0] rd;
  always_ff @(posedge clk) begin
    if (d[0]) ram[d[4 +: AW]] <= d;
    rd <= ram[d[AW - 1:0]];
  end
  assign q = rd ^ d;
endmodule
module Top(input logic clk, input logic [7:0] x, output logic [7:0] y);
  logic [7:0] a, b, c;
  Leaf l0(.clk, .d(x), .q(a));
  Leaf l1(.clk, .d(a), .q(b));
  Leaf l2(.clk, .d(b), .q(c));
  Leaf l3(.clk, .d(c), .q(y));
endmodule
