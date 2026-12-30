// Cam, two instances: 64 entries of 74 bits (a 10-bit tag and a 64-bit value)
// in one packed register, 4736 bits, as a TLB holds its entries: one entry
// written a cycle, every entry's tag compared to the lookup tag at once.
module Cam (
    input  logic        clk,
    input  logic        reset,
    input  logic        we,
    input  logic [5:0]  waddr,
    input  logic [73:0] wdata,
    input  logic [9:0]  tag,
    output logic        hit,
    output logic [63:0] value
);
    logic [63:0][73:0] entries_r;
    always_ff @(posedge clk) begin
        if (reset)   entries_r <= '0;
        else if (we) entries_r[waddr] <= wdata;
    end
    always_comb begin
        hit = 1'b0;
        value = '0;
        for (int i = 0; i < 64; ++i)
            if (entries_r[i][73:64] == tag) begin
                hit = 1'b1;
                value = value ^ entries_r[i][63:0];
            end
    end
endmodule

module Top (
    input  logic       clk,
    input  logic       reset,
    input  logic [7:0] x,
    output logic [7:0] y,
    output logic [7:0] z
);
    logic        h0, h1;
    logic [63:0] v0, v1;
    logic [73:0] w;
    assign w = {2'b01, x, x ^ 8'h3c, ~x, x + 8'd7, x, x - 8'd1, x ^ 8'hc3, ~x, x};
    Cam c0 (.clk(clk), .reset(reset), .we(1'b1), .waddr(x[5:0]), .wdata(w),
            .tag({2'b01, x - 8'd3}), .hit(h0), .value(v0));
    Cam c1 (.clk(clk), .reset(reset), .we(x[0]), .waddr(~x[5:0]), .wdata(~w),
            .tag(~{2'b01, x - 8'd6}), .hit(h1), .value(v1));
    assign y = v0[63:56] ^ v0[7:0] ^ v1[39:32];
    assign z = {h0, h1, v1[5:0] ^ v0[29:24]};
endmodule
