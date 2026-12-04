// Units whose fields are $clog2(N) (or $clog2(N+1)) bits wide and TRUNCATE:
// at a smaller N the unit is another function of the same inputs.
`ifndef N
`define N 8
`endif
`define LB ((`N) > 1 ? $clog2(`N) : 1)
`define CB ($clog2((`N) + 1))
`ifdef PERMUTE
// Index/permute: N slots; the write index and the read index are the low
// LB bits of the data (truncated), the read one offset by a pointer of LB
// bits that wraps modulo 2**LB.
module Unit(input logic clk, input logic rst, input logic [7:0] d, output logic [7:0] q);
  logic [7:0] slot [`N];
  logic [`LB-1:0] ptr;
  wire [`LB-1:0] wi = d[4 +: `LB];
  wire [`LB-1:0] ri = d[0 +: `LB] + ptr;
  always_ff @(posedge clk) begin
    ptr <= rst ? '0 : ptr + 1'b1;
    for (int i = 0; i < `N; i++)
      if (rst) slot[i] <= 8'(i);
      else if (wi == `LB'(i)) slot[i] <= d;
  end
  assign q = (32'(ri) < `N) ? slot[ri] : d;
endmodule
`elsif TAGREC
// Records passed on under a tag that widens with N: a word {data, tag} of
// 8 + LB bits; its data taken out above the tag and put in a second word
// above a tag one bit wider (moved by one number at every N), and in a third
// at a fixed bit (moved by a number that follows N); a packed array of N
// such records, shifted along, an element read back out at a fixed index
// and at one cut off the data.
module Unit(input logic clk, input logic rst, input logic [7:0] d, output logic [7:0] q);
  logic [8+`LB-1:0] w1;
  logic [8+`LB:0] w2;
  logic [11:0] w3;
  logic [`N-1:0][8+`LB-1:0] recs;
  wire [`LB-1:0] idx = d[2 +: `LB];
  wire [8+`LB-1:0] pick = (32'(idx) < `N) ? recs[idx] : w1;
  always_ff @(posedge clk) begin
    w1 <= rst ? '0 : {d ^ recs[0][`LB +: 8], `LB'(d)};
    w2 <= rst ? '0 : {w1[`LB +: 8], {1'b1, w1[`LB-1:0]} ^ (`LB+1)'(d[7:4])};
    w3 <= rst ? '0 : {d[0], w1[`LB +: 8], w2[`LB+1 +: 3]};
    recs <= rst ? '0 : {recs, w1} [(8+`LB)*`N-1:0];
  end
  assign q = w2[`LB+1 +: 8] ^ w3[10:3] ^ pick[`LB +: 8] ^ 8'(recs[`N-1][`LB-1:0]) ^ {w3[11], w3[2:0], 4'(w2[`LB:0])};
endmodule
`elsif SHUFFLE
// A shuffle over N lanes (4 bits each, packed): lane i takes lane
// (i - b) or (i + b) or (i ^ b), b the low LB bits of the data, where that
// lane is in bounds and its mask bit set.
module Unit(input logic clk, input logic rst, input logic [7:0] d, output logic [7:0] q);
  logic [`N-1:0][3:0] v, r;
  logic [`N-1:0] tmask;
  wire [`LB-1:0] bval = d[0 +: `LB];
  for (genvar i = 0; i < `N; i++) begin : g
    wire [`LB:0] up = `LB'(i) - bval;
    wire [`LB:0] down = `LB'(i) + bval;
    wire [`LB-1:0] bfly = `LB'(i) ^ bval;
    logic [`LB-1:0] lane;
    logic ok;
    always_comb
      case (d[7:6])
        2'd0: begin lane = up[`LB-1:0]; ok = $signed(up) >= $signed({1'b0, `LB'(0)}); end
        2'd1: begin lane = down[`LB-1:0]; ok = down <= {1'b0, `LB'(`N - 1)}; end
        default: begin lane = bfly; ok = 32'(bfly) <= `N - 1; end
      endcase
    wire take = ok && tmask[lane];
    assign r[i] = take ? v[lane] : v[i];
  end
  always_ff @(posedge clk) begin
    tmask <= rst ? '1 : {tmask[`N-1:0], d[5] ^ tmask[`N-1]} [`N-1:0];
    v <= rst ? '0 : d[5] ? r : {v, d[3:0]} [`N*4-1:0];
  end
  logic [3:0] fold;
  always_comb begin
    fold = '0;
    for (int i = 0; i < `N; i++) fold ^= v[i];
  end
  assign q = {fold, v[0]};
endmodule
`elsif ENCODE
// A popcount and a priority encoder over N request bits: the count is
// $clog2(N+1) bits, the index LB bits.
module Unit(input logic clk, input logic rst, input logic [7:0] d, output logic [7:0] q);
  logic [`N-1:0] req;
  logic [`CB-1:0] cnt, total;
  logic [`LB-1:0] first;
  always_comb begin
    cnt = '0;
    for (int i = 0; i < `N; i++) cnt += `CB'(req[i]);
    first = '0;
    for (int i = `N - 1; i >= 0; i--) if (req[i]) first = `LB'(i);
  end
  always_ff @(posedge clk) begin
    req <= rst ? '0 : `N'({req, d[0]} ^ {`N{d[1]}});
    total <= rst ? '0 : total + cnt;
  end
  assign q = {4'(total), 4'(first)} ^ 8'(cnt);
endmodule
`elsif RECORD
// A record carried as a word (foldsim-split-words): {id (4 bits), mask (N
// bits), lanes (N x 2 bits), pay (8 bits)}, put together once, held in a
// register, in a two-row memory and in a second register, and read back by
// its fields. Every field above `pay` sits at a place that follows N.
module Unit(input logic clk, input logic rst, input logic [7:0] d, output logic [7:0] q);
  localparam int W = 4 + `N + 2 * `N + 8;
  logic [`N-1:0] mask;
  logic [`N-1:0][1:0] lanes;
  logic [W-1:0] s0, s1;
  logic [W-1:0] ram [2];
  logic wp;
  logic [1:0] primed;
  wire [W-1:0] rec = {d[7:4], mask, lanes, d};
  always_ff @(posedge clk) begin
    mask <= rst ? '0 : mask ^ {`N{d[0]}} ^ `N'(d);
    for (int i = 0; i < `N; i++)
      lanes[i] <= rst ? 2'(i) : lanes[i] + 2'(d[i % 8]);
    wp <= rst ? 1'b0 : ~wp;
    primed <= rst ? 2'd0 : primed == 2'd3 ? 2'd3 : primed + 2'd1;
    if (rst) s0 <= '0;
    else if (d[1]) s0 <= rec;
    if (!rst) ram[wp] <= s0;
    s1 <= rst ? '0 : (d[2] && primed == 2'd3) ? ram[~wp] : s0;
  end
  wire [3:0] id = s1[W-1 -: 4];
  wire [`N-1:0] m = s1[8 + 2 * `N +: `N];
  wire [`N-1:0][1:0] l = s1[8 +: 2 * `N];
  logic [1:0] fold;
  always_comb begin
    fold = '0;
    for (int i = 0; i < `N; i++) fold ^= m[i] ? l[i] : 2'd0;
  end
  assign q = {id, 2'b0, fold} ^ s1[7:0];
endmodule
`elsif FANREC
// A record {pay (8 bits), tag (LB bits, lowest)} written into one of N
// buffers (a register an instance), held there, and one buffer read back by
// a run-time index and by its fields. The buffers and the record are one
// word network of N registers: as many as N says.
module Unit(input logic clk, input logic rst, input logic [7:0] d, output logic [7:0] q);
  localparam int W = 8 + `LB;
  wire [W-1:0] rec = {d ^ 8'h5a, `LB'(d[7:5])};
  logic [W-1:0] bufs [`N];
  for (genvar i = 0; i < `N; i++) begin : g
    logic [W-1:0] r;
    always_ff @(posedge clk)
      if (rst) r <= '0;
      else if (32'(d[2:0]) == i) r <= rec;
    assign bufs[i] = r;
  end
  logic [`LB-1:0] at;
  always_ff @(posedge clk) at <= rst ? '0 : at + `LB'(d[4:3]);
  wire [W-1:0] pick = 32'(at) < `N ? bufs[at] : rec;
  assign q = pick[`LB +: 8] ^ 8'(pick[`LB-1:0]);
endmodule
`elsif PICKREC
// Records picked by AND-OR logic (who holds a bus), then read by their
// fields: two words {pay (8 bits), mask (N bits), tag (CB bits, lowest)},
// each put together and held in a register, one picked by a gate of each
// ANDed in and the two ORed, the pick read by its fields and put into a
// third register as a new record {pay, tag ^ mask's low bits, mask} (another
// order). As words, every field above the tag sits at a place that follows N.
module Unit(input logic clk, input logic rst, input logic [7:0] d, output logic [7:0] q);
  localparam int W = 8 + `N + `CB;
  logic [W-1:0] a, b;
  logic [8+`CB+`N-1:0] c;
  logic sel;
  wire [W-1:0] pick = (a & {W{sel}}) | (b & {W{~sel}});
  wire [7:0] pay = pick[W-1 -: 8];
  wire [`N-1:0] mask = pick[`CB +: `N];
  wire [`CB-1:0] tag = pick[`CB-1:0];
  always_ff @(posedge clk) begin
    sel <= rst ? 1'b0 : d[3] ^ sel;
    if (rst) a <= '0;
    else if (d[0]) a <= {d, `N'(d) ^ a[`CB +: `N], `CB'(d[7:5])};
    if (rst) b <= '0;
    else if (d[1]) b <= {~d, b[`CB +: `N] + `N'(1), `CB'(d[2:0])};
    c <= rst ? '0 : {pay, tag ^ `CB'(mask), mask};
  end
  assign q = c[`CB+`N +: 8] ^ 8'(c[`N +: `CB]) ^ 8'(c[`N-1:0]) ^ {7'(mask), ^tag};
endmodule
`elsif LANEREC
// A record carried as a word whose mask is put together a bit a lane
// (foldsim-split-words, runs): {id (4 bits), mask (N pieces of 1 bit),
// lanes (N x 2 bits), pay (7 bits)}. The concatenation cuts the word into
// as many fields as N says; each run of neighbouring fields of one width is
// one field, the same fields at every N.
module Unit(input logic clk, input logic rst, input logic [7:0] d, output logic [7:0] q);
  localparam int W = 4 + `N + 2 * `N + 7;
  logic [`N-1:0] mask, mk;
  logic [`N-1:0][1:0] lanes;
  logic [W-1:0] s0, s1;
  for (genvar i = 0; i < `N; i++) begin : g_mk
    assign mk[i] = mask[i] ^ d[i % 8];
  end
  wire [W-1:0] rec = {d[7:4], mk, lanes, d[6:0]};
  always_ff @(posedge clk) begin
    mask <= rst ? '0 : mask ^ {`N{d[0]}} ^ `N'(d);
    for (int i = 0; i < `N; i++)
      lanes[i] <= rst ? 2'(i) : lanes[i] + 2'(d[i % 8]);
    if (rst) s0 <= '0;
    else if (d[1]) s0 <= rec;
    s1 <= rst ? '0 : d[2] ? s0 : s1;
  end
  wire [3:0] id = s1[W-1 -: 4];
  wire [`N-1:0] m = s1[7 + 2 * `N +: `N];
  wire [`N-1:0][1:0] l = s1[7 +: 2 * `N];
  logic [1:0] fold;
  always_comb begin
    fold = '0;
    for (int i = 0; i < `N; i++) fold ^= m[i] ? l[i] : 2'd0;
  end
  assign q = {id, 2'b0, fold} ^ {1'b0, s1[6:0]};
endmodule
`elsif LANEANCHOR
// A record whose lanes are put together a piece a lane, beside a field of N
// bits that has the width of its neighbour at one N (foldsim-split-words,
// runs between fixed ends): {v (1 bit), lanes (N pieces of 3 bits), c (4
// bits), m (N bits)}. At N = 4, m and c are a run of one width: the runs of
// that value differ from the others', the lowest fields below the first run
// every value has (m, c) stay apart.
module Unit(input logic clk, input logic rst, input logic [7:0] d, output logic [7:0] q);
  localparam int W = 1 + 3 * `N + 4 + `N;
  logic [`N-1:0] m;
  logic [3:0] c;
  logic [`N-1:0][2:0] lanes;
  logic [3*`N-1:0] lp;
  logic [W-1:0] s0, s1;
  for (genvar i = 0; i < `N; i++) begin : g_lp
    assign lp[3*i +: 3] = lanes[i] + 3'(d[i % 8]);
  end
  wire [W-1:0] rec = {d[7], lp, c, m};
  always_ff @(posedge clk) begin
    m <= rst ? '0 : m ^ {`N{d[0]}} ^ `N'(d);
    c <= rst ? '0 : c + d[3:0];
    for (int i = 0; i < `N; i++)
      lanes[i] <= rst ? 3'(i) : lanes[i] + 3'(d[i % 8]);
    if (rst) s0 <= '0;
    else if (d[1]) s0 <= rec;
    s1 <= rst ? '0 : d[2] ? s0 : s1;
  end
  wire [`N-1:0][2:0] l = s1[4 + `N +: 3 * `N];
  logic [2:0] fold;
  always_comb begin
    fold = '0;
    for (int i = 0; i < `N; i++) fold ^= s1[i] ? l[i] : 3'd0;
  end
  assign q = {s1[W-1], s1[`N +: 4], fold};
endmodule
`elsif RECRUN
// Two records {rw (1 bit), addr (6 bits), data (8 bits), tag (LB bits)} --
// one put together of constants but for its address and tag, as a read-only
// requester's -- picked by a run-time index (an arbiter), held in a register
// as a word and read back by its fields. Split (foldsim-split-words), the
// fields above the tag keep their places among themselves at every N: they
// are one field of the word, a run of several fields of the record, in the
// record's order (its first field the highest).
typedef struct packed {
  logic rw;
  logic [5:0] addr;
  logic [7:0] data;
  logic [`LB-1:0] tag;
} req_t;
module Unit(input logic clk, input logic rst, input logic [7:0] d, output logic [7:0] q);
  localparam int W = 1 + 6 + 8 + `LB;
  req_t a, b, r;
  logic sel;
  logic [W-1:0] ins [2];
  logic [W-1:0] s;
  always_ff @(posedge clk) begin
    sel <= rst ? 1'b0 : sel ^ d[3];
    a <= rst ? '0 : '{rw: d[0], addr: d[6:1], data: d ^ 8'h3c, tag: `LB'(d[7:5])};
  end
  assign b = '{rw: 1'b0, addr: ~d[5:0], data: 8'h0, tag: `LB'(d[2:0])};
  assign ins[0] = a;
  assign ins[1] = b;
  always_ff @(posedge clk)
    if (rst) s <= '0;
    else if (d[1] | d[4]) s <= ins[sel];
  assign r = req_t'(s);
  assign q = {r.rw, r.addr[5:1], 2'(r.tag)} ^ r.data ^ {2'b0, r.addr};
endmodule
`elsif CARRY
// A sum whose carry is read, beside a pointer of LB bits: the sum of two
// numbers of 4 bits held in 8 has 5 bits that count. (The check that the
// form each value's model is compared in -- narrowed to the bits its values
// need -- is still the model elaborated: a narrowing that forgot the carry
// would cut the sum to 4 bits in the generalized model and in every value's
// own model alike.)
module Unit(input logic clk, input logic rst, input logic [7:0] d, output logic [7:0] q);
  logic [`LB-1:0] p;
  logic [3:0] a, b;
  logic [7:0] s;
  always_ff @(posedge clk) begin
    p <= rst ? '0 : p + `LB'(d[1:0]);
    a <= rst ? '0 : d[3:0];
    b <= rst ? '0 : d[7:4];
    s <= rst ? '0 : 8'(a) + 8'(b);
  end
  assign q = s ^ 8'(p);
endmodule
`elsif PORTREC
// A record on a port between two classes (foldsim-split-wired-outputs
// structs): Src makes {id (4 bits), mask (N bits), lanes (N x 2 bits), pay
// (8 bits)} and Dst reads it by its fields. As one word between their models
// every field above `pay` sits at a place that follows N.
typedef struct packed {
  logic [3:0] id;
  logic [`N-1:0] mask;
  logic [`N-1:0][1:0] lanes;
  logic [7:0] pay;
} rec_t;
module Src(input logic clk, input logic rst, input logic [7:0] d, output rec_t r);
  logic [`N-1:0] mask;
  logic [`N-1:0][1:0] lanes;
  always_ff @(posedge clk) begin
    mask <= rst ? '0 : mask ^ {`N{d[0]}} ^ `N'(d);
    for (int i = 0; i < `N; i++)
      lanes[i] <= rst ? 2'(i) : lanes[i] + 2'(d[i % 8]);
  end
  assign r = '{id: d[7:4], mask: mask, lanes: lanes, pay: d};
endmodule
module Dst(input logic clk, input logic rst, input rec_t r, output logic [7:0] q);
  logic [7:0] acc;
  logic [1:0] fold;
  always_comb begin
    fold = '0;
    for (int i = 0; i < `N; i++) fold ^= r.mask[i] ? r.lanes[i] : 2'd0;
  end
  always_ff @(posedge clk) acc <= rst ? '0 : acc + {r.id, 2'b0, fold};
  assign q = acc ^ r.pay;
endmodule
`elsif PORTARR
// Records on a port as an ARRAY OF WORDS between two classes
// (foldsim-split-wired-outputs structs): Src makes two words, each a record
// {pay (8 bits), lanes (N x 2 bits), mask (N bits), tag (N bits, lowest)}
// cast to bits, and Dst casts them back and reads the fields. As words, every
// field above the tag sits at a place that follows N.
typedef struct packed {
  logic [7:0] pay;
  logic [`N-1:0][1:0] lanes;
  logic [`N-1:0] mask;
  logic [`N-1:0] tag;
} rec_t;
localparam int RW = $bits(rec_t);
module Src(input logic clk, input logic rst, input logic [7:0] d, output logic [1:0][RW-1:0] r);
  logic [`N-1:0] mask;
  logic [`N-1:0][1:0] lanes;
  always_ff @(posedge clk) begin
    mask <= rst ? '0 : mask ^ {`N{d[0]}} ^ `N'(d);
    for (int i = 0; i < `N; i++)
      lanes[i] <= rst ? 2'(i) : lanes[i] + 2'(d[i % 8]);
  end
  rec_t a, b;
  assign a = '{pay: d, lanes: lanes, mask: mask, tag: `N'(d[7:4])};
  assign b = '{pay: ~d, lanes: ~lanes, mask: mask ^ `N'(d), tag: `N'(d[3:0])};
  assign r = {b, a};
endmodule
module Dst(input logic clk, input logic rst, input logic [1:0][RW-1:0] r, output logic [7:0] q);
  logic [7:0] acc;
  logic [1:0] fold;
  rec_t a, b;
  assign a = rec_t'(r[0]);
  assign b = rec_t'(r[1]);
  always_comb begin
    fold = '0;
    for (int i = 0; i < `N; i++) fold ^= a.mask[i] ? a.lanes[i] : b.lanes[i];
  end
  always_ff @(posedge clk) acc <= rst ? '0 : acc + {4'(a.tag ^ b.tag), 2'b0, fold};
  assign q = acc ^ a.pay ^ b.pay;
