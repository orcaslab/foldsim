// tb_vport_lanes: foldsim_vport_ctl with its rows striped over LANES masters
// (shell/rtl/foldsim_vport_ctl.sv, LANES >= 1), driven as a pool drives it --
// each request of its own beats (VAR_LEN: 1 to the row's, at random; +full:
// whole rows), an instance issuing nothing while its read is pending, every
// request within the room `free` showed -- against one AXI4 memory a lane that
// keeps its rows late and reads them early: a write reaches memory only at
// its B (1 to +hi lane-clock cycles after its last W beat, in order) and a
// read takes memory's words as its AR is taken (answered 1 to +hi cycles on,
// in order). With LANE_ASYNC the lanes' AXI side runs in m_clk (half period
// +mhalf ps against the host clock's 1000; SAME_MCLK: the host clock itself;
// LANE_SAME_CLOCK with it: the lanes cross without synchronizers) at
// 256 bits. Every answer's own
// beats are checked against a reference RAM (a read and a write of one row
// in one host cycle by RDW_READ_FIRST). +stall (percent) holds the channels'
// ready low at random, independently a lane. With LANE_FIXED the lanes'
// regions are fixed apertures whose words start as garbage (the host never
// clears them): only the lanes' own zero fill makes unwritten rows read zero.
// +resets=N resets with requests in flight; +ztoggle=N takes `zero` back and
// raises it again N times (no reset): fixed lanes fill again (every row zero
// after), region lanes keep their rows. +narrow: one-beat requests over all
// rows; each lane's share of the AR beats is then checked to be at least half
// an even share (LANE_ROTATE spreads the rows' first beats; without it lane
// 0 takes them all).
// +lat: no random requests; one beat written, read 300 host cycles later
// (a cold read: memory answers the cycle after its AR), then written again
// with the same row read the host cycle after (the read waits for the
// write's B). Prints both reads' host cycles from request to answer;
// +maxrd=N / +maxwr=N fail a latency above N. Prints PASS or the first
// mismatches.
`timescale 1ns/1ps
module tb;
    parameter IW = 3, AW = 4, DW = 1600, MW = 1, RDW_READ_FIRST = 1, QUEUE = 32, OUTSTANDING = 32,
              KNOWN_ZERO = 1, KZ_SHIFT = 0, WRITES_OUT = 16, CYCLES = 30000, LANES = 2, LANE_ASYNC = 0,
              LANE_FIXED = 0, RCAP = 64, SAME_MCLK = 0, LANE_ROTATE = 1, LANE_SAME_CLOCK = 0;
    localparam INST = 1 << IW, ROWS = 1 << AW, DB = (DW + 7) / 8 * 8, BYTES = DB / 8;
    localparam RB = (BYTES > 64) ? (1 << $clog2(BYTES)) : 64;
    localparam BEATS = (DB + 511) / 512, LW = $clog2(BEATS + 1);
    localparam FW = $clog2(QUEUE + 1), GROUP = BYTES / MW;
    localparam AXW = LANE_ASYNC ? 256 : 512, U = AXW / 8;
    localparam longint REGION = 64'h1000_0000;
    function automatic longint lane_base(input int l);
        lane_base = 64'h4000_0000 * longint'(l + 1);
    endfunction
    function automatic logic [64*64-1:0] lane_bases();
        lane_bases = '0;
        for (int l = 0; l < LANES; ++l) lane_bases[l*64 +: 64] = lane_base(l);
    endfunction
    localparam logic [64*64-1:0] LBASE = lane_bases();

    reg clk = 0, m_clk = 0, reset = 1;
    always #1 clk = ~clk;
    integer mhalf = 1000;
    always #(mhalf * 1ps) m_clk = ~m_clk;
    wire mclk = (SAME_MCLK != 0) ? clk : m_clk;
    wire aclk = LANE_ASYNC ? mclk : clk;

    reg rd_valid = 0, wr_valid = 0, zero = 1;
    reg [IW-1:0] rd_inst, wr_inst;
    reg [AW-1:0] rd_row, wr_row;
    reg [LW-1:0] rd_len, wr_len;
    reg [DW-1:0] wr_data;
    reg [MW-1:0] wr_mask;
    wire rsp_valid;
    wire [IW-1:0] rsp_inst;
    wire [DW-1:0] rsp_data;
    wire [FW-1:0] free;
    wire moving;
    wire [7*48-1:0] tel;
    wire [LANES-1:0] l_awvalid, l_wvalid, l_wlast, l_bready, l_arvalid, l_rready;
    reg  [LANES-1:0] l_awready = 0, l_wready = 0, l_bvalid = 0, l_arready = 0, l_rvalid = 0, l_rlast = 0;
    wire [LANES*64-1:0] l_awaddr, l_araddr;
    wire [LANES*8-1:0] l_awlen, l_arlen;
    wire [LANES*AXW-1:0] l_wdata;
    wire [LANES*AXW/8-1:0] l_wstrb;
    reg  [LANES*AXW-1:0] l_rdata;
    /* verilator lint_off UNUSEDSIGNAL */
    wire m_awvalid, m_wvalid, m_wlast, m_bready, m_arvalid, m_rready;
    wire [63:0] m_awaddr, m_araddr, m_wstrb;
    wire [0:0] m_awid, m_arid;
    wire [7:0] m_awlen, m_arlen;
    wire [511:0] m_wdata;
    /* verilator lint_on UNUSEDSIGNAL */

    foldsim_vport_ctl #(.BYTES(longint'(INST) * ROWS * RB), .IW(IW), .AW(AW), .DW(DW), .MW(MW),
        .RDW_READ_FIRST(RDW_READ_FIRST), .QUEUE(QUEUE), .AXI_ID_W(1), .OUTSTANDING(OUTSTANDING),
        .INSTANCES(INST), .KNOWN_ZERO(KNOWN_ZERO), .ROW_BYTES(RB), .WRITES_OUT(WRITES_OUT), .KZ_SHIFT(KZ_SHIFT),
        .VAR_LEN(1), .LANES(LANES), .LANE_ROTATE(LANE_ROTATE), .LANE_ASYNC(LANE_ASYNC), .LANE_SAME_CLOCK(LANE_SAME_CLOCK),
        .LANE_FIXED(LANE_FIXED), .RCAP(RCAP),
        .LANE_BASE(LBASE)
    ) dut (
        .clk(clk), .reset(reset), .rd_valid(rd_valid), .rd_inst(rd_inst), .rd_row(rd_row), .rd_len(rd_len),
        .wr_valid(wr_valid), .wr_inst(wr_inst), .wr_row(wr_row), .wr_data(wr_data), .wr_mask(wr_mask),
        .wr_len(wr_len), .rsp_valid(rsp_valid), .rsp_inst(rsp_inst), .rsp_data(rsp_data), .free(free),
        .base(REGION), .zero(zero), .move(1'b0), .moving(moving),
        .m_awvalid(m_awvalid), .m_awready(1'b0), .m_awaddr(m_awaddr), .m_awid(m_awid), .m_awlen(m_awlen),
        .m_wvalid(m_wvalid), .m_wready(1'b0), .m_wdata(m_wdata), .m_wstrb(m_wstrb), .m_wlast(m_wlast),
        .m_bvalid(1'b0), .m_bready(m_bready), .m_bid(1'b0), .m_arvalid(m_arvalid), .m_arready(1'b0),
        .m_araddr(m_araddr), .m_arid(m_arid), .m_arlen(m_arlen), .m_rvalid(1'b0), .m_rready(m_rready),
        .m_rdata(512'd0), .m_rid(1'b0), .m_rlast(1'b0),
        .m_clk(mclk), .l_awvalid(l_awvalid), .l_awready(l_awready), .l_awaddr(l_awaddr), .l_awlen(l_awlen),
        .l_wvalid(l_wvalid), .l_wready(l_wready), .l_wdata(l_wdata), .l_wstrb(l_wstrb), .l_wlast(l_wlast),
        .l_bvalid(l_bvalid), .l_bready(l_bready), .l_arvalid(l_arvalid), .l_arready(l_arready),
        .l_araddr(l_araddr), .l_arlen(l_arlen), .l_rvalid(l_rvalid), .l_rready(l_rready), .l_rdata(l_rdata),
        .l_rlast(l_rlast), .tel(tel));

    reg stop = 0;
    integer hi = 40, stall = 0, errors = 0, reads = 0, answered = 0, writes = 0, pairs = 0, resets = 0, ztoggle = 0;
    integer full = 0, axi_ok = 1;
    // (+lat) A directed request: 1 a read of row 0, 2 a write of it and the
    // read the host cycle after; the read's request and answer cycles.
    integer lat = 0, lat_go = 0, maxrd = 0, maxwr = 0;
    longint hc = 0, lat_t0 = 0, lat_t1 = 0;
    longint bad_addr = 0;
    longint ar_beats [LANES];
    int     narrow = 0;
    // The reference RAM, and each instance's pending read's expected row and beats.
    reg [DB-1:0] ram [INST][ROWS];
    reg [DB-1:0] expect_row [INST];
    integer      expect_beats [INST];
    reg          pending [INST];
    // Memory: AXI words of a lane by (lane, word index from the lane's base);
    // absent words read zero, or (LANE_FIXED: never cleared) garbage.
    reg [AXW-1:0] mem [longint];
    // (+stale: garbage in the placed region too, never cleared by the host:
    // the lanes' slices behind a master's window. Not with +ztoggle, which
    // says the host cleared it.)
    bit stale = 0;
    initial stale = $test$plusargs("stale");
    function automatic [AXW-1:0] word(input int l, input longint a);
        longint k;
        k = (longint'(l) << 40) | a;
        if (mem.exists(k)) word = mem[k];
        else if (LANE_FIXED != 0 || stale) begin
            for (int j = 0; j < AXW; j += 32) word[j +: 32] = 32'(k * 2654435761 + j * 40503 + 17);
        end else word = '0;
    endfunction
    function automatic longint lbase(input int l);
        lbase = (LANE_FIXED != 0) ? lane_base(l) : REGION;
    endfunction
    longint now = 0;
    always @(posedge aclk) now <= now + 1;

    // ---- One AXI memory a lane ----
    for (genvar l = 0; l < LANES; ++l) begin : g_mem
        typedef struct { longint addr; int beats; } burst_t;
        burst_t aw_q[$];
        reg [AXW-1:0] wbuf[$];
        reg [AXW/8-1:0] sbuf[$];
        int     wdone = 0;
        longint b_at[$];
        longint b_addr[$];
        int     b_beats[$];
        reg [AXW-1:0]   b_data[$][$];
        reg [AXW/8-1:0] b_strb[$][$];
        reg [AXW-1:0] r_data[$];
        reg           r_last[$];
        longint       r_at[$];
        always @(posedge aclk) begin
            l_awready[l] <= ($urandom % 100) >= stall;
            l_wready[l]  <= ($urandom % 100) >= stall;
            l_arready[l] <= ($urandom % 100) >= stall;
            if (l_awvalid[l] & l_awready[l]) begin
                aw_q.push_back('{longint'(l_awaddr[l*64 +: 64]), int'(l_awlen[l*8 +: 8]) + 1});
                if (l_awaddr[l*64 +: 64] < lbase(l) || l_awaddr[l*64 +: 64] >= lbase(l) + 64'h2000_0000) begin
                    axi_ok = 0; bad_addr = longint'(l_awaddr[l*64 +: 64]);
                end
            end
            if (l_wvalid[l] & l_wready[l]) begin
                wbuf.push_back(l_wdata[l*AXW +: AXW]);
                sbuf.push_back(l_wstrb[l*AXW/8 +: AXW/8]);
                if (l_wlast[l]) wdone = wdone + 1;
            end
            if (aw_q.size() && wdone) begin
                burst_t b;
                automatic reg [AXW-1:0] d[$];
                automatic reg [AXW/8-1:0] s[$];
                longint t;
                b = aw_q.pop_front();
                wdone = wdone - 1;
                t = now + 1 + longint'($urandom % hi);
                if (b_at.size() && t < b_at[$]) t = b_at[$];
                for (int k = 0; k < b.beats; ++k) begin
                    d.push_back(wbuf.pop_front());
                    s.push_back(sbuf.pop_front());
                end
                b_at.push_back(t); b_addr.push_back(b.addr); b_beats.push_back(b.beats);
                b_data.push_back(d); b_strb.push_back(s);
            end
            if (l_bvalid[l] & l_bready[l]) l_bvalid[l] <= 0;
            if ((~l_bvalid[l] | l_bready[l]) && b_at.size() && b_at[0] <= now) begin
                for (int k = 0; k < b_beats[0]; ++k) begin
                    longint a;
                    reg [AXW-1:0] w;
                    a = (b_addr[0] - lbase(l)) / U + k;
                    w = word(l, a);
                    for (int j = 0; j < AXW / 8; ++j)
                        if (b_strb[0][k][j]) w[j*8 +: 8] = b_data[0][k][j*8 +: 8];
                    mem[(longint'(l) << 40) | a] = w;
                end
                void'(b_at.pop_front()); void'(b_addr.pop_front()); void'(b_beats.pop_front());
                void'(b_data.pop_front()); void'(b_strb.pop_front());
                l_bvalid[l] <= 1;
            end
            if (l_arvalid[l] & l_arready[l]) begin
                longint t;
                ar_beats[l] += longint'(l_arlen[l*8 +: 8]) + 1;
                if (l_araddr[l*64 +: 64] < lbase(l) || l_araddr[l*64 +: 64] >= lbase(l) + 64'h2000_0000) begin
                    axi_ok = 0; bad_addr = longint'(l_araddr[l*64 +: 64]);
                end
                t = now + 1 + longint'($urandom % hi);
                if (r_at.size() && t < r_at[$]) t = r_at[$];
                for (int k = 0; k <= int'(l_arlen[l*8 +: 8]); ++k) begin
                    r_data.push_back(word(l, (longint'(l_araddr[l*64 +: 64]) - lbase(l)) / U + k));
                    r_last.push_back(k == int'(l_arlen[l*8 +: 8]));
                    r_at.push_back(t);
                end
            end
            if (l_rvalid[l] & l_rready[l]) l_rvalid[l] <= 0;
            if ((~l_rvalid[l] | l_rready[l]) && r_at.size() && r_at[0] <= now && ($urandom % 100) >= stall) begin
                l_rvalid[l] <= 1;
                l_rdata[l*AXW +: AXW] <= r_data.pop_front();
                l_rlast[l] <= r_last.pop_front();
                void'(r_at.pop_front());
            end
        end
    end

    // ---- The simulator: requests within the room free showed ----
    // (A write of `beats` beats: only those beats of the row, its enabled bytes.)
    function automatic [DB-1:0] merge(input [DB-1:0] old, input [DB-1:0] d, input [MW-1:0] m, input int beats);
        merge = old;
        for (int j = 0; j < BYTES; ++j)
            if (m[j / GROUP] && j < beats * 64) merge[j*8 +: 8] = d[j*8 +: 8];
    endfunction
    function automatic [DB-1:0] low_beats(input [DB-1:0] r, input int beats);
        low_beats = r;
        for (int j = 0; j < BYTES; ++j)
            if (j >= beats * 64) low_beats[j*8 +: 8] = '0;
    endfunction
    always @(posedge clk) begin
        if (rsp_valid && !reset) begin
            answered <= answered + 1;
            if (!pending[rsp_inst]) begin
                $display("FAIL: an answer for instance %0d with no read", rsp_inst);
                errors = errors + 1;
            end else if (low_beats(DB'(rsp_data), expect_beats[rsp_inst]) !== low_beats(expect_row[rsp_inst], expect_beats[rsp_inst])) begin
                if (errors < 5) $display("FAIL: instance %0d (%0d beats) answered %h, expected %h", rsp_inst,
                                         expect_beats[rsp_inst], rsp_data,
                                         low_beats(expect_row[rsp_inst], expect_beats[rsp_inst]));
                errors = errors + 1;
            end
            pending[rsp_inst] = 0;
            lat_t1 = hc;
        end
        hc <= hc + 1;
        rd_valid <= 0; wr_valid <= 0;
        if (lat_go == 1) begin
            rd_valid <= 1; rd_inst <= '0; rd_row <= '0; rd_len <= '0;
            pending[0] = 1; reads <= reads + 1;
            expect_beats[0] = 1;
            expect_row[0] = ram[0][0];
            lat_t0 = hc;
            lat_go = 0;
        end else if (lat_go == 2) begin
            reg [DB-1:0] d;
            for (int k = 0; k < DB; k += 32) d[k +: 32] = $urandom;
            d = DB'(d[DW-1:0]);
            wr_valid <= 1; wr_inst <= '0; wr_row <= '0; wr_data <= d[DW-1:0]; wr_mask <= '1; wr_len <= '0;
            ram[0][0] = merge(ram[0][0], d, '1, 1);
            writes <= writes + 1;
            lat_go = 1;
        end
        if (!reset && !stop && free >= 4 && ($urandom % 100) < 80) begin
            reg [IW-1:0] i;
            reg [AW-1:0] r, w;
            reg dr, dw;
            int rn, wn;
            i = IW'($urandom);
            r = AW'($urandom % ((AW > 2) ? 4 : ROWS));
            w = AW'($urandom % ((AW > 2) ? 4 : ROWS));
            dr = 1'($urandom % 2);
            dw = 1'($urandom % 2);
            if ($urandom % 4 == 0 || narrow) begin r = AW'($urandom); w = AW'($urandom); end
            if ($urandom % 3 == 0) w = r;
            rn = full ? BEATS : 1 + int'($urandom % BEATS);
            wn = full ? BEATS : (($urandom % 2) ? rn : 1 + int'($urandom % BEATS));
            // (+stale: a row's requests all of the same beats, as a pool's
            // member's: the row's first write is whole over its beats.)
            if (stale && !full) begin
                rn = 1 + (int'(r) + int'(i)) % BEATS;
                wn = 1 + (int'(w) + int'(i)) % BEATS;
            end
            if (narrow) begin rn = 1; wn = 1; end
            if (!pending[i] && (dr || dw)) begin
                reg [DB-1:0] d;
                reg [MW-1:0] m;
                m = (MW == 1) ? MW'(1) : (($urandom % 2) ? '1 : MW'({$urandom, $urandom, $urandom, $urandom, $urandom, $urandom, $urandom}));
                for (int k = 0; k < DB; k += 32) d[k +: 32] = $urandom;
                d = DB'(d[DW-1:0]);
                if (dr) begin
                    rd_valid <= 1; rd_inst <= i; rd_row <= r; rd_len <= LW'(rn - 1);
                    pending[i] = 1; reads <= reads + 1;
                    expect_beats[i] = rn;
                    expect_row[i] = (dw && w == r && !RDW_READ_FIRST) ? merge(ram[i][r], d, m, wn) : ram[i][r];
                    if (dw && w == r) pairs <= pairs + 1;
                end
                if (dw) begin
                    wr_valid <= 1; wr_inst <= i; wr_row <= w; wr_data <= d[DW-1:0]; wr_mask <= m; wr_len <= LW'(wn - 1);
                    ram[i][w] = merge(ram[i][w], d, m, wn);
                    writes <= writes + 1;
                end
            end
        end
    end

    task automatic quiesce();
        stop = 1;
        repeat (20 * hi * (LANE_ASYNC ? 3 : 1) + 2000) @(posedge clk);
    endtask

    initial begin
        void'($value$plusargs("hi=%d", hi));
        void'($value$plusargs("stall=%d", stall));
        void'($value$plusargs("resets=%d", resets));
        void'($value$plusargs("ztoggle=%d", ztoggle));
        void'($value$plusargs("mhalf=%d", mhalf));
        if ($test$plusargs("full")) full = 1;
        if ($test$plusargs("narrow")) narrow = 1;
        for (int l = 0; l < LANES; ++l) ar_beats[l] = 0;
        if ($test$plusargs("lat")) lat = 1;
        void'($value$plusargs("maxrd=%d", maxrd));
        void'($value$plusargs("maxwr=%d", maxwr));
        for (int i = 0; i < INST; ++i) begin
            pending[i] = 0;
            for (int r = 0; r < ROWS; ++r) ram[i][r] = '0;
        end
        repeat (4) @(posedge clk);
        reset <= 0;
        wait (free == FW'(QUEUE));
        if (lat != 0) begin
            longint l_rd, l_wr;
            stop = 1; hi = 1;
            repeat (20) @(negedge clk);
            lat_go = 2;
            wait (lat_go == 0 && !pending[0]);
            repeat (300) @(negedge clk);
            lat_go = 1;
            @(negedge clk);
            wait (!pending[0]);
            l_rd = lat_t1 - lat_t0;
            repeat (300) @(negedge clk);
            lat_go = 2;
            repeat (2) @(negedge clk);
            wait (!pending[0]);
            l_wr = lat_t1 - lat_t0;
            repeat (300) @(negedge clk);
            $display("lat: cold read %0d host cycles, read after write %0d", l_rd, l_wr);
            if (maxrd != 0 && l_rd > longint'(maxrd)) begin
                $display("FAIL: cold read above %0d host cycles", maxrd);
                errors = errors + 1;
            end
            if (maxwr != 0 && l_wr > longint'(maxwr)) begin
                $display("FAIL: read after write above %0d host cycles", maxwr);
                errors = errors + 1;
            end
            if (!axi_ok) errors = errors + 1;
            if (errors == 0) $display("PASS");
            else $display("FAILED: %0d", errors);
            $finish;
        end
        for (int n = 0; n < resets; ++n) begin
            repeat (CYCLES / (resets + ztoggle + 1)) @(posedge clk);
            stop = 1;
            repeat (2) @(posedge clk);
            reset <= 1;
            @(posedge clk);
            for (int i = 0; i < INST; ++i) pending[i] = 0;
            if (KNOWN_ZERO != 0)
                for (int i = 0; i < INST; ++i)
                    for (int r = 0; r < ROWS; ++r) ram[i][r] = '0;
            repeat (2) @(posedge clk);
            reset <= 0;
            @(posedge clk);
            wait (free == FW'(QUEUE));
            stop = 0;
        end
        // `zero` taken back and raised again with nothing in flight (as the
        // runtime's region protocol): fixed lanes refill, every row zero.
        for (int n = 0; n < ztoggle; ++n) begin
            repeat (CYCLES / (resets + ztoggle + 1)) @(posedge clk);
            quiesce();
            for (int i = 0; i < INST; ++i)
                if (pending[i]) begin
                    $display("FAIL: instance %0d's read never answered before the toggle", i);
                    errors = errors + 1;
                end
            zero <= 0;
            repeat (10) @(posedge clk);
            zero <= 1;
            // (`zero` rising says the host cleared the region: fixed lanes,
            // whose memory the host never clears, fill it themselves.)
            if (LANE_FIXED != 0)
                for (int i = 0; i < INST; ++i)
                    for (int r = 0; r < ROWS; ++r) ram[i][r] = '0;
            repeat (10) @(posedge clk);
            wait (free == FW'(QUEUE));
            stop = 0;
        end
        repeat (CYCLES / (resets + ztoggle + 1)) @(posedge clk);
        quiesce();
        for (int i = 0; i < INST; ++i)
            if (pending[i]) begin
                $display("FAIL: instance %0d's read never answered", i);
                errors = errors + 1;
            end
        if (!axi_ok) begin
            $display("FAIL: an AXI address outside its lane's region: %h", bad_addr);
            errors = errors + 1;
        end
        begin
            longint tot;
            tot = 0;
            for (int l = 0; l < LANES; ++l) tot += ar_beats[l];
            $write("lane AR beats:");
            for (int l = 0; l < LANES; ++l) $write(" %0d", ar_beats[l]);
            $display(" (rotate %0d)", LANE_ROTATE);
            if (narrow && LANES > 1)
                for (int l = 0; l < LANES; ++l)
                    if (ar_beats[l] * 2 * LANES < tot) begin
                        $display("FAIL: lane %0d took %0d of %0d AR beats of one-beat requests, under half an even share",
                                 l, ar_beats[l], tot);
                        errors = errors + 1;
                    end
        end
        $display("tel: %0d %0d %0d %0d %0d %0d %0d at host cycle %0d", tel[0 +: 48], tel[48 +: 48], tel[96 +: 48],
                 tel[144 +: 48], tel[192 +: 48], tel[240 +: 48], tel[288 +: 48], now);
        $display("%0d reads (%0d answered), %0d writes, %0d same-row pairs, lanes %0d, hi %0d, stall %0d", reads,
                 answered, writes, pairs, LANES, hi, stall);
        if (errors == 0 && reads > 100) $display("PASS");
        else $display("FAILED: %0d", errors);
        $finish;
    end
endmodule
