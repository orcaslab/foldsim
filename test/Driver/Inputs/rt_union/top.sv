// A record register one of whose fields is a packed union, beside fields
// whose bits follow N. The record (a packed struct) holds a kind bit, a mask
// of N bits, an index of $clog2(N) + 1 bits, an argument that is one of two
// packed structs of the same 7 bits (a packed union: which one, the kind bit
// says) and a tail of two bits (the index always below N); it is loaded from the data or stepped in
// place field by field, the argument through either member. The union's own
// bits do not follow N, but the record's type does (the mask and the index
// before it), so the record register is another type at another N.
`ifndef N
`define N 8
`endif
`define TW ($clog2(`N) + 1)
module Unit(input logic clk, input logic rst, input logic [7:0] d, output logic [7:0] q);
  typedef struct packed { logic [2:0] hi; logic [3:0] lo; } pair_t;
  typedef struct packed { logic [1:0] pad; logic [4:0] off; } off_t;
  typedef union packed { pair_t pair; off_t off; } arg_t;
  typedef struct packed {
    logic kind;
    logic [`N-1:0] mask;
    logic [`TW-1:0] idx;
    arg_t arg;
    logic [1:0] tail;
  } rec_t;
  rec_t r, n;
  always_comb begin
    n = r;
    if (d[0]) begin
      // (Loaded: the argument made through the member the kind names.)
      n.kind = d[1];
      n.mask = `N'({4{d}}) ^ `N'(`N);
      n.idx = `TW'(d[6:2] % 5'(`N));
      if (d[1]) n.arg.pair = '{hi: d[7:5], lo: d[5:2]};
      else n.arg.off = '{pad: 2'b0, off: d[7:3]};
      n.tail = d[3:2];
    end else begin
      // (Stepped in place: the index around N, its bit of the mask
      // flipped, the argument through the member the kind names.)
      n.idx = (r.idx >= `TW'(`N - 1)) ? '0 : r.idx + `TW'(1);
      n.mask[r.idx] = ~r.mask[r.idx];
      if (r.kind) n.arg.pair.lo = r.arg.pair.lo + 4'(d[7:4]);
      else n.arg.off.off = r.arg.off.off ^ d[6:2];
      n.tail = r.tail + 2'(r.arg.pair.hi[0]);
    end
  end
  always_ff @(posedge clk) r <= rst ? '0 : n;
  assign q = {r.kind, r.arg} ^ 8'(r.mask) ^ 8'(^r.mask) ^ {r.tail, 6'(r.idx)}
           ^ (r.kind ? {4'b0, r.arg.pair.lo} : {r.arg.off.off, 3'b0});
endmodule
module Top(input logic clk, input logic [15:0] x, output logic [15:0] y);
  logic [7:0] c [3];
  assign c[0] = x[7:0];
  for (genvar i = 0; i < 2; i++) begin : g
    Unit u(.clk, .rst(x[15]), .d(c[i] ^ x[14:7] ^ 8'(i)), .q(c[i + 1]));
  end
  assign y = {c[1], c[2]};
endmodule
