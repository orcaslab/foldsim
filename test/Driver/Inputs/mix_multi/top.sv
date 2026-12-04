// A run-time enable of three values beside a count, a size and a latency
// (FOLDSCOUT_MULTISCHED: each value of the enable its own schedule). `N
// units (a count), then `E (0, 1, 2): a chain of three P stages, then (at
// E = 2 only) two R stages, then three Q stages; P's output a function of its
// input (late) at 0, Q's at 1, each R's at 2. Each unit is a queue of
// `DEPTH entries (a size) behind `L registers of delay (a latency); it
// pushes on some bits of its input, pops on others (and when full), and
// gives its head entry with its flags and occupancy. y is the last Q's.
// Every register resets on rst, so that a run switched between
// configurations (the simulator held in reset) starts each from the same
// state as the design does.
`ifndef E
`define E 2
`endif
`ifndef N
`define N 5
`endif
`ifndef DEPTH
`define DEPTH 6
`endif
`ifndef L
`define L 4
`endif
module P(input logic clk, input logic rst, input logic [7:0] d, output logic [7:0] q);
  logic [7:0] r;
  always_ff @(posedge clk) if (rst) r <= 8'h3; else r <= r + d;
  if (`E == 0) begin : g_late
    assign q = d ^ r;
  end else begin : g_reg
    assign q = r;
  end
endmodule
module Q(input logic clk, input logic rst, input logic [7:0] d, output logic [7:0] q);
  logic [7:0] r;
  always_ff @(posedge clk) if (rst) r <= 8'h11; else r <= (r << 1) ^ d;
  if (`E == 1) begin : g_late
    assign q = d + r;
  end else begin : g_reg
    assign q = r;
  end
endmodule
module R(input logic clk, input logic rst, input logic [7:0] d, output logic [7:0] q);
  logic [7:0] r;
  always_ff @(posedge clk) if (rst) r <= 8'h7; else r <= r - d;
  assign q = d + r;
endmodule
module Unit #(parameter int DEPTH = `DEPTH, localparam int AW = $clog2(DEPTH))
  (input logic clk, input logic rst, input logic [7:0] d, output logic [7:0] q);
  logic [7:0] mem [DEPTH];
  logic [AW - 1:0] wp, rp;
  logic [AW:0] cnt;
  logic [`L - 1:0][7:0] s;
  wire full = cnt == (AW + 1)'(DEPTH), empty = cnt == '0;
  wire push = (d[0] | d[5]) && !full;
  wire pop = ((d[1] & d[6]) | full) && !empty;
  always_ff @(posedge clk) begin
    if (push) mem[wp] <= d;
    if (rst) begin
      wp <= '0; rp <= '0; cnt <= '0;
    end else begin
      if (push) wp <= wp == AW'(DEPTH - 1) ? '0 : wp + 1'b1;
      if (pop) rp <= rp == AW'(DEPTH - 1) ? '0 : rp + 1'b1;
      cnt <= cnt + (AW + 1)'(push) - (AW + 1)'(pop);
    end
    if (rst) s <= '0;
    else s <= {s[`L - 2:0], (empty ? 8'h00 : mem[rp]) ^ {full, empty, 6'(cnt)}};
  end
  assign q = s[`L - 1];
endmodule
module Top(input logic clk, input logic rst, input logic [7:0] x, output logic [7:0] y);
  logic [7:0] u [`N + 1];
  logic [7:0] p [4];
  logic [7:0] q [4];
  assign u[0] = x;
  for (genvar i = 0; i < `N; i++) begin : g_u
    Unit un(.clk, .rst, .d(u[i]), .q(u[i + 1]));
  end
  assign p[0] = u[`N];
  for (genvar i = 0; i < 3; i++) begin : g_p
    P st(.clk, .rst, .d(p[i]), .q(p[i + 1]));
  end
  if (`E == 2) begin : g_r
    logic [7:0] s [3];
    assign s[0] = p[3];
    for (genvar i = 0; i < 2; i++) begin : g_st
      R st(.clk, .rst, .d(s[i]), .q(s[i + 1]));
    end
    assign q[0] = s[2];
  end else begin : g_wire
    assign q[0] = p[3];
  end
  for (genvar i = 0; i < 3; i++) begin : g_q
    Q st(.clk, .rst, .d(q[i]), .q(q[i + 1]));
  end
  assign y = q[3];
endmodule
