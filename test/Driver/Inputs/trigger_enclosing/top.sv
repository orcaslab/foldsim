// FOLDSIM_PROFILE C7: an event under a trigger of an ENCLOSING instance (enclosing.toml). Core (the class, N
// instances) has a busy window `act` and a window of target cycles `early` (3:40); Mid, inside it, its own
// `early` (5:30); each Stage (two in a generate scope of Mid, one directly in Core) counts its events under them:
// the trigger of the nearest enclosing scope that defines the name (Mid's for Mid's stages, Core's for Core's).
// `define OWN gives Stage a trigger `act` of its own, which its events then take instead.
module Stage (input logic clk, input logic rst, input logic v, input logic [3:0] d, output logic [3:0] q);
`ifdef OWN
  (* foldsim_trigger = "act", foldsim_role = "start" *) logic own_st;
  assign own_st = d == 4'd3;
  (* foldsim_trigger = "act", foldsim_role = "stop" *) logic own_sp;
  assign own_sp = d == 4'd12;
`endif
  logic [3:0] acc;
  always_ff @(posedge clk) if (rst) acc <= 0; else if (v) acc <= acc + d;
  assign q = acc;
endmodule

module Mid (input logic clk, input logic rst, input logic [1:0] v, input logic [3:0] d, output logic [3:0] q);
  logic [3:0] qs [2];
  for (genvar j = 0; j < 2; j++) begin : g_s
    Stage s (.clk, .rst, .v(v[j]), .d(d ^ 4'(j)), .q(qs[j]));
  end
  assign q = qs[0] ^ qs[1];
endmodule

module Core (input logic clk, input logic rst, input logic go, input logic [2:0] v, input logic [3:0] d,
             output logic [3:0] q);
  // busy: from a go pulse until the countdown ends (the window `act` of enclosing.toml).
  logic [3:0] left;
  logic busy;
  always_ff @(posedge clk) if (rst) left <= 0; else if (go && left == 0) left <= d; else if (left != 0) left <= left - 1;
  assign busy = left != 0;
  logic [3:0] qm, qs;
  Mid m (.clk, .rst, .v(v[1:0]), .d, .q(qm));
  Stage s (.clk, .rst, .v(v[2]), .d(~d), .q(qs));
  assign q = qm ^ qs ^ left;
endmodule

module Top (input logic clk, input logic rst, input logic [3:0] v, input logic [3:0] r, input logic [3:0] d,
            output logic [3:0] q);
  // (The ports of Simulation/Inputs/tb_prof_events.sv's target: two cores.)
  logic [3:0] qs [2];
  for (genvar i = 0; i < 2; i++) begin : u
    Core c (.clk, .rst, .go(r[2*i]), .v({r[2*i+1], v[2*i+1 -: 2]}), .d(d ^ 4'(i)), .q(qs[i]));
  end
  logic [3:0] tq;
  always_ff @(posedge clk) tq <= qs[0] ^ qs[1];
  assign q = tq;
endmodule
