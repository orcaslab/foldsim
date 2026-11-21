// ppwide, smaller (top_s): a 256-bit input bus into a 1,024-bit register over the rows; streamed from HBM its rows are
// a few virtual memories whose write registers (data and masks) take more than 512 bits, so their resets are copies
// of the write valid (state-in-ram-pp, X64 11-20). Four leaves in a chain. No reset: run with the registers zero at
// start (+verilator+rand+reset+0).
module Leaf(input logic clk, input logic [255:0] d, output logic [255:0] q);
  logic [1023:0] acc;
  always_ff @(posedge clk)
    if (d[1]) acc <= {acc[1022:0], acc[1023]} ^ {d, ~d, d ^ acc[255:0], d};
  assign q = acc[255:0] ^ acc[511:256] ^ acc[767:512] ^ acc[1023:768] ^ d;
endmodule
module Top(input logic clk, input logic [7:0] x, output logic [7:0] y);
  logic [255:0] a, b, c, e;
  Leaf l0(.clk, .d({32{x}}), .q(a));
  Leaf l1(.clk, .d(a), .q(b));
  Leaf l2(.clk, .d(b), .q(c));
  Leaf l3(.clk, .d(c), .q(e));
  assign y = e[7:0] ^ e[255:248];
endmodule
