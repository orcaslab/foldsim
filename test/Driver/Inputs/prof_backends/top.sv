// Driver/Inputs/rc_backends (a unit with backends: implementations of one
// interface picked at elaboration by BK, of latency 1, 3 and 2 and other
// state; four instances, one class) with observers written by hand: in each
// backend's body (a label `busy` in every backend, each of its own event;
// `top` in Mac and Mac_pipe; `stage` in Mac_pipe alone, `fill` and `rd` in
// Mac_mem alone), in a static class beside it (Src, two instances: `seen`,
// never reset, and `run`, cleared by the target's reset) and in the top. What
// a profile of a class whose backends are swapped as partial images
// (FOLDSCOUT_PR) is checked against.
`ifndef BK
`define BK 0
`endif
// The backend's module, given with BK (Verilator resolves a hierarchical name
// through same-named generate branches to one of them, so the benches' references
// to the observers need one branch): Mac at BK 0, Mac_pipe at 1, Mac_mem at 2.
`ifndef MAC
`define MAC Mac
`endif
module Mac(input logic clk, input logic rst, input logic [7:0] a, input logic [7:0] b,
           output logic [7:0] d);
  logic [7:0] acc;
  always_ff @(posedge clk) if (rst) acc <= 8'h1; else acc <= acc + a * b;
`ifdef WATCHED
  // (A read-out counter of this backend alone: its status read on d.)
  logic [7:0] rdc;
  always_ff @(posedge clk) if (rst) rdc <= 0; else if (a[3]) rdc <= rdc + 8'd1;
  assign d = b == 8'hff ? rdc : acc;
`else
  assign d = acc;
`endif
  logic [11:0] foldsim_obs_acc__busy;
  always_ff @(posedge clk) foldsim_obs_acc__busy <= foldsim_obs_acc__busy + 12'(a[0] & ~rst);
  logic [7:0] foldsim_obs_max__top;
  always_ff @(posedge clk) if (acc > foldsim_obs_max__top && !rst) foldsim_obs_max__top <= acc;
endmodule
module Mac_pipe(input logic clk, input logic rst, input logic [7:0] a, input logic [7:0] b,
                output logic [7:0] d);
  logic [7:0] p1, p2, acc;
  always_ff @(posedge clk)
    if (rst) begin p1 <= 0; p2 <= 0; acc <= 8'h1; end
    else begin p1 <= a * b; p2 <= p1 + {a[3:0], b[3:0]}; acc <= acc ^ p2; end
  assign d = acc;
  logic [11:0] foldsim_obs_acc__busy;
  always_ff @(posedge clk) foldsim_obs_acc__busy <= foldsim_obs_acc__busy + 12'(p2[0] & ~rst);
  logic [7:0] foldsim_obs_max__top;
  always_ff @(posedge clk) if (p1 > foldsim_obs_max__top && !rst) foldsim_obs_max__top <= p1;
  logic [9:0] foldsim_obs_acc__stage;
  always_ff @(posedge clk) foldsim_obs_acc__stage <= foldsim_obs_acc__stage + 10'(p1[7] & p2[7] & ~rst);
`ifdef PARTIAL
  // (This backend alone: an event by attribute and a trace record, a live
  // wire of the copy's tap.)
  (* foldsim_event = "hot" *) logic hot;
  assign hot = p1[0] & p2[0] & ~rst;
  (* foldsim_event = "tk", foldsim_kind = "trace" *) logic tk_v;
  assign tk_v = p2[1] & p2[2] & ~rst;
  (* foldsim_event = "p", foldsim_kind = "field:tk" *) logic [7:0] tk_p;
  assign tk_p = p2;
