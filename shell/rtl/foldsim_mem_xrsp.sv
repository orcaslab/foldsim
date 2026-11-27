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

// The folded memory endpoint's response stage, on the simulator's side
// (PORTFOLD_IFACE.md): foldsim_mem_fold pushes its RSP records from registers,
// with no ready, and this module takes every one into a register, then into
// its port's slots, and offers them to the simulator with the stream's
// per-port ready (section 7). The kernel places it beside the simulator
// (the floorplan pins it with the simulator level), so the one crossing of
// the RSP stream, endpoint to here, is flop to flop.
//
// Two slots a port cover every record in flight (sent by the endpoint, not
// yet taken by the simulator): the endpoint makes RSP (p, t+1) only after it
// served REQ (p, t) (it is Moore: its cycle t+1 starts when its cycle t
// finished, which takes every token of REQ (p, t)), and a simulator sends
// REQ (p, t) only after it took RSP (p, t-1) (its cycle t starts when its
// cycle t-1 has every input). So when RSP (p, t+1) is sent, RSP (p, t-1) is
// taken: at most RSP (p, t) and RSP (p, t+1) are on their way or here. A
// record for a port whose two slots are full sets `error` (sticky): never
// dropped silently.
//
// The offer: a pointer on a port a host cycle, its head record offered when
// it has one; a record the simulator cannot take now is offered again at a
// later visit and never holds back another port's (the receiver's ready is
// per channel). The pointer goes to the port whose record just landed (the
// endpoint sends a port's record right after its turn, so records come in
// the threads' order and each is offered as it lands), else to the next
// port.
module foldsim_mem_xrsp #(
    parameter PORTS = 32,
    parameter CW    = (PORTS > 1) ? $clog2(PORTS) : 1,
    parameter RSP_W = 2124
) (
    input  wire              clk,
    input  wire              reset,
    // The endpoint's records (its registers), every one taken.
    input  wire              in_valid,
    input  wire [CW-1:0]     in_chan,
    input  wire [RSP_W-1:0]  in_bits,
    // The simulator's RSP stream.
    output wire              rsp_valid,
    input  wire              rsp_ready,
    output wire [CW-1:0]     rsp_chan,
    output wire [RSP_W-1:0]  rsp_bits,
    // A slot overflow (sticky until reset).
    output reg               error
);
    initial begin
        if (PORTS < 2)
            $error("foldsim_mem_xrsp: PORTS %0d; the folded endpoint has 2 ports or more", PORTS);
    end

    // The input register.
    reg              i_valid;
    reg  [CW-1:0]    i_chan;
    reg  [RSP_W-1:0] i_bits;
    // Each port's slots ({p, s} of the memory): those holding a record, the
    // next one written, the head (offered).
    wire [1:0]       v [PORTS];
    reg  [PORTS-1:0] wp, rp;
    (* ram_style = "distributed" *) reg [RSP_W-1:0] m [2*PORTS];
    wire [PORTS-1:0] ovf;

    reg  [CW-1:0]    sp;
    wire             sh = rp[sp];
    assign rsp_valid = v[sp][sh];
    assign rsp_chan  = sp;
    assign rsp_bits  = m[{sp, sh}];
    wire             take = rsp_valid & rsp_ready;

    for (genvar p = 0; p < PORTS; ++p) begin : g_port
        wire push = i_valid && (i_chan == CW'(p));
        wire pop  = take && (sp == CW'(p));
        // The head out, a record in at the next slot (so a full head slot
        // freed now takes it).
        reg  [1:0] pv;
        wire [1:0] v_out = pop  ? (rp[p] ? 2'b10 : 2'b01) : 2'b00;
        wire [1:0] v_in  = push ? (wp[p] ? 2'b10 : 2'b01) : 2'b00;
        assign v[p] = pv;
        // Overflowed: both slots hold a record (then the next one and the
        // head are the same slot) and the next one is not the head, which only
        // a record coming in to two full slots, the head not going out,
        // leaves (from registers alone, a host cycle late).
        assign ovf[p] = (pv == 2'b11) && (wp[p] != rp[p]);
        always @(posedge clk) begin
            if (reset) begin
                pv    <= '0;
                wp[p] <= 1'b0;
                rp[p] <= 1'b0;
            end else begin
                pv <= (pv & ~v_out) | v_in;
                if (pop)
                    rp[p] <= ~rp[p];
                if (push)
                    wp[p] <= ~wp[p];
            end
        end
    end

    always @(posedge clk) begin
        i_chan <= in_chan;
        i_bits <= in_bits;
        if (i_valid)
            m[{i_chan, wp[i_chan]}] <= i_bits;
        if (reset) begin
            i_valid <= 1'b0;
            sp      <= '0;
            error   <= 1'b0;
        end else begin
            i_valid <= in_valid;
            sp      <= i_valid ? i_chan : ((sp == CW'(PORTS - 1)) ? '0 : sp + 1'b1);
            error   <= error | (|ovf);
        end
    end
endmodule
