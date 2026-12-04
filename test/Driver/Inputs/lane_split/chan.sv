// Lanes dealt to channels whose number follows the lane count, as a
// coalescer deals a row's lanes to memory channels: N lanes kept in a wide
// word (ChanLsu), dealt to C channels of R lanes each, R = 2^(($clog2(N) + 1)
// / 2) and C = ceil(N / R) (the last channel's upper lanes zero where R does
// not divide N), each channel an element of an interface array -- a port of
// its own on each side, ports 0..C-1 -- with a valid/ready handshake and a
// buffer of its own on the sending side. The receiver (ChanMem) takes each
// channel into a stage of its own and merges the stages onto P = min(C, 2)
// outputs: output p serves the channels c with c % P == p, directly where it
// has one (C <= 2: a pass-through) and through a round-robin pointer where it
// has several (a generate flip on C). The ports of the top do not depend on
// N; ChanLsu's and ChanMem's do (their number and their widths).
`ifndef N
`define N 4
`endif

interface ChanIf #(parameter int W = 64);
  logic         valid;
  logic         ready;
  logic [W-1:0] data;
  modport src (output valid, output data, input ready);
  modport dst (input valid, input data, output ready);
endinterface

module ChanLsu #(parameter int N = `N,
                 parameter int R = 1 << (($clog2(N) + 1) / 2),
                 parameter int C = (N + R - 1) / R) (
  input  logic        clk,
  input  logic        reset,
  input  logic [1:0]  op,     // 0: idle, 1: send, 2: step, 3: clear
  input  logic [15:0] wdata,
  input  logic [7:0]  x_in,
  ChanIf.src          ch [C],
  output logic        neg
);
  // The lanes: an accumulator each, stepped by the input times its number.
  logic [N-1:0][31:0] acc;
  always_ff @(posedge clk)
    for (int k = 0; k < N; k++)
      if (reset || op == 2'd3) acc[k] <= 0;
      else if (op == 2'd2) acc[k] <= acc[k] + 32'(x_in) * 32'(k + 1) + 32'(wdata[k % 16]);

  // A channel's buffer: loaded with its lanes' words on a send where it is
  // free or drained this cycle; a send to a full channel is dropped.
  for (genvar c = 0; c < C; c++) begin : g_ch
    logic              valid_r;
    logic [R*32-1:0]   data_r;
    logic [R-1:0][31:0] words;
    for (genvar j = 0; j < R; j++) begin : g_w
      if (c * R + j < N) begin : g_in
        assign words[j] = acc[c * R + j] ^ {16'(c), wdata};
      end else begin : g_out
        assign words[j] = '0;
      end
    end
    always_ff @(posedge clk)
      if (reset) begin
        valid_r <= 0;
        data_r <= '0;
      end else if (!valid_r || ch[c].ready) begin
        valid_r <= op == 2'd1;
        if (op == 2'd1) data_r <= words;
      end
    assign ch[c].valid = valid_r;
    assign ch[c].data = data_r;
  end

  always_comb begin
    neg = 0;
    for (int k = 0; k < N; k++)
      neg = neg | acc[k][31];
  end
endmodule

module ChanMem #(parameter int N = `N,
                 parameter int R = 1 << (($clog2(N) + 1) / 2),
                 parameter int C = (N + R - 1) / R,
                 parameter int P = C < 2 ? C : 2) (
  input  logic        clk,
  input  logic        reset,
  input  logic        hold,   // the outputs stall where set
  ChanIf.dst          ch [C],
  output logic [31:0] total
);
  // A channel's stage: taken from the channel where empty or granted.
  logic [C-1:0]            s_valid, grant;
  logic [C-1:0][R*32-1:0]  s_data;
  for (genvar c = 0; c < C; c++) begin : g_stage
    logic            valid_r;
    logic [R*32-1:0] data_r;
    assign ch[c].ready = !valid_r || grant[c];
    always_ff @(posedge clk)
      if (reset) begin
        valid_r <= 0;
        data_r <= '0;
      end else if (ch[c].ready) begin
        valid_r <= ch[c].valid;
        data_r <= ch[c].data;
      end
    assign s_valid[c] = valid_r;
    assign s_data[c] = data_r;
  end

  // The merge: output p over the channels p, p + P, p + 2P, ...
  localparam int M = (C + P - 1) / P;   // channels an output serves
  logic [P-1:0][31:0] word;
  logic [P-1:0]       fire;
  for (genvar p = 0; p < P; p++) begin : g_port
    if (M == 1) begin : g_passthru
      assign grant[p] = s_valid[p] && !hold;
      assign fire[p] = grant[p];
      always_comb begin
        word[p] = 0;
        for (int j = 0; j < R; j++) word[p] = word[p] + s_data[p][j*32 +: 32];
      end
    end else begin : g_rr
      // A round-robin pointer over the output's M channels.
      logic [$clog2(M)-1:0] ptr;
      logic [$clog2(M)-1:0] pick;
      logic                 any;
      always_comb begin
        pick = ptr;
        any = 0;
        for (int i = M - 1; i >= 0; i--) begin
          automatic int m = (int'(ptr) + i) % M;
          if (p + m * P < C && s_valid[p + m * P]) begin
            pick = $clog2(M)'(m);
            any = 1;
          end
        end
      end
      for (genvar m = 0; m < M; m++) begin : g_g
        if (p + m * P < C) begin : g_c
          assign grant[p + m * P] = any && !hold && pick == $clog2(M)'(m);
        end
      end
      assign fire[p] = any && !hold;
      always_comb begin
        word[p] = 0;
        for (int j = 0; j < R; j++) word[p] = word[p] + s_data[p + int'(pick) * P][j*32 +: 32];
      end
      always_ff @(posedge clk)
        if (reset) ptr <= 0;
        else if (fire[p]) ptr <= pick == $clog2(M)'(M - 1) ? '0 : pick + 1'b1;
    end
  end

  logic [31:0] next;
  always_comb begin
    next = total;
    for (int p = 0; p < P; p++)
      if (fire[p]) next = (next << 1 | next >> 31) ^ word[p] ^ 32'(p);
  end
  always_ff @(posedge clk)
    if (reset) total <= 0;
    else total <= next;
endmodule

// (-DPACK: the channels' valids packed into a word of C bits, element c
// at bit c, which a unit of its own reads whole: a count of the busy
// channels, its low bit into `neg`.)
module ChanMon #(parameter int C = 2) (
  input  logic         clk,
  input  logic         reset,
  input  logic [C-1:0] v,
  output logic         busy
);
  logic [7:0] cnt;
  always_ff @(posedge clk)
    if (reset) cnt <= 0;
    else cnt <= cnt + 8'($countones(v)) + {7'b0, v[C-1]};
  assign busy = cnt[0] ^ cnt[3];
endmodule

`ifdef EN
module ChanBuf (input logic clk, input logic reset, input logic d, output logic q);
  logic r, s;
  always_ff @(posedge clk)
    if (reset) begin r <= 0; s <= 0; end
    else begin r <= d; s <= s ^ r; end
  assign q = r ^ s;
endmodule
`endif

module ChanTop (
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
  ChanIf #(.W(R * 32)) ch [C] ();
`ifdef PACK
  logic         lsu_neg, busy;
  logic [C-1:0] vbits;
  for (genvar c = 0; c < C; c++) begin : g_v
    assign vbits[c] = ch[c].valid;
  end
  ChanLsu lsu (.clk, .reset, .op, .wdata, .x_in, .ch, .neg(lsu_neg));
  ChanMon #(.C(C)) mon (.clk, .reset, .v(vbits), .busy);
  assign neg = lsu_neg ^ busy;
`elsif EN
  // (-DEN=0|1: a generate flip beside the count -- a buffer on `neg` or a
  // wire in its place. The top is then united over EN's values, and its
  // instances, whose channel ports follow N, carry the values they are at.)
  logic lsu_neg;
  ChanLsu lsu (.clk, .reset, .op, .wdata, .x_in, .ch, .neg(lsu_neg));
  if (`EN) begin : g_buf
    ChanBuf nbuf (.clk, .reset, .d(lsu_neg), .q(neg));
  end else begin : g_wire
    assign neg = lsu_neg;
  end
`else
  ChanLsu lsu (.clk, .reset, .op, .wdata, .x_in, .ch, .neg);
`endif
  ChanMem mem (.clk, .reset, .hold(waddr == 3'd7), .ch, .total);
endmodule
