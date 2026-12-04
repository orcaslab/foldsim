// Counters in packed structs, as designers keep a module's statistics: a
// register of a struct type whose fields count. Nothing here is an observer
// by name: foldsim-lift-counters finds the counting fields by structure.
//   Leaf.stat   live, read out only (onto q when `sel`): a struct register
//               written whole ({reads, writes, lat, mode}), its `lat` adding
//               a gauge (pend, read by arithmetic: no counter to lift) and
//               its `mode` no counter (a value loaded); `writes` counts an
//               event of deep logic (more than the bound a depth-first
//               walk of the counting takes before the field's own read)
//   Leaf.ev     dead: a struct register written field by field, one field a
//               struct itself ({hit: {n, m}, miss})
//   Leaf.pair   dead: a packed array of two structs, an element a generate
//               block (the import's parts of one name, each a struct)
//   Top.tot     dead: a struct register of the top, {a, b}
// The leaf's `ptr` wraps at `DEPTH (16 by default): the leaf as a class of
// run-time sizes, whose struct registers foldsim-generalize-sizes splits
// into a register per field.
`ifndef DEPTH
`define DEPTH 16
`endif
typedef struct packed {
  logic [9:0] reads;
  logic [9:0] writes;
  logic [11:0] lat;
  logic [1:0] mode;
} stat_t;
typedef struct packed {
  logic [5:0] n;
  logic [3:0] m;
} hit_t;
typedef struct packed {
  hit_t hit;
  logic [6:0] miss;
} ev_t;
typedef struct packed {
  logic [4:0] lo;
  logic [7:0] hi;
} pair_t;
function automatic logic [9:0] deep(logic [7:0] v);
  logic [9:0] x = {2'b0, v};
  for (int i = 0; i < 100; i++) x = (x ^ {x[8:0], x[9]}) + 10'(i * 7 + 1);
  return {9'd0, x[0] ^ x[9]};
endfunction
module Leaf #(parameter int DEPTH = `DEPTH, localparam int AW = $clog2(DEPTH))
  (input logic clk, input logic rst, input logic [7:0] d, input logic sel, output logic [7:0] q);
  logic [7:0] r;
  logic [AW-1:0] ptr;
  logic [3:0] pend;
  stat_t stat;
  ev_t ev;
  wire up = d[0] ^ r[3], down = d[1] & r[0];
  always_ff @(posedge clk) begin
    if (rst) begin
      r <= 8'd0;
      ptr <= '0;
      pend <= 4'd0;
      stat <= '0;
      ev <= '0;
    end else begin
      r <= d + r + 8'(ptr);
      ptr <= ptr + AW'(d[1]);
      pend <= pend + 4'(up) - 4'(down);
      stat <= '{reads: stat.reads + 10'(d[2]), writes: stat.writes + deep(d),
                lat: stat.lat + 12'(pend), mode: d[6:5]};
      if (up) ev.hit.n <= ev.hit.n + 6'd1;
      if (up & d[5]) ev.hit.m <= ev.hit.m + 4'd3;
      if (down) ev.miss <= ev.miss + 7'd1;
    end
  end
  assign q = sel ? (d[7] ? stat[33:26] : d[6] ? stat[21:14] : stat[9:2]) : (d ^ r);
  pair_t [1:0] pair;
  for (genvar i = 0; i < 2; i++) begin : g
    always_ff @(posedge clk)
      if (rst) pair[i] <= '0;
      else begin
        if (d[i]) pair[i].lo <= pair[i].lo + 5'(i + 1);
        if (d[i + 2]) pair[i].hi <= pair[i].hi + 8'd1;
      end
  end
endmodule
module Top(input logic clk, input logic rst, input logic [7:0] x, output logic [7:0] y);
  logic [7:0] a, b;
  wire sel = x[6] & x[5];
  Leaf l0(.clk, .rst, .d(x), .sel, .q(a));
  Leaf l1(.clk, .rst, .d(a), .sel, .q(b));
  Leaf l2(.clk, .rst, .d(b), .sel, .q(y));
  struct packed { logic [8:0] a; logic [8:0] b; } tot;
  always_ff @(posedge clk)
    if (rst) tot <= '0;
    else begin
      tot.a <= tot.a + 9'(a[0]);
      tot.b <= tot.b + 9'(b[1]) + 9'(y[2]);
    end
endmodule
