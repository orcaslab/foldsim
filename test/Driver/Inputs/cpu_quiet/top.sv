// Instances idle most cycles: Ctr adds d to its count and writes its memory
// only when enabled, and its d changes every 16th cycle, so an instance
// whose enable is low takes no new state and, until its d changes, no new
// input. Top: eight instances, each with its own enable, and two of Mix, a
// module without state (no edge).
module Ctr (
    input  logic        clk,
    input  logic        en,
    input  logic [15:0] d,
    output logic [31:0] q,
    output logic [15:0] mo
);
    logic [31:0] cnt;
    logic [15:0] mem [16];
    always_ff @(posedge clk) begin
        if (en) begin
            cnt <= cnt + {16'd0, d};
            mem[cnt[3:0]] <= d ^ cnt[15:0];
        end
    end
    assign q = cnt;
    assign mo = mem[d[3:0]];
endmodule

module Mix (
    input  logic [15:0] a,
    input  logic [15:0] b,
    output logic [15:0] y
);
    assign y = a ^ {b[7:0], b[15:8]};
endmodule

module Top (
    input  logic         clk,
    input  logic [7:0]   en,
    input  logic [15:0]  d,
    output logic [255:0] q,
    output logic [15:0]  mo
);
    logic [15:0] m [8];
    for (genvar i = 0; i < 8; ++i) begin : g
        Ctr c (.clk(clk), .en(en[i]), .d(d + 16'(i)), .q(q[32*i +: 32]), .mo(m[i]));
    end
    logic [15:0] y0, y1;
    Mix x0 (.a(m[0] ^ m[1]), .b(m[2] ^ m[3]), .y(y0));
    Mix x1 (.a(m[4] ^ m[5]), .b(m[6] ^ m[7]), .y(y1));
    assign mo = y0 ^ {y1[3:0], y1[15:4]};
endmodule
