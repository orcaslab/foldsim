// FOLDSIM_PROFILE C1 + C4, end to end: the folded simulator of Driver/Inputs/events (built with --events and
// --profile-structural) against its unfolded target, the models with their observers exported as SV (`Top`), on
// the same input tokens. As tb_prof_late.sv: at every target cycle T with ((T ^ +phase) & +mask) == 0 the bench
// prints the target's observers (ref.csv, ref_dump.svh), the simulator's profile stream goes to profile.hex; the
// channels stall on +stall, `advance` (BUBBLES) is low on +bubble, prof_ready on +pstall. Prints MATCH.
// HOST (C7 v2a, Driver/Inputs/trigger with HOST): the host window `hw` is [+hlo1, +hhi1) from the start and
// [+hlo2, +hhi2) once the bench has taken +hat output tokens (the simulator's prof_hin, while the target runs); the
// target's `hin` wires are forced to the new bounds at the least bound the change moves (old or new), which gives
// the same counts as any switch the simulator saw, unless the change was late (prof_hin_late: printed as LATE).
// STOP (C9, --profile-assert-stop with --profile-stall): the simulator holds itself (prof_hold, ANDed into
// `advance` as the kernel does) once an assert fails (prof_assert); the bench waits for the hold, lets the stream
// drain, and prints STOPPED with the output tokens taken. TRACE: the trace records on (trace_enable, C6 / C9 prints).
// GLOBAL under run-time counts or a run-time enable (Driver/Inputs/trigger/present.sv): the ring ORs the instances
// the target has, GW_P0..GW_P3 their paths (target.u_<i>_l by default), GW_NO<i> one it has not; COUNT_LEAF the
// count the simulator runs at (count_Leaf), EXTRA_PORTS any other run-time input ('.param_BIG(0),').
module tb;
  localparam T = 600, W = 4;
  function automatic logic [31:0] h(int t, int k);
    logic [31:0] x = 32'(t) * 32'h9e3779b9 + 32'(k) * 32'h85ebca6b;
    x ^= x >> 15; x *= 32'h2c1b3c6d; x ^= x >> 12;
    return x;
  endfunction
  function automatic logic stim_rst(int t); return t < 2 || h(t, 0) % 50 == 0; endfunction
  function automatic logic [3:0] stim_v(int t); return h(t, 1)[3:0]; endfunction
  function automatic logic [3:0] stim_r(int t); return h(t, 2)[3:0]; endfunction
  function automatic logic [3:0] stim_d(int t); return h(t, 3)[3:0]; endfunction
  int mask = 15, phase = 0;
  initial if (!$value$plusargs("mask=%d", mask)) mask = 15;
  initial if (!$value$plusargs("phase=%d", phase)) phase = 0;
  string dir = ".";
  initial if (!$value$plusargs("dir=%s", dir)) dir = ".";
  logic rclk = 0, rrst;
  logic [3:0] rv, rr, rd;
  wire [3:0] rq;
  logic [3:0] ref_q [T];
  bit ref_done = 0;
  Top target(.clk(rclk), .rst(rrst), .v(rv), .r(rr), .d(rd), .q(rq));
`ifdef GLOBAL
`ifndef GW_P0
`define GW_P0 target.u_0_l
`endif
`ifndef GW_P1
`define GW_P1 target.u_1_l
`endif
`ifndef GW_P2
`define GW_P2 target.u_2_l
`endif
`ifndef GW_P3
`define GW_P3 target.u_3_l
`endif
  // C7 v2b: the global trigger gw's ring, as the simulator computes it, from the target's trg wires (the definition:
  // a(t+1) = (a(t) | OR start(t)) & !OR stop(t); entries {tag, a} by cycle mod 8), forced on every instance's gin.
  logic gw_a = 0;
  logic [1:0] gw_ent [8];
  initial for (int e = 0; e < 8; e++) gw_ent[e] = {e != 0, 1'b0};
  task automatic gw_give();
    logic [15:0] g;
    for (int e = 0; e < 8; e++) g[2*e +: 2] = gw_ent[e];
`define GWGIVE(P) force P.foldsim_obs_gin__gw = g;
    `GWGIVE(`GW_P0)
