// Instances idle most cycles whose edges call C: Mix calls its function in
// a combinational block (made when its arguments change), Acc in a clocked
// one (made on every edge, a side effect of the edge). A Mix instance's
// edge that changed nothing, with the same inputs, would make no call: it
// may skip its edges; an Acc instance may not.
module Mix (
    input  logic        clk,
    input  logic        en,
    input  logic [31:0] a,
    output logic [31:0] q
);
    import "DPI-C" function void cpu_dpi_mix(input int a, input int b, output int r);
    int r;
    always_comb cpu_dpi_mix(a, q, r);
    always_ff @(posedge clk) if (en) q <= r;
endmodule

module Acc (
    input  logic        clk,
    input  logic        en,
    input  logic [31:0] a,
    output logic [31:0] q
);
    import "DPI-C" function void cpu_dpi_acc(input int a, input int b, output int r);
    int r;
    always_ff @(posedge clk) begin
        if (en) begin
            cpu_dpi_acc(a, q, r);
            q <= r;
        end
    end
endmodule

module Top (
    input  logic        clk,
    input  logic [7:0]  en,
    input  logic [31:0] a,
    output logic [31:0] q
);
    logic [31:0] m [4], c [4];
    for (genvar i = 0; i < 4; ++i) begin : g
        Mix x (.clk(clk), .en(en[i]), .a(a + 32'(i)), .q(m[i]));
        Acc y (.clk(clk), .en(en[4 + i]), .a(a ^ 32'(i)), .q(c[i]));
    end
    assign q = m[0] ^ m[1] ^ m[2] ^ m[3] ^ c[0] ^ c[1] ^ c[2] ^ c[3];
endmodule
