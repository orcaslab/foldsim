// State snapshot (C10): a class with inner hierarchy, a generate array, a small RAM, a packed struct, registers
// with and without a reset; state of the top outside the class. N instances (default 4).
module Acc #(parameter W = 8)(input logic clk, input logic rst, input logic [W-1:0] d, output logic [W-1:0] s);
  logic [W-1:0] sum;
  always_ff @(posedge clk) if (rst) sum <= '0; else sum <= sum + d;
  assign s = sum;
endmodule
// Memories read through a register: one that holds the data (read first, under an enable), one that holds the
// address (the data follows a write to it).
module RamData(input logic clk, input logic we, input logic re, input logic [1:0] wa, input logic [1:0] ra,
               input logic [7:0] wd, output logic [7:0] rd);
  logic [7:0] mem [0:3];
  logic [7:0] rd_r;
  always_ff @(posedge clk) begin
    if (we) mem[wa] <= wd;
    if (re) rd_r <= mem[ra];
  end
  assign rd = rd_r;
endmodule
module RamAddr(input logic clk, input logic we, input logic [2:0] wa, input logic [2:0] ra,
               input logic [7:0] wd, output logic [7:0] rd);
  logic [7:0] mem [0:7];
  logic [2:0] ra_r;
  always_ff @(posedge clk) begin
    if (we) mem[wa] <= wd;
    ra_r <= ra;
  end
  assign rd = mem[ra_r];
endmodule
module Cell(input logic clk, input logic rst, input logic [7:0] d, input logic we, output logic [7:0] q);
  logic [7:0] r;                       // no reset
  logic [7:0] ram [0:7];               // a small memory
  logic [2:0] wp, rp;
  logic [7:0] acc_s [2];
  typedef struct packed { logic [3:0] hi; logic [3:0] lo; } pair_t;
  pair_t pr;
  always_ff @(posedge clk) begin
    r <= d ^ acc_s[0];
    if (rst) begin wp <= '0; rp <= '0; pr <= '0; end
    else begin
      if (we) begin ram[wp] <= d + r; wp <= wp + 3'd1; end
      rp <= rp + 3'd1;
      pr.hi <= pr.lo + d[3:0]; pr.lo <= pr.hi ^ d[7:4];
    end
  end
  logic [7:0] rd_d, rd_a;
  RamData rdat(.clk, .we(we), .re(d[0]), .wa(wp[1:0]), .ra(rp[1:0]), .wd(d ^ r), .rd(rd_d));
  RamAddr radr(.clk, .we(we ^ d[1]), .wa(wp), .ra(rp ^ d[2:0]), .wd(d + 8'd7), .rd(rd_a));
  for (genvar g = 0; g < 2; g++) begin : g_acc
    Acc u(.clk, .rst, .d(g ? r : d), .s(acc_s[g]));
  end
  assign q = ram[rp] + acc_s[1] + {pr.hi, pr.lo} + rd_d + (rd_a ^ 8'h3c);
endmodule
`ifndef N
`define N 4
`endif
module Top(input logic clk, input logic rst, input logic [7:0] x, input logic we, output logic [7:0] y, output logic [7:0] z);
  logic [7:0] c [0:`N];
  logic [7:0] hist;
  assign c[0] = x;
  for (genvar i = 0; i < `N; i++) begin : g_cell
    Cell u(.clk, .rst, .d(c[i]), .we(we ^ i[0]), .q(c[i+1]));
  end
  always_ff @(posedge clk) if (rst) hist <= '0; else hist <= hist + c[`N];
  assign y = c[`N];
  assign z = hist;
endmodule
