// foldsim_mem_xstage/tb.sv: the folded memory ports with the registered boundary (foldsim_mem_fold, its
// REQ input register and two slots a port, its RSP pushed to foldsim_mem_xrsp) against the unfolded reference
// (foldsim_mem_par: PORTS endpoints) and, with TB_OLD, the same engine without the boundary (foldsim_mem_fold_old:
// the fold before, per-port ready on both streams, renamed), on the same per-port token traffic: every port's RSP
// records identical, record by record, on every side; bank statistics identical; the new side's error never set.
//
// Each side has its own simulator model (host timing differs per side, the records do not): a port may offer its
// REQ record k once it has taken RSP record k - 1 (+late=0: a Moore target, REQ (p, t) after RSP (p, t - 1): two
// records of a port in flight, the slots' bound) or RSP record k (+late=1: a Foldsim simulator, a record sent after
// its frame's inputs: one); below 0, a sender breaking the bound (the new side must set its error). The sender offers a port it picks anew each host cycle (a random rotation: the offered
// record changes while it is not taken, as a simulator visiting its ports does), with random gaps (+gap=<% idle>);
// the receiver's ready is per port (rsp_ready = the chosen port's), each port's ready flipping with +flip=<%> a
// host cycle (long not-ready stretches at low values). Traffic per record from a hash of (port, record) (reads
// and single-beat writes in the port's interleaved blocks), +mode=random|one|all|rows (one: port 3 alone, back to
// back; all: every port every cycle; rows: few rows, many row hits). +n=<records a port> +lat=<memory latency>.
// Prints PASS, or the first difference / an error / TIMEOUT and FAIL.
`include "foldsim_mem_rec.vh"

module axi_mem #(parameter DATA_W = 512) (
    input  wire clk, input wire reset, input int lat,
    input  wire awvalid, output wire awready, input wire [63:0] awaddr,
    input  wire wvalid, output wire wready, input wire [DATA_W-1:0] wdata, input wire [DATA_W/8-1:0] wstrb,
    output reg bvalid, input wire bready,
    input  wire arvalid, output wire arready, input wire [63:0] araddr,
    output reg rvalid, input wire rready, output reg [DATA_W-1:0] rdata);
  bit [DATA_W-1:0] mem [longint];
  longint aq [$]; int ad [$]; int bd [$]; longint cyc = 0;
  assign arready = 1'b1;
  assign awready = awvalid && wvalid;
  assign wready  = awvalid && wvalid;
  always @(posedge clk) begin
    cyc <= cyc + 1;
    if (reset) begin aq.delete(); ad.delete(); bd.delete(); rvalid <= 0; bvalid <= 0; end
    else begin
      if (arvalid) begin aq.push_back(araddr >> 6); ad.push_back(int'(cyc) + 1 + ($urandom % lat)); end
      if (awvalid && wvalid) begin
        bit [DATA_W-1:0] old = mem.exists(awaddr >> 6) ? mem[awaddr >> 6] : '0;
        for (int b = 0; b < DATA_W / 8; b++) if (wstrb[b]) old[b*8 +: 8] = wdata[b*8 +: 8];
        mem[awaddr >> 6] = old;
        bd.push_back(int'(cyc) + 1 + ($urandom % lat));
      end
      if (rvalid && rready) rvalid <= 0;
      if ((!rvalid || rready) && aq.size() != 0 && ad[0] <= int'(cyc)) begin
        rvalid <= 1; rdata <= mem.exists(aq[0]) ? mem[aq[0]] : '0;
        void'(aq.pop_front()); void'(ad.pop_front());
      end
      if (bvalid && bready) bvalid <= 0;
      if ((!bvalid || bready) && bd.size() != 0 && bd[0] <= int'(cyc)) begin bvalid <= 1; void'(bd.pop_front()); end
    end
  end
endmodule

module tb;
  // The threaded snapshot's parameters (the 16-SM image's endpoint: 16 ways, ID_W 8, DATA_W 512, CH_SHIFT 4, SPEC 2).
  localparam PORTS = `TB_PORTS, ID_W = `TB_ID_W, CHS = `TB_CH_SHIFT, ADDR_W = 64, DATA_W = 512, SPEC = 2, NC = 4,
             NW = 4, CW = $clog2(PORTS);
  localparam REQ_W = 6 + 2 * ADDR_W + 2 * ID_W + 16 + DATA_W + DATA_W / 8;
  localparam RSP_W = 2 * NW + 2 * NC + NC * DATA_W + NC + NC * ID_W + NC * 2 + 3 + ID_W;
  localparam [18*12-1:0] CFG_T = {12'd2, 12'd2, 12'd2, 12'd6, 12'd2, 12'd2, 12'd5, 12'd2, 12'd19, 12'd14, 12'd6,
                                  12'd6, 12'd6, 12'd1, 12'd6, 12'd4, 12'd2, 12'd2};
  localparam [12:0] CFG_GEOM = 13'd6505;

  logic clk = 0, reset = 1;
  always #5 clk = ~clk;
  int n = 200, lat = 20, mode = 0, late = 0, gap = 30, flip = 20; string ms, rs;
  logic [1:0] cfg_refresh = 2'd0; logic [15:0] cfg_refi = 16'd0, cfg_rfc = 16'd0;
  initial begin
    if (!$value$plusargs("n=%d", n)) n = 200;
    if (!$value$plusargs("lat=%d", lat)) lat = 20;
    if (!$value$plusargs("late=%d", late)) late = 0;
    if (!$value$plusargs("gap=%d", gap)) gap = 30;
    if (!$value$plusargs("flip=%d", flip)) flip = 20;
    if ($value$plusargs("mode=%s", ms)) mode = (ms == "one") ? 1 : (ms == "all") ? 2 : (ms == "rows") ? 3 : 0;
    if ($value$plusargs("refresh=%s", rs)) begin
      if (rs == "pb") begin cfg_refresh = 2'd1; cfg_refi = 16'd48; cfg_rfc = 16'd64; end
      if (rs == "ab") begin cfg_refresh = 2'd3; cfg_refi = 16'd1560; cfg_rfc = 16'd140; end
    end
  end

  function automatic logic [31:0] h(input int p, input int k, input int salt);
    logic [31:0] v = 32'(p * 7919 + k * 104729 + salt * 1299709) * 32'h9e3779b9;
    v ^= v >> 15; v *= 32'h2c1b3c6d; v ^= v >> 12; v *= 32'h297a2d39; v ^= v >> 15;
    return v;
  endfunction
  function automatic logic [REQ_W-1:0] rec(input int p, input int k);
    logic [REQ_W-1:0] r = '0;
    int o = 0;
    bit act = (mode == 1) ? (p == 3) : (mode == 2) ? 1'b1 : (h(p, k, 9) % 100 < 70);
    bit rd = act && (mode == 2 ? 1'b1 : (h(p, k, 1) % 100 < 45));
    bit wr = act && (mode == 2 ? 1'b1 : (h(p, k, 2) % 100 < 30));
    logic [63:0] blk = (mode == 3) ? 64'(h(p, k, 3) % 8) : 64'(h(p, k, 3) % 4096);
    logic [63:0] ra = (((blk << CHS) | 64'(p)) << 6), wa = ((((64'(h(p, k, 4) % 4096)) << CHS) | 64'(p)) << 6);
    if (mode == 3) wa = (((64'(h(p, k, 4) % 8) << CHS) | 64'(p)) << 6);
    r[o +: 1] = wr; o += 1;                          // awvalid
    r[o +: ADDR_W] = wa; o += ADDR_W;                // awaddr
    r[o +: ID_W] = ID_W'(h(p, k, 5) % 4); o += ID_W; // awid
    o += 8;                                          // awlen 0
    r[o +: 1] = wr; o += 1;                          // wvalid
    for (int w = 0; w < DATA_W / 32; w++) r[o + w * 32 +: 32] = h(p, k, 100 + w);
    o += DATA_W;                                     // wdata
    r[o +: DATA_W / 8] = {(DATA_W / 8){1'b1}}; o += DATA_W / 8;  // wstrb
    r[o +: 1] = 1'b1; o += 1;                        // wlast
    r[o +: 1] = rd; o += 1;                          // arvalid
    r[o +: ADDR_W] = ra; o += ADDR_W;                // araddr
    r[o +: ID_W] = ID_W'(h(p, k, 6) % 4); o += ID_W; // arid
    o += 8;                                          // arlen 0
    r[o +: 1] = (mode == 2) ? 1'b1 : (h(p, k, 7) % 100 < 85); o += 1;  // rready
    r[o +: 1] = (mode == 2) ? 1'b1 : (h(p, k, 8) % 100 < 85); o += 1;  // bready
    return r;
  endfunction

  // A record as the target sees it: R's data / id of copy x only with its rvalid, B's id only with bvalid.
  localparam RV_LO = 3 * NW, RD_LO = RV_LO + NC, RI_LO = RD_LO + NC * DATA_W + NC, BV_LO = RI_LO + NC * ID_W + NC * 2,
             BI_LO = BV_LO + 3;
  function automatic logic [RSP_W-1:0] seen(input logic [RSP_W-1:0] r);
    for (int x = 0; x < NC; x++)
      if (!r[RV_LO + x]) begin
        r[RD_LO + x * DATA_W +: DATA_W] = '0;
        r[RI_LO + x * ID_W +: ID_W] = '0;
      end
    if (!r[BV_LO]) r[BI_LO +: ID_W] = '0;
    return r;
  endfunction

  longint cyc = 0;
  always @(posedge clk) cyc <= cyc + 1;
  // Sides: 0 the reference, 1 the new fold, 2 the fold before (TB_OLD).
`ifdef TB_OLD
  localparam NS = 3;
`else
  localparam NS = 2;
`endif
  logic [RSP_W-1:0] rq [3][PORTS][$];  // records taken, per side and port
  int kk [3][PORTS], gg [3][PORTS];    // records sent, taken, per side and port

  // A side's simulator model: sender of REQ (causal, visiting) and receiver of RSP (per-port ready).
`define SIDE(S, I) \
  logic S``_req_valid, S``_req_ready, S``_req_treset, S``_rsp_valid, S``_rsp_ready; \
  logic [CW-1:0] S``_req_chan, S``_rsp_chan; logic [REQ_W-1:0] S``_req_bits; logic [RSP_W-1:0] S``_rsp_bits; \
  int S``_k [PORTS]; int S``_got [PORTS]; int S``_rot; bit S``_gap; bit [PORTS-1:0] S``_rr; \
  always_comb begin \
    S``_req_valid = 0; S``_req_chan = '0; S``_req_bits = '0; S``_req_treset = 0; \
    if (!S``_gap) \
      for (int j = 0; j < PORTS; j++) begin \
        automatic int p = (S``_rot + j) % PORTS; \
        if (!S``_req_valid && S``_k[p] < n && S``_got[p] >= S``_k[p] + late) begin \
          S``_req_valid = 1; S``_req_chan = CW'(p); S``_req_bits = rec(p, S``_k[p]); S``_req_treset = (S``_k[p] < 2); \
        end \
      end \
  end \
  assign S``_rsp_ready = S``_rr[S``_rsp_chan]; \
  always_comb for (int p = 0; p < PORTS; p++) begin kk[I][p] = S``_k[p]; gg[I][p] = S``_got[p]; end \
  always @(posedge clk) begin \
    S``_rot <= $urandom % PORTS; S``_gap <= ($urandom % 100) < gap; \
    for (int p = 0; p < PORTS; p++) if (($urandom % 100) < flip) S``_rr[p] <= ~S``_rr[p]; \
    if (reset) begin for (int p = 0; p < PORTS; p++) begin S``_k[p] <= 0; S``_got[p] <= 0; end S``_rr <= '1; end \
    else begin \
      if (S``_req_valid && S``_req_ready) S``_k[S``_req_chan] <= S``_k[S``_req_chan] + 1; \
      if (S``_rsp_valid && S``_rsp_ready) begin \
        S``_got[S``_rsp_chan] <= S``_got[S``_rsp_chan] + 1; rq[I][S``_rsp_chan].push_back(S``_rsp_bits); \
      end \
    end \
  end
  `SIDE(p, 0)
  `SIDE(f, 1)
`ifdef TB_OLD
  `SIDE(o, 2)
`endif

`define CFG .base(64'h0), .cfg_data_rate(16'd800), .cfg_core_clock(16'd400), .cfg_latency(16'd0), \
    .cfg_queue(16'd0), .cfg_rq(8'd32), .cfg_wq(8'd32), .cfg_wr_high(8'd26), .cfg_wr_low(8'd7), \
    .cfg_geom(CFG_GEOM), .cfg_t(CFG_T), .cfg_refresh(cfg_refresh), .cfg_refi(cfg_refi), .cfg_rfc(cfg_rfc)

  // 0: the reference, PORTS endpoints, a master and memory each.
  wire [PORTS-1:0] pm_awvalid, pm_awready, pm_wvalid, pm_wready, pm_wlast, pm_bvalid, pm_bready, pm_arvalid,
                   pm_arready, pm_rvalid, pm_rready;
  wire [PORTS*64-1:0] pm_awaddr, pm_araddr; wire [PORTS*8-1:0] pm_awlen, pm_arlen;
  wire [PORTS*DATA_W-1:0] pm_wdata, pm_rdata; wire [PORTS*DATA_W/8-1:0] pm_wstrb;
  wire p_idle, p_error, p_stall, f_idle, f_error, f_stall, x_error;
  wire [PORTS*8*64-1:0] p_stats, f_stats;
  foldsim_mem_par #(.PORTS(PORTS), .ID_W(ID_W), .DATA_W(DATA_W), .SPEC(SPEC), .CH_SHIFT(CHS)) par (
    .clk, .reset, `CFG, .stats(p_stats), .idle(p_idle), .error(p_error), .stall(p_stall),
    .req_valid(p_req_valid), .req_ready(p_req_ready), .req_chan(p_req_chan), .req_treset(p_req_treset),
    .req_bits(p_req_bits), .rsp_valid(p_rsp_valid), .rsp_ready(p_rsp_ready), .rsp_chan(p_rsp_chan),
    .rsp_bits(p_rsp_bits),
    .m_awvalid(pm_awvalid), .m_awready(pm_awready), .m_awaddr(pm_awaddr), .m_awlen(pm_awlen),
    .m_wvalid(pm_wvalid), .m_wready(pm_wready), .m_wdata(pm_wdata), .m_wstrb(pm_wstrb), .m_wlast(pm_wlast),
    .m_bvalid(pm_bvalid), .m_bready(pm_bready), .m_arvalid(pm_arvalid), .m_arready(pm_arready),
    .m_araddr(pm_araddr), .m_arlen(pm_arlen), .m_rvalid(pm_rvalid), .m_rready(pm_rready), .m_rdata(pm_rdata));
  for (genvar p = 0; p < PORTS; ++p) begin : g_pm
    axi_mem #(DATA_W) m(.clk, .reset, .lat,
      .awvalid(pm_awvalid[p]), .awready(pm_awready[p]), .awaddr(pm_awaddr[p*64 +: 64]),
      .wvalid(pm_wvalid[p]), .wready(pm_wready[p]), .wdata(pm_wdata[p*DATA_W +: DATA_W]),
      .wstrb(pm_wstrb[p*DATA_W/8 +: DATA_W/8]), .bvalid(pm_bvalid[p]), .bready(pm_bready[p]),
      .arvalid(pm_arvalid[p]), .arready(pm_arready[p]), .araddr(pm_araddr[p*64 +: 64]),
      .rvalid(pm_rvalid[p]), .rready(pm_rready[p]), .rdata(pm_rdata[p*DATA_W +: DATA_W]));
  end

  // 1: the folded engine without the registered boundary, and 2: with it (+ its RSP stage). A master each.
`define FOLDM(S) \
  wire S``m_awvalid, S``m_awready, S``m_wvalid, S``m_wready, S``m_wlast, S``m_bvalid, S``m_bready, S``m_arvalid, \
       S``m_arready, S``m_rvalid, S``m_rready; \
  wire [63:0] S``m_awaddr, S``m_araddr; wire [7:0] S``m_awlen, S``m_arlen; \
  wire [DATA_W-1:0] S``m_wdata, S``m_rdata; wire [DATA_W/8-1:0] S``m_wstrb; \
  axi_mem #(DATA_W) S``mem(.clk, .reset, .lat, \
    .awvalid(S``m_awvalid), .awready(S``m_awready), .awaddr(S``m_awaddr), .wvalid(S``m_wvalid), .wready(S``m_wready), \
    .wdata(S``m_wdata), .wstrb(S``m_wstrb), .bvalid(S``m_bvalid), .bready(S``m_bready), .arvalid(S``m_arvalid), \
    .arready(S``m_arready), .araddr(S``m_araddr), .rvalid(S``m_rvalid), .rready(S``m_rready), .rdata(S``m_rdata));
`define FOLDP(S) \
    .m_awvalid(S``m_awvalid), .m_awready(S``m_awready), .m_awaddr(S``m_awaddr), .m_awlen(S``m_awlen), \
    .m_wvalid(S``m_wvalid), .m_wready(S``m_wready), .m_wdata(S``m_wdata), .m_wstrb(S``m_wstrb), .m_wlast(S``m_wlast), \
    .m_bvalid(S``m_bvalid), .m_bready(S``m_bready), .m_arvalid(S``m_arvalid), .m_arready(S``m_arready), \
    .m_araddr(S``m_araddr), .m_arlen(S``m_arlen), .m_rvalid(S``m_rvalid), .m_rready(S``m_rready), .m_rdata(S``m_rdata)
  `FOLDM(f)
  /* verilator lint_off PINCONNECTEMPTY */
`ifdef TB_OLD
  `FOLDM(o)
  wire o_idle, o_error, o_stall; wire [PORTS*8*64-1:0] o_stats;
  foldsim_mem_fold_old #(.PORTS(PORTS), .ID_W(ID_W), .DATA_W(DATA_W), .SPEC(SPEC)) old (
    .clk, .reset, `CFG, .stats(o_stats), .axi_stats(), .dbg(), .idle(o_idle), .error(o_error), .stall(o_stall),
    .req_valid(o_req_valid), .req_ready(o_req_ready), .req_chan(o_req_chan), .req_treset(o_req_treset),
    .req_bits(o_req_bits), .rsp_valid(o_rsp_valid), .rsp_ready(o_rsp_ready), .rsp_chan(o_rsp_chan),
    .rsp_bits(o_rsp_bits), `FOLDP(o));
`else
  wire o_error = 1'b0; wire [PORTS*8*64-1:0] o_stats = p_stats;
`endif
  wire f_ep_valid; wire [CW-1:0] f_ep_chan; wire [RSP_W-1:0] f_ep_bits;
  foldsim_mem_fold #(.PORTS(PORTS), .ID_W(ID_W), .DATA_W(DATA_W), .SPEC(SPEC)) fold (
    .clk, .reset, `CFG, .stats(f_stats), .axi_stats(), .dbg(), .idle(f_idle), .error(f_error), .stall(f_stall),
    .req_valid(f_req_valid), .req_ready(f_req_ready), .req_chan(f_req_chan), .req_treset(f_req_treset),
    .req_bits(f_req_bits), .rsp_valid(f_ep_valid), .rsp_chan(f_ep_chan), .rsp_bits(f_ep_bits), `FOLDP(f));
  /* verilator lint_on PINCONNECTEMPTY */
  foldsim_mem_xrsp #(.PORTS(PORTS), .RSP_W(RSP_W)) xrsp (
    .clk, .reset, .in_valid(f_ep_valid), .in_chan(f_ep_chan), .in_bits(f_ep_bits),
    .rsp_valid(f_rsp_valid), .rsp_ready(f_rsp_ready), .rsp_chan(f_rsp_chan), .rsp_bits(f_rsp_bits), .error(x_error));

  // Compare each port's records in order, the three sides.
  longint end_at [3] = '{0, 0, 0};
  int cmp_n [PORTS]; bit bad = 0; int errs = 0; bit err_seen = 0;
  // The most records a port held in the new side's REQ slots and RSP stage slots (the bound: 2 at +late=0, 1 at 1).
  int occ_q = 0, occ_s = 0;
  always @(posedge clk) if (!reset)
    for (int p = 0; p < PORTS; p++) begin
      if (int'(fold.q_v[p][0]) + int'(fold.q_v[p][1]) > occ_q) occ_q = int'(fold.q_v[p][0]) + int'(fold.q_v[p][1]);
      if (int'(xrsp.v[p][0]) + int'(xrsp.v[p][1]) > occ_s) occ_s = int'(xrsp.v[p][0]) + int'(xrsp.v[p][1]);
    end
  string nm [3] = '{"reference", "new fold", "old fold"};
  always @(posedge clk) if (!reset) begin
    if ((f_error || x_error) && !err_seen) begin
      err_seen = 1;
      $display("ERROR new side at host cycle %0d: fold error %b (overflow %b, turn %b, endpoints %b) xrsp error %b",
               cyc, f_error, fold.x_ovf, fold.x_turn, |fold.p_error, x_error);
    end
    for (int p = 0; p < PORTS; p++)
      while (rq[0][p].size() != 0 && rq[1][p].size() != 0 && (NS < 3 || rq[2][p].size() != 0)) begin
        for (int s = 1; s < NS; s++)
          if (!bad && seen(rq[0][p][0]) !== seen(rq[s][p][0])) begin
            $display("MISMATCH port %0d record %0d (host cycle %0d): %s %h.. reference %h..", p, cmp_n[p], cyc, nm[s],
                     rq[s][p][0][63:0], rq[0][p][0][63:0]);
            bad = 1;
          end
        for (int s = 0; s < NS; s++) void'(rq[s][p].pop_front());
        cmp_n[p]++;
      end
  end
  initial begin
    for (int p = 0; p < PORTS; p++) cmp_n[p] = 0;
    repeat (4) @(posedge clk); reset = 0;
    forever begin
      automatic int done = 0;
      automatic bit dn [3] = '{1, 1, 1};
      @(posedge clk);
      if (bad) begin $display("FAIL"); $finish; end
      // Done: every side has sent every record and taken the record after the last (RSP n, made after REQ n-1).
      for (int p = 0; p < PORTS; p++) begin
        automatic bit all = 1;
        for (int s = 0; s < NS; s++) if (!(kk[s][p] == n && gg[s][p] > n)) begin dn[s] = 0; all = 0; end
        if (all) done++;
      end
      for (int s = 0; s < NS; s++) if (dn[s] && end_at[s] == 0) end_at[s] = cyc;
      if (done == PORTS) begin
        longint st [8];
        repeat (2) @(posedge clk);
        for (int w = 0; w < 1000 && (p_stats !== f_stats || p_stats !== o_stats); w++) repeat (PORTS) @(posedge clk);
        for (int i = 0; i < 8; i++) st[i] = 0;
        for (int p = 0; p < PORTS; p++) begin
          if (rq[0][p].size() || rq[1][p].size() || rq[2][p].size()) begin
            $display("MISMATCH port %0d: records left reference %0d new %0d old %0d", p, rq[0][p].size(),
                     rq[1][p].size(), rq[2][p].size());
            bad = 1;
          end
          for (int i = 0; i < 8; i++) begin
            if (p_stats[(p * 8 + i) * 64 +: 64] !== f_stats[(p * 8 + i) * 64 +: 64] ||
                p_stats[(p * 8 + i) * 64 +: 64] !== o_stats[(p * 8 + i) * 64 +: 64]) begin
              $display("MISMATCH stats port %0d counter %0d: new %0d old %0d reference %0d", p, i,
                       f_stats[(p * 8 + i) * 64 +: 64], o_stats[(p * 8 + i) * 64 +: 64], p_stats[(p * 8 + i) * 64 +: 64]);
              bad = 1;
            end
            st[i] += p_stats[(p * 8 + i) * 64 +: 64];
          end
        end
        if (err_seen || p_error || o_error) begin
          $display("ERROR: new side error %b, reference %b, old %b", err_seen, p_error, o_error); bad = 1;
        end
        if (bad) begin $display("FAIL"); $finish; end
        $display("PASS %0d records x %0d ports, %0d sides identical, in %0d host cycles (done at: reference %0d new %0d old %0d; new side: slots held REQ %0d RSP %0d); reads %0d writes %0d hits %0d misses %0d conflicts %0d refreshes %0d",
                 n + 1, PORTS, NS, cyc, end_at[0], end_at[1], end_at[2], occ_q, occ_s, st[0], st[1], st[2], st[3], st[4], st[6]);
        $finish;
      end
      if (cyc > 64'(n) * 64'd1000) begin
        $display("TIMEOUT at host cycle %0d", cyc);
        for (int p = 0; p < PORTS; p++)
          $display("  port %0d: sent / taken reference %0d / %0d, new %0d / %0d, old %0d / %0d", p, kk[0][p], gg[0][p],
                   kk[1][p], gg[1][p], kk[2][p], gg[2][p]);
        $display("FAIL"); $finish;
      end
    end
  end
endmodule
