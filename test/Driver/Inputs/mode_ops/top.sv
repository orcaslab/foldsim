// A dataflow machine whose mode selects which operator chain runs in the
// same cycle (MODE = 0 .. `M - 1). `M chains one after another (classes
// OpA, OpB, OpC; `M = 2 or 3), each of `L stages of `W bits (an operator
// of `G rounds with `P words of state of its own). At MODE = m
// the stages of chain m give their result on the input of this cycle (a
// late output: the chain is one same-cycle path of `L operators); the
// stages of the other chains give their registers. The modes' late paths
// are disjoint: built on its own each mode's frame waits for one chain of
// `L; one schedule of the modes united waits for all `M chains.
`ifndef MODE
`define MODE 0
`endif
`ifndef M
`define M 2
`endif
`ifndef L
`define L 3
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
module OpA(input logic clk, input logic rst, input logic [`W - 1:0] d, output logic [`W - 1:0] q);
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
  if (`MODE == 0) begin : g_thru
    assign q = f;
  end else begin : g_reg
    assign q = r;
  end
endmodule
module OpB(input logic clk, input logic rst, input logic [`W - 1:0] d, output logic [`W - 1:0] q);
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
  if (`MODE == 1) begin : g_thru
    assign q = f;
  end else begin : g_reg
    assign q = r;
  end
endmodule
module OpC(input logic clk, input logic rst, input logic [`W - 1:0] d, output logic [`W - 1:0] q);
  logic [`W - 1:0] r;
  logic [`W - 1:0] f;
  always_comb begin
    f = d;
    for (int g = 0; g < `G; g++) f = ((f - r) + {r[`W - 3:0], r[`W - 1:`W - 2]}) + `W'(g);
  end
  logic [`P - 1:0][`W - 1:0] s;
  always_ff @(posedge clk)
    for (int p = 0; p < `P; p++)
      if (rst) s[p] <= `W'(p);
      else s[p] <= (s[p] + d) ^ {s[(p + `P - 1) % `P][`W - 2:0], r[`W - 1]};
  always_ff @(posedge clk) if (rst) r <= `W'h7; else r <= (f ^ `W'd12) ^ s[`P - 1];
  if (`MODE == 2) begin : g_thru
    assign q = f;
  end else begin : g_reg
    assign q = r;
  end
endmodule
module Top(input logic clk, input logic rst, input logic [7:0] x, output logic [7:0] y);
  logic [`W - 1:0] a [`L + 1];
  logic [`W - 1:0] b [`L + 1];
  logic [`W - 1:0] c [`L + 1];
  logic [`W - 1:0] xin, yout;
  always_ff @(posedge clk) if (rst) xin <= '0; else xin <= {xin[`W - 9:0], x} ^ `W'(xin >> 3);
  assign a[0] = xin;
  for (genvar i = 0; i < `L; i++) begin : g_a
    OpA st(.clk, .rst, .d(a[i]), .q(a[i + 1]));
  end
  assign b[0] = a[`L];
  for (genvar i = 0; i < `L; i++) begin : g_b
    OpB st(.clk, .rst, .d(b[i]), .q(b[i + 1]));
  end
  if (`M >= 3) begin : g_c3
    assign c[0] = b[`L];
    for (genvar i = 0; i < `L; i++) begin : g_c
      OpC st(.clk, .rst, .d(c[i]), .q(c[i + 1]));
    end
  end else begin : g_c2
    assign c[`L] = b[`L];
  end
  always_ff @(posedge clk) if (rst) yout <= '0; else yout <= c[`L];
  assign y = yout[7:0] ^ yout[`W - 1:`W - 8];
endmodule
