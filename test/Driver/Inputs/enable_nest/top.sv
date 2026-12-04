// A generate flip inside a class that holds classes (with --nest): two cores
// of two units each; MODE (0, 1) changes the core's own logic, the units are
// the same at both values.
`ifndef MODE
`define MODE 1
`endif
module Unit(input logic clk, input logic rst, input logic [7:0] a, output logic [7:0] q);
  logic [7:0] r;
  always_ff @(posedge clk) if (rst) r <= 0; else r <= r + a;
  assign q = r ^ a;
endmodule
module Core(input logic clk, input logic rst, input logic [7:0] a, output logic [7:0] q);
  logic [7:0] q0, q1;
  Unit u0(.clk, .rst, .a, .q(q0));
  Unit u1(.clk, .rst, .a(q0), .q(q1));
  if (`MODE) begin : g_acc
    logic [7:0] s;
    always_ff @(posedge clk) if (rst) s <= 8'h9; else s <= s + q1;
    assign q = s ^ q0;
  end else begin : g_xor
    assign q = q0 ^ q1;
  end
endmodule
module Top(input logic clk, input logic rst, input logic [7:0] x, output logic [7:0] y);
  logic [7:0] m;
  Core c0(.clk, .rst, .a(x), .q(m));
  Core c1(.clk, .rst, .a(m), .q(y));
endmodule
