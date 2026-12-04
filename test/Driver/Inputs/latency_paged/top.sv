// N leaves in a chain (`N, 4 by default), each a RAM of 16 rows read through
// a register (written at the row of its input's high nibble when bit 0 is
// set, read at the low nibble's) and a product behind `L registers of delay
// alone (8 by default): q = the delayed product ^ the read ^ the input; y is
// the last leaf's q. The design a run-time latency (and count) is checked
// against with the class's state paged off chip, whose virtual memory the
// copy takes as inputs added once its body is built.
`ifndef N
`define N 4
`endif
`ifndef L
`define L 8
`endif
module Leaf(input logic clk, input logic [7:0] d, output logic [7:0] q);
  logic [7:0] ram [16];
  logic [7:0] rd;
  logic [`L - 1:0][7:0] s;
  always_ff @(posedge clk) begin
    if (d[0]) ram[d[7:4]] <= d;
    rd <= ram[d[3:0]];
    s <= {s[`L - 2:0], 8'(d * 8'h1d + 8'h05)};
  end
  assign q = s[`L - 1] ^ rd ^ d;
endmodule
module Top(input logic clk, input logic [7:0] x, output logic [7:0] y);
  logic [7:0] c [`N + 1];
  assign c[0] = x;
  for (genvar i = 0; i < `N; i++) begin : g
    Leaf l(.clk, .d(c[i]), .q(c[i + 1]));
  end
  assign y = c[`N];
endmodule
