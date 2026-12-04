// Eight units and N readers (`N, 8 by default) for HBM link streams, as
// Driver/Inputs/linkhbm: each holds a 32-bit register the other side reads
// whole (early links of the producer's entries). Reader i reads unit i and a
// byte of unit i - 3 (the first, of the first three); every unit reads the
// first reader; y mixes the first
// and the last reader and two units. The design a run-time instance count
// is checked against with the links in HBM streams: the simulator built
// with eight readers, run at a count n of them, must match this target
// built at N = n.
`ifndef N
`define N 8
`endif
module Unit(input logic clk, input logic rst, input logic [7:0] seed,
            input logic [31:0] in, output logic [31:0] out);
  always_ff @(posedge clk)
    if (rst) out <= {4{seed}};
    else out <= {out[30:0], out[31]} ^ in ^ {24'b0, seed};
endmodule

module Reader(input logic clk, input logic rst, input logic [7:0] x,
              input logic [31:0] d, input logic [7:0] e, output logic [31:0] q);
  always_ff @(posedge clk)
    if (rst) q <= 0;
    else q <= q + d + {24'b0, x ^ e};
endmodule

module Top(input logic clk, input logic rst, input logic [7:0] x, output logic [7:0] y);
  logic [7:0][31:0] o;
  logic [`N-1:0][31:0] q;
  for (genvar i = 0; i < 8; ++i) begin : g
    Unit u(.clk, .rst, .seed(8'(i * 37 + 1)), .in(q[0]), .out(o[i]));
  end
  for (genvar i = 0; i < `N; ++i) begin : h
    Reader r(.clk, .rst, .x(x ^ 8'(i)), .d(o[i]), .e(o[i < 3 ? 0 : i - 3][15:8]), .q(q[i]));
  end
  assign y = q[0][7:0] ^ q[`N-1][15:8] ^ q[`N-1][31:24] ^ o[7][23:16] ^ o[3][7:0];
endmodule
