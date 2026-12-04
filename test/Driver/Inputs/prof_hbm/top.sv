// FOLDSIM_PROFILE with state off chip (pages or rows in HBM): Driver/Inputs/paged's four leaves (a 160-bit
// shift-xor written on an enable, cut across pages and rows, a 13-bit sum, a byte mixing both, a RAM of 16 rows
// read registered; `r` read by a ready pass) with a reset, observers in each leaf (an event count, a high-water
// mark) and in the top, and `hits`, a counter nothing reads (--lift-counters dead lifts it).
// WATCHED: `perf`, a counter the target reads out on q when its input is 8'hff (--lift-counters watch).
// SIR: the RAM's registered read off the output's path (q from `r` and the input, as Driver/Inputs/sirrows), so
// that the RAM pages as rows (--storage Leaf:sir-rows=hbm puts them off chip).
// TRIG: C7 triggers (start/stop on the paged state; GTRIG: a global one) gating an event and a maximum.
// Run with the registers and RAM rows zero at start (+verilator+rand+reset+0), as HBM's rows are.
module Leaf(input logic clk, input logic rst, input logic [7:0] d, output logic [7:0] q);
  logic [7:0] ram [16];
  logic [7:0] rd, r, ob;
  logic [159:0] acc;
  logic [12:0] cnt;
  logic [11:0] hits;
  always_ff @(posedge clk) begin
    if (d[0]) ram[d[7:4]] <= d ^ cnt[7:0];
    rd <= ram[d[3:0]];
    if (rst) begin
      r <= 8'd0; acc <= 160'd0; cnt <= 13'd0; ob <= 8'd0; hits <= 12'd0;
    end else begin
`ifdef SIR
      r <= d ^ ob ^ rd;
`else
      r <= d ^ ob;
`endif
      if (d[1]) acc <= {acc[151:0], d ^ rd} ^ {8'b0, acc[159:8]};
      cnt <= cnt + {5'b0, d};
      ob <= acc[7:0] ^ acc[159:152] ^ acc[87:80] ^ cnt[12:5];
      if (d[2] ^ acc[100]) hits <= hits + 12'd1;
    end
  end
`ifdef SIR
  wire [7:0] q0 = d ^ r;
`else
  wire [7:0] q0 = rd ^ d ^ r;
`endif
`ifdef WATCHED
  logic [7:0] perf;
  always_ff @(posedge clk) perf <= rst ? 8'd0 : perf + 8'(acc[33] & d[5]);
  assign q = d == 8'hff ? perf : q0;
`else
  assign q = q0;
`endif
  logic [15:0] foldsim_obs_acc__wr;
  logic [7:0] foldsim_obs_max__ob;
  always_ff @(posedge clk) begin
    foldsim_obs_acc__wr <= foldsim_obs_acc__wr + 16'(d[1] & acc[159] & ~rst);
    if (ob > foldsim_obs_max__ob && !rst) foldsim_obs_max__ob <= ob;
  end
`ifdef TRIG
`ifdef GTRIG
  (* foldsim_trigger = "tw", foldsim_role = "start", foldsim_scope = "global" *) logic st;
  (* foldsim_trigger = "tw", foldsim_role = "stop", foldsim_scope = "global" *) logic sp;
`else
  (* foldsim_trigger = "tw", foldsim_role = "start" *) logic st;
  (* foldsim_trigger = "tw", foldsim_role = "stop" *) logic sp;
`endif
  assign st = acc[3] & d[1];
  assign sp = cnt[3:0] == 4'd9;
  (* foldsim_event = "fire_t", foldsim_trigger = "tw" *) logic fire;
  assign fire = acc[150] & ~rst;
  (* foldsim_event = "v_tmax", foldsim_kind = "max", foldsim_trigger = "tw" *) logic [7:0] vmx;
  assign vmx = ob;
`endif
endmodule
module Top(input logic clk, input logic rst, input logic [7:0] x, output logic [7:0] y);
  logic [7:0] a, b, c;
  Leaf l0(.clk, .rst, .d(x), .q(a));
  Leaf l1(.clk, .rst, .d(a), .q(b));
  Leaf l2(.clk, .rst, .d(b), .q(c));
  Leaf l3(.clk, .rst, .d(c), .q(y));
  logic [11:0] foldsim_obs_acc__yodd;
  always_ff @(posedge clk) foldsim_obs_acc__yodd <= foldsim_obs_acc__yodd + 12'(y[0] & ~rst);
endmodule
