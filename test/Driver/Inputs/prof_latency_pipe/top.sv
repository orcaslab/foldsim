// Four units, each a pipeline of `L stages (8 by default) of registers of
// delay alone (as Driver/Inputs/latency_pipe), no reset, with observers
// written by hand at its ends: the inputs and the results. OBS_MID reads its
// stage s[2], OBS_ENDM1 its stage s[L-2]: stages a run-time latency folds
// away (refused by name with --profile --runtime-latencies).
`ifndef L
`define L 8
`endif
module Unit(input logic clk, input logic rst, input logic [15:0] a, input logic [15:0] b,
            output logic [15:0] p);
  logic [`L - 1:0][15:0] s;
  always_ff @(posedge clk) s <= {s[`L - 2:0], 16'(a * b + (a >> 3))};
  assign p = s[`L - 1];
  logic [15:0] foldsim_obs_acc__in, foldsim_obs_acc__out;
  always_ff @(posedge clk) begin
    foldsim_obs_acc__in <= foldsim_obs_acc__in + 16'(a[0] & ~rst);
    foldsim_obs_acc__out <= foldsim_obs_acc__out + 16'(p[0] & ~rst);
  end
`ifdef OBS_MID
  logic [15:0] foldsim_obs_acc__mid;
  always_ff @(posedge clk) foldsim_obs_acc__mid <= foldsim_obs_acc__mid + 16'(s[2][0] & ~rst);
`endif
`ifdef OBS_ENDM1
  logic [15:0] foldsim_obs_acc__endm1;
  always_ff @(posedge clk) foldsim_obs_acc__endm1 <= foldsim_obs_acc__endm1 + 16'(s[`L - 2][0] & ~rst);
`endif
endmodule
module Top(input logic clk, input logic rst, input logic [7:0] x, output logic [7:0] y);
  logic [15:0] p [4];
  logic [15:0] xx;
  assign xx = {x, x ^ 8'h5a};
  for (genvar k = 0; k < 4; k++) begin : g
    Unit u(.clk, .rst, .a(xx + 16'(k)), .b(xx ^ 16'(k * 77 + 5)), .p(p[k]));
  end
  logic [15:0] r;
  always_ff @(posedge clk) r <= (p[0] ^ p[1]) + (p[2] ^ p[3]);
  assign y = r[7:0] ^ r[15:8];
endmodule
