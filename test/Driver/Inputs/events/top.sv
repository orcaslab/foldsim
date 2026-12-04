// FOLDSIM_PROFILE C1: events of every source on a small design-independent array (N leaves of a class).
module Leaf (input logic clk, input logic rst, input logic v, input logic r, input logic [3:0] d,
             output logic [3:0] q);
  logic fire;
  assign fire = v & r;
  (* foldsim_event = "occ", foldsim_kind = "max" *) logic [3:0] cnt;
  always_ff @(posedge clk) begin
    if (rst) cnt <= 0; else if (fire) cnt <= cnt + 1;
    // An immediate cover, under the process's own condition.
    if (!rst) hit_zero: cover (fire && d == 4'h0);
  end
  for (genvar i = 0; i < 2; i++) begin : g
    (* foldsim_event = "bit" *) logic e;
    assign e = d[i] & v;
  end
  stall: cover property (@(posedge clk) disable iff (rst) v && !r);
  // A memory (C4 memports): written when valid, read at the count.
  logic [3:0] mem [4];
  always_ff @(posedge clk) if (v) mem[d[1:0]] <= d;
  assign q = cnt ^ d ^ mem[cnt[1:0]];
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
