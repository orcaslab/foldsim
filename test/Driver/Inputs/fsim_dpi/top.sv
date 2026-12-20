// fsim-dpi.test's design: one C function imported in the scope of two
// modules, each import its own declaration (the import names each scope's
// with a symbol of its own and the C name), and an instance of each module
// (Lane in two parameter sets) inlined into one unit when discovery is off.
module Lane #(parameter int K = 1) (
  input  logic        clk,
  input  logic        reset,
  input  logic [31:0] a,
  output logic [31:0] q
);
  import "DPI-C" function void fsim_dpi_mix(input int a, input int b, output int r);
  int r;
  always @(*) begin
    fsim_dpi_mix(a, K, r);
  end
  always_ff @(posedge clk) q <= reset ? 32'(K) : r;
endmodule

module Acc (
  input  logic        clk,
  input  logic        reset,
  input  logic [31:0] a,
  input  logic [31:0] b,
  output logic [31:0] q
);
  import "DPI-C" function void fsim_dpi_mix(input int a, input int b, output int r);
  int r;
  always @(*) begin
    fsim_dpi_mix(a, b, r);
  end
  always_ff @(posedge clk) q <= reset ? 32'h55 : q ^ r;
endmodule

module Top (
  input  logic        clk,
  input  logic        reset,
  input  logic [31:0] x,
  output logic [31:0] y0,
  output logic [31:0] y1,
  output logic [31:0] z
);
  Lane #(.K(3)) l0 (.clk(clk), .reset(reset), .a(x), .q(y0));
  Lane #(.K(7)) l1 (.clk(clk), .reset(reset), .a(y0), .q(y1));
  Acc acc (.clk(clk), .reset(reset), .a(y0), .b(y1), .q(z));
endmodule
