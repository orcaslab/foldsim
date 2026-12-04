// Run-time instance counts against the design built at those counts, for a
// design of two outputs (y, z) and up to two counts: runs the unthreaded
// target (`Top`, elaborated with `N and, where the design has it, `M; one
// target cycle per clock) and the static simulator built at the largest
// values (`foldsim_sim`, with --runtime-counts) with its count inputs at
// those values -- count_<`MODEL_N> at `N (count_Leaf by default; none with
// ONLY_M defined; the input `PARAM_PORT instead, if defined, at `PARAM_VAL,
// `N by default; with UNLISTED, the simulator's output of that name, as
// tb_param.sv checks it) and, with `MODEL_M defined, count_<`MODEL_M> at `M -- on
// the same input tokens, the
// simulator's channels stalled on +stall=<percent> of the host cycles, and
// compares the output tokens from cycle W on (the designs' registers have
// no reset; `WARM cycles, 24 by default). With `LATENCY defined, the
// simulator's latency input of that name is at `L; with `RTPORT defined,
// the simulator's input of that name (a run-time size) is at `RTVAL. Prints MATCH with the host cycles a target cycle took (H: the
// frame), or the first difference. With BUBBLES defined, `advance` is low on
// +bubble=<percent> of the host cycles.
`ifndef MODEL_N
`define MODEL_N Leaf
`endif
`define COUNT_PORT(model) count_``model
module tb;
`ifndef WARM
`define WARM 24
`endif
  localparam T = 200, W = `WARM;
  function automatic logic [7:0] stim_x(int t);
    logic [31:0] v = 32'(t) * 32'h9e3779b9;
    v ^= v >> 15; v *= 32'h2c1b3c6d; v ^= v >> 12;
    return v[7:0];
  endfunction
  logic rclk = 0;
  logic [7:0] rx;
  wire [7:0] ry, rz;
  logic [15:0] ref_o [T];
  bit ref_done = 0;
  Top target(.clk(rclk), .x(rx), .y(ry), .z(rz));
  initial begin
    for (int t = 0; t < T; t++) begin
      rx = stim_x(t);
      #1; ref_o[t] = {rz, ry}; rclk = 1; #1; rclk = 0;
    end
    ref_done = 1;
  end
  logic clk = 0, rst = 1;
  always #5 clk = ~clk;
  int ix = 0, iy = 0, iz = 0, cyc = 0;
  logic [7:0] sim_y [T], sim_z [T];
  logic vx, yr, zr;
  wire xr, yv, zv;
  wire [7:0] yb, zb;
  logic adv;
`ifdef UNLISTED
  wire unlisted;
`endif
`ifndef PARAM_VAL
`define PARAM_VAL `N
`endif
  foldsim_sim dut(.hostClock(clk), .hostReset(rst),
    .x_valid(vx), .x_bits(stim_x(ix)), .x_ready(xr),
    .y_ready(yr), .y_valid(yv), .y_bits(yb),
    .z_ready(zr), .z_valid(zv), .z_bits(zb),
`ifdef BUBBLES
    .advance(adv),
`endif
`ifdef PARAM_PORT
    .`PARAM_PORT(`PARAM_VAL),
`elsif ONLY_M
`else
    .`COUNT_PORT(`MODEL_N)(`N),
`endif
`ifdef LATENCY
    .`LATENCY(`L),
`endif
`ifdef MODEL_M
    .`COUNT_PORT(`MODEL_M)(`M),
`endif
`ifdef RTPORT
    .`RTPORT(`RTVAL),
`endif
`ifdef UNLISTED
    .`UNLISTED(unlisted),
`endif
    .profile_finish());
`ifdef UNLISTED
  // (As tb_param.sv: a value the port does not list starts no frame.)
  bit low_seen = 0, high_seen = 0;
  always @(posedge clk) if (!rst) begin
    if (unlisted) high_seen <= 1; else low_seen <= 1;
    if (cyc == 300 && high_seen && !low_seen) begin
      $display("UNLISTED after %0d host cycles: %0d tokens out", cyc, iy + iz); $finish;
    end
  end
`endif
  int stall = 0, bubble = 0;
  initial if (!$value$plusargs("stall=%d", stall)) stall = 0;
  initial if (!$value$plusargs("bubble=%d", bubble)) bubble = 0;
  always @(negedge clk) begin
    vx = ix < T && ($urandom % 100 >= stall);
    yr = $urandom % 100 >= stall;
    zr = $urandom % 100 >= stall;
    adv = $urandom % 100 >= bubble;
  end
  // The counts are held for a few host cycles before the reset falls.
  int held = 0;
  always @(posedge clk) begin
    cyc <= cyc + 1;
    held <= held + 1;
    if (held == 3) rst <= 0;
    if (!rst) begin
      if (vx && xr) ix <= ix + 1;
      if (yv && yr && iy < T) begin sim_y[iy] <= yb; iy <= iy + 1; end
      if (zv && zr && iz < T) begin sim_z[iz] <= zb; iz <= iz + 1; end
    end
  end
  initial begin
    automatic bit ok = 1;
    do @(posedge clk); while ((iy < T || iz < T) && cyc < 2000000);
    wait (ref_done);
    if (iy < T || iz < T) begin $display("TIMEOUT at %0d, %0d tokens", iy, iz); $finish; end
    for (int t = W; t < T; t++)
      if (ok && {sim_z[t], sim_y[t]} !== ref_o[t]) begin
        $display("MISMATCH cycle %0d: y %h z %h, target y %h z %h", t, sim_y[t], sim_z[t],
                 ref_o[t][7:0], ref_o[t][15:8]);
        ok = 0;
      end
    if (ok) $display("MATCH %0d cycles in %0d host cycles, H %0.2f", T - W, cyc, real'(cyc) / T);
    $finish;
  end
endmodule
