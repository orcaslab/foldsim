// ../cpu/top.sv with its classes under other names (Inc_7, Acc_12: as a frontend numbers
// a module's specializations), for cpu-cache.test: one entry serves classes of several names.
module Inc_7 (
    input  logic [7:0] a,
    output logic [7:0] y
);
    assign y = a + 8'd1;
endmodule

module Acc_12 (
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
    logic [7:0] i0, i1, i2, a0, a1, a2;
    Inc_7 c0 (.a(x),  .y(i0));
    Inc_7 c1 (.a(i0), .y(i1));
    Inc_7 c2 (.a(i1), .y(i2));
    Acc_12 r0 (.clk(clk), .reset(reset), .d(i2),        .q(a0));
    Acc_12 r1 (.clk(clk), .reset(reset), .d(a0 ^ i0),   .q(a1));
    Acc_12 r2 (.clk(clk), .reset(reset), .d(a1 + a0),   .q(a2));
    assign y = a2;
    assign z = a0 + a1 + i2;
endmodule
