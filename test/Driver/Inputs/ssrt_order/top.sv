// A run-time enable (E = 0, 1, 2) whose values need schedules of another
// order and length: a chain of three P stages, then (at E = 2 only) a chain
// of two R stages, then a chain of three Q stages. At E = 0 each P's output
// is a function of its input (a late output) and each Q's is its register;
// at E = 1 the other way round; at E = 2 both registered and each R late.
// Built on its own, each value's frame waits for its own late chain only;
// one schedule of the values united waits for every value's chains.
`ifndef E
`define E 0
`endif
module P(input logic clk, input logic rst, input logic [7:0] d, output logic [7:0] q);
  logic [7:0] r;
  always_ff @(posedge clk) if (rst) r <= 8'h3; else r <= r + d;
  if (`E == 0) begin : g_late
    assign q = d ^ r;
  end else begin : g_reg
    assign q = r;
  end
endmodule
module Q(input logic clk, input logic rst, input logic [7:0] d, output logic [7:0] q);
  logic [7:0] r;
  always_ff @(posedge clk) if (rst) r <= 8'h11; else r <= (r << 1) ^ d;
  if (`E == 1) begin : g_late
    assign q = d + r;
  end else begin : g_reg
    assign q = r;
  end
endmodule
module R(input logic clk, input logic rst, input logic [7:0] d, output logic [7:0] q);
  logic [7:0] r;
  always_ff @(posedge clk) if (rst) r <= 8'h7; else r <= r - d;
  assign q = d + r;
endmodule
module Top(input logic clk, input logic rst, input logic [7:0] x, output logic [7:0] y);
  logic [7:0] p [4];
  logic [7:0] q [4];
  assign p[0] = x;
  for (genvar i = 0; i < 3; i++) begin : g_p
    P st(.clk, .rst, .d(p[i]), .q(p[i + 1]));
  end
  if (`E == 2) begin : g_r
    logic [7:0] s [3];
    assign s[0] = p[3];
    for (genvar i = 0; i < 2; i++) begin : g_st
      R st(.clk, .rst, .d(s[i]), .q(s[i + 1]));
    end
    assign q[0] = s[2];
  end else begin : g_wire
    assign q[0] = p[3];
  end
  for (genvar i = 0; i < 3; i++) begin : g_q
    Q st(.clk, .rst, .d(q[i]), .q(q[i + 1]));
  end
  assign y = q[3];
endmodule
