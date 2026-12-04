// A lead and its workers (LEADC = 0, 1; `N workers, a count). The lead
// turns the input into a command for every worker; each worker answers
// with a result; the lead folds the answers into its state and gives y.
// At LEADC = 1 the lead's command is logic of this cycle's input word and
// each worker's answer is logic of this cycle's command (a same-cycle
// chain lead -> worker -> lead's collect); at LEADC = 0 the lead's command
// is its register, and the worker's answer its register: the mode removes
// the lead's chain.
`ifndef LEADC
`define LEADC 1
`endif
`ifndef N
`define N 4
`endif
`ifndef W
`define W 16
`endif
module Lead(input logic clk, input logic rst, input logic [`W - 1:0] xw, input logic [`W - 1:0] ans,
            output logic [`W - 1:0] cmd, output logic [`W - 1:0] res);
  logic [`W - 1:0] st, cr;
  wire [`W - 1:0] c = (xw + st) ^ {st[`W - 4:0], st[`W - 1:`W - 3]};
  always_ff @(posedge clk) if (rst) begin st <= `W'h9; cr <= '0; end else begin st <= st + ans; cr <= c; end
  if (`LEADC == 1) begin : g_thru
    assign cmd = c;
  end else begin : g_reg
    assign cmd = cr;
  end
  assign res = st ^ cr;
endmodule
module Worker(input logic clk, input logic rst, input logic [7:0] id, input logic [`W - 1:0] cmd,
              output logic [`W - 1:0] ans);
  logic [`W - 1:0] r;
  wire [`W - 1:0] f = (cmd ^ r) + `W'(id * 8'd37 + 8'd11);
  always_ff @(posedge clk) if (rst) r <= `W'h21; else r <= f - {r[`W - 6:0], r[`W - 1:`W - 5]};
  if (`LEADC == 1) begin : g_thru
    assign ans = f;
  end else begin : g_reg
    assign ans = r;
  end
endmodule
module Top(input logic clk, input logic rst, input logic [7:0] x, output logic [7:0] y);
  logic [`W - 1:0] xin, cmd, res;
  logic [`W - 1:0] ans [`N];
  logic [`W - 1:0] sum;
  always_ff @(posedge clk) if (rst) xin <= '0; else xin <= {xin[`W - 9:0], x} ^ `W'(xin >> 3);
  always_comb begin
    sum = '0;
    for (int i = 0; i < `N; i++) sum ^= ans[i];
  end
  Lead ld(.clk, .rst, .xw(xin), .ans(sum), .cmd, .res);
  for (genvar i = 0; i < `N; i++) begin : g_w
    Worker w(.clk, .rst, .id(8'(i)), .cmd, .ans(ans[i]));
  end
  assign y = res[7:0] ^ res[`W - 1:`W - 8];
endmodule
