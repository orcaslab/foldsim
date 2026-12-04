// A run-time count of requesters behind a round-robin arbiter against the design
// built at that count: runs the unthreaded target (`RefTop` of
// Driver/Inputs/count_arbiter/ref.sv, elaborated with `N requesters and its own
// table arbiter for N) and the static simulator built at the most requesters
// (`foldsim_sim`, its count inputs `COUNT at `N) on the same input tokens, the
// target's reset driven at the start and twice mid-run, the channels stalled on
// +stall=<percent> of the host cycles, and compares the output tokens (the
// grant's index and data where there is a grant). Prints MATCH with the host
// cycles a target cycle took (H: the frame), or the first difference.
// COUNT: the simulator's count inputs, each after a comma (none: the
// simulator built for `N itself). UNLISTED: the simulator's output of that
// name is checked (a value the parameter's input does not list).
// PROFILE (C15, a simulator built with --profile --profile-self): the profile
// stream to <+dir>/profile.hex, stalled on +pstall=<percent>, sampled at every
// frame with (T & +mask) == 0, drained for 400 host cycles at the end and to the end of a record;
// SELF_REF: prof_self_ref.py's reference included.
// REF_DUMP (with PROFILE): the target's observers at the same sampled target
// cycles into <+dir>/ref.csv (ref_dump.svh: foldsim_profile.py refgen).
`ifndef COUNT
`define COUNT
`endif
// TOP: the target (RefTop; another top of ref.sv with its ports).
`ifndef TOP
`define TOP RefTop
`endif
// GW: the bits of the grant's index (ref.sv's).
`ifndef GW
`define GW 2
`endif
module tb;
  localparam T = 3000;
  function automatic logic [1:0] stim(int t);   // {reset, sink_ready}
    logic [31:0] v = 32'(t) * 32'h9e3779b9;
    v ^= v >> 15; v *= 32'h2c1b3c6d; v ^= v >> 12;
    return {(t < 3) || (t >= 1000 && t < 1002) || (t == 2001), v[0] | v[4]};
  endfunction
  logic rclk = 0, rreset, rsink; wire rgv, rgo; wire [`GW-1:0] rgi; wire [7:0] rgd;
  logic [`GW+9:0] ref_o [T]; bit ref_done = 0;
  `TOP target (.clk(rclk), .reset(rreset), .sink_ready(rsink), .gv(rgv), .gidx(rgi), .gdata(rgd), .go(rgo));
`ifdef REF_DUMP
`include "ref_dump.svh"
`endif
  initial begin
`ifdef REF_DUMP
    automatic int fd;
    #0 fd = $fopen({dir, "/ref.csv"}, "w");
    prof_ref_zero();
`endif
    for (int t = 0; t < T; t++) begin
      {rreset, rsink} = stim(t);
      #1; ref_o[t] = {rgv, rgi, rgd, rgo}; rclk = 1; #1; rclk = 0;
`ifdef REF_DUMP
      if (((t + 1) & mask & 16'hffff) == 0) prof_ref_dump(fd, (t + 1) & 16'hffff);
`endif
    end
`ifdef REF_DUMP
    $fclose(fd);
`endif
    ref_done = 1;
  end
  logic clk = 0, rst = 1; always #5 clk = ~clk;
  int ir = 0, ie = 0, is = 0, o0 = 0, o1 = 0, o2 = 0, o3 = 0, cyc = 0, stall = 0, grants = 0;
  logic vr, ve, vs, r0, r1, r2, r3; wire rr, er, sr, v0, v1, v2, v3, b0, b3; wire [`GW-1:0] b1; wire [7:0] b2;
  logic s_gv [T]; logic [`GW-1:0] s_gi [T]; logic [7:0] s_gd [T]; logic s_go [T];
`ifdef PROFILE
  string dir = ".";
  initial if (!$value$plusargs("dir=%s", dir)) dir = ".";
  int pstall = 0, mask = 0, pfd = 0;
  initial if (!$value$plusargs("pstall=%d", pstall)) pstall = 0;
  initial if (!$value$plusargs("mask=%d", mask)) mask = 0;
  initial #0 pfd = $fopen({dir, "/profile.hex"}, "w");
  logic pr = 1;
  wire pv, plost;
  wire [63:0] pb;
  wire [31:0] plostn;
  int prem = 0;
`endif
  foldsim_sim dut (.hostClock(clk), .hostReset(rst), .profile_finish(),
`ifdef PROFILE
    .prof_enable(1'b1), .prof_mask(16'(mask)), .prof_phase(16'd0),
    .prof_ready(pr), .prof_valid(pv), .prof_bits(pb), .prof_lost(plost), .prof_lost_count(plostn),
`endif
    .reset_valid(vr), .reset_bits(stim(ir)[1]), .reset_ready(rr), 
    .sink_ready_valid(vs), .sink_ready_bits(stim(is)[0]), .sink_ready_ready(sr),
    .gv_ready(r0), .gv_valid(v0), .gv_bits(b0), .gidx_ready(r1), .gidx_valid(v1), .gidx_bits(b1),
    .gdata_ready(r2), .gdata_valid(v2), .gdata_bits(b2), .go_ready(r3), .go_valid(v3), .go_bits(b3)`COUNT);
`ifdef UNLISTED
  // (UNLISTED: the simulator's output of that name -- high while the value
  // on the parameter's input is not one it lists; no frame starts then.)
  bit low_seen = 0, high_seen = 0;
  always @(posedge clk) if (!rst) begin
    if (dut.`UNLISTED) high_seen <= 1; else low_seen <= 1;
    if (cyc == 300 && high_seen && !low_seen) begin
      $display("UNLISTED after %0d host cycles: %0d tokens out", cyc, o0 + o1 + o2 + o3); $finish;
    end
  end
`endif
  initial if (!$value$plusargs("stall=%d", stall)) stall = 0;
  always @(negedge clk) begin
    vr = ir < T && ($urandom % 100 >= stall); ve = ie < T && ($urandom % 100 >= stall); vs = is < T && ($urandom % 100 >= stall);
    r0 = $urandom % 100 >= stall; r1 = $urandom % 100 >= stall; r2 = $urandom % 100 >= stall; r3 = $urandom % 100 >= stall;
`ifdef PROFILE
    pr = $urandom % 100 >= pstall;
`endif
  end
  int held = 0;
  always @(posedge clk) begin
    cyc <= cyc + 1; held <= held + 1; if (held == 3) rst <= 0;
    if (!rst) begin
      if (vr && rr) ir <= ir + 1; if (ve && er) ie <= ie + 1; if (vs && sr) is <= is + 1;
      if (v0 && r0 && o0 < T) begin s_gv[o0] <= b0; o0 <= o0 + 1; end
      if (v1 && r1 && o1 < T) begin s_gi[o1] <= b1; o1 <= o1 + 1; end
      if (v2 && r2 && o2 < T) begin s_gd[o2] <= b2; o2 <= o2 + 1; end
      if (v3 && r3 && o3 < T) begin s_go[o3] <= b3; o3 <= o3 + 1; end
`ifdef PROFILE
      if (pv && pr) begin
        $fdisplay(pfd, "%016x", pb);
        // (The words a record still has: its header's len, then one less a word.)
        prem <= prem == 0 ? int'(pb[27:20]) : prem - 1;
      end
`endif
    end
  end
  initial begin
    automatic bit ok = 1;
    do @(posedge clk); while ((o0 < T || o1 < T || o2 < T || o3 < T) && cyc < 4000000);
    wait (ref_done);
    if (o0 < T || o1 < T || o2 < T || o3 < T) begin $display("TIMEOUT at %0d %0d %0d %0d tokens", o0, o1, o2, o3); $finish; end
    for (int t = 1; t < T; t++) begin
      automatic logic [`GW+9:0] r = ref_o[t];
      if (r[`GW+9]) grants++;
      if (ok && (s_gv[t] !== r[`GW+9] || s_go[t] !== r[0] || (r[`GW+9] && (s_gi[t] !== r[`GW+8:9] || s_gd[t] !== r[8:1])))) begin
        $display("MISMATCH cycle %0d: sim %b %0d %h %b, target %b %0d %h %b", t, s_gv[t], s_gi[t], s_gd[t], s_go[t], r[`GW+9], r[`GW+8:9], r[8:1], r[0]); ok = 0;
      end
    end
`ifdef FIRST
    // (FIRST: `go` is a function of state with a first value: its first
    // token is compared too.)
    if (ok && s_go[0] !== ref_o[0][0]) begin
      $display("MISMATCH cycle 0: sim go %b, target %b", s_go[0], ref_o[0][0]); ok = 0;
    end
`endif
`ifdef PROFILE
    if (ok) $display("MATCH N=%0d: %0d target cycles (%0d with a grant) in %0d host cycles, H %0.2f, lost %0d", `N, T - 1, grants, cyc, real'(cyc) / T, plostn);
    // (The stream's last records.)
    repeat (400) @(posedge clk);
    while (prem != 0) @(posedge clk);
    $fclose(pfd);
`else
    if (ok) $display("MATCH N=%0d: %0d target cycles (%0d with a grant) in %0d host cycles, H %0.2f", `N, T - 1, grants, cyc, real'(cyc) / T);
`endif
    $finish;
  end
`ifdef SELF_REF
  // (C15: the self records' reference from the simulator's signals, prof_self_ref.py.)
`include "self_ref.svh"
`endif
endmodule
