// Driver/Inputs/linkpage's four units and readers in a ring (paged links) and a
// chain of `N leaves (counted) from the input whose last output is the
// readers' x: the leaves' positions lie in the frame with the units' and
// readers', and a count leaves some out.
`ifndef N
`define N 8
`endif
module Leaf(input logic clk, input logic rst, input logic [7:0] d, output logic [7:0] q);
  logic [7:0] r;
  always_ff @(posedge clk) r <= rst ? 8'h0 : d + 8'h3;
  assign q = r ^ d;
endmodule
module Unit(input logic clk, input logic rst, input logic [7:0] seed,
            input logic [31:0] in, output logic [31:0] out);
  always_ff @(posedge clk)
    if (rst) out <= {4{seed}};
    else out <= {out[30:0], out[31]} ^ in ^ {24'b0, seed};
endmodule
module Reader(input logic clk, input logic rst, input logic [7:0] x,
              input logic [31:0] d, output logic [31:0] q);
  always_ff @(posedge clk)
    if (rst) q <= 0;
    else q <= q + d + {24'b0, x};
endmodule
module Top(input logic clk, input logic rst, input logic [7:0] x, output logic [7:0] y);
  logic [7:0] c [`N + 1];
  assign c[0] = x;
  for (genvar i = 0; i < `N; i++) begin : l
    Leaf f(.clk, .rst, .d(c[i]), .q(c[i + 1]));
  end
  logic [3:0][31:0] o, q;
  for (genvar i = 0; i < 4; ++i) begin : g
    Unit u(.clk, .rst, .seed(8'(i * 37 + 1)), .in(q[(i + 1) % 4]), .out(o[i]));
    Reader r(.clk, .rst, .x(c[`N] ^ 8'(i)), .d(o[i]), .q(q[i]));
  end
  assign y = q[0][7:0] ^ q[1][15:8] ^ q[2][23:16] ^ q[3][31:24] ^ o[0][7:0];
endmodule
