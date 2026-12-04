// Four units, each a product followed by registers of delay alone: a
// pipeline of `L stages (8 by default), L a parameter of the design. The
// design a run-time latency is checked against: the simulator of the units
// at their longest, run at a latency l, must match this target built at
// L = l.
`ifndef L
`define L 8
`endif
module Unit(input logic clk, input logic [15:0] a, input logic [15:0] b,
            output logic [15:0] p);
  logic [`L - 1:0][15:0] s;
  always_ff @(posedge clk) s <= {s[`L - 2:0], 16'(a * b + (a >> 3))};
  assign p = s[`L - 1];
endmodule
module Top(input logic clk, input logic [15:0] x, output logic [15:0] y);
  logic [15:0] p [4];
  for (genvar i = 0; i < 4; i++) begin : g
    Unit u(.clk, .a(x + 16'(i)), .b(x ^ 16'(i * 77 + 5)), .p(p[i]));
  end
  logic [15:0] r;
  always_ff @(posedge clk) r <= (p[0] ^ p[1]) + (p[2] ^ p[3]);
  assign y = r;
endmodule
