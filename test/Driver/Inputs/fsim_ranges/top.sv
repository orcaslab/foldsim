// fsim-ranges.test: unpacked array ports in every way a range is written:
// the size form ([N]: ascending), parameter expressions either way, a package
// constant, negative bounds, an array typedef, a non-ANSI port and an escaped
// name.
typedef logic [7:0] row_t [5:2];

module Top #(parameter int M = 4, parameter bit UP = 1) (
  input  logic [7:0] a [M],
  input  logic [7:0] b [0:M-1],
  input  logic [7:0] c [M-1:0],
  input  logic [7:0] d [fsim_ranges_pkg::N],
  input  logic [7:0] e [-1:1],
  input  logic [7:0] f [UP ? 0 : 2 : UP ? 2 : 0],
  input  row_t       g,
  input  logic [7:0] \h.x [1:0] ,
  output logic [7:0] o
);
  Leaf u (.i(a[0]), .o(o));
endmodule

module Leaf (i, o);
  input  logic [7:0] i;
  output logic [7:0] o;
  logic [7:0] r [0:1];
  assign r[0] = i;
  assign r[1] = r[0];
  assign o = r[1];
endmodule
