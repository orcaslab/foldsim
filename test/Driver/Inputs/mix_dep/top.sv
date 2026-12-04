// Two sizes, one's logic depending on the other. Each of the two Walk units steps
// a pointer through `A * `B places (its wrap and its bits follow both: no
// function of A alone or of B alone), and each of the two Hold units steps
// one through `B places (B alone). y mixes the walks, z the holds.
`ifndef A
`define A 3
`endif
`ifndef B
`define B 4
`endif
module Walk #(parameter int P = `A * `B, localparam int W = $clog2(P + 1))
  (input logic clk, input logic [7:0] x, input logic [7:0] d, output logic [7:0] q);
  logic [W - 1:0] p;
  logic [7:0] r;
  wire rst = x[7:3] == 5'b11111;
  always_ff @(posedge clk) begin
    if (rst) begin
      p <= '0; r <= '0;
    end else begin
      if (d[0] | d[3]) p <= p == W'(P) ? '0 : p + 1'b1;
      r <= d + 8'(p);
    end
  end
  assign q = r ^ {8{p == W'(`A)}};
endmodule
module Hold #(parameter int B = `B, localparam int W = $clog2(B + 1))
  (input logic clk, input logic [7:0] x, input logic [7:0] d, output logic [7:0] q);
  logic [W - 1:0] p;
  logic [7:0] r;
  wire rst = x[7:3] == 5'b11111;
  always_ff @(posedge clk) begin
    if (rst) begin
      p <= '0; r <= '0;
    end else begin
      if (d[1] | d[5]) p <= p == W'(B) ? '0 : p + 1'b1;
      r <= d ^ 8'(p);
    end
  end
  assign q = d + r;
endmodule
module Top(input logic clk, input logic [7:0] x, output logic [7:0] y,
           output logic [7:0] z);
  logic [7:0] w [3], h [3];
  assign w[0] = x;
  assign h[0] = x;
  for (genvar i = 0; i < 2; i++) begin : g
    Walk u(.clk, .x, .d(w[i]), .q(w[i + 1]));
    Hold v(.clk, .x, .d(h[i] ^ w[i + 1]), .q(h[i + 1]));
  end
  assign y = w[2];
  assign z = h[2];
endmodule
