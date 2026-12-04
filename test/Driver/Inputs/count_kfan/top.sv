// count_fan's shape (N leaves, an early link from leaf to leaf, the top reading the first and the last leaf), each
// leaf with logic and state of some size: a RAM of 16 rows of 128 bits written every cycle at a free-running row
// and read five rows behind (so no reset is needed: what is read is what was written five cycles before, whatever
// the row counter started at), and a 32-bit mix with a rotate by a run-time amount. For pricing copies against
// state over a range of counts. Outputs are the design's after about 8 cycles a leaf (bench: -DWARM).
`ifndef N
`define N 4
`endif
// With IDS each leaf also takes its number, a constant of each instance.
module Leaf(input logic clk, input logic [7:0] d, input logic [7:0] e,
`ifdef IDS
            input logic [7:0] id,
`endif
            output logic [7:0] q, output logic [7:0] s);
  logic [127:0] ram [16];
  logic [127:0] rd;
  logic [31:0] r, m, w, u;
  logic [3:0] wa;
  logic [4:0] sh;
`ifdef IDS
  assign w = {d, e, d ^ e, ~e} + {e, d, id, d};
`else
  assign w = {d, e, d ^ e, ~e} + {e, d, 8'h5a, d};
`endif
  assign sh = d[4:0] ^ e[7:3];
  assign u = rd[31:0] ^ rd[63:32];
  assign m = ((u << sh) | (u >> (6'd32 - {1'b0, sh}))) + rd[95:64] + (rd[127:96] ^ {d, e, d, e});
  always_ff @(posedge clk) begin
    wa <= wa + 4'd1;
    ram[wa] <= {~w, {w[12:0], w[31:13]}, {w[6:0], w[31:7]}, w};
    rd <= ram[wa - 4'd5];
    r <= m;
  end
  assign q = r[7:0] ^ r[15:8] ^ r[23:16] ^ r[31:24];
  assign s = e ^ rd[7:0];
endmodule
module Top(input logic clk, input logic [7:0] x, output logic [7:0] y,
           output logic [7:0] z);
  logic [7:0] c [`N + 1];
  logic [7:0] s [`N];
  assign c[0] = x;
  for (genvar i = 0; i < `N; i++) begin : g
`ifdef IDS
    Leaf l(.clk, .d(c[i]), .e(x), .id(8'(i)), .q(c[i + 1]), .s(s[i]));
`else
    Leaf l(.clk, .d(c[i]), .e(x), .q(c[i + 1]), .s(s[i]));
`endif
  end
  assign y = c[`N];
  assign z = s[0] + s[`N - 1];
endmodule
