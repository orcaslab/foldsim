// State snapshot (C10-D) of the fold's `shared` store form: a register of a class folded in rings that no
// instance writes, one register for all of them. Leaf's k is written only under its input en, which every
// instance ties to 0: the design's k holds what it starts with. The front end keeps en a port of the model
// (k <= en ? d : k); static-snapshot-shared.test edits the cut models so that k holds itself (what en = 0 at
// every instance makes it), as no design through the front end has it (one that never writes a register is
// made a constant there). With PRESET, k starts at 8'h5a (Verilator honours it): the simulator's k must be
// that value, not 0.
module Leaf(input logic clk, input logic en, input logic [7:0] d, output logic [7:0] q);
`ifdef PRESET
  logic [7:0] k = 8'h5a;  // (its initial value: a preset of the models' k, which k then holds for ever)
`else
  logic [7:0] k;
`endif
  logic [7:0] r;
  always_ff @(posedge clk) begin
    if (en) k <= d;
    r <= d ^ k ^ {r[6:0], r[7]};
  end
  assign q = r;
endmodule
module Top(input logic clk, input logic [7:0] x, output logic [7:0] y);
  logic [7:0] c [5];
  assign c[0] = x;
  for (genvar i = 0; i < 4; i++) begin : g
    Leaf l(.clk, .en(1'b0), .d(c[i]), .q(c[i + 1]));
  end
  assign y = c[4];
endmodule
