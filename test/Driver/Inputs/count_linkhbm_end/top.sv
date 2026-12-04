// Driver/Inputs/count_linkhbm with every unit reading the LAST reader (`N
// readers, 8 by default) in place of the first: a link of the counted class
// read at its moving end (count n's units read reader n - 1). The design a
// run-time instance count is checked against with that link asked into an
// HBM stream (link-kinds Reader:Unit:hbm): a stream requests and lands the
// rows the schedule's positions give, the same at every count, so a member
// read at the moving end is kept on chip, where the read is chosen by the
// count; the simulator built with eight readers, run at a count n, must
// match this target built at N = n.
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
    Unit u(.clk, .rst, .seed(8'(i * 37 + 1)), .in(q[`N-1]), .out(o[i]));
  end
  for (genvar i = 0; i < `N; ++i) begin : h
    Reader r(.clk, .rst, .x(x ^ 8'(i)), .d(o[i]), .e(o[i < 3 ? 0 : i - 3][15:8]), .q(q[i]));
  end
  assign y = q[0][7:0] ^ q[`N-1][15:8] ^ q[`N-1][31:24] ^ o[7][23:16] ^ o[3][7:0];
endmodule
