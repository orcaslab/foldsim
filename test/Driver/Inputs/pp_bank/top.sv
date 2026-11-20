// A state-in-ram-pp class with a memory read combinationally whose read is banked (4,096 rows x the instances
// past the address fanout) and a register enabled by that read's data itself (a stored register: its enable is
// the read, a stage past its row). The bank's read replaces the read's data; the stored register's write must
// take the bank's. Four leaves in a chain (a late output each). No reset: run with
// the registers zero at start (+verilator+rand+reset+0). (11-20, VMEM2: c1b's lms crash, the shape.)
module Leaf(input logic clk, input logic [7:0] d, output logic [7:0] q);
  logic [31:0] m [0:63];
  logic f [0:4095];
  logic [5:0] a, w;
  logic [31:0] r;
  logic [95:0] acc;
  logic [7:0] ob;
  always_ff @(posedge clk) begin
    m[w] <= {acc[23:0], d};
    w <= w + 6'd5 ^ d[5:0];
    a <= a + {d[2:0], 3'b1};
    f[{w, d[5:0]}] <= d[7] ^ acc[3];
    if (f[{a, d[7:2]}]) r <= m[a ^ d[7:2]] ^ {acc[31:8], d};
    if (d[1]) acc <= {acc[87:0], d ^ ob} ^ {8'b0, acc[95:8]};
    ob <= r[31:24] ^ r[7:0] ^ acc[7:0];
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
