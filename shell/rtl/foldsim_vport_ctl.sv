// Copyright © 2019-2023
//
// Licensed under the Apache License, Version 2.0 (the "License");
// you may not use this file except in compliance with the License.
// You may obtain a copy of the License at
// http://www.apache.org/licenses/LICENSE-2.0
//
// Unless required by applicable law or agreed to in writing, software
// distributed under the License is distributed on an "AS IS" BASIS,
// WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
// See the License for the specific language governing permissions and
// limitations under the License.

// A static port (foldsim_vport) behind foldsim_vmem's ports and contract, so
// the kernel can take it in a controller's place (foldsim --vmem-controller
// vport): the same parameters (those of a host cache, forwarding and the
// hazard table are accepted and unused) and the same guarantees per
// (tag, instance, row) -- a read observes every earlier write of its row
// (it waits for the B of the newest earlier write of its row's hash entry, HZ), a read-first
// pair's read the row before its write (the write waits for the read), a
// write-first pair's read the row after it (the read waits for the write's
// B); answers tagged with the instance, here in request order.
//
// Row `row` of instance `inst` lives at base + ((row * INSTANCES + inst) <<
// log2(ROW_BYTES)), as in foldsim_vmem; ROW_BYTES of at least 64 (rows that
// share 64-byte lines are foldsim_vmem's alone). A row of BEATS beats is one
// burst; its answer's beats are put together into the row here.
//
// Known-zero rows: where KNOWN_ZERO is set and `zero` is high when a reset
// starts, the port writes zeros over the image's `BYTES` bytes after the
// reset's drain (no bit per row on chip); free returns after it. Without
// `zero` it behaves as foldsim_vmem without the bits. The fill is skipped
// while the image is clean: `zero` rose (the host cleared the region and
// said so) and no write was taken since, as on the reset a runtime gives
// right after its clear (the port keeps that state for its fill); so is
// the known-zero bits' sweep.
// The first write of a never-written row (its block's bit clear, `zero`
// high) is made whole: every byte of its beats enabled, the bytes its mask
// leaves out written as zeros, which is what the row holds. Memory's copy of
// a row is so never read before the controller wrote all of it (a bit a row,
// KZ_SHIFT 0), whatever memory held: a region the host did not clear, as
// behind a master's window. With requests of their own beats (VAR_LEN) the
// write covers its request's beats, so a row's requests must all be of the
// same beats (foldsim_vmem_pool: a row is one member's).
//
// Lanes (LANES >= 1): N masters instead of the one (m_*), a row's beats
// striped over them so the controller moves up to N beats a host cycle --
// row beat b on lane (b + rot) mod N, as that lane's beat b / N, where rot is
// the row's rotation (LANE_ROTATE, default 1: its index in the image mod N;
// 0: none), so the rows' first beats, and the narrow requests, spread over
// the lanes instead of all starting on lane 0. Each lane is a
// foldsim_vport of its own on its master (l_*): rows of LB = ceil(BEATS / N)
// beats in its own region, row `row` of instance `inst` at the lane's base +
// ((row * INSTANCES + inst) << log2(LANE_ROW_BYTES)). A request goes to
// every lane holding one of its beats (VAR_LEN: the lanes below its beats
// count), each lane with its own write numbers (a table a lane, as below),
// so every guarantee holds per lane, and a row is the sum of its lanes'
// beats. The lanes' answers wait in a beat FIFO each; a row leaves once
// every lane of it gave its beats (in request order: each lane answers in
// order). The reads between the input and their row's answer are at most
// RCAP (the room counts them), so the FIFOs never overflow. Lane regions:
// LANE_FIXED, a fixed base each (LANE_BASE[l*64 +: 64], up to 64 lanes: a channel's aperture, the V80's
// direct HBM ports), each lane zero-filling its own region (foldsim_vport
// OWN_FILL: where `zero` rises, as the host clears a placed region, and
// with KNOWN_ZERO at a reset with `zero`, as the one port does); else slices of the placed region, lane l at base + l x the
// lane's bytes (the host clears them with the region). LANE_ASYNC: the lanes'
// AXI side in m_clk at 256 bits (foldsim_vport ASYNC), else 512 bits in clk.
// LANE_SAME_CLOCK (LANE_ASYNC with m_clk tied to clk): the lanes cross without
// synchronizers (foldsim_vport SAME_CLOCK).
// LANES 0: the one master m_* (the lanes' ports unused).
//
// `moving` is high from `move` until the drain ends; the new base takes
// effect then. Telemetry: [0] reads taken, [1] writes taken, [2] reads
// answered on chip (known-zero), [3] host cycles the head read waited (fence
// or AXI room), [4] host cycles the head write waited (its pair's read, AXI
// room, AW), [5] host cycles with no room, [6] host cycles with a read on AXI.
module foldsim_vport_ctl #(
    parameter IW             = 8,
    parameter AW             = 10,
    parameter DW             = 512,
    parameter MW             = DW / 8,
    parameter RDW_READ_FIRST = 1,
    parameter QUEUE          = 32,
    parameter AXI_ID_W       = 4,
    parameter OUTSTANDING    = 16,
    parameter INSTANCES      = 1 << IW,
    /* verilator lint_off UNUSEDPARAM */
    parameter CACHE_ROWS     = 0,
    parameter HAZARD_BITS    = 8,
    parameter SEQ_W          = 16,
    parameter FORWARD        = 1,
    /* verilator lint_on UNUSEDPARAM */
    parameter KNOWN_ZERO     = 1,
    // Known-zero blocks (KNOWN_ZERO): a bit per block of 2^KZ_SHIFT rows of
    // the image (row * INSTANCES + inst) says whether a write took it since
    // the reset; while `zero` is high a read of an untouched block is
    // answered zero on chip (no memory read), as foldsim_vmem's bits do.
    parameter KZ_SHIFT       = 0,
    parameter ROW_BYTES      = (((DW + 7) / 8) > 64) ? (1 << $clog2((DW + 7) / 8)) : 64,
    parameter TAGW           = 0,
    parameter WRITES_OUT     = 128,
    parameter TELEMETRY      = 1,
    // Read-after-write by a table of 2^HZ write numbers indexed by a hash of
    // the row (foldsim_vport HZ), not every earlier write: as foldsim_vmem's
    // hazard table (HAZARD_BITS), at most the image's rows.
    parameter HZ             = 11,
    // The image's bytes (the zero fill's extent; the compiler's, from
    // foldsim_sim.json: its rows times INSTANCES times ROW_BYTES).
    parameter longint BYTES  = 0,
    // Requests of their own beats (1): rd_len / wr_len give each request's
    // beats - 1 (at most the row's), its burst covering those beats of its
    // row only -- a pool's member narrower than the pool's rows
    // (foldsim_vmem_pool) moves its own beats, not the widest member's. A
    // row's other beats are then neither read (the answer's beats above the
    // request's are left over from earlier answers: the receiver takes only
    // its own bits) nor written. 0: every request the whole row.
    parameter VAR_LEN        = 0,
    // Lanes (above): 0 for the one master m_*.
    parameter LANES          = 0,
    parameter LANE_ASYNC     = 0,
    parameter LANE_SAME_CLOCK = 0,
    parameter LANE_FIXED     = 0,
    parameter [64*64-1:0] LANE_BASE = '0,
    // (Lanes) Rotate each row's lanes by its index (above); 0: beat b on lane b mod N.
    parameter LANE_ROTATE    = 1,
    // (Lanes) Reads between the input and their answer, at most.
    parameter RCAP           = 64,
    localparam TEL_N         = 7,
    localparam TEL_W         = 48,
    localparam NL            = (LANES > 0) ? LANES : 1,
    localparam LAXW          = (LANE_ASYNC != 0) ? 256 : 512
) (
    input  wire                        clk,
    input  wire                        reset,

    input  wire                        rd_valid,
    input  wire [IW+TAGW-1:0]          rd_inst,
    input  wire [AW-1:0]               rd_row,
    // (VAR_LEN) The read's beats - 1, with rd_valid; else unused.
    input  wire [$clog2(((DW + 7) / 8 * 8 + 511) / 512 + 1)-1:0] rd_len,

    input  wire                        wr_valid,
    input  wire [IW+TAGW-1:0]          wr_inst,
    input  wire [AW-1:0]               wr_row,
    input  wire [DW-1:0]               wr_data,
    input  wire [MW-1:0]               wr_mask,
    // (VAR_LEN) The write's beats - 1, with wr_valid; else unused.
    input  wire [$clog2(((DW + 7) / 8 * 8 + 511) / 512 + 1)-1:0] wr_len,

    output reg                         rsp_valid,
    output reg  [IW+TAGW-1:0]          rsp_inst,
    output wire [DW-1:0]               rsp_data,

    output reg  [$clog2(QUEUE+1)-1:0]  free,

    input  wire [63:0]                 base,
    input  wire                        zero,
    input  wire                        move,
    output wire                        moving,

    // (Unused with lanes; the lanes' ports unused without.)
    /* verilator lint_off UNUSEDSIGNAL */
    output wire                        m_awvalid,
    input  wire                        m_awready,
    output wire [63:0]                 m_awaddr,
    output wire [AXI_ID_W-1:0]         m_awid,
    output wire [7:0]                  m_awlen,
    output wire                        m_wvalid,
    input  wire                        m_wready,
    output wire [511:0]                m_wdata,
    output wire [63:0]                 m_wstrb,
    output wire                        m_wlast,
    input  wire                        m_bvalid,
    output wire                        m_bready,
    input  wire [AXI_ID_W-1:0]         m_bid,
    output wire                        m_arvalid,
    input  wire                        m_arready,
    output wire [63:0]                 m_araddr,
    output wire [AXI_ID_W-1:0]         m_arid,
    output wire [7:0]                  m_arlen,
    input  wire                        m_rvalid,
    output wire                        m_rready,
    input  wire [511:0]                m_rdata,
    input  wire [AXI_ID_W-1:0]         m_rid,
    input  wire                        m_rlast,

    // (Lanes) The lanes' masters, lane l's bits at l: one AXI id (0) each,
    // in m_clk where LANE_ASYNC.
    input  wire                        m_clk,
    output wire [NL-1:0]               l_awvalid,
    input  wire [NL-1:0]               l_awready,
    output wire [NL*64-1:0]            l_awaddr,
    output wire [NL*8-1:0]             l_awlen,
    output wire [NL-1:0]               l_wvalid,
    input  wire [NL-1:0]               l_wready,
    output wire [NL*LAXW-1:0]          l_wdata,
    output wire [NL*LAXW/8-1:0]        l_wstrb,
    output wire [NL-1:0]               l_wlast,
    input  wire [NL-1:0]               l_bvalid,
    output wire [NL-1:0]               l_bready,
    output wire [NL-1:0]               l_arvalid,
    input  wire [NL-1:0]               l_arready,
    output wire [NL*64-1:0]            l_araddr,
    output wire [NL*8-1:0]             l_arlen,
    input  wire [NL-1:0]               l_rvalid,
    output wire [NL-1:0]               l_rready,
    input  wire [NL*LAXW-1:0]          l_rdata,
    input  wire [NL-1:0]               l_rlast,
    /* verilator lint_on UNUSEDSIGNAL */

    output wire [TEL_N*TEL_W-1:0]      tel
);
    localparam DB    = (DW + 7) / 8 * 8;
    localparam RB    = $clog2(ROW_BYTES);
    localparam BEATS = (DB + 511) / 512;          // a row's data beats (its burst)
    localparam LW    = (BEATS > 1) ? $clog2(BEATS) : 1;
    localparam KB    = $clog2(INSTANCES);
    localparam POW2  = ((INSTANCES & (INSTANCES - 1)) == 0) ? 1 : 0;
    localparam OW    = AW + KB + RB - 6;       // a row's beat offset bits
    localparam IT    = IW + TAGW;
    localparam FW    = $clog2(QUEUE + 1);

