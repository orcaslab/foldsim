// A global trigger in instances a run-time count or a run-time enable leaves out (static-profile-global): Leaf
// is chain.sv's (start, stop and an event of `gw` in every leaf). Without EN, NLEAF leaves in a chain (4 by
// default; prof_count's shape, so the chain built at its longest and run at a count n is this design at
// NLEAF = n). With EN, leaves 0 and 1 always and leaves 2 and 3 only at BIG = 1 (a generate condition, so one
// simulator of both values with --runtime-enables; BIG = 0 has two leaves and a wire). The ring of the RTL at
// each count or value ORs only the leaves it has, as the simulator's must. With BOTH, a run-time count and a
// run-time enable together: NLEAF leaves in a chain (counted) and, at BIG = 1 only, a Tail (a second class with
// the same global trigger) beside them.
`ifndef NLEAF
`define NLEAF 4
`endif
`ifndef BIG
`define BIG 1
`endif
module Leaf (input logic clk, input logic rst, input logic v, input logic r, input logic [3:0] d,
             output logic [3:0] q);
  logic [3:0] cnt;
  always_ff @(posedge clk)
    if (rst) cnt <= 0;
    else if (v & r) cnt <= cnt + 1;
  (* foldsim_trigger = "gw", foldsim_role = "start", foldsim_scope = "global" *) logic st;
  assign st = v & (d == 4'd5);
  (* foldsim_trigger = "gw", foldsim_role = "stop", foldsim_scope = "global" *) logic sp;
  assign sp = d == 4'd9;
  (* foldsim_event = "fire_g", foldsim_trigger = "gw" *) logic e0;
  assign e0 = v & r;
  assign q = cnt ^ d;
endmodule
module Tail (input logic clk, input logic rst, input logic v, input logic [3:0] d, output logic [3:0] q);
  logic [3:0] acc;
  always_ff @(posedge clk)
    if (rst) acc <= 0;
    else acc <= acc + d;
  (* foldsim_trigger = "gw", foldsim_role = "start", foldsim_scope = "global" *) logic st;
  assign st = acc == 4'd3;
  (* foldsim_trigger = "gw", foldsim_role = "stop", foldsim_scope = "global" *) logic sp;
  assign sp = v & (acc == 4'd12);
  (* foldsim_event = "fire_t", foldsim_trigger = "gw" *) logic e0;
  assign e0 = d[1];
  assign q = acc;
endmodule
module Top (input logic clk, input logic rst, input logic [3:0] v, input logic [3:0] r, input logic [3:0] d,
            output logic [3:0] q);
`ifdef BOTH
  localparam int N = `NLEAF;
  logic [3:0] c [N + 1];
  assign c[0] = d;
  for (genvar i = 0; i < N; i++) begin : u
    Leaf l (.clk, .rst, .v(v[0]), .r(r[0]), .d(c[i]), .q(c[i + 1]));
  end
  if (`BIG) begin : g_tail
    logic [3:0] tq;
    Tail t (.clk, .rst, .v(v[1]), .d(d), .q(tq));
    assign q = c[N] ^ tq;
  end else begin : g_none
    assign q = c[N];
  end
`elsif EN
  logic [3:0] c [5];
  assign c[0] = d;
  for (genvar i = 0; i < 2; i++) begin : u
    Leaf l (.clk, .rst, .v(v[0]), .r(r[0]), .d(c[i]), .q(c[i + 1]));
  end
  if (`BIG) begin : g_big
    Leaf l2 (.clk, .rst, .v(v[0]), .r(r[0]), .d(c[2]), .q(c[3]));
    Leaf l3 (.clk, .rst, .v(v[0]), .r(r[0]), .d(c[3]), .q(c[4]));
  end else begin : g_short
    assign c[3] = c[2] + 4'd3;
    assign c[4] = c[3];
  end
  assign q = c[4];
`else
  localparam int N = `NLEAF;
  logic [3:0] c [N + 1];
  assign c[0] = d;
  for (genvar i = 0; i < N; i++) begin : u
    Leaf l (.clk, .rst, .v(v[0]), .r(r[0]), .d(c[i]), .q(c[i + 1]));
  end
  assign q = c[N];
`endif
endmodule
