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
// A requester: holds valid until granted; its data and a flag follow an LFSR
// seeded by its index.
// (FTAG: a port whose width follows N but holds at one bit below two, as an
// index's width does: the requester's port types are the same at 1 and 2
// and others at 4.)
`ifdef FTAG
`define REQ_TW ((`N > 1) ? $clog2(`N) : 1)
`endif
// (UKIND: a unit of the requester that a parameter of its own swaps beside
// N -- at UKIND=1 an index held in a register by a module there alone
// (UHold), at 0 one made from the index by another (UPass) -- and a table
// of the requester (a LUT RAM, with a flag for each word written) read at
// the unit's index: in the requester united over UKIND's values the one
// table is read once in each value's body.)
`ifdef UKIND
module UHold(input logic clk, input logic reset, input logic [2:0] idx, input logic step,
             output logic [2:0] at, output logic hit);
  logic [2:0] r;
  logic h;
  always_ff @(posedge clk)
    if (reset) begin r <= '0; h <= 1'b0; end
    else if (step) begin r <= idx; h <= ~h; end
  assign at = r;
  assign hit = h;
endmodule
module UPass(input logic clk, input logic reset, input logic [2:0] idx, input logic step,
             output logic [2:0] at, output logic hit);
  logic [1:0] n;
  always_ff @(posedge clk)
    if (reset) n <= '0;
    else if (step) n <= n + 2'd1;
  assign at = idx ^ {1'b0, n};
  assign hit = n[1] | n[0];
endmodule
`endif
module Req(input logic clk, input logic reset, input logic [2:0] id, input logic ready,
`ifdef FTAG
           input logic [`REQ_TW-1:0] tag,
`endif
           input logic go, output logic valid, output logic [7:0] data, output logic rdy);
  logic [15:0] lfsr;
  logic v;
  logic [7:0] cnt;
  always_ff @(posedge clk)
    if (reset) begin
`ifdef FTAG
      lfsr <= 16'hACE1 ^ {id, id, id, id, id, 1'b1} ^ 16'(tag);
`else
      lfsr <= 16'hACE1 ^ {id, id, id, id, id, 1'b1};
