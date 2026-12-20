module tb;
    logic clk = 0, reset, en;
    logic [7:0] x, y, z;
    Top dut (.clk(clk), .reset(reset), .en(en), .x(x), .y(y), .z(z));
    initial begin
        for (int c = 0; c < 10; ++c) begin
            reset = (c < 2);
            en = (c % 3) != 0;
            x = 8'(3 * c + 1);
            #1;
            if (c >= 2) $display("c %0d y %0d z %0d", c, y, z);
            clk = 1; #1; clk = 0;
        end
        $finish;
    end
endmodule
