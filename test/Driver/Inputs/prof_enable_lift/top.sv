// A class whose body a parameter chooses (ALT = 0, 1: a generate's two
// alternatives), each with counters of its own that foldsim-lift-counters
// finds: ALT = 1's g_a a dead count of accepted requests (it has its own
// backpressure, busy) and a counter the target reads out on `sel`; ALT = 0's
// g_b a dead count of requests. United under a run-time enable, both bodies
// run on the class's inputs, so the body not selected counts too: its
// counters are no field of the RTL elaborated at the selected value. g_a's
// gate, a packed array (an array register, as D's pipe stages are), feeds
// only the dead count: lifted with it as its aux state, held at zero at
// ALT = 0 like it.
// AUXARR: g_a also counts a delayed request through a packed-array register
// (an aux register of array type, held at zero at the other value).
`ifndef ALT
`define ALT 1
`endif
module Unit(input logic clk, input logic rst, input logic [7:0] d, input logic sel,
            output logic [7:0] q);
  logic [7:0] r;
  always_ff @(posedge clk) r <= rst ? 8'd0 : d;
  if (`ALT) begin : g_a
    logic [9:0] reads;
    logic [7:0] perf;
    logic busy;
    logic [1:0][0:0] gate;
    always_ff @(posedge clk)
      if (rst) begin reads <= '0; perf <= '0; busy <= 1'b0; gate <= '0; end
      else begin
        busy <= d[2] & ~busy;
        gate <= {gate[0], d[3]};
        if (d[0] & ~busy & ~gate[1][0]) reads <= reads + 10'd1;
        if (d[5]) perf <= perf + 8'd1;
      end
`ifdef AUXARR
    // (A dead counter of a delayed request: its delay register a packed
    // array, lifted with it as an aux register of array type.)
    logic [0:0][1:0] pipe;
    logic [9:0] late;
    always_ff @(posedge clk) begin
      if (rst) pipe <= '0; else if (d[6]) pipe[0] <= d[4:3];
      if (rst) late <= '0; else late <= late + 10'(pipe[0]);
    end
`endif
    assign q = sel ? perf : (d ^ r) + 8'(busy);
  end else begin : g_b
    logic [9:0] preads;
    always_ff @(posedge clk)
      if (rst) preads <= '0;
      else if (d[0]) preads <= preads + 10'd1;
    assign q = d + r;
  end
endmodule
module Top(input logic clk, input logic rst, input logic [7:0] x, output logic [7:0] y);
  logic [7:0] a, b;
  Unit l0(.clk, .rst, .d(x), .sel(1'b0), .q(a));
  Unit l1(.clk, .rst, .d(a), .sel(x[6]), .q(b));
  Unit l2(.clk, .rst, .d(b ^ x), .sel(1'b0), .q(y));
endmodule
