// A word of N elements whose ELEMENT bits follow N (a tag of $clog2(N+1)
// bits inside each), put together by concats, passed through storage and
// switching that know nothing of its fields -- two queues of two entries, an
// arbiter with AND/OR gating, a pipe register -- and taken apart by extracts.
// Low-packed (each value's word at the low bits of the widest), element i is
// at i times another number of bits at each value: every step of the way is
// a select among shifts. foldsim-generalize-sizes `layout` keeps the word
// spread, element i at one place at every N, so that the queues, the arbiter
// and the register are as they are and both ends are wiring.
//   NESTED: an element is {hi, tag, lo} (the field that grows in the middle),
//     held element by element in registers of its own before the word is put
//     together, under a header above the elements; hi and the header are read
//     after the transport.
//   MEM: the first queue's entries are a memory's rows (written whole, read
//     where the queue has one), not registers.
//   LOOP: a lane's tag is read out of a memory of tags (rows of the tag's
//     bits, which follow N), which is written the tag the word has after the
//     transport: a field of the spread word and a memory feed one another.
//   CONFLICT: the word is also read as a number (a sum, an ordered compare)
//     and at bits that are no field's at every value (a fixed bit range, and
//     one whose low bit follows N by another rule): converted where read.
`ifndef N
`define N 8
`endif
module Unit(input logic clk, input logic rst, input logic [7:0] d, output logic [7:0] q);
  localparam TW = $clog2(`N + 1);
`ifdef NESTED
  localparam EW = 3 + TW + 2, HB = 6;
`else
  localparam EW = 4 + TW, HB = 0;
`endif
  localparam WW = HB + `N * EW;
  // Per lane: state, and the two elements made of it.
  logic [3:0] st [`N];
  logic [EW-1:0] ea [`N], eb [`N];
  logic [`N*EW-1:0] la, lb;
  logic [7:0] cnt;
`ifdef LOOP
  // (The rows written since the reset: only those are read.)
  logic [3:0] tv;
  logic [TW-1:0] tr [`N];
  logic [`N-1:0] lh;
  always_ff @(posedge clk)
    if (rst) tv <= '0;
    else if (pv) tv[cnt[1:0]] <= 1'b1;
`endif
  for (genvar i = 0; i < `N; i++) begin : lane
    wire [3:0] va = st[i] ^ 4'(d >> (i % 5)) ^ 4'(i);
    wire [3:0] vb = st[i] + 4'(d[3:0]) + 4'(i);
`ifdef LOOP
    // (The tag out of a memory of tags, which is written the tag the word
    // has after the transport: memory, word, memory.)
    logic [TW-1:0] tm [4];
    always_ff @(posedge clk)
      if (pv) tm[cnt[1:0]] <= pipe[i*EW +: TW];
    wire [TW-1:0] ta = d[5] && tv[d[4:3]] ? tm[d[4:3]] : TW'(cnt + 8'(i)), tb = TW'(8'(i) ^ d);
    // (A row read whole: compared, and as a number.)
    assign tr[i] = tv[d[4:3]] ? tm[d[4:3]] : '0;
    assign lh[i] = tv[d[4:3]] && tm[d[4:3]] == TW'(cnt);
`else
    wire [TW-1:0] ta = TW'(cnt + 8'(i)), tb = TW'(8'(i) ^ d);
`endif
`ifdef NESTED
    // (The elements held a cycle, each a word of its own.)
    logic [EW-1:0] ra, rb;
    always_ff @(posedge clk)
      if (rst) begin
        ra <= '0;
        rb <= '0;
      end else begin
        ra <= {va[3:1], ta, va[1:0]};
        rb <= d[7] ? {vb[3:1], tb, vb[1:0]} : rb;
      end
    assign ea[i] = ra;
    assign eb[i] = rb;
`else
    assign ea[i] = {va, ta};
    assign eb[i] = {vb, tb};
