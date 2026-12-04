// A table walk: a memory of `DEPTH rows (8 by default, any number from 3)
// read a cycle after its address (a read of latency one), the address the
// row after the one read before, or that row's own contents, as the input
// asks. The read's data and its next address are one loop of logic only
// through the read's register: no cycle of logic. A write pointer wraps
// over the rows, writing on every cycle. The walks reset together on an
// input pattern (the read's register has no reset: it is the memory's). Two walkers; y is the second's, z the
// first's. DEPTH is a size of the design (the rows, and the bits of a row
// and of an address follow it).
`ifndef DEPTH
`define DEPTH 8
`endif
module Walk #(parameter int DEPTH = `DEPTH, localparam int AW = $clog2(DEPTH))
  (input logic clk, input logic rst, input logic [7:0] d, output logic [7:0] q);
  logic [AW - 1:0] nxt [DEPTH];
  logic [AW - 1:0] rd, wp, last;
  wire [AW - 1:0] after = last == AW'(DEPTH - 1) ? '0 : last + 1'b1;
  wire [AW - 1:0] at = d[0] ? after : rd;
  always_ff @(posedge clk) begin
    nxt[wp] <= d[1] ? after : wp;
    rd <= nxt[at];
    if (rst) begin
      wp <= '0; last <= '0;
    end else begin
      wp <= wp == AW'(DEPTH - 1) ? '0 : wp + 1'b1;
      last <= at;
    end
  end
  assign q = 8'(rd) ^ {d[3:0], 4'(last)};
endmodule
module Top(input logic clk, input logic [7:0] x, output logic [7:0] y,
           output logic [7:0] z);
  wire rst = x[7:3] == 5'b11111;
  logic [7:0] a;
  Walk w0(.clk, .rst, .d(x), .q(a));
  Walk w1(.clk, .rst, .d(a ^ x), .q(y));
  assign z = a;
endmodule
