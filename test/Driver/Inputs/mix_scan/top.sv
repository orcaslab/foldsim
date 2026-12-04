// N requesters behind a round-robin arbiter, N a parameter of the design
// (`N, 4 by default), as a design writes it: the arbiter a table per N (a
// casez over the pointer and the requests, the pointer the last grant, reset
// to N - 1), the granted requester's data selected by the grant's index, the
// grant fanned back one-hot, and an AND over all the requesters that each of
// them reads back. The target a run-time count of its chain form (top.sv) and
// of its lane-scanned form is compared with, built at N = n.
`ifndef N
`define N 4
`endif
// GW: the bits of RefTop's grant index output (2; 3 for 5 to 8 requesters,
// 4 above).
`ifndef GW
`define GW 2
`endif
// LIM (count_arbiter/ref.sv with it): the count at which a requester's
// counter starts again, a constant of every requester that follows a
// parameter of its own beside N.
`ifndef LIM
`define LIM 20
`endif
// A requester: holds valid until granted; its data and a flag follow an LFSR
// seeded by its index.
module Req(input logic clk, input logic reset, input logic [2:0] id, input logic ready,
           input logic go, output logic valid, output logic [7:0] data, output logic rdy);
  logic [15:0] lfsr;
  logic v;
  logic [7:0] cnt;
  always_ff @(posedge clk)
    if (reset) begin
      lfsr <= 16'hACE1 ^ {id, id, id, id, id, 1'b1};
      v <= 1'b0;
      cnt <= {id, 5'd0};
    end else begin
      lfsr <= {lfsr[14:0], lfsr[15] ^ lfsr[13] ^ lfsr[12] ^ lfsr[10]};
      if (!v) v <= lfsr[0] | lfsr[3];
      else if (ready) begin
        v <= lfsr[1];
        cnt <= cnt[4:0] == 5'(`LIM) ? {cnt[7:5], 5'd0} : cnt + 8'd1 + {7'b0, go};
      end
    end
  assign valid = v;
  assign data = cnt ^ lfsr[7:0];
  assign rdy = lfsr[5] | lfsr[9];
endmodule
module RrTable #(parameter int N = 4, parameter int W = (N > 1) ? $clog2(N) : 1)
               (input logic clk, input logic reset, input logic [N-1:0] requests,
                input logic grant_ready, output logic [W-1:0] grant_index,
                output logic [N-1:0] grant_onehot, output logic grant_valid);
  if (N == 1) begin : g_one
    assign grant_index = '0;
    assign grant_onehot = requests;
    assign grant_valid = requests[0];
  end else begin : g_table
    logic [W-1:0] state;
    if (N == 2) begin : g_lut2
      always_comb
        casez ({state, requests})
          3'b0_01, 3'b1_?1: begin grant_onehot = 2'b01; grant_index = W'(0); end
          3'b0_1?, 3'b1_10: begin grant_onehot = 2'b10; grant_index = W'(1); end
          default: begin grant_onehot = 2'b00; grant_index = '0; end
        endcase
    end else if (N == 3) begin : g_lut3
      always_comb
        casez ({state, requests})
          5'b00_001, 5'b01_0?1, 5'b10_??1: begin grant_onehot = 3'b001; grant_index = W'(0); end
          5'b00_?1?, 5'b01_010, 5'b10_?10: begin grant_onehot = 3'b010; grant_index = W'(1); end
          5'b00_10?, 5'b01_1??, 5'b10_100: begin grant_onehot = 3'b100; grant_index = W'(2); end
          default: begin grant_onehot = 3'b000; grant_index = '0; end
        endcase
    end else if (N == 4) begin : g_lut4
      always_comb
        casez ({state, requests})
          6'b00_0001, 6'b01_00?1, 6'b10_0??1, 6'b11_???1: begin grant_onehot = 4'b0001; grant_index = W'(0); end
          6'b00_??1?, 6'b01_0010, 6'b10_0?10, 6'b11_??10: begin grant_onehot = 4'b0010; grant_index = W'(1); end
          6'b00_?10?, 6'b01_?1??, 6'b10_0100, 6'b11_?100: begin grant_onehot = 4'b0100; grant_index = W'(2); end
`ifdef BAD
          // (Not a round-robin: one row grants a requester that did not ask.)
          6'b00_100?, 6'b01_10??, 6'b10_1???: begin grant_onehot = 4'b1000; grant_index = W'(3); end
          6'b11_1000: begin grant_onehot = 4'b0100; grant_index = W'(2); end
`else
          6'b00_100?, 6'b01_10??, 6'b10_1???, 6'b11_1000: begin grant_onehot = 4'b1000; grant_index = W'(3); end
`endif
          default: begin grant_onehot = 4'b0000; grant_index = '0; end
        endcase
    end else if (N == 5) begin : g_lut5
      always_comb
        casez ({state, requests})
          8'b000_00001, 8'b001_000?1, 8'b010_00??1, 8'b011_0???1, 8'b100_????1:
            begin grant_onehot = 5'b00001; grant_index = W'(0); end
          8'b000_???1?, 8'b001_00010, 8'b010_00?10, 8'b011_0??10, 8'b100_???10:
            begin grant_onehot = 5'b00010; grant_index = W'(1); end
          8'b000_??10?, 8'b001_??1??, 8'b010_00100, 8'b011_0?100, 8'b100_??100:
            begin grant_onehot = 5'b00100; grant_index = W'(2); end
          8'b000_?100?, 8'b001_?10??, 8'b010_?1???, 8'b011_01000, 8'b100_?1000:
            begin grant_onehot = 5'b01000; grant_index = W'(3); end
          8'b000_1000?, 8'b001_100??, 8'b010_10???, 8'b011_1????, 8'b100_10000:
            begin grant_onehot = 5'b10000; grant_index = W'(4); end
          default: begin grant_onehot = '0; grant_index = '0; end
        endcase
    end else if (N == 6) begin : g_lut6
      always_comb
        casez ({state, requests})
          9'b000_000001, 9'b001_0000?1, 9'b010_000??1, 9'b011_00???1, 9'b100_0????1, 9'b101_?????1:
            begin grant_onehot = 6'b000001; grant_index = W'(0); end
          9'b000_????1?, 9'b001_000010, 9'b010_000?10, 9'b011_00??10, 9'b100_0???10, 9'b101_????10:
            begin grant_onehot = 6'b000010; grant_index = W'(1); end
          9'b000_???10?, 9'b001_???1??, 9'b010_000100, 9'b011_00?100, 9'b100_0??100, 9'b101_???100:
            begin grant_onehot = 6'b000100; grant_index = W'(2); end
          9'b000_??100?, 9'b001_??10??, 9'b010_??1???, 9'b011_001000, 9'b100_0?1000, 9'b101_??1000:
            begin grant_onehot = 6'b001000; grant_index = W'(3); end
          9'b000_?1000?, 9'b001_?100??, 9'b010_?10???, 9'b011_?1????, 9'b100_010000, 9'b101_?10000:
            begin grant_onehot = 6'b010000; grant_index = W'(4); end
          9'b000_10000?, 9'b001_1000??, 9'b010_100???, 9'b011_10????, 9'b100_1?????, 9'b101_100000:
            begin grant_onehot = 6'b100000; grant_index = W'(5); end
          default: begin grant_onehot = '0; grant_index = '0; end
        endcase
    end else if (N == 7) begin : g_lut7
      always_comb
        casez ({state, requests})
          10'b000_0000001, 10'b001_00000?1, 10'b010_0000??1, 10'b011_000???1, 10'b100_00????1, 10'b101_0?????1, 10'b110_??????1:
            begin grant_onehot = 7'b0000001; grant_index = W'(0); end
          10'b000_?????1?, 10'b001_0000010, 10'b010_0000?10, 10'b011_000??10, 10'b100_00???10, 10'b101_0????10, 10'b110_?????10:
            begin grant_onehot = 7'b0000010; grant_index = W'(1); end
          10'b000_????10?, 10'b001_????1??, 10'b010_0000100, 10'b011_000?100, 10'b100_00??100, 10'b101_0???100, 10'b110_????100:
            begin grant_onehot = 7'b0000100; grant_index = W'(2); end
          10'b000_???100?, 10'b001_???10??, 10'b010_???1???, 10'b011_0001000, 10'b100_00?1000, 10'b101_0??1000, 10'b110_???1000:
            begin grant_onehot = 7'b0001000; grant_index = W'(3); end
          10'b000_??1000?, 10'b001_??100??, 10'b010_??10???, 10'b011_??1????, 10'b100_0010000, 10'b101_0?10000, 10'b110_??10000:
            begin grant_onehot = 7'b0010000; grant_index = W'(4); end
          10'b000_?10000?, 10'b001_?1000??, 10'b010_?100???, 10'b011_?10????, 10'b100_?1?????, 10'b101_0100000, 10'b110_?100000:
            begin grant_onehot = 7'b0100000; grant_index = W'(5); end
          10'b000_100000?, 10'b001_10000??, 10'b010_1000???, 10'b011_100????, 10'b100_10?????, 10'b101_1??????, 10'b110_1000000:
            begin grant_onehot = 7'b1000000; grant_index = W'(6); end
          default: begin grant_onehot = '0; grant_index = '0; end
        endcase
    end else if (N == 8) begin : g_lut8
      always_comb
        casez ({state, requests})
          11'b000_00000001, 11'b001_000000?1, 11'b010_00000??1, 11'b011_0000???1, 11'b100_000????1, 11'b101_00?????1, 11'b110_0??????1, 11'b111_???????1:
            begin grant_onehot = 8'b00000001; grant_index = W'(0); end
          11'b000_??????1?, 11'b001_00000010, 11'b010_00000?10, 11'b011_0000??10, 11'b100_000???10, 11'b101_00????10, 11'b110_0?????10, 11'b111_??????10:
            begin grant_onehot = 8'b00000010; grant_index = W'(1); end
          11'b000_?????10?, 11'b001_?????1??, 11'b010_00000100, 11'b011_0000?100, 11'b100_000??100, 11'b101_00???100, 11'b110_0????100, 11'b111_?????100:
            begin grant_onehot = 8'b00000100; grant_index = W'(2); end
          11'b000_????100?, 11'b001_????10??, 11'b010_????1???, 11'b011_00001000, 11'b100_000?1000, 11'b101_00??1000, 11'b110_0???1000, 11'b111_????1000:
            begin grant_onehot = 8'b00001000; grant_index = W'(3); end
          11'b000_???1000?, 11'b001_???100??, 11'b010_???10???, 11'b011_???1????, 11'b100_00010000, 11'b101_00?10000, 11'b110_0??10000, 11'b111_???10000:
            begin grant_onehot = 8'b00010000; grant_index = W'(4); end
          11'b000_??10000?, 11'b001_??1000??, 11'b010_??100???, 11'b011_??10????, 11'b100_??1?????, 11'b101_00100000, 11'b110_0?100000, 11'b111_??100000:
            begin grant_onehot = 8'b00100000; grant_index = W'(5); end
          11'b000_?100000?, 11'b001_?10000??, 11'b010_?1000???, 11'b011_?100????, 11'b100_?10?????, 11'b101_?1??????, 11'b110_01000000, 11'b111_?1000000:
            begin grant_onehot = 8'b01000000; grant_index = W'(6); end
          11'b000_1000000?, 11'b001_100000??, 11'b010_10000???, 11'b011_1000????, 11'b100_100?????, 11'b101_10??????, 11'b110_1???????, 11'b111_10000000:
            begin grant_onehot = 8'b10000000; grant_index = W'(7); end
          default: begin grant_onehot = '0; grant_index = '0; end
        endcase
    end else begin : g_mask
      // More than 8 requesters: no table, a mask of the requesters after the
      // last grant (another circuit, with a register of N bits).
      logic [N-1:0] mask;
      wire [N-1:0] hi = requests & mask;
      wire [N-1:0] pick = |hi ? hi : requests;
      always_comb begin
        grant_onehot = '0; grant_index = '0;
        for (int j = N - 1; j >= 0; j--)
          if (pick[j]) begin grant_onehot = N'(1) << j; grant_index = W'(j); end
      end
      always_ff @(posedge clk)
        if (reset) mask <= '0;
        else if (grant_valid && grant_ready) mask <= ~((grant_onehot << 1) - N'(1));
    end
    if (N <= 8) begin : g_state
      always_ff @(posedge clk)
        if (reset) state <= W'(N - 1);
        else if (grant_valid && grant_ready) state <= grant_index;
    end
    assign grant_valid = |requests;
  end
endmodule
module RefTop(input logic clk, input logic reset, input logic sink_ready,
              output logic gv, output logic [`GW-1:0] gidx, output logic [7:0] gdata, output logic go);
  localparam int N = `N;
  localparam int W = (N > 1) ? $clog2(N) : 1;
  logic [N-1:0] valid, rdy, onehot;
  logic [N-1:0][7:0] data;
  logic [W-1:0] idx;
  for (genvar i = 0; i < N; i++) begin : g
    Req req(.clk, .reset, .id(3'(i)), .ready(onehot[i] & sink_ready), .go,
            .valid(valid[i]), .data(data[i]), .rdy(rdy[i]));
  end
  RrTable #(.N(N)) arb(.clk, .reset, .requests(valid), .grant_ready(sink_ready),
                       .grant_index(idx), .grant_onehot(onehot), .grant_valid(gv));
  assign gidx = `GW'(idx);
  assign gdata = data[idx];
  assign go = &rdy;
