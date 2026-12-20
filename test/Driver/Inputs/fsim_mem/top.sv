// fsim-memory.test's design: a harness that reports through its memory. A
// counter writes the memory, each entry from the one two before it, read a
// cycle ahead (the memory's read feeds its write: a loop no output reads),
// and the only output is a constant.
module Top (
  input  logic clk,
  input  logic reset,
  output logic success
);
  logic [3:0] pc;
  logic [7:0] mem [15:0];
  logic [7:0] rdata;
  always_ff @(posedge clk) begin
    if (reset) begin
      pc <= '0;
    end else begin
      pc <= pc + 4'd1;
    end
  end
  always_ff @(posedge clk) begin
    if (!reset)
      mem[pc] <= pc < 4'd2 ? {pc, ~pc} ^ 8'h5a : rdata + {pc, ~pc};
    rdata <= mem[pc - 4'd1];
  end
  assign success = 1'b0;
endmodule
