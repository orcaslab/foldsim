// Lanes that read a shared memory between two per-lane stages, as an operand
// collector's lanes read a register file: N lanes kept in wide words in
// three modules, each a class. Src holds a word a lane and a mask (written
// for every lane at once, stepped). Unit holds a memory of rows of N words,
// written a lane at a time under a mask of N bits (a row's word of a lane
// from that lane's result), and two read stages in series: stage 1 reads the
// row the tag names and adds, lane by lane, the row's word to the lane's
// own; a piece of logic of each lane (a shift by the lane's low bits) lies
// between the stages; stage 2 reads the row the stage-1 tag names and xors
// its word in. Acc accumulates each lane under the mask and reduces the row
// (a sum, an OR of the signs, a count of the lanes whose mask is set, of
// $clog2(N + 1) bits). The ports of the top do not depend on N.
`ifndef N
`define N 4
`endif
typedef struct packed {
  logic [2:0]            tag;
  logic [`N-1:0]         mask;
  logic [`N-1:0][31:0]   data;
} lram_t;

module LramSrc (
  input  logic        clk,
  input  logic        reset,
  input  logic [1:0]  op,
  input  logic [2:0]  waddr,
  input  logic [15:0] wdata,
  input  logic [7:0]  x_in,
  output lram_t       req
);
  always_ff @(posedge clk) begin
    if (reset) begin
      req <= '0;
    end else begin
      req.tag <= waddr;
      for (int k = 0; k < `N; k++) begin
        if (op == 2'd1) begin
          req.data[k] <= {wdata, x_in, 5'(k), waddr};
          req.mask[k] <= wdata[k % 16] ^ x_in[0];
        end else if (op == 2'd2) begin
          req.data[k] <= req.data[k] + {24'b0, x_in};
        end
      end
    end
  end
endmodule

module LramUnit (
  input  logic  clk,
  input  logic  reset,
  input  lram_t req,
  output lram_t rsp
);
  // The shared memory: 8 rows of N words, a lane's word written under the
  // lane's mask bit (a write mask of N bits, a bit a word).
  logic [`N*32-1:0] ram [8];
  logic [`N*32-1:0] row1, row2;
  logic [`N-1:0][31:0] rd1, rd2;
  logic [`N-1:0] ok1, ok2;
  lram_t s1, s2;
  logic [`N-1:0][31:0] mid;
  // (A word never written reads as zero: a bit a word, cleared by the reset,
  // so that nothing of the memory's first contents is seen.)
  logic [7:0][`N-1:0] wr;
  always_ff @(posedge clk) begin
    for (int k = 0; k < `N; k++)
      if (!reset && rsp.mask[k]) ram[rsp.tag][k*32 +: 32] <= rsp.data[k];
    row1 <= ram[req.tag];
    row2 <= ram[s1.tag];
    for (int k = 0; k < `N; k++) begin
      if (reset) begin
        for (int r = 0; r < 8; r++) wr[r][k] <= 1'b0;
      end else if (rsp.mask[k]) wr[rsp.tag][k] <= 1'b1;
      ok1[k] <= wr[req.tag][k];
      ok2[k] <= wr[s1.tag][k];
    end
  end
  for (genvar k = 0; k < `N; k++) begin : g_rd
    assign rd1[k] = ok1[k] ? row1[k*32 +: 32] : '0;
    assign rd2[k] = ok2[k] ? row2[k*32 +: 32] : '0;
  end
  // (A lane's own logic between the two reads.)
  for (genvar k = 0; k < `N; k++) begin : g_mid
    assign mid[k] = (s1.data[k] + rd1[k]) << s1.data[k][1:0];
  end
  always_ff @(posedge clk) begin
    if (reset) begin
      s1 <= '0;
      s2 <= '0;
      rsp <= '0;
    end else begin
      s1 <= req;
      s2.tag <= s1.tag;
      s2.mask <= s1.mask;
      for (int k = 0; k < `N; k++) begin
        s2.data[k] <= s1.mask[k] ? mid[k] : s1.data[k];
        rsp.data[k] <= s2.mask[k] ? s2.data[k] ^ rd2[k] : s2.data[k];
      end
      rsp.tag <= s2.tag;
      rsp.mask <= s2.mask;
    end
  end
endmodule

module LramAcc (
  input  logic        clk,
  input  logic        reset,
  input  lram_t       rsp,
  output logic [31:0] total,
  output logic        neg
);
  localparam CB = $clog2(`N + 1);
  logic [`N-1:0][31:0] acc;
  logic [CB-1:0] live, live_r;
  always_ff @(posedge clk) begin
    for (int k = 0; k < `N; k++)
      if (reset) acc[k] <= 0;
      else if (rsp.mask[k]) acc[k] <= acc[k] + rsp.data[k];
    live_r <= reset ? '0 : live;
  end
  always_comb begin
    total = 32'(live_r);
    neg = 0;
    live = '0;
    for (int k = 0; k < `N; k++) begin
      total = total + acc[k];
      neg = neg | acc[k][31];
      live = live + CB'(rsp.mask[k]);
    end
  end
endmodule

module LramRow (
  input  logic        clk,
  input  logic        reset,
  input  logic [1:0]  op,
  input  logic [2:0]  waddr,
  input  logic [15:0] wdata,
  input  logic [7:0]  x_in,
  output logic [31:0] total,
  output logic        neg
);
  lram_t req, rsp;
  LramSrc src (.clk, .reset, .op, .waddr, .wdata, .x_in, .req);
  LramUnit unit (.clk, .reset, .req, .rsp);
  LramAcc acc (.clk, .reset, .rsp, .total, .neg);
endmodule
