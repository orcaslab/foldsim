// A global trigger in a chain (prof_count's shape: leaf i reads leaf i-1's
// output, nothing reads a leaf past a run-time count), for --runtime-counts.
module Leaf (input logic clk, input logic rst, input logic v, input logic r, input logic [3:0] d,
             output logic [3:0] q);
  logic [3:0] cnt;
  always_ff @(posedge clk)
    if (rst) cnt <= 0;
    else if (v & r) cnt <= cnt + 1;
  (* foldsim_trigger = "gw", foldsim_role = "start", foldsim_scope = "global" *) logic st;
  assign st = v & (d == 4'd5);
  (* foldsim_trigger = "gw", foldsim_role = "stop", foldsim_scope = "global" *) logic sp;
  assign sp = d == 4'd9;
  (* foldsim_event = "fire_g", foldsim_trigger = "gw" *) logic e0;
  assign e0 = v & r;
  assign q = cnt ^ d;
endmodule
module Top (input logic clk, input logic rst, input logic [3:0] v, input logic [3:0] r, input logic [3:0] d,
            output logic [3:0] q);
  logic [3:0] c [5];
  assign c[0] = d;
  for (genvar i = 0; i < 4; i++) begin : u
    Leaf l (.clk, .rst, .v(v[0]), .r(r[0]), .d(c[i]), .q(c[i + 1]));
  end
  assign q = c[4];
endmodule
