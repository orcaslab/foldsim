// Driver/Inputs/size_vmem with the kernel's reset: four leaves in a chain,
// each with a RAM of `DEPTH rows (16 by default) read through a register; a
// leaf writes its input at the row of its high bits when bit 0 is set and
// the target is out of reset, and reads the row of its low bits. Its RAM
// kept outside the simulator (--virtual-memories), a run-time size of it
// (--runtime-sizes): the design shell-config.test switches a configuration
// of beside a virtual memory. What a run computes is defined from the
// reset and the RAM's image (all zero, as the host restores it): the read
// register holds a row of the image after a reset cycle, and nothing is
// written before the reset ends (in Driver/Inputs/size_vmem the read
// register's value before its first edge reaches the RAM).
`ifndef DEPTH
`define DEPTH 16
`endif
module Leaf #(parameter int DEPTH = `DEPTH, localparam int AW = $clog2(DEPTH))
  (input logic clk, input logic rst, input logic [7:0] d, output logic [7:0] q);
  logic [7:0] ram [DEPTH];
  logic [7:0] rd;
  always_ff @(posedge clk) begin
    if (d[0] && !rst) ram[d[4 +: AW]] <= d;
    rd <= ram[d[AW - 1:0]];
  end
  assign q = rd ^ d;
endmodule
module Top(input logic clk, input logic rst, input logic [7:0] x, output logic [7:0] y);
  logic [7:0] a, b, c;
  Leaf l0(.clk, .rst, .d(x), .q(a));
  Leaf l1(.clk, .rst, .d(a), .q(b));
  Leaf l2(.clk, .rst, .d(b), .q(c));
  Leaf l3(.clk, .rst, .d(c), .q(y));
endmodule
