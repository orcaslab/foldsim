// Four units, each a valid bit and a three-bit tag delayed `L cycles (8 by
// default) in shift chains cleared by the reset and written on the enable,
// with no pipeline beside them: the valid's last element and the one before
// (`almost`: one from the end) and the tag's last are read, and a chain of
// three, which no L changes, beside them. The design a run-time chain depth
// is checked against. One input token: the reset, each unit's enable and
// the data; one output: {the tags, the valids, the almosts, the fixed
// chains' ends, 8'0}.
`ifndef L
`define L 8
`endif
module Unit(input logic clk, input logic rst, input logic en, input logic iv,
            input logic [2:0] tag, output logic ov, output logic [2:0] otag,
            output logic almost, output logic f);
  logic [`L - 1:0] v;
  logic [`L - 1:0][2:0] t;
  logic [2:0] w;
  always_ff @(posedge clk)
    if (rst) begin
      v <= '0;
      t <= '0;
      w <= '0;
    end else if (en) begin
      v <= {v[`L - 2:0], iv};
      t <= {t[`L - 2:0], tag};
      w <= {w[1:0], iv ^ tag[0]};
    end
  assign ov = v[`L - 1];
  assign otag = t[`L - 1];
  assign almost = v[`L - 2];
  assign f = w[2];
endmodule
module Top(input logic clk, input logic [20:0] i, output logic [31:0] o);
  logic rst;
  logic [3:0] en;
  logic [15:0] x;
  assign {rst, en, x} = i;
  logic [3:0] ov, almost, f;
  logic [11:0] otag;
  for (genvar k = 0; k < 4; k++) begin : g
    Unit u(.clk, .rst, .en(en[k]), .iv(x[k] ^ x[k + 4]), .tag(x[10:8] ^ 3'(k)),
           .ov(ov[k]), .otag(otag[3 * k +: 3]), .almost(almost[k]), .f(f[k]));
  end
  assign o = {otag, ov, almost, f, 8'd0};
endmodule