endmodule
// RefTop with the arbiter as a rotated priority loop (the first request after
// the pointer, cyclically), the grant's index compared by each requester (its
// pointer and index of GW bits).
module LoopTop(input logic clk, input logic reset, input logic sink_ready,
               output logic gv, output logic [`GW-1:0] gidx, output logic [7:0] gdata, output logic go);
  localparam int N = `N;
  logic [N-1:0] valid, rdy;
  logic [N-1:0][7:0] data;
  logic [`GW-1:0] state, idx;
`ifdef LOCK
  // (LOCK: a grant held over the loop's choice while the granted data's low
  // bit is set -- the loop's result is the false value of the hold's mux.)
  logic lock_v;
  logic [`GW-1:0] lock_sel;
  wire [`GW-1:0] pick = lock_v ? lock_sel : idx;
  always_ff @(posedge clk)
    if (reset) begin lock_v <= 1'b0; lock_sel <= '0; end
    else if (gv && sink_ready) begin lock_v <= data[pick][0]; lock_sel <= pick; end
`else
  wire [`GW-1:0] pick = idx;
`endif
  for (genvar i = 0; i < N; i++) begin : g
    Req req(.clk, .reset, .id(3'(i)), .ready(gv & sink_ready & (pick == `GW'(i))), .go,
            .valid(valid[i]), .data(data[i]), .rdy(rdy[i]));
  end
  always_comb begin
    idx = state;
    for (int j = N - 1; j >= 0; j--)
      if (valid[(32'(state) + j + 1) % N]) idx = `GW'((32'(state) + j + 1) % N);
  end
  always_ff @(posedge clk)
    if (reset) state <= `GW'(N - 1);
    else if (gv && sink_ready) state <= pick;
  assign gv = |valid;
  assign gidx = pick;
  assign gdata = data[pick];
  assign go = &rdy;
endmodule
// Requesters dealt to two outputs by their index (requester i to output
// i mod 2), a table arbiter per output over every second requester, the last
// group padded where N is odd: the groups are other requesters at another N.
module GroupTop(input logic clk, input logic reset, input logic sink_ready,
                output logic [1:0] gv, output logic [1:0][`GW-1:0] gidx,
                output logic [1:0][7:0] gdata, output logic go);
  localparam int N = `N;
  localparam int R = (N + 1) / 2;
  localparam int W = (R > 1) ? $clog2(R) : 1;
  logic [N-1:0] valid, rdy, grant;
  logic [N-1:0][7:0] data;
  for (genvar i = 0; i < N; i++) begin : g
    Req req(.clk, .reset, .id(3'(i)), .ready(grant[i] & sink_ready), .go,
            .valid(valid[i]), .data(data[i]), .rdy(rdy[i]));
  end
  for (genvar o = 0; o < 2; o++) begin : g_out
    logic [R-1:0] reqs, onehot;
    logic [R-1:0][7:0] d;
    logic [W-1:0] idx;
    for (genvar r = 0; r < R; r++) begin : g_in
      if (r * 2 + o < N) begin : g_req
        assign reqs[r] = valid[r * 2 + o];
        assign d[r] = data[r * 2 + o];
        assign grant[r * 2 + o] = onehot[r];
      end else begin : g_pad
        assign reqs[r] = 1'b0;
        assign d[r] = '0;
      end
    end
    RrTable #(.N(R)) arb(.clk, .reset, .requests(reqs), .grant_ready(sink_ready),
                         .grant_index(idx), .grant_onehot(onehot), .grant_valid(gv[o]));
    assign gidx[o] = `GW'(idx);
    assign gdata[o] = d[idx];
  end
  assign go = &rdy;
endmodule
// RefTop with a generate that follows N: from 4 requesters on (FLIPAT), the
// grant's valid goes out through a register.
module FlipTop(input logic clk, input logic reset, input logic sink_ready,
               output logic gv, output logic [`GW-1:0] gidx, output logic [7:0] gdata, output logic go);
  localparam int N = `N;
  localparam int W = (N > 1) ? $clog2(N) : 1;
  logic [N-1:0] valid, rdy, onehot;
  logic [N-1:0][7:0] data;
  logic [W-1:0] idx;
  logic any;
  for (genvar i = 0; i < N; i++) begin : g
    Req req(.clk, .reset, .id(3'(i)), .ready(onehot[i] & sink_ready), .go,
            .valid(valid[i]), .data(data[i]), .rdy(rdy[i]));
  end
  RrTable #(.N(N)) arb(.clk, .reset, .requests(valid), .grant_ready(sink_ready),
                       .grant_index(idx), .grant_onehot(onehot), .grant_valid(any));
`ifndef FLIPAT
`define FLIPAT 4
`endif
  if (N >= `FLIPAT) begin : g_stage
    logic any_r;
    always_ff @(posedge clk) any_r <= any;
    assign gv = any_r;
  end else begin : g_direct
    assign gv = any;
  end
  assign gidx = `GW'(idx);
  assign gdata = data[idx];
  assign go = &rdy;
endmodule
// Per-output buffers in the parent (a fan-out: the parent gives every output
// a value, each output keeps its own copy): N requesters, and for each, in
// the parent, a buffer loaded when the parent's index is the requester's
// (`dest == i`), and a one-row buffer loaded from the parent's value alone,
// which only that requester reads. The parent's `last` tests the same index
// against 3: at 4 requesters the last one's decode is that very compare.
// (RefTop's ports: gidx the index, gdata an XOR over the requesters.)
// (CNT4: the count of up to 4 bits as Vortex's VX_popcount writes that of up to 9:
// a table of each group of bits, the last group padded with zeros, and a table
// of their sum; at 3 requesters the last group holds one requester's bit.)
module CntTab2(input logic [1:0] d, output logic [1:0] s);
  always_comb
    case (d)
      2'd0: s = 2'd0;
      2'd1: s = 2'd1;
      2'd2: s = 2'd1;
      2'd3: s = 2'd2;
      default: s = '0;
    endcase
endmodule
module CntSum22(input logic [3:0] d, output logic [2:0] s);
  always_comb
    case (d)
      4'd0: s = 3'd0;
      4'd1: s = 3'd1;
      4'd2: s = 3'd2;
      4'd3: s = 3'd3;
      4'd4: s = 3'd1;
      4'd5: s = 3'd2;
      4'd6: s = 3'd3;
      4'd7: s = 3'd4;
      4'd8: s = 3'd2;
      4'd9: s = 3'd3;
      4'd10: s = 3'd4;
      4'd11: s = 3'd5;
      4'd12: s = 3'd3;
      4'd13: s = 3'd4;
      4'd14: s = 3'd5;
      4'd15: s = 3'd6;
      default: s = '0;
    endcase
endmodule
module BufTop(input logic clk, input logic reset, input logic sink_ready,
              output logic gv, output logic [`GW-1:0] gidx, output logic [7:0] gdata, output logic go);
  localparam int N = `N;
  logic [N-1:0] valid, rdy;
  logic [N-1:0][7:0] data;
  logic [15:0] q;
  wire [1:0] dest = q[1:0];
  wire [7:0] din = q[9:2];
  wire [N-1:0] busy;
  wire last = dest == 2'd3;
  always_ff @(posedge clk)
    if (reset) q <= 16'h1D2B;
    else q <= {q[14:0], q[15] ^ q[13] ^ q[12] ^ q[10]} ^ {15'b0, last & sink_ready};
  for (genvar i = 0; i < N; i++) begin : g
    logic [7:0] b;
    logic v;
    logic [0:0][7:0] row;
    always_ff @(posedge clk)
      if (reset) v <= 1'b0;
      else if (sink_ready && dest == 2'(i)) begin b <= din; v <= ~v; end
    always_ff @(posedge clk)
      if (sink_ready) row[0] <= din;
`ifdef BUSY
    // (BUSY: and a one-row register of the parent's value that the
    // requester reads and an OR over every requester's reads too.)
    logic [0:0] pend;
    always_ff @(posedge clk)
      if (reset) pend[0] <= 1'b0;
      else pend[0] <= sink_ready ^ q[3];
    assign busy[i] = pend[0];
    Req req(.clk, .reset, .id(3'(i)), .ready(v & (b[0] ^ row[0][1]) & ~pend[0]), .go,
            .valid(valid[i]), .data(data[i]), .rdy(rdy[i]));
`else
    Req req(.clk, .reset, .id(3'(i)), .ready(v & (b[0] ^ row[0][1])), .go,
            .valid(valid[i]), .data(data[i]), .rdy(rdy[i]));
`endif
  end
  assign gv = |valid;
  assign gidx = `GW'(dest);
  always_comb begin
    gdata = '0;
    for (int j = 0; j < N; j++) gdata ^= data[j];
  end
`ifdef BUSY
  // (And the number of requesters that are valid, a table at 3 requesters
  // and adders at any other number, on the low bits of gdata's XOR.)
  logic [2:0] cnt;
`ifdef CNT4
  logic [3:0] t_in;
  logic [1:0] ca, cb;
  always_comb begin
    t_in = '0;
    t_in[N-1:0] = valid;
  end
  CntTab2 ta(.d(t_in[1:0]), .s(ca));
  CntTab2 tb(.d(t_in[3:2]), .s(cb));
  CntSum22 ts(.d({ca, cb}), .s(cnt));
`else
  if (N == 3) begin : g_cnt3
    always_comb
      case (valid)
        3'b000: cnt = 3'd0;
        3'b001, 3'b010, 3'b100: cnt = 3'd1;
        3'b111: cnt = 3'd3;
        default: cnt = 3'd2;
      endcase
  end else begin : g_cnt
    always_comb begin
      cnt = '0;
      for (int j = 0; j < N; j++) cnt += 3'(valid[j]);
    end
  end
`endif
  assign go = &rdy & ~(|busy) & (cnt != 3'd1);
`else
  assign go = &rdy;
`endif
endmodule
// BufTop one level down (its requesters' instances named through the
// hierarchy, `inner/g_<i>.req`, as Vortex's sockets are in its cluster).
module WrapTop(input logic clk, input logic reset, input logic sink_ready,
               output logic gv, output logic [`GW-1:0] gidx, output logic [7:0] gdata, output logic go);
  BufTop inner(.clk, .reset, .sink_ready, .gv, .gidx, .gdata, .go);
endmodule
// Per-output buffers in groups (GrpTop): K outputs a requester (requester i
// owns outputs i*K .. i*K + K - 1, as a core owns its request ports of a
// shared switch), each output's buffer in the parent loaded when the
// parent's index is the output's; requester i reads its K buffers, the
// parent an XOR over every requester's data.
`ifndef K
`define K 2
`endif
module OBuf(input logic clk, input logic reset, input logic load, input logic [7:0] din,
            output logic v, output logic [7:0] b);
  always_ff @(posedge clk)
    if (reset) v <= 1'b0;
    else if (load) begin b <= din; v <= ~v; end
endmodule
module GrpTop(input logic clk, input logic reset, input logic sink_ready,
              output logic gv, output logic [`GW-1:0] gidx, output logic [7:0] gdata, output logic go);
  localparam int N = `N;
  localparam int K = `K;
  logic [N-1:0] valid, rdy;
  logic [N-1:0][7:0] data;
  logic [N*K-1:0] ov;
  logic [N*K-1:0][7:0] ob;
  logic [15:0] q;
  wire [5:0] dest = q[5:0];
  wire [7:0] din = q[13:6];
  always_ff @(posedge clk)
    if (reset) q <= 16'h1D2B;
    else q <= {q[14:0], q[15] ^ q[13] ^ q[12] ^ q[10]};
  for (genvar o = 0; o < N * K; o++) begin : g_out
    OBuf buf_(.clk, .reset, .load(sink_ready && dest == 6'(o)), .din, .v(ov[o]), .b(ob[o]));
  end
  for (genvar i = 0; i < N; i++) begin : g
    logic t;
    always_comb begin
      t = 1'b0;
      for (int r = 0; r < K; r++) t ^= ov[i * K + r] & ob[i * K + r][r % 8];
    end
    Req req(.clk, .reset, .id(3'(i)), .ready(t), .go,
            .valid(valid[i]), .data(data[i]), .rdy(rdy[i]));
  end
  assign gv = |valid;
  assign gidx = `GW'(dest);
  always_comb begin
    gdata = '0;
    for (int j = 0; j < N; j++) gdata ^= data[j];
  end
`ifdef FIRE
  // (FIRE: a register of the requesters' valid bits, as a pending counter
  // keeps its inputs' fires, and their number counted from it.)
  logic [N-1:0] fire_r;
  logic [3:0] cnt;
  always_ff @(posedge clk)
    if (reset) fire_r <= '0;
    else fire_r <= valid & {N{sink_ready}};
  always_comb begin
    cnt = '0;
    for (int j = 0; j < N; j++) cnt += 4'(fire_r[j]);
  end
  assign go = &rdy & (cnt != 4'd1);
`else
  assign go = &rdy;
`endif
endmodule
// A pending counter written two ways by a generate on N (PendTop): up to
// SELAT - 1 requesters every next size is computed from the size alone and
// the (incr, decr) pair selects one, from SELAT on it is an adder -- the same
// next-state function (a size of 6 bits, its zero flag) either way.
`ifndef SELAT
`define SELAT 4
`endif
module PendCnt #(parameter int N = 4) (input logic clk, input logic reset, input logic [3:0] incr,
                                       input logic decr, output logic [5:0] size, output logic empty);
  if (N < `SELAT) begin : g_select_step
    logic [5:0] size_r;
    logic empty_r;
    logic [5:0] step [0:9];
    for (genvar s = 0; s < 10; s++) begin : g_steps
      assign step[s] = size_r + 6'(s) - 6'd1;
    end
    wire [3:0] sel = incr + {3'b0, ~decr};
    always_ff @(posedge clk)
      if (reset) begin size_r <= '0; empty_r <= 1'b1; end
      else begin size_r <= step[sel]; empty_r <= step[sel] == 6'd0; end
    assign size = size_r;
    assign empty = empty_r;
  end else begin : g_wide_step
    logic [5:0] size_r;
    logic empty_r;
    wire [5:0] size_n = size_r + {2'b0, incr} - {5'b0, decr};
    always_ff @(posedge clk)
      if (reset) begin size_r <= '0; empty_r <= 1'b1; end
      else begin size_r <= size_n; empty_r <= size_n == 6'd0; end
    assign size = size_r;
    assign empty = empty_r;
  end
endmodule
module PendTop(input logic clk, input logic reset, input logic sink_ready,
               output logic gv, output logic [`GW-1:0] gidx, output logic [7:0] gdata, output logic go);
  localparam int N = `N;
  logic [N-1:0] valid, rdy;
  logic [N-1:0][7:0] data;
  logic [15:0] q;
  logic [3:0] incr;
  logic [5:0] size;
  logic empty;
  always_ff @(posedge clk)
    if (reset) q <= 16'h1D2B;
    else q <= {q[14:0], q[15] ^ q[13] ^ q[12] ^ q[10]};
  always_comb begin
    incr = '0;
    for (int j = 0; j < N; j++) incr += 4'(valid[j] & sink_ready);
  end
  PendCnt #(.N(N)) pend(.clk, .reset, .incr, .decr(q[0] & ~empty), .size, .empty);
  for (genvar i = 0; i < N; i++) begin : g
    Req req(.clk, .reset, .id(3'(i)), .ready(sink_ready & ~size[i % 6]), .go,
            .valid(valid[i]), .data(data[i]), .rdy(rdy[i]));
  end
  assign gv = |valid;
  assign gidx = `GW'(size);
  always_comb begin
    gdata = '0;
    for (int j = 0; j < N; j++) gdata ^= data[j];
  end
  assign go = &rdy & ~empty;
endmodule
