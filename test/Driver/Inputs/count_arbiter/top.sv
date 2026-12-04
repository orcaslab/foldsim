// ref.sv's design in the form a run-time count takes: N ports in a chain, N a
// parameter of the design (`N, 4 by default). A port is a requester and its
// lane of the parent's logic over the requesters: the arbiter is a
// two-segment priority chain through the ports (the first request at an
// index above the pointer, else the first request, with its index and data),
// the pointer a register of the parent; the parent gives every port the
// grant's index, which each compares with its own; and the AND over the
// requesters is a chain whose end every port reads back. The parent reads
// the chains at the last port. The pointer resets to 3: any value of at
// least N - 1 gives the grants of ref.sv's N - 1 (no port has an index above
// it), so the logic is the same at every N.
`ifndef N
`define N 4
`endif
module Port(input logic clk, input logic reset, input logic [2:0] id, input logic [1:0] state,
            input logic [21:0] ch_in, input logic and_in, input logic gv, input logic [1:0] gidx,
            input logic sink_ready, input logic go,
            output logic [21:0] ch_out, output logic and_out);
  logic [15:0] lfsr;
  logic v;
  logic [7:0] cnt;
  wire ready = gv & sink_ready & (gidx == id[1:0]);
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
        cnt <= cnt + 8'd1 + {7'b0, go};
      end
    end
  wire [7:0] data = cnt ^ lfsr[7:0];
  // The chain: {hit above the pointer, its index and data, hit, its index and data}.
  wire hf = ch_in[21], lf = ch_in[10];
  wire hi = id[1:0] > state;
  assign ch_out = {hf | (v & hi), (v & hi & ~hf) ? {id[1:0], data} : ch_in[20:11],
                   lf | (v & ~hi), (v & ~hi & ~lf) ? {id[1:0], data} : ch_in[9:0]};
  assign and_out = and_in & (lfsr[5] | lfsr[9]);
endmodule
module Top(input logic clk, input logic reset, input logic sink_ready,
           output logic gv, output logic [1:0] gidx, output logic [7:0] gdata, output logic go);
  logic [21:0] tap [`N + 1];
  logic [`N:0] atap;
  logic [1:0] state;
  assign tap[0] = '0;
  assign atap[0] = 1'b1;
  for (genvar i = 0; i < `N; i++) begin : g
    Port p(.clk, .reset, .id(3'(i)), .state, .ch_in(tap[i]), .and_in(atap[i]), .gv, .gidx,
           .sink_ready, .go, .ch_out(tap[i + 1]), .and_out(atap[i + 1]));
  end
  assign gv = tap[`N][21] | tap[`N][10];
  assign {gidx, gdata} = tap[`N][21] ? tap[`N][20:11] : tap[`N][9:0];
  assign go = atap[`N];
  always_ff @(posedge clk)
    if (reset) state <= 2'd3;
    else if (gv && sink_ready) state <= gidx;
endmodule
