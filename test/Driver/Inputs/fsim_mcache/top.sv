// fsim-model-cache.test's design: fsim-memory.test's, its mix constant from an
// include (inc/mix.vh) or, with ALT_MIX defined, from here.
`include "mix.vh"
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
