// FOLDSIM_PROFILE C9: asserts and assumes on a small design-independent array (N leaves of a class). Each becomes
// observers of its failures: their count, a bit set from the first and the target cycle of the first. Forms: an
// immediate assert in an always_ff (bare, and with an $error action, which imports as a branch to the $error), an
// immediate assume under a condition, a concurrent assert with disable iff, one without, an always_comb assert, an
// $error reached by an if; a $display. The leaves' inputs differ (d ^ i), so instances fail at different cycles.
// LATE keeps a_cnt alone (its first failure is late: --profile-assert-stop); TOPASSERT adds an assert of the top;
// REFUSE picks a refusal (a property over two cycles).
module Leaf (input logic clk, input logic rst, input logic v, input logic r, input logic [3:0] d,
             output logic [3:0] q);
  logic [3:0] cnt;
  always_ff @(posedge clk) begin
    if (rst) cnt <= 0;
    else begin
      if (v & r) cnt <= cnt + 1;
      a_cnt: assert (!(cnt == 4'd13 && v));
`ifndef LATE
      a_act: assert (d != 4'd6 || r) else $error("d6 without r");
      if (v) m_d: assume (d != 4'd15);
`endif
    end
  end
`ifndef LATE
  a_prop: assert property (@(posedge clk) disable iff (rst) !(v && r && d == 4'd3));
  a_raw: assert property (@(posedge clk) cnt != 4'd7);
  always_comb a_comb: assert (!(d == 4'd10 && !v));
  always_ff @(posedge clk) if (!rst && cnt == 4'd2 && d == 4'd2) $error("cnt and d both 2");
`endif
  // (A print: C9's print records; dropped until then, as in a plain build.)
  always_ff @(posedge clk) if (!rst && v && d == 4'd1) $display("leaf: cnt %0d", cnt);
`ifdef REFUSE
  a_seq: assert property (@(posedge clk) v |=> r);
`endif
  assign q = cnt ^ d;
endmodule

module Top #(parameter int N = 4) (input logic clk, input logic rst, input logic [N-1:0] v,
                                   input logic [N-1:0] r, input logic [3:0] d, output logic [3:0] q);
  logic [3:0] qs [N];
  for (genvar i = 0; i < N; i++) begin : u
    Leaf l (.clk, .rst, .v(v[i]), .r(r[i]), .d(d ^ 4'(i)), .q(qs[i]));
  end
`ifdef TOPASSERT
  // An assert of the top over two instances' outputs: the top's (one instance, its own model).
  t_two: assert property (@(posedge clk) disable iff (rst) !(qs[0] == 4'd1 && qs[1] == 4'd2));
`endif
  always_comb begin
    q = 0;
    for (int i = 0; i < N; i++) q ^= qs[i];
  end
endmodule
