// A count beside two bounds the design takes on inputs: `N units in a chain,
// each stepping a pointer up to a limit and wrapping a second one at another,
// both inputs of the unit that the top ties to constants: `A * `B (a constant
// that follows two parameters: no function of either alone) and `B. The
// unit's logic is the same at every value; the constants are run-time
// inputs, the first on one key of A and B together.
`ifndef N
`define N 3
`endif
`ifndef A
`define A 3
`endif
`ifndef B
`define B 4
`endif
module Unit(input logic clk, input logic [7:0] x, input logic [7:0] lim, input logic [7:0] wrap,
            input logic [7:0] d, output logic [7:0] q);
  logic [7:0] p, w, r;
  wire rst = x[7:3] == 5'b11111;
  always_ff @(posedge clk) begin
    if (rst) begin
      p <= '0; w <= '0; r <= '0;
    end else begin
      if (d[0] | d[3]) p <= p == lim ? '0 : p + 1'b1;
      if (d[1] | d[5]) w <= w == wrap ? '0 : w + 1'b1;
      r <= d + p;
    end
  end
  assign q = r ^ w;
endmodule
module Top(input logic clk, input logic [7:0] x, output logic [7:0] y,
           output logic [7:0] z);
  logic [7:0] c [`N + 1];
  assign c[0] = x;
  for (genvar i = 0; i < `N; i++) begin : g
    Unit u(.clk, .x, .lim(8'(`A * `B)), .wrap(8'(`B)), .d(c[i]), .q(c[i + 1]));
  end
  assign y = c[`N];
  assign z = c[1];
endmodule
