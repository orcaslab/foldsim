// State snapshot (C10): a memory deep and wide enough that the fold's simulator keeps it in banks of its depth
// (16 words of 32 bits by N instances; N default 16).
`ifndef N
`define N 16
`endif
module Leaf(input logic clk, input logic rst, input logic [31:0] d, output logic [31:0] q);
  logic [31:0] s, t;
  logic [31:0] ram [0:15];
  always_ff @(posedge clk) begin
    s <= rst ? 32'd0 : s * 32'd5 + d;
    t <= rst ? 32'd0 : (t ^ s) + {d[15:0], d[31:16]};
    if (d[0]) ram[s[3:0]] <= t;
  end
  assign q = s ^ t ^ ram[d[7:4]];
endmodule
module Top(input logic clk, input logic rst, input logic [31:0] x, output logic [31:0] y);
  logic [31:0] c [`N:0];
  assign c[0] = x;
  for (genvar i = 0; i < `N; i++) begin : g
    Leaf l(.clk, .rst, .d(c[i]), .q(c[i + 1]));
  end
  assign y = c[`N];
endmodule
