// A parameter (ALT = 0, 1) that picks a unit's body, the two bodies holding
// state of the same names: a counter `wptr` alike at both, a register `acc`
// each value computes otherwise (at ALT = 1 an output of its own, read
// directly), an array register `hist`, and a memory `mem` written at the
// counter, its data another at each value, read back one entry behind once
// written since the reset; a register `tag` 5 bits wide at ALT = 0 and 8 at
// ALT = 1. ALT = 1 has a register `extra` of its own. Four
// instances of the unit folded on one copy; an accumulator the same at both.
`ifndef ALT
`define ALT 1
`endif
module Unit(input logic clk, input logic rst, input logic [7:0] x, output logic [7:0] q);
  logic [3:0] wptr;
  logic [4:0] cnt;
  logic [7:0] acc;
  logic [7:0] hist [4];
  logic [7:0] mem [16];
  logic [(`ALT == 0 ? 5 : 8) - 1:0] tag;
  always_ff @(posedge clk) if (rst) tag <= 1; else tag <= tag + $bits(tag)'(x) + 1'b1;
  wire [7:0] back = cnt != 0 ? mem[4'(wptr - 4'd1)] : 8'h0;
  always_ff @(posedge clk)
    if (rst) begin wptr <= 0; cnt <= 0; end
    else begin wptr <= wptr + 4'd1; if (cnt != 5'd16) cnt <= cnt + 5'd1; end
  always_ff @(posedge clk)
    if (rst) for (int i = 0; i < 4; i++) hist[i] <= 8'(i);
    else begin hist[0] <= x; for (int i = 1; i < 4; i++) hist[i] <= hist[i - 1]; end
  if (`ALT == 0) begin : g_a
    always_ff @(posedge clk) if (rst) acc <= 8'h3; else acc <= acc + x;
    always_ff @(posedge clk) if (!rst) mem[wptr] <= x + acc;
    assign q = back ^ hist[3] ^ acc ^ 8'(tag);
  end else begin : g_b
    logic [7:0] extra;
    always_ff @(posedge clk) if (rst) acc <= 8'h3; else acc <= acc ^ (x + hist[1]);
    always_ff @(posedge clk) if (rst) extra <= 0; else extra <= extra + back;
    always_ff @(posedge clk) if (!rst) mem[wptr] <= x ^ hist[0] ^ extra;
    assign q = acc + back - hist[2] + tag;
  end
endmodule
module Acc(input logic clk, input logic rst, input logic [7:0] d, output logic [7:0] y);
  logic [7:0] s;
  always_ff @(posedge clk) if (rst) s <= 0; else s <= {s[6:0], s[7]} + d;
  assign y = s;
endmodule
module Top(input logic clk, input logic rst, input logic [7:0] x, output logic [7:0] y);
  logic [7:0] q [4];
  for (genvar i = 0; i < 4; i++) begin : g
    Unit u(.clk, .rst, .x(x + 8'(i * 7)), .q(q[i]));
  end
  Acc acc(.clk, .rst, .d(q[0] ^ q[1] ^ q[2] ^ q[3]), .y);
endmodule
