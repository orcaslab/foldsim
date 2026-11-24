// A row of processing elements (Driver/Inputs/lane_split/perow.sv) at a
// run-time number of PEs, against the design elaborated at that number: runs
// the target (`PeRow` at `N PEs) and the static simulator (`foldsim_sim`,
// built at the most PEs, its count inputs `COUNT at `N) on the same commands,
// the target's reset at the start and twice mid-run, the channels stalled on
// +stall=<percent> of the host cycles, and compares the output tokens from the
// cycle the reset has cleared the accumulators. Prints MATCH, or the first
// difference.
`ifndef COUNT
`define COUNT
`endif
// (Another top with the same ports: -DTOP=<module>.)
`ifndef TOP
`define TOP PeRow
`endif
module tb;
  localparam T = 3000;
  function automatic logic [29:0] stim(int t);   // {reset, op, waddr, wdata, x_in}
    logic [31:0] v = 32'(t) * 32'h9e3779b9;
    v ^= v >> 15; v *= 32'h2c1b3c6d; v ^= v >> 12;
    return {(t < 3) || (t >= 1000 && t < 1002) || (t == 2001),
            (v[31:28] == 0) ? 2'd3 : v[27:26] == 0 ? 2'd1 : v[25] ? 2'd2 : 2'd0, v[24:22], v[21:6], v[7:0]};
  endfunction
  logic rclk = 0, rreset; logic [1:0] rop; logic [2:0] rwa; logic [15:0] rwd; logic [7:0] rx;
  wire [31:0] rtotal; wire rneg;
  logic [32:0] ref_o [T]; bit ref_done = 0;
  `TOP target (.clk(rclk), .reset(rreset), .op(rop), .waddr(rwa), .wdata(rwd), .x_in(rx),
                .total(rtotal), .neg(rneg));
  initial begin
    for (int t = 0; t < T; t++) begin
      {rreset, rop, rwa, rwd, rx} = stim(t);
      #1; ref_o[t] = {rtotal, rneg}; rclk = 1; #1; rclk = 0;
    end
    ref_done = 1;
  end
  logic clk = 0, rst = 1; always #5 clk = ~clk;
  int ir = 0, i1 = 0, i2 = 0, i3 = 0, i4 = 0, o0 = 0, o1 = 0, cyc = 0, stall = 0, live = 0;
  logic vr, v1, v2, v3, v4, r0, r1; wire rr, c1, c2, c3, c4, w0, w1, b1; wire [31:0] b0;
  logic [31:0] s_total [T]; logic s_neg [T];
  foldsim_sim dut (.hostClock(clk), .hostReset(rst), .profile_finish(),
    .reset_valid(vr), .reset_bits(stim(ir)[29]), .reset_ready(rr),
    .op_valid(v1), .op_bits(stim(i1)[28:27]), .op_ready(c1),
    .waddr_valid(v2), .waddr_bits(stim(i2)[26:24]), .waddr_ready(c2),
    .wdata_valid(v3), .wdata_bits(stim(i3)[23:8]), .wdata_ready(c3),
    .x_in_valid(v4), .x_in_bits(stim(i4)[7:0]), .x_in_ready(c4),
    .total_ready(r0), .total_valid(w0), .total_bits(b0), .neg_ready(r1), .neg_valid(w1), .neg_bits(b1)`COUNT);
  initial if (!$value$plusargs("stall=%d", stall)) stall = 0;
  always @(negedge clk) begin
    vr = ir < T && ($urandom % 100 >= stall); v1 = i1 < T && ($urandom % 100 >= stall);
    v2 = i2 < T && ($urandom % 100 >= stall); v3 = i3 < T && ($urandom % 100 >= stall);
    v4 = i4 < T && ($urandom % 100 >= stall);
    r0 = $urandom % 100 >= stall; r1 = $urandom % 100 >= stall;
  end
  int held = 0;
  always @(posedge clk) begin
    cyc <= cyc + 1; held <= held + 1; if (held == 3) rst <= 0;
    if (!rst) begin
      if (vr && rr) ir <= ir + 1; if (v1 && c1) i1 <= i1 + 1; if (v2 && c2) i2 <= i2 + 1;
      if (v3 && c3) i3 <= i3 + 1; if (v4 && c4) i4 <= i4 + 1;
      if (w0 && r0 && o0 < T) begin s_total[o0] <= b0; o0 <= o0 + 1; end
      if (w1 && r1 && o1 < T) begin s_neg[o1] <= b1; o1 <= o1 + 1; end
    end
  end
  initial begin
    automatic bit ok = 1;
    do @(posedge clk); while ((o0 < T || o1 < T) && cyc < 4000000);
    wait (ref_done);
    if (o0 < T || o1 < T) begin $display("TIMEOUT at %0d %0d tokens", o0, o1); $finish; end
    for (int t = 4; t < T; t++) begin   // (the accumulators cleared)
      automatic logic [32:0] r = ref_o[t];
      if (r[32:1] != 0) live++;
      if (ok && (s_total[t] !== r[32:1] || s_neg[t] !== r[0])) begin
        $display("MISMATCH cycle %0d: sim %h %b, target %h %b", t, s_total[t], s_neg[t], r[32:1], r[0]); ok = 0;
      end
    end
    if (ok) $display("MATCH N=%0d: %0d target cycles (%0d with a total) in %0d host cycles, H %0.2f", `N, T - 1, live, cyc, real'(cyc) / T);
    $finish;
  end
endmodule
