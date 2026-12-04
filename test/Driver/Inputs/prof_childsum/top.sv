// --split-counters: a parent's counters that sum events of its children, as
// designers leave them (a perf counter adding each core's or bank's event
// bit). Nothing here is an observer by name.
//   Mid.busy    sums the popcount of its two leaves' event ports under an
//               enable, cleared by a command: split into busy_a, busy_b
//               (Mid is a class of its own over Leaf: nesting)
//   Top.total   4 bits, wrapping: an event of each of its three children,
//               one of them through a register of Top's and gated by Top's
//               input: split into total_m0, total_m1, total_l
//   Top.perf    live, read out only (onto y when a status read): l's and
//               m0's events, split too
// ALT: Mid with a body a run-time enable chooses (g_a.hot at ALT = 1 alone).
// ALL_MID: Top's third child a Mid too (every Leaf under a Mid: --nest).
// SPLIT_REF: the reference, the bench's own count of each child's events
// (written by hand beside each counter, named <counter>__<child>).
// CHAIN: instead, Top.total summing an event of two Mids, followed by a chain
// of N Links under a generate (`N, 4 by default: a run-time instance count).
// REFUSALS: Top's counters no split can keep exact (refused by name).
// STRUCT: Top's ps, a dead register of a struct type whose fields sum the
// children's events ({hits: m0's and l's, miss: m1's}): --lift-counters lifts
// each field whole; a split of it, or of a field of it, is refused by name.
`ifndef N
`define N 4
`endif
module Leaf(input logic clk, input logic rst, input logic [7:0] d, output logic [7:0] q,
            output logic [1:0] ev);
  logic [7:0] r;
  logic [3:0] k;
  always_ff @(posedge clk)
    if (rst) begin
      r <= 8'd0;
      k <= 4'd0;
    end else begin
      r <= d + {4'd0, k};
      k <= k + 4'(d[1]);
    end
  assign q = d ^ r;
  assign ev = {q[7] & d[2], q[0]};
endmodule
module Mid(input logic clk, input logic rst, input logic [7:0] d, output logic [7:0] q,
           output logic any);
  logic [7:0] qa;
  logic [1:0] ea, eb;
  Leaf a(.clk, .rst, .d(d), .q(qa), .ev(ea));
  Leaf b(.clk, .rst, .d(qa), .q(q), .ev(eb));
  logic [9:0] busy;
  always_ff @(posedge clk)
    if (rst) busy <= 10'd0;
    else if (d == 8'hff) busy <= 10'd0;
    else if (d[3]) busy <= busy + 10'($countones({ea, eb}));
  assign any = ea[0] | eb[0];
`ifdef ALT
  // (A body a run-time enable chooses, ALT = 1 / 0: a split counter of only some values.)
  if (`ALT) begin : g_a
    logic [7:0] hot;
    always_ff @(posedge clk)
      if (rst) hot <= 8'd0;
      else hot <= hot + 8'(ea[1]) + 8'(eb[1]);
`ifdef SPLIT_REF
    logic [7:0] hot__a, hot__b;
    always_ff @(posedge clk)
      if (rst) begin
        hot__a <= 8'd0;
        hot__b <= 8'd0;
      end else begin
        hot__a <= hot__a + 8'(ea[1]);
        hot__b <= hot__b + 8'(eb[1]);
      end
`endif
  end
`endif
`ifdef SPLIT_REF
  logic [9:0] busy__a, busy__b;
  always_ff @(posedge clk)
    if (rst) begin
      busy__a <= 10'd0;
      busy__b <= 10'd0;
    end else if (d == 8'hff) begin
      busy__a <= 10'd0;
      busy__b <= 10'd0;
    end else if (d[3]) begin
      busy__a <= busy__a + 10'($countones(ea));
      busy__b <= busy__b + 10'($countones(eb));
    end
`endif
endmodule
`ifndef CHAIN
module Top(input logic clk, input logic rst, input logic [7:0] x, output logic [7:0] y);
  logic [7:0] m0q, m1q, lq;
  logic b0, b1, b1_q;
  logic [1:0] le;
  Mid m0(.clk, .rst, .d(x), .q(m0q), .any(b0));
  Mid m1(.clk, .rst, .d(m0q), .q(m1q), .any(b1));
`ifdef ALL_MID
  // (Every leaf under a Mid, for --nest: a class's instances under parents of one class.)
  Mid l(.clk, .rst, .d(m1q), .q(lq), .any(le[0]));
  assign le[1] = lq[7];
`else
  Leaf l(.clk, .rst, .d(m1q), .q(lq), .ev(le));
`endif
  always_ff @(posedge clk) b1_q <= b1;
  logic [3:0] total;
  always_ff @(posedge clk)
    if (rst) total <= 4'd0;
    else total <= total + 4'(b0) + 4'(b1_q & x[0]) + 4'(le[1]);
  logic [7:0] perf;
  always_ff @(posedge clk)
    if (rst) perf <= 8'd0;
    else if (x[2]) perf <= perf + 8'(le[0]) + 8'(b0);
  assign y = x[6] & x[5] ? perf : lq;
`ifdef SPLIT_REF
  logic [3:0] total__m0, total__m1, total__l;
  logic [7:0] perf__l, perf__m0;
  always_ff @(posedge clk)
    if (rst) begin
      total__m0 <= 4'd0;
      total__m1 <= 4'd0;
      total__l <= 4'd0;
      perf__l <= 8'd0;
      perf__m0 <= 8'd0;
    end else begin
      total__m0 <= total__m0 + 4'(b0);
      total__m1 <= total__m1 + 4'(b1_q & x[0]);
      total__l <= total__l + 4'(le[1]);
      if (x[2]) begin
        perf__l <= perf__l + 8'(le[0]);
        perf__m0 <= perf__m0 + 8'(b0);
      end
    end
`endif
`ifdef STRUCT
  struct packed { logic [6:0] hits; logic [4:0] miss; } ps;
  always_ff @(posedge clk)
    if (rst) ps <= '0;
    else begin
      ps.hits <= ps.hits + 7'(b0) + 7'(le[1]);
      if (x[1]) ps.miss <= ps.miss + 5'(b1);
    end
`endif
`ifdef REFUSALS
  // (Dead counters, each refused by name when split.)
  logic [5:0] sat, shared, own, sw, down, five, notcnt;
  logic [3:0] tens;
  always_ff @(posedge clk) begin
    if (sat != 6'd63) sat <= sat + 6'(b0) + 6'(le[0]);      // saturating
    shared <= shared + 6'(b0 & le[0]);                      // a term two children share
    own <= own + 6'(x[3]) + 6'(b0);                         // a term of no child (Top's own)
    if (x[7] & x[6]) sw <= {2'b0, x[3:0]};                  // written (by software)
    else sw <= sw + 6'(b0);
    down <= down - 6'(b0);                                  // counts down
    if (rst) five <= 6'd5; else five <= five + 6'(b0);      // reset to a value other than zero
    tens <= tens == 4'd9 ? 4'd0 : tens + 4'(le[1]);         // wraps at a bound of its own
    notcnt <= {5'd0, b0};                                   // no counter
  end
`endif
endmodule
`else
module Link(input logic clk, input logic rst, input logic [7:0] d, output logic [7:0] q);
  logic [7:0] r;
  logic [5:0] hits;  // (dead: lifted, a row of each Link the count has)
  always_ff @(posedge clk) begin
    r <= rst ? 8'd0 : d;
    hits <= rst ? 6'd0 : hits + 6'(q[0]);
  end
  assign q = d + r;
endmodule
module Top(input logic clk, input logic rst, input logic [7:0] x, output logic [7:0] y);
  logic [7:0] m0q, m1q;
  logic b0, b1;
  Mid m0(.clk, .rst, .d(x), .q(m0q), .any(b0));
  Mid m1(.clk, .rst, .d(m0q), .q(m1q), .any(b1));
  logic [7:0] total;
  always_ff @(posedge clk)
    if (rst) total <= 8'd0;
    else if (x[4]) total <= total + 8'(b0) + 8'(b1);
`ifdef SPLIT_REF
  logic [7:0] total__m0, total__m1;
  always_ff @(posedge clk)
    if (rst) begin
      total__m0 <= 8'd0;
      total__m1 <= 8'd0;
    end else if (x[4]) begin
      total__m0 <= total__m0 + 8'(b0);
      total__m1 <= total__m1 + 8'(b1);
    end
`endif
  logic [7:0] c [`N + 1];
  assign c[0] = m1q;
  for (genvar i = 0; i < `N; i++) begin : g
    Link k(.clk, .rst, .d(c[i]), .q(c[i + 1]));
  end
  assign y = c[`N];
`ifdef REFUSALS
  // (A sum over the counted instances: the run-time count refuses it by name, split or not.)
  logic [7:0] inc, links;
  always_comb begin
    inc = 8'd0;
    for (int i = 0; i < `N; i++) inc = inc + 8'(c[i + 1][0]);
  end
  always_ff @(posedge clk)
    if (rst) links <= 8'd0;
    else links <= links + inc;
`endif
endmodule
`endif
