// Four FIFOs of `DEPTH entries, a power of two (16 by default): the pointers
// wrap by overflow, an occupancy counter is compared against DEPTH (full) and
// DEPTH - 1 (almost full). The design a run-time size is checked against: one
// simulator for a range of DEPTH, run at a depth d, must match this target
// built at DEPTH = d. What follows DEPTH in the elaborated Fifo: the pointers'
// and the counter's bits, the memory's rows, and the two compare constants.
// (At a depth that is not a power of two the pointers still wrap by overflow
// and run past the memory's rows: undefined, and not a design to compare.)
`ifndef DEPTH
`define DEPTH 16
`endif
module Fifo #(parameter int DEPTH = `DEPTH, localparam int AW = $clog2(DEPTH))
  (input logic clk, input logic rst, input logic push, input logic pop,
   input logic [7:0] din, output logic [7:0] dout, output logic full,
   output logic empty, output logic almost);
  logic [7:0] mem [DEPTH];
  logic [AW - 1:0] wp, rp;
  logic [AW:0] cnt;
  wire do_push = push && !full, do_pop = pop && !empty;
  assign full = cnt == (AW + 1)'(DEPTH);
  assign almost = cnt >= (AW + 1)'(DEPTH - 1);
  assign empty = cnt == '0;
  assign dout = empty ? '0 : mem[rp];
  always_ff @(posedge clk) begin
    if (do_push) mem[wp] <= din;
    if (rst) begin
      wp <= '0; rp <= '0; cnt <= '0;
    end else begin
      if (do_push) wp <= wp + 1'b1;
      if (do_pop) rp <= rp + 1'b1;
      cnt <= cnt + (AW + 1)'(do_push) - (AW + 1)'(do_pop);
    end
  end
endmodule
module Top(input logic clk, input logic [15:0] x, output logic [15:0] y);
  logic [7:0] d [4];
  logic [3:0] f, e, a;
  // (Pushes outrun pops, then pops outrun pushes: full and empty are both met.)
  logic [5:0] phase;
  always_ff @(posedge clk) phase <= x[15] ? '0 : phase + 1'b1;
  for (genvar i = 0; i < 4; i++) begin : g
    Fifo u(.clk, .rst(x[15]), .push(x[8 + i] | (x[12] & !phase[5])),
           .pop(x[(i + 2) % 4 + 8] & (x[13] | phase[5])),
           .din(x[7:0] + 8'(i)), .dout(d[i]), .full(f[i]), .empty(e[i]), .almost(a[i]));
  end
  logic [15:0] r;
  always_ff @(posedge clk) r <= {f ^ a, e, (d[0] ^ d[1]) + (d[2] ^ d[3])};
  assign y = r;
endmodule
