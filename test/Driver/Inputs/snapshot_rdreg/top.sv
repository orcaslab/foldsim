// State restore (C10): a memory read through its address register (a dual-port RAM of depth 2, its read address
// registered: one bit), in a class, and 1-bit state of the top the model has not by name (a wire tied to a
// constant: the design's simulation keeps it as a variable that holds what is written to it). The memory's read register is found by its read port's structure (the registers its
// address is logic of), not by a width that the top's 1-bit state happens to have.
module DpRam(input logic clk, input logic we, input logic [0:0] wa, input logic [7:0] wd, input logic re,
             input logic [0:0] ra, output logic [7:0] rd);
  logic [7:0] ram [0:1];
  logic [0:0] raddr_r;
  always_ff @(posedge clk) begin
    if (we) ram[wa] <= wd;
    if (re) raddr_r <= ra;
  end
  assign rd = ram[raddr_r];
endmodule
module Cell(input logic clk, input logic rst, input logic [7:0] d, output logic [7:0] q);
  logic [0:0] wp, rp;
  logic [7:0] acc;
  logic [7:0] rd;
  always_ff @(posedge clk)
    if (rst) begin wp <= '0; rp <= '0; acc <= '0; end
    else begin
      wp <= wp + d[0];
      rp <= rp ^ d[1];
      acc <= acc + rd;
    end
  DpRam ram(.clk, .we(d[2]), .wa(wp), .wd(d ^ acc), .re(d[3]), .ra(rp), .rd(rd));
  assign q = acc ^ rd;
endmodule
`ifndef N
`define N 3
`endif
// The cells and the tied wire one level down, beside each other (the wire's scope is above the memories').
module Hub(input logic clk, input logic rst, input logic [7:0] x, output logic [7:0] y, output logic z);
  logic [7:0] c [0:`N];
  assign c[0] = x;
  for (genvar i = 0; i < `N; i++) begin : g_cell
    Cell u(.clk, .rst, .d(c[i]), .q(c[i + 1]));
  end
  logic busy_r;
  wire tied_busy;
  assign tied_busy = 1'b0;
  always_ff @(posedge clk)
    if (rst) busy_r <= 1'b0;
    else busy_r <= x[0] ^ busy_r;
  assign y = c[`N];
  assign z = busy_r | tied_busy;
endmodule
module Top(input logic clk, input logic rst, input logic [7:0] x, output logic [7:0] y, output logic z);
  Hub hub(.clk, .rst, .x, .y, .z);
endmodule
