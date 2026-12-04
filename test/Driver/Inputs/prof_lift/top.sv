// Counters as designers leave them, in a leaf folded three times and in the
// top. Nothing here is an observer by name: foldsim-lift-counters finds them
// by structure.
//   Leaf.hits    dead: counts an event, reset by the target's reset
//   Leaf.sat     dead: saturating, enabled, and reading a dead register (seen)
//   Leaf.burst   dead: reads a dead register that is an array (hold)
//   Leaf.per_r   dead: three counters in one packed register
//   Leaf.down    dead: counts down from a reload value
//   Leaf.perf    live, read out only: selected onto q when `sel` (a status read)
//   Leaf.ptr     live and no counter to lift: the target compares it
//   Top.total    dead: sums an event of each leaf
module Leaf(input logic clk, input logic rst, input logic [7:0] d, input logic sel,
            output logic [7:0] q);
  logic [7:0] r;
  logic [3:0] ptr;
  logic [11:0] hits;
  logic [5:0] sat;
  logic [9:0] down;
  logic [7:0] perf;
  logic seen;
  logic hold [2];
  logic [4:0] burst;
  wire ev = d[0] ^ r[3];
  always_ff @(posedge clk) begin
    if (rst) begin
      r <= 8'd0;
      ptr <= 4'd0;
      hits <= 12'd0;
      sat <= 6'd0;
      down <= 10'd700;
      perf <= 8'd0;
      seen <= 1'b0;
      hold <= '{1'b0, 1'b0};
      burst <= 5'd0;
    end else begin
      r <= d + {4'd0, ptr};
      ptr <= ptr == 4'd11 ? 4'd0 : ptr + 4'd1;
      seen <= ev;
      hold[0] <= ev;
      hold[1] <= hold[0];
      if (hold[1] & hold[0]) burst <= burst + 5'd1;
      if (ev) hits <= hits + 12'd1;
      if (seen && ev && sat != 6'd63) sat <= sat + 6'd1;
      down <= down == 10'd0 ? 10'd700 : down - 10'(d[1:0]);
      if (d[7]) perf <= perf + 8'd3;
    end
  end
  assign q = sel ? perf : (d ^ r);
  // A packed array of counters, an element a generate block: the import
  // splits it into registers of one name.
  logic [2:0][9:0] per_r;
  for (genvar i = 0; i < 3; i++) begin : g
    always_ff @(posedge clk)
      if (rst) per_r[i] <= '0;
      else if (d[i]) per_r[i] <= per_r[i] + 10'(i + 1);
  end
endmodule
module Top(input logic clk, input logic rst, input logic [7:0] x, output logic [7:0] y);
  logic [7:0] a, b;
  wire sel = x[6] & x[5];
  Leaf l0(.clk, .rst, .d(x), .sel, .q(a));
  Leaf l1(.clk, .rst, .d(a), .sel, .q(b));
  Leaf l2(.clk, .rst, .d(b), .sel, .q(y));
  logic [15:0] total;
  always_ff @(posedge clk)
    if (rst) total <= 16'd0;
    else total <= total + 16'(a[0]) + 16'(b[0]) + 16'(y[0]);
endmodule
