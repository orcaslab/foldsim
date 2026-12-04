// An observer module: a monitor of a leaf's handshake written as ordinary SV,
// instantiated in the leaf under an instance name foldsim_obs_mod__<label>.
module GapMon(input logic clk, input logic rst, input logic ev, input logic [7:0] v);
  // private state: cycles since the last event, the last value
  logic [5:0] gap;
  logic [7:0] last;
  // sampled: the longest gap, the count of repeated values
  logic [5:0] foldsim_obs_max__gap;
  logic [9:0] foldsim_obs_acc__rep;
  always_ff @(posedge clk) begin
    if (rst) begin gap <= 0; last <= 0; end
    else begin
      gap <= ev ? 6'd0 : (gap == 6'd63 ? gap : gap + 6'd1);
      if (ev) last <= v;
      if (ev && gap > foldsim_obs_max__gap) foldsim_obs_max__gap <= gap;
      foldsim_obs_acc__rep <= foldsim_obs_acc__rep + 10'(ev && v == last);
    end
  end
endmodule
module Leaf(input logic clk, input logic rst, input logic [7:0] d, output logic [7:0] q);
  logic [7:0] r;
  always_ff @(posedge clk) r <= rst ? 8'd0 : d;
  assign q = d + r;
  GapMon foldsim_obs_mod__gm(.clk, .rst, .ev(q[7] & ~d[0]), .v(r & 8'h3));
endmodule
module Top(input logic clk, input logic rst, input logic [7:0] x, output logic [7:0] y);
  logic [7:0] a, b;
  Leaf l0(.clk, .rst, .d(x), .q(a));
  Leaf l1(.clk, .rst, .d(a), .q(b));
  Leaf l2(.clk, .rst, .d(b), .q(y));
  GapMon foldsim_obs_mod__top(.clk, .rst, .ev(y[0]), .v(a ^ b));
endmodule
