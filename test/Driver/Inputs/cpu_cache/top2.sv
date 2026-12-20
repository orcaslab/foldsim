// Another configuration of ../cpu/top.sv: the same classes Inc and Acc, and a
// class of its own, Dbl, the top's first instance, so each class of the
// first configuration has another unit index here (the class cache renames
// the index of an object it reuses).
module Dbl (
    input  logic [7:0] a,
    output logic [7:0] y
);
    assign y = {a[6:0], 1'b0};
endmodule

module Inc (
    input  logic [7:0] a,
    output logic [7:0] y
);
    assign y = a + 8'd1;
endmodule

module Acc (
    input  logic       clk,
    input  logic       reset,
    input  logic [7:0] d,
    output logic [7:0] q
);
    always_ff @(posedge clk) begin
        if (reset) q <= '0;
        else       q <= q + d;
    end
endmodule

module Top (
    input  logic       clk,
    input  logic       reset,
    input  logic [7:0] x,
    output logic [7:0] y,
    output logic [7:0] z
);
    logic [7:0] d0, i0, i1, i2, a0, a1, a2;
    Dbl b0 (.a(x),  .y(d0));
    Inc c0 (.a(d0), .y(i0));
    Inc c1 (.a(i0), .y(i1));
    Inc c2 (.a(i1), .y(i2));
    Acc r0 (.clk(clk), .reset(reset), .d(i2),        .q(a0));
    Acc r1 (.clk(clk), .reset(reset), .d(a0 ^ i0),   .q(a1));
    Acc r2 (.clk(clk), .reset(reset), .d(a1 + a0),   .q(a2));
    assign y = a2;
    assign z = a0 + a1 + i2;
endmodule
