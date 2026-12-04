// `N lanes in a chain (4 by default) that read the count as data. Each lane
// has its index on an input (a constant of each instance) and compares it
// with N: the last lane adds 3 to what it registers, the others 1. The top
// returns N in a status field of its output (and XORed into another),
// beside a register of the last lane's output.
// No wiring but the chain's length follows N; the lanes' and the top's
// logic does, in constants. The design a run-time count whose models read
// the count is checked against: the simulator built at the largest N, run
// at param_N = n, must match this target built at N = n. Bit 15 of x is the
// reset.
// Variants: with TIED a lane takes N on an input that the top ties to it in
// every lane (the count on an input: a run-time input); with REV the index
// a lane is given counts from the last lane down (a constant of each
// instance that follows N: the lanes read it through a map from the largest
// design's constants, listed by N); with HALF the index is whether the lane
// is in the upper half (lanes that the largest design ties to one constant
// are tied to two at a smaller N: no such map, refused); with LOGIC the
// top's logic is another at N = 3 (refused).
`ifndef N
`define N 4
`endif
module Lane(input logic clk, input logic rst, input logic [7:0] idx,
`ifdef TIED
            input logic [7:0] n,
`endif
            input logic [7:0] d, output logic [7:0] q);
`ifndef TIED
  wire [7:0] n = 8'd`N;
`endif
  logic [7:0] r;
  wire last = idx == n - 8'd1;
  always_ff @(posedge clk) r <= rst ? '0 : d + (last ? 8'd3 : 8'd1);
  assign q = d ^ r;
endmodule
module Top(input logic clk, input logic [15:0] x, output logic [15:0] y);
  logic [7:0] c [`N + 1];
  logic [7:0] acc;
  assign c[0] = x[7:0];
  for (genvar i = 0; i < `N; i++) begin : g
`ifdef REV
    Lane l(.clk, .rst(x[15]), .idx(8'(`N - 1 - i)), .d(c[i]), .q(c[i + 1]));
`elsif HALF
    Lane l(.clk, .rst(x[15]), .idx(8'(2 * i >= `N)), .d(c[i]), .q(c[i + 1]));
`elsif TIED
    Lane l(.clk, .rst(x[15]), .idx(8'(i)), .n(8'd`N), .d(c[i]), .q(c[i + 1]));
`else
    Lane l(.clk, .rst(x[15]), .idx(8'(i)), .d(c[i]), .q(c[i + 1]));
`endif
  end
`ifdef LOGIC
  always_ff @(posedge clk) acc <= x[15] ? '0 : `N == 3 ? acc - c[`N] : acc + c[`N];
`else
  always_ff @(posedge clk) acc <= x[15] ? '0 : acc + c[`N];
`endif
  assign y = {acc[7:4] ^ 4'd`N, 4'd`N, acc};
endmodule
