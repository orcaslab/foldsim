// `N lanes (4 by default), each a cell and a unit of its own: two models
// whose counts move in lock step. The cells are a chain of late links (a
// cell adds its unit's registered output to the chain); cell i gives its
// unit the chain's value at it, and unit i's register takes it. So
// cell i reads unit i and unit i reads cell i, at every N that has them: a
// read between the two models at the same index, which is no read of the
// moving end. y is the last cell's output (the moving end, read by the top),
// z the first one's. The design run-time counts in lock step are checked
// against: the simulator built at the largest N, run at a count n, must
// match this target built at N = n.
`ifndef N
`define N 4
`endif
module Unit(input logic clk, input logic [7:0] d, output logic [7:0] q);
  logic [7:0] r;
`ifdef SIZED
  // (The count read as data too: static-runtime-counts-sizes.test.)
  always_ff @(posedge clk) r <= d ^ 8'd`N;
`else
  always_ff @(posedge clk) r <= d;
`endif
  assign q = r;
endmodule
module Cell(input logic [7:0] c_in, input logic [7:0] u, output logic [7:0] c_out,
            output logic [7:0] to_u);
  assign c_out = c_in + u;
  assign to_u = {c_in[6:0], c_in[7]} + 8'd1;
endmodule
module Top(input logic clk, input logic [7:0] x, output logic [7:0] y,
           output logic [7:0] z);
  logic [7:0] c [`N + 1];
  logic [7:0] uq [`N], tu [`N];
  assign c[0] = x;
  for (genvar i = 0; i < `N; i++) begin : g
    Cell ce(.c_in(c[i]), .u(uq[i]), .c_out(c[i + 1]), .to_u(tu[i]));
    Unit un(.clk, .d(tu[i]), .q(uq[i]));
  end
  assign y = c[`N];
  assign z = c[1];
endmodule
