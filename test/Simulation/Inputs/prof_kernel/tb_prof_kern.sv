// Kern (prof_kernel/kern.sv) around prof_chain.sv as RTL, the reference of
// shell-profile.test: the target cycles of a kernel's run (foldsim_prof_host's
// run<r>.txt, +run=<file>: `<go cycle> <c1> <mask> <phase> <enabled at>`),
// counted from the simulator's reset: the control endpoint's 64 reset cycles,
// idle cycles, the start at <go cycle>, the run, idle cycles to the stop at
// <c1>, and the cycle c1 the simulator may have begun. The observers are the
// registers the simulator folds (zero at its reset: ref_dump.svh's
// prof_ref_zero); after target cycle t, at T = t + 1 with ((T ^ phase) & mask)
// == 0 and sampling on (T past <enabled at>; -1: from the reset on), the bench
// prints them as `foldsim_profile.py decode --raw` prints the simulator's
// rows: to <out>.csv, but for the cuts the kernel may have sent part of (the
// cycle sampling was set in while the target was stopped, T = <enabled at> +
// 1, and the cycle it stopped in at the end, T = c1 + 1: the simulator may
// have taken some instances' state passes of them, those before it waits for
// the endpoint's tokens), which go to <out>_edge.csv.
// HOSTWIN (C7, shell-profile-host.test; the target the models netlist exported by firtool, whose leaves have the
// host window's wires): run<r>.txt goes on with `<lo> <hi> <lo2> <hi2>`, the window's bounds before and after the
// host changed them; the leaves' foldsim_obs_hin__hw_lo/hi are forced to the first, and to the second from the
// least bound the change moves (old or new, of a window that is not empty: the same counts as any cycle the
// simulator saw the change at, when it was not late), as tb_prof_events.sv's HOST does. HOSTREF(i): the path of
// leaf i (Inputs/prof_kernel N = 4).
module tb;
  logic clk = 0, rst = 1, go = 0;
  logic rsp_valid, running;
  logic [31:0] rsp_data;
  Kern target(.clk(clk), .rst(rst), .host_req_valid(1'b0), .host_req_write(1'b0), .host_req_addr(12'd0),
              .host_req_data(32'd0), .go(go), .host_rsp_valid(rsp_valid), .host_rsp_data(rsp_data),
              .running(running),
              .m_axi_mem_0_awvalid(), .m_axi_mem_0_awready(1'b0), .m_axi_mem_0_awaddr(), .m_axi_mem_0_awid(),
              .m_axi_mem_0_awlen(), .m_axi_mem_0_wvalid(), .m_axi_mem_0_wready(1'b0), .m_axi_mem_0_wdata(),
              .m_axi_mem_0_wstrb(), .m_axi_mem_0_wlast(), .m_axi_mem_0_bvalid(1'b0), .m_axi_mem_0_bready(),
              .m_axi_mem_0_bid('0), .m_axi_mem_0_bresp('0), .m_axi_mem_0_arvalid(), .m_axi_mem_0_arready(1'b0),
              .m_axi_mem_0_araddr(), .m_axi_mem_0_arid(), .m_axi_mem_0_arlen(), .m_axi_mem_0_rvalid(1'b0),
              .m_axi_mem_0_rready(), .m_axi_mem_0_rdata('0), .m_axi_mem_0_rlast(1'b0), .m_axi_mem_0_rid('0),
              .m_axi_mem_0_rresp('0));
`ifdef ASSERT
  // (C9, shell-profile-host.test: the reference is Verilator's report of the RTL's asserts, --assert; the
  // observers that count them are the folded models'.)
  task automatic prof_ref_zero(); endtask
  task automatic prof_ref_dump(int fd, longint t); endtask
`else
`include "ref_dump.svh"
`endif
`ifdef TRACE
  // C6 (shell-trace.test): the target's trace records of cycle t, printed
  // before its edge (foldsim_trace.py refgen --rtl), to <out>_trace.csv for
  // the cycles after <enabled at> and before <c1>, and to <out>_trace_edge.csv
  // for those two (the cycles the simulator was stopped in: partial).
`include "trace_ref.svh"
`endif
  string run_file, out;
  longint go_at, c1, en;
  int mask, phase;
`ifdef HOSTWIN
  longint hlo1, hhi1, hlo2, hhi2, hx;
  task automatic host_ref(longint lo, longint hi);
`define HOSTREF(I) force target.core2Fg_``I``_l.foldsim_obs_hin__hw_lo = 16'(lo); \
    force target.core2Fg_``I``_l.foldsim_obs_hin__hw_hi = 16'(hi);
    `HOSTREF(0) `HOSTREF(1) `HOSTREF(2) `HOSTREF(3)
  endtask
`endif
  initial begin
    automatic int fd, fo, fe, ft, fte, n;
    if (!$value$plusargs("run=%s", run_file) || !$value$plusargs("out=%s", out)) begin
      $display("usage: +run=<run.txt> +out=<prefix>");
      $finish;
    end
    fd = $fopen(run_file, "r");
    n = $fscanf(fd, "%d %d %d %d %d", go_at, c1, mask, phase, en);
`ifdef HOSTWIN
    n += $fscanf(fd, "%d %d %d %d", hlo1, hhi1, hlo2, hhi2) - 4;
    // (The least bound the change moves, old or new, of a window that is not empty: an empty one holds no cycle.)
    hx = c1 + 1;
    if (hlo2 != hlo1) begin
      if (hlo1 != hhi1 && hlo1 < hx) hx = hlo1;
      if (hlo2 != hhi2 && hlo2 < hx) hx = hlo2;
    end
    if (hhi2 != hhi1) begin
      if (hlo1 != hhi1 && hhi1 < hx) hx = hhi1;
      if (hlo2 != hhi2 && hhi2 < hx) hx = hhi2;
    end
`endif
    $fclose(fd);
    if (n != 5) begin
      $display("%s: not a run", run_file);
      $finish;
    end
    fo = $fopen({out, ".csv"}, "w");
    fe = $fopen({out, "_edge.csv"}, "w");
`ifdef TRACE
    ft = $fopen({out, "_trace.csv"}, "w");
    fte = $fopen({out, "_trace_edge.csv"}, "w");
`endif
    prof_ref_zero();
`ifdef HOSTWIN
    // (The window is 0 to 0, empty, until the host's first value, applied with the target stopped at en: before
    // any cycle after it.)
    host_ref(0, 0);
`endif
    for (longint t = 0; t <= c1; t++) begin
`ifdef HOSTWIN
      if (t == en + 1) host_ref(hlo1, hhi1);
      if (t == hx && t > en + 1) host_ref(hlo2, hhi2);
`endif
      rst = t < 64;
      go = t == go_at;
`ifdef TRACE
      #1;
      if (t >= en && en >= 0)
        trace_ref_dump((t == en || t == c1) ? fte : ft, t);
      clk = 1;
`elsif PRINT
      // (C9, shell-print.test: the RTL's prints at the edge ending cycle t follow `@@ t`.)
      #1 $display("@@ %0d", t);
      clk = 1;
`else
      #1 clk = 1;
`endif
      #1 clk = 0;
      if ((((t + 1) ^ phase) & mask & 16'hffff) == 0 && t + 1 > en)
        prof_ref_dump((t + 1 == en + 1 || t == c1) ? fe : fo, (t + 1) & 16'hffff);
    end
    $fclose(fo);
    $fclose(fe);
`ifdef TRACE
    $fclose(ft);
    $fclose(fte);
`endif
`ifdef PRINT
    $display("@@ end");
`endif
`ifdef HOSTWIN
    $display("RTL: %0d target cycles, go at %0d", c1 + 1, go_at);
`else
    $display("RTL: %0d target cycles, go at %0d, sum %08x", c1 + 1, go_at, target.sum);
`endif
    $finish;
  end
endmodule
