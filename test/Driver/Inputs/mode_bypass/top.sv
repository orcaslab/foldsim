// An accelerator pipeline with a bypassable slow stage (BYP = 0, 1): a
// producer, then a stage of `S filter units in one same-cycle chain (each
// reading the one before through its logic, a late output), then a
// consumer. At BYP = 1 the stage is not there (a generate flip: the top's
// own wire connects producer and consumer). The mode removes INSTANCES:
// the one schedule leaves the positions that evaluate only them out at
// BYP = 1 (the run-time enable's frame), so each mode already runs at its
// own frame without a schedule of its own.
`ifndef BYP
`define BYP 0
`endif
`ifndef S
`define S 6
`endif
`ifndef W
`define W 16
`endif
module Prod(input logic clk, input logic rst, input logic [7:0] x, output logic [`W - 1:0] q);
  logic [`W - 1:0] acc;
  always_ff @(posedge clk) if (rst) acc <= '0; else acc <= {acc[`W - 9:0], x} ^ `W'(acc >> 3);
  assign q = acc;
endmodule
module Filt(input logic clk, input logic rst, input logic [`W - 1:0] d, output logic [`W - 1:0] q);
  logic [`W - 1:0] r;
  wire [`W - 1:0] f = (d + r) ^ {r[`W - 4:0], r[`W - 1:`W - 3]};
  always_ff @(posedge clk) if (rst) r <= `W'h1; else r <= f + `W'd5;
  assign q = f;
endmodule
module Cons(input logic clk, input logic rst, input logic [`W - 1:0] d, output logic [7:0] y);
  logic [`W - 1:0] r;
  always_ff @(posedge clk) if (rst) r <= `W'h5; else r <= r ^ d;
  assign y = r[7:0] ^ r[`W - 1:`W - 8];
endmodule
module Top(input logic clk, input logic rst, input logic [7:0] x, output logic [7:0] y);
  logic [`W - 1:0] p, m;
  Prod pr(.clk, .rst, .x, .q(p));
  if (`BYP == 0) begin : g_stage
    logic [`W - 1:0] s [`S + 1];
    assign s[0] = p;
    for (genvar i = 0; i < `S; i++) begin : g_st
      Filt st(.clk, .rst, .d(s[i]), .q(s[i + 1]));
    end
    assign m = s[`S];
  end else begin : g_wire
    assign m = p;
  end
  Cons c(.clk, .rst, .d(m), .y);
endmodule
