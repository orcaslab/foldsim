// A loop through ports that no bit lies on: Top packs a request for Buf,
// {fire, valid, key}; Buf's ready depends combinationally on valid and key,
// fire only enables a register; Blk's ready follows Buf's; and Top's fire is
// valid AND Blk's ready. Port by port, Buf's req feeds its ready, which feeds
// Blk's ready, which feeds req: a loop. Bit by bit there is none (as a
// tensor core's operand buffer, whose request carries the setup handshake
// that only its registers read, cut away from the glue that packs it).
// With TRUE_LOOP, Buf's ready reads fire as well: a true combinational loop.
module Buf (
    input  logic       clk,
    input  logic       reset,
    input  logic [7:0] req,     // {fire, valid, key[5:0]}
    output logic       ready,
    output logic [7:0] seen
);
    logic [5:0] held;
    always_ff @(posedge clk) begin
        if (reset) begin held <= '0; seen <= '0; end
        else if (req[7]) begin held <= req[5:0]; seen <= seen + 8'd1; end
    end
`ifdef TRUE_LOOP
    assign ready = !req[6] || (req[5:0] != held) || req[7];   // fire read too: a loop bit by bit
`else
    assign ready = !req[6] || (req[5:0] != held);
`endif
endmodule

module Blk (
    input  logic       clk,
    input  logic       reset,
    input  logic       valid,
    input  logic       in_ready,
    output logic       ready,
    output logic [7:0] q
);
    logic busy;
    always_ff @(posedge clk) begin
        if (reset) begin busy <= 1'b0; q <= '0; end
        else begin
            busy <= valid && !busy;
            if (valid && ready) q <= q + 8'd3;
        end
    end
    assign ready = in_ready && !busy;
endmodule

module Top (
    input  logic        clk,
    input  logic        reset,
    input  logic [7:0]  x,
    output logic [15:0] o
);
    // The request's fields from Top's input through logic too large to
    // move into Buf with its input (more than foldsim-extract-models absorbs).
    logic [31:0] cnt, h;
    always_ff @(posedge clk) begin
        if (reset) cnt <= '0;
        else       cnt <= cnt + {24'b0, x};
    end
    always_comb begin
        h = cnt ^ {x, x, x, x};
        for (int i = 0; i < 24; ++i)
            h = (h ^ (h >> 3)) + (h << 5) + 32'(i * 40503 + 1);
    end
    logic [7:0] req, seen, q;
    logic buf_ready, blk_ready;
    wire valid = h[13] | x[7];
    assign req = {valid && blk_ready, valid, h[5:0]};
    Buf b (.clk(clk), .reset(reset), .req(req), .ready(buf_ready), .seen(seen));
    Blk k (.clk(clk), .reset(reset), .valid(valid), .in_ready(buf_ready), .ready(blk_ready), .q(q));
    assign o = {seen, q} ^ {15'b0, blk_ready};
endmodule
