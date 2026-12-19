// The target's AXI4-Lite control port (foldsim_tctl) and its host-memory master (foldsim_hmem) against a model target
// that runs in target cycles behind token channels: it takes a cycle's inputs once each channel has one (channels
// taking tokens at random), and its outputs reach the endpoints later, each channel at random, up to +lag cycles
// behind its inputs (a folded target's lag). The target is an AXI4-Lite register file (ready and answers at random)
// and an AXI4 master that writes bursts of 1 to 16 beats into host memory and reads each back. The host side: the
// control port's accesses, window and not; the kernel's master into a stressed memory (axi_stress_mem).
// Checks: every window access gets the register's value (AXI-Lite valid held until ready, never repeated), other
// accesses pass on; every read returns what was written, ids and RLAST right, a read's first beat no sooner than
// LATENCY target cycles after its AR, a B no sooner than LATENCY after the burst's last beat.
`timescale 1ns/1ps
module tb;
    localparam IDW = 3, DW = 512, LAT = 12, SLOT = 576;
    reg clk = 0;
    always #1 clk = ~clk;
    reg reset = 1;
    int lag = 3, tstall = 20, ops = 40, accs = 60, errors = 0;
    longint now = 0;
    always @(posedge clk) now <= now + 1;

    // ---- Token channels: into the target (the endpoints' outputs) and out of it ----
    localparam NTI = 20, NTO = 22;
    wire             tin_valid [NTI];
    reg              tin_ready [NTI];
    wire [SLOT-1:0]  tin_bits  [NTI];
    reg              tout_valid [NTO];
    wire             tout_ready [NTO];
    reg  [SLOT-1:0]  tout_bits  [NTO];

    // ---- The host's control port ----
    reg         s_awvalid = 0, s_wvalid = 0, s_arvalid = 0;
    reg  [15:0] s_awaddr, s_araddr;
    reg  [31:0] s_wdata;
    wire        s_awready, s_wready, s_bvalid, s_arready, s_rvalid;
    wire [31:0] s_rdata;
    wire        m_awvalid, m_wvalid, m_arvalid, m_bready, m_rready;
    wire [15:0] m_awaddr, m_araddr;
    wire [31:0] m_wdata;
    reg         m_bvalid = 0, m_rvalid = 0;
    reg  [31:0] m_rdata;
    reg         m_awg = 0, m_wg = 0;
    // What passes on: writes taken, reads answered with their address.
    always @(posedge clk) begin
        if (m_awvalid) m_awg <= 1;
        if (m_wvalid) m_wg <= 1;
        if (m_awg & m_wg & ~m_bvalid) begin m_bvalid <= 1; m_awg <= 0; m_wg <= 0; end
        if (m_bvalid & m_bready) m_bvalid <= 0;
        if (m_arvalid & ~m_rvalid) begin m_rvalid <= 1; m_rdata <= 32'hA500_0000 | 32'(m_araddr); end
        if (m_rvalid & m_rready) m_rvalid <= 0;
    end

    foldsim_tctl #(.ADDR_W (16), .T_ADDR_W (16), .T_DATA_W (32)) tctl (
        .clk (clk), .reset (reset),
        .s_awvalid (s_awvalid), .s_awready (s_awready), .s_awaddr (s_awaddr),
        .s_wvalid (s_wvalid), .s_wready (s_wready), .s_wdata (s_wdata),
        .s_bvalid (s_bvalid), .s_bready (1'b1),
        .s_arvalid (s_arvalid), .s_arready (s_arready), .s_araddr (s_araddr),
        .s_rvalid (s_rvalid), .s_rready (1'b1), .s_rdata (s_rdata),
        .m_awvalid (m_awvalid), .m_awready (1'b1), .m_awaddr (m_awaddr),
        .m_wvalid (m_wvalid), .m_wready (1'b1), .m_wdata (m_wdata),
        .m_bvalid (m_bvalid), .m_bready (m_bready),
        .m_arvalid (m_arvalid), .m_arready (~m_rvalid), .m_araddr (m_araddr),
        .m_rvalid (m_rvalid), .m_rready (m_rready), .m_rdata (m_rdata),
        .awvalid_valid (tin_valid[0]), .awvalid_ready (tin_ready[0]), .awvalid_bits (tin_bits[0][0]),
        .awaddr_valid  (tin_valid[1]), .awaddr_ready  (tin_ready[1]), .awaddr_bits  (tin_bits[1][15:0]),
        .wvalid_valid  (tin_valid[2]), .wvalid_ready  (tin_ready[2]), .wvalid_bits  (tin_bits[2][0]),
        .wdata_valid   (tin_valid[3]), .wdata_ready   (tin_ready[3]), .wdata_bits   (tin_bits[3][31:0]),
        .wstrb_valid   (tin_valid[4]), .wstrb_ready   (tin_ready[4]), .wstrb_bits   (tin_bits[4][3:0]),
        .bready_valid  (tin_valid[5]), .bready_ready  (tin_ready[5]), .bready_bits  (tin_bits[5][0]),
        .arvalid_valid (tin_valid[6]), .arvalid_ready (tin_ready[6]), .arvalid_bits (tin_bits[6][0]),
        .araddr_valid  (tin_valid[7]), .araddr_ready  (tin_ready[7]), .araddr_bits  (tin_bits[7][15:0]),
        .rready_valid  (tin_valid[8]), .rready_ready  (tin_ready[8]), .rready_bits  (tin_bits[8][0]),
        .awready_valid (tout_valid[0]), .awready_ready (tout_ready[0]), .awready_bits (tout_bits[0][0]),
        .wready_valid  (tout_valid[1]), .wready_ready  (tout_ready[1]), .wready_bits  (tout_bits[1][0]),
        .bvalid_valid  (tout_valid[2]), .bvalid_ready  (tout_ready[2]), .bvalid_bits  (tout_bits[2][0]),
        .bresp_valid   (tout_valid[3]), .bresp_ready   (tout_ready[3]), .bresp_bits   (tout_bits[3][1:0]),
        .arready_valid (tout_valid[4]), .arready_ready (tout_ready[4]), .arready_bits (tout_bits[4][0]),
        .rvalid_valid  (tout_valid[5]), .rvalid_ready  (tout_ready[5]), .rvalid_bits  (tout_bits[5][0]),
        .rdata_valid   (tout_valid[6]), .rdata_ready   (tout_ready[6]), .rdata_bits   (tout_bits[6][31:0]),
        .rresp_valid   (tout_valid[7]), .rresp_ready   (tout_ready[7]), .rresp_bits   (tout_bits[7][1:0])
    );
    for (genvar k = 0; k < 9; ++k) begin : g_tin_pad
        if (k == 0 || k == 2 || k == 5 || k == 6 || k == 8) begin : g1
            assign tin_bits[k][SLOT-1:1] = '0;
        end else if (k == 1 || k == 7) begin : g16
            assign tin_bits[k][SLOT-1:16] = '0;
        end else if (k == 3) begin : g32
            assign tin_bits[k][SLOT-1:32] = '0;
        end else begin : g4
            assign tin_bits[k][SLOT-1:4] = '0;
        end
    end

    // ---- The host-memory endpoint and the memory behind its master ----
    wire        h_awvalid, h_awready, h_wvalid, h_wready, h_wlast, h_bvalid, h_bready;
    wire        h_arvalid, h_arready, h_rvalid, h_rready, h_rlast;
    wire [63:0] h_awaddr, h_araddr;
    wire [0:0]  h_awid, h_arid, h_bid, h_rid;
    wire [7:0]  h_awlen, h_arlen;
    wire [DW-1:0] h_wdata, h_rdata;
    wire [DW/8-1:0] h_wstrb;
    wire        hmem_error, hmem_idle;
    int         mem_pending, mem_errors;
    foldsim_hmem #(.ID_W (IDW), .DATA_W (DW), .LATENCY (LAT), .BURST (16)) hmem (
        .clk (clk), .reset (reset), .error (hmem_error), .idle (hmem_idle),
        .awvalid_valid (tout_valid[8]),  .awvalid_ready (tout_ready[8]),  .awvalid_bits (tout_bits[8][0]),
        .awaddr_valid  (tout_valid[9]),  .awaddr_ready  (tout_ready[9]),  .awaddr_bits  (tout_bits[9][63:0]),
        .awid_valid    (tout_valid[10]), .awid_ready    (tout_ready[10]), .awid_bits    (tout_bits[10][IDW-1:0]),
        .awlen_valid   (tout_valid[11]), .awlen_ready   (tout_ready[11]), .awlen_bits   (tout_bits[11][7:0]),
        .wvalid_valid  (tout_valid[12]), .wvalid_ready  (tout_ready[12]), .wvalid_bits  (tout_bits[12][0]),
        .wdata_valid   (tout_valid[13]), .wdata_ready   (tout_ready[13]), .wdata_bits   (tout_bits[13][DW-1:0]),
        .wstrb_valid   (tout_valid[14]), .wstrb_ready   (tout_ready[14]), .wstrb_bits   (tout_bits[14][DW/8-1:0]),
        .wlast_valid   (tout_valid[15]), .wlast_ready   (tout_ready[15]), .wlast_bits   (tout_bits[15][0]),
        .arvalid_valid (tout_valid[16]), .arvalid_ready (tout_ready[16]), .arvalid_bits (tout_bits[16][0]),
        .araddr_valid  (tout_valid[17]), .araddr_ready  (tout_ready[17]), .araddr_bits  (tout_bits[17][63:0]),
        .arid_valid    (tout_valid[18]), .arid_ready    (tout_ready[18]), .arid_bits    (tout_bits[18][IDW-1:0]),
        .arlen_valid   (tout_valid[19]), .arlen_ready   (tout_ready[19]), .arlen_bits   (tout_bits[19][7:0]),
        .rready_valid  (tout_valid[20]), .rready_ready  (tout_ready[20]), .rready_bits  (tout_bits[20][0]),
        .bready_valid  (tout_valid[21]), .bready_ready  (tout_ready[21]), .bready_bits  (tout_bits[21][0]),
        .awready_valid (tin_valid[9]),  .awready_ready (tin_ready[9]),  .awready_bits (tin_bits[9][0]),
        .wready_valid  (tin_valid[10]), .wready_ready  (tin_ready[10]), .wready_bits  (tin_bits[10][0]),
        .arready_valid (tin_valid[11]), .arready_ready (tin_ready[11]), .arready_bits (tin_bits[11][0]),
        .rvalid_valid  (tin_valid[12]), .rvalid_ready  (tin_ready[12]), .rvalid_bits  (tin_bits[12][0]),
        .rdata_valid   (tin_valid[13]), .rdata_ready   (tin_ready[13]), .rdata_bits   (tin_bits[13][DW-1:0]),
        .rlast_valid   (tin_valid[14]), .rlast_ready   (tin_ready[14]), .rlast_bits   (tin_bits[14][0]),
        .rid_valid     (tin_valid[15]), .rid_ready     (tin_ready[15]), .rid_bits     (tin_bits[15][IDW-1:0]),
        .rresp_valid   (tin_valid[16]), .rresp_ready   (tin_ready[16]), .rresp_bits   (tin_bits[16][1:0]),
        .bvalid_valid  (tin_valid[17]), .bvalid_ready  (tin_ready[17]), .bvalid_bits  (tin_bits[17][0]),
        .bid_valid     (tin_valid[18]), .bid_ready     (tin_ready[18]), .bid_bits     (tin_bits[18][IDW-1:0]),
        .bresp_valid   (tin_valid[19]), .bresp_ready   (tin_ready[19]), .bresp_bits   (tin_bits[19][1:0]),
        .m_awvalid (h_awvalid), .m_awready (h_awready), .m_awaddr (h_awaddr), .m_awid (h_awid), .m_awlen (h_awlen),
        .m_wvalid (h_wvalid), .m_wready (h_wready), .m_wdata (h_wdata), .m_wstrb (h_wstrb), .m_wlast (h_wlast),
        .m_bvalid (h_bvalid), .m_bready (h_bready),
        .m_arvalid (h_arvalid), .m_arready (h_arready), .m_araddr (h_araddr), .m_arid (h_arid), .m_arlen (h_arlen),
        .m_rvalid (h_rvalid), .m_rready (h_rready), .m_rdata (h_rdata)
    );
    assign tin_bits[9][SLOT-1:1] = '0;   assign tin_bits[10][SLOT-1:1] = '0;  assign tin_bits[11][SLOT-1:1] = '0;
    assign tin_bits[12][SLOT-1:1] = '0;  assign tin_bits[13][SLOT-1:DW] = '0; assign tin_bits[14][SLOT-1:1] = '0;
    assign tin_bits[15][SLOT-1:IDW] = '0; assign tin_bits[16][SLOT-1:2] = '0; assign tin_bits[17][SLOT-1:1] = '0;
    assign tin_bits[18][SLOT-1:IDW] = '0; assign tin_bits[19][SLOT-1:2] = '0;
    axi_stress_mem #(.ID_W (1), .DW (DW), .BASE (0), .NAME ("host")) host_mem (
        .clk (clk), .dead (1'b0),
        .awvalid (h_awvalid), .awready (h_awready), .awaddr (h_awaddr), .awid (h_awid), .awlen (h_awlen),
        .wvalid (h_wvalid), .wready (h_wready), .wdata (h_wdata), .wstrb (h_wstrb), .wlast (h_wlast),
        .bvalid (h_bvalid), .bready (h_bready), .bid (h_bid),
        .arvalid (h_arvalid), .arready (h_arready), .araddr (h_araddr), .arid (h_arid), .arlen (h_arlen),
        .rvalid (h_rvalid), .rready (h_rready), .rdata (h_rdata), .rlast (h_rlast), .rid (h_rid),
        .pending (mem_pending), .errors (mem_errors)
    );

    // ---- The model target ----
    reg [SLOT-1:0] qin  [NTI][$];
    reg [SLOT-1:0] qout [NTO][$];
    // AXI4-Lite register file: ready and answers at random, registered.
    reg [31:0] regs [64];
    reg        s_awr = 0, s_wr = 0, s_bv = 0, s_arr = 0, s_rv = 0, got_aw = 0, got_w = 0;
    reg [15:0] aw_a;
    reg [31:0] w_d, s_rd;
    reg        prev_awv = 0, prev_wv = 0, prev_arv = 0;
    reg [15:0] prev_awa, prev_ara;
    // AXI4 master: op k writes burst k (len+1 beats, id k % 8) at k * 4 KiB, waits for B, reads it back.
    int        k = 0, phase = 0, wbeat = 0, rbeat = 0, len = 0;
    reg        aw_done = 0, ar_done = 0, wv_r = 0, rr_r = 1, br_r = 1;
    longint    tcyc = 0, ar_at = 0, wl_at = -1;
    function automatic [DW-1:0] pat(input int op, input int beat);
        for (int j = 0; j < DW / 32; ++j) pat[j*32 +: 32] = 32'(op * 7919 + beat * 104729 + j * 31) ^ 32'h5A5A_0000;
    endfunction

    task automatic step();
        reg [SLOT-1:0] in [NTI];
        reg [SLOT-1:0] out [NTO];
        for (int i = 0; i < NTI; ++i) in[i] = qin[i].pop_front();
        for (int i = 0; i < NTO; ++i) out[i] = '0;
        // AXI4-Lite slave's outputs: its registers.
        out[0][0] = s_awr; out[1][0] = s_wr; out[2][0] = s_bv; out[4][0] = s_arr; out[5][0] = s_rv;
        out[6][31:0] = s_rd;
        if (prev_awv && !(in[0][0] && in[1][15:0] == prev_awa)) begin
            $display("FAIL: AWVALID withdrawn or changed at target cycle %0d", tcyc); errors++;
        end
        if (prev_wv && !in[2][0]) begin $display("FAIL: WVALID withdrawn at target cycle %0d", tcyc); errors++; end
        if (prev_arv && !(in[6][0] && in[7][15:0] == prev_ara)) begin
            $display("FAIL: ARVALID withdrawn or changed at target cycle %0d", tcyc); errors++;
        end
        prev_awv = in[0][0] & ~s_awr; prev_awa = in[1][15:0];
        prev_wv  = in[2][0] & ~s_wr;
        prev_arv = in[6][0] & ~s_arr; prev_ara = in[7][15:0];
        if (in[0][0] & s_awr) begin got_aw = 1; aw_a = in[1][15:0]; end
        if (in[2][0] & s_wr) begin got_w = 1; w_d = in[3][31:0]; end
        if (s_bv & in[5][0]) s_bv = 0;
        if (got_aw & got_w & ~s_bv & ($urandom % 100 >= 30)) begin
            regs[aw_a[7:2]] = w_d; got_aw = 0; got_w = 0; s_bv = 1;
        end
        if (s_rv & in[8][0]) s_rv = 0;
        if (in[6][0] & s_arr) begin s_rd = regs[in[7][7:2]]; s_rv = 1; end
        s_awr = ~got_aw & ($urandom % 100 >= 40);
        s_wr  = ~got_w & ($urandom % 100 >= 40);
        s_arr = ~s_rv & ($urandom % 100 >= 40);

        // AXI4 master's outputs: from its state.
        out[8][0] = (phase == 0) & ~aw_done;
        out[9][63:0] = 64'(k) << 12;
        out[10][IDW-1:0] = IDW'(k % 8);
        out[11][7:0] = 8'(len);
        out[12][0] = (phase == 0) & wv_r & (wbeat <= len);
        out[13][DW-1:0] = pat(k, wbeat);
        out[14][DW/8-1:0] = '1;
        out[15][0] = (wbeat == len);
        out[16][0] = (phase == 2) & ~ar_done;
        out[17][63:0] = 64'(k) << 12;
        out[18][IDW-1:0] = IDW'((k + 3) % 8);
        out[19][7:0] = 8'(len);
        out[20][0] = rr_r;
        out[21][0] = br_r;
        if (phase < 4) begin
            // Inputs from the endpoint: awready 9, wready 10, arready 11, rvalid 12, rdata 13, rlast 14, rid 15,
            // bvalid 17, bid 18.
            if (out[8][0] & in[9][0]) aw_done = 1;
            if (out[12][0] & in[10][0]) begin
                if (wbeat == len) wl_at = tcyc;
                wbeat++;
            end
            if (in[17][0] & br_r) begin
                if (phase != 1 || wbeat <= len || !aw_done) begin
                    $display("FAIL: a B before its burst at target cycle %0d", tcyc); errors++;
                end else begin
                    if (in[18][IDW-1:0] != IDW'(k % 8)) begin $display("FAIL: BID %0d for %0d", in[18][IDW-1:0], k % 8); errors++; end
                    if (tcyc - wl_at < LAT) begin $display("FAIL: B %0d cycles after WLAST", tcyc - wl_at); errors++; end
                    phase = 2;
                end
            end
            if (phase == 0 && aw_done && wbeat > len) phase = 1;
            if (out[16][0] & in[11][0]) begin ar_done = 1; ar_at = tcyc; end
            if (in[12][0] & rr_r) begin
                if (phase != 2 || !ar_done) begin
                    $display("FAIL: an R beat with no read at target cycle %0d", tcyc); errors++;
                end else begin
                    if (rbeat == 0 && tcyc - ar_at < LAT) begin $display("FAIL: R %0d cycles after AR", tcyc - ar_at); errors++; end
                    if (in[13][DW-1:0] != pat(k, rbeat)) begin $display("FAIL: op %0d beat %0d data", k, rbeat); errors++; end
                    if (in[15][IDW-1:0] != IDW'((k + 3) % 8)) begin $display("FAIL: RID for op %0d", k); errors++; end
                    if (in[14][0] != (rbeat == len)) begin $display("FAIL: RLAST op %0d beat %0d", k, rbeat); errors++; end
                    rbeat++;
                    if (rbeat > len) begin
                        k++;
                        phase = (k == ops) ? 4 : 0;
                        aw_done = 0; ar_done = 0; wbeat = 0; rbeat = 0; len = int'($urandom % 16);
                    end
                end
            end
            wv_r = ($urandom % 100 >= 30);
            rr_r = ($urandom % 100 >= 30);
            br_r = ($urandom % 100 >= 30);
        end
        for (int i = 0; i < NTO; ++i) qout[i].push_back(out[i]);
        tcyc++;
    endtask

    always @(posedge clk) begin
        if (!reset) begin
            bit can;
            for (int i = 0; i < NTI; ++i)
                if (tin_valid[i] & tin_ready[i]) qin[i].push_back(tin_bits[i]);
            for (int i = 0; i < NTO; ++i)
                if (tout_valid[i] & tout_ready[i]) void'(qout[i].pop_front());
            can = 1;
            for (int i = 0; i < NTI; ++i) if (qin[i].size() == 0) can = 0;
            for (int i = 0; i < NTO; ++i) if (qout[i].size() > lag) can = 0;
            if (can && ($urandom % 100 >= tstall)) step();
            for (int i = 0; i < NTI; ++i) tin_ready[i] <= (qin[i].size() < 2) && ($urandom % 100 >= tstall);
            for (int i = 0; i < NTO; ++i) begin
                tout_valid[i] <= (qout[i].size() != 0) && (tout_valid[i] && !tout_ready[i] || ($urandom % 100 >= tstall));
                tout_bits[i]  <= (qout[i].size() != 0) ? qout[i][0] : '0;
            end
        end else begin
            for (int i = 0; i < NTI; ++i) tin_ready[i] <= 0;
            for (int i = 0; i < NTO; ++i) tout_valid[i] <= 0;
        end
    end

    // ---- The host: window writes and reads, and accesses passed on ----
    reg [31:0] shadow [64];
    task automatic wr(input [15:0] a, input [31:0] d);
        @(posedge clk); s_awvalid <= 1; s_awaddr <= a; s_wvalid <= 1; s_wdata <= d;
        fork
            begin @(posedge clk iff s_awready); s_awvalid <= 0; end
            begin @(posedge clk iff s_wready); s_wvalid <= 0; end
        join
        @(posedge clk iff s_bvalid);
    endtask
    task automatic rd(input [15:0] a, output [31:0] d);
        @(posedge clk); s_arvalid <= 1; s_araddr <= a;
        @(posedge clk iff s_arready); s_arvalid <= 0;
        @(posedge clk iff s_rvalid); d = s_rdata;
    endtask
    int wins = 0, passes = 0;
    initial begin
        repeat (400000) @(posedge clk);
        $display("TIMEOUT: op %0d phase %0d, %0d host accesses", k, phase, wins + passes);
        $finish;
    end
    initial begin
        reg [31:0] d;
        void'($value$plusargs("lag=%d", lag));
        void'($value$plusargs("tstall=%d", tstall));
        void'($value$plusargs("ops=%d", ops));
        for (int i = 0; i < 64; ++i) begin regs[i] = 32'hDEAD_0000 | i; shadow[i] = regs[i]; end
        len = 3;
        repeat (4) @(posedge clk);
        reset <= 0;
        for (int n = 0; n < accs; ++n) begin
            int r, i;
            r = int'($urandom % 3); i = int'($urandom % 64);
            if (r == 0) begin
                d = $urandom; wr(16'h8000 | 16'(i * 4), d); shadow[i] = d; wins++;
            end else if (r == 1) begin
                rd(16'h8000 | 16'(i * 4), d); wins++;
                if (d != shadow[i]) begin $display("FAIL: window reg %0d read %h, wrote %h", i, d, shadow[i]); errors++; end
            end else begin
                rd(16'(i * 4), d); passes++;
                if (d != (32'hA500_0000 | 32'(i * 4))) begin $display("FAIL: pass-on read %h", d); errors++; end
                wr(16'h0010, d); passes++;
            end
        end
        wait (phase == 4);
        repeat (100) @(posedge clk);
        if (hmem_error) begin $display("FAIL: hmem error"); errors++; end
        errors += mem_errors;
        if (errors == 0) $display("PASS: %0d window, %0d passed on, %0d bursts, %0d target cycles", wins, passes, ops, tcyc);
        else $display("FAILED: %0d errors", errors);
        $finish;
    end
endmodule
