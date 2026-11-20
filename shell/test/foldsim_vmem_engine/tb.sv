// tb.sv: the kernel's binding of the fixed engines (foldsim_afu FOLDSIM_VENGINES): two foldsim_vmem_engine at
// the kernel's parameters (D 4,096, L 1,024; engine 0 FENCE 0 and 6 beat address bits, engine 1 a fence and 10)
// on one foldsim_vmem_share master (the kernel's sharing: one id, 0, a beat a burst, 512 bits), each region
// aligned to its size as the kernel places it: the engines' part at the first FOLDSIM_VENGINE_ALIGN boundary
// after the memories' and ports' bytes (VMEM_BASE 4 KiB aligned), each region at its BASE in the part
// (foldsim.py vengine_layout: largest first). A device memory behind the master answers in order after random
// latencies with random stalls; every address must fall in its engine's region. Each engine's simulator side
// issues random reads and writes a step (the compiler's contracts: a row written no earlier than L steps after
// its latest read; with a fence, read from memory only FENCE steps after its latest write), and every read must
// land L steps later with the value of its step's row in a step-ordered reference. Then the steps stop: both
// engines must go idle (the kernel's vmem_moving low) with the memory equal to the reference.
// Plusargs: +seed= +steps= +lmax= +stall= (percent).
`timescale 1ns/1ps
module tb;
    localparam E = 2, D = 4096, L = 1024;
    localparam int ABW [E] = '{6, 10};
    localparam int FEN [E] = '{0, 3059};
    // foldsim.py's layout: ALIGN = the largest region (2^(10 + 6)), engine 1 at 0, engine 0 after it; the part
    // after VMEM_MEM_BYTES + VMEM_VP_BYTES = PRE.
    localparam [63:0] ALIGN = 64'h10000, PRE = 64'h5000;
    localparam [63:0] BASE [E] = '{64'h10000, 64'h0};
    localparam [63:0] VMEM_BASE = 64'h40_0000_3000;   // 4 KiB aligned, not ALIGN aligned

    reg clk = 0, reset = 1;
    always #1 clk = !clk;

    // The kernel's base pipeline (foldsim_afu: ve_part, ve<k>_base).
    reg [63:0] ve_part, ve_base [E];
    always @(posedge clk) begin
        ve_part <= (VMEM_BASE + PRE + ALIGN - 64'd1) & ~(ALIGN - 64'd1);
        for (int k = 0; k < E; ++k) ve_base[k] <= ve_part + BASE[k];
    end

    // The sharing's slave side (the engines) and master side (the memory).
    wire        s_awvalid [E], s_awready [E], s_wvalid [E], s_wready [E], s_wlast [E], s_bvalid [E], s_bready [E];
    wire        s_arvalid [E], s_arready [E], s_rvalid [E], s_rready [E], s_rlast [E];
    wire [63:0] s_awaddr [E], s_araddr [E], s_wstrb [E];
    wire [7:0]  s_awlen [E], s_arlen [E];
    wire [511:0] s_wdata [E], s_rdata [E];
    wire [0:0]  s_bid [E], s_rid [E];
    wire        m_awvalid, m_wvalid, m_wlast, m_bready, m_arvalid, m_rready;
    reg         m_awready, m_wready, m_bvalid, m_arready, m_rvalid;
    wire [63:0] m_awaddr, m_araddr, m_wstrb;
    wire [7:0]  m_awlen, m_arlen;
    wire [0:0]  m_awid, m_arid;
    wire [511:0] m_wdata;
    reg  [511:0] m_rdata;
    reg  [0:0]  m_bid, m_rid;

    reg         step [E], rd_valid [E], wr_valid [E];
    reg  [25:0] rd_beat [E], wr_beat [E];
    reg  [511:0] wr_data [E];
    wire        ready [E], ahead [E], land_valid [E], idle [E];
    wire [511:0] land_data [E];

    for (genvar k = 0; k < E; ++k) begin : g_ve
        foldsim_vmem_engine #(.D(D), .L(L), .FENCE(FEN[k]), .BW(ABW[k])) vengine (
            .clk (clk), .reset (reset),
            .step (step[k]), .rd_valid (rd_valid[k]), .rd_beat (rd_beat[k][ABW[k]-1:0]),
            .wr_valid (wr_valid[k]), .wr_beat (wr_beat[k][ABW[k]-1:0]), .wr_data (wr_data[k]),
            .wr_strb ({64{1'b1}}), .fw_valid (1'b0), .fw_gap ('0), .fw_data ('0),
            .ready (ready[k]), .ready_ahead (ahead[k]), .land_valid (land_valid[k]), .land_data (land_data[k]),
            .idle (idle[k]), .base (ve_base[k]),
            .m_awvalid (s_awvalid[k]), .m_awready (s_awready[k]), .m_awaddr (s_awaddr[k]), .m_awlen (s_awlen[k]),
            .m_wvalid (s_wvalid[k]), .m_wready (s_wready[k]), .m_wdata (s_wdata[k]), .m_wstrb (s_wstrb[k]),
            .m_wlast (s_wlast[k]), .m_bvalid (s_bvalid[k]), .m_bready (s_bready[k]),
            .m_arvalid (s_arvalid[k]), .m_arready (s_arready[k]), .m_araddr (s_araddr[k]), .m_arlen (s_arlen[k]),
            .m_rvalid (s_rvalid[k]), .m_rready (s_rready[k]), .m_rdata (s_rdata[k]));
    end
    wire [0:0] zero_id [E] = '{1'b0, 1'b0};
    foldsim_vmem_share #(.N(E), .ID_W(1), .RDEPTH(E * 64), .WDEPTH(E * 128)) share (
        .clk (clk),
        .s_awvalid (s_awvalid), .s_awready (s_awready), .s_awaddr (s_awaddr), .s_awid (zero_id), .s_awlen (s_awlen),
        .s_wvalid (s_wvalid), .s_wready (s_wready), .s_wdata (s_wdata), .s_wstrb (s_wstrb), .s_wlast (s_wlast),
        .s_bvalid (s_bvalid), .s_bready (s_bready), .s_bid (s_bid),
        .s_arvalid (s_arvalid), .s_arready (s_arready), .s_araddr (s_araddr), .s_arid (zero_id), .s_arlen (s_arlen),
        .s_rvalid (s_rvalid), .s_rready (s_rready), .s_rdata (s_rdata), .s_rid (s_rid), .s_rlast (s_rlast),
        .m_awvalid (m_awvalid), .m_awready (m_awready), .m_awaddr (m_awaddr), .m_awid (m_awid), .m_awlen (m_awlen),
        .m_wvalid (m_wvalid), .m_wready (m_wready), .m_wdata (m_wdata), .m_wstrb (m_wstrb), .m_wlast (m_wlast),
        .m_bvalid (m_bvalid), .m_bready (m_bready), .m_bid (m_bid),
        .m_arvalid (m_arvalid), .m_arready (m_arready), .m_araddr (m_araddr), .m_arid (m_arid), .m_arlen (m_arlen),
        .m_rvalid (m_rvalid), .m_rready (m_rready), .m_rdata (m_rdata), .m_rid (m_rid), .m_rlast (1'b1));

    int seed, steps, lmax, stall, errors = 0;
    longint now = 0;
    // Which engine's region an address is in (-1: none), and its beat there.
    function automatic int region(input [63:0] a);
        region = -1;
        for (int k = 0; k < E; ++k)
            if (a >= ve_base[k] && a < ve_base[k] + (64'd64 << ABW[k])) region = k;
    endfunction
    // The device memory, by address; writes applied at their B, reads sampled at AR, each in order.
    reg [511:0] mem [longint];
    longint aw_q [$]; reg [511:0] w_q [$];
    longint wa_q [$]; reg [511:0] wd_q [$]; longint wt_q [$];
    reg [511:0] rd_q [$]; longint rt_q [$];
    always @(posedge clk) begin
        now++;
        if (m_awvalid && m_awready) begin
            if (region(m_awaddr) < 0 || m_awaddr[5:0] != 0 || m_awlen != 0 || m_awid != 0) begin
                errors++; if (errors < 10) $display("AW %h (len %0d id %0d) outside the engines' regions", m_awaddr, m_awlen, m_awid);
            end
            aw_q.push_back(longint'(m_awaddr));
        end
        if (m_wvalid && m_wready) w_q.push_back(m_wdata);
        if (aw_q.size() > 0 && w_q.size() > 0) begin
            wa_q.push_back(aw_q.pop_front()); wd_q.push_back(w_q.pop_front());
            wt_q.push_back(now + 1 + ($urandom % lmax));
        end
        if (m_arvalid && m_arready) begin
            if (region(m_araddr) < 0 || m_araddr[5:0] != 0 || m_arlen != 0 || m_arid != 0) begin
                errors++; if (errors < 10) $display("AR %h (len %0d id %0d) outside the engines' regions", m_araddr, m_arlen, m_arid);
            end
            rd_q.push_back(mem.exists(longint'(m_araddr)) ? mem[longint'(m_araddr)] : '0);
            rt_q.push_back(now + 1 + ($urandom % lmax));
        end
        if (!m_bvalid || m_bready) begin
            m_bvalid <= 0;
            if (wt_q.size() > 0 && wt_q[0] <= now) begin
                mem[wa_q.pop_front()] = wd_q.pop_front(); void'(wt_q.pop_front());
                m_bvalid <= 1; m_bid <= 0;
            end
        end
        if (!m_rvalid || m_rready) begin
            m_rvalid <= 0;
            if (rt_q.size() > 0 && rt_q[0] <= now) begin
                m_rdata <= rd_q.pop_front(); void'(rt_q.pop_front());
                m_rvalid <= 1; m_rid <= 0;
            end
        end
    end

    // Each engine's simulator side and step-ordered reference.
    int q [E], reads [E], landed [E];
    reg [511:0] ref_m [E][int];
    int last_rd [E][int], last_wr [E][int];
    reg exp_v [E][int]; reg [511:0] exp_d [E][int];
    function automatic reg [511:0] rnd512();
        for (int i = 0; i < 16; ++i) rnd512[32 * i +: 32] = $urandom;
    endfunction
    initial begin
        if (!$value$plusargs("seed=%d", seed)) seed = 1;
        if (!$value$plusargs("steps=%d", steps)) steps = 12000;
        if (!$value$plusargs("lmax=%d", lmax)) lmax = 300;
        if (!$value$plusargs("stall=%d", stall)) stall = 20;
        void'($urandom(seed));
        for (int k = 0; k < E; ++k) begin
            q[k] = 0; reads[k] = 0; landed[k] = 0;
            step[k] = 0; rd_valid[k] = 0; wr_valid[k] = 0; rd_beat[k] = 0; wr_beat[k] = 0; wr_data[k] = 0;
        end
        m_awready = 0; m_wready = 0; m_arready = 0; m_bvalid = 0; m_rvalid = 0; m_rdata = 0; m_bid = 0; m_rid = 0;
        repeat (4) @(posedge clk);
        #0.1 reset = 0;
        while ((q[0] < steps + L + 8 || q[1] < steps + L + 8) && now < 400 * longint'(steps)) begin
            @(negedge clk);
            for (int k = 0; k < E; ++k) begin
                automatic int r, w;
                // The kernel lets a step follow ready_ahead a cycle on (the simulator's registered view).
                step[k] = ready[k] && (q[k] < steps + L + 8) && (($urandom % 100) >= stall);
                rd_valid[k] = (q[k] < steps) && (($urandom % 100) < 60);
                wr_valid[k] = (q[k] < steps) && (($urandom % 100) < 60);
                r = $urandom % (1 << ABW[k]); w = $urandom % 16;   // writes on 16 hot rows, reads anywhere
                if (($urandom % 2) == 0) r = $urandom % 16;
                rd_beat[k] = 26'(r); wr_beat[k] = 26'(w); wr_data[k] = rnd512();
                if (last_rd[k].exists(w) && q[k] - last_rd[k][w] < L) wr_valid[k] = 0;
                if (FEN[k] > 0 && rd_valid[k] && ((last_wr[k].exists(r) && q[k] - last_wr[k][r] < FEN[k]) ||
                                                  (wr_valid[k] && w == r))) rd_valid[k] = 0;
                if (step[k]) begin
                    if (q[k] >= L) begin
                        automatic bit ev = exp_v[k].exists(q[k] - L) && exp_v[k][q[k] - L];
                        if (land_valid[k] !== ev) begin
                            errors++; if (errors < 10) $display("engine %0d step %0d: land_valid %b expected %b", k, q[k], land_valid[k], ev);
                        end else if (ev) begin
                            landed[k]++;
                            if (land_data[k] !== exp_d[k][q[k] - L]) begin
                                errors++; if (errors < 10) $display("engine %0d step %0d: land_data wrong", k, q[k]);
                            end
                        end
                    end
                    if (wr_valid[k]) begin ref_m[k][w] = wr_data[k]; last_wr[k][w] = q[k]; end
                    exp_v[k][q[k]] = rd_valid[k];
                    if (rd_valid[k]) begin
                        exp_d[k][q[k]] = ref_m[k].exists(r) ? ref_m[k][r] : '0;
                        last_rd[k][r] = q[k]; reads[k]++;
                    end
                    q[k]++;
                end
            end
            m_awready = ($urandom % 100) >= stall;
            m_wready  = ($urandom % 100) >= stall;
            m_arready = ($urandom % 100) >= stall;
        end
        for (int k = 0; k < E; ++k) begin step[k] = 0; rd_valid[k] = 0; wr_valid[k] = 0; end
        begin
            automatic int w = 0, bad = 0;
            @(posedge clk);
            while (!(idle[0] && idle[1]) && w < 200000) begin @(posedge clk); w++; end
            if (!(idle[0] && idle[1])) begin errors++; $display("drain: not idle after %0d cycles", w); end
            for (int k = 0; k < E; ++k)
                foreach (ref_m[k][r]) begin
                    automatic longint a = longint'(ve_base[k] + 64'(r) * 64);
                    if (!mem.exists(a) || mem[a] !== ref_m[k][r]) bad++;
                end
            if (bad) begin errors += bad; $display("drain: %0d rows differ from the reference when idle", bad); end
        end
        $display("%s errors %0d steps %0d/%0d reads %0d/%0d landed %0d/%0d cycles %0d",
                 errors == 0 && landed[0] > 0 && landed[1] > 0 && q[0] >= steps && q[1] >= steps ? "PASSED" : "FAILED",
                 errors, q[0], q[1], reads[0], reads[1], landed[0], landed[1], now);
        if (errors != 0 || landed[0] == 0 || landed[1] == 0 || q[0] < steps || q[1] < steps) $fatal(1, "foldsim_vmem_engine binding");
        $finish;
    end
endmodule
