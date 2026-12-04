// The RTL reference of a run-time enable: `Top` (clk, rst, x[7:0], y[7:0])
// elaborated at one value of the parameter (a -D of the build), run for T
// target cycles from a reset of R cycles on the stimulus of +seed=<k>; writes
// y of every cycle, in hex, to +out=<file>. tb_enable.sv compares the
// simulator against these, one file a segment of its run.
module tb_enable_ref;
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
  int seed = 0, fd;
  string out;
  initial begin
    if (!$value$plusargs("seed=%d", seed)) seed = 0;
    if (!$value$plusargs("out=%s", out)) out = "ref.txt";
    fd = $fopen(out, "w");
    for (int t = 0; t < T; t++) begin
      rst = t < R;
      x = stim_x(seed, t);
      #1; $fdisplay(fd, "%h", y); clk = 1; #1; clk = 0;
    end
    $fclose(fd);
    $finish;
  end
endmodule
