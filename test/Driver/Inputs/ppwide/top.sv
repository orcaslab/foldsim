// A state-in-ram-pp class with wide inputs used in every pass (pp-pass enables): per leaf a 1,024-bit input bus that
// updates a 4,096-bit register spread over the rows, so that the input values a pass captures for the passes after
// it are wider than one pass enable's budget (512 register bits) and the pass's enable is copied. Four leaves in a
// chain. No reset: run with the registers zero at start (+verilator+rand+reset+0).
module Leaf(input logic clk, input logic [1023:0] d, output logic [1023:0] q);
  logic [4095:0] acc;
  always_ff @(posedge clk)
    if (d[1]) acc <= {acc[4094:0], acc[4095]} ^ {d, ~d, d ^ acc[1023:0], d};
  assign q = acc[1023:0] ^ acc[2047:1024] ^ acc[3071:2048] ^ acc[4095:3072] ^ d;
endmodule
module Top(input logic clk, input logic [7:0] x, output logic [7:0] y);
  logic [1023:0] a, b, c, e;
  Leaf l0(.clk, .d({128{x}}), .q(a));
  Leaf l1(.clk, .d(a), .q(b));
  Leaf l2(.clk, .d(b), .q(c));
  Leaf l3(.clk, .d(c), .q(e));
  assign y = e[7:0] ^ e[1023:1016];
endmodule
