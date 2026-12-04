// N leaves in a chain (`N, 8 by default) for paged register state, the
// leaf of Driver/Inputs/paged: its output depends on its input in the same
// cycle (late), through a register `r` and the registered read of a RAM of
// 16 rows; its other registers page: a 160-bit shift-xor written only when
// bit 1 of its input is set, a 13-bit sum and a byte mixing both. No reset:
// run with the registers and RAM rows zero at start
// (+verilator+rand+reset+0). The design a run-time instance count is
// checked against with the leaves' state paged (and their RAM virtual): the
// simulator of the chain at its longest, run at a count n, must match this
// target built at N = n.
`ifndef N
`define N 8
`endif
module Leaf(input logic clk, input logic [7:0] d, output logic [7:0] q);
  logic [7:0] ram [16];
  logic [7:0] rd, r, ob;
  logic [159:0] acc;
  logic [12:0] cnt;
  always_ff @(posedge clk) begin
    if (d[0]) ram[d[7:4]] <= d ^ cnt[7:0];
    rd <= ram[d[3:0]];
    r <= d ^ ob;
    if (d[1]) acc <= {acc[151:0], d ^ rd} ^ {8'b0, acc[159:8]};
    cnt <= cnt + {5'b0, d};
    ob <= acc[7:0] ^ acc[159:152] ^ acc[87:80] ^ cnt[12:5];
  end
  assign q = rd ^ d ^ r;
endmodule
module Top(input logic clk, input logic [7:0] x, output logic [7:0] y);
  logic [7:0] c [`N + 1];
  assign c[0] = x;
  for (genvar i = 0; i < `N; i++) begin : g
    Leaf l(.clk, .d(c[i]), .q(c[i + 1]));
  end
  assign y = c[`N];
endmodule
