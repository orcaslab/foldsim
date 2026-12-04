// FOLDSIM_PROFILE. The RTL reference of a run of tb_prof_swap.sv's segments:
// `Top` (clk, rst, x[7:0], y[7:0]) elaborated at one value (a -D of the
// build), run for T target cycles from a reset of R cycles on the stimulus of
// +seed=<k> (tb_enable_ref.sv's). Writes y of every cycle, in hex, to
// +out=<file>, and at every target cycle T with ((T ^ +phase) & +mask) == 0
// the target's observers to <+dir>/ref.csv (`ref_dump.svh`:
// foldsim_profile.py refgen), from zero at the start, as the simulator's reset
// starts them.
module tb_prof_ref;
  localparam T = 300, R = 3;
  function automatic logic [7:0] stim_x(int seed, int t);
    logic [31:0] v = 32'(t + 1000 * seed) * 32'h9e3779b9;
    v ^= v >> 15; v *= 32'h2c1b3c6d; v ^= v >> 12;
    return v[7:0];
  endfunction
  logic clk = 0, rst;
  logic [7:0] x;
  wire [7:0] y;
  Top target(.clk, .rst, .x, .y);
`include "ref_dump.svh"
  int seed = 0, mask = 15, phase = 0, fd, pfd;
  string out, dir;
  initial begin
    if (!$value$plusargs("seed=%d", seed)) seed = 0;
    if (!$value$plusargs("mask=%d", mask)) mask = 15;
    if (!$value$plusargs("phase=%d", phase)) phase = 0;
    if (!$value$plusargs("out=%s", out)) out = "ref.txt";
    if (!$value$plusargs("dir=%s", dir)) dir = ".";
    fd = $fopen(out, "w");
    pfd = $fopen({dir, "/ref.csv"}, "w");
    prof_ref_zero();
    for (int t = 0; t < T; t++) begin
      rst = t < R;
      x = stim_x(seed, t);
      #1; $fdisplay(fd, "%h", y); clk = 1; #1; clk = 0;
      if ((((t + 1) ^ phase) & mask & 16'hffff) == 0) prof_ref_dump(pfd, (t + 1) & 16'hffff);
    end
    $fclose(fd);
    $fclose(pfd);
    $finish;
  end
endmodule
