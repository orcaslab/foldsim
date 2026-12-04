// A chain of `N leaves (4 by default; the RTL of a run-time count n at N = n) whose state takes the fold's
// other store forms (shell-snapshot-forms.test, C10-D): a RAM of 16 rows of 12 bits read through a register (the only 12-bit
// register beside it, so the snapshot names it), a 160-bit
// shift-xor under an enable and a 13-bit sum (state in RAM, or pages on or off chip), and a pipeline of five
// stages under an enable (a folded pipeline, its store in device memory with fold-store-hbm), each stage after
// the first mapping zero to zero; and an observer in the top. The design behind the control endpoint (prof_kernel/kern.sv). No reset: run
// with the registers and RAM rows zero at start, as the kernel's simulator starts.
`ifndef N
`define N 4
`endif
module Leaf(input logic clk, input logic [7:0] d, output logic [7:0] q);
  logic [11:0] ram [16];
  logic [11:0] rd;
  logic [7:0] r, ob;
  logic [159:0] acc;
  logic [12:0] cnt;
  logic [7:0] s1, s2, s3, s4, s5;
  wire en = d[2] | cnt[0];
  always_ff @(posedge clk) begin
    if (d[0]) ram[d[7:4]] <= {cnt[3:0], d ^ cnt[7:0]};
    rd <= ram[d[3:0]];
    r <= d ^ ob ^ s5;
    if (d[1]) acc <= {acc[151:0], d ^ rd[7:0]} ^ {8'b0, acc[159:8]};
    cnt <= cnt + {5'b0, d};
    ob <= acc[7:0] ^ acc[159:152] ^ acc[87:80] ^ cnt[12:5];
    if (en) begin
      s1 <= (d * 8'd3) ^ ob;
      s2 <= s1 ^ {1'b0, s1[7:1]};
      s3 <= s2 * 8'd5;
      s4 <= {s3[3:0], s3[7:4]} ^ s3;
      s5 <= s4 * 8'd3;
    end
  end
  assign q = rd[7:0] ^ {4'b0, rd[11:8]} ^ d ^ r;
endmodule
module Top(input logic clk, input logic [7:0] x, output logic [7:0] y);
  logic [7:0] c [`N + 1];
  assign c[0] = x;
  for (genvar i = 0; i < `N; i++) begin : g
    Leaf l(.clk, .d(c[i]), .q(c[i + 1]));
  end
  assign y = c[`N];
  // (An observer of the design's own, as prof_chain.sv's, in the top: a profile build needs one, and a class
  // folded with pages off chip takes none.)
  logic [15:0] foldsim_obs_top__big;
  always_ff @(posedge clk) foldsim_obs_top__big <= foldsim_obs_top__big + 16'(y[7] & ~x[0]);
endmodule
