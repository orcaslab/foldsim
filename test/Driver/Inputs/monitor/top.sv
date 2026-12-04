// FOLDSIM_PROFILE C9 (b): a design no monitor is written into (as vendor RTL): N leaves of a class, each with a
// valid/ready handshake of a 4-bit datum. monitors.toml binds hs_mon.sv's HsMon to every Leaf and to the Top.
module Leaf (input logic clk, input logic rst, input logic v, input logic r, input logic [3:0] d,
             output logic [3:0] q);
  logic [3:0] cnt;
  always_ff @(posedge clk) if (rst) cnt <= 0; else if (v & r) cnt <= cnt + d;
  assign q = cnt ^ d;
endmodule

module Top #(parameter int N = 4) (input logic clk, input logic rst, input logic [N-1:0] v,
                                   input logic [N-1:0] r, input logic [3:0] d, output logic [3:0] q);
  logic [3:0] qs [N];
  for (genvar i = 0; i < N; i++) begin : u
    Leaf l (.clk, .rst, .v(v[i]), .r(r[i]), .d(d ^ 4'(i)), .q(qs[i]));
  end
  always_comb begin
    q = 0;
    for (int i = 0; i < N; i++) q ^= qs[i];
  end
endmodule
