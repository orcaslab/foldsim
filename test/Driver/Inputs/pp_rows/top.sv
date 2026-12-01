// A state-in-ram-pp class whose state is eight registers of 96 bits, each
// written from itself and the input under an input bit: with FOLDSIM_PP_ROWS=balanced and eight rows,
// each register its own row, so a column holds eight rows (its pick a select
// of eight words). Four leaves in a chain (a late output each). No reset: run
// with the registers zero at start (+verilator+rand+reset+0).
module Leaf(input logic clk, input logic [7:0] d, output logic [7:0] q);
  logic [95:0] r0, r1, r2, r3, r4, r5, r6, r7;
  logic [7:0] ob;
  always_ff @(posedge clk) begin
    if (d[0]) r0 <= {r0[87:0], d ^ r0[95:88]} ^ {88'b0, 8'd0};
    if (d[1]) r1 <= {r1[87:0], d ^ r1[95:88]} ^ {88'b0, 8'd1};
    if (d[2]) r2 <= {r2[87:0], d ^ r2[95:88]} ^ {88'b0, 8'd2};
    if (d[3]) r3 <= {r3[87:0], d ^ r3[95:88]} ^ {88'b0, 8'd3};
    if (d[4]) r4 <= {r4[87:0], d ^ r4[95:88]} ^ {88'b0, 8'd4};
    if (d[5]) r5 <= {r5[87:0], d ^ r5[95:88]} ^ {88'b0, 8'd5};
    if (d[6]) r6 <= {r6[87:0], d ^ r6[95:88]} ^ {88'b0, 8'd6};
    if (d[7]) r7 <= {r7[87:0], d ^ r7[95:88]} ^ {88'b0, 8'd7};
    ob <= r0[7:0] ^ r1[15:8] ^ r2[23:16] ^ r3[31:24] ^ r4[39:32] ^ r5[47:40] ^ r6[55:48] ^ r7[95:88];
  end
  assign q = d ^ ob;
endmodule
module Top(input logic clk, input logic [7:0] x, output logic [7:0] y);
  logic [7:0] a, b, c;
  Leaf l0(.clk, .d(x), .q(a));
  Leaf l1(.clk, .d(a), .q(b));
  Leaf l2(.clk, .d(b), .q(c));
  Leaf l3(.clk, .d(c), .q(y));
endmodule
