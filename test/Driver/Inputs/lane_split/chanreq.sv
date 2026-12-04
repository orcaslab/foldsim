// A channel's request fields packed into one word by wiring, as a wrapper
// with plain ports packs an interface array's struct fields: N lanes kept in
// a wide word (ReqLsu), dealt to C channels of R lanes each, R = 2^(($clog2(N)
// + 1) / 2) and C = ceil(N / R), each channel an interface with the fields
// rw (1 bit), data (R x 32), byteen (R x 4) and tag ($clog2(N) + 2 bits):
// fields whose widths follow N at different rates. ReqSide holds ReqLsu and
// passes the channels on as plain ports, the requests a packed array of C
// words {rw, data, byteen, tag} -- the fields' offsets in the word move
// between values of N. The top's own logic takes each channel into a stage
// and drains the lowest full one into a running total.
// -DADDR: a field more, the channel's address of AW = 16 - $clog2(R) bits (a
// word address: fewer bits where a channel holds more lanes), between rw and
// data -- a port that has MORE bits at smaller values of N than at the largest.
// -DRSP (with -DADDR): a response word a channel back from the top, {addr,
// ~addr, tag} of the stage, RW = 2 AW + TW bits (neither rising nor falling
// with N: the largest value's is not the widest), on a packed array port of
// ReqSide: C words whose width follows N.
`ifndef N
`define N 4
`endif
`ifdef ADDR
`define AWOF(R) (16 - $clog2(R))
`else
`define AWOF(R) 0
`endif
`define RWOF(R, N) (2 * `AWOF(R) + $clog2(N) + 2)

interface ReqIf #(parameter int R = 2, parameter int TW = 4);
  logic              valid;
  logic              ready;
  logic              rw;
`ifdef ADDR
  logic [`AWOF(R)-1:0] addr;
