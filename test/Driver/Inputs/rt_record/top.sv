// A record of a header above N lanes (a word whose lower field's bits follow
// N): built from its fields, held in a pipeline of registers, compared whole,
// read back by its fields (a sum on the header, a fold of the lanes). The
// generalized model keeps the header at one place at every N (the record's
// fields in their places in the widest word), so building and reading it is
// wiring, not a select among the header's offsets.
`ifndef N
`define N 8
`endif
`ifndef HB
`define HB 6
`endif
module Unit(input logic clk, input logic rst, input logic [7:0] d, output logic [7:0] q);
  localparam L = 4 * `N, R = `HB + L;
  logic [R-1:0] r0, r1, r2, rd;
  logic [1:0][R-1:0] cand;
  logic [`HB-1:0] hdr;
  logic [L-1:0] lanes;
  logic s;
  logic [1:0] wp, rp;
  logic [R-1:0] mem [4];
  logic [3:0] vld;
  always_comb begin
    hdr = r2[R-1 -: `HB] + `HB'(d);
`ifndef FLAT
    for (int i = 0; i < `N; i++) lanes[4*i +: 4] = rd[4*i +: 4] ^ 4'(d >> (i % 4)) ^ 4'(i);
`endif
    // (Two records, one picked by a bit of state: the word read whole.)
    cand[0] = {hdr, lanes};
    cand[1] = {r1[R-1 -: `HB] ^ `HB'(d), r0[L-1:0]};
  end
`ifdef FLAT
  // (FLAT: the lanes each its own assignment, so that the record is one
  // concat of the header and N lanes: values have other numbers of fields.)
  for (genvar i = 0; i < `N; i++) begin : gl
    assign lanes[4*i +: 4] = rd[4*i +: 4] ^ 4'(d >> (i % 4)) ^ 4'(i);
  end
`endif
  always_ff @(posedge clk) begin
    if (rst) begin
      r0 <= '0;
      r1 <= '0;
      r2 <= '0;
      s <= 1'b0;
      wp <= '0;
      rp <= '0;
      vld <= '0;
    end else begin
      s <= s ^ d[2];
      r0 <= d[0] ? cand[s] : r0;
      r1 <= r0;
      r2 <= d[1] ? r1 : r2;
      wp <= wp + 2'(d[3]);
      rp <= rp + 2'(d[4]);
      if (d[3]) vld[wp] <= 1'b1;
    end
    if (d[3]) mem[wp] <= r2;
  end
  // (A row is read once written: the memory is not cleared.)
  assign rd = vld[rp] ? mem[rp] : '0;
  logic [3:0] fold;
  always_comb begin
    fold = '0;
    for (int i = 0; i < `N; i++) fold ^= r2[4*i +: 4] ^ rd[4*i +: 4];
  end
  assign q = {2'(r1[R-1 -: `HB]), fold, 2'(rd[R-1 -: `HB])} ^ 8'(r0 == r1);
endmodule
module Top(input logic clk, input logic [15:0] x, output logic [15:0] y);
  logic [7:0] c [3];
  assign c[0] = x[7:0];
  for (genvar i = 0; i < 2; i++) begin : g
    Unit u(.clk, .rst(x[15]), .d(c[i] ^ x[14:7] ^ 8'(i)), .q(c[i + 1]));
  end
  assign y = {c[1], c[2]};
endmodule
