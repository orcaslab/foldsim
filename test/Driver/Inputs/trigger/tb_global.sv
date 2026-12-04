// FOLDSIM_PROFILE C7 v2b, exactness at the RTL (dev reference): top.sv with GLOBAL unfolded, each instance's `gin`
// forced as the simulator gives it: W = 8 entries {tag, armed} by cycle mod 8 (tag = bit 3 of the cycle), with
// a(0) = 0, a(T+1) = (a(T) | OR_i start_i(T)) & !OR_i stop_i(T); in cycle T an instance counts iff a(T - L + 1)
// (+lat=L, default 2; a cycle before 0 is not armed). The simulator's OR over instances is the bench's here (it is
// checked end to end); here: the model's exported conditions (trg wires) every cycle, its gate from the entry and its
// late count. +late=1: on odd cycles the entry the instances read is not yet written (the cycle W before's, its tag
// not the cycle's): they count with it and count the read in gw_late.
module tb;
  localparam int N = 4, W = 8;
  logic clk = 0, rst = 1;
  logic [N-1:0] v = 0, r = 0;
  logic [3:0] d = 0, q;
  Top dut (.clk, .rst, .v, .r, .d, .q);

  int unsigned fire[N], late[N], opened;
  logic [3:0] mx[N];
  logic armed;              // a(t)
  logic [1:0] ent[W];       // {tag, a} of the last W cycles
  logic [15:0] tlim;
  int cycles, seed, errors, lat, slow;

  task automatic give(logic [2*W-1:0] g);
`define GIVE(I) force dut.u_``I``_l2Ffoldsim_obs_gin__gw = g;
    `GIVE(0) `GIVE(1) `GIVE(2) `GIVE(3)
  endtask

  initial begin
    if (!$value$plusargs("seed=%d", seed)) seed = 1;
    if (!$value$plusargs("cycles=%d", cycles)) cycles = 2000;
    if (!$value$plusargs("lat=%d", lat)) lat = 2;
    if (!$value$plusargs("late=%d", slow)) slow = 0;
    void'($urandom(seed));
    for (int i = 0; i < N; i++) begin fire[i] = 0; late[i] = 0; mx[i] = 0; end
    // Cycles 1-W..0, not armed (as the simulator's reset leaves them).
    for (int e = 0; e < W; e++) ent[e] = {e != 0, 1'b0};
    armed = 0; opened = 0; errors = 0;
    for (int t = 0; t < cycles; t++) begin
      logic any_start, any_stop, gate, tagok;
      logic [15:0] x;
      logic [2*W-1:0] g;
      rst = (t < 3) || ($urandom % 64 == 0);
      v = $urandom; r = $urandom; d = $urandom;
      x = 16'(t - lat + 1);
      for (int e = 0; e < W; e++) g[2*e +: 2] = ent[e];
      // +late: the read entry not yet written (the cycle W before's: its tag flipped).
      if (slow != 0 && t % 2 == 1) g[2*x[2:0] +: 2] = {~x[3], g[2*x[2:0]]};
      give(g);
      gate = g[2*x[2:0]];
      tagok = g[2*x[2:0] + 1] == x[3];
      #1;
      any_start = 0; any_stop = 0;
`define TRG(I) \
      if (dut.u_``I``_l2Ffoldsim_obs_trg__gw_start !== (v[I] & ((d ^ 4'(I)) == 5)) || \
          dut.u_``I``_l2Ffoldsim_obs_trg__gw_stop !== ((d ^ 4'(I)) == 9)) begin \
        errors++; if (errors < 5) $display("MISMATCH trg inst %0d cycle %0d", I, t); end
      `TRG(0) `TRG(1) `TRG(2) `TRG(3)
      for (int i = 0; i < N; i++) begin
        logic [3:0] di;
        di = d ^ 4'(i);
        any_start |= v[i] & (di == 5);
        any_stop |= di == 9;
        if (gate) begin
          fire[i] += v[i] & r[i];
          if (di > mx[i]) mx[i] = di;
        end
        if (!tagok) late[i]++;
      end
      opened += gate;
      armed = (armed | any_start) & !any_stop;   // a(t+1)
      tlim = 16'(t + 1);
      ent[tlim[2:0]] = {tlim[3], armed};
      clk = 1; #1; clk = 0; #1;
    end
`define CHK(name, got, want, bits) \
    if ((got) != (bits)'(want)) begin errors++; $display("MISMATCH %s inst %0d: %0d, expected %0d", name, i, got, (bits)'(want)); end
    if (opened == 0 || opened == cycles) begin errors++; $display("MISMATCH: window open %0d of %0d cycles", opened, cycles); end
    for (int i = 0; i < N; i++) begin
      case (i)
`define INST(I) \
        I: begin \
          `CHK("fire_g", dut.u_``I``_l2Ffoldsim_obs_acc__fire_g, fire[i], 16) \
          `CHK("d_gmax", dut.u_``I``_l2Ffoldsim_obs_max__d_gmax, mx[i], 4) \
          `CHK("gw_late", dut.u_``I``_l2Ffoldsim_obs_acc__gw_late, late[i], 16) \
        end
        `INST(0) `INST(1) `INST(2) `INST(3)
      endcase
    end
    if (errors == 0) $display("EXACT %0d cycles, %0d instances, open %0d, late %0d", cycles, N, opened, late[0]);
    $finish;
  end
endmodule
