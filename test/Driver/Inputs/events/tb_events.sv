// FOLDSIM_PROFILE C1, exactness at the RTL (dev reference): the observers foldsim-profile-events made of top.sv's
// events (attributes, a cover property, an immediate cover in always_ff, a tap file), in the unfolded design, against
// counts this bench computes from the events' definitions, over random stimulus with reset pulses. An observer
// counts the cycles at whose edge its event holds (the values the registers sample), from the simulator's start.
module tb;
  localparam int N = 4;
  logic clk = 0, rst = 1;
  logic [N-1:0] v = 0, r = 0;
  logic [3:0] d = 0, q;
  Top dut (.clk, .rst, .v, .r, .d, .q);

  int unsigned wait_n[N], bit0[N], bit1[N], stall[N], hit[N], hist[N][4];
  logic [3:0] cnt[N], occ[N];
  int cycles, seed, errors;

  function automatic int ones(logic [3:0] x); return $countones(x); endfunction

  initial begin
    if (!$value$plusargs("seed=%d", seed)) seed = 1;
    if (!$value$plusargs("cycles=%d", cycles)) cycles = 2000;
    void'($urandom(seed));
    for (int i = 0; i < N; i++) begin
      wait_n[i] = 0; bit0[i] = 0; bit1[i] = 0; stall[i] = 0; hit[i] = 0; cnt[i] = 0; occ[i] = 0;
      for (int k = 0; k < 4; k++) hist[i][k] = 0;
    end
    for (int t = 0; t < cycles; t++) begin
      // Inputs for this cycle (reset now and then).
      rst = (t < 3) || ($urandom % 64 == 0);
      v = $urandom; r = $urandom; d = $urandom;
      #1;
      // The edge: count what the events are now, then step the model of `cnt`.
      for (int i = 0; i < N; i++) begin
        logic [3:0] di;
        logic fire;
        int o;
        di = d ^ 4'(i);
        fire = v[i] & r[i];
        o = ones(di);
        wait_n[i] += v[i] & ~r[i];
        bit0[i] += di[0] & v[i];
        bit1[i] += di[1] & v[i];
        stall[i] += !rst && v[i] && !r[i];
        hit[i] += !rst && fire && di == 0;
        hist[i][o <= 0 ? 0 : o <= 1 ? 1 : o <= 3 ? 2 : 3] += 1;
        if (cnt[i] > occ[i]) occ[i] = cnt[i];
        cnt[i] = rst ? 0 : fire ? cnt[i] + 1 : cnt[i];
      end
      clk = 1; #1; clk = 0; #1;
    end
    // Every observer of every instance (16-bit counters, 12-bit histogram bins: modulo).
`define CHK(name, got, want, bits) \
    if ((got) != (bits)'(want)) begin errors++; $display("MISMATCH %s inst %0d: %0d, expected %0d", name, i, got, (bits)'(want)); end
    errors = 0;
    for (int i = 0; i < N; i++) begin
      case (i)
`define INST(I) \
        I: begin \
          `CHK("wait", dut.u_``I``_l2Ffoldsim_obs_acc__wait, wait_n[i], 16) \
          `CHK("g_0.bit", dut.u_``I``_l2Fg_02Ffoldsim_obs_acc__bit, bit0[i], 16) \
          `CHK("g_1.bit", dut.u_``I``_l2Fg_12Ffoldsim_obs_acc__bit, bit1[i], 16) \
          `CHK("stall", dut.u_``I``_l2Ffoldsim_obs_acc__stall, stall[i], 16) \
          `CHK("hit_zero", dut.u_``I``_l2Ffoldsim_obs_acc__hit_zero, hit[i], 16) \
          `CHK("ones0", dut.u_``I``_l2Ffoldsim_obs_hist0__ones, hist[i][0], 12) \
          `CHK("ones1", dut.u_``I``_l2Ffoldsim_obs_hist1__ones, hist[i][1], 12) \
          `CHK("ones2", dut.u_``I``_l2Ffoldsim_obs_hist2__ones, hist[i][2], 12) \
          `CHK("ones3", dut.u_``I``_l2Ffoldsim_obs_hist3__ones, hist[i][3], 12) \
          `CHK("occ", dut.u_``I``_l2Ffoldsim_obs_max__occ, occ[i], 4) \
        end
        `INST(0) `INST(1) `INST(2) `INST(3)
      endcase
    end
    if (errors == 0) $display("EXACT %0d cycles, %0d instances, 10 observers each", cycles, N);
    $finish;
  end
endmodule
