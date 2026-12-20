// fsim-model-cache.test's design with its include named by a macro: the
// includes are not known before the preprocessor runs.
`define MIX_FILE "mix.vh"
`include `MIX_FILE
module Top (
  input  logic clk,
  input  logic reset,
  output logic success
);
`ifdef ALT_MIX
  localparam logic [7:0] Mix = 8'h33;
`else
  localparam logic [7:0] Mix = `MIX;
`endif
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
      mem[pc] <= pc < 4'd2 ? {pc, ~pc} ^ Mix : rdata + {pc, ~pc};
    rdata <= mem[pc - 4'd1];
  end
  assign success = 1'b0;
endmodule