`endif
`ifdef RSP
  logic [2*`AWOF(R)+TW-1:0] rsp;
`endif
  logic [R*32-1:0]   data;
  logic [R*4-1:0]    byteen;
  logic [TW-1:0]     tag;
`ifdef RSP
  modport src (output valid, output rw, output addr, output data, output byteen, output tag, input ready,
               input rsp);
`elsif ADDR
  modport src (output valid, output rw, output addr, output data, output byteen, output tag, input ready);
`else
  modport src (output valid, output rw, output data, output byteen, output tag, input ready);
`endif
endinterface

module ReqLsu #(parameter int N = `N,
                parameter int R = 1 << (($clog2(N) + 1) / 2),
                parameter int C = (N + R - 1) / R,
                parameter int TW = $clog2(N) + 2) (
  input  logic        clk,
  input  logic        reset,
  input  logic [1:0]  op,     // 0: idle, 1: send, 2: step, 3: clear
  input  logic [15:0] wdata,
  input  logic [7:0]  x_in,
  ReqIf.src           ch [C],
  output logic        neg
);
  // The lanes: an accumulator each, stepped by the input times its number.
  logic [N-1:0][31:0] acc;
  always_ff @(posedge clk)
    for (int k = 0; k < N; k++)
      if (reset || op == 2'd3) acc[k] <= 0;
      else if (op == 2'd2) acc[k] <= acc[k] + 32'(x_in) * 32'(k + 1) + 32'(wdata[k % 16]);

  // A channel's request: loaded with its lanes' words, a byte-enable nibble
  // a lane (the low bits of the word), a write flag and a tag that counts
  // the channel's requests (wrapping at TW bits), on a send where it is
  // free or drained.
  for (genvar c = 0; c < C; c++) begin : g_ch
    logic              valid_r, rw_r;
    logic [R*32-1:0]   data_r;
    logic [R*4-1:0]    be_r;
    logic [TW-1:0]     tag_r;
`ifdef ADDR
    // (The address: the channel's first lane's word without the bits that
    // tell a channel's lanes apart, plus the channel's number.)
    logic [`AWOF(R)-1:0] addr_r;
    always_ff @(posedge clk)
      if (reset) addr_r <= '0;
      else if ((!valid_r || ch[c].ready) && op == 2'd1)
        addr_r <= `AWOF(R)'(acc[c * R] >> $clog2(R)) + `AWOF(R)'(c);
    assign ch[c].addr = addr_r;
`endif
    logic [R-1:0][31:0] words;
    logic [R-1:0][3:0]  bes;
    for (genvar j = 0; j < R; j++) begin : g_w
      if (c * R + j < N) begin : g_in
        assign words[j] = acc[c * R + j] ^ {16'(c), wdata};
        assign bes[j] = acc[c * R + j][3:0] | 4'(j);
      end else begin : g_out
        assign words[j] = '0;
        assign bes[j] = '0;
      end
    end
    always_ff @(posedge clk)
      if (reset) begin
        valid_r <= 0;
        rw_r <= 0;
        data_r <= '0;
        be_r <= '0;
        tag_r <= '0;
      end else if (!valid_r || ch[c].ready) begin
        valid_r <= op == 2'd1;
        if (op == 2'd1) begin
`ifdef RSP
          rw_r <= wdata[15] ^ (^ch[c].rsp);
`else
          rw_r <= wdata[15];
`endif
          data_r <= words;
          be_r <= bes;
          tag_r <= tag_r + TW'(1);
        end
      end
    assign ch[c].valid = valid_r;
    assign ch[c].rw = rw_r;
    assign ch[c].data = data_r;
    assign ch[c].byteen = be_r;
    assign ch[c].tag = tag_r;
  end

  always_comb begin
    neg = 0;
    for (int k = 0; k < N; k++)
      neg = neg | acc[k][31];
  end
endmodule

`ifdef WRAP
// (-DWRAP: ReqLsu inside a module of no class: its instance in ReqSide is
// `lsu/lsu`, and the ports ReqSide's model gives it are named for that.)
module ReqLsuWrap #(parameter int N = `N,
                    parameter int R = 1 << (($clog2(N) + 1) / 2),
                    parameter int C = (N + R - 1) / R) (
  input  logic        clk,
  input  logic        reset,
  input  logic [1:0]  op,
  input  logic [15:0] wdata,
  input  logic [7:0]  x_in,
  ReqIf.src           ch [C],
  output logic        neg
);
  ReqLsu lsu (.clk, .reset, .op, .wdata, .x_in, .ch, .neg);
endmodule
`endif

`ifdef CTL
// (-DCTL: a unit of no lanes whose output is a packed struct with fields of
// N bits -- a flag, two masks and a counter -- which ReqSide takes apart by
// wiring into ports of their own: the fields' offsets in the struct's bits
// move between values.)
typedef struct packed {
  logic          dvg;
  logic [`N-1:0] then_m;
  logic [`N-1:0] else_m;
  logic [7:0]    pc;
} ReqCtlT;

module ReqCtl (
  input  logic        clk,
  input  logic        reset,
  input  logic [1:0]  op,
  input  logic [15:0] wdata,
  input  logic [7:0]  x_in,
  output ReqCtlT      ctl
);
  always_ff @(posedge clk)
    if (reset) ctl <= '0;
    else if (op == 2'd2) begin
      ctl.dvg <= ^wdata;
      ctl.then_m <= `N'({wdata, wdata ^ 16'(x_in)});
      ctl.else_m <= ~`N'({x_in, wdata});
      ctl.pc <= ctl.pc + x_in;
    end
endmodule
`endif

// The channels on plain ports: the requests one packed array of C words.
module ReqSide #(parameter int N = `N,
                 parameter int R = 1 << (($clog2(N) + 1) / 2),
                 parameter int C = (N + R - 1) / R,
                 parameter int TW = $clog2(N) + 2,
                 parameter int W = 1 + `AWOF(R) + R * 32 + R * 4 + TW) (
  input  logic                clk,
  input  logic                reset,
  input  logic [1:0]          op,
  input  logic [15:0]         wdata,
  input  logic [7:0]          x_in,
  output logic [C-1:0]        req_valid,
  output logic [C-1:0][W-1:0] req_data,
  input  logic [C-1:0]        req_ready,
`ifdef RSP
  input  logic [C-1:0][`RWOF(R, N)-1:0] rsp_data,
`endif
`ifdef CTL
  output logic                ctl_dvg,
  output logic [N-1:0]        ctl_then,
  output logic [N-1:0]        ctl_else,
  output logic [7:0]          ctl_pc,
`endif
  output logic                neg
);
  ReqIf #(.R(R), .TW(TW)) ch [C] ();
`ifdef WRAP
  ReqLsuWrap lsu (.clk, .reset, .op, .wdata, .x_in, .ch, .neg);
`else
  ReqLsu lsu (.clk, .reset, .op, .wdata, .x_in, .ch, .neg);
`endif
`ifdef CTL
  ReqCtlT ctl;
  ReqCtl cu (.clk, .reset, .op, .wdata, .x_in, .ctl);
  assign ctl_dvg = ctl.dvg;
  assign ctl_then = ctl.then_m;
  assign ctl_else = ctl.else_m;
  assign ctl_pc = ctl.pc;
`endif
  for (genvar c = 0; c < C; c++) begin : g_c
    assign req_valid[c] = ch[c].valid;
`ifdef ADDR
    assign req_data[c] = {ch[c].rw, ch[c].addr, ch[c].data, ch[c].byteen, ch[c].tag};
`else
    assign req_data[c] = {ch[c].rw, ch[c].data, ch[c].byteen, ch[c].tag};
`endif
    assign ch[c].ready = req_ready[c];
`ifdef RSP
    assign ch[c].rsp = rsp_data[c];
`endif
  end
endmodule

module ReqTop (
  input  logic        clk,
  input  logic        reset,
  input  logic [1:0]  op,
  input  logic [2:0]  waddr,
  input  logic [15:0] wdata,
  input  logic [7:0]  x_in,
  output logic [31:0] total,
  output logic        neg
);
  localparam int N = `N;
  localparam int R = 1 << (($clog2(N) + 1) / 2);
  localparam int C = (N + R - 1) / R;
  localparam int TW = $clog2(N) + 2;
  localparam int W = 1 + `AWOF(R) + R * 32 + R * 4 + TW;
  logic [C-1:0]        req_valid, req_ready;
  logic [C-1:0][W-1:0] req_data;
`ifdef CTL
  logic         ctl_dvg;
  logic [N-1:0] ctl_then, ctl_else;
  logic [7:0]   ctl_pc;
  ReqSide side (.clk, .reset, .op, .wdata, .x_in, .req_valid, .req_data, .req_ready, .ctl_dvg, .ctl_then,
                .ctl_else, .ctl_pc, .neg);
`elsif RSP
  logic [C-1:0][`RWOF(R, N)-1:0] rsp_data;
  ReqSide side (.clk, .reset, .op, .wdata, .x_in, .req_valid, .req_data, .req_ready, .rsp_data, .neg);
`else
  ReqSide side (.clk, .reset, .op, .wdata, .x_in, .req_valid, .req_data, .req_ready, .neg);
`endif

  // A stage a channel; the lowest full stage drained where not held.
  logic [C-1:0]        s_valid, take;
  logic [C-1:0][W-1:0] s_data;
  logic                hold;
  assign hold = waddr == 3'd7;
  always_comb begin
    take = '0;
    for (int c = C - 1; c >= 0; c--)
      if (s_valid[c] && !hold) take = C'(1) << c;
  end
  for (genvar c = 0; c < C; c++) begin : g_s
    logic         valid_r;
    logic [W-1:0] data_r;
    assign req_ready[c] = !valid_r || take[c];
    always_ff @(posedge clk)
      if (reset) begin
        valid_r <= 0;
        data_r <= '0;
      end else if (req_ready[c]) begin
        valid_r <= req_valid[c];
        data_r <= req_data[c];
      end
    assign s_valid[c] = valid_r;
    assign s_data[c] = data_r;
`ifdef RSP
    assign rsp_data[c] = valid_r ? {data_r[R*36+TW +: `AWOF(R)], ~data_r[R*36+TW +: `AWOF(R)], data_r[TW-1:0]}
                                 : '0;
`endif
  end

`ifdef FLIP
  // (-DFLIP: a count of the drained requests, of another body where C is
  // above 2 -- a generate flip whose two sides have state of their own,
  // the smaller values' state none of the largest's.)
  logic [7:0] seen;
  if (C <= 2) begin : g_few
    logic [2:0] cnt_r;
    always_ff @(posedge clk)
      if (reset) cnt_r <= 0;
      else if (|take) cnt_r <= cnt_r + 3'd1;
    assign seen = {5'b0, cnt_r};
  end else begin : g_many
    logic [5:0] cnt_r;
    always_ff @(posedge clk)
      if (reset) cnt_r <= 0;
      else if (|take) cnt_r <= cnt_r + 6'(C);
    assign seen = {2'b0, cnt_r};
  end
`endif

  // The drained request's fields folded into the total.
  logic [31:0] next;
  always_comb begin
    next = total;
`ifdef CTL
    next = next ^ 32'(ctl_then) ^ (32'(ctl_else) << 1) ^ {ctl_dvg, 23'b0, ctl_pc};
`endif
`ifdef FLIP
    next = next ^ {seen, 24'b0};
`endif
    for (int c = 0; c < C; c++)
      if (take[c]) begin
        next = (next << 1 | next >> 31) ^ 32'(s_data[c][TW-1:0]) ^ (32'(s_data[c][R*4+TW-1:TW]) << 8)
               ^ (32'(s_data[c][W-1]) << 31) ^ 32'(c);
        for (int j = 0; j < R; j++) next = next + s_data[c][R*4+TW+j*32 +: 32];
`ifdef ADDR
        next = next ^ (32'(s_data[c][R*36+TW +: `AWOF(R)]) << 12);
`endif
      end
  end
  always_ff @(posedge clk)
    if (reset) total <= 0;
    else total <= next;
endmodule
