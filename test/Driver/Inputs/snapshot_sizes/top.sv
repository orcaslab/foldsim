// A snapshot at a run-time size (foldsim_snapshot.py with --param): a
// memory of `DEPTH rows of 8 bits read a cycle after its address, a write
// pointer and a read pointer of $clog2(DEPTH) bits that wrap at DEPTH, and an
// unpacked array of `DEPTH bytes the front end makes registers of, one an
// element. The rows, the pointers' bits and the elements follow DEPTH.
`ifndef DEPTH
`define DEPTH 8
`endif
module Fifo #(parameter int DEPTH = `DEPTH, localparam int AW = $clog2(DEPTH))
  (input logic clk, input logic rst, input logic [7:0] d, output logic [7:0] q);
  logic [7:0] ram [DEPTH];
  logic [7:0] rdata;
  logic [7:0] tap [DEPTH];
  logic [AW - 1:0] wp, rp;
  wire [AW - 1:0] ri = d[0] ? rp : AW'(d[7:4]) % AW'(DEPTH);
  always_ff @(posedge clk) begin
    ram[wp] <= d;
    rdata <= ram[ri];
    for (int i = 0; i < DEPTH; i++)
      if (rst) tap[i] <= 8'(i);
      else if (AW'(i) == wp) tap[i] <= d ^ rdata;
    if (rst) begin
      wp <= '0; rp <= '0;
    end else begin
      wp <= wp == AW'(DEPTH - 1) ? '0 : wp + 1'b1;
      if (d[1]) rp <= rp == AW'(DEPTH - 1) ? '0 : rp + 1'b1;
    end
  end
  assign q = rdata ^ tap[rp] ^ 8'(wp);
endmodule
module Top(input logic clk, input logic [7:0] x, output logic [7:0] y);
  wire rst = x[7:3] == 5'b11111;
  logic [7:0] a;
  Fifo f0(.clk, .rst, .d(x), .q(a));
  Fifo f1(.clk, .rst, .d(a ^ x), .q(y));
endmodule
