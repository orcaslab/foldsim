// FOLDSIM_PROFILE C7, exactness at the RTL (dev reference): the observers of top.sv's triggered events in the
// unfolded design against values this bench computes from the trigger's definition (`gate = (armed | start) &
// !stop`, `armed' = gate`; a window [A, B) of the edges counted from the simulator's start).
`ifdef TAP
`define VV foldsim_obs_acc__vv
`else
`define VV g_02Ffoldsim_obs_acc__vv
`endif
module tb;
  localparam int N = 4;
  logic clk = 0, rst = 1;
  logic [N-1:0] v = 0, r = 0;
  logic [3:0] d = 0, q;
  Top dut (.clk, .rst, .v, .r, .d, .q);

  int unsigned fire[N], vv[N], hist[N][3], opened[N];
  logic armed[N];
  logic [3:0] mx[N], mn[N], val[N];
  int cycles, seed, errors;

  initial begin
    if (!$value$plusargs("seed=%d", seed)) seed = 1;
    if (!$value$plusargs("cycles=%d", cycles)) cycles = 2000;
    void'($urandom(seed));
    for (int i = 0; i < N; i++) begin
      fire[i] = 0; vv[i] = 0; armed[i] = 0; mx[i] = 0; mn[i] = 4'hf; val[i] = 0; opened[i] = 0;
      for (int k = 0; k < 3; k++) hist[i][k] = 0;
    end
    for (int t = 0; t < cycles; t++) begin
      rst = (t < 3) || ($urandom % 64 == 0);
      v = $urandom; r = $urandom; d = $urandom;
      #1;
      for (int i = 0; i < N; i++) begin
        logic [3:0] di;
        logic gate;
        di = d ^ 4'(i);
        gate = (armed[i] | (v[i] & di == 5)) & !(di == 9);
        armed[i] = gate;
        if (gate) begin
          opened[i]++;
          fire[i] += v[i] & r[i];
          if (di > mx[i]) mx[i] = di;
          if (di < mn[i]) mn[i] = di;
          val[i] = di;
          hist[i][di <= 3 ? 0 : di <= 7 ? 1 : 2] += 1;
        end
        if (t >= 3 && t < 40) vv[i] += v[i];
      end
      clk = 1; #1; clk = 0; #1;
    end
`define CHK(name, got, want, bits) \
    if ((got) != (bits)'(want)) begin errors++; $display("MISMATCH %s inst %0d: %0d, expected %0d", name, i, got, (bits)'(want)); end
    errors = 0;
    for (int i = 0; i < N; i++) begin
      // (The bench must open the window: a test that never counts proves nothing.)
      if (opened[i] == 0 || opened[i] == cycles) begin errors++; $display("MISMATCH inst %0d: window open %0d of %0d cycles", i, opened[i], cycles); end
      case (i)
`define INST(I) \
        I: begin \
          `CHK("fire_w", dut.u_``I``_l2Ffoldsim_obs_acc__fire_w, fire[i], 16) \
          `CHK("d_max", dut.u_``I``_l2Ffoldsim_obs_max__d_max, mx[i], 4) \
          `CHK("~d_min", dut.u_``I``_l2Ffoldsim_obs_min__d_min, ~mn[i], 4) \
          `CHK("d_val", dut.u_``I``_l2Ffoldsim_obs_val__d_val, val[i], 4) \
          `CHK("d_hist0", dut.u_``I``_l2Ffoldsim_obs_hist0__d_hist, hist[i][0], 16) \
          `CHK("d_hist1", dut.u_``I``_l2Ffoldsim_obs_hist1__d_hist, hist[i][1], 16) \
          `CHK("d_hist2", dut.u_``I``_l2Ffoldsim_obs_hist2__d_hist, hist[i][2], 16) \
          `CHK("vv", dut.u_``I``_l2F`VV, vv[i], 16) \
        end
        `INST(0) `INST(1) `INST(2) `INST(3)
      endcase
    end
    if (errors == 0) $display("EXACT %0d cycles, %0d instances, 8 observers each", cycles, N);
    $finish;
  end
endmodule
