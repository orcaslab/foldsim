// Four units, each with two pipelines: a short one of two stages, the same at
// every L (fewer than three stages: the static fold leaves it registers), and
// a product followed by `L stages of delay. foldsim-collapse-pipelines numbers
// both; the static fold numbers only the second, as its fold 0.
`ifndef L
`define L 8
`endif
module Unit(input logic clk, input logic [15:0] a, input logic [15:0] b,
            output logic [15:0] p, output logic [15:0] q);
  logic [1:0][15:0] t;
  always_ff @(posedge clk) t <= {t[0], a ^ b};
  assign q = t[1];
  logic [`L - 1:0][15:0] s;
  always_ff @(posedge clk) s <= {s[`L - 2:0], 16'(a * b + (a >> 3))};
  assign p = s[`L - 1];
endmodule
module Top(input logic clk, input logic [15:0] x, output logic [15:0] y);
  logic [15:0] p [4], q [4];
  for (genvar i = 0; i < 4; i++) begin : g
    Unit u(.clk, .a(x + 16'(i)), .b(x ^ 16'(i * 77 + 5)), .p(p[i]), .q(q[i]));
  end
  logic [15:0] r;
  always_ff @(posedge clk) r <= (p[0] ^ p[1]) + (p[2] ^ p[3]) + (q[0] ^ q[3]);
  assign y = r;
endmodule
