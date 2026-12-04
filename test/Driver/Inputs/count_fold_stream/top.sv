// N leaves in a chain (`N, 16 by default), the leaf of Driver/Inputs/fold_stream
// (four folded pipelines on enables of their own, their stores from one bit
// to 600 bits wide; its output depends on its input in the same cycle). The
// design a run-time instance count is checked against with the folded
// stores streamed (fold-store-stream, fold-store-rings): the simulator of
// the chain at its longest, run at a count n, must match this target built
// at N = n. No reset: run with the registers zero at start
// (+verilator+rand+reset+0).
`ifndef N
`define N 16
`endif
module Leaf(input logic clk, input logic [7:0] d, output logic [7:0] q);
  logic en, en2, en3, en4;
  logic [7:0] s1, s2, s3, s4, s5, t1, t2, t3, t4, acc;
  logic b1, b2, b3, b4;
  logic [599:0] w1, w2, w3, w4, w5;
  assign en = d[1] | acc[0];
  assign en2 = d[2] ^ acc[3];
  assign en3 = d[5] | acc[6];
  assign en4 = d[0] ^ acc[1] ^ d[7];
  always_ff @(posedge clk) begin
    if (en) begin
      s1 <= (d * 8'd3) ^ acc;
      s2 <= s1 ^ {1'b0, s1[7:1]};
      s3 <= s2 * 8'd5;
      s4 <= {s3[3:0], s3[7:4]} ^ s3;
      s5 <= s4 * 8'd3;
    end
    if (en2) begin
      t1 <= d + {acc[3:0], acc[7:4]};
      t2 <= t1 * 8'd7;
      t3 <= t2 ^ {t2[6:0], 1'b0};
      t4 <= {t3[0], t3[7:1]} * 8'd9;
    end
    if (en3) begin
      b1 <= ^(d ^ acc);
      b2 <= b1;
      b3 <= b2;
      b4 <= b3;
    end
    if (en4) begin
      w1 <= {75{d ^ acc}} ^ {600{acc[2]}};
      w2 <= w1 ^ {w1[598:0], 1'b0};
      w3 <= {w2[299:0], w2[599:300]} ^ w2;
      w4 <= w3 ^ {w3[588:0], 11'd0};
      w5 <= {w4[0], w4[599:1]};
    end
    acc <= acc + s5 + (d ^ t4) + {7'd0, b4} + (w5[7:0] ^ w5[599:592] ^ w5[307:300]);
  end
  assign q = s5 ^ acc ^ d ^ t4 ^ {7'd0, b4} ^ w5[455:448];
endmodule
module Top(input logic clk, input logic [7:0] x, output logic [7:0] y);
  logic [7:0] c [`N + 1];
  assign c[0] = x;
  for (genvar i = 0; i < `N; i++) begin : g
    Leaf l(.clk, .d(c[i]), .q(c[i + 1]));
  end
  assign y = c[`N];
endmodule
