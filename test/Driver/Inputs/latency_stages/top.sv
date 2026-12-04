// latency_pipe with each stage of delay a register of its own (a generate
// loop of stages): four units, each a product followed by `L - 1 registers
// of delay (8 stages by default).
`ifndef L
`define L 8
`endif
module Unit(input logic clk, input logic [15:0] a, input logic [15:0] b,
            output logic [15:0] p);
  logic [15:0] s [`L];
  always_ff @(posedge clk) s[0] <= 16'(a * b + (a >> 3));
  for (genvar i = 1; i < `L; i++) begin : st
    always_ff @(posedge clk) s[i] <= s[i - 1];
  end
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
