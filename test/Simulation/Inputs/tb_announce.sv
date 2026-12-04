// announced-env against the design, in a closed loop: the unthreaded target
// (`Top` of Driver/Inputs/count_envmem, elaborated with `N leaves) run with
// its environment -- a 16-row memory with a registered read, read-first: the
// read data of a cycle is the row the request before named -- one target
// cycle per clock; and the static simulator built with announced-env against
// the same memory as an endpoint on the kernel's token ends
// (shell/rtl/foldsim_token.sv, unstaged, or staged with STAGED): it takes
// the request's tokens, finishes its cycle, offers its next read data in the
// host cycle after and says so on `rdata_soon` as it finishes. The reset is
// a second endpoint's, which finishes on its own and announces nothing (as
// the kernel's control endpoint). The memory endpoint's offer waits on
// +stall=<percent> of the host cycles (known a host cycle ahead, as an
// endpoint's state is), its announcement is left out on +quiet=<percent> of
// its finishes (an endpoint that cannot tell: the token then counts when it
// is offered), and the simulator's request handshakes are closed on
// +close=<percent> of the host cycles. Compares every request from cycle 2
// on (the target is in reset for two cycles, and its registers have no
// power-on value). Prints MATCH with the host cycles a target cycle took (H:
// the frame), or the first difference. With COUNT the simulator's
// `count_Leaf` is `N; with BUBBLES, `advance` is low on +bubble=<percent> of
// the host cycles; with NOSOON the simulator has no `_soon` ports (built
// without announced-env).
`ifndef T_CYCLES
`define T_CYCLES 400
`endif
module tb;
  localparam T = `T_CYCLES, W = 2;
`ifdef STAGED
  localparam S = 1;
`else
  localparam S = 0;
`endif
  typedef struct packed { logic we; logic [3:0] addr; logic [7:0] wdata; } req_t;
  // The target and its memory.
  logic rclk = 0, rreset = 1;
  logic [7:0] rmem [16], rrd = 8'h5a;
  req_t rq, ref_q [T];
  bit ref_done = 0;
  Top target(.clk(rclk), .reset(rreset), .rdata(rrd), .we(rq.we), .addr(rq.addr), .wdata(rq.wdata));
  initial begin
    for (int i = 0; i < 16; i++) rmem[i] = 8'(i * 37 + 11);
    for (int t = 0; t < T; t++) begin
      automatic req_t q;
      rreset = t < W;
      #1; q = rq; ref_q[t] = q;
      rclk = 1; #1; rclk = 0;
      if (t >= W) begin
        rrd = rmem[q.addr];
        if (q.we) rmem[q.addr] = q.wdata;
      end
    end
    ref_done = 1;
  end
  // The simulator and its endpoints.
  logic clk = 0, rst = 1;
  always #5 clk = ~clk;
  int n = 0, nr = 0, cyc = 0, first = 0;
  logic [7:0] mem [16], rd = 8'h5a;
  req_t sim_q [T], q, qb;
  wire [2:0] qv, qr, have;
  wire rdv, rdr, done, finish, resv, resr, rdone;
  logic ok = 0, ok_n = 0, tell = 0, open = 0, adv = 1;
  // (Its next read data is offered the host cycle after the finish if the
  // endpoint is not stalled then.)
  wire soon = finish & ok_n & tell;
  foldsim_token_in #(1, S) t_we (clk, rst, qv[0] & open, qr[0], qb.we,    finish, have[0], q.we);
  foldsim_token_in #(4, S) t_ad (clk, rst, qv[1] & open, qr[1], qb.addr,  finish, have[1], q.addr);
  foldsim_token_in #(8, S) t_wd (clk, rst, qv[2] & open, qr[2], qb.wdata, finish, have[2], q.wdata);
  foldsim_token_out #(S)   o_rd (clk, rst, rdv, rdr, ok, finish, done);
  assign finish = (&have) & done & ~rst;
  // The reset's endpoint: a token a target cycle, on its own.
  wire rfired;
  foldsim_token_out #(1)   o_rs (clk, rst, resv, resr, 1'b1, rdone, rfired);
  assign rdone = rfired & ~rst;
  foldsim_sim dut(.hostClock(clk), .hostReset(rst),
    .reset_valid(resv), .reset_bits(nr < W), .reset_ready(resr),
    .rdata_valid(rdv), .rdata_bits(rd), .rdata_ready(rdr),
`ifndef NOSOON
    .reset_soon(1'b0), .rdata_soon(soon),
`endif
    .we_ready(qr[0] & open), .we_valid(qv[0]), .we_bits(qb.we),
    .addr_ready(qr[1] & open), .addr_valid(qv[1]), .addr_bits(qb.addr),
    .wdata_ready(qr[2] & open), .wdata_valid(qv[2]), .wdata_bits(qb.wdata),
`ifdef BUBBLES
    .advance(adv),
`endif
`ifdef COUNT
    .count_Leaf(`N),
`endif
    .profile_finish());
  int stall = 0, quiet = 0, close = 0, bubble = 0;
  initial if (!$value$plusargs("stall=%d", stall)) stall = 0;
  initial if (!$value$plusargs("quiet=%d", quiet)) quiet = 0;
  initial if (!$value$plusargs("close=%d", close)) close = 0;
  initial if (!$value$plusargs("bubble=%d", bubble)) bubble = 0;
  initial for (int i = 0; i < 16; i++) mem[i] = 8'(i * 37 + 11);
  always @(negedge clk) begin
    ok_n = $urandom % 100 >= stall;
    tell = $urandom % 100 >= quiet;
    open = $urandom % 100 >= close;
    adv = $urandom % 100 >= bubble;
  end
  int held = 0;
  always @(posedge clk) begin
    cyc <= cyc + 1;
    held <= held + 1;
    if (held == 3) rst <= 0;
    ok <= ok_n & ~rst;
    if (rdone) nr <= nr + 1;
    if (finish) begin
      if (n < T) sim_q[n] <= q;
      if (n == 0) first <= cyc;
      if (n >= W) begin
        rd <= mem[q.addr];
        if (q.we) mem[q.addr] <= q.wdata;
      end
      n <= n + 1;
    end
  end
  initial begin
    automatic bit good = 1;
    do @(posedge clk); while (n < T && cyc < 2000000);
    wait (ref_done);
    if (n < T) begin $display("TIMEOUT at %0d tokens", n); $finish; end
    for (int t = W; t < T; t++)
      if (good && sim_q[t] !== ref_q[t]) begin
        $display("MISMATCH cycle %0d: %h, target %h", t, sim_q[t], ref_q[t]); good = 0;
      end
    if (good) $display("MATCH %0d cycles in %0d host cycles, H %0.2f", T - W, cyc,
                       real'(cyc - first) / (T - 1));
    $finish;
  end
endmodule