`endif
endmodule
module Mac_mem(input logic clk, input logic rst, input logic [7:0] a, input logic [7:0] b,
               output logic [7:0] d);
  logic [2:0] wptr;
  logic [3:0] cnt;
  logic [7:0] hist [8];
  logic [7:0] r;
  always_ff @(posedge clk)
    if (rst) begin wptr <= 0; cnt <= 0; end
    else begin wptr <= wptr + 3'd1; if (cnt != 4'd8) cnt <= cnt + 4'd1; end
  always_ff @(posedge clk) if (!rst) hist[wptr] <= a + b;
  always_ff @(posedge clk) if (rst) r <= 8'h2; else r <= r + (cnt > 4'd2 ? hist[3'(wptr - 3'd2)] : a);
  assign d = r;
  logic [11:0] foldsim_obs_acc__busy;
  always_ff @(posedge clk) foldsim_obs_acc__busy <= foldsim_obs_acc__busy + 12'(cnt > 4'd2 && a[1] && !rst);
`ifdef PARTIAL
  // (This backend alone: a dead counter, --lift-counters.)
  logic [9:0] miss;
  always_ff @(posedge clk) if (rst) miss <= 0; else if (cnt <= 4'd2 && a[2]) miss <= miss + 10'd1;
`endif
  logic [5:0] foldsim_obs_acc__fill;
  always_ff @(posedge clk) foldsim_obs_acc__fill <= foldsim_obs_acc__fill + 6'(cnt != 4'd8 && !rst);
  logic [7:0] foldsim_obs_val__rd;
  always_ff @(posedge clk) foldsim_obs_val__rd <= !rst && cnt > 4'd2 ? hist[3'(wptr - 3'd2)] : 8'h0;
endmodule
// A backend made later (FOLDSCOUT_PR spare lanes: --reserve-values 3 in the
// static build, its region built with --static-part): Mac's interface and
// latency, other arithmetic, `busy` and `top` like Mac's and `lite` its own.
module Mac_lite(input logic clk, input logic rst, input logic [7:0] a, input logic [7:0] b,
                output logic [7:0] d);
  logic [7:0] acc;
  always_ff @(posedge clk) if (rst) acc <= 8'h3; else acc <= acc + (a ^ b);
  assign d = acc;
  logic [11:0] foldsim_obs_acc__busy;
  always_ff @(posedge clk) foldsim_obs_acc__busy <= foldsim_obs_acc__busy + 12'(a[1] & ~rst);
  logic [7:0] foldsim_obs_max__top;
  always_ff @(posedge clk) if (acc > foldsim_obs_max__top && !rst) foldsim_obs_max__top <= acc;
`ifndef NO_LITE
  logic [6:0] foldsim_obs_acc__lite;
  always_ff @(posedge clk) foldsim_obs_acc__lite <= foldsim_obs_acc__lite + 7'(a[5] & b[0] & ~rst);
`endif
endmodule
// A static class (the same at every BK): its observers are the static part's.
module Src(input logic clk, input logic rst, input logic [7:0] x, output logic [7:0] q);
  logic [7:0] s;
  always_ff @(posedge clk) if (rst) s <= 0; else s <= s + x;
  assign q = s ^ x;
  logic [11:0] foldsim_obs_acc__seen;
  always_ff @(posedge clk) foldsim_obs_acc__seen <= foldsim_obs_acc__seen + 12'(x[2]);
  logic [11:0] foldsim_obs_val__run;
  always_ff @(posedge clk) foldsim_obs_val__run <= rst ? 12'd0 : foldsim_obs_val__run + 12'(x[0]);
endmodule
module Top(input logic clk, input logic rst, input logic [7:0] x, output logic [7:0] y);
`ifdef FIXED_LAT
  // (The top's logic the same at every BK: what a later backend's region needs
  // to fit the static part, --static-part.)
  localparam int LAT = 2;
`else
  localparam int LAT = `BK == 0 ? 1 : `BK == 1 ? 3 : 2;
`endif
  logic [7:0] d [4];
  logic [7:0] s0, s1;
  logic [LAT-1:0] v;
  Src u_s0(.clk, .rst, .x, .q(s0));
  Src u_s1(.clk, .rst, .x(x ^ 8'h5a), .q(s1));
  always_ff @(posedge clk) if (rst) v <= '0; else v <= {v[LAT-2 >= 0 ? LAT-2 : 0:0], x[0]};
`ifdef ONE_MAC
  // (One instance of the backend: a copy of one instance, no instance index.)
  for (genvar i = 0; i < 1; i++) begin : g
    `MAC u(.clk, .rst, .a((i < 2 ? s0 : s1) + 8'(i * 3)), .b(x ^ 8'(i)), .d(d[i]));
  end
  assign d[1] = 8'h0;
  assign d[2] = 8'h0;
  assign d[3] = 8'h0;
`else
  for (genvar i = 0; i < 4; i++) begin : g
    `MAC u(.clk, .rst, .a((i < 2 ? s0 : s1) + 8'(i * 3)), .b(x ^ 8'(i)), .d(d[i]));
  end
`endif
  always_ff @(posedge clk)
    if (rst) y <= 0; else y <= (d[0] ^ d[1]) + (d[2] ^ d[3]) + (v[LAT-1] ? 8'h55 : 8'h0);
  logic [11:0] foldsim_obs_acc__top;
  always_ff @(posedge clk) foldsim_obs_acc__top <= foldsim_obs_acc__top + 12'(y[0] & ~rst);
endmodule
