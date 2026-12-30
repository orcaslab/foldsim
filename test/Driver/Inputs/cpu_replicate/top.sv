// Mix, three instances: an 80-bit register that takes, under a 1-bit enable
// replicated to 80 bits, its input word, rotated into its own value. The
// replicated enable spans two 64-bit words.
module Mix (
    input  logic        clk,
    input  logic        reset,
    input  logic        s,
    input  logic [79:0] d,
    output logic [79:0] q
);
    always_ff @(posedge clk) begin
        if (reset) q <= '0;
        else       q <= ({80{s}} & d) ^ {q[78:0], q[79]};
    end
endmodule

module Top (
    input  logic       clk,
    input  logic       reset,
    input  logic [7:0] x,
    output logic [7:0] y,
    output logic [7:0] z
);
    logic [79:0] d, q0, q1, q2;
    assign d = {x, ~x, x ^ 8'h5a, x + 8'd1, x, 8'h81, ~x, x ^ 8'ha5, x, x - 8'd3};
    Mix m0 (.clk(clk), .reset(reset), .s(x[0]), .d(d),  .q(q0));
    Mix m1 (.clk(clk), .reset(reset), .s(x[1]), .d(q0), .q(q1));
    Mix m2 (.clk(clk), .reset(reset), .s(x[2]), .d(q1), .q(q2));
    assign y = q2[79:72] ^ q1[71:64] ^ q0[63:56];
    assign z = q2[7:0] ^ q1[47:40] ^ q0[15:8];
endmodule