endmodule
`elsif PICKOUT
// A word of N lanes (4 bits each) picked by a run-time index from two
// candidates, held in a register and passed out on a port of N lanes (an
// arbiter's output buffer: the element of a packed array the grant picks).
// At a smaller N the port is narrower: in the model of every N its bits
// above the lanes are zero, through the pick and the register.
module Src(input logic clk, input logic rst, input logic [7:0] d, output logic [4*`N-1:0] w);
  logic [1:0][4*`N-1:0] cand;
  logic [4*`N-1:0] a, b;
  logic idx;
  always_ff @(posedge clk) begin
    idx <= rst ? 1'b0 : idx ^ d[0];
    for (int i = 0; i < `N; i++) begin
      a[4*i +: 4] <= rst ? 4'(i) : a[4*i +: 4] + d[3:0];
      b[4*i +: 4] <= rst ? 4'(0) : b[4*i +: 4] ^ 4'(d >> (i % 5));
    end
    w <= rst ? '0 : d[1] ? cand[idx] : w;
  end
  assign cand = {b, a};
endmodule
module Dst(input logic clk, input logic rst, input logic [4*`N-1:0] w, output logic [7:0] q);
  logic [7:0] acc;
  logic [3:0] fold;
  always_comb begin
    fold = '0;
    for (int i = 0; i < `N; i++) fold ^= w[4*i +: 4];
  end
  always_ff @(posedge clk) acc <= rst ? '0 : acc + {w[3:0], fold};
  assign q = acc;
endmodule
`else
// A counter that wraps modulo 2**LB, and one of $clog2(N+1) bits that
// counts down from N.
module Unit(input logic clk, input logic rst, input logic [7:0] d, output logic [7:0] q);
  logic [`LB-1:0] ptr;
  logic [`CB-1:0] left;
  always_ff @(posedge clk) begin
    ptr <= rst ? '0 : ptr + `LB'(d[1:0]);
    left <= rst ? `CB'(`N) : left == 0 ? `CB'(`N) : left - 1'b1;
  end
  assign q = d + 8'(ptr) + {8'(left), 4'b0}[7:0];