`ifdef SIMULATION
    initial begin
        if (ROW_BYTES < 64 || (ROW_BYTES & (ROW_BYTES - 1)) != 0 || ROW_BYTES * 8 < DB)
            $error("foldsim_vport_ctl: ROW_BYTES must be a power of two of at least 64 and DW/8");
        if (BYTES % 64 != 0)
            $error("foldsim_vport_ctl: the image must be whole beats");
    end
    always @(posedge clk)
        if (VAR_LEN != 0 && !reset && ((rd_valid && 32'(rd_len) >= BEATS) || (wr_valid && 32'(wr_len) >= BEATS)))
            $error("foldsim_vport_ctl: a request of more beats than its row's %0d", BEATS);
`endif

    // A row's beat offset: (row * INSTANCES + inst) << (RB - 6).
    function automatic [OW-1:0] offset_of(input [AW-1:0] row, input [IW-1:0] inst);
        if (POW2 != 0)
            offset_of = ((OW'(row) << KB) | (OW'(inst) & OW'(INSTANCES - 1))) << (RB - 6);
        else
            offset_of = OW'((OW'(row) * OW'(INSTANCES) + OW'(inst)) << (RB - 6));
    endfunction

    // Inputs registered twice (q: the multiply, where INSTANCES is not a
    // power of two, and the known-zero lookup; q2: the decision), a read and
    // its pair's write together; a read and a write of one row of one
    // instance in a host cycle are a pair.
    localparam LWID  = AW + KB;                  // a row's index in the image
    localparam KZB   = (KNOWN_ZERO != 0) ? ((LWID > KZ_SHIFT) ? LWID - KZ_SHIFT : 1) : 1;
    function automatic [LWID-1:0] index_of(input [AW-1:0] row, input [IW-1:0] inst);
        if (POW2 != 0)
            index_of = (LWID'(row) << KB) | (LWID'(inst) & LWID'(INSTANCES - 1));
        else
            index_of = LWID'(LWID'(row) * LWID'(INSTANCES) + LWID'(inst));
    endfunction
    reg            q_rd, q_wr, q_pair;
    reg  [KZB-1:0] q_rblk, q_wblk;
    reg  [OW-1:0]  q_raddr, q_waddr;
    reg  [IT-1:0]  q_rtag;
    reg  [DW-1:0]  q_wdata;
    reg  [MW-1:0]  q_wmask;
    reg  [LW-1:0]  q_rlen, q_wlen;
    always @(posedge clk) begin
        q_rlen  <= (VAR_LEN != 0) ? LW'(rd_len) : LW'(BEATS - 1);
        q_wlen  <= (VAR_LEN != 0) ? LW'(wr_len) : LW'(BEATS - 1);
        q_rd    <= rd_valid && !reset;
        q_wr    <= wr_valid && !reset;
        q_pair  <= rd_valid && wr_valid && rd_inst == wr_inst && rd_row == wr_row;
        q_raddr <= offset_of(rd_row, rd_inst[IW-1:0]);
        q_rblk  <= KZB'(index_of(rd_row, rd_inst[IW-1:0]) >> KZ_SHIFT);
        q_wblk  <= KZB'(index_of(wr_row, wr_inst[IW-1:0]) >> KZ_SHIFT);
        q_waddr <= offset_of(wr_row, wr_inst[IW-1:0]);
        q_rtag  <= rd_inst;
        q_wdata <= wr_data;
        q_wmask <= wr_mask;
    end

    // The image clean: `zero` rose since the last write taken.
    reg            z_q, clean;
    always @(posedge clk) begin
        z_q <= zero;
        if (q_wr)
            clean <= 1'b0;
        else if (zero && !z_q)
            clean <= 1'b1;
    end
    wire [FW-1:0]  rd_free, wr_free;
    wire           busy;
    wire [2:0]     p_stat;
    // A row answered by the port(s) this cycle (its tag), a zero answer.
    wire           c_emit, z_emit;
    wire [IT-1:0]  c_tag;
    // (Lanes) The room the rows in flight leave (QUEUE with one master).
    wire [FW-1:0]  cap_room;

    // ---- Known-zero blocks: looked up at the input register, the read
    // decided a host cycle later (q2): an untouched block (and `zero`) is
    // answered on chip, else the read goes to the port. A write sets its
    // block's bit as it is taken; the bits are cleared after a reset or a
    // move, a block a host cycle, while the room stays 0.
    localparam KZ    = (KNOWN_ZERO != 0) ? 1 : 0;
    localparam NBLK  = 1 << KZB;
    reg            kz_bits [NBLK];
    reg            kz_hit;                   // the q2 read's block untouched
    reg            q2_rd, q2_new, q2_wr, q2_pair;
    reg  [OW-1:0]  q2_waddr;
    reg  [DW-1:0]  q2_wdata;
    reg  [MW-1:0]  q2_wmask;
    reg            kz_wq;                    // the q2 write's block was written before it
    reg  [OW-1:0]  q2_raddr;
    reg  [IT-1:0]  q2_rtag;
    reg  [LW-1:0]  q2_rlen, q2_wlen;
    reg  [KZB:0]   kz_sweep;                 // blocks left to clear (+1: busy)
    wire           sweeping = (KZ != 0) && kz_sweep != 0;
    // (The bit memory in the plain form of a RAM -- one write port, which
    // also reads the bit it replaces, and one registered read -- so tools
    // take it as one: an array of registers with a read mux of 2^KZB inputs
    // is not.)
    wire           kz_we = (KZ != 0) && (sweeping || q_wr);
    wire [KZB-1:0] kz_wa = sweeping ? KZB'(kz_sweep - 1'b1) : q_wblk;
    reg            kz_rd;
    always @(posedge clk) begin
        if (kz_we)
            kz_bits[kz_wa] <= !sweeping;
        kz_wq <= kz_bits[kz_wa];
        kz_rd <= kz_bits[q_rblk];
    end
    // The q write's data bits its mask enables (a mask bit a row, or a
    // group of whole bytes).
    wire [DW-1:0]  q_wkeep;
    for (genvar i = 0; i < DW; ++i) begin : g_keep
        assign q_wkeep[i] = q_wmask[(MW == 1) ? 0 : (i / 8) / ((DB / 8) / MW)];
    end
    reg            kz_same;                  // a write-first pair's write of the block
    always @(posedge clk)
        kz_same <= q_wr && q_wblk == q_rblk && RDW_READ_FIRST == 0;
    always @* kz_hit = (KZ != 0) && !kz_rd && !kz_same;
    always @(posedge clk) begin
        q2_rd    <= q_rd;
        q2_new   <= q_pair && (RDW_READ_FIRST == 0);
        q2_wr    <= q_wr;
        q2_pair  <= q_pair && (RDW_READ_FIRST != 0);
        q2_waddr <= q_waddr;
        q2_wdata <= (KZ != 0) ? (q_wdata & q_wkeep) : q_wdata;
        q2_wmask <= q_wmask;
        q2_raddr <= q_raddr;
        q2_rtag  <= q_rtag;
        q2_rlen  <= q_rlen;
        q2_wlen  <= q_wlen;
        // (A clean image skips the sweep too: a block's stale bit then only
        // sends its reads to memory, which holds zero.)
        if (KZ != 0) begin
            if (move || (reset && !clean))
                kz_sweep <= (KZB+1)'(NBLK);
            else if (sweeping)
                kz_sweep <= kz_sweep - 1'b1;
        end
    end
    // The q2 write is its row's first: made whole. Its data already holds
    // zeros where its mask is off (q_wkeep above: bytes no strobe selects,
    // so of no account in any other write), and only the mask is widened
    // here, a gate before the port.
    wire           w_whole = (KZ != 0) && !kz_wq && zero;
    wire [MW-1:0]  q2_wmask_w = q2_wmask | {MW{w_whole}};
    wire           z_ans  = (KZ != 0) && q2_rd && kz_hit && zero;
    wire           p_rd   = q2_rd && !z_ans;     // a read for the port(s)

    // Zero answers waiting for a cycle without the port's answer (a cycle
    // with no beat, between rows): while the port's rows stream back to back
    // they wait, and the room (below) keeps them within the ZQ entries.
    // (QUEUE + the two stages' reads + margin: idle, the room is QUEUE, as
    // foldsim_vmem_group's drain expects of a controller.)
    localparam ZQ  = 64;
    localparam ZW  = $clog2(ZQ);
    reg  [IT-1:0]  zq_mem [ZQ];
    reg  [ZW:0]    zq_head, zq_tail;
    wire           zq_any = zq_head != zq_tail;

    if (LANES == 0) begin : g_one
        /* verilator lint_off UNUSEDSIGNAL */
        wire           p_rsp_copied;         // (no copies)
        /* verilator lint_on UNUSEDSIGNAL */
        wire           p_rsp_valid, p_rsp_last;
        wire [IT-1:0]  p_rsp_tag;
        /* verilator lint_off UNUSEDSIGNAL */
        wire [LW-1:0]  p_rsp_beat;            // (unused with one-beat rows)
        /* verilator lint_on UNUSEDSIGNAL */
        wire [511:0]   p_rsp_data;
        // ---- The write-number table (HZ > 0): 2^HZE entries by a hash of the
        // row (its beat offset above its alignment bits, as foldsim_vport's),
        // each the number of the newest write taken of a row hashing there, in
        // a block RAM: written as a write is taken (q2), read a host cycle ahead
        // at the input register (q) for the read the port takes at q2. A write
        // taken in the lookup's own cycle is the newest of its entry (a bypass);
        // a write-first pair's read takes its own write's number. The port
        // checks the number against the writes in flight (foldsim_vport NEED_IN).
        localparam HZE = (HZ < AW + KB) ? HZ : AW + KB;
        localparam HB  = (HZE > 0) ? HZE : 1;
        localparam KSH = RB - 6;
        function automatic [HB-1:0] bucket_of(input [OW-1:0] a);
            bucket_of = '0;
            for (int i = KSH; i < OW; i++)
                bucket_of[(i - KSH) % HB] = bucket_of[(i - KSH) % HB] ^ a[i];
        endfunction
        wire [15:0]    w_count;
        (* ram_style = "block" *) reg [15:0] hz_ram [1 << HB];
        reg  [15:0]    hz_q, hz_byp_n;
        reg            hz_byp;
        wire [HB-1:0]  hz_ra = bucket_of(q_raddr);
        wire [HB-1:0]  hz_wa = bucket_of(q2_waddr);
        always @(posedge clk) begin
            if (HZE > 0 && q2_wr)
                hz_ram[hz_wa] <= w_count + 16'd1;
            hz_q     <= hz_ram[hz_ra];
            hz_byp   <= q2_wr && hz_wa == hz_ra;
            hz_byp_n <= w_count + 16'd1;
        end
        wire [15:0]    p_need = q2_new ? w_count + 16'd1 : hz_byp ? hz_byp_n : hz_q;
    
        foldsim_vport #(
            .DW(DB), .MW(MW), .TW(IT), .OW(OW), .QUEUE(QUEUE), .OUTSTANDING(OUTSTANDING), .WRITES_OUT(WRITES_OUT),
            .AXI_RD_OUT(0), .AXI_WR_OUT(0), .MAX_BURST(1),
            .ZERO_FILL(KNOWN_ZERO), .HZ(HZE), .KS(RB - 6), .NEED_IN(1)
        ) port (
            .clk(clk), .reset(reset),
            .rd_valid(p_rd), .rd_addr(q2_raddr), .rd_len(q2_rlen), .rd_tag(q2_rtag), .rd_fence(4'd0),
            .rd_new(q2_new), .rd_copy(1'b0), .rd_copy_addr({OW{1'b0}}), .rd_after_copies(1'b0),
            .wr_valid(q2_wr), .wr_addr(q2_waddr), .wr_len(q2_wlen), .wr_pair(q2_pair && p_rd),
            .wr_data(DB'(q2_wdata)), .wr_mask(q2_wmask_w),
            .rsp_valid(p_rsp_valid), .rsp_tag(p_rsp_tag), .rsp_beat(p_rsp_beat), .rsp_last(p_rsp_last), .rsp_copied(p_rsp_copied),
            .rsp_data(p_rsp_data),
            .rd_free(rd_free), .wr_free(wr_free),
            .base(base), .bytes(64'(BYTES)), .zero(zero), .move(move), .busy(busy), .stat(p_stat), .m_clk(clk),
            .rd_need(p_need), .w_count(w_count),
            .m_awvalid(m_awvalid), .m_awready(m_awready), .m_awaddr(m_awaddr), .m_awlen(m_awlen),
            .m_wvalid(m_wvalid), .m_wready(m_wready), .m_wdata(m_wdata), .m_wstrb(m_wstrb), .m_wlast(m_wlast),
            .m_bvalid(m_bvalid), .m_bready(m_bready), .m_arvalid(m_arvalid), .m_arready(m_arready),
            .m_araddr(m_araddr), .m_arlen(m_arlen), .m_rvalid(m_rvalid), .m_rready(m_rready), .m_rdata(m_rdata),
            .m_rlast(m_rlast));

        // The answer's beats put together into its row; a zero answer (in a
        // cycle without a beat, between rows) clears the row.
        reg            mid_row;
        assign z_emit = zq_any && !p_rsp_valid && !mid_row;
        assign c_emit = p_rsp_valid && p_rsp_last;
        assign c_tag  = p_rsp_tag;
        if (BEATS > 1) begin : g_rows
            /* verilator lint_off UNUSEDSIGNAL */
            reg [BEATS*512-1:0] row_q;
            /* verilator lint_on UNUSEDSIGNAL */
            always @(posedge clk)
                if (z_emit)
                    row_q <= '0;
                else if (p_rsp_valid)
                    row_q[32'(p_rsp_beat) * 512 +: 512] <= p_rsp_data;
            assign rsp_data = row_q[DW-1:0];
        end else begin : g_beat
            /* verilator lint_off UNUSEDSIGNAL */
            reg [511:0] row_q;
            /* verilator lint_on UNUSEDSIGNAL */
            always @(posedge clk)
                if (z_emit)
                    row_q <= '0;
                else if (p_rsp_valid)
                    row_q <= p_rsp_data;
            assign rsp_data = row_q[DW-1:0];
        end
        always @(posedge clk) begin
            if (p_rsp_valid) mid_row <= !p_rsp_last;
            if (reset) mid_row <= 1'b0;
        end
`ifdef SIMULATION
        initial mid_row = 1'b0;
        initial for (int i = 0; i < (1 << HB); i++) hz_ram[i] = '0;
        initial hz_byp = 1'b0;
`endif
        assign l_awvalid = '0; assign l_awaddr = '0; assign l_awlen = '0; assign l_wvalid = '0;
        assign l_wdata = '0; assign l_wstrb = '0; assign l_wlast = '0; assign l_bready = '0;
        assign l_arvalid = '0; assign l_araddr = '0; assign l_arlen = '0; assign l_rready = '0;
        assign cap_room = FW'(QUEUE);
    end else begin : g_lanes
        // ---- Lanes: row beat b on lane (b + rot) mod NL, as its beat b / NL.
        localparam LB    = (BEATS + NL - 1) / NL;            // a lane's beats of a row
        localparam LDB   = LB * 512;
        localparam LRB   = 64 << $clog2(LB);                 // a lane's row bytes
        localparam LKS   = $clog2(LRB) - 6;
        localparam LOW   = LWID + LKS;                       // a lane's beat offset bits
        localparam LLW   = (LB > 1) ? $clog2(LB) : 1;        // a lane request's beats - 1
        localparam LCW   = $clog2(LB + 1);                   // a lane's beats of a row (count)
        localparam LMW   = (MW == 1) ? 1 : LB * 64;          // a lane's mask bits (bytes, or the row's one)
        localparam MGRP  = (DB / 8) / MW;                    // bytes a row mask bit
        localparam longint LBYTES = (BYTES / ROW_BYTES) * LRB;
        localparam longint LSPAN  = (LBYTES + 4095) / 4096 * 4096;
        localparam HZL   = (HZ < LWID) ? HZ : LWID;
        localparam HBL   = (HZL > 0) ? HZL : 1;
        localparam OD    = 1 << $clog2(RCAP);                // the order FIFO
        localparam ODW   = $clog2(OD);
        localparam LFL   = $clog2(RCAP * LB);                // a lane's beat FIFO (log2)
        localparam VW    = (NL > 1) ? $clog2(NL) : 1;        // a lane number
        // (The rotation: the row index mod NL, from its low bits: exact for a power of two, else of the
        // low log2(NL) + 4 bits, within 1/16 of even.)
        localparam RTW   = (NL > 1 && (1 << $clog2(NL)) == NL) ? $clog2(NL) : (($clog2(NL) + 4 < LWID) ? $clog2(NL) + 4 : LWID);
`ifdef SIMULATION
        initial begin
            if (LANE_FIXED == 0 && longint'(NL) * LSPAN > BYTES)
                $error("foldsim_vport_ctl: %0d lanes of %0d bytes pass the image's %0d", NL, LSPAN, BYTES);
            if (MW != 1 && (DB / 8) % MW != 0)
                $error("foldsim_vport_ctl: lanes take a mask of a bit a row or of whole bytes a bit");
            if (RCAP < 8)
                $error("foldsim_vport_ctl: RCAP of at least 8");
            if (NL > 64)
                $error("foldsim_vport_ctl: at most 64 lanes (LANE_BASE)");
        end
`endif
        // A request of len + 1 beats: its beats at row beats v, v + NL, .. (lane (v + rot) mod NL).
        function automatic [LCW-1:0] cnt_of(input [LW-1:0] len, input int v);
            int n;
            n = int'(len) + 1;
            cnt_of = (n > v) ? LCW'((n - 1 - v) / NL + 1) : '0;
        endfunction
        // A row's rotation; lane l's row beats under a rotation (v: beats v, v + NL, ..).
        function automatic [VW-1:0] rot_of(input [LWID-1:0] idx);
            /* verilator lint_off UNUSEDSIGNAL */
            reg [LWID-1:0] x;
            /* verilator lint_on UNUSEDSIGNAL */
            x = idx;
            rot_of = (LANE_ROTATE != 0 && NL > 1) ? VW'(int'(x[RTW-1:0]) % NL) : '0;
        endfunction
        function automatic [VW-1:0] v_of(input int l, input [VW-1:0] r);
            int t;
            t = l + NL - int'(r);
            v_of = VW'((t >= NL) ? t - NL : t);
        endfunction
        function automatic [HBL-1:0] lbucket(input [LWID-1:0] idx);
            lbucket = '0;
            for (int i = 0; i < LWID; i++)
                lbucket[i % HBL] = lbucket[i % HBL] ^ idx[i];
        endfunction
        // A row's index in the image (row * INSTANCES + inst), from its offset.
        wire [LWID-1:0] q_ridx  = LWID'(q_raddr >> (RB - 6));
        wire [LWID-1:0] q2_ridx = LWID'(q2_raddr >> (RB - 6));
        wire [LWID-1:0] q2_widx = LWID'(q2_waddr >> (RB - 6));
        wire [VW-1:0]   q2_rrot = rot_of(q2_ridx);
        wire [VW-1:0]   q2_wrot = rot_of(q2_widx);
        wire [BEATS*512-1:0] wpad = (BEATS*512)'(q2_wdata);
        // The write's byte enables (a row-wide bit stays one bit).
        /* verilator lint_off UNUSEDSIGNAL */
        wire [BEATS*64-1:0]  wbyte;                 // (unused with a row-wide bit)
        /* verilator lint_on UNUSEDSIGNAL */
        for (genvar k = 0; k < BEATS * 64; ++k) begin : g_wb
            if (MW == 1) begin : g_one_bit
                assign wbyte[k] = 1'b0;
            end else begin : g_bytes
                assign wbyte[k] = (k < DB / 8) ? q2_wmask_w[k / MGRP] : 1'b0;
            end
        end

        wire [NL-1:0]    lr, lw, lbusy, lfv;
        wire [NL-1:0]    lpop;
        wire [511:0]     lfd [NL];
        wire [FW-1:0]    lrf [NL], lwf [NL];
        wire [2:0]       lstat [NL];
        reg  [1:0]       rst_q;                      // the two host cycles after a reset
        always @(posedge clk) rst_q <= {rst_q[0], reset};
        wire             flush = reset || (|rst_q[1:0]);

        for (genvar l = 0; l < NL; ++l) begin : g_lane
            wire [VW-1:0]  rv_l = v_of(l, q2_rrot);
            wire [VW-1:0]  wv_l = v_of(l, q2_wrot);
            wire [LCW-1:0] rcnt = cnt_of(q2_rlen, int'(rv_l));
            wire [LCW-1:0] wcnt = cnt_of(q2_wlen, int'(wv_l));
            assign lr[l] = p_rd && rcnt != 0;
            assign lw[l] = q2_wr && wcnt != 0;
            wire [LLW-1:0] rlen = LLW'(rcnt - 1'b1);
            wire [LLW-1:0] wlen = LLW'(wcnt - 1'b1);
            wire [LOW-1:0] roff = LOW'(q2_ridx) << LKS;
            wire [LOW-1:0] woff = LOW'(q2_widx) << LKS;
            // Its beat j: the row's beat j * NL + wv_l (none past the row).
            reg  [LDB-1:0] ldata;
            reg  [LMW-1:0] lmask;
            always @* begin
                ldata = '0;
                for (int j = 0; j < LB; j++)
                    for (int u = 0; u < NL; u++)
                        if (j * NL + u < BEATS && 32'(wv_l) == u)
                            ldata[j*512 +: 512] = wpad[(j*NL+u)*512 +: 512];
            end
            if (MW == 1) begin : g_m1
                always @* lmask = q2_wmask_w;
            end else begin : g_mb
                always @* begin
                    lmask = '0;
                    for (int j = 0; j < LB; j++)
                        for (int u = 0; u < NL; u++)
                            if (j * NL + u < BEATS && 32'(wv_l) == u)
                                lmask[j*64 +: 64] = wbyte[(j*NL+u)*64 +: 64];
                end
            end
            // The lane's write numbers (as the one port's table above).
            wire [15:0]    wc;
            (* ram_style = "block" *) reg [15:0] hz_ram [1 << HBL];
            reg  [15:0]    hz_q, hz_byp_n;
            reg            hz_byp;
            wire [HBL-1:0] hz_ra = lbucket(q_ridx);
            wire [HBL-1:0] hz_wa = lbucket(q2_widx);
            always @(posedge clk) begin
                if (HZL > 0 && lw[l])
                    hz_ram[hz_wa] <= wc + 16'd1;
                hz_q     <= hz_ram[hz_ra];
                hz_byp   <= lw[l] && hz_wa == hz_ra;
                hz_byp_n <= wc + 16'd1;
            end
            wire [15:0]    need = (q2_new && lw[l]) ? wc + 16'd1 : hz_byp ? hz_byp_n : hz_q;
            reg  [63:0]    lbase;
            always @(posedge clk)
                lbase <= (LANE_FIXED != 0) ? LANE_BASE[l*64 +: 64] : base + 64'(longint'(l) * LSPAN);
            wire           rv;
            wire [511:0]   rd;
            /* verilator lint_off UNUSEDSIGNAL */
            wire           r_last, r_cp;
            wire           r_tag;
            wire [LLW-1:0] r_beat;
            /* verilator lint_on UNUSEDSIGNAL */
            foldsim_vport #(
                .DW(LDB), .MW(LMW), .TW(1), .OW(LOW), .QUEUE(QUEUE), .OUTSTANDING(OUTSTANDING),
                .WRITES_OUT(WRITES_OUT), .AXI_RD_OUT(0), .AXI_WR_OUT(0), .MAX_BURST(1),
                .ZERO_FILL((KNOWN_ZERO != 0 || LANE_FIXED != 0) ? 1 : 0), .HZ(HZL), .KS(LKS), .NEED_IN(1),
                .ASYNC(LANE_ASYNC), .SAME_CLOCK(LANE_SAME_CLOCK), .BASE_ALIGNED(LANE_FIXED), .OWN_FILL(LANE_FIXED), .RESET_FILL(KNOWN_ZERO)
            ) port (
                .clk(clk), .reset(reset),
                .rd_valid(lr[l]), .rd_addr(roff), .rd_len(rlen), .rd_tag(1'b0), .rd_fence(4'd0),
                .rd_new(q2_new && lw[l]), .rd_copy(1'b0), .rd_copy_addr({LOW{1'b0}}), .rd_after_copies(1'b0),
                .wr_valid(lw[l]), .wr_addr(woff), .wr_len(wlen), .wr_pair(q2_pair && lr[l]),
                .wr_data(ldata), .wr_mask(lmask),
                .rsp_valid(rv), .rsp_tag(r_tag), .rsp_beat(r_beat), .rsp_last(r_last), .rsp_copied(r_cp),
                .rsp_data(rd),
                .rd_free(lrf[l]), .wr_free(lwf[l]),
                .base(lbase), .bytes(64'(LBYTES)), .zero(zero), .move(move), .busy(lbusy[l]), .stat(lstat[l]),
                .m_clk(m_clk), .rd_need(need), .w_count(wc),
                .m_awvalid(l_awvalid[l]), .m_awready(l_awready[l]), .m_awaddr(l_awaddr[l*64 +: 64]),
                .m_awlen(l_awlen[l*8 +: 8]),
                .m_wvalid(l_wvalid[l]), .m_wready(l_wready[l]), .m_wdata(l_wdata[l*LAXW +: LAXW]),
                .m_wstrb(l_wstrb[l*LAXW/8 +: LAXW/8]), .m_wlast(l_wlast[l]),
                .m_bvalid(l_bvalid[l]), .m_bready(l_bready[l]),
                .m_arvalid(l_arvalid[l]), .m_arready(l_arready[l]), .m_araddr(l_araddr[l*64 +: 64]),
                .m_arlen(l_arlen[l*8 +: 8]),
                .m_rvalid(l_rvalid[l]), .m_rready(l_rready[l]), .m_rdata(l_rdata[l*LAXW +: LAXW]),
                .m_rlast(l_rlast[l]));
            // Its answers' beats, in order, until their row leaves.
            foldsim_vport_lfifo #(.W(512), .LOG(LFL)) bq (
                .clk(clk), .clear(flush), .push(rv && !flush), .din(rd),
                .valid(lfv[l]), .pop(lpop[l]), .dout(lfd[l]));
`ifdef SIMULATION
            initial begin
                for (int i = 0; i < (1 << HBL); i++) hz_ram[i] = '0;
                hz_byp = 1'b0;
            end
`endif
        end

        // ---- The rows in flight (the order of the lanes' answers): tag, beats.
        reg  [IT-1:0]  o_tag [OD];
        reg  [LW-1:0]  o_len [OD];
        reg  [VW-1:0]  o_rot [OD];
        reg  [ODW:0]   o_head, o_tail;
        wire           o_push = p_rd && !flush;
        wire           hv     = o_head != o_tail;
        wire [LW-1:0]  hlen   = o_len[o_head[ODW-1:0]];
        wire [VW-1:0]  hrot   = o_rot[o_head[ODW-1:0]];
        wire [VW-1:0]  hv_l [NL];
        reg  [LCW-1:0] got [NL];
        wire [NL-1:0]  ldone;
        for (genvar l = 0; l < NL; ++l) begin : g_take
            assign hv_l[l] = v_of(l, hrot);
            wire [LCW-1:0] need_b = cnt_of(hlen, int'(hv_l[l]));
            assign lpop[l]  = hv && !flush && lfv[l] && got[l] != need_b;
            assign ldone[l] = got[l] == need_b || (lpop[l] && got[l] + 1'b1 == need_b);
        end
        wire           all_done = hv && !flush && (&ldone);
        assign c_emit = all_done;
        assign c_tag  = o_tag[o_head[ODW-1:0]];
        /* verilator lint_off UNUSEDSIGNAL */
        reg  [BEATS*512-1:0] row_q;
        /* verilator lint_on UNUSEDSIGNAL */
        reg            rz;                           // the answer out is a zero answer
        always @(posedge clk) begin
            if (o_push) begin
                o_tag[o_tail[ODW-1:0]] <= q2_rtag;
                o_len[o_tail[ODW-1:0]] <= q2_rlen;
                o_rot[o_tail[ODW-1:0]] <= q2_rrot;
                o_tail <= o_tail + 1'b1;
            end
            for (int l = 0; l < NL; l++) begin
                if (lpop[l])
                    for (int j = 0; j < LB; j++)
                        for (int u = 0; u < NL; u++)
                            if (32'(got[l]) == j && 32'(hv_l[l]) == u && j * NL + u < BEATS)
                                row_q[(j*NL+u)*512 +: 512] <= lfd[l];
                if (all_done) got[l] <= '0;
                else if (lpop[l]) got[l] <= got[l] + 1'b1;
            end
            if (all_done) o_head <= o_head + 1'b1;
            rz <= z_emit;
            if (flush) begin
                o_head <= o_tail + (ODW+1)'(o_push);
                for (int l = 0; l < NL; l++) got[l] <= '0;
            end
        end
        assign z_emit   = zq_any && !all_done;
        assign rsp_data = rz ? '0 : row_q[DW-1:0];

        // Room: the lanes' least, and the rows in flight within RCAP (as the
        // zero queue's room below: every read on its way counts, with a margin).
        wire [ODW:0]   o_used = o_tail - o_head;
        wire [ODW+1:0] c_pend = (ODW+2)'(o_used) + (ODW+2)'(q2_rd) + (ODW+2)'(q_rd) + (ODW+2)'(rd_valid && !reset);
        wire [ODW+1:0] c_cap  = (ODW+2)'(RCAP - 4);
        wire [ODW+1:0] c_free = (c_pend >= c_cap) ? '0 : c_cap - c_pend;
        reg  [FW-1:0]  c_room;
        always @(posedge clk)
            c_room <= (c_free >= (ODW+2)'(QUEUE)) ? FW'(QUEUE) : FW'(c_free);
        assign cap_room = c_room;
        reg  [FW-1:0]  rmin, wmin;
        always @* begin
            rmin = lrf[0];
            wmin = lwf[0];
            for (int l = 1; l < NL; l++) begin
                if (lrf[l] < rmin) rmin = lrf[l];
                if (lwf[l] < wmin) wmin = lwf[l];
            end
        end
        assign rd_free = rmin;
        assign wr_free = wmin;
        assign busy    = |lbusy;
        reg  [2:0]     st;
        always @* begin
            st = '0;
            for (int l = 0; l < NL; l++) st = st | lstat[l];
        end
        assign p_stat = st;
        assign m_awvalid = 1'b0; assign m_awaddr = '0; assign m_awlen = '0; assign m_wvalid = 1'b0;
        assign m_wdata = '0; assign m_wstrb = '0; assign m_wlast = 1'b0; assign m_bready = 1'b0;
        assign m_arvalid = 1'b0; assign m_araddr = '0; assign m_arlen = '0; assign m_rready = 1'b0;
`ifdef SIMULATION
        always @(posedge clk)
            if (!flush && o_push && o_used == (ODW+1)'(OD))
                $error("foldsim_vport_ctl: more than %0d rows in flight", OD);
        initial begin
            o_head = '0; o_tail = '0; rz = 1'b0; rst_q = '0;
            for (int l = 0; l < NL; l++) got[l] = '0;
        end
`endif
    end
    assign m_awid = '0;
    assign m_arid = '0;
    assign moving = busy || sweeping;
    always @(posedge clk) begin
        rsp_valid <= c_emit || z_emit;
        rsp_inst  <= z_emit ? zq_mem[zq_head[ZW-1:0]] : c_tag;
        if (z_ans) begin
            zq_mem[zq_tail[ZW-1:0]] <= q2_rtag;
            zq_tail <= zq_tail + 1'b1;
        end
        if (z_emit) zq_head <= zq_head + 1'b1;
        if (reset) zq_head <= zq_tail + (ZW+1)'(z_ans);
    end

    // Room: the port's, less the requests in the input register; and the
    // zero queue's. Any read taken may become a zero answer (decided at q2),
    // so the zero room counts the queue's entries and every read on its way
    // to it: those in q2 and q, and the one at the input, which the room,
    // registered here and again as `free`, cannot see when the consumer acts
    // on it (the consumer's own margin, free >= 2 in foldsim_vmem_group,
    // covers the read it takes in that cycle). Four entries of margin; the
    // difference never wraps (no room below zero).
    wire [ZW:0]   zq_used  = zq_tail - zq_head;
    wire [ZW+1:0] zq_pend  = (ZW+2)'(zq_used) + (ZW+2)'(q2_rd) + (ZW+2)'(q_rd) + (ZW+2)'(rd_valid && !reset);
    wire [ZW+1:0] zq_cap   = (ZW+2)'(ZQ - 4);
    wire [ZW+1:0] zq_free  = (zq_pend >= zq_cap) ? '0 : zq_cap - zq_pend;
    reg  [FW-1:0] zq_room;
    always @(posedge clk)
        zq_room <= (KZ == 0 || zq_free >= (ZW+2)'(QUEUE)) ? FW'(QUEUE) : FW'(zq_free);
`ifdef SIMULATION
    always @(posedge clk)
        if (!reset && zq_used > (ZW+1)'(ZQ))
            $error("foldsim_vport_ctl: %0d zero answers waiting, past the queue's %0d", zq_used, ZQ);
`endif
    wire [FW-1:0] rd_room0 = rd_free - FW'(q_rd) - FW'(q2_rd);
    wire [FW-1:0] rd_room1 = (rd_room0 < zq_room) ? rd_room0 : zq_room;
    wire [FW-1:0] rd_room  = (rd_room1 < cap_room) ? rd_room1 : cap_room;
    wire [FW-1:0] wr_room  = wr_free - FW'(q_wr) - FW'(q2_wr);
    wire [FW-1:0] room_min = (rd_room < wr_room) ? rd_room : wr_room;
    always @(posedge clk) begin
        if (reset || sweeping)
            free <= '0;
        else
            free <= room_min;
    end

    // Telemetry (the port's status registered first: counted a cycle late).
    reg [TEL_W-1:0] t_rd, t_wr, t_zero, t_rwait, t_wwait, t_full, t_busy;
    reg [2:0]       stat_q;
    always @(posedge clk) stat_q <= p_stat;
    always @(posedge clk) begin
        if (reset) begin
            t_rd <= '0; t_wr <= '0; t_zero <= '0; t_rwait <= '0; t_wwait <= '0; t_full <= '0; t_busy <= '0;
        end else if (TELEMETRY != 0) begin
            t_rd    <= t_rd + TEL_W'(q_rd);
            t_wr    <= t_wr + TEL_W'(q_wr);
            t_zero  <= t_zero + TEL_W'(z_ans);
            t_rwait <= t_rwait + TEL_W'(stat_q[0]);
            t_wwait <= t_wwait + TEL_W'(stat_q[1]);
            t_full  <= t_full + TEL_W'(free == 0);
            t_busy  <= t_busy + TEL_W'(stat_q[2]);
        end
    end
    assign tel = {t_busy, t_full, t_wwait, t_rwait, t_zero, t_wr, t_rd};

`ifdef SIMULATION
    initial begin
        rsp_valid = 1'b0;
        free = '0;
        q_rd = 1'b0;
        q_wr = 1'b0;
        q2_rd = 1'b0;
        q2_wr = 1'b0;
        kz_sweep = '0;
        z_q = 1'b0;
        clean = 1'b0;
        kz_rd = 1'b1;
        kz_wq = 1'b1;
        kz_same = 1'b0;
        zq_head = '0;
        zq_room = '0;
        zq_tail = '0;
        for (int i = 0; i < NBLK; i++) kz_bits[i] = 1'b0;
    end
`endif
endmodule

// A FIFO of one clock, the first word shown (valid / dout) ahead of its pop:
// a block RAM read into a register stage, then the output stage. Nothing
// stops a push: its sender keeps within the entries (2^LOG, plus the two
// stages). `clear` empties it. It lives here, beside its one user, so the
// controller's source lists stay as they were.
/* verilator lint_off DECLFILENAME */
module foldsim_vport_lfifo #(
    parameter W   = 512,
    parameter LOG = 6
) (
    input  wire         clk,
    input  wire         clear,
    input  wire         push,
    input  wire [W-1:0] din,
    output reg          valid,
    input  wire         pop,
    output reg  [W-1:0] dout
);
    localparam N = 1 << LOG;
    (* ram_style = "block" *) reg [W-1:0] mem [N];
    reg  [LOG:0] wp, rp;
    reg          mv;                        // the RAM's read register holds a word
    reg  [W-1:0] md;
    wire         m_go  = mv && (!valid || pop);
    wire         rd_go = (wp != rp) && (!mv || m_go);
    always @(posedge clk) begin
        if (push) begin
            mem[wp[LOG-1:0]] <= din;
            wp <= wp + 1'b1;
        end
        if (rd_go) begin
            md <= mem[rp[LOG-1:0]];
            rp <= rp + 1'b1;
        end
        if (rd_go) mv <= 1'b1;
        else if (m_go) mv <= 1'b0;
        if (m_go) begin
            dout  <= md;
            valid <= 1'b1;
        end else if (pop)
            valid <= 1'b0;
        if (clear) begin
            rp    <= wp + (LOG+1)'(push);
            mv    <= 1'b0;
            valid <= 1'b0;
        end
    end
`ifdef SIMULATION
    always @(posedge clk)
        if (!clear && push && (wp - rp) == (LOG+1)'(N))
            $error("foldsim_vport_lfifo: a push into a full FIFO of %0d", N);
    initial begin
        wp = '0; rp = '0; mv = 1'b0; valid = 1'b0;
    end
`endif
endmodule
/* verilator lint_on DECLFILENAME */
