// tb_vmem_pool: the kernel's pooled virtual-memory controller (shell/rtl/foldsim_vmem_pool.sv) alone: three members of
// different instance, row, data and mask widths (the second with a tag of its own above its instance, as a vmem-rings
// image; the third reading one instance and writing another in a host cycle, as an off-chip page column), each driven
// as a folded simulator drives its memory -- an instance (its tag included) issues nothing while its read is pending,
// writes no instance whose read is pending, and every request is within the room its `free` showed -- against
// tb_vmem_ctl.sv's AXI4 memory (a write reaches memory at its B, 1 to +hi host cycles after its last W; a read takes
// memory's rows at AR); a tagged member writes no row of an instance whose read (any tag) is in flight. Every answer goes to its member with its instance and is checked against a reference RAM per
// member (a read and a write of one row of one instance in a host cycle by RDW_READ_FIRST). +stall (percent) holds the
// channels' ready low at random. -DVPORT_CTL: foldsim_vport_ctl in the controller's place, each request a burst of its
// member's own beats (a read exactly, a write at most: ceil(MDW/512) of the row's), checked by the address's member.
// Prints PASS or the first mismatches.
`timescale 1ns/1ps
module tb;
    parameter DW = 1040, MW = 1, RDW_READ_FIRST = 1, QUEUE = 16, OUTSTANDING = 16, WRITES_OUT = 8, CYCLES = 30000,
              KNOWN_ZERO = 0, FORWARD = 0;
    localparam N = 3, PIW = 5;
    // The members' descriptors: instance bits (their tag's included), tag bits, row bits, data bits, mask bits.
    localparam int MIW [N] = '{3, 5, 2};
    localparam int MTW [N] = '{0, 2, 0};
    localparam int MAW [N] = '{4, 2, 3};
    localparam int MDW [N] = '{DW, (MW == 1) ? 64 : 128, 40};
    localparam int MMW [N] = '{MW == 1 ? 1 : DW / 8, MW == 1 ? 1 : 16, 1};
    // Blocks of 2^(MIW - MTW + MAW) rows, largest first: 128, 32, 32.
    localparam longint MBASE [N] = '{0, 128, 160};
    localparam AW = 8, DB = (DW + 7) / 8 * 8, BYTES = DB / 8;
    localparam RB = (BYTES > 64) ? (1 << $clog2(BYTES)) : 64;
    localparam GF = $clog2(2 * 8 + 1);
    reg clk = 0, reset = 1;
    always #1 clk = ~clk;

    reg rd_valid [N], wr_valid [N];
    reg [PIW-1:0] rd_inst [N], wr_inst [N];
    reg [AW-1:0] rd_row [N], wr_row [N];
    reg [DW-1:0] wr_data [N];
    reg [MW-1:0] wr_mask [N];
    wire rsp_valid [N];
    wire [PIW-1:0] rsp_inst;
    wire [DW-1:0] rsp_data;
    wire [GF-1:0] free [N];
    wire m_awvalid, m_wvalid, m_wlast, m_bready, m_arvalid, m_rready, moving;
    reg m_awready = 0, m_wready = 0, m_bvalid = 0, m_arready = 0, m_rvalid = 0, m_rlast = 0;
    wire [63:0] m_awaddr, m_araddr;
    wire [0:0] m_awid, m_arid;
    reg [0:0] m_bid = 0, m_rid = 0;
    wire [7:0] m_awlen, m_arlen;
    wire [511:0] m_wdata;
    wire [63:0] m_wstrb;
    reg [511:0] m_rdata;
    wire [7*48-1:0] tel;

    foldsim_vmem_pool #(.N(N), .PIW(PIW), .AW(AW), .DW(DW), .MW(MW), .MIW(MIW), .MTW(MTW), .MAW(MAW), .MDW(MDW),
        .MMW(MMW), .MBASE(MBASE), .RDW_READ_FIRST(RDW_READ_FIRST), .QUEUE(QUEUE), .AXI_ID_W(1),
        .OUTSTANDING(OUTSTANDING), .KNOWN_ZERO(KNOWN_ZERO), .ROW_BYTES(RB), .WRITES_OUT(WRITES_OUT), .FORWARD(FORWARD),
`ifdef VPORT_CTL
        .VPORT(1), .BYTES(longint'(RB) << AW)
`else
        .VPORT(0)
`endif
    ) dut (
        .clk(clk), .reset(reset), .hard(1'b0), .rd_valid(rd_valid), .rd_inst(rd_inst), .rd_row(rd_row), .wr_valid(wr_valid),
        .wr_inst(wr_inst), .wr_row(wr_row), .wr_data(wr_data), .wr_mask(wr_mask), .rsp_valid(rsp_valid),
        .rsp_inst(rsp_inst), .rsp_data(rsp_data), .free(free), .base(64'h1000_0000), .zero(1'b1), .move(1'b0),
        .moving(moving), .m_awvalid(m_awvalid), .m_awready(m_awready), .m_awaddr(m_awaddr), .m_awid(m_awid),
        .m_awlen(m_awlen), .m_wvalid(m_wvalid), .m_wready(m_wready), .m_wdata(m_wdata), .m_wstrb(m_wstrb),
        .m_wlast(m_wlast), .m_bvalid(m_bvalid), .m_bready(m_bready), .m_bid(m_bid), .m_arvalid(m_arvalid),
        .m_arready(m_arready), .m_araddr(m_araddr), .m_arid(m_arid), .m_arlen(m_arlen), .m_rvalid(m_rvalid),
        .m_rready(m_rready), .m_rdata(m_rdata), .m_rid(m_rid), .m_rlast(m_rlast), .tel(tel));

    reg stop = 0;
    integer hi = 40, stall = 0, errors = 0, reads = 0, answered = 0, writes = 0, pairs = 0, split = 0;
    // The reference RAM per member (instance without its tag, row), each read's expected row by (member, instance).
    reg [DB-1:0] ram [N][1 << PIW][1 << AW];
    reg [DB-1:0] expect_row [N][1 << PIW];
    reg          pending [N][1 << PIW];
    // Reads in flight by (member, instance without its tag): a tagged member writes no row whose read is in flight
    // under any tag (the contract is the address's: a vmem-rings image writes an instance's row only once its read
    // is answered).
    int          inflight [N][1 << PIW];
    reg [511:0] mem [longint];
    // +stale: memory never cleared -- a line never written reads garbage, as
    // behind a master's window, where the host clears nothing. Only rows the
    // controller wrote whole, or answers on chip (KNOWN_ZERO, a bit a row),
    // may then be read.
    bit stale = 0;
    initial stale = $test$plusargs("stale");
    function automatic [511:0] line(input longint a);
        if (mem.exists(a)) line = mem[a];
        else if (stale) begin
            for (int j = 0; j < 512; j += 32) line[j +: 32] = 32'(a * 2654435761 + j * 40503 + 17);
        end else line = '0;
    endfunction

    // ---- Each burst's beats against its member's (VPORT_CTL) ----
    longint ar_beats = 0, aw_beats = 0;
    function automatic int member_of(input longint a);
        longint row;
        row = (a - 64'h1000_0000) / RB;
        member_of = 0;
        for (int m = 0; m < N; ++m)
            if (row >= MBASE[m] && row < MBASE[m] + (longint'(1) << (MIW[m] - MTW[m] + MAW[m]))) member_of = m;
    endfunction
    function automatic int own_beats(input int m);
        own_beats = ((MDW[m] + 7) / 8 * 8 + 511) / 512;
    endfunction
    always @(posedge clk) begin
        if (m_arvalid & m_arready) begin
            ar_beats = ar_beats + int'(m_arlen) + 1;
`ifdef VPORT_CTL
            if (int'(m_arlen) + 1 != own_beats(member_of(longint'(m_araddr)))) begin
                $display("FAIL: a read of %0d beats for member %0d (its own %0d)", int'(m_arlen) + 1,
                         member_of(longint'(m_araddr)), own_beats(member_of(longint'(m_araddr))));
                errors = errors + 1;
            end
`endif
        end
        if (m_awvalid & m_awready) begin
            aw_beats = aw_beats + int'(m_awlen) + 1;
`ifdef VPORT_CTL
            // (The zero fill's 4 KiB bursts are past every member's rows' check: only row-sized bursts.)
            if (int'(m_awlen) < 63 && int'(m_awlen) + 1 > own_beats(member_of(longint'(m_awaddr)))) begin
                $display("FAIL: a write of %0d beats for member %0d (its own %0d)", int'(m_awlen) + 1,
                         member_of(longint'(m_awaddr)), own_beats(member_of(longint'(m_awaddr))));
                errors = errors + 1;
            end
`endif
        end
    end

    // ---- AXI memory (tb_vmem_ctl.sv's) ----
    typedef struct { longint addr; int beats; } burst_t;
    burst_t aw_q[$];
    reg [511:0] wbuf[$];
    reg [63:0]  sbuf[$];
    int     wdone = 0;
    longint b_at[$];
    longint b_addr[$];
    int     b_beats[$];
    reg [511:0] b_data[$][$];
    reg [63:0]  b_strb[$][$];
    reg [511:0] r_data[2][$];
    reg         r_last[2][$];
    longint     r_at[2][$];
    longint now = 0;
    always @(posedge clk) now <= now + 1;
    always @(posedge clk) begin
        m_awready <= ($urandom % 100) >= stall;
        m_wready  <= ($urandom % 100) >= stall;
        m_arready <= ($urandom % 100) >= stall;
        if (m_awvalid & m_awready) aw_q.push_back('{longint'(m_awaddr), int'(m_awlen) + 1});
        if (m_wvalid & m_wready) begin
            wbuf.push_back(m_wdata);
            sbuf.push_back(m_wstrb);
            if (m_wlast) wdone = wdone + 1;
        end
        if (aw_q.size() && wdone) begin
            burst_t b;
            automatic reg [511:0] d[$];
            automatic reg [63:0]  s[$];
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
        if (m_bvalid & m_bready) m_bvalid <= 0;
        if ((~m_bvalid | m_bready) && b_at.size() && b_at[0] <= now) begin
            for (int k = 0; k < b_beats[0]; ++k) begin
                longint a;
                reg [511:0] l;
                a = (b_addr[0] - 64'h1000_0000) / 64 + k;
                l = line(a);
                for (int j = 0; j < 64; ++j)
                    if (b_strb[0][k][j]) l[j*8 +: 8] = b_data[0][k][j*8 +: 8];
                mem[a] = l;
            end
            void'(b_at.pop_front()); void'(b_addr.pop_front()); void'(b_beats.pop_front());
            void'(b_data.pop_front()); void'(b_strb.pop_front());
            m_bvalid <= 1; m_bid <= 0;
        end
        if (m_arvalid & m_arready) begin
            automatic reg [511:0] d[$];
            longint t;
            t = now + 1 + longint'($urandom % hi);
            for (int k = 0; k <= int'(m_arlen); ++k) d.push_back(line((m_araddr - 64'h1000_0000) / 64 + k));
            if (r_at[m_arid].size() && t < r_at[m_arid][$]) t = r_at[m_arid][$];
            for (int k = 0; k < d.size(); ++k) begin
                r_data[m_arid].push_back(d[k]);
                r_last[m_arid].push_back(k == d.size() - 1);
                r_at[m_arid].push_back(t);
            end
        end
        if (m_rvalid & m_rready) m_rvalid <= 0;
        if (~m_rvalid | m_rready) begin
            int id;
            id = int'($urandom % 2);
            if (!(r_at[id].size() && r_at[id][0] <= now)) id = 1 - id;
            if (r_at[id].size() && r_at[id][0] <= now && ($urandom % 100) >= stall) begin
                m_rvalid <= 1; m_rid <= id[0];
                m_rdata <= r_data[id].pop_front();
                m_rlast <= r_last[id].pop_front();
                void'(r_at[id].pop_front());
            end
        end
    end

    // ---- The members' simulator sides ----
    function automatic [DB-1:0] merge(input int m, input [DB-1:0] old, input [DB-1:0] d, input [MW-1:0] k);
        merge = old;
        for (int j = 0; j < (MDW[m] + 7) / 8; ++j)
            if (MMW[m] == 1 || k[j]) merge[j*8 +: 8] = d[j*8 +: 8];
        merge = merge & ((DB'(1) << MDW[m]) - 1);
    endfunction
    function automatic int addr_of(input int m, input [PIW-1:0] i);
        addr_of = int'(i) & ((1 << (MIW[m] - MTW[m])) - 1);
    endfunction
    always @(posedge clk) begin
        for (int m = 0; m < N; ++m) begin
            if (rsp_valid[m] && !reset) begin
                answered = answered + 1;
                if (!pending[m][rsp_inst]) begin
                    $display("FAIL: an answer for member %0d instance %0d with no read", m, rsp_inst);
                    errors = errors + 1;
                end else if ((DB'(rsp_data) & ((DB'(1) << MDW[m]) - 1)) !== expect_row[m][rsp_inst]) begin
                    if (errors < 5) $display("FAIL: member %0d instance %0d answered %h, expected %h", m, rsp_inst,
                                             DB'(rsp_data) & ((DB'(1) << MDW[m]) - 1), expect_row[m][rsp_inst]);
                    errors = errors + 1;
                end
                if (pending[m][rsp_inst]) inflight[m][addr_of(m, rsp_inst)]--;
                pending[m][rsp_inst] = 0;
            end
        end
        for (int m = 0; m < N; ++m) begin
            rd_valid[m] <= 0; wr_valid[m] <= 0;
            if (!reset && !stop && free[m] >= GF'(4) && ($urandom % 100) < 60) begin
                reg [PIW-1:0] i, wi;
                reg [AW-1:0] r, w;
                reg dr, dw;
                i = PIW'($urandom) & PIW'((1 << MIW[m]) - 1);
                // (Member 2 writes another instance than it reads, half the time.)
                wi = (m == 2 && $urandom % 2) ? PIW'($urandom) & PIW'((1 << MIW[m]) - 1) : i;
                r = AW'($urandom) & AW'((1 << MAW[m]) - 1);
                w = AW'($urandom) & AW'((1 << MAW[m]) - 1);
                if ($urandom % 3 == 0) w = r;
                dr = 1'($urandom % 2);
                dw = 1'($urandom % 2);
                if (!pending[m][i] && !(dw && (pending[m][wi] || inflight[m][addr_of(m, wi)] != 0)) && (dr || dw)) begin
                    reg [DB-1:0] d;
                    reg [MW-1:0] k;
                    k = (MW == 1) ? MW'(1) : (($urandom % 2) ? '1 : MW'({$urandom, $urandom, $urandom, $urandom, $urandom,
                                                                         $urandom, $urandom, $urandom}));
                    for (int b = 0; b < DB; b += 32) d[b +: 32] = $urandom;
                    d = d & ((DB'(1) << MDW[m]) - 1);
                    if (wi != i) split = split + 1;
                    if (dr) begin
                        rd_valid[m] <= 1; rd_inst[m] <= i; rd_row[m] <= r;
                        pending[m][i] = 1; inflight[m][addr_of(m, i)]++; reads = reads + 1;
                        expect_row[m][i] = (dw && w == r && addr_of(m, wi) == addr_of(m, i) && !RDW_READ_FIRST)
                                         ? merge(m, ram[m][addr_of(m, i)][r], d, k) : ram[m][addr_of(m, i)][r];
                        if (dw && w == r && addr_of(m, wi) == addr_of(m, i)) pairs = pairs + 1;
                    end
                    if (dw) begin
                        wr_valid[m] <= 1; wr_inst[m] <= wi; wr_row[m] <= w; wr_data[m] <= d[DW-1:0]; wr_mask[m] <= k;
                        ram[m][addr_of(m, wi)][w] = merge(m, ram[m][addr_of(m, wi)][w], d, k);
                        writes = writes + 1;
                    end
                end
            end
        end
    end

    initial begin
        void'($value$plusargs("hi=%d", hi));
        void'($value$plusargs("stall=%d", stall));
        for (int m = 0; m < N; ++m) begin
            rd_valid[m] = 0; wr_valid[m] = 0;
            for (int i = 0; i < (1 << PIW); ++i) begin
                pending[m][i] = 0; inflight[m][i] = 0;
                for (int r = 0; r < (1 << AW); ++r) ram[m][i][r] = '0;
            end
        end
        repeat (4) @(posedge clk);
        reset <= 0;
        wait (free[0] != '0);
        repeat (CYCLES) @(posedge clk);
        stop = 1;
        repeat (20 * hi + 2000) @(posedge clk);
        for (int m = 0; m < N; ++m)
            for (int i = 0; i < (1 << PIW); ++i)
                if (pending[m][i]) begin
                    $display("FAIL: member %0d instance %0d's read never answered", m, i);
                    errors = errors + 1;
                end
        $display("%0d reads (%0d answered), %0d writes, %0d same-row pairs, %0d split pairs, hi %0d, stall %0d", reads,
                 answered, writes, pairs, split, hi, stall);
        $display("%0d read beats, %0d write beats on AXI", ar_beats, aw_beats);
        if (errors == 0 && reads > 100) $display("PASS");
        else $display("FAILED: %0d", errors);
        $finish;
    end
endmodule
