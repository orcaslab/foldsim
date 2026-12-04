// Run-time chain depths against the design built at that depth: runs the
// unthreaded target (`Top` of Driver/Inputs/chain_gated, chain_alone or
// chain_both, elaborated with chains and pipelines of `L stages, one target
// cycle per clock) and the static simulator built at their longest
// (`foldsim_sim`, with --runtime-latencies: FOLD, the input
// latency_Unit_fold0; with --runtime-chains: CHAIN0, latency_Unit_chain0)
// with its input at `L, on the same input tokens, the simulator's channels
// stalled on +stall=<percent> of the host cycles. The input token carries
// the target's reset (high in cycles 0-1 and again in 140-142), each unit's
// enable (low an eighth of the cycles) and the data. The output's valid and
// tag bits (its high 16) have a reset and are compared from cycle 1, the
// first after the reset; its data bits (low 16, of registers with none)
// from the cycle after every unit's valid has been seen at its end. Prints
// MATCH or the first difference. With BUBBLES defined, `advance` is low on
// +bubble=<percent> of the host cycles.
module tb;
  localparam T = 300;
  function automatic logic [20:0] stim(int t);
    logic [31:0] v = 32'(t) * 32'h9e3779b9;
    logic [3:0] en;
    v ^= v >> 15; v *= 32'h2c1b3c6d; v ^= v >> 12;
    for (int k = 0; k < 4; k++) en[k] = v[16 + 3 * k +: 3] != 0;
    return {t < 2 || (t >= 140 && t < 143), en, v[15:0]};
  endfunction
  logic rclk = 0;
  logic [20:0] ri;
  wire [31:0] ro;
  logic [31:0] ref_o [T];
  bit ref_done = 0;
  Top target(.clk(rclk), .i(ri), .o(ro));
  initial begin
    for (int t = 0; t < T; t++) begin
      ri = stim(t);
      #1; ref_o[t] = ro; rclk = 1; #1; rclk = 0;
    end
    ref_done = 1;
  end
  logic clk = 0, rst = 1;
  always #5 clk = ~clk;
  int ix = 0, iy = 0, cyc = 0;
  logic [31:0] sim_o [T];
  logic vx, yr;
  wire xr, yv;
  wire [31:0] yb;
  logic adv;
  foldsim_sim dut(.hostClock(clk), .hostReset(rst),
    .i_valid(vx), .i_bits(stim(ix)), .i_ready(xr),
    .o_ready(yr), .o_valid(yv), .o_bits(yb),
`ifdef BUBBLES
    .advance(adv),
`endif
`ifdef FOLD
    .latency_Unit_fold0(`L),
`endif
`ifdef CHAIN0
    .latency_Unit_chain0(`L),
`endif
    .profile_finish());
  int stall = 0, bubble = 0;
  initial if (!$value$plusargs("stall=%d", stall)) stall = 0;
  initial if (!$value$plusargs("bubble=%d", bubble)) bubble = 0;
  always @(negedge clk) begin
    vx = ix < T && ($urandom % 100 >= stall);
    yr = $urandom % 100 >= stall;
    adv = $urandom % 100 >= bubble;
  end
  int held = 0;
  always @(posedge clk) begin
    cyc <= cyc + 1;
    held <= held + 1;
    if (held == 3) rst <= 0;
    if (!rst) begin
      if (vx && xr) ix <= ix + 1;
      if (yv && yr && iy < T) begin sim_o[iy] <= yb; iy <= iy + 1; end
    end
  end
  initial begin
    automatic bit ok = 1;
    automatic logic [3:0] seen = 0;
    automatic int data = 0;
    do @(posedge clk); while (iy < T && cyc < 2000000);
    wait (ref_done);
    if (iy < T) begin $display("TIMEOUT at %0d tokens", iy); $finish; end
    for (int t = 1; t < T; t++) begin
      if (ok && sim_o[t][31:16] !== ref_o[t][31:16]) begin
        $display("MISMATCH cycle %0d: valid/tag %h, target %h", t, sim_o[t][31:16], ref_o[t][31:16]); ok = 0;
      end
      if (ok && &seen && sim_o[t][15:0] !== ref_o[t][15:0]) begin
        $display("MISMATCH cycle %0d: data %h, target %h", t, sim_o[t][15:0], ref_o[t][15:0]); ok = 0;
      end
      if (&seen) data++;
      seen |= ref_o[t][19:16];
    end
    if (ok) $display("MATCH %0d cycles (%0d with data) in %0d host cycles", T - 1, data, cyc);
    $finish;
  end
endmodule
