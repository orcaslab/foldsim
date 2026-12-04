// FOLDSIM_PROFILE C7: per-instance triggers on a small design-independent array (N leaves of a class). A trigger
// opens at a cycle its start holds in and closes at one its stop holds in (that one not counted), or covers the
// target cycles [A, B); events naming it count only while it is open. `define TAP takes them from trigger.toml, HOST
// makes a host window, GLOBAL a global trigger;
// MISSING, BOTH, CYC, STOP, ROLE pick a refusal.
module Leaf (input logic clk, input logic rst, input logic v, input logic r, input logic [3:0] d,
             output logic [3:0] q);
`ifdef TAP
  // (trigger.toml names the same triggers and events; `early`'s at the module's top.)
`elsif HOST
  // C7 v2a: a window of target cycles the host sets while the target runs (prof_hin).
  (* foldsim_trigger = "hw", foldsim_role = "cycles", foldsim_cycles = "host" *) logic c;
  assign c = 1'b0;
  (* foldsim_event = "fire_h", foldsim_trigger = "hw" *) logic fire;
  assign fire = v & r;
  (* foldsim_event = "d_hmax", foldsim_kind = "max", foldsim_trigger = "hw" *) logic [3:0] dmx;
  assign dmx = d;
`elsif GLOBAL
  // C7 v2b: a global trigger (its start and stop ORed over every instance; the gate one cycle behind them).
  (* foldsim_trigger = "gw", foldsim_role = "start", foldsim_scope = "global" *) logic st;
  assign st = v & (d == 4'd5);
  (* foldsim_trigger = "gw", foldsim_role = "stop", foldsim_scope = "global" *) logic sp;
  assign sp = d == 4'd9;
  (* foldsim_event = "fire_g", foldsim_trigger = "gw" *) logic fire;
  assign fire = v & r;
  (* foldsim_event = "d_gmax", foldsim_kind = "max", foldsim_trigger = "gw" *) logic [3:0] dmx;
  assign dmx = d;
`elsif MISSING
  (* foldsim_event = "lost", foldsim_trigger = "nope" *) logic e;
  assign e = v;
`elsif BOTH
  (* foldsim_trigger = "t", foldsim_role = "start" *) logic s;
  assign s = v;
  (* foldsim_trigger = "t", foldsim_role = "cycles", foldsim_cycles = "1:4" *) logic c;
  assign c = 1'b0;
  (* foldsim_event = "x", foldsim_trigger = "t" *) logic e;
  assign e = v;
`elsif CYC
  (* foldsim_trigger = "t", foldsim_role = "cycles", foldsim_cycles = "4:4" *) logic c;
  assign c = 1'b0;
`elsif STOP
  (* foldsim_trigger = "t", foldsim_role = "stop" *) logic c;
  assign c = v;
`elsif ROLE
  (* foldsim_trigger = "t", foldsim_role = "pause" *) logic c;
  assign c = v;
`else
  // Start: a multi-bit condition (its OR); stop: a 1-bit one.
  (* foldsim_trigger = "win", foldsim_role = "start" *) logic [1:0] st;
  assign st = {v & (d == 4'd5), 1'b0};
  (* foldsim_trigger = "win", foldsim_role = "stop" *) logic sp;
  assign sp = d == 4'd9;
  (* foldsim_event = "fire_w", foldsim_trigger = "win" *) logic fire;
  assign fire = v & r;
  (* foldsim_event = "d_max", foldsim_kind = "max", foldsim_trigger = "win" *) logic [3:0] dmx;
  assign dmx = d;
  (* foldsim_event = "d_min", foldsim_kind = "min", foldsim_trigger = "win" *) logic [3:0] dmn;
  assign dmn = d;
  (* foldsim_event = "d_val", foldsim_kind = "identity", foldsim_trigger = "win" *) logic [3:0] dv;
  assign dv = d;
  (* foldsim_event = "d_hist", foldsim_kind = "histogram:3,7", foldsim_trigger = "win" *) logic [3:0] dh;
  assign dh = d;
  // A window of target cycles, in a generate scope (the trigger is the scope's).
  for (genvar i = 0; i < 1; i++) begin : g
    (* foldsim_trigger = "early", foldsim_role = "cycles", foldsim_cycles = "3:40" *) logic c;
    assign c = 1'b0;
    (* foldsim_event = "vv", foldsim_trigger = "early" *) logic e;
    assign e = v;
  end
`endif
  logic [3:0] cnt;
  always_ff @(posedge clk) if (rst) cnt <= 0; else if (v & r) cnt <= cnt + 1;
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
