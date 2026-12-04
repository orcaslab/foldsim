// FOLDSIM_PROFILE C1: a design without events; with --events and an empty tap file its models are the same.
module Leaf (input logic clk, input logic rst, input logic v, input logic r, input logic [3:0] d,
             output logic [3:0] q);
  logic [3:0] cnt;
  always_ff @(posedge clk) if (rst) cnt <= 0; else if (v & r) cnt <= cnt + 1;
  assign q = cnt ^ d;
endmodule
module Top (input logic clk, input logic rst, input logic [3:0] v, input logic [3:0] r, input logic [3:0] d,
            output logic [3:0] q);
  logic [3:0] qs [4];
  for (genvar i = 0; i < 4; i++) begin : u
    Leaf l (.clk, .rst, .v(v[i]), .r(r[i]), .d(d ^ 4'(i)), .q(qs[i]));
  end
  assign q = qs[0] ^ qs[1] ^ qs[2] ^ qs[3];
endmodule
