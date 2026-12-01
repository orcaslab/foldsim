// The vmem leaves, each RAM read only when its input's logic says so (a read
// enable two and more logic levels deep in the leaf): a copy's
// virtual-memory issue is then logic, not a register.
module Leaf(input logic clk, input logic [7:0] d, output logic [7:0] q);
  logic [7:0] ram [16];
  logic [7:0] rd;
  wire re = (^d[3:0]) ^ (d[5] & d[6]) | (d[7] & ~d[4]);
  always_ff @(posedge clk) begin
    if (d[0]) ram[d[7:4]] <= d;
    if (re) rd <= ram[d[3:0]];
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
