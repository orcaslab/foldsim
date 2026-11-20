// tb_vmem_engine.sv: foldsim_vmem_engine against a step-ordered reference memory.
// The simulator side issues a random read and/or write a step (random addresses in a small region, so rows
// repeat), steps only while `ready` and at random otherwise; every read's beat must land exactly L steps later
// and equal the reference memory after every write of the steps up to and including its own.
// The AXI slave applies a write when it sends its B and samples a read when it accepts AR, each after a random
// latency (LMAX), in order (one id), with random ready stalls: a read that left before an earlier write's B
// would read the old beat. Writes keep the engine's contract (a row written no earlier than L steps after
// its latest read).
// Plusargs: +seed= +steps= +lmax= +stall= (percent) +prd= +pwr= (percent of steps with a read / write).
`timescale 1ns/1ps
module tb_vmem_engine;
    localparam LANE = 64;   // narrow beats keep the test fast; the engine is width-generic
    localparam BW = `ifdef TB_BW `TB_BW `else 8 `endif;
    localparam HOT = `ifdef TB_HOT `TB_HOT `else 32 `endif;   // rows the writes (and half the reads) go to
    localparam D = `TB_D, L = `TB_L;
    reg clk = 0, reset = 1;
    always #1 clk = !clk;
    reg step, rd_valid, wr_valid, fw_valid;
    reg [$clog2(D)-1:0] fw_gap;
    reg [LANE-1:0] fw_data;
    reg [BW-1:0] rd_beat, wr_beat;
    reg [LANE-1:0] wr_data;
    wire ready, land_valid, idle;
    wire [LANE-1:0] land_data;
    wire m_awvalid, m_wvalid, m_wlast, m_bready, m_arvalid, m_rready;
    reg m_awready, m_wready, m_bvalid, m_arready, m_rvalid;
    wire [63:0] m_awaddr, m_araddr;
    wire [7:0] m_awlen, m_arlen;
    wire [LANE-1:0] m_wdata;
    wire [LANE/8-1:0] m_wstrb;
    reg [LANE-1:0] m_rdata;
    foldsim_vmem_engine #(.LANE(LANE), .BW(BW), .D(D), .L(L), .RQ(`TB_RQ), .WQ(16), .OUT(`TB_OUT), .CW(12), .FENCE(`ifdef TB_FENCE `TB_FENCE `else 0 `endif)) dut (
        .clk(clk), .reset(reset), .step(step), .rd_valid(rd_valid), .rd_beat(rd_beat), .wr_valid(wr_valid),
        .wr_beat(wr_beat), .wr_data(wr_data), .wr_strb({(LANE/8){1'b1}}),
        .fw_valid(fw_valid), .fw_gap(fw_gap), .fw_data(fw_data), .ready(ready), .land_valid(land_valid),
        .land_data(land_data), .idle(idle), .base(64'h0),
        .m_awvalid(m_awvalid), .m_awready(m_awready), .m_awaddr(m_awaddr), .m_awlen(m_awlen), .m_wvalid(m_wvalid),
        .m_wready(m_wready), .m_wdata(m_wdata), .m_wstrb(m_wstrb), .m_wlast(m_wlast), .m_bvalid(m_bvalid),
        .m_bready(m_bready), .m_arvalid(m_arvalid), .m_arready(m_arready), .m_araddr(m_araddr), .m_arlen(m_arlen),
        .m_rvalid(m_rvalid), .m_rready(m_rready), .m_rdata(m_rdata));

    int seed, steps, lmax, stall, prd, pwr, pfw;
    // Landings claimed by step (a read's at its step + L, a forward's at its step + gap): one a step.
    bit            claimed [int];
    reg [LANE-1:0] fwd_d [int];
    reg [LANE-1:0] mem [1 << BW];       // the slave's memory
    reg [LANE-1:0] ref_m [1 << BW];     // the reference (step order)
    int            last_rd [1 << BW];   // each row's latest read step
    int            last_wr [1 << BW];   // each row's latest write step
    localparam FEN = `ifdef TB_FENCE `TB_FENCE `else 0 `endif;
    // Expected landings by step (valid, data), a ring deeper than L.
    reg            exp_v [1 << 16];
    reg [LANE-1:0] exp_d [1 << 16];
    // Slave queues: writes (addr, data, due time), reads (addr, due time).
    int wq_a [$]; reg [LANE-1:0] wq_d [$]; longint wq_t [$];
    reg [LANE-1:0] rq_d [$]; longint rq_t [$];
    reg aw_seen, w_seen; int aw_a; reg [LANE-1:0] w_d;
    longint now = 0;
    int q = 0, errors = 0, landed = 0, reads = 0, writes = 0;
    longint cycles = 0;

    initial begin
        if (!$value$plusargs("seed=%d", seed)) seed = 1;
        if (!$value$plusargs("steps=%d", steps)) steps = 20000;
        if (!$value$plusargs("lmax=%d", lmax)) lmax = 50;
        if (!$value$plusargs("stall=%d", stall)) stall = 20;
        if (!$value$plusargs("prd=%d", prd)) prd = 70;
        if (!$value$plusargs("pwr=%d", pwr)) pwr = 70;
        if (!$value$plusargs("pfw=%d", pfw)) pfw = 0;
        void'($urandom(seed));
        for (int i = 0; i < (1 << BW); ++i) begin mem[i] = '0; ref_m[i] = '0; last_rd[i] = -1000000; last_wr[i] = -1000000; end
        for (int i = 0; i < (1 << 16); ++i) exp_v[i] = 0;
        step = 0; rd_valid = 0; wr_valid = 0; rd_beat = 0; wr_beat = 0; wr_data = 0;
        fw_valid = 0; fw_gap = 4; fw_data = 0;
        m_awready = 0; m_wready = 0; m_bvalid = 0; m_arready = 0; m_rvalid = 0; m_rdata = 0;
        aw_seen = 0; w_seen = 0;
        repeat (4) @(posedge clk);
        #0.1 reset = 0;
        while (q < steps + L + 8) begin
            @(negedge clk);
            if (cycles > 200 * longint'(steps) + 100000) begin
                $display("FAIL hang: step %0d at cycle %0d", q, cycles); $finish;
            end
            // Simulator: decide this cycle's step.
            step = ready && (($urandom % 100) >= stall);
            rd_valid = (q < steps) && (($urandom % 100) < prd);
            wr_valid = (q < steps) && (($urandom % 100) < pwr);
            rd_beat = BW'($urandom); wr_beat = BW'($urandom % HOT);
            if (($urandom % 2) == 0) rd_beat = BW'($urandom % HOT);
            wr_data = {$urandom, $urandom};
            // The engine's contract (the compiler's schedule): a row is written no earlier than L steps after
            // its latest read was issued (the read has landed and been consumed); a read after a write needs
            // no distance (the engine's fence).
            if (q - last_rd[wr_beat] < L) wr_valid = 0;
            // A forward (no HBM trip) to a later step's landing, gap 4 .. D-1, or a read: one landing a step.
            fw_valid = (q < steps) && (($urandom % 100) < pfw);
            fw_gap = 4 + ($urandom % (D - 4));
            fw_data = {$urandom, $urandom};
            if (fw_valid && claimed.exists(q + int'(fw_gap))) fw_valid = 0;
            if (rd_valid && claimed.exists(q + L)) rd_valid = 0;
            // FENCE > 0 (the compiler's guarantee): a row is read from HBM only FENCE or more steps after its
            // last write (a nearer one is forwarded); this step's write counts as a write now.
            if (FEN > 0 && rd_valid && (q - last_wr[rd_beat] < FEN || (wr_valid && wr_beat == rd_beat))) rd_valid = 0;
            if (fw_valid && rd_valid && int'(fw_gap) == L) rd_valid = 0;
            if (step) begin
                // Check the landing due now (issued L steps ago).
                if (fwd_d.exists(q)) begin
                    landed++;
                    if (land_data !== fwd_d[q]) begin
                        errors++; if (errors < 10) $display("step %0d: forwarded land_data %h expected %h", q, land_data, fwd_d[q]);
                    end
                end else if (q >= L) begin
                    if (land_valid !== exp_v[(q - L) & 16'hffff]) begin
                        errors++; if (errors < 10) $display("step %0d: land_valid %b expected %b", q, land_valid, exp_v[(q-L)&16'hffff]);
                    end else if (land_valid) begin
                        landed++;
                        if (land_data !== exp_d[(q - L) & 16'hffff]) begin
                            errors++; if (errors < 10) $display("step %0d: land_data %h expected %h", q, land_data, exp_d[(q-L)&16'hffff]);
                        end
                    end
                end
                if (wr_valid) begin ref_m[wr_beat] = wr_data; last_wr[wr_beat] = q; writes++; end
                exp_v[q & 16'hffff] = rd_valid;
                if (rd_valid) claimed[q + L] = 1;
                if (fw_valid) begin claimed[q + int'(fw_gap)] = 1; fwd_d[q + int'(fw_gap)] = fw_data; end
                if (rd_valid) begin exp_d[q & 16'hffff] = ref_m[rd_beat]; last_rd[rd_beat] = q; reads++; end
                q++;
            end
            // Slave: random readies; queue requests.
            m_awready = ($urandom % 100) >= stall;
            m_wready  = ($urandom % 100) >= stall;
            m_arready = ($urandom % 100) >= stall;
        end
        // Drain (M6): no more steps; once `idle`, every write is in the
        // slave's memory (it applies a write at its B): memory equals the
        // step-ordered reference row by row.
        step = 0; rd_valid = 0; wr_valid = 0; fw_valid = 0;
        begin
            automatic int w = 0, bad = 0;
            @(posedge clk);
            while (!idle && w < 200000) begin @(posedge clk); w++; end
            if (!idle) begin errors++; $display("drain: not idle after %0d cycles", w); end
            for (int r = 0; r < (1 << BW); r++)
                if (last_wr[r] >= 0 && mem[r] !== ref_m[r]) bad++;
            if (bad) begin errors += bad; $display("drain: %0d rows differ from the reference when idle", bad); end
        end
        $display("%s errors %0d reads %0d landed %0d writes %0d steps %0d cycles %0d", errors == 0 && landed > 0 ? "PASS" : "FAIL",
                 errors, reads, landed, writes, q, cycles);
        $finish;
    end
    // Slave clocked behaviour.
    always @(posedge clk) begin
        now++; cycles++;
        if (m_awvalid && m_awready) begin aw_seen <= 1; aw_a <= int'(m_awaddr[BW+5:6]); end
        if (m_wvalid && m_wready) begin w_seen <= 1; w_d <= m_wdata; end
        if (m_arvalid && m_arready) begin
            rq_d.push_back(mem[m_araddr[BW+5:6]]);   // sampled at AR
            rq_t.push_back(now + 1 + ($urandom % lmax));
        end
        if ((aw_seen || (m_awvalid && m_awready)) && (w_seen || (m_wvalid && m_wready))) begin
            wq_a.push_back(aw_seen ? aw_a : int'(m_awaddr[BW+5:6]));
            wq_d.push_back(w_seen ? w_d : m_wdata);
            wq_t.push_back(now + 1 + ($urandom % lmax));
            aw_seen <= 0; w_seen <= 0;
        end
        // B in order, the write applied with it.
        m_bvalid <= 0;
        if (wq_t.size() > 0 && wq_t[0] <= now) begin
            mem[wq_a[0]] = wq_d[0];
            void'(wq_a.pop_front()); void'(wq_d.pop_front()); void'(wq_t.pop_front());
            m_bvalid <= 1;
        end
        // R in order, held until rready (the engine's skid may refuse it).
        if (!m_rvalid || m_rready) begin
            m_rvalid <= 0;
            if (rq_t.size() > 0 && rq_t[0] <= now) begin
                m_rdata <= rq_d.pop_front(); void'(rq_t.pop_front());
                m_rvalid <= 1;
            end
        end
    end
endmodule
