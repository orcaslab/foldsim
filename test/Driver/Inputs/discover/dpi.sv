// discover-dpi.test's design: a unit's combinational logic runs again at every
// combinational evaluation of its unit, DPI calls included, and the node count
// does not see what a call costs.
//  - DpiTop's own unit has Mealy outputs (m follows x in the same cycle): the
//    engine evaluates it again in the combinational phase.
//  - Dot (registered output, a few hundred nodes, below reuse_min) calls a C
//    function four times in an always @(*) block. Its calls are work of the
//    top's unit at every evaluation unless Dot is a unit of its own: by cost
//    it is cut.
//  - Mix is Dot without the calls (the same logic as plain arithmetic): too
//    small to be cut.
module Dot (
  input  logic        clk,
  input  logic        reset,
  input  logic [31:0] a,
  output logic [31:0] q
);
  import "DPI-C" function void fsim_dpi_mix(input int a, input int b, output int r);
  logic [31:0] s;
  int r [4];
  always @(*) begin
    for (int i = 0; i < 4; ++i) fsim_dpi_mix(s + 32'(i), i, r[i]);
  end
  always_ff @(posedge clk) begin
    s <= reset ? 32'h0 : a;
    q <= reset ? 32'h0 : r[0] ^ r[1] ^ r[2] ^ r[3];
  end
endmodule

module Mix (
  input  logic        clk,
  input  logic        reset,
  input  logic [31:0] a,
  output logic [31:0] q
);
  logic [31:0] s;
  logic [31:0] r [4];
  always @(*) begin
    for (int i = 0; i < 4; ++i) r[i] = (s + 32'(i)) * 32'd2654435761 + 32'(i);
  end
  always_ff @(posedge clk) begin
    s <= reset ? 32'h0 : a;
    q <= reset ? 32'h0 : r[0] ^ r[1] ^ r[2] ^ r[3];
  end
endmodule

module DpiTop (
  input  logic        clk,
  input  logic        reset,
  input  logic [31:0] x,
  output logic [31:0] dot,
  output logic [31:0] mix,
  output logic [7:0]  m
);
  Dot dot_u (.clk(clk), .reset(reset), .a(x), .q(dot));
  Mix mix_u (.clk(clk), .reset(reset), .a(x ^ 32'h5a5a), .q(mix));
  for (genvar i = 0; i < 8; ++i) begin : g_m
    assign m[i] = x[i] ^ dot[i] ^ mix[i];  // Mealy: x to m
  end
endmodule
