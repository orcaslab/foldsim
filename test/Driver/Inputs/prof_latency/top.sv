// Four units, each a data pipeline of `L stages (8 by default) gated by a
// valid chain with a reset (as Driver/Inputs/chain_gated), with observers
// written by hand in each unit at the pipeline's ends: the valids that leave
// it, the valids that enter it, the high-water mark of the data that leave
// it. Variants: OBS_ENDM1 reads the valid chain one before its end (v[L-2]:
// a place that follows the latency); OBS_MID reads its element v[1] and
// OBS_DMID the data stage s[2] (places that do not); OBS_CHAIN keeps an
// observer chain of its own as deep as the valid chain.
`ifndef L
`define L 8
`endif
module Unit(input logic clk, input logic rst, input logic en, input logic iv, input logic [15:0] a,
            input logic [15:0] b, output logic ov, output logic [15:0] p);
  logic [`L - 1:0] v;
  logic [15:0] s [`L];
  always_ff @(posedge clk)
    if (rst) v <= '0;
    else if (en) v <= {v[`L - 2:0], iv};
  always_ff @(posedge clk) if (en && iv) s[0] <= 16'(a * b + (a >> 3));
  for (genvar i = 1; i < `L; i++) begin : st
    always_ff @(posedge clk) if (en && v[i - 1]) s[i] <= s[i - 1];
  end
  assign ov = v[`L - 1];
  assign p = s[`L - 1];
  logic [15:0] foldsim_obs_acc__outv;
  logic [15:0] foldsim_obs_acc__inv;
  logic [15:0] foldsim_obs_max__outp;
  always_ff @(posedge clk) begin
    foldsim_obs_acc__outv <= foldsim_obs_acc__outv + 16'(ov & ~rst);
    foldsim_obs_acc__inv <= foldsim_obs_acc__inv + 16'(iv & en & ~rst);
    if (ov && p > foldsim_obs_max__outp && !rst) foldsim_obs_max__outp <= p;
  end
`ifdef OBS_MID
  logic [15:0] foldsim_obs_acc__midv;
  always_ff @(posedge clk) foldsim_obs_acc__midv <= foldsim_obs_acc__midv + 16'(v[1] & ~rst);
`endif
`ifdef OBS_DMID
  logic [15:0] foldsim_obs_max__midp;
  always_ff @(posedge clk) if (v[2] && s[2] > foldsim_obs_max__midp && !rst) foldsim_obs_max__midp <= s[2];
`endif
`ifdef OBS_ENDM1
  logic [15:0] foldsim_obs_acc__endm1;
  always_ff @(posedge clk) foldsim_obs_acc__endm1 <= foldsim_obs_acc__endm1 + 16'(v[`L - 2] & ~rst);
`endif
`ifdef OBS_CHAIN
  // An observer's own chain, as deep as the valid chain and on its update:
  // the inputs that were valid with a high bit, delayed as the data are.
  logic [`L - 1:0] foldsim_obs_aux__hv;
  logic [15:0] foldsim_obs_acc__hiout;
  always_ff @(posedge clk)
    if (rst) foldsim_obs_aux__hv <= '0;
    else if (en) foldsim_obs_aux__hv <= {foldsim_obs_aux__hv[`L - 2:0], iv & a[15]};
  always_ff @(posedge clk) foldsim_obs_acc__hiout <= foldsim_obs_acc__hiout + 16'(foldsim_obs_aux__hv[`L - 1] & ~rst);
`endif
endmodule
module Top(input logic clk, input logic rst, input logic [7:0] x, output logic [7:0] y);
  logic [15:0] p [4];
  logic [3:0] ov;
  logic [15:0] xx;
  assign xx = {x, x ^ 8'h5a};
  for (genvar k = 0; k < 4; k++) begin : g
    Unit u(.clk, .rst, .en(x[k] | x[k + 4]), .iv(xx[k] ^ xx[k + 4]), .a(xx + 16'(k)), .b(xx ^ 16'(k * 77 + 5)),
           .ov(ov[k]), .p(p[k]));
  end
  logic [15:0] r;
  always_ff @(posedge clk)
    r <= rst ? 16'd0 : ((ov[0] ? p[0] : 16'd0) ^ (ov[1] ? p[1] : 16'd0)) + ((ov[2] ? p[2] : 16'd0) ^ (ov[3] ? p[3] : 16'd0)) + {12'd0, ov};
  assign y = r[7:0] ^ r[15:8];
endmodule
