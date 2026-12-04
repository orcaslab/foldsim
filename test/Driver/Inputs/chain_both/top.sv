// Four units, each a data pipeline of `L stages (8 by default) gated by a
// valid chain with a reset, and a three-bit tag delayed in a chain of as
// many stages beside it, reset to 3'b101: the data's latency and the
// chains' follow L together. One input token: the reset, each unit's enable
// and the data; one output: {the tags, the valids, a sum of the data}.
`ifndef L
`define L 8
`endif
module Unit(input logic clk, input logic rst, input logic en, input logic iv,
            input logic [2:0] tag, input logic [15:0] a, input logic [15:0] b,
            output logic ov, output logic [2:0] otag, output logic [15:0] p);
  logic [`L - 1:0] v;
  logic [`L - 1:0][2:0] t;
  logic [15:0] s [`L];
  always_ff @(posedge clk)
    if (rst) begin
      v <= '0;
      t <= {`L{3'b101}};
    end else if (en) begin
      v <= {v[`L - 2:0], iv};
      t <= {t[`L - 2:0], tag};
    end
  always_ff @(posedge clk) if (en && iv) s[0] <= 16'(a * b + (a >> 3));
  for (genvar i = 1; i < `L; i++) begin : st
    always_ff @(posedge clk) if (en && v[i - 1]) s[i] <= s[i - 1];
  end
  assign ov = v[`L - 1];
  assign otag = t[`L - 1];
  assign p = s[`L - 1];
endmodule
module Top(input logic clk, input logic [20:0] i, output logic [31:0] o);
  logic rst;
  logic [3:0] en;
  logic [15:0] x;
  assign {rst, en, x} = i;
  logic [15:0] p [4];
  logic [3:0] ov;
  logic [11:0] otag;
  for (genvar k = 0; k < 4; k++) begin : g
    Unit u(.clk, .rst, .en(en[k]), .iv(x[k] ^ x[k + 4]), .tag(x[10:8] ^ 3'(k)),
           .a(x + 16'(k)), .b(x ^ 16'(k * 77 + 5)),
           .ov(ov[k]), .otag(otag[3 * k +: 3]), .p(p[k]));
  end
  logic [15:0] r;
  always_ff @(posedge clk) r <= (p[0] ^ p[1]) + (p[2] ^ p[3]);
  assign o = {otag, ov, r};
endmodule
