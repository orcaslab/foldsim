// A link between two units that has more bits at a value in between than at
// the largest. Each Unit sends the other a pair of entries (an array of two)
// of an index of $clog2(N) bits beside a field of FW bits, FW = 6 at N <= 8
// and 3 above: an entry has 8 bits at N=4, 9 at 8, 7 at 16, 8 at 32 (and
// over 2..9: 7, 8, 8, 9, 9, 9, 9, 7), so the largest N is not the widest.
// A Unit registers what it sends (entry 0 from its data and its count, entry
// 1 the entry it received, stepped) and folds what it receives into q.
`ifndef N
`define N 8
`endif
`define IW ($clog2(`N))
`define FW ((`N) > 8 ? 3 : 6)
module Unit(input logic clk, input logic rst, input logic [7:0] d, output logic [7:0] q,
            input logic [1:0][`IW+`FW-1:0] s, output logic [1:0][`IW+`FW-1:0] t);
  typedef struct packed { logic [`IW-1:0] idx; logic [`FW-1:0] f; } ent_t;
  ent_t [1:0] in, out_r;
  logic [`IW-1:0] cnt;
  assign in = s;
  always_ff @(posedge clk) begin
    cnt <= rst ? '0 : (cnt == `IW'(`N - 1)) ? '0 : cnt + `IW'(1);
    if (rst) out_r <= '0;
    else begin
      out_r[0] <= '{idx: cnt ^ `IW'(d), f: `FW'(d[7:2]) + `FW'(in[1].f)};
      out_r[1] <= '{idx: in[0].idx + `IW'(1), f: in[0].f ^ `FW'(d)};
    end
  end
  assign t = out_r;
  assign q = 8'(in[0].idx) ^ {8'(in[0].f)} ^ {8'(in[1].idx), 1'b0}[7:0] ^ {8'(in[1].f), 2'b0}[7:0] ^ 8'(cnt) ^ d;
endmodule
module Top(input logic clk, input logic [15:0] x, output logic [15:0] y);
  logic [7:0] c [3];
  logic [1:0][`IW+`FW-1:0] l [2];
  assign c[0] = x[7:0];
  for (genvar i = 0; i < 2; i++) begin : g
    Unit u(.clk, .rst(x[15]), .d(c[i] ^ x[14:7] ^ 8'(i)), .q(c[i + 1]), .s(l[1 - i]), .t(l[i]));
  end
  assign y = {c[1], c[2]};
endmodule
