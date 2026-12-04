// Four queues of `DEPTH entries, any number from 3 (6 by default): each
// pointer wraps by an explicit compare against DEPTH - 1, the occupancy
// counter is compared against DEPTH. The design a run-time size is checked
// against, as Inputs/size_fifo; here the pointers' bits change only where
// $clog2(DEPTH) does, and the memory's rows are not a power of two.
`ifndef DEPTH
`define DEPTH 6
`endif
module Queue #(parameter int DEPTH = `DEPTH, localparam int AW = $clog2(DEPTH))
  (input logic clk, input logic rst, input logic push, input logic pop,
   input logic [7:0] din, output logic [7:0] dout, output logic full,
   output logic empty);
  logic [7:0] mem [DEPTH];
  logic [AW - 1:0] wp, rp;
  logic [AW:0] cnt;
  wire do_push = push && !full, do_pop = pop && !empty;
  assign full = cnt == (AW + 1)'(DEPTH);
  assign empty = cnt == '0;
  // (A generate threshold: a queue of fewer than 3 entries passes its input
  // on while it is empty. It is other logic than the queue of 3 on.)
  if (DEPTH < 3) begin : few
    assign dout = empty ? din : mem[rp];
  end else begin : many
    assign dout = empty ? '0 : mem[rp];
  end
  always_ff @(posedge clk) begin
    if (do_push) mem[wp] <= din;
    if (rst) begin
      wp <= '0; rp <= '0; cnt <= '0;
    end else begin
      if (do_push) wp <= wp == AW'(DEPTH - 1) ? '0 : wp + 1'b1;
      if (do_pop) rp <= rp == AW'(DEPTH - 1) ? '0 : rp + 1'b1;
      cnt <= cnt + (AW + 1)'(do_push) - (AW + 1)'(do_pop);
    end
  end
endmodule
module Top(input logic clk, input logic [15:0] x, output logic [15:0] y);
  logic [7:0] d [4];
  logic [3:0] f, e;
  logic [5:0] phase;
  always_ff @(posedge clk) phase <= x[15] ? '0 : phase + 1'b1;
  for (genvar i = 0; i < 4; i++) begin : g
    Queue u(.clk, .rst(x[15]), .push(x[8 + i] | (x[12] & !phase[5])),
            .pop(x[(i + 2) % 4 + 8] & (x[13] | phase[5])),
            .din(x[7:0] + 8'(i)), .dout(d[i]), .full(f[i]), .empty(e[i]));
  end
  logic [15:0] r;
  always_ff @(posedge clk) r <= {f, e, (d[0] ^ d[1]) + (d[2] ^ d[3])};
  assign y = r;
endmodule
