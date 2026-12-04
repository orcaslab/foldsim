// `C cores in a chain (3 by default), each `N lanes (2 to 8; 4 by default)
// and logic of its own: count_status and count_ids together, nested. A lane
// carries an identifier of $clog2(N) bits beside its data and has its own
// number on an input of as many bits; it compares that number with N (the
// last lane of a core adds 3 to what it registers, the others 1) and the
// identifier it holds with it. A core's logic registers the last lane's
// identifier plus bits of the core's input, gives it to the first lane, and
// passes it to the next core beside the data, with N XORed into a field: a
// link of $clog2(N) bits between the cores too, through the cores' ports.
// The top gives the first core an identifier from a register of its own
// (bits of the input, summed) and returns the last core's outputs. The
// lanes are children of the
// cores, N under each. The simulator built at the largest N (and C), run at
// param_N = n (and count_Core_model = c), must match this target built at
// N = n (and C = c). Bit 15 of x is the reset.
`ifndef N
`define N 4
`endif
`ifndef C
`define C 3
`endif
module Lane #(localparam int IW = $clog2(`N))
  (input logic clk, input logic rst, input logic [IW - 1:0] me,
   input logic [7:0] d, input logic [IW - 1:0] id_i,
   output logic [7:0] q, output logic [IW - 1:0] id_o);
  logic [7:0] r;
  logic [IW - 1:0] t;
  wire last = 8'(me) == 8'd`N - 8'd1;
  always_ff @(posedge clk) begin
    r <= rst ? '0 : d + (last ? 8'd3 : 8'd1);
    t <= rst ? '0 : id_i + IW'(d[0]);
  end
  assign id_o = t;
  assign q = d + r + 8'(t == me);
endmodule
module Core #(localparam int IW = $clog2(`N))
  (input logic clk, input logic rst, input logic [7:0] x, input logic [IW - 1:0] xi,
   output logic [7:0] o, output logic [IW - 1:0] oi);
  logic [7:0] c [`N + 1];
  logic [IW - 1:0] id [`N + 1];
  logic [IW - 1:0] back;
  logic [7:0] acc;
  assign c[0] = x;
  assign id[0] = back;
  for (genvar i = 0; i < `N; i++) begin : g
    Lane l(.clk, .rst, .me(IW'(i)), .d(c[i]), .id_i(id[i]), .q(c[i + 1]), .id_o(id[i + 1]));
  end
  always_ff @(posedge clk) begin
    back <= rst ? '0 : id[`N] + xi;
    acc <= rst ? '0 : c[`N] ^ x;
  end
  assign o = acc + c[`N] + 8'(back);
  assign oi = back;
endmodule
module Top #(localparam int IW = $clog2(`N))
  (input logic clk, input logic [15:0] x, output logic [15:0] y);
  logic [7:0] w [`C + 1];
  logic [IW - 1:0] wi [`C + 1];
  assign w[0] = x[7:0];
`ifdef SLICE
  // (Refused: bits of the design's input, as many as follow N, straight to
  // a core. Nothing makes the bits above them zero at a smaller N.)
  assign wi[0] = IW'(x[10:8]);
`else
  logic [IW - 1:0] seed;
  always_ff @(posedge clk) seed <= x[15] ? '0 : seed + IW'(x[10:8]);
  assign wi[0] = seed;
`endif
  for (genvar k = 0; k < `C; k++) begin : k
    Core core(.clk, .rst(x[15]), .x(w[k]), .xi(wi[k]), .o(w[k + 1]), .oi(wi[k + 1]));
  end
`ifdef TWO
  // (Refused: the top's logic follows both parameters.)
  assign y = {4'd`N ^ 4'd`C, 4'(wi[`C]), w[`C]};
`else
  assign y = {4'd`N, 4'(wi[`C]), w[`C]};
`endif
endmodule
