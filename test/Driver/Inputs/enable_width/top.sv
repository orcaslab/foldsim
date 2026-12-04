// A parameter (WIDE = 0, 1) that changes the type of a class's ports: the
// two lanes carry 8 bits, or 12 (one class, its ports at 12 bits, a value's
// narrower ones zero-extended; an array of one such element too); a tap reads an array of one or two of them
// (no one type holds both: a class apart at each value). With TOPPORT
// defined the top has a port of as many bits, which no one simulator's
// channel is at both values.
`ifndef WIDE
`define WIDE 0
`endif
localparam int B = `WIDE ? 12 : 8;
module Lane(input logic clk, input logic rst, input logic [B-1:0] d, output logic [B-1:0] q,
            output logic [B-1:0] w [1]);
  logic [B-1:0] r;
  always_ff @(posedge clk) if (rst) r <= 0; else r <= r + d + B'(1);
  assign q = r ^ d;
  assign w[0] = r;
endmodule
module Tap(input logic clk, input logic rst, input logic [B-1:0] v [`WIDE + 1], output logic [7:0] t);
  logic [7:0] r;
  always_ff @(posedge clk) if (rst) r <= 0; else r <= r + 8'(v[0]) + 8'(v[`WIDE]);
  assign t = r;
endmodule
module Top(input logic clk, input logic rst, input logic [7:0] x, output logic [7:0] y
`ifdef TOPPORT
  , output logic [B-1:0] extra
`endif
  );
  logic [B-1:0] a, b;
  logic [B-1:0] w0 [1], w1 [1];
  Lane l0(.clk, .rst, .d(B'(x)), .q(a), .w(w0));
  Lane l1(.clk, .rst, .d(a), .q(b), .w(w1));
  logic [B-1:0] tv [`WIDE + 1];
  logic [7:0] t;
  for (genvar i = 0; i <= `WIDE; i++) begin : g_tv
    assign tv[i] = i == 0 ? a : b;
  end
  Tap tap(.clk, .rst, .v(tv), .t);
  assign y = b[7:0] ^ 8'(b >> 4) ^ t ^ 8'(w0[0]) ^ 8'(w1[0] >> 2);
`ifdef TOPPORT
  assign extra = b;
`endif
endmodule
