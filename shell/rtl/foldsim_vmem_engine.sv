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

// foldsim_vmem_engine: one engine of the fixed virtual-memory shell (VMEM).
//
// The folded simulator runs a static schedule of positions ("steps"); the
// engine sees one step a host cycle at most (`step`, which the simulator
// raises only while `ready`). At a step the simulator may issue one read
// and one write of a 512-bit beat at an address its own decoded program
// formed. The engine turns that into a fixed-latency pipe:
//
//   the beat a read issued at step q returns is `land_data` at step q + L,
//   with `land_valid` high (low at a step L after one without a read).
//
// So no member of the engine needs a buffer, a tag or a table of its own:
// the landing ring is one memory of D beats indexed by the step (slot
// q mod D), filled by AXI's answers in any timing and read L steps after
// the issue. Whether the due beat is in is a count, not a flag: each step
// writes its slot's {read issued, reads issued before it} (one writer,
// distributed RAM) and the answers, in order, are counted. `ready` is low while the beat due at the next step has not
// landed, or a queue has no room: the simulator's position then waits (a
// bubble), never a wrong beat.
//
// Ordering. AXI orders no read after a write. Every read waits, before AR,
// for the B of every write taken before it (the write counter at its
// issue, against the B counter): a read sees every earlier write of any
// row, with no per-row state. Writes leave in order on one id, a beat a
// burst; reads in order on one id, so the answers come back in order and
// the slot of each is the head of a FIFO of the slots in flight.
//
// Every size is a parameter of the device (D, L, the queues, the address
// width), none of the simulated design or its instance count: the engine's
// area is the same for any target and any N. A reset sweeps the slots (D
// cycles, `ready` low); it is raised only while the engine is `idle` (no read or
// write in flight: the kernel drains before a reset).
module foldsim_vmem_engine #(
    parameter LANE  = 512,          // beat bits
    parameter BW    = 26,           // beat address bits: a region of 2^(BW+6) bytes, `base` aligned to it
    parameter D     = 2048,         // landing ring slots (a power of two)
    parameter L     = 1536,         // lead: steps from issue to landing (< D)
    parameter RQ    = 1024,         // reads waiting for their fence or AR
    parameter WQ    = 64,           // writes waiting for AW / W
    parameter OUT   = 1024,         // reads on AXI without their answer
    parameter CW    = 16,           // write / B counter bits (wraps)
    // Fence age (steps): a read waits for the B of every write taken FENCE
    // or more steps before it (0: every write taken before it, its own
    // step's too). The compiler guarantees that a row read from HBM was last
    // written at least FENCE steps earlier (a nearer row is forwarded), so
    // the reads do not wait for the writes streaming beside them.
    parameter FENCE = 0,
    localparam SW   = $clog2(D)
) (
    input  wire              clk,
    input  wire              reset,

    // The simulator's step and its requests of that step.
    input  wire              step,
    input  wire              rd_valid,
    input  wire [BW-1:0]     rd_beat,
    input  wire              wr_valid,
    input  wire [BW-1:0]     wr_beat,
    input  wire [LANE-1:0]   wr_data,
    input  wire [LANE/8-1:0] wr_strb,
    // Forward: a beat of this step that a later step of this engine reads
    // (fw_gap steps on, 4 <= fw_gap < D) goes into the ring at that step's
    // slot, with no HBM trip: rows whose next read is closer than the ring
    // (a short frame: small N) live in the ring itself. The compiler places
    // at most one landing (an HBM read's or a forward) a slot.
    input  wire              fw_valid,
    input  wire [$clog2(D)-1:0] fw_gap,
    input  wire [LANE-1:0]   fw_data,
    output reg               ready,
    // ready_ahead: a step at the next host cycle may be taken, whether or not
    // this cycle steps (both candidate due slots landed, room for two more
    // of each request), from registers alone: a simulator that decides a
    // cycle ahead of its step gates that decision with it.
    output wire              ready_ahead,
    output reg               land_valid,
    output wire [LANE-1:0]   land_data,
    // idle: nothing in flight (no write queued or without its B, no read
    // queued, on AXI or answered but not yet in the ring), registered. A
    // write's row is in HBM once the engine is idle (forwarded rows live in
    // the ring alone); the kernel raises `reset` only while idle and with no
    // step, so a reset drops nothing.
    output reg               idle,

    /* verilator lint_off UNUSEDSIGNAL */
    input  wire [63:0]       base,        // (its bits above the region's)
    /* verilator lint_on UNUSEDSIGNAL */

    // AXI4 master (one id, single-beat bursts).
    output wire              m_awvalid,
    input  wire              m_awready,
    output wire [63:0]       m_awaddr,
    output wire [7:0]        m_awlen,
    output wire              m_wvalid,
    input  wire              m_wready,
    output wire [LANE-1:0]   m_wdata,
    output wire [LANE/8-1:0] m_wstrb,
    output wire              m_wlast,
    input  wire              m_bvalid,
    output wire              m_bready,
    output wire              m_arvalid,
    input  wire              m_arready,
    output wire [63:0]       m_araddr,
    output wire [7:0]        m_arlen,
    input  wire              m_rvalid,
    output wire              m_rready,
    input  wire [LANE-1:0]   m_rdata
);
    // ---- Steps. q: the step about to be taken; due slot (q - L) mod D.
    reg  [SW-1:0] q;
    always @(posedge clk) begin
        if (reset) q <= '0;
        else       q <= q + SW'(step);
    end
    // Steps since the reset, saturating at D (the fence's history is valid
    // FENCE steps after it).
    reg  [SW:0]   sweep_done_steps;
    always @(posedge clk) begin
        if (reset)                                         sweep_done_steps <= '0;
        else if (step && sweep_done_steps != (SW+1)'(D))   sweep_done_steps <= sweep_done_steps + 1'b1;
    end


    // ---- Writes: the queue (address, data, strobes), drained to AW + W.
    localparam WQW = $clog2(WQ);
    reg  [BW-1:0]     wq_a [WQ];
    reg  [LANE-1:0]   wq_d [WQ];
    reg  [LANE/8-1:0] wq_s [WQ];
    reg  [WQW:0]      wq_wp, wq_rp;
    wire [WQW:0]      wq_n = wq_wp - wq_rp;
    wire              wq_take = step && wr_valid;
    reg  [CW-1:0]     w_taken, b_seen;     // writes taken, B's seen
    always @(posedge clk) begin
        if (wq_take) begin
            wq_a[wq_wp[WQW-1:0]] <= wr_beat;
            wq_d[wq_wp[WQW-1:0]] <= wr_data;
            wq_s[wq_wp[WQW-1:0]] <= wr_strb;
        end
    end
    // AW and W leave together (a beat a burst); both registered.
    reg               aw_v, w_v;
    reg  [BW-1:0]     aw_a;
    reg  [LANE-1:0]   w_d;
    reg  [LANE/8-1:0] w_s;
    wire              wq_pop = (wq_n != 0) && (!aw_v || m_awready) && (!w_v || m_wready);
    always @(posedge clk) begin
        if (reset) begin
            wq_wp <= '0; wq_rp <= '0; aw_v <= 1'b0; w_v <= 1'b0;
            w_taken <= '0; b_seen <= '0;
        end else begin
            wq_wp <= wq_wp + (WQW+1)'(wq_take);
            w_taken <= w_taken + CW'(wq_take);
            b_seen <= b_seen + CW'(m_bvalid);
            if (wq_pop) begin
                wq_rp <= wq_rp + 1'b1;
                aw_v <= 1'b1; w_v <= 1'b1;
            end else begin
                if (m_awready) aw_v <= 1'b0;
                if (m_wready)  w_v <= 1'b0;
            end
        end
        if (wq_pop) begin
            aw_a <= wq_a[wq_rp[WQW-1:0]];
            w_d  <= wq_d[wq_rp[WQW-1:0]];
            w_s  <= wq_s[wq_rp[WQW-1:0]];
        end
    end
    assign m_awvalid = aw_v;
    assign m_awaddr  = {base[63:BW+6], aw_a, 6'b0};
    assign m_awlen   = 8'd0;
    assign m_wvalid  = w_v;
    assign m_wdata   = w_d;
    assign m_wstrb   = w_s;
    assign m_wlast   = 1'b1;
    assign m_bready  = 1'b1;

    // The writes a read issued now must see: all taken so far (FENCE 0), or
    // those taken at least FENCE steps ago: the write count FENCE steps back,
    // kept a step (one writer, distributed RAM), read FENCE steps later.
    wire [CW-1:0] need_now;
    if (FENCE == 0) begin : g_fence_all
        assign need_now = w_taken + CW'(wq_take);
    end else begin : g_fence_age
        // (The write count sampled every FS steps, at steps k * FS: a read at
        // step q needs the sample at the first multiple of FS at or after
        // q - FENCE: it counts every write FENCE or more steps old, and a
        // few younger ones at most (waiting longer is safe). FENCE >= FS,
        // so that sample was taken before this step.)
        localparam FS = 64, FW = $clog2(D / FS);
        reg [CW-1:0] wh_m [D / FS];
        always @(posedge clk) if (step && q[$clog2(FS)-1:0] == '0) wh_m[q[SW-1 -: FW]] <= w_taken;
        /* verilator lint_off UNUSEDSIGNAL */
        wire [SW-1:0] back = q - SW'(FENCE) + SW'(FS - 1);
        /* verilator lint_on UNUSEDSIGNAL */
        assign need_now = (32'(sweep_done_steps) < FENCE) ? '0 : wh_m[back[SW-1 -: FW]];
        if (FENCE < FS || FENCE >= D) begin : g_bad
            $error("foldsim_vmem_engine: FENCE must be in [64, D)");
        end
    end
    // ---- Reads: the queue (address, the writes taken before it, its
    // slot) in block RAM, read ahead into a three-entry head so that one
    // read a cycle can leave. The head has a registered fence flag (every
    // write taken before it has its B), evaluated a cycle late against the
    // B count: late is only conservative, B's only grow.
    localparam RQW = $clog2(RQ);
    localparam RQE = BW + CW + SW;
    reg  [RQE-1:0] rq_m [RQ];
    reg  [RQW:0]   rq_wp, rq_rp;
    wire           rq_take = step && rd_valid;
    always @(posedge clk) begin
        if (rq_take) rq_m[rq_wp[RQW-1:0]] <= {rd_beat, need_now, q};
    end
    reg            m_v;                 // a RAM read issued last cycle
    reg  [RQE-1:0] m_q;
    reg  [RQE-1:0] hb [3];              // the head (hb[0]) and the next two
    reg            hf;                  // the head's fence flag
    reg  [1:0]     hn;                  // entries in hb
    wire [BW-1:0]  hd_a    = hb[0][RQE-1 -: BW];
    wire [SW-1:0]  hd_slot = hb[0][SW-1:0];
    wire [1:0]     fz;                  // the fence now, of the head and the next
    for (genvar i = 0; i < 2; ++i) begin : g_fz
        wire [CW-1:0] need = hb[i][SW +: CW];
        assign fz[i] = $signed(b_seen - need) >= 0;
    end
    // Reads on AXI without their answer: their slots, in order; room for
    // two more (registered: a cycle late is conservative).
    localparam OW_ = $clog2(OUT);
    reg  [SW-1:0]  of_m [OUT];
    reg  [OW_:0]   of_wp, of_rp;
    reg            of_ok;
    reg            ar_v;
    reg  [BW-1:0]  ar_a;
    wire           ar_go = (hn != 0) && hf && (!ar_v || m_arready) && of_ok;
    // Read the RAM while the head, with the read in flight, holds at most
    // two entries: the answer then always finds room, whatever leaves.
    wire           m_go = (rq_wp != rq_rp) && ((hn + 2'(m_v)) <= 2'd2);
    wire [1:0]     h_put = hn - 2'(ar_go);
    always @(posedge clk) begin
        if (reset) begin
            rq_wp <= '0; rq_rp <= '0; m_v <= 1'b0; hn <= '0; ar_v <= 1'b0; of_wp <= '0;
            of_ok <= 1'b0; hf <= '0;
        end else begin
            rq_wp <= rq_wp + (RQW+1)'(rq_take);
            rq_rp <= rq_rp + (RQW+1)'(m_go);
            m_v <= m_go;
            hn <= hn - 2'(ar_go) + 2'(m_v);
            if (ar_go)          ar_v <= 1'b1;
            else if (m_arready) ar_v <= 1'b0;
            of_wp <= of_wp + (OW_+1)'(ar_go);
            of_ok <= (of_wp - of_rp) < (OUT - 2);
            // The head's flag: the next entry's on a pop; low for an entry
            // joining as the head.
            hf <= (m_v && h_put == 2'd0) ? 1'b0 : ar_go ? fz[1] : fz[0];
        end
        if (m_go) m_q <= rq_m[rq_rp[RQW-1:0]];
        // The head shifts on a pop; the RAM's answer joins at the end.
        if (ar_go) begin hb[0] <= hb[1]; hb[1] <= hb[2]; end
        if (m_v) hb[h_put] <= m_q;
        if (ar_go) begin
            ar_a <= hd_a;
            of_m[of_wp[OW_-1:0]] <= hd_slot;
        end
    end
    assign m_arvalid = ar_v;
    assign m_araddr  = {base[63:BW+6], ar_a, 6'b0};
    assign m_arlen   = 8'd0;

    // ---- Answers into the ring at their slot (in order: the FIFO's head),
    // through a four-entry skid: a forward takes the ring's write port
    // first, and R waits (rready low) while the skid is nearly full.
    (* ram_style = "ultra" *) reg [LANE-1:0] ring [D];
    reg  [SW-1:0]   ak_s [4];
    reg  [LANE-1:0] ak_d [4];
    reg  [2:0]      ak_n;
    reg  [1:0]      ak_wp, ak_rp;
    wire            fw_take = step && fw_valid;
    reg             rw_en;
    reg  [SW-1:0]   rw_a;
    reg  [LANE-1:0] rw_d;
    wire            ak_pop  = (ak_n != 0) && !fw_take;
    reg             r_v;
    always @(posedge clk) begin
        if (reset) begin
            of_rp <= '0; ak_n <= '0; ak_wp <= '0; ak_rp <= '0; r_v <= 1'b0;
        end else begin
            of_rp <= of_rp + (OW_+1)'(m_rvalid && m_rready);
            ak_wp <= ak_wp + 2'(m_rvalid && m_rready);
            ak_rp <= ak_rp + 2'(ak_pop);
            ak_n  <= ak_n + 3'(m_rvalid && m_rready) - 3'(ak_pop);
            r_v   <= ak_pop;
        end
        if (m_rvalid && m_rready) begin
            ak_s[ak_wp] <= of_m[of_rp[OW_-1:0]];
            ak_d[ak_wp] <= m_rdata;
        end
        // (The slot of step q + fw_gap is that of the read issued L steps before it.)
        // (One registered write port: address, data and enable in registers,
        // then a plain write, so the ring maps to URAM.)
        rw_en <= fw_take || ak_pop;
        rw_a  <= fw_take ? (q + fw_gap - SW'(L)) : ak_s[ak_rp];
        rw_d  <= fw_take ? fw_data : ak_d[ak_rp];
        if (rw_en) ring[rw_a] <= rw_d;
    end
    assign m_rready = (ak_n < 3'd3);

    // ---- Idle (M6): every queue empty, every write's B seen, every read's
    // answer in the ring; registered (a cycle late: the kernel waits on it).
    always @(posedge clk) begin
        if (reset) idle <= 1'b0;
        else idle <= (wq_n == 0) && !aw_v && !w_v && (w_taken == b_seen) && (rq_wp == rq_rp) &&
                     !m_v && (hn == 0) && !ar_v && (of_wp == of_rp) && (ak_n == 0) && !rw_en &&
                     !step;
    end

    // ---- Landing. due = q - L and due + 1 are registers (no adder before
    // the flag selects); the ring is read at the next step's due slot.
    reg  [SW-1:0] due, due1;
    always @(posedge clk) begin
        if (reset) begin
            due <= SW'(0) - SW'(L); due1 <= SW'(1) - SW'(L);
        end else if (step) begin
            due <= due1; due1 <= due1 + 1'b1;
        end
    end
    wire [SW-1:0] due_n = step ? due1 : due;
    reg  [LANE-1:0] land_q;
    always @(posedge clk) land_q <= ring[due_n];
    assign land_data = land_q;

    // Per slot, written at every step (one writer, distributed RAM): a read
    // was issued at that step, and how many reads were issued before it.
    // Answers come back in reads' order, so the read has landed once more
    // answers than that are in the ring: a count, no flag to set or clear
    // per slot. A reset sweeps the slots to "no read" before the first step.
    localparam EW = SW + 2;             // {valid, reads before it (SW+1 bits)}
    (* ram_style = "block" *) reg [EW-1:0] iss_m [D];
    reg  [SW:0]   r_issued, r_landed;
    reg           sweep;
    reg  [SW-1:0] sw_i;
    reg           l_v;
    always @(posedge clk) begin
        l_v <= r_v && !reset;   // (an answer written into the ring last cycle)
        if (reset) begin
            r_issued <= '0; r_landed <= '0; sweep <= 1'b1; sw_i <= '0;
        end else begin
            r_issued <= r_issued + (SW+1)'(rq_take);
            r_landed <= r_landed + (SW+1)'(l_v);    // (a cycle after the ring write)
            if (sweep) begin
                sw_i <= sw_i + 1'b1;
                if (sw_i == SW'(D - 1)) sweep <= 1'b0;
            end
        end
    end
    // (The table's one write port as wires, then a plain write: block RAM.)
    wire          iss_we = reset || sweep || step;
    wire [SW-1:0] iss_wa = reset ? q : sweep ? sw_i : q;
    wire [EW-1:0] iss_wd = (reset || sweep) ? '0 : {rd_valid, r_issued};
    always @(posedge clk) if (iss_we) iss_m[iss_wa] <= iss_wd;

    // ready for the next cycle's step: its due slot landed (or none due),
    // and the queues have room for one more of each (the step this cycle
    // may take one too: two of margin). Both candidates (step or not) are
    // looked up from registers; the step picks one.
    // (The two entries in registers, read a step ahead from the RAM at
    // due + 2: a slot is written only at its own step, L steps before it is
    // due, so a copy read early is current.)
    // (e1 is the RAM's own output register, read on a step with no reset
    // or sweep on it, so the 4 K-entry table maps to block RAM: it reads as
    // none until the first step after a sweep.)
    reg  [EW-1:0] e0, iss_rd;
    wire [EW-1:0] e1;
    reg           iss_ok;
    reg  [SW-1:0] due2;
    always @(posedge clk) begin
        if (step) iss_rd <= iss_m[due2];
        if (reset || sweep) begin
            e0 <= '0; iss_ok <= 1'b0; due2 <= SW'(2) - SW'(L);
        end else if (step) begin
            e0 <= e1; iss_ok <= 1'b1; due2 <= due2 + 1'b1;
        end
    end
    assign e1 = iss_ok ? iss_rd : '0;
    wire ok0 = !e0[EW-1] || $signed(r_landed - e0[SW:0]) > 0;
    wire ok1 = !e1[EW-1] || $signed(r_landed - e1[SW:0]) > 0;
    reg  rq_ok, wq_ok;
    assign ready_ahead = !sweep && ok0 && ok1 && rq_ok && wq_ok;
    always @(posedge clk) begin
        if (reset) begin
            ready <= 1'b0; land_valid <= 1'b0; rq_ok <= 1'b0; wq_ok <= 1'b0;
        end else begin
            // (rooms a cycle late, so three of margin)
            rq_ok <= (rq_wp - rq_rp) < (RQ - 3);
            wq_ok <= wq_n < (WQ - 3);
            ready <= !sweep && (step ? ok1 : ok0) && rq_ok && wq_ok;
            land_valid <= step ? e1[EW-1] : e0[EW-1];
        end
    end
`ifdef SIMULATION
    // Contracts the compiler keeps (checked in simulation): a forward's gap
    // in [4, D); one landing a slot: no forward into the slot of a step whose
    // read was issued (its slot's entry valid when the forward is taken).
    always @(posedge clk) if (!reset && step && fw_valid) begin
        if (fw_gap < 4)
            $error("foldsim_vmem_engine: forward gap %0d below 4", fw_gap);
        if (rd_valid && fw_gap == SW'(L))
            $error("foldsim_vmem_engine: a forward and a read land at one step");
    end
`endif
endmodule
