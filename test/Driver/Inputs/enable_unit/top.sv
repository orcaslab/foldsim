// A parameter (ALG = 0, 1, 2) that picks a unit's body: four instances of a
// unit folded on one copy, whose body is another at ALG = 0 and 1 (a
// generate branch inside it), and at ALG = 2 a unit of another module with a
// port more, which the top reads. An accumulator the same at every value.
`ifndef ALG
`define ALG 0
`endif
module Unit(input logic clk, input logic rst, input logic [7:0] a, input logic [7:0] b,
            output logic [7:0] q);
  logic [7:0] r;
  if (`ALG == 0) begin : g_add
    wire [7:0] k_add = 8'h3;
    always_ff @(posedge clk) if (rst) r <= 0; else r <= a + b + k_add;
    assign q = r;
  end else begin : g_xor
    logic [7:0] s;
    // (the same constant as the other branch's, under another name; a net
    // kept with an attribute, a wire of the import that holds its cone)
    wire [7:0] k_xor = 8'h3;
    (* use_dsp = "yes" *) logic [7:0] m;
    assign m = s * b;
    always_ff @(posedge clk) if (rst) begin r <= 8'h11; s <= 0; end else begin r <= a ^ m ^ s ^ k_xor; s <= r; end
    assign q = r + s;
  end
endmodule
module UnitW(input logic clk, input logic rst, input logic [7:0] a, input logic [7:0] b,
             output logic [7:0] q, output logic [7:0] aux);
  logic [7:0] r;
  always_ff @(posedge clk) if (rst) r <= 1; else r <= (a | 8'h1) * r;
  assign q = r ^ b;
  assign aux = r - a;
endmodule
module Acc(input logic clk, input logic rst, input logic [7:0] d, output logic [7:0] y);
  logic [7:0] s;
  always_ff @(posedge clk) if (rst) s <= 0; else s <= {s[6:0], s[7]} + d;
  assign y = s;
endmodule
module Top(input logic clk, input logic rst, input logic [7:0] x, output logic [7:0] y);
  logic [7:0] q [4];
  logic [7:0] w [5];
  assign w[0] = x;
  for (genvar i = 0; i < 4; i++) begin : g
    if (`ALG == 2) begin : g_w
      UnitW u(.clk, .rst, .a(w[i]), .b(x + 8'(i)), .q(q[i]), .aux(w[i + 1]));
    end else begin : g_n
      Unit u(.clk, .rst, .a(w[i]), .b(x + 8'(i)), .q(q[i]));
      assign w[i + 1] = q[i] + w[i];
    end
  end
  Acc acc(.clk, .rst, .d(q[0] ^ q[1] ^ q[2] ^ q[3] ^ w[4]), .y);
endmodule
