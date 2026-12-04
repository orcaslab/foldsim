// FOLDSIM_PROFILE with FOLDSCOUT_PR: a reconfigurable class's backends swapped
// in one simulation. The static simulator (`foldsim_sim`, built with
// --profile --reconfigurable, the class's copy external) beside a module of
// the copy's name that holds every region and gives the outputs of the one
// loaded (reconfig_swap.py: `swap_pkg::loaded`). Segments as tb_enable.sv's:
// segment k loads the region of +v<k>=<value> and sets the run-time input
// `PARAM_PORT to it while the simulator is held in reset (hostReset), then
// runs T target cycles (the target's reset in the first R) on the stimulus of
// seed +s<k>; its outputs are compared with +ref<k> (tb_prof_ref.sv's y), and
// its profile stream is written to <+dir>/profile_<k>.hex for `foldsim_profile.py
// decode --value` against tb_prof_ref.sv's ref.csv at that value. Before the
// next swap the stream is drained (the host reads the profile before it
// swaps). With +region<k>=<value> the region loaded differs from the input's
// value (the guard: no frame starts). Channels stalled on +stall=<percent>.
module tb;
  localparam T = 300, R = 3;
  function automatic logic [7:0] stim_x(int seed, int t);
    logic [31:0] v = 32'(t + 1000 * seed) * 32'h9e3779b9;
    v ^= v >> 15; v *= 32'h2c1b3c6d; v ^= v >> 12;
    return v[7:0];
  endfunction
  logic clk = 0, rst = 1;
  always #5 clk = ~clk;
  int seg = 0, sd = 0, ix = 0, ir = 0, iy = 0, cyc = 0, start = 0, stall = 0, segments = 1, value = 0, region = 0;
  int mask = 15, phase = 0;
  logic vx, vr, yr, pr;
  wire xr, rr, yv, pv, lost;
  wire [7:0] yb;
  wire [63:0] pb;
  wire [31:0] lostn;
  logic [7:0] got [T];
  logic [7:0] want [T];
  logic [`PARAM_W-1:0] param = 0;
  string dir = ".";
  initial if (!$value$plusargs("dir=%s", dir)) dir = ".";
  initial if (!$value$plusargs("mask=%d", mask)) mask = 15;
  initial if (!$value$plusargs("phase=%d", phase)) phase = 0;
  foldsim_sim dut(.hostClock(clk), .hostReset(rst),
    .rst_valid(vr), .rst_bits(ir < R), .rst_ready(rr),
    .x_valid(vx), .x_bits(stim_x(sd, ix)), .x_ready(xr),
    .y_ready(yr), .y_valid(yv), .y_bits(yb),
    .`PARAM_PORT(param), .`PARAM_PORT``_unlisted(),
    .prof_enable(1'b1), .prof_mask(16'(mask)), .prof_phase(16'(phase)),
    .prof_ready(pr), .prof_valid(pv), .prof_bits(pb), .prof_lost(lost), .prof_lost_count(lostn),
    .profile_finish());
  initial if (!$value$plusargs("stall=%d", stall)) stall = 0;
  initial if (!$value$plusargs("segments=%d", segments)) segments = 1;
  always @(negedge clk) begin
    vx = ix < T && ($urandom % 100 >= stall);
    vr = ir < T && ($urandom % 100 >= stall);
    yr = $urandom % 100 >= stall;
    pr = $urandom % 100 >= stall;
  end
  int pfd = 0;
  always @(posedge clk) begin
    cyc <= cyc + 1;
    if (!rst) begin
      if (vx && xr) ix <= ix + 1;
      if (vr && rr) ir <= ir + 1;
      if (yv && yr && iy < T) begin got[iy] <= yb; iy <= iy + 1; end
      if (pv && pr) $fdisplay(pfd, "%016x", pb);
    end
  end
  initial begin
    automatic bit ok = 1;
    string name, file;
    for (seg = 0; seg < segments && ok; seg++) begin
      $sformat(name, "v%0d=%%d", seg);
      if (!$value$plusargs(name, value)) begin $display("no +v%0d", seg); $finish; end
      $sformat(name, "region%0d=%%d", seg);
      if (!$value$plusargs(name, region)) region = value;
      $sformat(name, "s%0d=%%d", seg);
      if (!$value$plusargs(name, sd)) sd = seg;
      $sformat(name, "ref%0d=%%s", seg);
      if (!$value$plusargs(name, file)) begin $display("no +ref%0d", seg); $finish; end
      $readmemh(file, want);
      // The swap: the simulator held in reset while the region is loaded and the value changes.
      @(posedge clk); rst <= 1;
      @(posedge clk); param <= value; swap_pkg::loaded = region; ix <= 0; ir <= 0; iy <= 0;
      if (pfd) $fclose(pfd);
      pfd = $fopen($sformatf("%s/profile_%0d.hex", dir, seg), "w");
      repeat (4) @(posedge clk);
      rst <= 0;
      start = cyc;
      do @(posedge clk); while (iy < T && cyc - start < 200000);
      if (iy < T) begin $display("TIMEOUT segment %0d at %0d tokens", seg, iy); $finish; end
      // The host reads the profile before the next swap: the stream drained.
      repeat (2000) @(posedge clk);
      for (int t = R; t < T; t++)
        if (ok && got[t] !== want[t]) begin
          $display("MISMATCH segment %0d (%0d) cycle %0d: %h, target %h", seg, value, t, got[t], want[t]);
          ok = 0;
        end
      if (ok) $display("MATCH segment %0d at %0d: %0d cycles in %0d host cycles, lost %0d", seg, value,
                       T - R, cyc - start, lostn);
    end
    $fclose(pfd);
    $finish;
  end
endmodule
