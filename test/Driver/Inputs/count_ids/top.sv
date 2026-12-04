// `N lanes in a chain (2 to 8; 4 by default), each carrying beside its data
// an identifier of $clog2(N) bits: a lane registers the identifier it is
// given plus a bit of its data (a sum that wraps at the identifier's bits),
// passes it on, and adds to its output whether it is the lane's own number
// (an input of as many bits, tied to the lane's index). The top registers
// the last lane's identifier plus two bits of the input and gives it to the
// first lane: an identifier to the parent and back. Every link of the
// identifier, between lanes and to and from the top, has bits that follow
// the count, and so have the lanes' and the top's registers of it. The
// design a run-time count with widths that follow it is checked against:
// the simulator built at the largest N, run at param_N = n, must match this
// target built at N = n. Bit 15 of x is the reset.
`ifndef N
`define N 4
`endif
module Lane #(localparam int IW = $clog2(`N))
  (input logic clk, input logic rst, input logic [IW - 1:0] me,
   input logic [7:0] d, input logic [IW - 1:0] id_i,
   output logic [7:0] q, output logic [IW - 1:0] id_o);
  logic [7:0] r;
  logic [IW - 1:0] t;
  always_ff @(posedge clk) begin
    r <= rst ? '0 : d;
    t <= rst ? '0 : id_i + IW'(d[0]);
  end
  assign id_o = t;
  assign q = d + r + 8'(t == me);
endmodule
module Top #(localparam int IW = $clog2(`N))
  (input logic clk, input logic [15:0] x, output logic [15:0] y);
  logic [7:0] c [`N + 1];
  logic [IW - 1:0] id [`N + 1];
  logic [IW - 1:0] back;
  assign c[0] = x[7:0];
  assign id[0] = back;
  for (genvar i = 0; i < `N; i++) begin : g
    Lane l(.clk, .rst(x[15]), .me(IW'(i)), .d(c[i]), .id_i(id[i]),
           .q(c[i + 1]), .id_o(id[i + 1]));
  end
  always_ff @(posedge clk) back <= x[15] ? '0 : id[`N] + IW'(x[9:8]);
  assign y = {8'(back), c[`N]};
endmodule
