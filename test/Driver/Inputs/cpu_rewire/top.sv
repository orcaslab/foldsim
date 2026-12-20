// A wrapper-like class that only rearranges bits (Glue: no state, its outputs
// slices, concatenations, replications and constants of its inputs) between
// two registered producers (Reg) and a consumer that reads it in the same
// cycle (Mix). The CPU backend copies Glue's output bits from the producers
// directly (bit segments, its constant bits set once) and never evaluates it;
// `wide` crosses 64-bit words.
module Reg (
    input  logic        clk,
    input  logic        reset,
    input  logic [15:0] d,
    output logic [15:0] q
);
    always_ff @(posedge clk) begin
        if (reset) q <= '0;
        else       q <= q * 16'd5 + d;
    end
endmodule

module Glue (
    input  logic [15:0]  a,
    input  logic [15:0]  b,
    output logic [23:0]  y,
    output logic [7:0]   r,
    output logic [15:0]  w,
    output logic [99:0]  wide
);
    assign y    = {a[3:0], 3'b101, b[15:7], a[11:4]};
    assign r    = {4{a[1:0]}};
    assign w    = b;
    assign wide = {b, a, 4'b1010, b, a, b, a};
endmodule

module Mix (
    input  logic        clk,
    input  logic        reset,
    input  logic [23:0] y,
    input  logic [7:0]  r,
    input  logic [15:0] w,
    input  logic [99:0] wide,
    output logic [15:0] o,
    output logic [31:0] p
);
    logic [15:0] q;
    logic [31:0] s;
    always_ff @(posedge clk) begin
        if (reset) begin q <= '0; s <= '0; end
        else begin
            q <= q + (y[23:8] ^ {r, r}) + w;
            s <= s ^ wide[99:68] ^ wide[67:36] ^ {wide[35:4], 4'b0} ^ {28'b0, wide[3:0]};
        end
    end
    assign o = q ^ y[15:0];
    assign p = s + wide[31:0];
endmodule

module Top (
    input  logic        clk,
    input  logic        reset,
    input  logic [15:0] x,
    output logic [15:0] o,
    output logic [31:0] p
);
    logic [15:0] a, b, w;
    logic [23:0] y;
    logic [7:0]  r;
    logic [99:0] wide;
    Reg  r0 (.clk(clk), .reset(reset), .d(x),          .q(a));
    Reg  r1 (.clk(clk), .reset(reset), .d(x ^ 16'h5a), .q(b));
    Glue g  (.a(a), .b(b), .y(y), .r(r), .w(w), .wide(wide));
    Mix  m  (.clk(clk), .reset(reset), .y(y), .r(r), .w(w), .wide(wide), .o(o), .p(p));
endmodule
