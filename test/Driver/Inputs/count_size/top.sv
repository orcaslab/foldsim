// A chain of `N units (4 by default), each a queue of `DEPTH entries (8 by
// default, any number from 3): a unit pushes its input on some of its bits
// and pops on others (and whenever it is full), its result the head entry
// with its full and empty flags and its occupancy, behind `L registers of
// delay alone (a pipeline of L stages, 4 by default). A unit's input
// is the unit before's result (the first one's the design's input); y is the
// last unit's result, z the first one's. The queues reset together on an
// input pattern. N, DEPTH and L are parameters of the design: the simulator
// built at the largest of each, with the units' count a run-time count, their
// depth a run-time size and their pipeline's latency a run-time latency, must
// match this target built at N = n, DEPTH = d and L = l.
`ifndef N
`define N 4
`endif
`ifndef DEPTH
`define DEPTH 8
`endif
`ifndef L
`define L 4
`endif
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
    s <= {s[`L - 2:0], (empty ? 8'h00 : mem[rp]) ^ {full, empty, 6'(cnt)}};
  end
  assign q = s[`L - 1];
endmodule
module Top(input logic clk, input logic [7:0] x, output logic [7:0] y,
           output logic [7:0] z);
  wire rst = x[7:3] == 5'b11111;
  logic [7:0] c [`N + 1];
  assign c[0] = x;
  for (genvar i = 0; i < `N; i++) begin : g
    Unit u(.clk, .rst, .d(c[i]), .q(c[i + 1]));
  end
  assign y = c[`N];
  assign z = c[1];
endmodule
