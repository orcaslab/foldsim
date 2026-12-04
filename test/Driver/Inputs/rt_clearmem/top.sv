// A memory whose word follows N, written by lane and read whole: 8 rows of N
// lanes of 4 bits, a lane written at a time (a write enable a lane), a row
// read a cycle later and compared and folded whole -- every bit of the word
// reaches the output -- once every lane of it has been written since the
// reset (a valid bit a lane a row, reset). At a smaller N after a larger
// one, the rows' lanes above N are never written: a simulator built at the
// largest N reads them unmasked, so they must hold zeros from its reset on
// (FoldScout clears such a memory at every reset of the simulator).
`ifndef N
`define N 7
`endif
module Unit(input logic clk, input logic rst, input logic [7:0] d, output logic [7:0] q);
  logic [`N*4-1:0] mem [8];
  logic [`N*4-1:0] row;
  logic [`N-1:0] we;
  logic [7:0][`N-1:0] vld;
  logic full;
  logic [$clog2(`N+1)-1:0] lane;
  always_ff @(posedge clk) lane <= rst ? '0 : (32'(lane) == `N - 1) ? '0 : lane + 1'b1;
  always_comb begin
    we = '0;
    we[lane] = d[0];
  end
  always_ff @(posedge clk) begin
    for (int i = 0; i < `N; i++)
      if (we[i]) mem[d[3:1]][i*4 +: 4] <= d[7:4] ^ 4'(i + 1);
    row <= mem[d[6:4]];
    full <= &vld[d[6:4]];
    if (rst) vld <= '0;
    else vld[d[3:1]] <= vld[d[3:1]] | we;
  end
  assign q = full ? {row == '0, ^row, 2'b01, 4'(row[3:0] + 4'(row >> 4))} : {4'b1010, 4'(lane)};
endmodule
module Top(input logic clk, input logic rst, input logic [7:0] x, output logic [7:0] y);
  logic [7:0] c [3];
  assign c[0] = x;
  for (genvar i = 0; i < 2; i++) begin : g
    Unit u(.clk, .rst, .d(c[i] ^ 8'(i)), .q(c[i + 1]));
  end
  assign y = c[2] ^ c[1];
endmodule
