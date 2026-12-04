// A mix of parameters of three kinds, each of them independent of the others:
// a chain of `N units (a count), each a queue of `DEPTH entries (a size, any
// number from 3) behind `L registers of delay alone (a latency). A unit
// pushes its input on some of its bits and pops on others (and whenever it
// is full); its result is the head entry with its flags and its occupancy.
// A unit's input is the unit before's result (the first one's the design's
// input); y is the last unit's result, z the first one's. Every unit takes
// the design's input beside, and resets its queue on a pattern of it: the
// top has no logic of its own, at any N. With `BUF (0 by default), a buffer
// class stands between the last unit and y (a flip: a fourth kind). One
// simulator, built at the largest of each, must match this design
// elaborated at every combination.
`ifndef N
`define N 4
`endif
`ifndef DEPTH
`define DEPTH 8
`endif
`ifndef L
`define L 4
`endif
`ifndef BUF
`define BUF 0
`endif
module Unit #(parameter int DEPTH = `DEPTH, localparam int AW = $clog2(DEPTH))
  (input logic clk, input logic [7:0] x, input logic [7:0] d, output logic [7:0] q);
  logic [7:0] mem [DEPTH];
  logic [AW - 1:0] wp, rp;
  logic [AW:0] cnt;
  logic [`L - 1:0][7:0] s;
  wire rst = x[7:3] == 5'b11111;
  wire full = cnt == (AW + 1)'(DEPTH), empty = cnt == '0;
  wire push = (d[0] | d[5]) && !full;
  wire pop = ((d[1] & d[6]) | full) && !empty;
  always_ff @(posedge clk) begin
    if (push) mem[wp] <= d;
    if (rst) begin
      wp <= '0; rp <= '0; cnt <= '0;
    end else begin
      if (push) wp <= wp == AW'(DEPTH - 1) ? '0 : wp + 1'b1;
      if (pop) rp <= rp == AW'(DEPTH - 1) ? '0 : rp + 1'b1;
      cnt <= cnt + (AW + 1)'(push) - (AW + 1)'(pop);
    end
    s <= {s[`L - 2:0], (empty ? 8'h00 : mem[rp]) ^ {full, empty, 6'(cnt)}};
  end
  assign q = s[`L - 1];
endmodule
module Buf(input logic clk, input logic [7:0] x, input logic [7:0] d, output logic [7:0] q);
  logic [7:0] r, s;
  wire rst = x[7:3] == 5'b11111;
  always_ff @(posedge clk) if (rst) begin r <= 0; s <= 8'h3; end else begin r <= d; s <= s ^ r; end
  assign q = r + s;
endmodule
module Top(input logic clk, input logic [7:0] x, output logic [7:0] y,
           output logic [7:0] z);
  logic [7:0] c [`N + 1];
  assign c[0] = x;
  for (genvar i = 0; i < `N; i++) begin : g
    Unit u(.clk, .x, .d(c[i]), .q(c[i + 1]));
  end
  if (`BUF) begin : g_buf
    Buf b(.clk, .x, .d(c[`N]), .q(y));
  end else begin : g_wire
    assign y = c[`N];
  end
  assign z = c[1];
endmodule
