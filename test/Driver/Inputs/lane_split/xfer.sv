// Lanes that cross class boundaries: a row of N lanes kept in wide words in
// three modules, each a class, that pass the lanes to each other in packed
// structs (a field of N x 32 bits and a mask of N bits): Src holds the lanes'
// operands (written for every lane at once, each offset by its index, and
// stepped), Exe computes on each lane under the mask, Acc accumulates each
// lane and reduces the row (a sum, an OR of the signs). The ports of the top
// do not depend on N; the classes' ports do.
`ifndef N
`define N 4
`endif
typedef struct packed {
  logic [2:0]            tag;
  logic [`N-1:0]         mask;
  logic [`N-1:0][31:0]   data;
} xfer_t;

module XferSrc (
  input  logic        clk,
  input  logic        reset,
  input  logic [1:0]  op,
  input  logic [2:0]  waddr,
  input  logic [15:0] wdata,
  input  logic [7:0]  x_in,
  output xfer_t       req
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

`ifdef MON
// (-DMON: XferExe holds XferMon, a class of no lanes whose output is a struct
// with a field of N bits (the last N tag bits, shifted in), and passes it on as
// its own output: the lane holder's port is put in leaf fields, its netlist
// casting XferMon's struct to them; the top folds it into the sign.)
typedef struct packed {
  logic          flag;
  logic [`N-1:0] live;
} mon_t;

module XferMon (
  input  logic          clk,
  input  logic          reset,
  input  logic [2:0]    t,
  output mon_t          mon
);
  always_ff @(posedge clk) mon <= reset ? '0 : '{flag: ^t, live: (mon.live << 1) | `N'(t[0])};
endmodule
`endif

// (-DPICK: a port of 8 bits of which lane k reads bit k % 8: a bit a lane at
// 8 lanes and at no other number, a field that is the lanes' by coincidence.
// -DSHUF: a lane whose mask bit is set takes the word of the lane an index
// of $clog2(N) bits picks, which the accumulator then sees. -DWHOLE, with
// -DSHUF: the mask bit is the picked lane's too, so that no field of the
// input is any one lane's: the port stays whole, a struct with an array of
// N words.)
module XferExe (
  input  logic  clk,
  input  logic  reset,
`ifdef PICK
  input  logic [7:0] pick,
`endif
  input  xfer_t req,
`ifdef MON
  output mon_t  mon,
`endif
  output xfer_t rsp
);
`ifdef MON
  XferMon u (.clk, .reset, .t(req.tag), .mon);
`endif
`ifdef SHUF
  // The lane an index of $clog2(N) bits picks (lane k + the tag, where that
  // is a lane): logic between the lanes that reads every lane's word.
  localparam LB = `N > 1 ? $clog2(`N) : 1;
  logic [`N-1:0][31:0] shuf;
  logic [`N-1:0] shufm;
  for (genvar k = 0; k < `N; k++) begin : g
    wire [LB-1:0] at = LB'(k) + LB'(req.tag);
    assign shuf[k] = 32'(at) <= `N - 1 && at >= LB'(k) ? req.data[at] : req.data[k];
    assign shufm[k] = 32'(at) <= `N - 1 && at >= LB'(k) ? req.mask[at] : req.mask[k];
  end
`endif
  always_ff @(posedge clk) begin
    if (reset) begin
      rsp <= '0;
    end else begin
      rsp.tag <= req.tag;
      rsp.mask <= req.mask;
      for (int k = 0; k < `N; k++)
`ifdef PICK
        rsp.data[k] <= req.mask[k] ? (req.data[k] << 1) ^ {28'b0, pick[k % 8], req.tag} : req.data[k];
`elsif WHOLE
        rsp.data[k] <= shufm[k] ? (shuf[k] << 1) ^ {29'b0, req.tag} : req.data[k];
`elsif SHUF
        rsp.data[k] <= req.mask[k] ? (shuf[k] << 1) ^ {29'b0, req.tag} : req.data[k];
`else
        rsp.data[k] <= req.mask[k] ? (req.data[k] << 1) ^ {29'b0, req.tag} : req.data[k];
`endif
    end
  end
endmodule

`ifdef WRAP
// (-DWRAP: XferExe inside a module of no lanes of its own that reads the
// whole word too -- the parity of every lane's word, into the tag -- and
// passes the rest on.)
module XferWrap (
  input  logic  clk,
  input  logic  reset,
  input  xfer_t req,
  output xfer_t rsp
);
  xfer_t r;
  logic  par;
  XferExe exe (.clk, .reset, .req, .rsp(r));
`ifdef WRAPR
  // (-DWRAPR: the parity of XferExe's lanes' results too: logic of the
  // wrapper that takes every lane's port of the instance it holds.)
  always_ff @(posedge clk) par <= reset ? 1'b0 : ^req.data ^ ^r.data;
`else
  always_ff @(posedge clk) par <= reset ? 1'b0 : ^req.data;
`endif
  assign rsp = '{tag: r.tag ^ {2'b0, par}, mask: r.mask, data: r.data};
endmodule
`endif

`ifdef SUB
// (-DSUB: a lane's accumulator, a register inside a module of no class: its
// name in the design a hierarchical one, `g_cell_k.cell/q`.)
module XferCell (
  input  logic        clk,
  input  logic        reset,
  input  logic        en,
  input  logic [31:0] d,
  output logic [31:0] q
);
  always_ff @(posedge clk)
    if (reset) q <= 0;
    else if (en) q <= q + d;
endmodule
`endif

module XferAcc (
  input  logic        clk,
  input  logic        reset,
  input  xfer_t       rsp,
  output logic [31:0] total,
`ifdef PADW
  output logic [`N+2:0] stat,
`endif
  output logic        neg
);
  logic [`N-1:0][31:0] acc;
`ifdef PADW
  // (-DPADW: a word of a bit a lane with two bits that are always zero above
  // them and one more bit above those: the bits that are constants in this
  // class lie at N and N + 1, another place at another N, and the top's own
  // logic reads the word.)
  logic [`N-1:0] sg;
  always_ff @(posedge clk)
    for (int k = 0; k < `N; k++) sg[k] <= reset ? 1'b0 : acc[k][3] ^ rsp.mask[k];
  assign stat = {sg[0], 2'b00, sg};
`endif
`ifdef PEEK
  logic neg_, peek;
  assign neg = neg_ ^ peek;
`define NEG neg_
`else
`define NEG neg
`endif
`ifdef SUB
  for (genvar k = 0; k < `N; k++) begin : g_cell
    XferCell cell_ (.clk, .reset, .en(rsp.mask[k]), .d(rsp.data[k]), .q(acc[k]));
  end
`else
  always_ff @(posedge clk)
    for (int k = 0; k < `N; k++)
      if (reset) acc[k] <= 0;
      else if (rsp.mask[k]) acc[k] <= acc[k] + rsp.data[k];
`endif
  always_comb begin
    total = 0;
    `NEG = 0;
    for (int k = 0; k < `N; k++) begin
      total = total + acc[k];
      `NEG = `NEG | acc[k][31];
    end
  end
`ifdef PEEK
  // (-DPEEK: the sign also takes bit 0 of the accumulator of the lane that
  // the low $clog2(N) bits of lane 0's word pick, where it is a lane: the
  // module's own logic reading every lane's register, each by its number,
  // beside the lanes' ports it takes.)
  localparam PB = `N > 1 ? $clog2(`N) : 1;
  always_comb begin
    peek = 0;
    for (int k = 0; k < `N; k++)
      if (32'(rsp.data[0][PB-1:0]) == k) peek = acc[k][0];
  end
`endif
endmodule

module XferRow (
  input  logic        clk,
  input  logic        reset,
  input  logic [1:0]  op,
  input  logic [2:0]  waddr,
  input  logic [15:0] wdata,
  input  logic [7:0]  x_in,
  output logic [31:0] total,
  output logic        neg
);
  xfer_t req, rsp;
  XferSrc src (.clk, .reset, .op, .waddr, .wdata, .x_in, .req);
`ifdef PICK
  XferExe exe (.clk, .reset, .pick(x_in), .req, .rsp);
`elsif WRAP
  XferWrap exe (.clk, .reset, .req, .rsp);
`elsif MON
  mon_t mon;
  logic nega;
  XferExe exe (.clk, .reset, .req, .mon, .rsp);
`elsif FLIP
  // (-DFLIP: each lane's mask bit flipped by the top's own logic on its way:
  // the top's model gives XferExe each lane's port.)
  XferExe exe (.clk, .reset, .req('{tag: req.tag, mask: req.mask ^ {`N{x_in[0]}}, data: req.data}), .rsp);
`else
  XferExe exe (.clk, .reset, .req, .rsp);
`endif
`ifdef PIPE
  // (-DPIPE: the sum passed through a pipeline whose depth follows the lane
  // count, a register a stage in a generate loop: $clog2(N) + 1 stages.)
  localparam D = (`N > 1 ? $clog2(`N) : 0) + 1;
  logic [31:0] sum;
  XferAcc acc (.clk, .reset, .rsp, .total(sum), .neg);
  logic [D:0][31:0] st;
  assign st[0] = sum;
  for (genvar s = 1; s <= D; s++) begin : g_pipe
    logic [31:0] r;
    always_ff @(posedge clk) r <= reset ? '0 : st[s-1];
    assign st[s] = r;
  end
  assign total = st[D];
`elsif MON
  XferAcc acc (.clk, .reset, .rsp, .total, .neg(nega));
  assign neg = nega ^ (^mon.live) ^ mon.live[`N-1] ^ mon.flag;
`elsif PADW
  logic [`N+2:0] stat;
  logic negp;
  XferAcc acc (.clk, .reset, .rsp, .total, .stat, .neg(negp));
  assign neg = negp ^ (^stat) ^ stat[`N-1];
`else
  XferAcc acc (.clk, .reset, .rsp, .total, .neg);
`endif
endmodule
