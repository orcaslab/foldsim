// C10 with a speculating environment (--axi-spec, --announced-env) and lanes (--lane-scan): an AXI read port's
// beats taken under back-pressure (m_rready a register of Top, an early output that rises and falls by an LFSR
// and by the lanes' state), each beat taken given to one of four Lane instances in turn (a pointer the lanes'
// glue keeps) and folded into that lane's state, so a beat lost, taken twice, taken by the wrong lane, or a lane
// fed a value of another speculated fire changes y for good. The port's other inputs are folded in too (none is
// dead). The glue over the lanes (an XOR of their states, a count of their busy bits, the pointer's grant) is
// what --lane-scan makes a lane cell class with chains; two Leafs (a class) delay the result. A RAM in each lane
// (memory state in the snapshot).
module Lane(input logic clk, input logic rst, input logic [7:0] seed, input logic take, input logic [7:0] beat,
            input logic [7:0] side, output logic [7:0] s, output logic busy);
  logic [7:0] ram [4];
  logic [1:0] wp;
  always_ff @(posedge clk)
    if (rst) begin
      s <= seed; wp <= 2'd0;
    end else if (take) begin
      s <= {s[6:0], s[7]} + beat + ram[wp];
      ram[wp] <= s ^ beat;
      wp <= wp + 2'd1;
    end else begin
      s <= s ^ {7'h0, ^side};
    end
  assign busy = s[0] ^ s[3];
endmodule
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
  localparam N = 4;
  // (CONST_SEED: each lane's seed a constant, an input port of Lane driven by none of the design's state.)
`ifdef CONST_SEED
  `define SEED 8'(5 * j + 3)
`else
  `define SEED 8'(5 * j + 3) ^ m_rdata
`endif
  logic [7:0] lfsr, acc;
  logic [1:0] ptr;
  logic rdy;
  wire take = m_rvalid & m_rready;
  wire [7:0] side = {m_rid, m_rresp, m_rlast, m_arready, m_awready, m_wready};
  logic [N-1:0] busy;
  logic [N-1:0][7:0] s;
  for (genvar j = 0; j < N; ++j) begin : g
    Lane u(.clk, .rst, .seed(`SEED), .take(take & (ptr == 2'(j))), .beat(m_rdata ^ 8'(j)), .side(side),
           .s(s[j]), .busy(busy[j]));
  end
  logic [7:0] mix;
  logic [2:0] nbusy;
  always_comb begin
    mix = '0; nbusy = '0;
    for (int j = 0; j < N; ++j) begin
      mix = mix ^ s[j];
      nbusy = nbusy + 3'(busy[j]);
    end
  end
  always_ff @(posedge clk)
    if (rst) begin
      lfsr <= 8'h5a; acc <= 8'h0; rdy <= 1'b0; ptr <= 2'd0;
    end else begin
      lfsr <= {lfsr[6:0], lfsr[7] ^ lfsr[5] ^ lfsr[4] ^ lfsr[3]};
      rdy <= lfsr[7] | (lfsr[2] & (nbusy != 3'd4));
      if (take) begin
        acc <= {acc[6:0], acc[7]} + m_rdata;
        ptr <= ptr + 2'd1;
      end else acc <= acc ^ {7'h0, ^side};
    end
  assign m_rready = rdy;
  logic [7:0] c [3];
  assign c[0] = acc ^ mix;
  for (genvar i = 0; i < 2; i++) begin : gl
    Leaf l(.clk, .d(c[i]), .q(c[i + 1]));
  end
  assign y = c[2] + acc;
endmodule
