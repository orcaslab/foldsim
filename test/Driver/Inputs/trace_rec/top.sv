// Leaves in a chain, each with two trace records marked in the RTL (the
// record's valid: foldsim_kind = "trace", the event's label its name; a
// field: foldsim_kind = "field:<record>"): `ev` (a 32-bit and a 70-bit field:
// two payload words) and `st` (5 bits), and one record in the top. The
// target reads none of them.
`ifndef N
`define N 5
`endif
module Leaf(input logic clk, input logic rst, input logic [7:0] seed, input logic [7:0] d,
            output logic [7:0] q);
  logic [31:0] pc;
  logic [69:0] acc;
  always_ff @(posedge clk) begin
    pc <= rst ? 32'(seed) : pc + 32'(d[1:0]) + 32'd1;
    acc <= rst ? 70'(seed) : {acc[68:0], acc[69] ^ acc[3] ^ d[0]} + 70'(d);
  end
  assign q = d + pc[7:0] + seed;
  (* foldsim_event = "ev", foldsim_kind = "trace" *) logic ev_v;
  assign ev_v = ~rst & (pc[1:0] == 2'd0 | d[7]);
  (* foldsim_event = "pc", foldsim_kind = "field:ev" *) logic [31:0] ev_pc;
  assign ev_pc = pc;
  (* foldsim_event = "acc", foldsim_kind = "field:ev" *) logic [69:0] ev_acc;
  assign ev_acc = acc;
  (* foldsim_event = "st", foldsim_kind = "trace" *) logic st_v;
  assign st_v = ~rst & acc[2] & ~acc[5];
  (* foldsim_event = "low", foldsim_kind = "field:st" *) logic [4:0] st_low;
  assign st_low = {q[2:0], d[1:0]};
endmodule
module Top(input logic clk, input logic rst, input logic [7:0] x, output logic [7:0] y);
  logic [7:0] link [`N + 1];
  assign link[0] = x;
  for (genvar i = 0; i < `N; i++) begin : g
    Leaf l(.clk, .rst, .seed(8'(3 * i + 1)), .d(link[i]), .q(link[i + 1]));
  end
  logic [7:0] last;
  always_ff @(posedge clk) last <= rst ? 8'd0 : link[`N];
  assign y = last;
  (* foldsim_event = "out", foldsim_kind = "trace" *) logic out_v;
  assign out_v = ~rst & (last[3:0] == 4'd9);
  (* foldsim_event = "y", foldsim_kind = "field:out" *) logic [7:0] out_y;
  assign out_y = last;
  (* foldsim_event = "x", foldsim_kind = "field:out" *) logic [7:0] out_x;
  assign out_x = x;
endmodule
