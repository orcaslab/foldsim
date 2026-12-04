// A generate flip beside a count: N leaves in a chain (a count: the last
// leaf's reader reads the last one kept), and BUF (0, 1) puts a buffer class
// after the chain or the top's own logic in its place. With TOPN, the top's
// own logic XORs a constant that follows N (the top's model then follows
// the count in its constants beside the flip).
`ifndef N
`define N 4
`endif
`ifndef BUF
`define BUF 1
`endif
module Leaf(input logic clk, input logic rst, input logic [7:0] d, output logic [7:0] q);
  logic [7:0] r;
  always_ff @(posedge clk) if (rst) r <= 0; else r <= d;
  assign q = d + r;
endmodule
module Buf(input logic clk, input logic rst, input logic [7:0] d, output logic [7:0] q);
  logic [7:0] r, s;
  always_ff @(posedge clk) if (rst) begin r <= 0; s <= 8'h3; end else begin r <= d; s <= s ^ r; end
  assign q = r + s;
endmodule
module Top(input logic clk, input logic rst, input logic [7:0] x, output logic [7:0] y);
  logic [7:0] c [`N + 1];
  assign c[0] = x;
  for (genvar i = 0; i < `N; i++) begin : g
    Leaf l(.clk, .rst, .d(c[i]), .q(c[i + 1]));
  end
  logic [7:0] yb;
  if (`BUF) begin : g_buf
    Buf b(.clk, .rst, .d(c[`N]), .q(yb));
  end else begin : g_wire
    assign yb = c[`N] ^ 8'h5a;
  end
`ifdef TOPN
  assign y = yb ^ 8'(`N * 5 + 1);
`else
  assign y = yb;
`endif
endmodule