`ifndef GW_NO1
    `GWGIVE(`GW_P1)
`endif
`ifndef GW_NO2
    `GWGIVE(`GW_P2)
`endif
`ifndef GW_NO3
    `GWGIVE(`GW_P3)
`endif
  endtask
  task automatic gw_step(int t);
    logic s, p;
    logic [15:0] n;
`define GWOR(P) s |= P.foldsim_obs_trg__gw_start; p |= P.foldsim_obs_trg__gw_stop;
    s = 0; p = 0;
    `GWOR(`GW_P0)
`ifndef GW_NO1
    `GWOR(`GW_P1)
`endif
`ifndef GW_NO2
    `GWOR(`GW_P2)
`endif
`ifndef GW_NO3
    `GWOR(`GW_P3)
`endif
    gw_a = (gw_a | s) & !p;
`ifdef GWDBG
    $display("REF D=%0d a=%0d", t + 1, gw_a);
`endif
    n = 16'(t + 1);
    gw_ent[n[2:0]] = {n[3], gw_a};
  endtask
`endif
`ifdef HOST
  logic [31:0] hin;
  wire hlate;
  int hlo1 = 0, hhi1 = 0, hlo2 = 0, hhi2 = 0, hat = 0, hx;
  initial begin
    void'($value$plusargs("hlo1=%d", hlo1)); void'($value$plusargs("hhi1=%d", hhi1));
    void'($value$plusargs("hlo2=%d", hlo2)); void'($value$plusargs("hhi2=%d", hhi2));
    void'($value$plusargs("hat=%d", hat));
    hx = T;
    if (hlo2 != hlo1) hx = hlo1 < hx ? hlo1 : hx;
    if (hlo2 != hlo1) hx = hlo2 < hx ? hlo2 : hx;
    if (hhi2 != hhi1) hx = hhi1 < hx ? hhi1 : hx;
    if (hhi2 != hhi1) hx = hhi2 < hx ? hhi2 : hx;
    hin = {16'(hlo1), 16'(hhi1)};
  end
  task automatic host_ref(int lo, int hi);
`define HOSTREF(I) force target.u_``I``_l.foldsim_obs_hin__hw_lo = 16'(lo); force target.u_``I``_l.foldsim_obs_hin__hw_hi = 16'(hi);
    `HOSTREF(0) `HOSTREF(1) `HOSTREF(2) `HOSTREF(3)
  endtask
`endif
`include "ref_dump.svh"
  initial begin
    automatic int fd;
    #0 fd = $fopen({dir, "/ref.csv"}, "w");
    prof_ref_zero();
`ifdef GLOBAL
    // (Forced once before the first stimulus: forcing in the same step as the first inputs left one of them unseen.)
    gw_give();
    #1;
`endif
`ifdef HOST
    host_ref(hlo1, hhi1);
`endif
    for (int t = 0; t < T; t++) begin
`ifdef HOST
      if (t == hx) host_ref(hlo2, hhi2);
`endif
      rrst = stim_rst(t); rv = stim_v(t); rr = stim_r(t); rd = stim_d(t);
`ifdef GLOBAL
      gw_give();
`endif
      #1; ref_q[t] = rq;
`ifdef GLOBAL
      gw_step(t);
`endif
      rclk = 1; #1; rclk = 0;
      if ((((t + 1) ^ phase) & mask & 16'hffff) == 0) prof_ref_dump(fd, (t + 1) & 16'hffff);
    end
    $fclose(fd);
    ref_done = 1;
  end
  logic clk = 0, rst = 1;
  always #5 clk = ~clk;
  int irst = 0, iv = 0, ir = 0, id = 0, iq = 0, cyc = 0;
  logic [3:0] sim_q [T];
  logic vrst, vv, vr, vd, qr, pr, adv;
  wire rrdy, vrdy, rrdy2, drdy, qv, pv, lost;
  wire [3:0] qb;
  wire [63:0] pb;
  wire [31:0] lostn;
  wire phold, pas;
`ifdef HOST

  always @(posedge clk) hin <= iq >= hat ? {16'(hlo2), 16'(hhi2)} : {16'(hlo1), 16'(hhi1)};
`endif
  foldsim_sim dut(.hostClock(clk), .hostReset(rst),
    .rst_valid(vrst), .rst_bits(stim_rst(irst)), .rst_ready(rrdy),
    .v_valid(vv), .v_bits(stim_v(iv)), .v_ready(vrdy),
    .r_valid(vr), .r_bits(stim_r(ir)), .r_ready(rrdy2),
    .d_valid(vd), .d_bits(stim_d(id)), .d_ready(drdy),
    .q_ready(qr), .q_valid(qv), .q_bits(qb),
`ifdef STOP
    .advance(adv & ~phold), .prof_hold(phold), .prof_assert(pas),
`elsif BUBBLES
    .advance(adv),
`endif
`ifdef COUNT_LEAF
    .count_Leaf(`COUNT_LEAF),
`endif
`ifdef EXTRA_PORTS
    `EXTRA_PORTS
`endif
    .prof_enable(1'b1), .prof_mask(16'(mask)), .prof_phase(16'(phase)),
    .prof_ready(pr), .prof_valid(pv), .prof_bits(pb), .prof_lost(lost), .prof_lost_count(lostn),
`ifdef TRACE
    .trace_enable(1'b1),
`endif
`ifdef HOST
    .prof_hin(hin), .prof_hin_late(hlate),
`endif
    .profile_finish());
  int stall = 0, bubble = 0, pstall = 0;
  initial if (!$value$plusargs("stall=%d", stall)) stall = 0;
  initial if (!$value$plusargs("bubble=%d", bubble)) bubble = 0;
  initial if (!$value$plusargs("pstall=%d", pstall)) pstall = 0;
  always @(negedge clk) begin
    vrst = irst < T && ($urandom % 100 >= stall);
    vv = iv < T && ($urandom % 100 >= stall);
    vr = ir < T && ($urandom % 100 >= stall);
    vd = id < T && ($urandom % 100 >= stall);
    qr = $urandom % 100 >= stall;
    pr = $urandom % 100 >= pstall;
    adv = $urandom % 100 >= bubble;
  end
  int pfd;
  initial #0 pfd = $fopen({dir, "/profile.hex"}, "w");
  always @(posedge clk) begin
    cyc <= cyc + 1; rst <= 0;
    if (!rst) begin
      if (vrst && rrdy) irst <= irst + 1;
      if (vv && vrdy) iv <= iv + 1;
      if (vr && rrdy2) ir <= ir + 1;
      if (vd && drdy) id <= id + 1;
      if (qv && qr && iq < T) begin sim_q[iq] <= qb; iq <= iq + 1; end
      if (pv && pr) $fdisplay(pfd, "%016x", pb);
    end
  end
  initial begin
    automatic bit ok = 1;
`ifdef STOP
    do @(posedge clk); while (!pas && iq < T && cyc < 2000000);
    repeat (4000) @(posedge clk);
    $fclose(pfd);
    $display("STOPPED %0d at %0d output tokens, held %0d, lost %0d", pas, iq, phold, lostn);
    $finish;
`endif
    do @(posedge clk); while (iq < T && cyc < 2000000);
    wait (ref_done);
    repeat (2000) @(posedge clk);
    $fclose(pfd);
    if (iq < T) begin $display("TIMEOUT at %0d tokens", iq); $finish; end
    for (int t = W; t < T; t++)
      if (ok && sim_q[t] !== ref_q[t]) begin
        $display("MISMATCH cycle %0d: %h, target %h", t, sim_q[t], ref_q[t]); ok = 0;
      end
`ifdef HOST
    $display("LATE %0d", hlate);
`endif
    if (ok) $display("MATCH %0d cycles in %0d host cycles, H %0.2f, lost %0d", T - W, cyc, real'(cyc) / T, lostn);
    $finish;
  end
endmodule
