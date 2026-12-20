module tb;
    logic clk = 0, reset;
    logic [7:0] x;
    logic [15:0] o;
    Top dut (.clk(clk), .reset(reset), .x(x), .o(o));
    initial begin
        for (int c = 0; c < 16; ++c) begin
            reset = (c < 2);
            x = 8'(37 * c + 5);
            #1;
            if (c >= 2) $display("c %0d o %0d", c, o);
            clk = 1; #1; clk = 0;
        end
        $finish;
    end
endmodule
