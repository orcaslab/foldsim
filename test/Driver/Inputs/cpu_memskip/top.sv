// Memories written on edges that change no register: Ram holds only its
// memory (its read is combinational), Log writes its memory at a pointer it
// advances only when the word written is odd and reads the word at the
// pointer into a register (the word before the write). Instances idle most
// cycles, so they skip their edges, and an edge that writes only a memory
// must not be taken for a quiet one: after Log writes an even word, its read
// register changes on the next edge, with the same inputs, which a skip
// would lose.
module Ram (
    input  logic        clk,
    input  logic        we,
    input  logic [5:0]  wa,
    input  logic [31:0] wd,
    input  logic [5:0]  ra,
    output logic [31:0] rd
);
    logic [31:0] mem [64];
    always_ff @(posedge clk) if (we) mem[wa] <= wd;
    assign rd = mem[ra];
endmodule

module Log (
    input  logic        clk,
    input  logic        we,
    input  logic [31:0] wd,
    output logic [31:0] rd
);
    logic [31:0] mem [16];
    logic [3:0] ptr;
    always_ff @(posedge clk) begin
        if (we) begin
            mem[ptr] <= wd;
            if (wd[0]) ptr <= ptr + 4'd1;
        end
    end
    always_ff @(posedge clk) rd <= mem[ptr];
endmodule

module Top (
    input  logic        clk,
    input  logic [7:0]  we,
    input  logic [5:0]  wa,
    input  logic [31:0] wd,
    input  logic [5:0]  ra,
    output logic [31:0] q
);
    logic [31:0] r [8];
    for (genvar i = 0; i < 4; ++i) begin : g
        Ram m (.clk(clk), .we(we[i]), .wa(wa + 6'(i)), .wd(wd ^ 32'(i)), .ra(ra), .rd(r[i]));
        Log l (.clk(clk), .we(we[4 + i]), .wd(wd + 32'(i)), .rd(r[4 + i]));
    end
    assign q = r[0] ^ r[1] ^ r[2] ^ r[3] ^ {r[4][15:0], r[4][31:16]} ^ r[5] ^ r[6] ^ r[7];
endmodule
