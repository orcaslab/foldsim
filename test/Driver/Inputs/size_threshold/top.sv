// Four queues of `DEPTH entries (4 by default, any number from 1), each
// pointer wrapping by a compare against DEPTH - 1, the occupancy compared
// against DEPTH: Inputs/size_queue with two thresholds of the kind a design
// takes on a size. By default a generate branch that changes only at depth
// 1 (a queue of one entry is its entry alone, without a memory or
// pointers). With REGS_BELOW=<k>, the storage style instead: up to k entries
// are registers, each written where the write pointer is (the style a
// designer picks for a small queue), past k a memory.
`ifndef DEPTH
`define DEPTH 4
`endif
module Queue #(parameter int DEPTH = `DEPTH,
               localparam int AW = DEPTH > 1 ? $clog2(DEPTH) : 1)
  (input logic clk, input logic rst, input logic push, input logic pop,
   input logic [7:0] din, output logic [7:0] dout, output logic full,
   output logic empty);
  logic [AW - 1:0] wp, rp;
  logic [AW:0] cnt;
  wire do_push = push && !full, do_pop = pop && !empty;
  assign full = cnt == (AW + 1)'(DEPTH);
  assign empty = cnt == '0;
`ifdef REGS_BELOW
  if (DEPTH <= `REGS_BELOW) begin : regs
    logic [7:0] r [DEPTH];
    always_ff @(posedge clk)
      for (int i = 0; i < DEPTH; i++)
        if (do_push && wp == AW'(i)) r[i] <= din;
    assign dout = empty ? '0 : r[rp];
  end else begin : ram
    logic [7:0] mem [DEPTH];
    always_ff @(posedge clk) if (do_push) mem[wp] <= din;
    assign dout = empty ? '0 : mem[rp];
  end
`else
  if (DEPTH == 1) begin : one
    logic [7:0] r;
    always_ff @(posedge clk) if (do_push) r <= din;
    assign dout = empty ? '0 : r;
  end else begin : many
    logic [7:0] mem [DEPTH];
    always_ff @(posedge clk) if (do_push) mem[wp] <= din;
    assign dout = empty ? '0 : mem[rp];
  end
`endif
  always_ff @(posedge clk) begin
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
