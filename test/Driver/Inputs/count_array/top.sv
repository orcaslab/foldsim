// An array of N units (`N, 9 by default) whose every link is a register's
// output: a unit registers the operand it passes on and adds a product to
// the partial sum it passes on (a systolic array's processing element), the
// top feeds the first unit and reads the last. Nothing orders the units
// within a target cycle, so the frame's positions may hold them in any
// order. With ROWS defined a unit is a row of `C cells (3 by default; a
// 2-D array, the rows the units a count leaves out, the cells nested under
// them), the rows linked through the cells' registers.
// The design a run-time instance count is checked against at every count:
// the simulator of the array at its largest, run at a count n, must match
// this target built at N = n, in n positions of the frame where the frame
// is not held longer by the environment's round trip.
`ifndef N
`define N 9
`endif
`ifndef C
`define C 3
`endif
module Cell(input logic clk, input logic [7:0] a_i, input logic [15:0] s_i, input logic [7:0] x,
            output logic [7:0] a_o, output logic [15:0] s_o);
  logic [7:0] a_r, k_r;
  logic [15:0] s_r;
  always_ff @(posedge clk) begin
    a_r <= a_i;
    k_r <= x ^ {a_i[3:0], a_i[7:4]};
    s_r <= s_i + a_r * k_r;
  end
  assign a_o = a_r;
  assign s_o = s_r;
endmodule
`ifdef ROWS
module Leaf(input logic clk, input logic [7:0] a_i, input logic [15:0] s_i, input logic [7:0] x,
            output logic [7:0] a_o, output logic [15:0] s_o);
  logic [7:0] a [`C + 1];
  logic [15:0] s [`C + 1];
  assign a[0] = a_i;
  assign s[0] = s_i;
  for (genvar j = 0; j < `C; j++) begin : c
    Cell p(.clk, .a_i(a[j]), .s_i(s[j]), .x(x + 8'(j)), .a_o(a[j + 1]), .s_o(s[j + 1]));
  end
  assign a_o = a[`C];
  assign s_o = s[`C];
endmodule
`else
module Leaf(input logic clk, input logic [7:0] a_i, input logic [15:0] s_i, input logic [7:0] x,
            output logic [7:0] a_o, output logic [15:0] s_o);
  Cell p(.clk, .a_i, .s_i, .x, .a_o, .s_o);
endmodule
`endif
module Top(input logic clk, input logic [7:0] x, output logic [7:0] y, output logic [7:0] z);
  logic [7:0] a [`N + 1];
  logic [15:0] s [`N + 1];
  assign a[0] = x;
  assign s[0] = {x, ~x};
  for (genvar i = 0; i < `N; i++) begin : g
    Leaf l(.clk, .a_i(a[i]), .s_i(s[i]), .x, .a_o(a[i + 1]), .s_o(s[i + 1]));
  end
  assign y = s[`N][7:0] ^ s[`N][15:8];
  assign z = a[`N];
endmodule
