// FOLDSIM_PROFILE C6, end to end: the folded simulator of Driver/Inputs/trace_rec against its unfolded target (the
// models with their trace wires exported as SV, `Top`), on the same input tokens. At every target cycle from
// +ton on the bench prints the target's valid records (ref.csv, trace_ref.svh); the simulator's profile stream goes
// to profile.hex (records from cycle W on: before the reset settles the reference is not the target). The channels stall on +stall, `advance` (BUBBLES) is low on +bubble, prof_ready on +pstall;
// trace_enable from the reset (+trace=0: never). Prints MATCH and the rows lost.
module tb;
  localparam T = 700, W = 2;
  function automatic logic [31:0] h(int t, int k);
    logic [31:0] x = 32'(t) * 32'h9e3779b9 + 32'(k) * 32'h85ebca6b;
    x ^= x >> 15; x *= 32'h2c1b3c6d; x ^= x >> 12;
    return x;
  endfunction
  function automatic logic stim_rst(int t); return t < 2 || h(t, 0) % 90 == 0; endfunction
  function automatic logic [7:0] stim_x(int t); return h(t, 1)[7:0]; endfunction
  string dir = ".";
  initial if (!$value$plusargs("dir=%s", dir)) dir = ".";
  logic rclk = 0, rrst;
  logic [7:0] rx;
  wire [7:0] ry;
  logic [7:0] ref_y [T];
  bit ref_done = 0;
  Top target(.clk(rclk), .rst(rrst), .x(rx), .y(ry));
`include "trace_ref.svh"
  initial begin
    automatic int fd;
    #0 fd = $fopen({dir, "/ref.csv"}, "w");
    for (int t = 0; t < T; t++) begin
      rrst = stim_rst(t); rx = stim_x(t);
      #1; ref_y[t] = ry; if (t >= W) trace_ref_dump(fd, t); rclk = 1; #1; rclk = 0;
    end
    $fclose(fd);
    ref_done = 1;
  end
  logic clk = 0, rst = 1;
  always #5 clk = ~clk;
  int irst = 0, ix = 0, iy = 0, cyc = 0, ends = 0;
  bit ton = 1;
  initial if (!$value$plusargs("trace=%d", ton)) ton = 1;
  logic [7:0] sim_y [T];
  logic vrst, vx, yr, pr, adv;
  wire rrdy, xrdy, yv, pv, lost;
  wire [7:0] yb;
  wire [63:0] pb;
  wire [31:0] lostn;
`ifdef STALL
  wire hold;
`endif
  foldsim_sim dut(.hostClock(clk), .hostReset(rst),
    .rst_valid(vrst), .rst_bits(stim_rst(irst)), .rst_ready(rrdy),
    .x_valid(vx), .x_bits(stim_x(ix)), .x_ready(xrdy),
    .y_ready(yr), .y_valid(yv), .y_bits(yb),
`ifdef BUBBLES
`ifdef STALL
    .advance(adv & ~hold), .prof_hold(hold),
`else
    .advance(adv),
`endif
`endif
`ifdef SELF_REF
    // (C15: --profile-self beside the traces, every frame sampled; the reference from prof_self_ref.py.)
    .prof_enable(1'b1), .prof_mask('0), .prof_phase('0), .trace_enable(ton),
`else
    .prof_enable(1'b0), .prof_mask('0), .prof_phase('0), .trace_enable(ton),
`endif
    .prof_ready(pr), .prof_valid(pv), .prof_bits(pb), .prof_lost(lost), .prof_lost_count(lostn),
    .profile_finish());
  int stall = 0, bubble = 0, pstall = 0;
  initial if (!$value$plusargs("stall=%d", stall)) stall = 0;
  initial if (!$value$plusargs("bubble=%d", bubble)) bubble = 0;
  initial if (!$value$plusargs("pstall=%d", pstall)) pstall = 0;
  always @(negedge clk) begin
    vrst = irst < T && ($urandom % 100 >= stall);
    vx = ix < T && ($urandom % 100 >= stall);
    yr = $urandom % 100 >= stall;
    pr = $urandom % 100 >= pstall;
    adv = $urandom % 100 >= bubble;
  end
  int pfd;
  initial #0 pfd = $fopen({dir, "/profile.hex"}, "w");
  always @(posedge clk) begin
    cyc <= cyc + 1; rst <= 0;
    if (!rst) begin
      if (vrst && rrdy) irst <= irst + 1;
      if (vx && xrdy) ix <= ix + 1;
      if (yv && yr && iy < T) begin sim_y[iy] <= yb; iy <= iy + 1; end
      if (pv && pr) $fdisplay(pfd, "%016x", pb);
    end
  end
  initial begin
    automatic bit ok = 1;
    do @(posedge clk); while (iy < T && cyc < 4000000);
    ends = cyc;
    wait (ref_done);
    repeat (20000) @(posedge clk);
    $fclose(pfd);
    if (iy < T) begin $display("TIMEOUT at %0d tokens", iy); $finish; end
    for (int t = W; t < T; t++)
      if (ok && sim_y[t] !== ref_y[t]) begin
        $display("MISMATCH cycle %0d: %h, target %h", t, sim_y[t], ref_y[t]); ok = 0;
      end
    if (ok) $display("MATCH %0d cycles in %0d host cycles, H %0.2f, lost %0d", T - W, ends, real'(ends) / T, lostn);
    $finish;
  end
`ifdef SELF_REF
`include "self_ref.svh"
`endif
endmodule
