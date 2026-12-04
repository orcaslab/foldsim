// A chain of `N leaves (4 by default; the RTL of a run-time count n at N = n)
// as cfg_kernel/count_acc.sv's, with observers written by hand (as Driver/Inputs/prof_late/top.sv's): in each
// leaf an accumulator of an event and a high-water mark of its output, and an
// accumulator in the top, each gated by the target's reset. The target reads
// none of them. The design behind the control endpoint of shell-profile.test
// (cfg_kernel/kern.sv). With TRACE (shell-trace.test, C6) the leaves and the
// top also mark trace records by attribute; with PRINT (shell-print.test, C9) they print by $display.
// HOSTWIN (shell-profile-host.test, C7): in each leaf a window of target cycles the host sets (foldsim_cycles =
// "host", the kernel's PROF_HIN registers) gating an event count and a maximum. ASSERT (C9, with
// --profile-assert-stop): in each leaf an immediate assert that fails once its sum reaches a value.
`ifndef N
`define N 4
`endif
module Leaf(input logic clk, input logic rst, input logic [7:0] d, output logic [7:0] q);
  logic [7:0] r;
  always_ff @(posedge clk)
    if (rst)
      r <= '0;
    else
      r <= r + d;
  assign q = d ^ r;
  logic [15:0] foldsim_obs_acc__big;
  logic [7:0] foldsim_obs_max__q;
  always_ff @(posedge clk) begin
    foldsim_obs_acc__big <= foldsim_obs_acc__big + 16'(q[7] & ~d[0] & ~rst);
    if (q > foldsim_obs_max__q && !rst) foldsim_obs_max__q <= q;
  end
`ifdef HOSTWIN
  (* foldsim_trigger = "hw", foldsim_role = "cycles", foldsim_cycles = "host" *) logic hwc;
  assign hwc = 1'b0;
  (* foldsim_event = "fire_h", foldsim_trigger = "hw" *) logic fire;
  assign fire = q[0] & ~rst;
  (* foldsim_event = "d_hmax", foldsim_kind = "max", foldsim_trigger = "hw" *) logic [7:0] dmx;
  assign dmx = d;
`endif
`ifdef ASSERT
  always_ff @(posedge clk)
    if (!rst)
      a_sum: assert (r != `ASSERT);
`endif
`ifdef PRINT
  // (C9, shell-print.test: %m, a zero-padded and a space-padded decimal.)
  always_ff @(posedge clk)
    if (!rst && q[7] && !d[0])
      $display("%m: big q=%h r=%05d d=%4d", q, r, d);
`endif
`ifdef TRACE
  (* foldsim_event = "big", foldsim_kind = "trace" *) logic big_v;
  assign big_v = q[7] & ~d[0] & ~rst;
  (* foldsim_event = "q", foldsim_kind = "field:big" *) logic [7:0] big_q;
  assign big_q = q;
  (* foldsim_event = "r", foldsim_kind = "field:big" *) logic [7:0] big_r;
  assign big_r = r;
`endif
endmodule
module Top(input logic clk, input logic rst, input logic [7:0] x, output logic [7:0] y);
  logic [7:0] c [`N + 1];
  assign c[0] = x;
  for (genvar i = 0; i < `N; i++) begin : g
    Leaf l(.clk, .rst, .d(c[i]), .q(c[i + 1]));
  end
  assign y = c[`N];
  logic [15:0] foldsim_obs_acc__odd;
  always_ff @(posedge clk) foldsim_obs_acc__odd <= foldsim_obs_acc__odd + 16'(y[0] & ~rst);
`ifdef PRINT
  always_ff @(posedge clk)
    if (!rst && y[0])
      $display("%m: odd y=%d", y);
`endif
`ifdef TRACE
  (* foldsim_event = "odd", foldsim_kind = "trace" *) logic odd_v;
  assign odd_v = y[0] & ~rst;
  (* foldsim_event = "y", foldsim_kind = "field:odd" *) logic [7:0] odd_y;
  assign odd_y = y;
`endif
endmodule
