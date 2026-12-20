module tb;
    logic clk = 0, reset;
    logic [15:0] x, o;
    logic [31:0] p;
    Top dut (.clk(clk), .reset(reset), .x(x), .o(o), .p(p));
    initial begin
        for (int c = 0; c < 10; ++c) begin
            reset = (c < 2);
            x = 16'(1237 * c + 11);
            #1;
            if (c >= 2) $display("c %0d o %0d p %0d", c, o, p);
            clk = 1; #1; clk = 0;
        end
        $finish;
    end
endmodule