`endif
    assign la[i*EW +: EW] = ea[i];
    assign lb[i*EW +: EW] = eb[i];
  end
  logic [WW-1:0] wa, wb;
`ifdef NESTED
  assign wa = {6'(d ^ cnt), la};
  assign wb = {6'(cnt), lb};
`else
  assign wa = la;
  assign wb = lb;
`endif
  // Two queues of two entries (words as they come), an arbiter, a register.
  logic [WW-1:0] a0, a1, b0, b1, pipe;
`ifdef MEM
  logic [WW-1:0] am [2];
`endif
  logic [1:0] an, bn;
  logic arp, awp, brp, bwp, last, pv;
  wire apush = d[0] && an != 2'd2, bpush = d[1] && bn != 2'd2;
  wire areq = an != 2'd0, breq = bn != 2'd0;
`ifdef MEM
  wire [WW-1:0] ahead = areq ? am[arp] : '0;
`else
  wire [WW-1:0] ahead = arp ? a1 : a0;
`endif
  wire [WW-1:0] bhead = brp ? b1 : b0;
  wire take = d[2] || !pv;
  wire ga = areq && (!breq || last), gb = breq && !ga;
  wire [WW-1:0] picked = ({WW{ga}} & ahead) | ({WW{gb}} & bhead);
  always_ff @(posedge clk) begin
    if (rst) begin
      a0 <= '0; a1 <= '0; b0 <= '0; b1 <= '0; pipe <= '0;
      an <= '0; bn <= '0;
      arp <= 1'b0; awp <= 1'b0; brp <= 1'b0; bwp <= 1'b0; last <= 1'b0; pv <= 1'b0;
      cnt <= '0;
    end else begin
      cnt <= cnt + 8'd3;
      if (apush) begin
`ifndef MEM
        if (awp) a1 <= wa; else a0 <= wa;
`endif
        awp <= ~awp;
      end
      if (bpush) begin
        if (bwp) b1 <= wb; else b0 <= wb;
        bwp <= ~bwp;
      end
      if (take && ga) arp <= ~arp;
      if (take && gb) brp <= ~brp;
      an <= an + 2'(apush) - 2'(take && ga);
      bn <= bn + 2'(bpush) - 2'(take && gb);
      if (take) begin
        pipe <= picked;
        pv <= ga || gb;
        if (ga || gb) last <= gb;
      end
    end
  end
`ifdef MEM
  always_ff @(posedge clk)
    if (apush) am[awp] <= wa;
`endif
  // Taken apart: each lane's value into its state, its tag compared.
  logic [3:0] fold;
  logic [TW-1:0] tags;
  logic hit;
  always_comb begin
    fold = '0;
    tags = '0;
    hit = 1'b0;
    for (int i = 0; i < `N; i++) begin
`ifdef NESTED
      fold ^= {pipe[i*EW + 2 + TW +: 3], pipe[i*EW]} ^ 4'(pipe[i*EW + 1]);
      tags ^= pipe[i*EW + 2 +: TW];
      hit |= pipe[i*EW + 2 +: TW] == TW'(d);
`else
      fold ^= pipe[i*EW + TW +: 4];
      tags ^= pipe[i*EW +: TW];
      hit |= pipe[i*EW +: TW] == TW'(d);
`endif
    end
  end
  for (genvar i = 0; i < `N; i++) begin : back
    always_ff @(posedge clk)
      if (rst) st[i] <= 4'(i);
      else if (pv)
`ifdef NESTED
        st[i] <= st[i] + {pipe[i*EW + 2 + TW +: 3], pipe[i*EW + 1]};
`else
        st[i] <= st[i] + pipe[i*EW + TW +: 4];
`endif
  end
  logic [7:0] extra;
`ifdef CONFLICT
  // (The word as a number, and bits that are no field's.)
  wire [WW-1:0] sum = pipe + WW'(d);
  wire less = ahead < bhead;
  wire [2:0] fixed = WW >= 8 ? 3'(pipe >> 5) : 3'(pipe);
  wire [3:0] odd = 4'(pipe >> (2 * `N));
  assign extra = {sum[WW-1], less, fixed, 3'(sum)} ^ 8'(odd);
`elsif NESTED
  assign extra = 8'(pipe[WW-1 -: 6]) ^ {2'b0, 6'(ahead[WW-1 -: 6] + bhead[WW-1 -: 6])};
`elsif LOOP
  assign extra = 8'(pipe == ahead) ^ {6'(tr[0] + TW'(1)), |lh, 1'b0};
`else
  assign extra = 8'(pipe == ahead);
`endif
  assign q = {fold, 3'(tags), hit} ^ extra ^ 8'(st[0]);
endmodule
module Top(input logic clk, input logic [15:0] x, output logic [15:0] y);
  logic [7:0] c [3];
  assign c[0] = x[7:0];
  for (genvar i = 0; i < 2; i++) begin : g
    Unit u(.clk, .rst(x[15]), .d(c[i] ^ x[14:7] ^ 8'(i)), .q(c[i + 1]));
  end
  assign y = {c[1], c[2]};
endmodule
