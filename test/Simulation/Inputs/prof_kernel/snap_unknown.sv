// shell-snapshot-unknown.test (C10): a design with state its reset does not set, behind the control endpoint
// (prof_kernel/kern.sv). Cell, a class of two instances: acc has a reset; free has none and counts every cycle (as a
// serial divider's counter: read only where the run never goes, x[7] in the reset, when x is idle), so its value
// after a reset is what it held before it plus the cycles since; last has none but is written every cycle from what
// the run defines (x and acc).
module Cell(input logic clk, input logic rst, input logic [7:0] d, output logic [7:0] q);
  logic [7:0] acc;
  always_ff @(posedge clk)
    if (rst)
      acc <= '0;
    else
      acc <= acc + d;
  logic [15:0] free;
  always_ff @(posedge clk) free <= free - 16'd1;
  logic [7:0] last;
  always_ff @(posedge clk) last <= d ^ acc;
  assign q = acc ^ last ^ ((rst & d[7]) ? free[7:0] : 8'd0);
  // (An observer, as --profile needs one: profiling state, not the target's.)
  logic [15:0] foldsim_obs_acc__odd;
  always_ff @(posedge clk) foldsim_obs_acc__odd <= rst ? 16'd0 : foldsim_obs_acc__odd + 16'(q[0]);
endmodule
module Top(input logic clk, input logic rst, input logic [7:0] x, output logic [7:0] y);
  logic [7:0] c [3];
  assign c[0] = x;
  for (genvar i = 0; i < 2; i++) begin : g
    Cell l(.clk, .rst, .d(c[i]), .q(c[i + 1]));
  end
  assign y = c[2];
endmodule
