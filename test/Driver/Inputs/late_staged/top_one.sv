// Four leaves in a chain (leaf.sv) and, in the top, registers whose next
// values are deep logic over the last leaf's late output: the top's model is
// a class of one instance that stage-levels stages too. Its input (a link
// read forwarded from the leaf's write) is right at its read alone.
module Top(input logic clk, input logic [7:0] x, output logic [7:0] y);
  logic [7:0] v [4];
  Leaf l0(.clk, .d(x), .e(x ^ 8'h5a), .q(v[0]));
  for (genvar i = 1; i < 4; i++) begin : g
    Leaf l(.clk, .d(v[i - 1]), .e(v[i - 1] ^ x), .q(v[i]));
  end
  logic [7:0] s, t;
  always_ff @(posedge clk) begin
    s <= ((s * 8'd13) + (v[3] * 8'd29)) ^ ((t * 8'd7) + v[3]);
    t <= t + (v[3] * 8'd3);
  end
  assign y = v[3] ^ s;
endmodule
