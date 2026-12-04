// N leaves in a chain (`N, 8 by default), then `M nodes (8 by default; with
// NO_NODES none), each with a RAM of 16 rows read through a register, as
// Driver/Inputs/vmem: one writes its input at the row of its high nibble
// when bit 0 is set, and reads the row of its low nibble; its output mixes
// the read with its input. The design a run-time instance count is checked
// against with the RAMs virtual (or the state paged): the simulator of the
// chain at its longest, run at a count n of leaves, must match this target
// built at N = n. The nodes follow the leaves in the frame, so at a count
// below the most the position after the last leaf kept is a node's, which
// has its own read to wait for. With HOLD a leaf reads only when bit 1 of
// its input is set, else its read register holds (Driver/Inputs/vmemring).
`ifndef N
`define N 8
`endif
`ifndef M
`define M 8
`endif
module Leaf(input logic clk, input logic [7:0] d, output logic [7:0] q);
  logic [7:0] ram [16];
  logic [7:0] rd;
  always_ff @(posedge clk) begin
    if (d[0]) ram[d[7:4]] <= d;
`ifdef HOLD
    if (d[1])
`endif
    rd <= ram[d[3:0]];
  end
  assign q = rd ^ d;
endmodule
module Node(input logic clk, input logic [7:0] d, output logic [7:0] q);
  logic [7:0] ram [16];
  logic [7:0] rd;
  always_ff @(posedge clk) begin
    if (d[1]) ram[d[5:2]] <= d;
    rd <= ram[d[4:1]];
  end
  assign q = rd + d;
endmodule
module Top(input logic clk, input logic [7:0] x, output logic [7:0] y);
  logic [7:0] c [`N + 1];
  assign c[0] = x;
  for (genvar i = 0; i < `N; i++) begin : g
    Leaf l(.clk, .d(c[i]), .q(c[i + 1]));
  end
`ifdef NO_NODES
  assign y = c[`N];
`else
  logic [7:0] e [`M + 1];
  assign e[0] = c[`N];
  for (genvar i = 0; i < `M; i++) begin : h
    Node n(.clk, .d(e[i]), .q(e[i + 1]));
  end
  assign y = e[`M];
`endif
endmodule
