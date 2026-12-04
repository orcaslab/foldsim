// Four counters and a fifth of another module, each wrapping at a bound it
// takes on an input that the design ties to a parameter (`B, 5 by default).
// The design a run-time input is checked against: the simulator built once,
// its bound an input, must match this target built at B = the input's value.
// `last` is an early output whose initial value depends on the bound (set
// from the first cycle at a bound of 1), `room` and `twice` early outputs
// that are functions of it, `below` an early output that reads it and starts
// set at any bound, `q` a late one (a ready pass) that reads it.
`ifndef B
`define B 5
`endif
// (BI: a bound that differs between the instances, which one input of the
// simulator cannot replace.)
`ifndef BI
`define BI 0
`endif
module Unit(input logic clk, input logic rst, input logic [7:0] bound, input logic [7:0] d,
            output logic [7:0] q, output logic last, output logic [7:0] room,
            output logic [7:0] twice, output logic below);
  logic [7:0] cnt, acc;
  assign last = cnt == bound - 8'd1;
  assign room = bound - cnt;
  assign twice = bound << 1;
  assign below = cnt < bound;
  always_ff @(posedge clk)
    if (rst) begin
      cnt <= '0;
      acc <= '0;
    end else begin
      cnt <= last ? '0 : cnt + 8'd1;
      if (last) acc <= acc + d;
    end
  assign q = acc ^ {cnt[3:0], cnt[7:4]} ^ (d < bound ? d : 8'h5a);
endmodule
module Solo(input logic clk, input logic rst, input logic [7:0] limit, input logic [7:0] d,
            output logic [7:0] q);
  logic [7:0] sum;
  always_ff @(posedge clk)
    if (rst) sum <= '0;
    else sum <= sum + d >= limit ? sum + d - limit : sum + d;
  assign q = sum;
endmodule
module Top(input logic clk, input logic [15:0] x, output logic [15:0] y);
  logic [7:0] q [4], room [4], twice [4], s;
  logic [3:0] last, below;
  for (genvar i = 0; i < 4; i++) begin : g
    Unit u(.clk, .rst(x[15]), .bound(8'(`B + i * `BI)), .d(x[7:0] + 8'(i * 37)), .q(q[i]), .last(last[i]),
           .room(room[i]), .twice(twice[i]), .below(below[i]));
  end
  Solo solo(.clk, .rst(x[15]), .limit(8'd`B), .d({5'd0, x[10:8]}), .q(s));
  logic [15:0] r;
  always_ff @(posedge clk)
    r <= {last, s[3:0] ^ below, (q[0] ^ q[1]) + (q[2] ^ q[3])}
         ^ {room[0] + room[1] + room[2] + room[3], twice[0] ^ twice[3]};
  assign y = r;
endmodule
