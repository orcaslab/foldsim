// `C cores in a chain (2 by default), each a chain of `N leaves (8 by
// default) and a register of its own; the leaf of Driver/Inputs/count_paged
// (a RAM of 16 rows read through a register, a 160-bit shift, a sum and a
// byte that page, a late output). Nested: the leaves are children of the
// cores. The design nested run-time instance counts are checked against
// with the leaves' RAM virtual (rings, page engines) and their state paged
// off chip: the simulator built at the largest N and C, run at n leaves a
// core and c cores, must match this target built at N = n and C = c. No
// reset: run with the registers and RAM rows zero at start
// (+verilator+rand+reset+0).
`ifndef N
`define N 8
`endif
`ifndef C
`define C 2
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
module Core(input logic clk, input logic [7:0] x, output logic [7:0] o);
  logic [7:0] c [`N + 1];
  logic [7:0] acc;
  assign c[0] = x;
  for (genvar i = 0; i < `N; i++) begin : g
    Leaf l(.clk, .d(c[i]), .q(c[i + 1]));
  end
  always_ff @(posedge clk) acc <= c[`N] ^ x;
  assign o = acc + c[`N];
endmodule
module Top(input logic clk, input logic [7:0] x, output logic [7:0] y);
  logic [7:0] w [`C + 1];
  assign w[0] = x;
  for (genvar k = 0; k < `C; k++) begin : k
    Core core(.clk, .x(w[k]), .o(w[k + 1]));
  end
  assign y = w[`C];
endmodule
