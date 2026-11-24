// A speculative read channel (--axi-spec, `DEPTH 1 or 2) against the target:
// runs the unthreaded target (`Top` of Driver/Inputs/spec_early: one target
// cycle per clock, a source that always has its next beat from cycle 8 on)
// and the static simulator on an endpoint that offers each frame's read
// inputs before it knows the fires of the `DEPTH frames before: a token holds
// a value for each combination of those fires (index: the frame before in
// the low bit; a value's beat is the one after the beats known taken and
// those fires). The simulator's channels are stalled on +stall=<percent> of
// the host cycles. Compares the output tokens (m_rready, y) from cycle W on;
// prints MATCH with the host cycles a target cycle took, or the first
// difference.
`ifndef DEPTH
`define DEPTH 1
`endif
module tb;
  localparam T = 400, W = 16, D = `DEPTH, V = 1 << D;
  function automatic logic [7:0] beat(int n);
    logic [31:0] v = 32'(n + 1) * 32'h9e3779b9;
    v ^= v >> 15; v *= 32'h2c1b3c6d; v ^= v >> 12;
    return v[7:0];
  endfunction
  function automatic logic [7:0] side(int t);
    logic [31:0] v = 32'(t + 7) * 32'h85ebca6b;
    v ^= v >> 13;
    return v[7:0];
  endfunction
  // The target.
  logic rclk = 0, rrst, rvalid;
  logic [7:0] rdata, rside;
  wire rrdy;
  wire [7:0] ry;
  logic [8:0] ref_o [T];
  bit ref_done = 0;
  Top target(.clk(rclk), .rst(rrst), .m_rvalid(rvalid), .m_rdata(rdata), .m_rid(rside[7:6]),
             .m_rresp(rside[5:4]), .m_rlast(rside[3]), .m_arready(rside[2]),
             .m_awready(rside[1]), .m_wready(rside[0]), .m_rready(rrdy), .y(ry));
  initial begin
    automatic int taken = 0;
    for (int t = 0; t < T; t++) begin
      rrst = t < 4; rvalid = t >= 8; rdata = beat(taken); rside = side(t);
      #1; ref_o[t] = {rrdy, ry};
      if (rvalid && rrdy) taken++;
      rclk = 1; #1; rclk = 0;
    end
    ref_done = 1;
  end
  // The simulator and its endpoint.
  logic clk = 0, hrst = 1;
  always #5 clk = ~clk;
  int cyc = 0, held = 0, stall = 0;
  int it [10];                      // tokens given on each input channel
  int irdy = 0, iy = 0;             // tokens taken from m_rready and y
  bit fired [T + 4];                // m_rvalid & m_rready of a frame
  int nbefore [T + 4];               // beats taken before a frame
  logic [8:0] sim_o [T];
  logic vin [10];
  wire rdy_in [10];
  logic rr, yr;
  wire rv, yv, rb;
  wire [7:0] yb;
  // The frame a channel may be given: every fire up to `DEPTH frames before
  // it is known (the simulator's m_rready tokens taken so far).
  function automatic bit may(int t);
    return t < T && t <= irdy + D - 1 + 1;
  endfunction
  function automatic int known(int t);
    return t >= D ? nbefore[t - D] : 0;
  endfunction
  function automatic logic [V - 1:0] tok_valid(int t);
    return {V{t >= 8}};
  endfunction
  function automatic logic [8 * V - 1:0] tok_data(int t);
    logic [8 * V - 1:0] r;
    for (int i = 0; i < V; i++) r[8 * i +: 8] = beat(known(t) + $countones(i));
    return r;
  endfunction
  wire [7:0] s0 = side(it[2]), s1 = side(it[3]), s2 = side(it[4]), s3 = side(it[5]),
             s4 = side(it[6]), s5 = side(it[7]);
`ifdef DEPTH2
`define AWW(x) {V{x}}
`else
`define AWW(x) x
`endif
  foldsim_sim dut(.hostClock(clk), .hostReset(hrst),
    .rst_valid(vin[8]), .rst_ready(rdy_in[8]), .rst_bits(it[8] < 4),
    .m_rvalid_valid(vin[0]), .m_rvalid_ready(rdy_in[0]), .m_rvalid_bits(tok_valid(it[0])),
    .m_rdata_valid(vin[1]), .m_rdata_ready(rdy_in[1]), .m_rdata_bits(tok_data(it[1])),
    .m_rid_valid(vin[2]), .m_rid_ready(rdy_in[2]), .m_rid_bits({V{s0[7:6]}}),
    .m_rresp_valid(vin[3]), .m_rresp_ready(rdy_in[3]), .m_rresp_bits({V{s1[5:4]}}),
    .m_rlast_valid(vin[4]), .m_rlast_ready(rdy_in[4]), .m_rlast_bits({V{s2[3]}}),
    .m_arready_valid(vin[5]), .m_arready_ready(rdy_in[5]), .m_arready_bits({V{s3[2]}}),
    .m_awready_valid(vin[6]), .m_awready_ready(rdy_in[6]), .m_awready_bits(`AWW(s4[1])),
    .m_wready_valid(vin[7]), .m_wready_ready(rdy_in[7]), .m_wready_bits(`AWW(s5[0])),
    .m_rready_ready(rr), .m_rready_valid(rv), .m_rready_bits(rb),
    .y_ready(yr), .y_valid(yv), .y_bits(yb),
    .profile_finish());
  initial if (!$value$plusargs("stall=%d", stall)) stall = 0;
  always @(negedge clk) begin
    for (int c = 0; c < 9; c++) vin[c] = may(it[c]) && ($urandom % 100 >= stall);
    rr = $urandom % 100 >= stall;
    yr = $urandom % 100 >= stall;
  end
  always @(posedge clk) begin
    cyc <= cyc + 1;
    held <= held + 1;
    if (held == 3) hrst <= 0;
    if (!hrst) begin
      for (int c = 0; c < 9; c++) if (vin[c] && rdy_in[c]) it[c] <= it[c] + 1;
      if (rv && rr && irdy < T) begin
        sim_o[irdy][8] <= rb;
        fired[irdy] = irdy >= 8 && rb;
        nbefore[irdy + 1] = nbefore[irdy] + (fired[irdy] ? 1 : 0);
        irdy <= irdy + 1;
      end
      if (yv && yr && iy < T) begin sim_o[iy][7:0] <= yb; iy <= iy + 1; end
    end
  end
  initial begin
    automatic bit ok = 1;
    nbefore[0] = 0;
    do @(posedge clk); while ((irdy < T || iy < T) && cyc < 2000000);
    wait (ref_done);
    if (irdy < T || iy < T) begin $display("TIMEOUT at %0d, %0d tokens", irdy, iy); $finish; end
    for (int t = W; t < T; t++)
      if (ok && sim_o[t] !== ref_o[t]) begin
        $display("MISMATCH cycle %0d: m_rready %b y %h, target m_rready %b y %h", t, sim_o[t][8],
                 sim_o[t][7:0], ref_o[t][8], ref_o[t][7:0]);
        ok = 0;
      end
    if (ok) $display("MATCH %0d cycles in %0d host cycles, H %0.2f", T - W, cyc, real'(cyc) / T);
    $finish;
  end
endmodule
