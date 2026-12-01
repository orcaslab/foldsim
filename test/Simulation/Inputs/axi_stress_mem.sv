// axi_stress_mem: an AXI4 slave memory that behaves as the device memory may under
// load, as the emulator's stressed mode does (foldsim_emul FOLDSIM_EMUL_STALL,
// FOLDSIM_EMUL_MEM_JITTER): each ready low at random (+stall percent), a read's
// beats and a write's B raised only at random once due (1 to +hi host cycles
// on, up to +jitter later) and then held until taken (VALID never drops), in
// order per id, ids interleaved; a write applied to memory only at its B, a
// read taking memory's lines at its AR. 64-byte lines from BASE, zero where
// never written. `dead` stops it answering anything (a slave that never
// answers): ready stays low and nothing is raised.
//
// Its own checks: no W beat past its burst's AWLEN (WLAST where it must be),
// an AR or AW is never withdrawn once offered, R and B ready are not required.
// `pending` counts what it still owes the master.
`timescale 1ns/1ps
module axi_stress_mem #(
    parameter ID_W = 2,
    parameter DW = 512,
    parameter longint BASE = 64'h1000_0000,
    parameter NAME = "mem"
) (
    input  wire              clk,
    input  wire              dead,
    input  wire              awvalid,
    output reg               awready,
    input  wire [63:0]       awaddr,
    input  wire [ID_W-1:0]   awid,
    input  wire [7:0]        awlen,
    input  wire              wvalid,
    output reg               wready,
    input  wire [DW-1:0]     wdata,
    input  wire [DW/8-1:0]   wstrb,
    input  wire              wlast,
    output reg               bvalid,
    input  wire              bready,
    output reg  [ID_W-1:0]   bid,
    input  wire              arvalid,
    output reg               arready,
    input  wire [63:0]       araddr,
    input  wire [ID_W-1:0]   arid,
    input  wire [7:0]        arlen,
    output reg               rvalid,
    input  wire              rready,
    output reg  [DW-1:0]     rdata,
    output reg               rlast,
    output reg  [ID_W-1:0]   rid,
    output int               pending,
    output int               errors
);
    localparam NI = 1 << ID_W, LB = DW / 8;
    int hi = 40, stall = 0, jitter = 0;
    initial begin
        void'($value$plusargs("hi=%d", hi));
        void'($value$plusargs("stall=%d", stall));
        void'($value$plusargs("jitter=%d", jitter));
        awready = 0; wready = 0; arready = 0; bvalid = 0; rvalid = 0; rlast = 0; bid = '0; rid = '0; rdata = '0;
        pending = 0; errors = 0;
    end
    reg [DW-1:0] mem [longint];
    function automatic [DW-1:0] line(input longint a);
        line = mem.exists(a) ? mem[a] : '0;
    endfunction
    longint now = 0;
    always @(posedge clk) now <= now + 1;

    typedef struct { longint addr; int beats; int id; } burst_t;
    burst_t aw_q[$];
    int wcount = 0, wexpect = -1;   // beats of the W burst in progress; its AWLEN+1 if known
    int wbursts_ahead = 0;          // whole W bursts before their AW
    reg [DW-1:0] wbuf[$];
    reg [LB-1:0] sbuf[$];
    int wburst_len[$];
    longint b_at[NI][$];
    longint b_addr[NI][$];
    int     b_beats[NI][$];
    reg [DW-1:0] b_data[NI][$][$];
    reg [LB-1:0] b_strb[NI][$][$];
    reg [DW-1:0] r_data[NI][$];
    reg          r_last[NI][$];
    longint      r_at[NI][$];
    reg ar_off = 0, aw_off = 0;
    reg [63:0] ar_off_a, aw_off_a;
    reg [7:0]  awlens[$];

    always @(posedge clk) begin
        // Offers are never withdrawn.
        if (ar_off && !(arvalid && araddr == ar_off_a)) begin
            $display("FAIL: %s: an offered AR withdrawn or changed at %0d", NAME, now); errors = errors + 1;
        end
        if (aw_off && !(awvalid && awaddr == aw_off_a)) begin
            $display("FAIL: %s: an offered AW withdrawn or changed at %0d", NAME, now); errors = errors + 1;
        end
        ar_off <= arvalid & ~arready; ar_off_a <= araddr;
        aw_off <= awvalid & ~awready; aw_off_a <= awaddr;
        awready <= !dead && (($urandom % 100) >= stall);
        wready  <= !dead && (($urandom % 100) >= stall);
        arready <= !dead && (($urandom % 100) >= stall);
        if (awvalid & awready) begin
            aw_q.push_back('{longint'(awaddr), int'(awlen) + 1, int'(awid)});
            awlens.push_back(awlen);
            pending = pending + 1;
        end
        if (wvalid & wready) begin
            wbuf.push_back(wdata);
            sbuf.push_back(wstrb);
            wcount = wcount + 1;
            if (wlast) begin
                wburst_len.push_back(wcount);
                wcount = 0;
            end
        end
        // A burst whose AW and whole W are in: its B (and its write) later.
        while (aw_q.size() && wburst_len.size()) begin
            burst_t b;
            automatic reg [DW-1:0] d[$];
            automatic reg [LB-1:0] s[$];
            longint t;
            int n;
            b = aw_q.pop_front();
            n = wburst_len.pop_front();
            void'(awlens.pop_front());
            if (n != b.beats) begin
                $display("FAIL: %s: a W burst of %0d beats for an AW of %0d at %0d", NAME, n, b.beats, now);
                errors = errors + 1;
            end
            for (int k = 0; k < n; ++k) begin
                d.push_back(wbuf.pop_front());
                s.push_back(sbuf.pop_front());
            end
            t = now + 1 + longint'($urandom % hi) + (jitter > 0 ? longint'($urandom % jitter) : 0);
            if (b_at[b.id].size() && t < b_at[b.id][$]) t = b_at[b.id][$];
            b_at[b.id].push_back(t); b_addr[b.id].push_back(b.addr); b_beats[b.id].push_back(n);
            b_data[b.id].push_back(d); b_strb[b.id].push_back(s);
        end
        // A beat past its AW's length (the AW known): WLAST late.
        if (awlens.size() && wcount > int'(awlens[0]) + 1) begin
            $display("FAIL: %s: W burst longer than its AWLEN at %0d", NAME, now); errors = errors + 1;
        end
        if (bvalid & bready) begin
            bvalid <= 0;
            pending = pending - 1;
        end
        if (!dead && (!bvalid || bready) && ($urandom % 100) >= stall) begin
            int id;
            id = int'($urandom % NI);
            for (int k = 0; k < NI; ++k)
                if (!(b_at[id].size() && b_at[id][0] <= now)) id = (id + 1) % NI;
            if (b_at[id].size() && b_at[id][0] <= now) begin
                for (int k = 0; k < b_beats[id][0]; ++k) begin
                    longint a;
                    reg [DW-1:0] l;
                    a = (b_addr[id][0] - BASE) / LB + k;
                    l = line(a);
                    for (int j = 0; j < LB; ++j)
                        if (b_strb[id][0][k][j]) l[j*8 +: 8] = b_data[id][0][k][j*8 +: 8];
                    mem[a] = l;
                end
                void'(b_at[id].pop_front()); void'(b_addr[id].pop_front()); void'(b_beats[id].pop_front());
                void'(b_data[id].pop_front()); void'(b_strb[id].pop_front());
                bvalid <= 1; bid <= ID_W'(id);
            end
        end
        if (arvalid & arready) begin
            longint t;
            t = now + 1 + longint'($urandom % hi) + (jitter > 0 ? longint'($urandom % jitter) : 0);
            if (r_at[arid].size() && t < r_at[arid][$]) t = r_at[arid][$];
            for (int k = 0; k <= int'(arlen); ++k) begin
                r_data[arid].push_back(line((araddr - BASE) / LB + k));
                r_last[arid].push_back(k == int'(arlen));
                r_at[arid].push_back(t);
            end
            pending = pending + 1;
        end
        if (rvalid & rready) begin
            rvalid <= 0;
            if (rlast) pending = pending - 1;
        end
        if (!dead && (!rvalid || rready) && ($urandom % 100) >= stall) begin
            int id;
            id = int'($urandom % NI);
            for (int k = 0; k < NI; ++k)
                if (!(r_at[id].size() && r_at[id][0] <= now)) id = (id + 1) % NI;
            if (r_at[id].size() && r_at[id][0] <= now) begin
                rvalid <= 1; rid <= ID_W'(id);
                rdata <= r_data[id].pop_front();
                rlast <= r_last[id].pop_front();
                void'(r_at[id].pop_front());
            end
        end
    end
endmodule
