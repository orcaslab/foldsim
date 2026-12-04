// Several run-time inputs switched in one run, against the RTL at each
// configuration: the static simulator (`foldsim_sim`; a design of clk, rst,
// x[7:0], y[7:0]) runs segments one after another, segment k with its
// run-time inputs at +c<k>_<j>=<number> (j = 0 .. `CFG_N - 1, the inputs in
// the order of the macro `CFG_PORTS(c)`, which connects input j to c[j]: a
// file switch_ports.vh on the include path defines CFG_N and CFG_PORTS),
// held in reset (hostReset) while they change; then T target cycles, the
// target's own reset (the channel rst) high in the first R, on the stimulus
// of seed +s<k>. Each segment's outputs are compared with the RTL
// elaborated at that configuration on the same stimulus (tb_enable_ref.sv's
// file +ref<k>=<file>) from cycle R on. Channels stalled on +stall=<percent>
// of the host cycles. Prints a MATCH line a segment with the host cycles a
// target cycle took, or the first difference.
`include "switch_ports.vh"
module tb;
  localparam T = 300, R = 3;
  function automatic logic [7:0] stim_x(int seed, int t);
    logic [31:0] v = 32'(t + 1000 * seed) * 32'h9e3779b9;
    v ^= v >> 15; v *= 32'h2c1b3c6d; v ^= v >> 12;
    return v[7:0];
  endfunction
  logic clk = 0, rst = 1;
  always #5 clk = ~clk;
  int seg = 0, sd = 0, ix = 0, ir = 0, iy = 0, cyc = 0, start = 0, stall = 0, segments = 1, v = 0;
  logic vx, vr, yr;
  wire xr, rr, yv;
  wire [7:0] yb;
  logic [7:0] got [T];
  logic [7:0] want [T];
  logic [31:0] cfg [`CFG_N];
  logic [31:0] next [`CFG_N];
  initial for (int j = 0; j < `CFG_N; j++) cfg[j] = 0;
  foldsim_sim dut(.hostClock(clk), .hostReset(rst),
    .rst_valid(vr), .rst_bits(ir < R), .rst_ready(rr),
    .x_valid(vx), .x_bits(stim_x(sd, ix)), .x_ready(xr),
    .y_ready(yr), .y_valid(yv), .y_bits(yb),
    `CFG_PORTS(cfg)
    .profile_finish());
  initial if (!$value$plusargs("stall=%d", stall)) stall = 0;
  initial if (!$value$plusargs("segments=%d", segments)) segments = 1;
  always @(negedge clk) begin
    vx = ix < T && ($urandom % 100 >= stall);
    vr = ir < T && ($urandom % 100 >= stall);
    yr = $urandom % 100 >= stall;
  end
  always @(posedge clk) begin
    cyc <= cyc + 1;
    if (!rst) begin
      if (vx && xr) ix <= ix + 1;
      if (vr && rr) ir <= ir + 1;
      if (yv && yr && iy < T) begin got[iy] <= yb; iy <= iy + 1; end
    end
  end
  initial begin
    automatic bit ok = 1;
    string name, file, what;
    for (seg = 0; seg < segments && ok; seg++) begin
      what = "";
      for (int j = 0; j < `CFG_N; j++) begin
        $sformat(name, "c%0d_%0d=%%d", seg, j);
        if (!$value$plusargs(name, v)) begin $display("no +c%0d_%0d", seg, j); $finish; end
        next[j] = v;
        $sformat(what, "%s%s%0d", what, j ? "," : "", v);
      end
      $sformat(name, "s%0d=%%d", seg);
      if (!$value$plusargs(name, sd)) sd = seg;
      $sformat(name, "ref%0d=%%s", seg);
      if (!$value$plusargs(name, file)) begin $display("no +ref%0d", seg); $finish; end
      $readmemh(file, want);
      // The switch: the simulator held in reset while its inputs change.
      @(posedge clk); rst <= 1;
      @(posedge clk); for (int j = 0; j < `CFG_N; j++) cfg[j] <= next[j]; ix <= 0; ir <= 0; iy <= 0;
      repeat (4) @(posedge clk);
      rst <= 0;
      start = cyc;
      do @(posedge clk); while (iy < T && cyc - start < 2000000);
      if (iy < T) begin $display("TIMEOUT segment %0d at %0d tokens", seg, iy); $finish; end
      for (int t = R; t < T; t++)
        if (ok && got[t] !== want[t]) begin
          $display("MISMATCH segment %0d (%s) cycle %0d: %h, target %h", seg, what, t, got[t], want[t]);
          ok = 0;
        end
      if (ok) $display("MATCH segment %0d at %s: %0d cycles in %0d host cycles, H %0.2f", seg, what,
                       T - R, cyc - start, real'(cyc - start) / T);
    end
    $finish;
  end
endmodule
