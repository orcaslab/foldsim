// A run-time parameter of the simulator against the design built at that
// value: runs the unthreaded target (`Top`, 16 bits in and out, elaborated at
// the value the test defines, one target cycle per clock) and the static
// simulator built once (`foldsim_sim`) with its input `RTPORT at `RTVAL (and
// `RTPORT2 at `RTVAL2, if defined), on the same input tokens, the simulator's
// channels stalled on +stall=<percent> of the host cycles, and compares the
// output tokens from cycle W on. The target's reset (bit 15 of its input) is
// held for the first `RESET cycles (2 by default). Prints MATCH with the host
// cycles a target cycle took (H: the frame), or the first difference. With
// BUBBLES defined, `advance` is low on +bubble=<percent> of the host cycles.
// With UNLISTED defined (the simulator's output `<port>_unlisted`): a value
// the simulator was not built for must start no frame and hold that output
// high (UNLISTED after 300 host cycles, with the tokens out), and a value it
// was built for must never raise it.
`ifndef RESET
`define RESET 2
`endif
`ifndef WARM
`define WARM 3
`endif
module tb;
  localparam T = 400, W = `WARM;
  function automatic logic [15:0] stim_x(int t);
    logic [31:0] v = 32'(t) * 32'h9e3779b9;
    v ^= v >> 15; v *= 32'h2c1b3c6d; v ^= v >> 12;
    // (The reset again, rarely, once the state is away from its start.)
    return {t < `RESET || v[31:24] == 8'h3c, v[14:0]};
  endfunction
  logic rclk = 0;
  logic [15:0] rx;
  wire [15:0] ry;
  logic [15:0] ref_y [T];
  bit ref_done = 0;
  Top target(.clk(rclk), .x(rx), .y(ry));
  initial begin
    for (int t = 0; t < T; t++) begin
      rx = stim_x(t);
      #1; ref_y[t] = ry; rclk = 1; #1; rclk = 0;
    end
    ref_done = 1;
  end
  logic clk = 0, rst = 1;
  always #5 clk = ~clk;
  int ix = 0, iy = 0, cyc = 0;
  logic [15:0] sim_y [T];
  logic vx, yr;
  wire xr, yv;
  wire [15:0] yb;
  logic adv;
`ifdef UNLISTED
  wire unlisted;
`endif
  foldsim_sim dut(.hostClock(clk), .hostReset(rst),
    .x_valid(vx), .x_bits(stim_x(ix)), .x_ready(xr),
    .y_ready(yr), .y_valid(yv), .y_bits(yb),
`ifdef BUBBLES
    .advance(adv),
`endif
    .`RTPORT(`RTVAL),
`ifdef RTPORT2
    .`RTPORT2(`RTVAL2),
`endif
`ifdef UNLISTED
    .`UNLISTED(unlisted),
`endif
    .profile_finish());
`ifdef UNLISTED
  bit low_seen = 0, high_seen = 0;
  always @(posedge clk) if (!rst) begin
    if (unlisted) high_seen <= 1; else low_seen <= 1;
    if (cyc == 300 && high_seen && !low_seen) begin
      $display("UNLISTED after %0d host cycles: %0d tokens out", cyc, iy); $finish;
    end
  end
`else
  bit high_seen = 0;
`endif
  int stall = 0, bubble = 0;
  initial if (!$value$plusargs("stall=%d", stall)) stall = 0;
  initial if (!$value$plusargs("bubble=%d", bubble)) bubble = 0;
  always @(negedge clk) begin
    vx = ix < T && ($urandom % 100 >= stall);
    yr = $urandom % 100 >= stall;
    adv = $urandom % 100 >= bubble;
  end
  // The parameter is held for a few host cycles before the reset falls.
  int held = 0;
  always @(posedge clk) begin
    cyc <= cyc + 1;
    held <= held + 1;
    if (held == 3) rst <= 0;
    if (!rst) begin
      if (vx && xr) ix <= ix + 1;
      if (yv && yr && iy < T) begin sim_y[iy] <= yb; iy <= iy + 1; end
    end
  end
  initial begin
    automatic bit ok = 1;
    do @(posedge clk); while (iy < T && cyc < 2000000);
    wait (ref_done);
    if (iy < T) begin $display("TIMEOUT at %0d tokens", iy); $finish; end
    for (int t = W; t < T; t++)
      if (ok && sim_y[t] !== ref_y[t]) begin
        $display("MISMATCH cycle %0d: %h, target %h", t, sim_y[t], ref_y[t]); ok = 0;
      end
    if (ok && high_seen) begin $display("MISMATCH: the unlisted output high at a listed value"); ok = 0; end
    if (ok) $display("MATCH %0d cycles in %0d host cycles, H %0.2f", T - W, cyc, real'(cyc) / T);
    $finish;
  end
endmodule
