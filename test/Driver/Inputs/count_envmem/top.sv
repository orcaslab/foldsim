// N leaves in a chain of late links under a parent that talks to a memory of
// its environment, N a parameter of the design (`N, 4 by default): the parent
// sends a request (write enable, address, write data) each cycle and takes
// the memory's read data of the request before, which every leaf reads too.
// The design announced-env is checked against, in a closed loop: the
// environment's next token is a function of its state and the request it
// takes. By default the request is made of the parent's registers (early
// outputs: the request of a cycle leaves in the frame before); with LATE its
// address also depends on the read data of the cycle (a late output: the
// environment's whole round trip within the frame). With REG a leaf passes
// its register on, not its sum (every link between the leaves a register's
// output: nothing orders them within a cycle). With HELD each leaf also has
// registers written under an enable.
`ifndef N
`define N 4
`endif
module Leaf(input logic clk, input logic reset, input logic [7:0] d, input logic [7:0] m,
            output logic [7:0] q);
  logic [7:0] r;
  always_ff @(posedge clk)
    if (reset) r <= 8'd1;
    else r <= (r + d) ^ m;
`ifdef REG
  assign q = r;
`elsif HELD
  // Registers written under an enable (each holds its value in the cycles
  // between, and its next value is of its own).
  logic [7:0] h;
  logic [3:0] k;
  always_ff @(posedge clk)
    if (reset) begin
      h <= 8'd9;
      k <= 4'd2;
    end else begin
      if (d[0]) h <= h + m;
      if (r[1] ^ m[0]) k <= k + d[3:0];
    end
  assign q = d + r + h + {4'd0, k};
`else
  assign q = d + r;
`endif
endmodule
module Top(input logic clk, input logic reset, input logic [7:0] rdata,
           output logic we, output logic [3:0] addr, output logic [7:0] wdata);
  logic [7:0] c [`N + 1];
  logic [7:0] acc, seed;
  assign c[0] = seed;
  for (genvar i = 0; i < `N; i++) begin : g
    Leaf l(.clk, .reset, .d(c[i]), .m(rdata), .q(c[i + 1]));
  end
  always_ff @(posedge clk)
    if (reset) begin
      acc <= 8'd7;
      seed <= 8'd3;
    end else begin
      acc <= acc * 8'd3 + c[`N] + rdata;
      seed <= seed + 8'd5;
    end
  assign we = acc[4] ^ acc[1];
  assign wdata = acc ^ {acc[3:0], acc[7:4]};
`ifdef LATE
  assign addr = acc[3:0] ^ rdata[3:0] ^ c[`N][7:4];
`else
  assign addr = acc[3:0];
`endif
endmodule
