// Three leaves in a chain whose outputs are registers (no late output, no
// ready pass), so that state-in-ram, pages and state-in-ram-pp take all their
// target registers into rows; observers in each leaf (an accumulator of an
// event, a high-water mark) and in the top.
module Leaf(input logic clk, input logic rst, input logic [7:0] d, output logic [7:0] q);
  logic [7:0] a, b, c;
  always_ff @(posedge clk) begin
    a <= rst ? 8'd0 : d ^ (b * 8'd5);
    b <= rst ? 8'd0 : b + a + 8'd1;
    c <= rst ? 8'd0 : (a[0] ? c + d : c ^ b);
  end
  assign q = c;
  logic [15:0] foldsim_obs_acc__big;
  logic [7:0] foldsim_obs_max__a;
  always_ff @(posedge clk) begin
    foldsim_obs_acc__big <= foldsim_obs_acc__big + 16'(c[7] & ~d[0] & ~rst);
    if (a > foldsim_obs_max__a && !rst) foldsim_obs_max__a <= a;
  end
endmodule
module Top(input logic clk, input logic rst, input logic [7:0] x, output logic [7:0] y);
  logic [7:0] a, b;
  Leaf l0(.clk, .rst, .d(x), .q(a));
  Leaf l1(.clk, .rst, .d(a), .q(b));
  Leaf l2(.clk, .rst, .d(b), .q(y));
  logic [15:0] foldsim_obs_acc__odd;
  always_ff @(posedge clk) foldsim_obs_acc__odd <= foldsim_obs_acc__odd + 16'(y[0] & ~rst);
endmodule
