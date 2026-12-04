// FOLDSIM_PROFILE. Runs the unthreaded target (`Top` of Driver/Inputs/prof_late,
// one target cycle per clock) and its static simulator (`foldsim_sim`, built
// with --profile) on the same input tokens, and compares the output tokens as
// tb_late.sv does (the target is reset in its first two cycles). The target's observers are the registers the simulator
// folds: at every target cycle T with ((T ^ +phase) & +mask) == 0 the bench
// prints them (ref.csv, by `ref_dump.svh`: foldsim_profile.py refgen), and it
// writes the simulator's profile stream to profile.hex, for
// `foldsim_profile.py decode --raw` to print the same lines. The stream's
// `prof_ready` is low on +pstall=<percent> of the host cycles; the channels
// stall on +stall, and with BUBBLES `advance` is low on +bubble (+burst: in
// runs). Prints MATCH and the rows lost (none unless the queues overflow). TRACE: trace records on (trace_enable);
// TRACE_REF: and the target's trace records into trace_ref.csv (trace_ref.svh, foldsim_trace.py refgen);
// GLOBAL: a global trigger's ring forced on the reference's leaves l0..l3 (C7 v2b; its wires' names as defines).
// MARKS: a line `@@ t` before each target cycle t of the target (C9: what it prints follows), `@@ end` after.
// VM: the simulator's virtual memories (state off chip: pages or rows in HBM) served by vmem_hooks.svh's models,
// rows zero at start, answers +lo .. +hi host cycles late, `free` low on +full; PROTOCOL fails the run.
`ifdef VM
`include "vmem_hooks.svh"
`else
`define VMEM_DECL
`define VMEM_PORTS
`define VMEM_OK(ok_) ok_ = ok_
`endif
module tb;
  localparam T = 400, W = 4;
  function automatic logic [7:0] stim_x(int t);
    logic [31:0] v = 32'(t) * 32'h9e3779b9;
    v ^= v >> 15; v *= 32'h2c1b3c6d; v ^= v >> 12;
    return v[7:0];
  endfunction
  int mask = 15, phase = 0;
  initial if (!$value$plusargs("mask=%d", mask)) mask = 15;
  initial if (!$value$plusargs("phase=%d", phase)) phase = 0;
  string dir = ".";
  initial if (!$value$plusargs("dir=%s", dir)) dir = ".";
  logic rclk = 0;
  logic [7:0] rx;
  logic rrst;
  wire [7:0] ry;
  logic [7:0] ref_y [T];
  bit ref_done = 0;
  Top target(.clk(rclk), .rst(rrst), .x(rx), .y(ry));
`ifdef GLOBAL
  // C7 v2b, a global trigger in the leaves l0..l3 of the reference (the models' SV, firtool --preserve-values=named;
  // its wires `GLOBAL_START, `GLOBAL_STOP and `GLOBAL_GIN): the ring as the simulator computes it, from the target's
  // own trg wires (the definition: a(t+1) = (a(t) | OR start(t)) & !OR stop(t); entries {tag, a} by cycle mod 8),
  // forced on every instance's gin, as tb_prof_events.sv's GLOBAL does.
  logic g_a = 0;
  logic [1:0] g_ent [8];
  initial for (int e = 0; e < 8; e++) g_ent[e] = {e != 0, 1'b0};
  task automatic g_give();
    logic [15:0] g;
    for (int e = 0; e < 8; e++) g[2*e +: 2] = g_ent[e];
    force target.l0.`GLOBAL_GIN = g; force target.l1.`GLOBAL_GIN = g;
    force target.l2.`GLOBAL_GIN = g; force target.l3.`GLOBAL_GIN = g;
  endtask
  task automatic g_step(int t);
    logic s, p;
    logic [15:0] n;
    s = target.l0.`GLOBAL_START | target.l1.`GLOBAL_START | target.l2.`GLOBAL_START | target.l3.`GLOBAL_START;
    p = target.l0.`GLOBAL_STOP | target.l1.`GLOBAL_STOP | target.l2.`GLOBAL_STOP | target.l3.`GLOBAL_STOP;
    g_a = (g_a | s) & !p;
    n = 16'(t + 1);
    g_ent[n[2:0]] = {n[3], g_a};
  endtask
`endif
`include "ref_dump.svh"
`ifdef TRACE_REF
  // (C6 with TRACE: the target's trace records, foldsim_trace.py refgen's, by target cycle from W.)
`include "trace_ref.svh"
  int tfd;
  initial #0 tfd = $fopen({dir, "/trace_ref.csv"}, "w");
`endif
  initial begin
    automatic int fd;
    #0 fd = $fopen({dir, "/ref.csv"}, "w");
    prof_ref_zero();
`ifdef GLOBAL
    // (Forced once before the first stimulus, as tb_prof_events.sv.)
    g_give();
    #1;
`endif
    for (int t = 0; t < T; t++) begin
      rx = stim_x(t); rrst = t < 2;
`ifdef GLOBAL
      g_give();
`endif
`ifdef MARKS
      // (C9 prints: the lines the target prints in cycle t follow this mark.)
      $display("@@ %0d", t);
`endif
      #1; ref_y[t] = ry;
`ifdef GLOBAL
      g_step(t);
`endif
`ifdef TRACE_REF
      if (t >= W) trace_ref_dump(tfd, t);
`endif
      rclk = 1; #1; rclk = 0;
      // After the edge of target cycle t: the counts of cycles 0 .. t.
      if ((((t + 1) ^ phase) & mask & 16'hffff) == 0) prof_ref_dump(fd, (t + 1) & 16'hffff);
    end
    $fclose(fd);
`ifdef TRACE_REF
    $fclose(tfd);
`endif
`ifdef MARKS
    $display("@@ end");
`endif
    ref_done = 1;
  end
  logic clk = 0, rst = 1;
  always #5 clk = ~clk;
  int ix = 0, ir = 0, iy = 0, cyc = 0;
  logic [7:0] sim_y [T];
  logic vx, vr, yr, pr;
  wire xr, rr, yv, pv, lost;
  wire [7:0] yb;
  wire [63:0] pb;
  wire [31:0] lostn;
  logic adv;
  wire phold;
  `VMEM_DECL
`ifdef COUNT_SWITCH
  int count_now = `COUNT_LEAF, sw = 0, to = 1, to2 = 1, held = 0, switched = 0;
  initial if (!$value$plusargs("sw=%d", sw)) sw = 0;
  initial if (!$value$plusargs("to=%d", to)) to = 1;
  initial if (!$value$plusargs("to2=%d", to2)) to2 = to;
`endif
  foldsim_sim dut(.hostClock(clk), .hostReset(rst),
    .x_valid(vx), .x_bits(stim_x(ix)), .x_ready(xr),
    .rst_valid(vr), .rst_bits(ir < 2), .rst_ready(rr),
    .y_ready(yr), .y_valid(yv), .y_bits(yb),
`ifdef BUBBLES
`ifdef PROF_HOLD
    // (--profile-stall: the simulator's own bubbles.)
    .advance(adv & ~phold), .prof_hold(phold),
`else
    .advance(adv),
`endif
`endif
`ifdef COUNT_LEAF
`ifdef COUNT_SWITCH
    // (C15: the count changed in the run, +sw=<tokens> +to=<n> [+to2=<n>]: at that many input tokens the
    // inputs stop, the count changes once the frames have run out (40 host cycles that advance), and the
    // inputs resume; again at twice as many. The target is then no longer the RTL's at one count: no compare, SWITCHED.)
    .count_Leaf(count_now),
`else
    // (A run-time instance count: prof_count, the target built with as many.)
    .count_Leaf(`COUNT_LEAF),
