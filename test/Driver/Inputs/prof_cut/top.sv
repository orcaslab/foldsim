// --lift-counters cut: read-out counters whose readout the target can lose.
//   Leaf.perf   live, read out only: selected onto the status port st when
//               `sel` (a status read); st reaches Top's output alone
//   Leaf.hits   dead: counts an event (lifted by dead, watch and cut alike)
//   Top.reads   live, read out only: Top's own status counter, onto rd
// The reference of a cut build (CUT_REF): the same target with the readouts
// zeroed by hand. REFUSE: Leaf.perf's readout also feeds the count of
// Top.echo, which cut cannot keep exact.
module Leaf(input logic clk, input logic rst, input logic [7:0] d, input logic sel,
            output logic [7:0] q, output logic [7:0] st);
  logic [7:0] r;
  logic [7:0] perf;
  logic [9:0] hits;
  wire ev = d[0] ^ r[3];
  always_ff @(posedge clk) begin
    if (rst) begin
      r <= 8'd0;
      perf <= 8'd0;
      hits <= 10'd0;
    end else begin
      r <= d + r;
      if (d[7]) perf <= perf + 8'd3;
      if (ev) hits <= hits + 10'd1;
    end
  end
  assign q = d ^ r;
`ifdef CUT_REF
  assign st = sel ? 8'd0 : 8'd0;
`else
  assign st = sel ? perf : 8'd0;
`endif
endmodule
module Top(input logic clk, input logic rst, input logic [7:0] x, output logic [7:0] y);
  logic [7:0] a, b, c, s0, s1, s2, stat;
  logic [15:0] rd;
  wire sel = x[6] & x[5];
  Leaf l0(.clk, .rst, .d(x), .sel, .q(a), .st(s0));
  Leaf l1(.clk, .rst, .d(a), .sel, .q(b), .st(s1));
  Leaf l2(.clk, .rst, .d(b), .sel, .q(c), .st(s2));
  assign stat = s0 | s1 | s2;
  // (The readouts reach the output alone, by selections: no count reads them.)
  assign y = x[4] & x[3] ? (stat | rd[7:0] | rd[15:8]) : c;
  logic [15:0] reads;
  always_ff @(posedge clk)
    if (rst) reads <= 16'd0;
    else if (x[1]) reads <= reads + 16'd1;
`ifdef CUT_REF
  assign rd = 16'd0;
`else
  assign rd = x[2] ? reads : 16'd0;
`endif
`ifdef REFUSE
  // (Through a status register, so perf stays read out only.)
  logic [7:0] sreg, echo;
  always_ff @(posedge clk) begin
    sreg <= stat;
    if (rst) echo <= 8'd0;
    else if (sreg[0]) echo <= echo + 8'd1;
  end
`endif
endmodule
