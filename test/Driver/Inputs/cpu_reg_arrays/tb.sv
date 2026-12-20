module tb;
    logic clk = 0, reset;
    logic [15:0] x;
    logic [31:0] o;
    Top dut (.clk(clk), .reset(reset), .x(x), .o(o));
    initial begin
        for (int c = 0; c < 40; ++c) begin
            reset = (c < 2);
            x = 16'(4021 * c + 77);
            #1;
            if (c >= 10) $display("c %0d o %0d", c, o);
            clk = 1; #1; clk = 0;
        end
        $finish;
    end
endmodule
