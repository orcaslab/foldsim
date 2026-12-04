// FOLDSIM_PROFILE C7, exactness at the RTL of triggers of enclosing instances (dev reference): the observers of
// top.sv's Stage events in the unfolded, flattened design against values this bench computes from the definitions:
// v_act, d_act count each Stage's v (max of its d) in the cycles its Core is busy (the Core's trigger `act`, start =
// busy, stop = !busy: open = busy); v_early counts v in target cycles [5, 30) for Mid's stages (Mid's own `early`)
// and [3, 40) for the Stage directly in Core (Core's `early`); v_all every cycle.
module tb;
  logic clk = 0, rst = 1;
  logic [3:0] v = 0, r = 0, d = 0, q;
  Top dut (.clk, .rst, .v, .r, .d, .q);

  // [core][stage]: stage 0, 1 = m.g_s_0.s, m.g_s_1.s; stage 2 = the Core's own s.
  int unsigned act[2][3], early[2][3], all[2][3], busyc[2];
  logic [3:0] mx[2][3], left[2];
  int cycles, seed, errors;

  initial begin
    if (!$value$plusargs("seed=%d", seed)) seed = 1;
    if (!$value$plusargs("cycles=%d", cycles)) cycles = 2000;
    void'($urandom(seed));
    for (int i = 0; i < 2; i++) begin
      left[i] = 0; busyc[i] = 0;
      for (int k = 0; k < 3; k++) begin act[i][k] = 0; early[i][k] = 0; all[i][k] = 0; mx[i][k] = 0; end
    end
    for (int t = 0; t < cycles; t++) begin
      rst = (t < 3) || ($urandom % 256 == 0);
      v = $urandom; r = $urandom; d = $urandom;
      #1;
      for (int i = 0; i < 2; i++) begin
        logic [3:0] dc, sd[3];
        logic sv[3], busy, go;
        dc = d ^ 4'(i);
        go = r[2*i];
        sv[0] = v[2*i]; sv[1] = v[2*i+1]; sv[2] = r[2*i+1];
        sd[0] = dc; sd[1] = dc ^ 4'd1; sd[2] = ~dc;
        busy = left[i] != 0;
        if (busy) busyc[i]++;
        for (int k = 0; k < 3; k++) begin
          if (busy) begin
            act[i][k] += sv[k];
            if (sd[k] > mx[i][k]) mx[i][k] = sd[k];
          end
          if (k < 2 ? (t >= 5 && t < 30) : (t >= 3 && t < 40)) early[i][k] += sv[k];
          all[i][k] += sv[k];
        end
        // The Core's countdown (its register's next value).
        if (rst) left[i] = 0;
        else if (go && left[i] == 0) left[i] = dc;
        else if (left[i] != 0) left[i] = left[i] - 1;
      end
      clk = 1; #1; clk = 0; #1;
    end
`define CHK(name, got, want, bits) \
    if ((got) != (bits)'(want)) begin errors++; $display("MISMATCH %s core %0d: %0d, expected %0d", name, i, got, (bits)'(want)); end
    errors = 0;
    for (int i = 0; i < 2; i++) begin
      // (The cores must be busy some of the time: a test that never counts proves nothing.)
      if (busyc[i] == 0 || busyc[i] == cycles) begin errors++; $display("MISMATCH core %0d: busy %0d of %0d cycles", i, busyc[i], cycles); end
      case (i)
`define STAGE(I, K, P) \
          `CHK(`"P v_act`", dut.u_``I``_c2F``P``foldsim_obs_acc__v_act, act[i][K], 16) \
          `CHK(`"P d_act`", dut.u_``I``_c2F``P``foldsim_obs_max__d_act, mx[i][K], 4) \
          `CHK(`"P v_early`", dut.u_``I``_c2F``P``foldsim_obs_acc__v_early, early[i][K], 16) \
          `CHK(`"P v_all`", dut.u_``I``_c2F``P``foldsim_obs_acc__v_all, all[i][K], 16)
`define CORE(I) \
        I: begin \
          `STAGE(I, 0, m2Fg_s_0_s2F) \
          `STAGE(I, 1, m2Fg_s_1_s2F) \
          `STAGE(I, 2, s2F) \
        end
        `CORE(0) `CORE(1)
      endcase
    end
    if (errors == 0) $display("EXACT %0d cycles, 2 cores, 3 stages, 4 observers each", cycles);
    $finish;
  end
endmodule
