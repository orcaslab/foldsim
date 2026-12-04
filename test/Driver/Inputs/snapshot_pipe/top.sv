// State snapshot (C10) of folded pipelines: a class with a pipeline stalled by a signal that is no register
// (S layers), one whose stages are gated by a chain of valids under an enable register, and state around them.
`ifndef N
`define N 4
`endif
`ifndef S
`define S 5
`endif
module Stage(input logic clk, input logic rst, input logic [15:0] d, input logic go, input logic v,
             output logic [15:0] q);
  // Stalled by `go` (an input): each layer some logic of the one before.
  // (Its contents are used under its own valids only: what it holds at power-up is never seen.)
  logic [15:0] p [1:`S];
  logic [`S-1:0] pv;
  always_ff @(posedge clk) if (rst) pv <= '0; else if (go) pv <= {pv[`S-2:0], v};
  always_ff @(posedge clk) if (go) begin
    p[1] <= d * 16'd3 + 16'd1;
    for (int k = 2; k <= `S; k++) p[k] <= {p[k-1][6:0], p[k-1][15:7]} + 16'(k);
  end
  // Gated by its valids (each stage a register of its own), under an enable held in a register.
  logic en_r;
  logic [`S-1:0] vld;
  logic [15:0] g [0:`S];
  assign g[0] = d ^ 16'h5a5a;
  always_ff @(posedge clk) begin
    en_r <= go ^ d[0];
    if (rst) vld <= '0; else if (en_r) vld <= {vld[`S-2:0], v};
  end
  for (genvar k = 1; k <= `S; k++) begin : g_stage
    logic [15:0] r;
    always_ff @(posedge clk) if (en_r && (k == 1 ? v : vld[k-2])) r <= g[k-1] * 16'd5 + 16'(k);
    assign g[k] = r;
  end
  logic [15:0] acc;
  always_ff @(posedge clk) if (rst) acc <= '0; else acc <= acc + (pv[`S-1] ? p[`S] : 16'd0) + (vld[`S-1] ? g[`S] : 16'd0);
  assign q = acc ^ (pv[`S-1] ? p[`S] : 16'd0);
endmodule
module Top(input logic clk, input logic rst, input logic [15:0] x, input logic go, input logic v,
           output logic [15:0] y);
  logic [15:0] c [0:`N];
  assign c[0] = x;
  for (genvar i = 0; i < `N; i++) begin : g_st
    Stage u(.clk, .rst, .d(c[i]), .go(go ^ c[i][3]), .v(v ^ c[i][5]), .q(c[i+1]));
  end
  assign y = c[`N];
endmodule