`endif
`endif
`ifdef EXTRA_PORTS
    // (Any other run-time input, held for the run: -DEXTRA_PORTS='.param_BUF(1),'.)
    `EXTRA_PORTS
`endif
`ifdef TRACE
    .trace_enable(1'b1),
`endif
    `VMEM_PORTS
    .prof_enable(1'b1), .prof_mask(16'(mask)), .prof_phase(16'(phase)),
    .prof_ready(pr), .prof_valid(pv), .prof_bits(pb), .prof_lost(lost), .prof_lost_count(lostn),
    .profile_finish());
  int stall = 0, bubble = 0, pstall = 0;
  initial if (!$value$plusargs("stall=%d", stall)) stall = 0;
  initial if (!$value$plusargs("bubble=%d", bubble)) bubble = 0;
  initial if (!$value$plusargs("pstall=%d", pstall)) pstall = 0;
  int burst = 1, brun = 0;
  initial if (!$value$plusargs("burst=%d", burst)) burst = 1;
  always @(negedge clk) begin
    vx = ix < T && ($urandom % 100 >= stall);
    vr = ir < T && ($urandom % 100 >= stall);
`ifdef COUNT_SWITCH
    if (sw > 0 && switched < 2 && ix >= sw * (switched + 1)) begin
      // (Host cycles that advance the simulator: a frame stopped by bubbles has not run out.)
      vx = 0; vr = 0;
`ifndef BUBBLES
      held++;
`elsif PROF_HOLD
      if (adv && !phold) held++;
`else
      if (adv) held++;
`endif
      if (held == 40) count_now = switched ? to2 : to;
      if (held == 60) begin held = 0; switched++; end
    end
`endif
    yr = $urandom % 100 >= stall;
    pr = $urandom % 100 >= pstall;
    if (brun > 0) begin
      adv = 0; brun--;
    end else begin
      adv = $urandom % 100 >= bubble;
      if (!adv && burst > 1) brun = $urandom % burst;
    end
  end
  int pfd;
  initial #0 pfd = $fopen({dir, "/profile.hex"}, "w");
  always @(posedge clk) begin
    cyc <= cyc + 1; rst <= 0;
    if (!rst) begin
      if (vx && xr) ix <= ix + 1;
      if (vr && rr) ir <= ir + 1;
      if (yv && yr && iy < T) begin sim_y[iy] <= yb; iy <= iy + 1; end
      if (pv && pr) $fdisplay(pfd, "%016x", pb);
    end
  end
  initial begin
    automatic bit ok = 1;
    do @(posedge clk); while (iy < T && cyc < 2000000);
    wait (ref_done);
    // The stream's last rows.
    repeat (2000) @(posedge clk);
    $fclose(pfd);
    if (iy < T) begin $display("TIMEOUT at %0d tokens", iy); $finish; end
`ifdef COUNT_SWITCH
    if (switched) begin $display("SWITCHED %0d times, %0d host cycles, lost %0d", switched, cyc, lostn); $finish; end
`endif
    for (int t = W; t < T; t++)
      if (ok && sim_y[t] !== ref_y[t]) begin
        $display("MISMATCH cycle %0d: %h, target %h", t, sim_y[t], ref_y[t]); ok = 0;
      end
    `VMEM_OK(ok);
    if (ok) $display("MATCH %0d cycles in %0d host cycles, H %0.2f, lost %0d", T - W, cyc, real'(cyc) / T, lostn);
    $finish;
  end
`ifdef SELF_REF
  // (C15: the self records' reference from the simulator's signals, prof_self_ref.py.)
`include "self_ref.svh"
`endif
endmodule
