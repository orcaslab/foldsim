// A run-time enable against the RTL at each value, in one run: the static
// simulator (`foldsim_sim`, built with --runtime-enables, its value on the
// input `PARAM_PORT) runs segments one after another, each at the value
// +v<k>=<value> (k = 0, 1, ... up to +segments=<n>): the simulator held in
// reset (hostReset) while the value changes, then T target cycles, the
// target's own reset (the channel rst) high in the first R, on the stimulus
// of seed k. Each segment's outputs are compared with the RTL elaborated at
// that value on the same stimulus from its reset (tb_enable_ref.sv's file
// +ref<k>=<file>), from cycle R on. Channels stalled on +stall=<percent> of
// the host cycles. Prints a MATCH line a segment with the host cycles a
// target cycle took, or the first difference. With COUNT_PORT defined (a
// run-time count beside the enable, of COUNT_W bits), each segment also sets
// it, to +n<k>=<count>.
// PROFILE (C15, a simulator built with --profile --profile-self): each
// segment's profile stream to <+dir>/profile_<k>.hex (a run is one key's: the
// counters restart in the reset that switches it), the stream stalled on
// +pstall=<percent>, sampled at every frame with ((T ^ 0) & +mask) == 0,
// drained for 400 host cycles after the segment's last token and to the end
// of a record; BUBBLES:
// `advance` low on +bubble=<percent> (PROF_HOLD: ANDed with prof_hold's
// inverse, --profile-stall); SELF_REF: prof_self_ref.py --per-run seg's
// reference included.
module tb;
  localparam T = 300, R = 3;
  function automatic logic [7:0] stim_x(int seed, int t);
    logic [31:0] v = 32'(t + 1000 * seed) * 32'h9e3779b9;
    v ^= v >> 15; v *= 32'h2c1b3c6d; v ^= v >> 12;
    return v[7:0];
  endfunction
  logic clk = 0, rst = 1;
  always #5 clk = ~clk;
  int seg = 0, sd = 0, ix = 0, ir = 0, iy = 0, cyc = 0, start = 0, stall = 0, segments = 1, value = 0;
  logic vx, vr, yr;
  wire xr, rr, yv;
  wire [7:0] yb;
  logic [7:0] got [T];
  logic [7:0] want [T];
  logic [`PARAM_W-1:0] param = 0;
`ifdef COUNT_PORT
  logic [`COUNT_W-1:0] count = 1;
  int nv = 1;
`endif
`ifdef PROFILE
  string dir = ".";
  initial if (!$value$plusargs("dir=%s", dir)) dir = ".";
  int pstall = 0, mask = 0, bubble = 0, pfd = 0;
  initial if (!$value$plusargs("pstall=%d", pstall)) pstall = 0;
  initial if (!$value$plusargs("mask=%d", mask)) mask = 0;
  initial if (!$value$plusargs("bubble=%d", bubble)) bubble = 0;
  logic pr = 1, adv = 1;
  wire pv, plost, phold;
  wire [63:0] pb;
  wire [31:0] plostn;
  int prem = 0;
`endif
  foldsim_sim dut(.hostClock(clk), .hostReset(rst),
    .rst_valid(vr), .rst_bits(ir < R), .rst_ready(rr),
    .x_valid(vx), .x_bits(stim_x(sd, ix)), .x_ready(xr),
    .y_ready(yr), .y_valid(yv), .y_bits(yb),
    .`PARAM_PORT(param), .`PARAM_PORT``_unlisted(),
`ifdef COUNT_PORT
    .`COUNT_PORT(count),
`endif
`ifdef PROFILE
`ifdef BUBBLES
`ifdef PROF_HOLD
    .advance(adv & ~phold), .prof_hold(phold),
`else
    .advance(adv),
`endif
`endif
    .prof_enable(1'b1), .prof_mask(16'(mask)), .prof_phase(16'd0),
    .prof_ready(pr), .prof_valid(pv), .prof_bits(pb), .prof_lost(plost), .prof_lost_count(plostn),
`endif
    .profile_finish());
  initial if (!$value$plusargs("stall=%d", stall)) stall = 0;
  initial if (!$value$plusargs("segments=%d", segments)) segments = 1;
  always @(negedge clk) begin
    vx = ix < T && ($urandom % 100 >= stall);
    vr = ir < T && ($urandom % 100 >= stall);
    yr = $urandom % 100 >= stall;
`ifdef PROFILE
    pr = $urandom % 100 >= pstall;
    adv = $urandom % 100 >= bubble;
`endif
  end
  always @(posedge clk) begin
    cyc <= cyc + 1;
    if (!rst) begin
      if (vx && xr) ix <= ix + 1;
      if (vr && rr) ir <= ir + 1;
      if (yv && yr && iy < T) begin got[iy] <= yb; iy <= iy + 1; end
`ifdef PROFILE
      if (pv && pr && pfd) begin
        $fdisplay(pfd, "%016x", pb);
        // (The words a record still has: its header's len, then one less a word.)
        prem <= prem == 0 ? int'(pb[27:20]) : prem - 1;
      end
`endif
    end
  end
  initial begin
    automatic bit ok = 1;
    string name, file;
    for (seg = 0; seg < segments && ok; seg++) begin
      $sformat(name, "v%0d=%%d", seg);
      if (!$value$plusargs(name, value)) begin $display("no +v%0d", seg); $finish; end
`ifdef COUNT_PORT
      $sformat(name, "n%0d=%%d", seg);
      if (!$value$plusargs(name, nv)) begin $display("no +n%0d", seg); $finish; end
`endif
      $sformat(name, "s%0d=%%d", seg);
      if (!$value$plusargs(name, sd)) sd = seg;
      $sformat(name, "ref%0d=%%s", seg);
      if (!$value$plusargs(name, file)) begin $display("no +ref%0d", seg); $finish; end
      $readmemh(file, want);
      // The switch: the simulator held in reset while its value changes.
      @(posedge clk); rst <= 1;
      @(posedge clk); param <= value; ix <= 0; ir <= 0; iy <= 0;
`ifdef COUNT_PORT
      count <= nv;
`endif
      repeat (4) @(posedge clk);
`ifdef PROFILE
      $sformat(name, "%s/profile_%0d.hex", dir, seg);
      pfd = $fopen(name, "w");
`endif
      rst <= 0;
      start = cyc;
      do @(posedge clk); while (iy < T && cyc - start < 2000000);
      if (iy < T) begin $display("TIMEOUT segment %0d at %0d tokens", seg, iy); $finish; end
      for (int t = R; t < T; t++)
        if (ok && got[t] !== want[t]) begin
          $display("MISMATCH segment %0d (%0d) cycle %0d: %h, target %h", seg, value, t, got[t], want[t]);
          ok = 0;
        end
`ifdef PROFILE
      if (ok) $display("MATCH segment %0d at %0d: %0d cycles in %0d host cycles, H %0.2f, lost %0d", seg, value,
                       T - R, cyc - start, real'(cyc - start) / T, plostn);
      // (The stream's last records.)
      repeat (400) @(posedge clk);
      while (prem != 0) @(posedge clk);
      $fclose(pfd); pfd = 0;
`else
      if (ok) $display("MATCH segment %0d at %0d: %0d cycles in %0d host cycles, H %0.2f", seg, value,
                       T - R, cyc - start, real'(cyc - start) / T);
`endif
    end
    $finish;
  end
`ifdef SELF_REF
  // (C15: the self records' reference from the simulator's signals, a file a segment: prof_self_ref.py --per-run seg.)
`include "self_ref.svh"
`endif
endmodule
