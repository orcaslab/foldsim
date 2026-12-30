module tb;
    logic clk = 0, reset;
    logic [7:0] x, y, z;
    Top dut (.clk(clk), .reset(reset), .x(x), .y(y), .z(z));
    initial begin
        for (int c = 0; c < 16; ++c) begin
            reset = (c < 2);
            x = 8'(3 * c + 1);
            #1;
            if (c >= 2) $display("c %0d y %0d z %0d", c, y, z);
            clk = 1; #1; clk = 0;
        end
        $finish;
    end
endmodule
