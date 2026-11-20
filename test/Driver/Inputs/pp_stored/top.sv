// A state-in-ram-pp class whose stored registers (narrow registers broken out of a large group: n, k, in the
// w1/w2 cycle) are written with a row register itself as their next value (n <= m) or their enable (if (g)). The
// rows' registers become placeholders and are erased; the stored registers' writes must take the placeholders,
// not the erased registers. Four leaves in a chain. No reset: run with the registers zero at start
// (+verilator+rand+reset+0). (11-20, VMEM3: c1b's second lms crash, the shape.)
module Leaf(input logic clk, input logic [7:0] d, output logic [7:0] q);
  logic [127:0] w1, w2;
  logic [7:0] n, m, k;
  logic g;
  always_ff @(posedge clk) begin
    m <= m + d;
    g <= g ^ d[0];
    if (w2[5]) n <= m;
    if (g) k <= w2[7:0] ^ k;
    w1 <= {w2[111:0], n, k};
    w2 <= w1 ^ {120'b0, d};
  end
  assign q = d ^ {7'b0, ^w2} ^ k ^ w2[127:120];
endmodule
module Top(input logic clk, input logic [7:0] x, output logic [7:0] y);
  logic [7:0] a, b, c;
  Leaf l0(.clk, .d(x), .q(a));
  Leaf l1(.clk, .d(a), .q(b));
  Leaf l2(.clk, .d(b), .q(c));
  Leaf l3(.clk, .d(c), .q(y));
endmodule
