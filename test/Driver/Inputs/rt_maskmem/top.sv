// A memory whose word and whose write mask follow N: 8 rows of N lanes of 4
// bits, written a lane at a time (a write enable a lane, as a register file
// of N lanes written by lane), read a row at a time a cycle later. A mask
// bit covers 4 bits at every N; the word has N * 4 bits and the mask N.
// (The memory is not reset: a lane of a row is read as zero until it has
// been written, by a bit a lane a row that is.) With FIXED defined the
// lanes are 4 at every N and a lane has $clog2(N) + 1 bits: a mask bit
// covers other bits of the word at another N.
`ifndef N
`define N 8
`endif
`ifdef FIXED
`define L 4
`define B ($clog2(`N) + 1)
`else
`define L (`N)
`define B 4
`endif
module Unit(input logic clk, input logic rst, input logic [7:0] d, output logic [7:0] q);
  logic [`L*`B-1:0] mem [8];
  logic [`L*`B-1:0] row;
  logic [`L-1:0] we, rv;
  logic [7:0][`L-1:0] vld;
  logic [$clog2(`L+1)-1:0] lane;
  // (The lane written: around N, and a second one where the data says so.)
  always_ff @(posedge clk) lane <= rst ? '0 : (32'(lane) == `L - 1) ? '0 : lane + 1'b1;
  always_comb begin
    we = '0;
    we[lane] = d[0];
    if (d[1]) we[`L - 1 - 32'(lane)] = 1'b1;
  end
  always_ff @(posedge clk) begin
    for (int i = 0; i < `L; i++)
      if (we[i]) mem[d[4:2]][i*`B +: `B] <= `B'(d[7:4] ^ 4'(i)) ^ `B'(`N);
    row <= mem[d[7:5]];
    rv <= vld[d[7:5]];
    if (rst) vld <= '0;
    else vld[d[4:2]] <= vld[d[4:2]] | we;
  end
  logic [7:0] fold;
  always_comb begin
    fold = '0;
    for (int i = 0; i < `L; i++) fold = {fold[6:0], fold[7]} ^ 8'(rv[i] ? row[i*`B +: `B] : `B'(0));
  end
  assign q = fold ^ 8'(lane);
endmodule
module Top(input logic clk, input logic [15:0] x, output logic [15:0] y);
  logic [7:0] c [3];
  assign c[0] = x[7:0];
  for (genvar i = 0; i < 2; i++) begin : g
    Unit u(.clk, .rst(x[15]), .d(c[i] ^ x[14:7] ^ 8'(i)), .q(c[i + 1]));
  end
  assign y = {c[1], c[2]};
endmodule
