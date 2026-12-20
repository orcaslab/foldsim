// A latch-based clock gate (the behavioral model of an ICG cell) clocking a
// class, Acc: registers and a memory with a registered read. One instance of
// Acc runs on the gated clock, one on the free-running clock.
module Gate (
    input  wire clk_in,
    input  wire en,
    output wire clk_out
);
    reg en_latched;
    always @(*) begin
        if (~clk_in) en_latched = en;
    end
    assign clk_out = clk_in & en_latched;
endmodule

module Acc (
    input  logic       clk,
    input  logic       reset,
    input  logic [7:0] d,
    output logic [7:0] q
);
    logic [7:0] mem [0:3];
    logic [7:0] rd;
    always_ff @(posedge clk) begin
        if (reset) q <= '0;
        else       q <= q + d + rd;
        mem[d[1:0]] <= d;
        rd <= mem[q[1:0]];
    end
endmodule

module Top (
    input  logic       clk,
    input  logic       reset,
    input  logic       en,
    input  logic [7:0] x,
    output logic [7:0] y,
    output logic [7:0] z
);
    logic gclk;
    Gate g (.clk_in(clk), .en(en | reset), .clk_out(gclk));
    Acc r0 (.clk(gclk), .reset(reset), .d(x),     .q(y));
    Acc r1 (.clk(clk),  .reset(reset), .d(x ^ y), .q(z));
endmodule
