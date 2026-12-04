// chain_gated with every other valid cleared on a kill: a valid chain a
// gated pipeline is folded with, but no shift chain (its stages' updates
// differ), so its depth cannot follow a run-time latency (refused).
`ifndef L
`define L 8
`endif
module Unit(input logic clk, input logic rst, input logic en, input logic kill, input logic iv, input logic [15:0] a,
            input logic [15:0] b, output logic ov, output logic [15:0] p);
  logic [`L - 1:0] v;
  logic [15:0] s [`L];
  always_ff @(posedge clk)
    if (rst) v <= '0;
    else if (en) begin
      if (kill) v <= {v[`L - 2:0], iv} & {(`L + 1) / 2{2'b01}};
      else v <= {v[`L - 2:0], iv};
    end
  always_ff @(posedge clk) if (en && iv) s[0] <= 16'(a * b + (a >> 3));
  for (genvar i = 1; i < `L; i++) begin : st
    always_ff @(posedge clk) if (en && v[i - 1]) s[i] <= s[i - 1];
  end
  assign ov = v[`L - 1];
  assign p = s[`L - 1];
endmodule
module Top(input logic clk, input logic [20:0] i, output logic [31:0] o);
  logic rst;
  logic [3:0] en;
  logic [15:0] x;
  assign {rst, en, x} = i;
  logic [15:0] p [4];
  logic [3:0] ov;
  for (genvar k = 0; k < 4; k++) begin : g
    Unit u(.clk, .rst, .en(en[k]), .kill(x[12]), .iv(x[k] ^ x[k + 4]), .a(x + 16'(k)), .b(x ^ 16'(k * 77 + 5)),
           .ov(ov[k]), .p(p[k]));
  end
  logic [15:0] r;
  always_ff @(posedge clk) r <= (p[0] ^ p[1]) + (p[2] ^ p[3]);
  assign o = {12'd0, ov, r};
endmodule
