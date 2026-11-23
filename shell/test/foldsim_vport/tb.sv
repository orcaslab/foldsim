// foldsim_vport's region base as the runtime places it (sw/runtime/foldsim
// setup_vmem): VMEM_BASE_LO moves the region (the port drains), the host
// clears it, then VMEM_BASE_HI turns it on. Every AW / AR must lie in the
// region at the full 64-bit base: in the old region for the writes a move
// drains, in the new one after. A port that took its base only at the
// drain's end kept the old high word (every request below 4 GiB).
`timescale 1ns/1ps
module tb;
    localparam OW = 20;                       // a 64 MiB region
    localparam [63:0] SPAN = 64'd1 << (OW + 6);
    reg clk = 0, reset = 1;
    always #1 clk = ~clk;

    reg  [63:0] base = 64'd0, exp_base = 64'd0;
    reg         zero = 1'b0, move = 1'b0, aw_stall = 1'b0;
    reg         rd_valid = 0, wr_valid = 0;
    reg  [OW-1:0] rd_addr = '0, wr_addr = '0;
    wire        busy, rsp_valid, rsp_last, rsp_copied;
    wire [7:0]  rsp_tag;
    wire [0:0]  rsp_beat;
    wire [511:0] rsp_data;
    wire [5:0]  rd_free, wr_free;
    wire [2:0]  stat;
    wire [15:0] w_count;
    wire        m_awvalid, m_wvalid, m_wlast, m_arvalid, m_bready, m_rready;
    wire [63:0] m_awaddr, m_araddr;
    wire [7:0]  m_awlen, m_arlen;
    wire [511:0] m_wdata;
    wire [63:0] m_wstrb;
    // Memory: always ready; a B per write burst, R beats per read burst.
    reg         m_bvalid = 0, m_rvalid = 0, m_rlast = 0;
    integer     b_owed = 0, r_left = 0, r_q[$];
    integer     aw_n = 0, ar_n = 0, bad = 0, rsp_n = 0, ph = 0;
    integer     aw_ph [3] = '{0, 0, 0};

    foldsim_vport #(.OW(OW), .TW(8), .QUEUE(32)) dut (
        .clk(clk), .reset(reset),
        .rd_valid(rd_valid), .rd_addr(rd_addr), .rd_len(1'b0), .rd_tag(8'd3), .rd_fence(4'd0),
        .rd_new(1'b0), .rd_copy(1'b0), .rd_copy_addr('0), .rd_after_copies(1'b0),
        .wr_valid(wr_valid), .wr_addr(wr_addr), .wr_len(1'b0), .wr_pair(1'b0),
        .wr_data({16{32'hA5A5_0001}}), .wr_mask({64{1'b1}}),
        .rsp_valid(rsp_valid), .rsp_tag(rsp_tag), .rsp_beat(rsp_beat), .rsp_last(rsp_last),
        .rsp_copied(rsp_copied), .rsp_data(rsp_data), .rd_free(rd_free), .wr_free(wr_free),
        .base(base), .bytes(SPAN), .zero(zero), .move(move), .busy(busy), .stat(stat),
        .rd_need(16'd0), .w_count(w_count), .m_clk(clk),
        .m_awvalid(m_awvalid), .m_awready(!aw_stall), .m_awaddr(m_awaddr), .m_awlen(m_awlen),
        .m_wvalid(m_wvalid), .m_wready(1'b1), .m_wdata(m_wdata), .m_wstrb(m_wstrb), .m_wlast(m_wlast),
        .m_bvalid(m_bvalid), .m_bready(m_bready),
        .m_arvalid(m_arvalid), .m_arready(1'b1), .m_araddr(m_araddr), .m_arlen(m_arlen),
        .m_rvalid(m_rvalid), .m_rready(m_rready), .m_rdata('0), .m_rlast(m_rlast));

    function automatic bit in_region(input [63:0] a);
        return a >= exp_base && a < exp_base + SPAN;
    endfunction
    always @(posedge clk) begin
        if (m_awvalid && !aw_stall) begin
            aw_n <= aw_n + 1;
            aw_ph[ph] <= aw_ph[ph] + 1;
            if ($test$plusargs("v")) $display("AW %h len %0d ph %0d t %0t", m_awaddr, m_awlen, ph, $time);
            if (!in_region(m_awaddr)) begin
                bad <= bad + 1;
                $display("VIOLATION AW %h outside [%h, +%h)", m_awaddr, exp_base, SPAN);
            end
        end
        if (m_arvalid) begin
            ar_n <= ar_n + 1;
            r_q.push_back(int'(m_arlen) + 1);
            if (!in_region(m_araddr)) begin
                bad <= bad + 1;
                $display("VIOLATION AR %h outside [%h, +%h)", m_araddr, exp_base, SPAN);
            end
        end
        b_owed   <= b_owed + int'(m_wvalid && m_wlast) - int'(m_bvalid && m_bready);
        m_bvalid <= (b_owed + int'(m_wvalid && m_wlast) - int'(m_bvalid && m_bready)) > 0;
        if (!m_rvalid) begin
            if (r_q.size() != 0) begin
                r_left <= r_q[0]; m_rlast <= (r_q[0] == 1); m_rvalid <= 1'b1; void'(r_q.pop_front());
            end
        end else if (m_rready) begin
            if (m_rlast) m_rvalid <= 1'b0;
            else begin r_left <= r_left - 1; m_rlast <= (r_left == 2); end
        end
        if (rsp_valid && rsp_last) rsp_n <= rsp_n + 1;
    end

    task automatic tick(input integer n); repeat (n) @(posedge clk); endtask
    task automatic idle(); tick(3); while (busy) tick(1); tick(2); endtask
    task automatic write(input [OW-1:0] a);
        while (wr_free == 0) tick(1);
        wr_valid <= 1; wr_addr <= a; tick(1); wr_valid <= 0; tick(1);
    endtask
    task automatic read(input [OW-1:0] a);
        while (rd_free == 0) tick(1);
        rd_valid <= 1; rd_addr <= a; tick(1); rd_valid <= 0; tick(1);
    endtask
    // A move as the kernel's registers make it; `same` changes the base in
    // the move's own cycle (the AFU's register otherwise lands a cycle later).
    task automatic place(input [63:0] b, input bit same);
        move <= 1; if (same) base <= b; tick(1);
        move <= 0; if (!same) base <= b; tick(1);
        idle();
    endtask

    integer i;
    initial begin
        tick(4); reset <= 0; idle();
        // setup_vmem: LO (the move), the clear, ZERO, then HI.
        place({32'h0, 32'h2000_0000}, 0);
        zero <= 1; tick(2);
        exp_base = 64'h41_2000_0000;
        base <= exp_base; tick(4);
        ph = 0;
        for (i = 0; i < 4; i++) write(OW'(5 + 64 * i));
        read(OW'(5)); read(OW'(900));
        tick(400);
        // A move with writes taken: they drain to the old region; the new
        // base (here in the move's own cycle) only after.
        // (AW held, so most of them are still queued at the move.)
        aw_stall <= 1;
        for (i = 0; i < 8; i++) write(OW'(77 + 2 * i));
        ph = 1;
        move <= 1; base <= 64'h42_0000_0000; tick(1); move <= 0;
        tick(20); aw_stall <= 0;
        tick(3); while (busy) tick(1);
        exp_base = 64'h42_0000_0000;
        ph = 2;
        tick(2);
        write(OW'(11)); read(OW'(12));
        tick(400);
        $display("vport base: AW %0d/%0d/%0d (placed / move drain / moved), %0d AR, %0d answers, %0d violations",
                 aw_ph[0], aw_ph[1], aw_ph[2], ar_n, rsp_n, bad);
        if (bad != 0 || aw_ph[0] == 0 || aw_ph[1] == 0 || aw_ph[2] == 0 || ar_n < 3 || rsp_n < 3) begin
            $display("FAILED"); $fatal(1);
        end
        $display("PASSED");
        $finish;
    end
endmodule
