// FOLDSIM_PROFILE under pass splitting: Driver/Inputs/lanes_late with a reset
// port (unused by the target's state: run from zero state,
// +verilator+rand+reset+0) and observers in the leaf -- an accumulator of an
// event of the lanes' logic (`lane`, nxt[2][0]: logic only the deferred
// registers' next values use otherwise), of an input bit (`din`), a
// high-water mark of a lane's next value (`top`) and a value of `sum`. As
// lanes_late:
// Four leaves in a chain, for pass splitting with late outputs: each leaf's
// output depends on its input in the same cycle (a late output, through the
// chain within a cycle) and on its current state. Eight lanes of one
// structure (an element of `acc`, a key all share, the lane's index as
// constants) compute the next `acc`, which only state reads; four counters of
// a generate block likewise. A registered RAM read and an early-read register
// `r`. No reset: run with the registers and RAM rows zero at start
// (+verilator+rand+reset+0). top_mut.sv: lane 5 differs (a shift of 2).
module Leaf(input logic clk, input logic rst, input logic [7:0] d, output logic [7:0] q);
  localparam int N = 8;
  logic [15:0] acc [N];
  logic [15:0] nxt [N];
  logic [7:0] ram [16];
  logic [7:0] rd, r;
  logic [3:0] wp;
  logic [15:0] key, sum;
  always_comb begin
    key = {d, d ^ rd} ^ {4'b0, wp, 8'h5a};
    for (int i = 0; i < N; i++) begin
      logic [15:0] a, s;
      a = acc[i] ^ key;
      s = a + {acc[i][7:0], acc[i][15:8]} + 16'(i * 4099 + 1234);
      if (s[3:0] > d[3:0]) s = s - {8'b0, d};
      nxt[i] = (s << 1) ^ (s >> 3) ^ ((a ^ 16'(i * 7919 + 4321)) & {acc[i][3:0], key[11:0]});
    end
    sum = '0;
    for (int i = 0; i < N; i++) sum = sum + (acc[i] ^ {acc[i][3:0], 12'(i)});
  end
  for (genvar g = 0; g < 4; g++) begin : g_cnt
    logic [11:0] c;
    always_ff @(posedge clk) c <= c + {4'b0, d} + (acc[g][11:0] ^ acc[g + 4][11:0]);
  end
`ifdef WATCHED
  // (A counter by one a lane, stepping on its lane's next value: pass-split
  // defers them with the lanes; each read out on q (selected, never computed
  // with), so watched
  // (--lift-counters watch): the tap would read them before they are
  // written, refused by name.)
  for (genvar g = 0; g < N; g++) begin : g_hit
    logic [7:0] h;
    always_ff @(posedge clk) if (nxt[g][0]) h <= h + 8'd1;
  end
  logic [7:0] hsel;
  always_comb
    case (r[2:0])
      3'd0: hsel = g_hit[0].h; 3'd1: hsel = g_hit[1].h; 3'd2: hsel = g_hit[2].h; 3'd3: hsel = g_hit[3].h;
      3'd4: hsel = g_hit[4].h; 3'd5: hsel = g_hit[5].h; 3'd6: hsel = g_hit[6].h; default: hsel = g_hit[7].h;
    endcase
  assign q = d == 8'hff ? hsel : sum[7:0] ^ sum[15:8] ^ d ^ r ^ g_cnt[0].c[7:0] ^ g_cnt[3].c[11:4];
`else
  assign q = sum[7:0] ^ sum[15:8] ^ d ^ r ^ g_cnt[0].c[7:0] ^ g_cnt[3].c[11:4];
`endif
  always_ff @(posedge clk) begin
    for (int i = 0; i < N; i++) if (d[i] | key[i]) acc[i] <= nxt[i];
    if (sum[0]) ram[sum[7:4]] <= sum[15:8];
    rd <= ram[d[3:0] ^ wp];
    wp <= wp + 4'(d[1]);
    r <= rd ^ sum[7:0];
  end
  logic [11:0] foldsim_obs_acc__lane;
  logic [9:0] foldsim_obs_acc__din;
  logic [15:0] foldsim_obs_max__top;
  logic [15:0] foldsim_obs_val__sum;
  always_ff @(posedge clk) begin
    foldsim_obs_acc__lane <= foldsim_obs_acc__lane + 12'(nxt[2][0] & ~rst);
    foldsim_obs_acc__din <= foldsim_obs_acc__din + 10'(d[6] & ~rst);
    if (nxt[5] > foldsim_obs_max__top && !rst) foldsim_obs_max__top <= nxt[5];
    foldsim_obs_val__sum <= rst ? 16'd0 : sum;
  end
`ifdef TRIG
  // C7 triggers on the deep logic: a window opened by `st` and closed by
  // `sp` (GTRIG: a global one, ORed over every instance), gating an event
  // and a high-water mark.
`ifdef GTRIG
  (* foldsim_trigger = "tw", foldsim_role = "start", foldsim_scope = "global" *) logic st;
  (* foldsim_trigger = "tw", foldsim_role = "stop", foldsim_scope = "global" *) logic sp;
`else
  (* foldsim_trigger = "tw", foldsim_role = "start" *) logic st;
  (* foldsim_trigger = "tw", foldsim_role = "stop" *) logic sp;
`endif
  assign st = nxt[3][1] & d[1];
  assign sp = sum[3:0] == 4'd9;
  (* foldsim_event = "fire_t", foldsim_trigger = "tw" *) logic fire;
  assign fire = nxt[2][0] & ~rst;
  (* foldsim_event = "v_tmax", foldsim_kind = "max", foldsim_trigger = "tw" *) logic [7:0] vmx;
  assign vmx = nxt[6][7:0];
`endif
endmodule
// A chain of late outputs within a cycle.
module Top(input logic clk, input logic rst, input logic [7:0] x, output logic [7:0] y);
  logic [7:0] a, b, c;
  Leaf l0(.clk, .rst, .d(x), .q(a));
  Leaf l1(.clk, .rst, .d(a ^ x), .q(b));
  Leaf l2(.clk, .rst, .d(b), .q(c));
  Leaf l3(.clk, .rst, .d(c), .q(y));
endmodule
