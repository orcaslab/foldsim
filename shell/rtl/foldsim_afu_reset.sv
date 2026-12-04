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

`include "foldsim_regs.vh"

// The kernel's drain-then-reset: a reset the host asks for that is safe for
// the device memory's interconnect whatever the kernel is doing, a stuck
// target or memory controller included, so a new run or a new image never
// needs a power cycle. The shell's reset (ap_rst_n) is not one: the shell
// asserts it only when it reprograms the kernel clock or loads a design, and
// a design load over masters with transactions in flight is what resets the
// host. The kernel's own target reset (FOLDSIM_CMD_RESET) is a token the
// target takes, and a stuck target takes none.
//
// A write of FOLDSIM_REG_RST_CTRL bit 0 starts a sequence (foldsim_axi_drain
// gates every master, `gate_cmd`):
//   QUIESCE  no new AR or AW leaves any master; what is in flight finishes.
//            All drained -> HOLD. Not within TIMEOUT host cycles: REFUSED,
//            nothing reset, the gates kept quiescing (a design load stays
//            unsafe while FOLDSIM_RST_STATUS_DRAINED is low).
//   HOLD     the host's accesses to the control endpoint are held, the one in
//            flight finishes.
//   RESET    the kernel's reset (`core_reset`, into its reset tree, and its
//            virtual memories' pools' hard reset: their controllers reset
//            without first draining their FIFOs into them), RESET_CYCLES host
//            cycles at least, and the gates isolate: they answer the masters
//            in the interconnect's place from here on, never before (a kernel
//            still running would take their answers as memory's).
//   SETTLE   the kernel comes out of reset; its controllers finish their
//            reset drains against the gates. All quiet (no request for the
//            gates' QUIET cycles) -> CLOSE; still issuing after SETTLE_CYCLES
//            (a kernel that runs on after its reset): CLOSE all the same, and
//            FOLDSIM_RST_STATUS_ACTIVE says so.
//   CLOSE    the gates finish what they took and take nothing new; what the
//            kernel offers then goes to the interconnect after REOPEN, as new
//            requests. Not within SETTLE_CYCLES (a write the kernel never
//            finishes): UNSETTLED, the masters kept isolated (a design load is
//            safe, the kernel is not clean).
//   REOPEN   the masters on the interconnect again. DONE.
// A write of RST_CTRL bit 2 (PARK) runs the same sequence but ends after
// SETTLE with the masters still isolated (DONE, ISOLATED): the host parks the
// kernel so before a design load over it, and at its own exit. A load asserts
// the shell's reset (ap_rst_n, which does not drain) and may change the kernel
// clock while the platform reconfigures; whatever a master still has in flight
// then, or issues on its way through that reset (a virtual memory's
// controller reads), reaches an interconnect that is being replaced. On an
// XRT card the platform loses it and the gate and the controller wait for its
// answer for good; on the V80 a direct HBM port left with a cut transaction
// stays wedged until the static shell is reset.
// A platform may also hand the kernel R and B answers no request asked for
// during the load: parked, the gates take and drop them (foldsim_axi_drain).
// Parked, the gates answer whatever the kernel issues through the load; the
// next GO resets the kernel again behind them (as after UNSETTLED), then
// closes and reopens them.
// FOLDSIM_REG_RST_STATUS has the outcome and a count of sequences ended: the
// host has its answer once the count moved. A write while a sequence runs
// is ignored; a new one after UNSETTLED resets the kernel again, still
// isolated.
//
// The host's control port goes through here: the reset block's registers
// (FOLDSIM_REG_RST_*, the 32 bytes at 0x1000) are answered here, everything
// else goes to the control endpoint (foldsim_ctrl, `c_*`) one access at a
// time, with its 12 address bits as before. An access never goes to the
// endpoint while the kernel is in reset (`core_in_reset`, the kernel's reset
// register, whatever reset it), and one in flight when a reset comes (the
// shell's) is answered here: a host access must always end. So is one the
// endpoint leaves unanswered for CTL_TIMEOUT host cycles (a read then reads
// all ones; FOLDSIM_RST_STATUS bit 13 says it happened): a host read that
// never completes takes the host down on the V80, whose shell has no
// firewall to answer for a kernel.
//
// The watchdog (FOLDSIM_REG_RST_WDOG): the host cycles since the target last
// finished a cycle (`progress`); past the limit, a sticky status bit. It
// only reports.
//
// Nothing here has a reset: the shell resets the kernel when it reprograms
// the kernel clock (every open, every design write), and a sequence and the
// masters' isolation must outlive that. Every register is zero (idle, open)
// when the kernel is configured.
module foldsim_afu_reset #(
    parameter ADDR_W        = 16,
    // The address bits passed on (c_awaddr, c_araddr): the endpoint's 12, or
    // more where another block sits behind here beside it (FoldScout's
    // configuration registers, the profile stream's; foldsim_axil_split).
    parameter C_ADDR_W      = 12,
    parameter GATES         = 1,
    parameter TIMEOUT       = 1 << 20,
    parameter SETTLE_CYCLES = 1 << 20,
    parameter RESET_CYCLES  = 64,
    parameter CTL_TIMEOUT   = 4096,
    // The device-memory masters with a window (FOLDSIM_REG_MWIN, at most
    // FOLDSIM_MWIN_MAX; 0: none) and what FOLDSIM_REG_MWIN_INFO reads.
    parameter MWIN          = 0,
    parameter [31:0] MWIN_INFO = 32'd0,
    // Each window when the kernel is configured, master i's at bits
    // [64 i +: 64] (4 KiB aligned: its bits [11:0] are ignored): what a
    // master adds until the host writes its window. 0: nothing, every master
    // at the addresses it computes.
    parameter [64*`FOLDSIM_MWIN_MAX-1:0] MWIN_DEFAULT = '0
) (
    input  wire              clk,

    // The host's control port.
    input  wire              s_awvalid,
    output wire              s_awready,
    input  wire [ADDR_W-1:0] s_awaddr,
    input  wire              s_wvalid,
    output wire              s_wready,
    input  wire [31:0]       s_wdata,
    output reg               s_bvalid,
    input  wire              s_bready,
    input  wire              s_arvalid,
    output wire              s_arready,
    input  wire [ADDR_W-1:0] s_araddr,
    output reg               s_rvalid,
    input  wire              s_rready,
    output reg  [31:0]       s_rdata,

    // The control endpoint's.
    output reg               c_awvalid,
    input  wire              c_awready,
    output reg  [C_ADDR_W-1:0] c_awaddr,
    output reg               c_wvalid,
    input  wire              c_wready,
    output reg  [31:0]       c_wdata,
    input  wire              c_bvalid,
    output wire              c_bready,
    output reg               c_arvalid,
    input  wire              c_arready,
    output reg  [C_ADDR_W-1:0] c_araddr,
    input  wire              c_rvalid,
    output wire              c_rready,
    input  wire [31:0]       c_rdata,

    // The masters' gates (foldsim_axi_drain), ANDed / ORed over them.
    output reg  [1:0]        gate_cmd,
    // The gates are not passing (a sequence runs, or its masters stay
    // quiesced or isolated).
    output wire              drain_on,
    input  wire              gate_at,
    input  wire              gate_ack,
    input  wire [31:0]       gate_busy,
    input  wire              gate_dirty,

    output reg               core_reset,
    input  wire              core_in_reset,
    input  wire              progress,

    // Master i's window, bits [64 i +: 64] (zero past MWIN).
    output wire [64*`FOLDSIM_MWIN_MAX-1:0] mwin
);
    localparam [1:0] PASS = 2'b00, QUIESCE = 2'b01, ABSORB = 2'b11, CLOSE = 2'b10;
    localparam [3:0] S_IDLE = 4'd0, S_QUIESCE = 4'd1, S_HOLD = 4'd3, S_RESET = 4'd4,
                     S_SETTLE = 4'd5, S_CLOSE = 4'd6, S_REOPEN = 4'd7;
    localparam TW = $clog2(((TIMEOUT > SETTLE_CYCLES) ? TIMEOUT : SETTLE_CYCLES) + 1);
    localparam RW = $clog2(RESET_CYCLES + 1);

    // ---- The control port ----
    reg        aw_got, w_got, ar_got, wr_act, rd_act, c_aw_done, c_w_done;
    reg [ADDR_W-1:0] aw_addr, ar_addr;
    reg [31:0] w_data;
    reg        hold;
    reg [3:0]  state;
    reg        go_req, wd_clear, park_req;
    reg [15:0] wd_limit;
    reg [31:0] r_local;
    reg [31:0] mwin_word;   // the window register a read names (below)
    localparam CW = $clog2(CTL_TIMEOUT + 1);
    reg [CW-1:0] c_wait;
    reg          c_lost;      // an access the endpoint never answered (sticky)
    // The answer to an abandoned access the endpoint took, still to come:
    // dropped when it does (the endpoint answers in order, one at a time).
    reg          c_stale_r, c_stale_b;
    wire         c_late = (c_wait == CW'(CTL_TIMEOUT));
`ifdef SIMULATION
    initial begin
        aw_got = 1'b0; w_got = 1'b0; ar_got = 1'b0; wr_act = 1'b0; rd_act = 1'b0;
        c_aw_done = 1'b0; c_w_done = 1'b0; s_bvalid = 1'b0; s_rvalid = 1'b0;
        c_awvalid = 1'b0; c_wvalid = 1'b0; c_arvalid = 1'b0; hold = 1'b0;
        go_req = 1'b0; wd_clear = 1'b0; park_req = 1'b0; wd_limit = '0; c_wait = '0; c_lost = 1'b0;
        c_stale_r = 1'b0; c_stale_b = 1'b0;
    end
`endif
    // The reset block: 0x1000-0x103F (its registers and MWIN_INFO), and the
    // masters' windows, 0x1100-0x11FF.
    function automatic logic local_addr(input [ADDR_W-1:0] a);
        local_addr = ((32'(a) >> 6) == (32'(`FOLDSIM_REG_RST_ID) >> 6))
                  || ((32'(a) >> 8) == (32'(`FOLDSIM_REG_MWIN(0)) >> 8));
    endfunction
    function automatic logic mwin_addr(input [ADDR_W-1:0] a);
        mwin_addr = (32'(a) >> 8) == (32'(`FOLDSIM_REG_MWIN(0)) >> 8);
    endfunction
    assign s_awready = ~aw_got;
    assign s_wready  = ~w_got;
    assign s_arready = ~ar_got;
    assign c_bready  = 1'b1;
    assign c_rready  = 1'b1;
    wire   to_ctrl   = ~hold & ~core_in_reset;
    wire   wr_go     = aw_got & w_got & ~wr_act & ~s_bvalid;
    wire   rd_go     = ar_got & ~rd_act & ~s_rvalid;
    always @(posedge clk) begin
        go_req   <= 1'b0;
        wd_clear <= 1'b0;
        park_req <= 1'b0;
        if (s_awvalid & s_awready) begin
            aw_got  <= 1'b1;
            aw_addr <= s_awaddr;
        end
        if (s_wvalid & s_wready) begin
            w_got  <= 1'b1;
            w_data <= s_wdata;
        end
        if (wr_go && local_addr(aw_addr)) begin
            aw_got   <= 1'b0;
            w_got    <= 1'b0;
            s_bvalid <= 1'b1;
            if (!mwin_addr(aw_addr) && aw_addr[5:0] == 6'(`FOLDSIM_REG_RST_CTRL)) begin
                go_req   <= w_data[0] | w_data[2];
                wd_clear <= w_data[1];
                park_req <= w_data[2];
            end
            if (!mwin_addr(aw_addr) && aw_addr[5:0] == 6'(`FOLDSIM_REG_RST_WDOG))
                wd_limit <= w_data[15:0];
        end else if (wr_go && to_ctrl) begin
            wr_act    <= 1'b1;
            c_awvalid <= 1'b1;
            c_wvalid  <= 1'b1;
            c_awaddr  <= aw_addr[C_ADDR_W-1:0];
            c_wdata   <= w_data;
            c_aw_done <= 1'b0;
            c_w_done  <= 1'b0;
        end
        if (wr_act) begin
            if (c_awvalid & c_awready) begin
                c_awvalid <= 1'b0;
                c_aw_done <= 1'b1;
            end
            if (c_wvalid & c_wready) begin
                c_wvalid <= 1'b0;
                c_w_done <= 1'b1;
            end
            // Its answer; or a reset took the endpoint and the access with it:
            // answered here.
            if ((c_bvalid & c_aw_done & c_w_done & ~c_stale_b) | core_in_reset | c_late) begin
                c_stale_b <= c_late & ~core_in_reset & ~c_bvalid & (c_aw_done | c_w_done | (c_awvalid & c_awready)
                                                        | (c_wvalid & c_wready));
                wr_act    <= 1'b0;
                c_awvalid <= 1'b0;
                c_wvalid  <= 1'b0;
                aw_got    <= 1'b0;
                w_got     <= 1'b0;
                s_bvalid  <= 1'b1;
            end
        end
        if (s_bvalid & s_bready)
            s_bvalid <= 1'b0;

        if (s_arvalid & s_arready) begin
            ar_got  <= 1'b1;
            ar_addr <= s_araddr;
        end
        if (rd_go && local_addr(ar_addr)) begin
            ar_got   <= 1'b0;
            s_rvalid <= 1'b1;
            s_rdata  <= r_local;
        end else if (rd_go && to_ctrl) begin
            rd_act    <= 1'b1;
            c_arvalid <= 1'b1;
            c_araddr  <= ar_addr[C_ADDR_W-1:0];
        end
        if (rd_act) begin
            if (c_arvalid & c_arready)
                c_arvalid <= 1'b0;
            if ((c_rvalid & ~c_arvalid & ~c_stale_r) | core_in_reset | c_late) begin
                c_stale_r <= c_late & ~core_in_reset & ~c_rvalid & (~c_arvalid | c_arready);
                rd_act    <= 1'b0;
                c_arvalid <= 1'b0;
                ar_got    <= 1'b0;
                s_rvalid  <= 1'b1;
                s_rdata   <= (core_in_reset | c_late) ? 32'hFFFF_FFFF : c_rdata;
            end
        end
        c_wait <= (wr_act | rd_act) & ~c_late ? c_wait + 1'b1 : '0;
        // A stale answer, dropped; a reset of the endpoint drops it there.
        if ((c_rvalid & c_stale_r) | core_in_reset)
            c_stale_r <= 1'b0;
        if ((c_bvalid & c_stale_b) | core_in_reset)
            c_stale_b <= 1'b0;
        if (c_late & ~core_in_reset)
            c_lost <= 1'b1;
        if (s_rvalid & s_rready)
            s_rvalid <= 1'b0;
    end
    wire ctl_idle = ~wr_act & ~rd_act;

    // ---- The sequence ----
    reg [TW-1:0]  timer;
    reg [RW-1:0]  rcnt;
    reg [2:0]     run;          // consecutive cycles the gates' answer held
    reg [3:0]     hold_tail;
    reg           done, refused, unsettled, dirty, active, park;
    reg [15:0]    seqs;
    reg [31:0]    cycles, last_cycles, refused_busy;
`ifdef SIMULATION
    initial begin
        state = S_IDLE; gate_cmd = PASS; core_reset = 1'b0; timer = '0; rcnt = '0; run = '0; hold_tail = '0;
        done = 1'b0; refused = 1'b0; unsettled = 1'b0; dirty = 1'b0; active = 1'b0; park = 1'b0; seqs = '0; cycles = '0; last_cycles = '0;
        refused_busy = '0;
    end
`endif
    wire want_at  = (state == S_RESET) | (state == S_REOPEN);
    wire gates_ok = want_at ? gate_at : gate_ack;
    wire steady   = (run == 3'd4);
    wire expired  = (state == S_SETTLE || state == S_CLOSE) ? (timer == TW'(SETTLE_CYCLES)) : (timer == TW'(TIMEOUT));
    reg ending;
    always @(*) begin
        ending = 1'b0;
        case (state)
        S_QUIESCE, S_RESET, S_CLOSE: ending = ~steady & expired;
        S_REOPEN:                                ending = steady;
        S_SETTLE:                                ending = park & (steady | expired);
        default:;
        endcase
    end
    always @(posedge clk) begin
        run <= (gates_ok && state != S_IDLE && state != S_HOLD) ? ((run == 3'd4) ? run : run + 3'd1) : 3'd0;
        if (state != S_IDLE && !expired)
            timer <= timer + 1'b1;
        if (state != S_IDLE)
            cycles <= cycles + 1'b1;
        if (state == S_QUIESCE && gate_dirty)
            dirty <= 1'b1;
        if (ending) begin
            seqs        <= seqs + 1'b1;
            last_cycles <= cycles;
        end
        case (state)
        S_IDLE: if (go_req) begin
            done      <= 1'b0;
            refused   <= 1'b0;
            unsettled <= 1'b0;
            dirty     <= 1'b0;
            active    <= 1'b0;
            park      <= park_req;
            timer     <= '0;
            cycles    <= '0;
            run       <= '0;
            // Isolated already (UNSETTLED): reset again behind the gates.
            if (gate_cmd[1]) begin
                gate_cmd <= ABSORB;
                hold     <= 1'b1;
                state    <= S_HOLD;
            end else begin
                gate_cmd <= QUIESCE;
                state    <= S_QUIESCE;
            end
        end
        S_QUIESCE: if (steady) begin
            hold  <= 1'b1;
            state <= S_HOLD;
        end else if (expired) begin
            refused      <= 1'b1;
            refused_busy <= gate_busy;
            state        <= S_IDLE;
        end
        S_HOLD: if (ctl_idle) begin
            core_reset <= 1'b1;
            gate_cmd   <= ABSORB;
            rcnt       <= RW'(RESET_CYCLES);
            timer      <= '0;
            run        <= '0;
            state      <= S_RESET;
        end
        S_RESET: begin
            if (rcnt != '0)
                rcnt <= rcnt - 1'b1;
            // The reset ends once the gates answer for the masters (drained,
            // they isolate at once).
            if (rcnt == '0 && steady) begin
                core_reset <= 1'b0;
                hold_tail  <= 4'd15;
                timer      <= '0;
                run        <= '0;
                state      <= S_SETTLE;
            end else if (expired) begin
                // (None should fail to: the reset held, the masters kept off
                // the interconnect. Not clean.)
                core_reset <= 1'b0;
                hold_tail  <= 4'd15;
                unsettled  <= 1'b1;
                state      <= S_IDLE;
            end
        end
        S_SETTLE: if ((steady || expired) && park) begin
            // PARK: done, the gates kept answering for the masters.
            active   <= ~steady;
            done     <= 1'b1;
            state    <= S_IDLE;
        end else if (steady || expired) begin
            active   <= ~steady;
            gate_cmd <= CLOSE;
            state    <= S_CLOSE;
            timer    <= '0;
            run      <= '0;
        end
        S_CLOSE: if (steady) begin
            gate_cmd <= PASS;
            state    <= S_REOPEN;
            timer    <= '0;
            run      <= '0;
        end else if (expired) begin
            unsettled <= 1'b1;
            state     <= S_IDLE;
        end
        S_REOPEN: if (steady) begin
            done  <= 1'b1;
            state <= S_IDLE;
        end
        default: state <= S_IDLE;
        endcase
        // The host's accesses to the endpoint resume a few cycles after the
        // kernel's reset ends (its reset tree is two registers deep).
        if (state != S_RESET && state != S_HOLD && hold_tail != '0) begin
            hold_tail <= hold_tail - 1'b1;
            if (hold_tail == 4'd1)
                hold <= 1'b0;
        end
    end

    assign drain_on = (gate_cmd != PASS);

    // ---- The watchdog ----
    reg [31:0] stall;
    reg        wd_trip;
`ifdef SIMULATION
    initial begin
        stall   = '0;
        wd_trip = 1'b0;
    end
`endif
    always @(posedge clk) begin
        if (progress || core_in_reset || wd_clear)
            stall <= '0;
        else if (stall != '1)
            stall <= stall + 1'b1;
        if (wd_clear)
            wd_trip <= 1'b0;
        else if (wd_limit != '0 && stall[31:16] >= wd_limit)
            wd_trip <= 1'b1;
    end

    // ---- The reset block's registers ----
    wire [31:0] status = {seqs, 2'd0, c_lost, active, state, gate_cmd[1], wd_trip, (gate_busy == '0), dirty, unsettled, refused,
                          done, (state != S_IDLE)};
    always @(*) begin
        case (ar_addr[5:0])
        6'(`FOLDSIM_REG_RST_ID):      r_local = `FOLDSIM_RST_ID;
        6'(`FOLDSIM_REG_RST_STATUS):  r_local = status;
        6'(`FOLDSIM_REG_RST_WDOG):    r_local = {stall[31:16], wd_limit};
        6'(`FOLDSIM_REG_RST_GATES):   r_local = 32'(GATES);
        6'(`FOLDSIM_REG_RST_BUSY):    r_local = gate_busy;
        6'(`FOLDSIM_REG_RST_REFUSED): r_local = refused_busy;
        6'(`FOLDSIM_REG_RST_CYCLES):  r_local = last_cycles;
        6'(`FOLDSIM_REG_MWIN_INFO):   r_local = (MWIN != 0) ? MWIN_INFO : 32'd0;
        default:                      r_local = 32'd0;
        endcase
        if (mwin_addr(ar_addr))
            r_local = mwin_word;
    end

    // ---- The masters' windows ----
    // Master i's offset, bits [63:12] (4 KiB aligned). Configured at its
    // default (MWIN_DEFAULT: zero unless the kernel gives one); no reset (as
    // the rest here). A window is written while its master is quiet: the
    // runtime writes them before it places anything a master reaches.
    // (FOLDSIM_MWIN_MAX entries, indexed by the address's 5 bits; those past
    // MWIN are never written and read zero.)
    // A register holds its window XOR the window's default, so that it too
    // is zero when the kernel is configured, and the default needs no
    // initial value of the device's.
    reg  [51:0] mwin_r [`FOLDSIM_MWIN_MAX];
`ifdef SIMULATION
    initial
        for (int i = 0; i < `FOLDSIM_MWIN_MAX; ++i)
            mwin_r[i] = '0;
`endif
    function automatic [51:0] mwin_dflt(input [4:0] i);
        mwin_dflt = MWIN_DEFAULT[64 * 32'(i) + 12 +: 52];
    endfunction
    wire [4:0]  mwin_wi = aw_addr[7:3], mwin_ri = ar_addr[7:3];
    wire [51:0] mwin_wd = mwin_dflt(mwin_wi);
    wire [51:0] mwin_rv = mwin_r[mwin_ri] ^ mwin_dflt(mwin_ri);
    always @(posedge clk)
        if (MWIN != 0 && wr_go && mwin_addr(aw_addr) && 32'(mwin_wi) < MWIN) begin
            if (aw_addr[2])
                mwin_r[mwin_wi][51:20] <= w_data ^ mwin_wd[51:20];
            else
                mwin_r[mwin_wi][19:0]  <= w_data[31:12] ^ mwin_wd[19:0];
        end
    always @(*) begin
        mwin_word = 32'd0;
        if (MWIN != 0 && 32'(mwin_ri) < MWIN)
            mwin_word = ar_addr[2] ? mwin_rv[51:20] : {mwin_rv[19:0], 12'd0};
    end
    for (genvar i = 0; i < `FOLDSIM_MWIN_MAX; ++i) begin : g_mwin
        if (i < MWIN) begin : g_on
            assign mwin[64 * i +: 64] = {mwin_r[i] ^ MWIN_DEFAULT[64 * i + 12 +: 52], 12'd0};
        end else begin : g_off
            assign mwin[64 * i +: 64] = 64'd0;
        end
    end

    /* verilator lint_off UNUSEDSIGNAL */
    wire unused = (|aw_addr[ADDR_W-1:12]) | (|aw_addr[11:8]) | (|ar_addr[ADDR_W-1:12]) | (|ar_addr[11:8])
                | (|aw_addr[1:0]) | (|ar_addr[1:0]) | (|w_data[11:0]);
    /* verilator lint_on UNUSEDSIGNAL */
endmodule
