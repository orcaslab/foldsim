// Driver/Inputs/broadcast behind a chain of N instances of Pre (`N, 6 by
// default; a register, reset, and a late output each) from the design's input: the
// design a run-time instance count (of Pre) is checked against with
// staged links (--staged-links) among the classes below, the simulator
// built with six Pre, run at a count n, matching this target built at N = n.
// A bus broadcast: the top's registered request goes, the same value, to
// each of four lanes, which also see their own select; each lane keeps a
// mixing accumulator. The top's model then has four outputs driven by one
// value, which shared links read as one. The lanes' accumulators come back
// to the top, read by one input each.
module Lane(input logic clk, input logic rst, input logic [31:0] bus, input logic sel,
            input logic [7:0] peer, output logic [15:0] acc);
  always_ff @(posedge clk)
    if (rst) acc <= 0;
    else if (sel) acc <= acc + bus[15:0] ^ bus[31:16] ^ {8'h0, peer};
    else acc <= {acc[14:0], acc[15]} ^ bus[15:0];
endmodule

`ifndef N
`define N 6
`endif
module Pre(input logic clk, input logic rst, input logic [7:0] d, output logic [7:0] q);
  logic [7:0] r;
  always_ff @(posedge clk) r <= rst ? 8'h0 : d;
  assign q = d + r;
endmodule
module Top(input logic clk, input logic rst, input logic [7:0] x, output logic [7:0] y);
  // (The design's input through the chain of `N Pre: a read of its last
  // instance, which moves with the count.)
  logic [7:0] pc [`N + 1];
  assign pc[0] = x;
  for (genvar i = 0; i < `N; i++) begin : g_pre
    Pre pre(.clk, .rst, .d(pc[i]), .q(pc[i + 1]));
  end
  wire [7:0] xv = pc[`N];
  logic [31:0] bus;
  logic [3:0] sel;
  logic [3:0][15:0] acc;
  logic [15:0] peers;
  for (genvar i = 0; i < 4; ++i) begin : g_lane
    Lane lane(.clk, .rst, .bus, .sel(sel[i]), .peer(peers[8*(i/2) +: 8]), .acc(acc[i]));
  end
  always_ff @(posedge clk)
    peers <= rst ? 16'h0 : {~xv ^ acc[0][15:8], xv + acc[2][7:0]};
  always_ff @(posedge clk)
    if (rst) begin
      bus <= 0;
      sel <= 0;
    end else begin
      bus <= {bus[23:0], xv} ^ {16'h0, acc[0] ^ acc[3]};
      sel <= xv[3:0] ^ acc[1][3:0];
    end
  assign y = acc[0][7:0] ^ acc[1][15:8] ^ acc[2][7:0] ^ acc[3][15:8];
endmodule
