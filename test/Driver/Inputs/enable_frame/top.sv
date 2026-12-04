// A parameter that flips a generate condition (MID = 0, 1) whose value's
// instances lengthen the frame: with MID, a chain of six Mid stages, each
// reading the one before through its logic (a late output), sits between a
// producer and a consumer; without, the top's own logic connects them. In
// one simulator for both values the frame holds the Mid instances'
// positions; at MID = 0 the positions that evaluate only them are left out.
`ifndef MID
`define MID 1
`endif
module Prod(input logic clk, input logic rst, input logic [7:0] x, output logic [7:0] q);
  logic [7:0] acc;
  always_ff @(posedge clk) if (rst) acc <= 0; else acc <= acc + x;
  assign q = acc ^ x;
endmodule
module Mid(input logic clk, input logic rst, input logic [7:0] d, output logic [7:0] q);
  logic [7:0] r;
  always_ff @(posedge clk) if (rst) r <= 8'h1; else r <= r + d;
  assign q = d + r;
endmodule
module Cons(input logic clk, input logic rst, input logic [7:0] d, output logic [7:0] y);
  logic [7:0] r;
  always_ff @(posedge clk) if (rst) r <= 8'h5; else r <= r ^ d;
  assign y = r;
endmodule
module Top(input logic clk, input logic rst, input logic [7:0] x, output logic [7:0] y);
  logic [7:0] p, m;
  Prod pr(.clk, .rst, .x, .q(p));
  if (`MID) begin : g_mid
    logic [7:0] s [7];
    assign s[0] = p;
    for (genvar i = 0; i < 6; i++) begin : g_st
      Mid st(.clk, .rst, .d(s[i]), .q(s[i + 1]));
    end
    assign m = s[6];
  end else begin : g_wire
    assign m = p + 8'd3;
  end
  Cons c(.clk, .rst, .d(m), .y);
endmodule
