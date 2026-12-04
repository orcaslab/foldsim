// A sized class (Mid: a counter that wraps at `DEPTH, a power of two, 16 by
// default) holding two instances of another class (Sub), with a counter as
// designers leave them: Mid's `subs` sums an event output of each Sub that
// nothing else reads. Lifted (--lift-counters), it is an observer of Mid's
// model that reads its Subs' outputs: ports of Mid's model that the build
// without --profile does not have. The design the build's check under a
// run-time size is checked with.
`ifndef DEPTH
`define DEPTH 16
`endif
module Sub(input logic clk, input logic rst, input logic [7:0] d, output logic [7:0] q,
           output logic ev);
  logic [7:0] r;
  always_ff @(posedge clk) r <= rst ? 8'd0 : r + d;
  assign q = r ^ d;
  assign ev = r[7] & d[0];
endmodule
module Mid #(parameter int DEPTH = `DEPTH, localparam int AW = $clog2(DEPTH))
  (input logic clk, input logic rst, input logic [7:0] d, output logic [7:0] q);
  logic [AW:0] cnt;
  logic [7:0] a;
  logic [1:0] e;
  logic [11:0] subs;
  wire wrap = cnt == (AW + 1)'(DEPTH - 1);
  always_ff @(posedge clk) cnt <= rst || wrap ? '0 : cnt + (AW + 1)'(d[0]);
  Sub s0(.clk, .rst, .d(d), .q(a), .ev(e[0]));
  Sub s1(.clk, .rst, .d(a + 8'(cnt)), .q(q), .ev(e[1]));
  always_ff @(posedge clk)
    if (rst) subs <= '0;
    else subs <= subs + 12'(e[0]) + 12'(e[1]);
endmodule
module Top(input logic clk, input logic rst, input logic [7:0] x, output logic [7:0] y);
  logic [7:0] a;
  Mid m0(.clk, .rst, .d(x), .q(a));
  Mid m1(.clk, .rst, .d(a), .q(y));
endmodule
