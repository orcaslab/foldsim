// A chain of `N units (4 by default), each a sum followed by registers of
// delay alone, a pipeline of `L stages (6 by default): a unit's input is the
// unit before's result (the first one's the design's input). y is the last
// unit's result, z the first one's. Both N and L are parameters of the
// design: the simulator built at the largest of each, with the units'
// count and their pipeline's latency run-time inputs, must match this
// target built at N = n and L = l.
`ifndef N
`define N 4
`endif
`ifndef L
`define L 6
`endif
module Unit(input logic clk, input logic [7:0] d, output logic [7:0] q);
  logic [`L - 1:0][7:0] s;
  always_ff @(posedge clk) s <= {s[`L - 2:0], 8'(d * 8'd5 + (d >> 2))};
  assign q = s[`L - 1];
endmodule
module Top(input logic clk, input logic [7:0] x, output logic [7:0] y,
           output logic [7:0] z);
  logic [7:0] c [`N + 1];
  assign c[0] = x;
  for (genvar i = 0; i < `N; i++) begin : g
    Unit u(.clk, .d(c[i]), .q(c[i + 1]));
  end
  assign y = c[`N];
  assign z = c[1];
endmodule
