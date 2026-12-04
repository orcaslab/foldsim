// A run-time enable of two values beside a count and a run-time width
// (FOLDSCOUT_MULTISCHED). A chain of `N units (a count), each with fields of
// $clog2(W) and $clog2(W+1) bits (a width: a pointer that wraps modulo
// 2**LB, a popcount and a priority encoder over W request bits); then, at
// `B = 1, a buffer class whose output is a function of its input (late), or
// at B = 0 the top's own logic in its place. y is the last stage's result.
// Every register resets on rst.
`ifndef N
`define N 3
`endif
`ifndef W
`define W 6
`endif
`ifndef B
`define B 1
`endif
`define LB ((`W) > 1 ? $clog2(`W) : 1)
`define CB ($clog2((`W) + 1))
module Unit(input logic clk, input logic rst, input logic [7:0] d, output logic [7:0] q);
  logic [`W-1:0] req;
  logic [`LB-1:0] ptr, first;
  logic [`CB-1:0] cnt, total;
  always_comb begin
    cnt = '0;
    for (int i = 0; i < `W; i++) cnt += `CB'(req[i]);
    first = '0;
    for (int i = `W - 1; i >= 0; i--) if (req[i]) first = `LB'(i);
  end
  always_ff @(posedge clk) begin
    req <= rst ? '0 : `W'({req, d[0]} ^ {`W{d[1]}});
    ptr <= rst ? '0 : ptr + `LB'(d[3:2]);
    total <= rst ? '0 : total + cnt;
  end
  assign q = {4'(total), 4'(first)} ^ 8'(cnt) ^ {8'(ptr), 4'b0}[7:0] ^ d;
endmodule
module Buf(input logic clk, input logic rst, input logic [7:0] d, output logic [7:0] q);
  logic [7:0] r;
  always_ff @(posedge clk) if (rst) r <= 8'h3; else r <= r ^ d;
  assign q = r + d;
endmodule
module Top(input logic clk, input logic rst, input logic [7:0] x, output logic [7:0] y);
  logic [7:0] c [`N + 1];
  assign c[0] = x;
  for (genvar i = 0; i < `N; i++) begin : g
    Unit u(.clk, .rst, .d(c[i]), .q(c[i + 1]));
  end
  if (`B) begin : g_buf
    Buf b(.clk, .rst, .d(c[`N]), .q(y));
  end else begin : g_wire
    assign y = c[`N] ^ 8'h5a;
  end
endmodule
