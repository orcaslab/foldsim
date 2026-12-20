// Register arrays written through a decoded index, one register per entry as
// a generate loop writes them: Arr's data words take port b's value over port
// a's when both write one entry; its valid bits are set by one index and
// cleared by another, six entries addressed by a 3-bit index (indices 6 and 7
// select none). Reads by index and of fixed entries. No entry has a reset:
// all start at zero, in Verilator as in the CPU simulator.
module Arr (
    input  logic       clk,
    input  logic       reset,
    input  logic       wa,
    input  logic [2:0] ia,
    input  logic [7:0] da,
    input  logic       wb,
    input  logic [2:0] ib,
    input  logic [7:0] db,
    input  logic       set,
    input  logic [2:0] si,
    input  logic       clr,
    input  logic [2:0] ci,
    input  logic [2:0] ri,
    output logic [7:0] q,
    output logic [7:0] q0,
    output logic [5:0] v
);
    logic [7:0] words [8];
    for (genvar i = 0; i < 8; ++i) begin : g
        logic [7:0] r;
        always_ff @(posedge clk) begin
            if (wb && ib == 3'(i)) r <= db;
            else if (wa && ia == 3'(i)) r <= da;
        end
        assign words[i] = r;
    end
    for (genvar i = 0; i < 6; ++i) begin : f
        logic r;
        always_ff @(posedge clk) begin
            if (set && si == 3'(i)) r <= 1'b1;
            else if (clr && ci == 3'(i)) r <= 1'b0;
        end
        assign v[i] = r;
    end
    assign q = words[ri];
    assign q0 = g[0].r ^ g[5].r;
endmodule

module Top (
    input  logic        clk,
    input  logic        reset,
    input  logic [15:0] x,
    output logic [31:0] o
);
    logic [31:0] h;
    always_comb begin
        h = {x, x};
        for (int i = 0; i < 4; ++i)
            h = (h ^ (h >> 7)) + (h << 3) + 32'(i * 40503 + 1);
    end
    logic [7:0] q, q0;
    logic [5:0] v;
    Arr a (.clk(clk), .reset(reset), .wa(h[0]), .ia(h[3:1]), .da(h[11:4]), .wb(h[12]), .ib(h[15:13]),
           .db(h[23:16]), .set(h[24]), .si(h[27:25]), .clr(h[28]), .ci(h[31:29]), .ri(x[2:0]),
           .q(q), .q0(q0), .v(v));
    assign o = {2'b0, v, q0, q, x[15:8]};
endmodule