endmodule
`endif
module Top(input logic clk, input logic [15:0] x, output logic [15:0] y);
  logic [7:0] c [4];
  assign c[0] = x[7:0];
  for (genvar i = 0; i < 3; i++) begin : g
`ifdef PORTREC
    rec_t r;
    Src s(.clk, .rst(x[15]), .d(c[i] ^ 8'(i)), .r);
    Dst t(.clk, .rst(x[15]), .r, .q(c[i + 1]));
`elsif PICKOUT
    logic [4*`N-1:0] w;
    Src s(.clk, .rst(x[15]), .d(c[i] ^ 8'(i)), .w);
    Dst t(.clk, .rst(x[15]), .w, .q(c[i + 1]));
`elsif PORTARR
    logic [1:0][RW-1:0] r;
    logic [7:0] q;
    rec_t p;
    Src s(.clk, .rst(x[15]), .d(c[i] ^ 8'(i)), .r);
    Dst t(.clk, .rst(x[15]), .r, .q);
    // (A record picked by a run-time index where the two meet, read by its
    // fields.)
    assign p = rec_t'(r[x[13]]);
    assign c[i + 1] = q ^ p.pay ^ 8'(p.tag) ^ 8'(p.mask);
`else
    Unit u(.clk, .rst(x[15]), .d(c[i] ^ 8'(i)), .q(c[i + 1]));
`endif
  end
  assign y = {c[2] ^ x[14:8], c[3]};
endmodule