`endif
      v <= 1'b0;
      cnt <= {id, 5'd0};
    end else begin
      lfsr <= {lfsr[14:0], lfsr[15] ^ lfsr[13] ^ lfsr[12] ^ lfsr[10]};
      if (!v) v <= lfsr[0] | lfsr[3];
      else if (ready) begin
        v <= lfsr[1];
        cnt <= cnt + 8'd1 + {7'b0, go};
      end
    end
  assign valid = v;
`ifdef UKIND
  logic [7:0] tab [8];
  logic [7:0] written;
  logic [2:0] wp;
  wire [2:0] at;
  wire hit;
  always_ff @(posedge clk) begin
    if (reset) begin
      wp <= id;
      written <= '0;
    end else if (v & ready) begin
      wp <= wp + 3'd1;
      written[wp] <= 1'b1;
    end
    if (v & ready) tab[wp] <= cnt ^ lfsr[15:8];
  end
  if (`UKIND) begin : g_hold
    UHold unit(.clk, .reset, .idx(lfsr[4:2]), .step(ready), .at, .hit);
  end else begin : g_pass
    UPass unit(.clk, .reset, .idx(lfsr[4:2]), .step(ready), .at, .hit);
  end
`ifdef UARR
  // (UARR: a packed array of registers written element by element in a case,
  // which the frontend splits in its elements -- several registers of one
  // name, each an element -- in the requester, so in both of UKIND's bodies;
  // all three read, and one at the unit's index.)
  logic [2:0][7:0] hist;
  always_ff @(posedge clk)
    if (reset) begin
      hist[0] <= {id, 5'd1}; hist[1] <= {id, 5'd2}; hist[2] <= {id, 5'd3};
    end else if (v & ready)
      case (wp)
        3'd0: hist[0] <= cnt ^ lfsr[15:8];
        3'd1: hist[1] <= cnt ^ lfsr[15:8];
        3'd2: hist[2] <= cnt ^ lfsr[15:8];
        default: ;
      endcase
  wire hnz = (hist[0] != 8'h00) && (hist[1] != 8'h00) && (hist[2] != 8'h00);
  wire [7:0] hsel = (at[1:0] == 2'd3) ? {7'd0, hnz} : hist[at[1:0]];
  assign data = cnt ^ lfsr[7:0] ^ ((hit & written[at]) ? tab[at] : 8'h00) ^ hsel;
`else
  assign data = cnt ^ lfsr[7:0] ^ ((hit & written[at]) ? tab[at] : 8'h00);
`endif
`else
  assign data = cnt ^ lfsr[7:0];
`endif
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
`ifdef LUTSTATE
    // (LUTSTATE: the pointer a register of the table's own block, a block
    // named for N -- as where each table of an arbiter declares its own
    // pointer: at another N a register of another name and other bits,
    // which no register of the largest design is.)
    if (N <= 8) begin : g_state
      for (genvar k = N; k <= N; k++) begin : g_lut
        logic [W-1:0] state_r;
        always_ff @(posedge clk)
          if (reset) state_r <= W'(N - 1);
          else if (grant_valid && grant_ready) state_r <= grant_index;
        assign state = state_r;
      end
    end
`else
    if (N <= 8) begin : g_state
      always_ff @(posedge clk)
        if (reset) state <= W'(N - 1);
        else if (grant_valid && grant_ready) state <= grant_index;
    end
`endif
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
`ifdef MODBC
  // (MODBC: the lane after the pointer, modulo N, given to every requester,
  // which compares it with its index: `state + 1` in the pointer's bits is
  // written with a modulus at one N and without at another.)
  wire [`GW-1:0] after = `GW'((32'(state) + 1) % N);
`endif
  for (genvar i = 0; i < N; i++) begin : g
`ifdef MODBC
    Req req(.clk, .reset, .id(3'(i)), .ready(gv & sink_ready & (pick == `GW'(i))),
            .go(go ^ (after == `GW'(i))), .valid(valid[i]), .data(data[i]), .rdy(rdy[i]));
`else
    Req req(.clk, .reset, .id(3'(i)), .ready(gv & sink_ready & (pick == `GW'(i))), .go,
            .valid(valid[i]), .data(data[i]), .rdy(rdy[i]));
`endif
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
`ifdef FLIPRST
    // (FLIPRST: the register reset, so that its first value is the design's.)
    always_ff @(posedge clk) any_r <= reset ? 1'b0 : any;
`else
    always_ff @(posedge clk) any_r <= any;
`endif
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
`ifdef IDXN
  // (IDXN: the index of $clog2(N) bits, as a design sizes it -- one bit at
  // two requesters, whose decode is the bit and its inverse, no compare:
  // lane-scan writes it as the compare every other number of requesters
  // has -- and the indexed requester's `v` read back by the parent.)
  // (One requester: no index, as a design has none of zero bits.)
  localparam int DW = (N > 1) ? $clog2(N) : 1;
  wire [DW-1:0] dest = (N > 1) ? q[DW-1:0] : '0;
  wire last = dest == DW'(N - 1);
  wire [N-1:0] vs;
  wire vsel = (32'(dest) < N) & vs[dest];
`else
  localparam int DW = 2;
  wire [1:0] dest = q[1:0];
  wire last = dest == 2'd3;
  wire vsel = 1'b0;
`endif
  wire [7:0] din = q[9:2];
  wire [N-1:0] busy;
  always_ff @(posedge clk)
    if (reset) q <= 16'h1D2B;
    else q <= {q[14:0], q[15] ^ q[13] ^ q[12] ^ q[10]} ^ {15'b0, last & sink_ready};
  for (genvar i = 0; i < N; i++) begin : g
    logic [7:0] b;
    logic v;
    logic [0:0][7:0] row;
    always_ff @(posedge clk)
      if (reset) v <= 1'b0;
      else if (sink_ready && dest == DW'(i)) begin b <= din; v <= ~v; end
    always_ff @(posedge clk)
      if (sink_ready) row[0] <= din;
`ifdef IDXN
    assign vs[i] = v;
`endif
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
    gdata = {7'b0, vsel};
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
`ifdef CNT2B
  // (CNT2B: and the number of set bits among every requester's two, valid
  // and rdy, counted in groups of three bits that do not follow the
  // requesters -- a table a group, the groups' counts added.)
  wire [2*N-1:0] two;
  for (genvar i = 0; i < N; i++) begin : g_two
    assign two[2*i] = valid[i];
    assign two[2*i+1] = rdy[i];
  end
  function automatic [1:0] cnt3(input logic [2:0] d);
    case (d)
      3'd0: cnt3 = 2'd0;
      3'd1, 3'd2, 3'd4: cnt3 = 2'd1;
      3'd7: cnt3 = 2'd3;
      default: cnt3 = 2'd2;
    endcase
  endfunction
  logic [4:0] cnt2;
  always_comb begin
    cnt2 = '0;
    for (int c = 0; c < (2 * N + 2) / 3; c++) cnt2 += 5'(cnt3(3'(two >> (3 * c))));
  end
  assign go = &rdy & ~(|busy) & (cnt != 3'd1) & (cnt2 != 5'd3);
`else
  assign go = &rdy & ~(|busy) & (cnt != 3'd1);
`endif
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
`elsif FIRE2
  // (FIRE2: the register two bits a requester -- its valid and its rdy, as
  // a pending counter keeps the fires of a unit with two ports -- and the
  // number of them set counted from it.)
  logic [2*N-1:0] fire_r, fire_n;
  logic [3:0] cnt;
  for (genvar i = 0; i < N; i++) begin : g_fire
    assign fire_n[2*i] = valid[i] & sink_ready;
    assign fire_n[2*i+1] = rdy[i] & sink_ready;
  end
  always_ff @(posedge clk)
    if (reset) fire_r <= '0;
    else fire_r <= fire_n;
  always_comb begin
    cnt = '0;
    for (int j = 0; j < 2 * N; j++) cnt += 4'(fire_r[j]);
  end
  assign go = &rdy & (cnt != 4'd3);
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
`ifdef ADDSTEP
    // (The step as one sum that reads the register and the requesters
    // together: the register enters the count's chain at every N.)
    wire [5:0] size_n = size_r + {2'b0, incr} + {5'b0, ~decr} - 6'd1;
`else
    wire [5:0] size_n = step[sel];
`endif
    always_ff @(posedge clk)
      if (reset) begin size_r <= '0; empty_r <= 1'b1; end
      else begin size_r <= size_n; empty_r <= size_n == 6'd0; end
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
// RefTop with state of the parent's own, as a design keeps its configuration
// (RegTop): an array of registers without a reset written one element at a
// decoded address (elaborated as its elements, each of the array's name), a
// struct-typed
// register, and a buffer of one word that holds the grant's index beside the
// struct (its width follows N). The one-lane point and the points whose
// wiring is not the largest's are checked by what they compute
// (foldsim-equiv): each element a state of its own, the struct its bits.
module RegTop(input logic clk, input logic reset, input logic sink_ready,
              output logic gv, output logic [`GW-1:0] gidx, output logic [7:0] gdata, output logic go);
  localparam int N = `N;
  localparam int W = (N > 1) ? $clog2(N) : 1;
  typedef struct packed { logic [2:0] tag; logic flag; } info_t;
  logic [N-1:0] valid, rdy, onehot;
  logic [N-1:0][7:0] data;
  logic [W-1:0] idx;
  logic [7:0] sel;
  logic [2:0][1:0] step, rd;
  logic [2:0] set_r;
  info_t info_r;
  logic [W+3:0] buf_r [1];
  for (genvar i = 0; i < N; i++) begin : g
    Req req(.clk, .reset, .id(3'(i)), .ready(onehot[i] & sink_ready), .go,
            .valid(valid[i]), .data(data[i]), .rdy(rdy[i]));
  end
  RrTable #(.N(N)) arb(.clk, .reset, .requests(valid), .grant_ready(sink_ready),
                       .grant_index(idx), .grant_onehot(onehot), .grant_valid(gv));
  assign sel = data[idx];
  // (No reset, as a configuration register: read once written, `set_r`.)
  always_ff @(posedge clk)
    if (!reset && gv && sink_ready)
      case (sel[1:0])
        2'd1: step[0] <= sel[3:2];
        2'd2: step[1] <= sel[3:2];
        2'd3: step[2] <= sel[3:2];
        default: ;
      endcase
  always_ff @(posedge clk)
    if (reset) begin
      set_r <= '0;
      info_r <= '0;
      buf_r[0] <= '0;
    end else begin
      if (gv && sink_ready) begin
        if (sel[1:0] != 2'd0) set_r[sel[1:0] - 2'd1] <= 1'b1;
        info_r <= '{tag: sel[6:4], flag: sel[7] ^ info_r.flag};
      end
      buf_r[0] <= {idx, info_r};
    end
  for (genvar k = 0; k < 3; k++) begin : g_read
    assign rd[k] = set_r[k] ? step[k] : 2'd0;
  end
  assign gidx = `GW'(idx);
  assign gdata = sel ^ {buf_r[0][3:0], buf_r[0][W+3:4] == idx, info_r.flag, rd[2] ^ rd[1] ^ rd[0]};
  assign go = &rdy;
endmodule
// Requesters with two request ports each behind one table arbiter over the
// requesters, as an arbiter of N * 2 inputs onto 2 outputs batches them
// (DecTop): requester r asks where either port is valid, output o is valid
// where the granted requester's port o is -- an AND of the grant's one-hot
// vector with the vector of the requesters' port-o bits, reduced -- and a
// requester is ready where it is granted. Beside it a bit of the parent
// repeated for each requester and masked into the same reduction, and a
// pointer of the parent that wraps at N - 1 and is read modulo N. The one-hot
// bit and the repeated bit of requester r are r's own: made in its cell from
// the parent's values and its index, no vector of N bits to every cell.
module DecTop(input logic clk, input logic reset, input logic sink_ready,
              output logic gv, output logic [`GW-1:0] gidx, output logic [7:0] gdata, output logic go);
  localparam int N = `N;
  localparam int W = (N > 1) ? $clog2(N) : 1;
  logic [N-1:0] valid, rdy, onehot, req, rep, take;
  logic room;
  logic [1:0][N-1:0] vin;
  logic [N-1:0][7:0] data;
  logic [W-1:0] idx;
  logic [1:0] vo, quiet;
  logic [1:0][7:0] dout;
  logic [15:0] q;
  logic [`GW-1:0] ptr;
  logic any;
  always_ff @(posedge clk)
    if (reset) begin
      q <= 16'h1D2B;
      ptr <= '0;
    end else begin
      q <= {q[14:0], q[15] ^ q[13] ^ q[12] ^ q[10]};
      if (any && sink_ready) ptr <= (ptr == `GW'(N - 1)) ? '0 : ptr + `GW'(1);
    end
  assign rep = {N{q[5]}};
  for (genvar i = 0; i < N; i++) begin : g
`ifdef DFIRE
    assign take[i] = onehot[i] & room;
    Req req_(.clk, .reset, .id(3'(i)), .ready(take[i]), .go,
             .valid(valid[i]), .data(data[i]), .rdy(rdy[i]));
`else
    Req req_(.clk, .reset, .id(3'(i)), .ready(onehot[i] & sink_ready), .go,
             .valid(valid[i]), .data(data[i]), .rdy(rdy[i]));
`endif
    assign vin[0][i] = valid[i];
    assign vin[1][i] = valid[i] & rdy[i];
    assign req[i] = |{vin[1][i], vin[0][i]};
  end
  RrTable #(.N(N)) arb(.clk, .reset, .requests(req), .grant_ready(sink_ready),
                       .grant_index(idx), .grant_onehot(onehot), .grant_valid(any));
  for (genvar o = 0; o < 2; o++) begin : g_out
    assign vo[o] = |(vin[o] & onehot);
    assign quiet[o] = ~|(vin[o] & rep & ~onehot);
    assign dout[o] = data[idx] ^ {8{o[0]}};
  end
  assign gv = any;
  assign gidx = `GW'(idx) ^ `GW'((ptr + `GW'(q[1:0])) % `GW'(N));
`ifdef DFIRE
  // (DFIRE: each requester's handshake -- its valid and the ready it is
  // given, the table's grant to it while a register of the parent's has
  // room -- registered in one word of the parent's and counted: at two
  // requesters the grant to the second is the grant index's bit, which the
  // table rewrite rebuilds, read by the second requester's logic that the
  // parent's word holds.)
  logic [N-1:0] fire_r;
  logic [3:0] fires;
  always_ff @(posedge clk)
    if (reset) begin
      fire_r <= '0;
      room <= 1'b1;
    end else begin
      fire_r <= valid & take;
      room <= q[2] | ~room;
    end
  always_comb begin
    fires = '0;
    for (int i = 0; i < N; i++) fires = fires + 4'(fire_r[i]);
  end
  assign gdata = (vo[0] ? dout[0] : 8'h00) ^ (vo[1] ? dout[1] : 8'h5a) ^ {6'b0, quiet} ^ {fires, 4'b0};
`else
  assign gdata = (vo[0] ? dout[0] : 8'h00) ^ (vo[1] ? dout[1] : 8'h5a) ^ {6'b0, quiet};
`endif
  assign go = &rdy;
endmodule

// A fan-out with a locked round-robin choice (FanTop): one stream of the
// parent dealt to N requesters, each behind its own two-entry buffer -- the
// output chosen by the stream's destination or, for a free word, the first
// ready output from a pointer on, and held until the packet's last word
// (`lock_v`, `lock_sel`); the chosen output's `ready` read back by index.
// The choice is of $clog2(N) bits: at two requesters one bit, whose decode
// for requester 0 is its inverse and for requester 1 the bit, and at one
// requester there is none (a generate). The buffers and what loads them are
// each requester's own at every N: lane-scan writes the one-bit decode as
// the compare every other N has.
module EBuf2 #(parameter int W = 8)
    (input logic clk, input logic reset, input logic valid_in, output logic ready_in,
     input logic [W-1:0] data_in, output logic [W-1:0] data_out, output logic valid_out,
     input logic ready_out);
  logic valid_out_r, valid_in_r;
  logic [W-1:0] data_out_r, buffer_r;
  wire move = ready_out | ~valid_out_r;
  always_ff @(posedge clk)
    if (reset) begin
      valid_in_r <= 1'b1;
      valid_out_r <= 1'b0;
    end else begin
      if (valid_in | move) valid_in_r <= move;
      if (move) valid_out_r <= valid_in | ~valid_in_r;
    end
  always_ff @(posedge clk) begin
    if (valid_in_r) buffer_r <= data_in;
    if (move) data_out_r <= valid_in_r ? data_in : buffer_r;
  end
  assign ready_in = valid_in_r;
  assign valid_out = valid_out_r;
  assign data_out = data_out_r;
endmodule

// FLIM: a value of FanTop's stream that is no word (a constant that
// follows a parameter of its own beside N: a mix of parameters).
`ifndef FLIM
`define FLIM 255
`endif
module FanTop(input logic clk, input logic reset, input logic sink_ready,
              output logic gv, output logic [`GW-1:0] gidx, output logic [7:0] gdata, output logic go);
  localparam int N = `N;
  localparam int SEL = (N > 1) ? $clog2(N) : 1;
  logic [N-1:0] valid, rdy;
  logic [N-1:0][7:0] data;
  logic [15:0] q;
  wire m_valid = sink_ready & (q[0] | q[5]) & (q[7:0] != 8'(`FLIM));
  wire m_kind = q[11], m_eop = q[10];
  wire [11:0] m_data = q[11:0];
  wire m_ready;
  always_ff @(posedge clk)
    if (reset) q <= 16'h3A71;
    else if (m_ready | ~m_valid) q <= {q[14:0], q[15] ^ q[13] ^ q[12] ^ q[10]};
  wire [N-1:0] out_valid, out_ready;
  wire [N-1:0][11:0] out_data;
  if (N > 1) begin : g_fanout
    logic lock_v;
    logic [SEL-1:0] lock_sel, rr_ptr, rr_sel;
    wire [SEL-1:0] dest_sel = SEL'(32'(m_data[9:8]) % N);
    always_comb begin
      rr_sel = rr_ptr;
      for (int k = N - 1; k >= 0; k--) begin
        automatic logic [SEL-1:0] idx = SEL'((32'(rr_ptr) + k) % N);
        if (out_ready[idx]) rr_sel = idx;
      end
    end
    wire [SEL-1:0] sel_new = m_kind ? dest_sel : rr_sel;
    wire [SEL-1:0] sel = lock_v ? lock_sel : sel_new;
    for (genvar o = 0; o < N; o++) begin : g_sel
      assign out_valid[o] = m_valid && (sel == SEL'(o));
      assign out_data[o] = m_data;
    end
    assign m_ready = out_ready[sel];
    wire m_fire = m_valid && m_ready;
    wire [SEL-1:0] rr_next = (sel == SEL'(N - 1)) ? '0 : (sel + SEL'(1));
    always_ff @(posedge clk)
      if (reset) begin
        lock_v <= 1'b0;
        lock_sel <= '0;
        rr_ptr <= '0;
      end else if (m_fire) begin
        lock_v <= ~m_eop;
        lock_sel <= sel;
        if (m_eop) rr_ptr <= rr_next;
      end
    assign gidx = `GW'(sel);
  end else begin : g_fanout_1
    assign out_valid[0] = m_valid;
    assign out_data[0] = m_data;
    assign m_ready = out_ready[0];
    assign gidx = '0;
  end
  wire [N-1:0] bv;
  wire [N-1:0][11:0] bd;
  for (genvar o = 0; o < N; o++) begin : g_out
    EBuf2 #(.W(12)) out_buf(.clk, .reset, .valid_in(out_valid[o]), .ready_in(out_ready[o]),
                            .data_in(out_data[o]), .data_out(bd[o]), .valid_out(bv[o]),
                            .ready_out(rdy[o] | ~valid[o]));
    Req req(.clk, .reset, .id(3'(o)), .ready(bv[o] & (bd[o][0] ^ bd[o][10])), .go,
`ifdef FTAG
            .tag(`REQ_TW'(o)),
`endif
            .valid(valid[o]), .data(data[o]), .rdy(rdy[o]));
  end
  assign gv = |valid;
  logic [7:0] mix_;
  always_comb begin
    mix_ = '0;
    for (int j = 0; j < N; j++) mix_ ^= data[j] ^ bd[j][8:1];
  end
`ifdef FBUF
  // (FBUF: a generate that a parameter of its own flips beside N: at
  // FBUF=1 the data goes out through a buffer of its own, a module there
  // alone -- an enable.)
  if (`FBUF) begin : g_obuf
    logic ov;
    logic [7:0] ob;
    OBuf obuf(.clk, .reset, .load(sink_ready), .din(mix_), .v(ov), .b(ob));
    assign gdata = ov ? ob : mix_;
  end else begin : g_odirect
    assign gdata = mix_;
  end
`else
  assign gdata = mix_;
`endif
  assign go = &rdy;
endmodule
// N requesters whose valids and data the parent reduces (an OR, an XOR):
// nothing of the parent follows N but the count, from 2 up; at one
// requester a generate flip (g_one) accumulates the data in a register of
// the parent's own instead -- a circuit no count of the others' design
// computes, which the one-lane check refuses.
module OneTop(input logic clk, input logic reset, input logic sink_ready,
              output logic gv, output logic [`GW-1:0] gidx, output logic [7:0] gdata, output logic go);
  localparam int N = `N;
  logic [N-1:0] valid, rdy;
  logic [N-1:0][7:0] data;
  for (genvar o = 0; o < N; o++) begin : g_req
    Req req(.clk, .reset, .id(3'(o)), .ready(sink_ready & rdy[o]), .go,
`ifdef FTAG
            .tag('0),
`endif
            .valid(valid[o]), .data(data[o]), .rdy(rdy[o]));
  end
  logic [7:0] mix_;
  always_comb begin
    mix_ = '0;
    for (int j = 0; j < N; j++) mix_ ^= data[j];
  end
  assign gv = |valid;
  assign gidx = '0;
  if (N > 1) begin : g_many
    assign gdata = mix_;
  end else begin : g_one
    logic [7:0] acc;
    always_ff @(posedge clk)
      if (reset) acc <= '0;
      else acc <= acc + mix_;
    assign gdata = acc;
  end
  assign go = ^mix_;
endmodule
// N units whose ports carry an identifier of max(1, clog2 N) bits inside
// an array of a length of its own (an interface array's field, a request
// word of two entries): an input of one entry of the identifier's bits and
// an output of two entries, each the identifier above eight bits of data.
// The array's length stays and its entries' bits follow N; at one bit an
// entry, the one-entry input is a plain bit (the import's type). The parent
// gathers the units' arrays into one and reduces their entries (an XOR of
// the data, an OR of the identifiers of the units that are valid).
`define ARR_TW ((`N > 1) ? $clog2(`N) : 1)
module ArrUnit(input logic clk, input logic reset, input logic [0:0][`ARR_TW-1:0] dest,
               input logic ready, output logic [1:0][8+`ARR_TW-1:0] req, output logic v);
  logic [15:0] lfsr;
  logic [7:0] cnt;
  always_ff @(posedge clk)
    if (reset) begin
      lfsr <= 16'hACE1 ^ {13'd0, 3'(dest[0])} ^ {3'(dest[0]), 13'd0};
      cnt <= '0;
    end else begin
      lfsr <= {lfsr[14:0], lfsr[15] ^ lfsr[13] ^ lfsr[12] ^ lfsr[10]};
      if (ready) cnt <= cnt + 8'd1 + {7'b0, lfsr[2]};
    end
  assign req[0] = {dest[0], cnt ^ lfsr[7:0]};
`ifdef ARRCONST
  // (ARRCONST: one bit of the second entry is a constant in every unit: the
  // parent's model takes the unit's word as the pieces below and above the
  // bit -- inputs of its own, whose bounds follow N with the first entry's
  // bits.)
  assign req[1] = {dest[0] ^ `ARR_TW'(lfsr[3]), lfsr[15:12], 1'b0, lfsr[10:8]};
`else
  assign req[1] = {dest[0] ^ `ARR_TW'(lfsr[3]), lfsr[15:8]};
`endif
  assign v = lfsr[0] | lfsr[6];
endmodule
module ArrTop(input logic clk, input logic reset, input logic sink_ready,
              output logic gv, output logic [`GW-1:0] gidx, output logic [7:0] gdata, output logic go);
  localparam int N = `N;
  localparam int TW = `ARR_TW;
  logic [N-1:0] v;
  logic [N-1:0][1:0][8+TW-1:0] req;
  for (genvar o = 0; o < N; o++) begin : g_unit
    ArrUnit unit(.clk, .reset, .dest(TW'(o)), .ready(sink_ready & v[o]), .req(req[o]), .v(v[o]));
  end
  logic [7:0] mix_;
  logic [TW-1:0] tags;
  always_comb begin
    mix_ = '0;
    tags = '0;
    for (int j = 0; j < N; j++) begin
      mix_ ^= req[j][0][7:0] ^ req[j][1][7:0];
      if (v[j]) tags |= req[j][1][8 +: TW];
    end
  end
  assign gv = |v;
  assign gidx = `GW'(tags);
  assign gdata = mix_;
  assign go = &v;
endmodule
// ArrTop's units read by a round-robin pointer instead (the entry of the
// unit it points at): the parent's model reads every unit's output word, the
// ones a count leaves out gated off (absent inputs).
module PtrTop(input logic clk, input logic reset, input logic sink_ready,
              output logic gv, output logic [`GW-1:0] gidx, output logic [7:0] gdata, output logic go);
  localparam int N = `N;
  localparam int TW = `ARR_TW;
  logic [N-1:0] v;
  logic [N-1:0][1:0][8+TW-1:0] req;
  logic [TW-1:0] ptr;
  for (genvar o = 0; o < N; o++) begin : g_unit
    ArrUnit unit(.clk, .reset, .dest(TW'(o)), .ready(sink_ready && ptr == TW'(o)), .req(req[o]), .v(v[o]));
  end
  always_ff @(posedge clk)
    if (reset) ptr <= '0;
    else if (sink_ready) ptr <= (ptr == TW'(N - 1)) ? '0 : ptr + TW'(1);
  wire [1:0][8+TW-1:0] pick = req[ptr];
  assign gv = v[ptr];
  assign gidx = `GW'(pick[1][8 +: TW]);
  assign gdata = pick[0][7:0] ^ pick[1][7:0];
  assign go = |v;
endmodule
// A struct on a unit's port (a request of eight bits of data and a tag: a
// flag and an identifier of max(1, clog2 N) bits), a field of a field
// following N, read by a round-robin pointer.
typedef struct packed { logic [7:0] data; struct packed { logic uuid; logic [`ARR_TW-1:0] value; } tag; } str_req_t;
module StrUnit(input logic clk, input logic reset, input logic [`ARR_TW-1:0] dest,
               input logic ready, output str_req_t req, output logic v);
  logic [15:0] lfsr;
  logic [7:0] cnt;
  always_ff @(posedge clk)
    if (reset) begin
      lfsr <= 16'hACE1 ^ {13'd0, 3'(dest)} ^ {3'(dest), 13'd0};
      cnt <= '0;
    end else begin
      lfsr <= {lfsr[14:0], lfsr[15] ^ lfsr[13] ^ lfsr[12] ^ lfsr[10]};
      if (ready) cnt <= cnt + 8'd1 + {7'b0, lfsr[2]};
    end
  assign req.data = cnt ^ lfsr[7:0];
  assign req.tag.uuid = lfsr[9];
  assign req.tag.value = dest ^ `ARR_TW'(lfsr[3]);
  assign v = lfsr[0] | lfsr[6];
endmodule
module StrTop(input logic clk, input logic reset, input logic sink_ready,
              output logic gv, output logic [`GW-1:0] gidx, output logic [7:0] gdata, output logic go);
  localparam int N = `N;
  localparam int TW = `ARR_TW;
  logic [N-1:0] v;
  str_req_t [N-1:0] req;
  logic [TW-1:0] ptr;
  for (genvar o = 0; o < N; o++) begin : g_unit
    StrUnit unit(.clk, .reset, .dest(TW'(o)), .ready(sink_ready && ptr == TW'(o)), .req(req[o]), .v(v[o]));
  end
  always_ff @(posedge clk)
    if (reset) ptr <= '0;
    else if (sink_ready) ptr <= (ptr == TW'(N - 1)) ? '0 : ptr + TW'(1);
  str_req_t pick;
  assign pick = req[ptr];
  assign gv = v[ptr];
  assign gidx = `GW'({pick.tag.value, pick.tag.uuid});
  assign gdata = pick.data;
  assign go = |v;
endmodule
// First values that are not 0 (zero-start), where N moves what is read.
// A unit and a parent whose registers have a first value (no reset reaches
// it before the first cycle is over), and outputs that are functions of
// that state alone (early ones), not 0 in the first cycle:
// - each unit's `idle` (1), which the parent reads from every unit (the
//   read of a unit a smaller N leaves out moves with N);
// - the parent's word for each unit (`kin`, 8'hFF: another output of the
//   parent for each unit, and none for a unit a smaller N leaves out);
// - the parent's output `go` (1), which the environment reads.
// Each reader keeps what it read in the first cycle in a register no reset
// clears, and every later output shows it: the unit XORs it into its data,
// the parent into the grant's data. (The first cycle is told by a counter
// that saturates, not by a flag set once: a register only ever set to one
// constant, with no reset, may be taken for that constant.)
module ZsUnit(input logic clk, input logic reset, input logic [2:0] id, input logic ready,
              input logic go, input logic [7:0] kin,
              output logic valid, output logic [7:0] data, output logic rdy, output logic idle);
  logic [15:0] lfsr;
  logic v;
  logic [7:0] cnt;
  logic [7:0] k0 = '0;
  logic [1:0] age = '0;
  logic act = 1'b0;
  always_ff @(posedge clk)
    if (reset) begin
      lfsr <= 16'hACE1 ^ {id, id, id, id, id, 1'b1};
      v <= 1'b0;
      cnt <= {id, 5'd0};
      act <= 1'b0;
    end else begin
      lfsr <= {lfsr[14:0], lfsr[15] ^ lfsr[13] ^ lfsr[12] ^ lfsr[10]};
      act <= v & lfsr[2];
      if (!v) v <= lfsr[0] | lfsr[3];
      else if (ready) begin
        v <= lfsr[1];
        cnt <= cnt + 8'd1 + {7'b0, go};
      end
    end
  always_ff @(posedge clk) begin
    if (age == 2'd0) k0 <= kin;
    if (age != 2'd3) age <= age + 2'd1;
  end
  assign valid = v;
  assign data = cnt ^ lfsr[15:8] ^ k0;
  assign rdy = lfsr[5] | ~v;
  assign idle = ~act;
endmodule
module ZsTop(input logic clk, input logic reset, input logic sink_ready,
             output logic gv, output logic [`GW-1:0] gidx, output logic [7:0] gdata, output logic go);
  localparam int N = `N;
  localparam int W = (N > 1) ? $clog2(N) : 1;
  logic [N-1:0] valid, rdy, onehot, idle;
  logic [N-1:0][7:0] data;
  logic [N-1:0][7:0] pk = '0;
  logic [W-1:0] idx;
  logic [7:0] f0 = '0;
  logic [1:0] page = '0;
  logic pflag = 1'b0;
  for (genvar i = 0; i < N; i++) begin : g
    ZsUnit unit(.clk, .reset, .id(3'(i)), .ready(onehot[i] & sink_ready), .go, .kin(~pk[i]),
                .valid(valid[i]), .data(data[i]), .rdy(rdy[i]), .idle(idle[i]));
    always_ff @(posedge clk)
      if (reset) pk[i] <= '0;
      else if (valid[i]) pk[i] <= pk[i] + data[i];
  end
  RrTable #(.N(N)) arb(.clk, .reset, .requests(valid), .grant_ready(sink_ready),
                       .grant_index(idx), .grant_onehot(onehot), .grant_valid(gv));
  always_ff @(posedge clk) begin
    if (page == 2'd0) f0 <= {6'h28, |idle, &idle};
    if (page != 2'd3) page <= page + 2'd1;
    if (reset) pflag <= 1'b0;
    else pflag <= pflag ^ ((&rdy) & (&idle) & gv);
  end
  assign gidx = `GW'(idx);
  assign gdata = data[idx] ^ f0 ^ pk[idx];
  assign go = ~pflag;
endmodule

// ZkTop: ZsTop with a first value that follows the count (foldsim-fold-static,
// RuntimeStarts.cpp). The unit's `idle` is gated by a constant of the
// elaboration (`N > 1`): its first value is 0 at N = 1 and 1 at every larger N,
// so no one constant masks it. Up to ZK_AT the parent gives the unit's `idle`
// back to the unit within the cycle (`go` of the unit, a wire there; a
// register's value at larger N): written late, `idle` would need a pass of the
// unit before the parent's and another after, at every N. ZK_AT: the gate is
// N > ZK_AT (1: the first value differs at N = 1 alone).
`ifndef ZK_AT
`define ZK_AT 1
`endif
module ZkUnit(input logic clk, input logic reset, input logic [2:0] id, input logic ready,
              input logic go, input logic [7:0] kin,
              output logic valid, output logic [7:0] data, output logic rdy, output logic idle);
  logic [15:0] lfsr;
  logic v;
  logic [7:0] cnt;
  logic [7:0] k0 = '0;
  logic [1:0] age = '0;
  logic act = 1'b0;
  localparam bit MANY = (`N > `ZK_AT);
  always_ff @(posedge clk)
    if (reset) begin
      lfsr <= 16'hACE1 ^ {id, id, id, id, id, 1'b1};
      v <= 1'b0;
      cnt <= {id, 5'd0};
      act <= 1'b0;
    end else begin
      lfsr <= {lfsr[14:0], lfsr[15] ^ lfsr[13] ^ lfsr[12] ^ lfsr[10]};
      act <= v & lfsr[2];
      if (!v) v <= lfsr[0] | lfsr[3];
      else if (ready) begin
        v <= lfsr[1];
        cnt <= cnt + 8'd1 + {7'b0, go};
      end
    end
  always_ff @(posedge clk) begin
    if (age == 2'd0) k0 <= kin;
    if (age != 2'd3) age <= age + 2'd1;
  end
  assign valid = v;
  assign data = cnt ^ lfsr[15:8] ^ k0;
  assign rdy = lfsr[5] | ~v;
  assign idle = MANY & ~act;
endmodule
module ZkTop(input logic clk, input logic reset, input logic sink_ready,
             output logic gv, output logic [`GW-1:0] gidx, output logic [7:0] gdata, output logic go);
  localparam int N = `N;
  localparam int W = (N > 1) ? $clog2(N) : 1;
  logic [N-1:0] valid, rdy, onehot, idle;
  logic [N-1:0][7:0] data;
  logic [N-1:0][7:0] pk = '0;
  logic [W-1:0] idx;
  logic [7:0] f0 = '0;
  logic [1:0] page = '0;
  logic pflag = 1'b0;
  logic ugo;
  if (N <= `ZK_AT) begin : g_one
    assign ugo = idle[0] ^ pflag;
  end else begin : g_many
    assign ugo = ~pflag;
  end
  for (genvar i = 0; i < N; i++) begin : g
    ZkUnit unit(.clk, .reset, .id(3'(i)), .ready(onehot[i] & sink_ready), .go(ugo), .kin(~pk[i]),
                .valid(valid[i]), .data(data[i]), .rdy(rdy[i]), .idle(idle[i]));
    always_ff @(posedge clk)
      if (reset) pk[i] <= '0;
      else if (valid[i]) pk[i] <= pk[i] + data[i];
  end
  RrTable #(.N(N)) arb(.clk, .reset, .requests(valid), .grant_ready(sink_ready),
                       .grant_index(idx), .grant_onehot(onehot), .grant_valid(gv));
  always_ff @(posedge clk) begin
    if (page == 2'd0) f0 <= {6'h28, |idle, &idle};
    if (page != 2'd3) page <= page + 2'd1;
    if (reset) pflag <= 1'b0;
    else pflag <= pflag ^ ((&rdy) & (&idle) & gv);
  end
  assign gidx = `GW'(idx);
  assign gdata = data[idx] ^ f0 ^ pk[idx];
  assign go = ~pflag;
endmodule
// N units that are classes holding classes (a unit holds a core, the core a
// requester and two leaves: nested classes, the unit and the core netlists
// of their own), behind what a design puts around a counted instance: a
// table arbiter whose pointer is a register of a block named for N
// (RrTable), a second arbiter that is there from two units up (g_bar, with
// state in the core there alone), a stream forked to the units through a
// buffer each (the parent's registers a unit), and inputs of the unit that
// are wiring at one N and the parent's logic at another (`tag`, the grant's
// index in an array of one entry, as an interface array's field is: a
// constant at one unit, the parent's value as it is at two -- one entry of
// one bit is a plain bit -- and that value cast to the array's type above;
// `peer`, the other unit's valid at two units and a reduction above). The parent's state follows N in the arbiters and
// the buffers; the units' ports are the same at every N but for `tag`.
// (NPEER: without `peer`'s flip at two units -- a reduction at every N.)
// (NKIND: a parameter of its own beside N that flips a generate in the core
// -- at NKIND=1 a unit that holds its index in a register (NHold), at 0 one
// that passes it (NPass): an enable, the core united over its two values --
// and with NRAM the words of the core's LUT RAM: five bits at NKIND=1,
// `tag`'s bits and four at NKIND=0. The two bodies' memories are then the
// same at two units and of other bits at four.)
// (NALT: at one unit the parent accumulates the data in a register of its
// own, as OneTop does: no count of the others' design, so one unit is served
// apart, an alternative united with the count's design -- and the classes
// under the unit are then united over the two. NRAM: the core holds a LUT RAM
// whose words have `tag`'s bits: the same bits in the alternative's core and
// the count's at two units, other bits at four, so whether the two bodies of
// the united core share the memory would follow the count.)
`define NEST_TW ((`N > 1) ? $clog2(`N) : 1)
module NLeaf(input logic clk, input logic reset, input logic [7:0] a, input logic step,
             output logic [7:0] q);
  logic [7:0] r;
  always_ff @(posedge clk)
    if (reset) r <= 8'h5A;
    else if (step) r <= {r[6:0], r[7] ^ r[3]} + a;
  assign q = r ^ a;
endmodule
`ifdef NKIND
module NHold(input logic clk, input logic reset, input logic [2:0] idx, input logic step,
             output logic [2:0] at);
  logic [2:0] r;
  always_ff @(posedge clk)
    if (reset) r <= '0;
    else if (step) r <= idx;
  assign at = r;
endmodule
module NPass(input logic [2:0] idx, output logic [2:0] at);
  assign at = idx ^ 3'd5;
endmodule
`endif
module NCore(input logic clk, input logic reset, input logic [2:0] id, input logic ready,
             input logic go, input logic [0:0][`NEST_TW-1:0] tag, input logic peer, input logic step,
             input logic bar_rsp, output logic bar_req, output logic valid,
             output logic [7:0] data, output logic rdy);
  wire [7:0] d0, qa, qb, rd;
  wire r0;
  Req req(.clk, .reset, .id, .ready, .go, .valid, .data(d0), .rdy(r0));
  NLeaf la(.clk, .reset, .a(d0), .step(ready | step), .q(qa));
  NLeaf lb(.clk, .reset, .a(qa ^ 8'(tag)), .step(go ^ peer), .q(qb));
  if (`N > 1) begin : g_bar
    logic pend;
    logic [1:0] waits;
    always_ff @(posedge clk)
      if (reset) begin
        pend <= 1'b0;
        waits <= '0;
      end else if (pend) begin
        if (bar_rsp) pend <= 1'b0;
      end else if (valid & ready & qb[0]) begin
        pend <= 1'b1;
        waits <= waits + 2'd1;
      end
    assign bar_req = pend;
    assign rdy = r0 & ~pend;
    assign data = qb ^ {6'b0, waits} ^ rd;
  end else begin : g_nobar
    assign bar_req = 1'b0;
    assign rdy = r0;
    assign data = qb ^ rd;
  end
`ifdef NRAM
  wire [2:0] ra;
`ifdef NKIND
  localparam int RW = `NKIND ? 5 : `NEST_TW + 4;
  if (`NKIND) begin : g_hold
    NHold unit(.clk, .reset, .idx(qa[6:4]), .step(ready), .at(ra));
  end else begin : g_pass
    NPass unit(.idx(qa[6:4]), .at(ra));
  end
`else
  localparam int RW = `NEST_TW + 4;
  assign ra = qa[6:4];
`endif
  logic [RW-1:0] ram [8];
  logic [7:0] wrote;
  always_ff @(posedge clk) begin
    if (reset) wrote <= '0;
    else if (valid & ready) wrote[d0[2:0]] <= 1'b1;
    if (valid & ready) ram[d0[2:0]] <= RW'({tag[0], qa[3:0]});
  end
  assign rd = wrote[ra] ? 8'(ram[ra]) : 8'h00;
`else
  assign rd = 8'h00;
`endif
endmodule
module NUnit(input logic clk, input logic reset, input logic [2:0] id, input logic ready,
             input logic go, input logic [0:0][`NEST_TW-1:0] tag, input logic peer, input logic step,
             input logic bar_rsp, output logic bar_req, output logic valid,
             output logic [7:0] data, output logic rdy);
  logic [3:0] seen;
  wire [7:0] d;
  NCore core(.clk, .reset, .id, .ready(ready & ~&seen), .go, .tag, .peer, .step,
             .bar_rsp, .bar_req, .valid, .data(d), .rdy);
  always_ff @(posedge clk)
    if (reset) seen <= {1'b0, id};
    else if (valid & ready) seen <= seen + 4'd1;
  assign data = d ^ {4'b0, seen};
endmodule
module NestTop(input logic clk, input logic reset, input logic sink_ready,
               output logic gv, output logic [`GW-1:0] gidx, output logic [7:0] gdata, output logic go);
  localparam int N = `N;
  localparam int W = (N > 1) ? $clog2(N) : 1;
  logic [N-1:0] valid, rdy, onehot, bar_req, bar_gnt;
  logic [N-1:0][7:0] data;
  logic [W-1:0] idx;
  // The stream and its fork: a word to the unit its low bits name (modulo
  // N), through a buffer a unit.
  logic [15:0] q;
  wire [N-1:0] out_valid, out_ready, bv;
  wire [N-1:0][7:0] bd;
  wire m_valid = q[0] | q[5];
  wire m_ready;
  always_ff @(posedge clk)
    if (reset) q <= 16'h3A71;
    else if (m_ready | ~m_valid) q <= {q[14:0], q[15] ^ q[13] ^ q[12] ^ q[10]};
  if (N > 1) begin : g_fork
    wire [W-1:0] dest = W'(32'(q[9:7]) % N);
    for (genvar o = 0; o < N; o++) begin : g_sel
      assign out_valid[o] = m_valid && (dest == W'(o));
    end
    assign m_ready = out_ready[dest];
  end else begin : g_fork_1
    assign out_valid[0] = m_valid;
    assign m_ready = out_ready[0];
  end
  for (genvar o = 0; o < N; o++) begin : g_unit
    wire peer;
`ifdef NPEER
    assign peer = ^valid;
`else
    if (N == 2) begin : g_two
      assign peer = valid[1 - o];
    end else begin : g_many
      assign peer = ^valid;
    end
`endif
    EBuf2 #(.W(8)) out_buf(.clk, .reset, .valid_in(out_valid[o]), .ready_in(out_ready[o]),
                           .data_in(q[15:8]), .data_out(bd[o]), .valid_out(bv[o]),
                           .ready_out(sink_ready));
    NUnit unit(.clk, .reset, .id(3'(o)), .ready(onehot[o] & sink_ready), .go, .tag(idx),
               .peer, .step(bv[o] & bd[o][0]), .bar_rsp(bar_gnt[o]), .bar_req(bar_req[o]),
               .valid(valid[o]), .data(data[o]), .rdy(rdy[o]));
  end
  RrTable #(.N(N)) arb(.clk, .reset, .requests(valid), .grant_ready(sink_ready),
                       .grant_index(idx), .grant_onehot(onehot), .grant_valid(gv));
  if (N > 1) begin : g_bar
    logic [W-1:0] bar_idx;
    logic bar_v;
    RrTable #(.N(N)) bar_arb(.clk, .reset, .requests(bar_req), .grant_ready(sink_ready),
                             .grant_index(bar_idx), .grant_onehot(bar_gnt), .grant_valid(bar_v));
  end else begin : g_nobar
    assign bar_gnt = bar_req;
  end
  assign gidx = `GW'(idx);
  logic [7:0] mix_;
  always_comb begin
    mix_ = '0;
    for (int j = 0; j < N; j++) mix_ ^= bd[j] & {8{bv[j]}};
  end
`ifdef NALT
  if (N > 1) begin : g_many
    assign gdata = data[idx] ^ mix_;
  end else begin : g_one
    logic [7:0] acc;
    always_ff @(posedge clk)
      if (reset) acc <= '0;
      else acc <= acc + (data[idx] ^ mix_);
    assign gdata = acc;
  end
`else
  assign gdata = data[idx] ^ mix_;
`endif
  assign go = &rdy;
endmodule
// RefTop with what makes a unit's own pass order follow N: an input of the
// unit (`tag`) that is logic of the parent's input below RK_AT + 1 units --
// one unit is answered straight through -- and a register of the parent
// above, a late output of the unit (`take`) that reads it and that the
// parent's state reads back, and an input (`kin`) whose first value follows
// N and is the same in every unit (RKID: with the unit's number in it, so
// another in each), read by the unit's `valid`, which is late for it and
// which the parent's grant to the units reads. At the values where `tag` is a register the design built
// alone evaluates the units' ready outputs first and the parent once; where
// it is logic the parent needs a pass before the units' and one after.
`ifndef RK_AT
`define RK_AT 1
`endif
module RdyUnit(input logic clk, input logic reset, input logic [2:0] id, input logic ready,
               input logic go, input logic [7:0] tag, input logic [7:0] kin,
               output logic valid, output logic [7:0] data, output logic rdy, output logic take);
  logic [15:0] lfsr;
  logic v;
  logic [7:0] cnt;
  assign take = (tag[1:0] != lfsr[1:0]) | (kin[0] & lfsr[6]);
  always_ff @(posedge clk)
    if (reset) begin
      lfsr <= 16'hACE1 ^ {id, id, id, id, id, 1'b1};
      v <= 1'b0;
      cnt <= {id, 5'd0};
    end else begin
      lfsr <= {lfsr[14:0], lfsr[15] ^ lfsr[13] ^ lfsr[12] ^ lfsr[10]};
      if (take) cnt <= cnt + tag;
      if (!v) v <= lfsr[0] | lfsr[3];
      else if (ready) begin
        v <= lfsr[1];
        cnt <= cnt + 8'd1 + {7'b0, go};
      end
    end
  assign valid = v & ~(kin[1] & lfsr[7]);
  assign data = cnt ^ lfsr[7:0] ^ kin;
  assign rdy = lfsr[5] | lfsr[9];
`ifdef PROF_OBS
  // (PROF_OBS: observers written by hand, as Driver/Inputs/prof_count's: the
  // takes counted, the count's high-water mark; static-profile-key-schedules.)
  logic [15:0] foldsim_obs_acc__took;
  logic [7:0] foldsim_obs_max__cnt;
  always_ff @(posedge clk) begin
    foldsim_obs_acc__took <= foldsim_obs_acc__took + 16'(take & ~reset);
    if (cnt > foldsim_obs_max__cnt && !reset) foldsim_obs_max__cnt <= cnt;
  end
`endif
endmodule
module RdyTop(input logic clk, input logic reset, input logic sink_ready,
              output logic gv, output logic [`GW-1:0] gidx, output logic [7:0] gdata, output logic go);
  localparam int N = `N;
  localparam int W = (N > 1) ? $clog2(N) : 1;
  logic [N-1:0] valid, rdy, onehot, take;
  logic [N-1:0][7:0] data;
  logic [W-1:0] idx;
  logic [7:0] tbuf = '0, kreg = '0;
  logic [7:0] tag;
  if (N <= `RK_AT) begin : g_direct
    assign tag = tbuf ^ {4'h3, 3'b0, sink_ready};
  end else begin : g_buf
    assign tag = tbuf;
  end
  for (genvar i = 0; i < N; i++) begin : g
`ifdef RKID
    wire [7:0] kin = kreg ^ 8'(N * 5 + 1 + i);
`else
    wire [7:0] kin = kreg ^ 8'(N * 5 + 1);
`endif
    RdyUnit unit(.clk, .reset, .id(3'(i)), .ready(onehot[i] & sink_ready), .go, .tag, .kin,
                 .valid(valid[i]), .data(data[i]), .rdy(rdy[i]), .take(take[i]));
  end
  RrTable #(.N(N)) arb(.clk, .reset, .requests(valid), .grant_ready(sink_ready),
                       .grant_index(idx), .grant_onehot(onehot), .grant_valid(gv));
  always_ff @(posedge clk)
    if (reset) begin
      tbuf <= '0;
      kreg <= '0;
    end else begin
      tbuf <= tbuf + {7'b0, sink_ready} + {7'b0, ^take};
      if (gv) kreg <= kreg + data[idx];
    end
  assign gidx = `GW'(idx);
  assign gdata = data[idx] ^ tbuf;
  assign go = &rdy;
endmodule
