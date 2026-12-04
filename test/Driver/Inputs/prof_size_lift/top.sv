// Three leaves in a chain whose counter wraps at `DEPTH (a power of two, 16
// by default), with counters as designers leave them, which
// foldsim-lift-counters finds by structure: `wraps` counts the wraps;
// `rare` counts an event that only a DEPTH above 4 has (at 4 its register is
// a constant: it never counts there); `burst` reads a dead array register
// (`hold`, kept as the counter's private state); the top's `total` sums the
// leaves' wraps, an output of the leaf nothing else reads (a port of the
// leaf's model the build without --profile does not have). The design a
// profile under a run-time size with lifted counters is checked against.
`ifndef DEPTH
`define DEPTH 16
`endif
module Leaf #(parameter int DEPTH = `DEPTH, localparam int AW = $clog2(DEPTH))
  (input logic clk, input logic rst, input logic [7:0] d, output logic [7:0] q,
   output logic wrapped);
  logic [7:0] r;
  logic [AW:0] cnt;
  logic [11:0] wraps, rare, few;
  logic hold [2];
  logic [4:0] burst;
  wire wrap = cnt == (AW + 1)'(DEPTH - 1);
  always_ff @(posedge clk) begin
    r <= rst ? 8'd0 : d;
    cnt <= rst || wrap ? '0 : cnt + (AW + 1)'(d[0]);
  end
  always_ff @(posedge clk)
    if (rst) wraps <= '0;
    else if (wrap) wraps <= wraps + 12'd1;
  always_ff @(posedge clk)
    if (rst) rare <= '0;
    else if (DEPTH > 4 && d[1] && cnt > (AW + 1)'(4)) rare <= rare + 12'd1;
  always_ff @(posedge clk)
    if (rst) few <= '0;
    else if (DEPTH < 16 && d[3] && wrap) few <= few + 12'd1;
  always_ff @(posedge clk) begin
    if (rst) hold <= '{1'b0, 1'b0};
    else begin hold[0] <= d[2]; hold[1] <= hold[0]; end
  end
  always_ff @(posedge clk)
    if (rst) burst <= '0;
    else if (hold[1] & hold[0]) burst <= burst + 5'd1;
  assign q = d + r + 8'(cnt);
  assign wrapped = wrap;
endmodule
module Top(input logic clk, input logic rst, input logic [7:0] x, output logic [7:0] y);
  logic [7:0] a, b;
  logic [2:0] w;
  logic [13:0] total;
  Leaf l0(.clk, .rst, .d(x), .q(a), .wrapped(w[0]));
  Leaf l1(.clk, .rst, .d(a), .q(b), .wrapped(w[1]));
  Leaf l2(.clk, .rst, .d(b), .q(y), .wrapped(w[2]));
  always_ff @(posedge clk)
    if (rst) total <= '0;
    else total <= total + 14'(w[0]) + 14'(w[1]) + 14'(w[2]);
endmodule
