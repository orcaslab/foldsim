// Registers that share a name (the elements of an unpacked array keep the
// array's name) beside observers: in the leaves (many instances, kept in a
// store) and in the top (one instance, kept in flops). A row's fields are
// found by name; the other registers' names are not unique and are not used.
module Leaf(input logic clk, input logic rst, input logic [7:0] d, output logic [7:0] q);
  logic [7:0] m [0:2];
  always_ff @(posedge clk) begin
    m[0] <= rst ? 8'd0 : d ^ m[2];
    m[1] <= rst ? 8'd0 : m[1] + m[0] + 8'd1;
    m[2] <= rst ? 8'd0 : (m[0][0] ? m[2] + d : m[2] ^ m[1]);
  end
  assign q = m[2];
  logic [15:0] foldsim_obs_acc__big;
  logic [7:0] foldsim_obs_max__a;
  always_ff @(posedge clk) begin
    foldsim_obs_acc__big <= foldsim_obs_acc__big + 16'(m[2][7] & ~d[0] & ~rst);
    if (m[0] > foldsim_obs_max__a && !rst) foldsim_obs_max__a <= m[0];
  end
endmodule
module Top(input logic clk, input logic rst, input logic [7:0] x, output logic [7:0] y);
  logic [7:0] a, b, c;
  logic [7:0] t [0:1];
  Leaf l0(.clk, .rst, .d(x), .q(a));
  Leaf l1(.clk, .rst, .d(a), .q(b));
  Leaf l2(.clk, .rst, .d(b ^ t[1]), .q(c));
  always_ff @(posedge clk) begin
    t[0] <= rst ? 8'd0 : c + t[1];
    t[1] <= rst ? 8'd0 : t[0] ^ x;
  end
  assign y = c ^ t[0];
  logic [15:0] foldsim_obs_acc__odd;
  always_ff @(posedge clk) foldsim_obs_acc__odd <= foldsim_obs_acc__odd + 16'(y[0] & ~rst);
endmodule
