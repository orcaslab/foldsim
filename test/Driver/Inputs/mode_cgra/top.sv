// A CGRA-like row of processing-element tiles whose configuration selects
// the length of the same-cycle route through the row (MODE = 0, 1, 2). A
// tile holds an accumulator of `W bits, an ALU of `G rounds and `P words of
// state of its own behind them (logic that is not on its links); `N tiles in a row,
// the even ones of class PeA, the odd ones of class PeB, each reading the
// tile before. A tile's output is either its register (the route ends in
// the tile) or its ALU's result on the input of this cycle (the route goes
// on through the tile, a late output):
//   MODE 0: every tile registered               (no same-cycle route),
//   MODE 1: PeA through, PeB registered         (routes of one hop),
//   MODE 2: every tile through                  (one route of `N hops).
// With -DUNI every tile is of the one class PeA (MODE = 0, 1: no route, or
// one route of `N hops).
// The modes nest: a longer mode's route holds every shorter mode's. Built
// on its own each mode's frame waits for its own route; one schedule of the
// modes united waits for the longest at every mode.
`ifndef MODE
`define MODE 2
`endif
`ifndef N
`define N 4
`endif
`ifndef W
`define W 16
`endif
`ifndef G
`define G 1
`endif
`ifndef P
`define P 1
`endif
module PeA(input logic clk, input logic rst, input logic [`W - 1:0] d, output logic [`W - 1:0] q);
  logic [`W - 1:0] r;
  logic [`W - 1:0] f;
  always_comb begin
    f = d;
    for (int g = 0; g < `G; g++) f = ((f + r) ^ {r[`W - 4:0], r[`W - 1:`W - 3]}) + `W'(g);
  end
  logic [`P - 1:0][`W - 1:0] s;
  always_ff @(posedge clk)
    for (int p = 0; p < `P; p++)
      if (rst) s[p] <= `W'(p);
      else s[p] <= (s[p] + d) ^ {s[(p + `P - 1) % `P][`W - 2:0], r[`W - 1]};
  always_ff @(posedge clk) if (rst) r <= `W'h3; else r <= (f + `W'd5) ^ s[`P - 1];
  if (`MODE >= 1) begin : g_thru
    assign q = f;
  end else begin : g_reg
    assign q = r;
  end
endmodule
module PeB(input logic clk, input logic rst, input logic [`W - 1:0] d, output logic [`W - 1:0] q);
  logic [`W - 1:0] r;
  logic [`W - 1:0] f;
  always_comb begin
    f = d;
    for (int g = 0; g < `G; g++) f = ((f ^ r) - {r[`W - 6:0], r[`W - 1:`W - 5]}) + `W'(g);
  end
  logic [`P - 1:0][`W - 1:0] s;
  always_ff @(posedge clk)
    for (int p = 0; p < `P; p++)
      if (rst) s[p] <= `W'(p);
      else s[p] <= (s[p] + d) ^ {s[(p + `P - 1) % `P][`W - 2:0], r[`W - 1]};
  always_ff @(posedge clk) if (rst) r <= `W'h11; else r <= (f ^ `W'd9) ^ s[`P - 1];
  if (`MODE >= 2) begin : g_thru
    assign q = f;
  end else begin : g_reg
    assign q = r;
  end
endmodule
module Top(input logic clk, input logic rst, input logic [7:0] x, output logic [7:0] y);
  logic [`W - 1:0] t [`N + 1];
  logic [`W - 1:0] xin, yout;
  always_ff @(posedge clk) if (rst) xin <= '0; else xin <= {xin[`W - 9:0], x} ^ `W'(xin >> 3);
  assign t[0] = xin;
  for (genvar i = 0; i < `N; i++) begin : g_t
`ifdef UNI
    if (1) begin : g_a
`else
    if (i % 2 == 0) begin : g_a
`endif
      PeA pe(.clk, .rst, .d(t[i]), .q(t[i + 1]));
    end else begin : g_b
      PeB pe(.clk, .rst, .d(t[i]), .q(t[i + 1]));
    end
  end
  always_ff @(posedge clk) if (rst) yout <= '0; else yout <= t[`N];
  assign y = yout[7:0] ^ yout[`W - 1:`W - 8];
endmodule
