// A read channel taken under back-pressure, for --axi-spec: `m_rready` is a
// register of Top (an early output: its token is the next frame's value) that
// rises and falls by an LFSR, and every beat taken (m_rvalid & m_rready) is
// folded into `acc` in order, so a beat lost or taken twice changes y for
// good. The other inputs of the port are folded in too, so that none is
// dead. Two leaves (the class) delay acc.
module Leaf(input logic clk, input logic [7:0] d, output logic [7:0] q);
  logic [7:0] r;
  always_ff @(posedge clk) r <= d + 8'd1;
  assign q = r;
endmodule
module Top(input logic clk, input logic rst,
           input logic m_rvalid, input logic [7:0] m_rdata, input logic [1:0] m_rid,
           input logic [1:0] m_rresp, input logic m_rlast, input logic m_arready,
           input logic m_awready, input logic m_wready,
           output logic m_rready, output logic [7:0] y);
  logic [7:0] lfsr, acc;
  logic rdy;
  logic [7:0] c [3];
  wire [7:0] side = {m_rid, m_rresp, m_rlast, m_arready, m_awready, m_wready};
  always_ff @(posedge clk)
    if (rst) begin
      lfsr <= 8'h5a; acc <= 8'h0; rdy <= 1'b0;
    end else begin
      lfsr <= {lfsr[6:0], lfsr[7] ^ lfsr[5] ^ lfsr[4] ^ lfsr[3]};
      rdy <= lfsr[7] | lfsr[2];
      if (m_rvalid & m_rready) acc <= {acc[6:0], acc[7]} + m_rdata;
      else acc <= acc ^ {7'h0, ^side};
    end
  assign m_rready = rdy;
  assign c[0] = acc;
  for (genvar i = 0; i < 2; i++) begin : g
    Leaf l(.clk, .d(c[i]), .q(c[i + 1]));
  end
  assign y = c[2] + acc;
endmodule
