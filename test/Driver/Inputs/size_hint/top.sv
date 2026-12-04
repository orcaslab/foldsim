// Inputs/size_table with a synthesis hint on the tag store (as Vortex's
// RAMs have, `rw_addr_collision`): the generalized model keeps the memory's
// hints, which the check compares.
// Four direct-mapped tables of `ENTRIES entries, a power of two (16 by
// default), indexed by the low bits of a 12-bit address, the rest of the
// address the entry's tag: a cache in miniature. The design a run-time size
// is checked against, as Inputs/size_fifo. What follows ENTRIES in the
// elaborated Table: where the index ends and the tag begins (the fields'
// low bit and bits, and the offset of the tag where an address is put back
// together), the valid bits' register, the stores' rows, and the tag store's
// bits, which are the most at the fewest entries.
`ifndef ENTRIES
`define ENTRIES 16
`endif
module Table #(parameter int ENTRIES = `ENTRIES, parameter int AW = 12,
               localparam int IW = $clog2(ENTRIES), localparam int TW = AW - IW)
  (input logic clk, input logic rst, input logic wen, input logic [AW - 1:0] waddr,
   input logic [7:0] wdata, input logic [AW - 1:0] raddr, output logic hit,
   output logic [7:0] rdata, output logic [AW - 1:0] evict);
  (* rw_addr_collision = "yes" *) logic [TW - 1:0] tags [ENTRIES];
  logic [7:0] data [ENTRIES];
  logic [ENTRIES - 1:0] valid;
`ifdef HASH
  // (HASH: the index a hash of the whole address, its IW-bit pieces XORed:
  // as many terms as pieces, so the logic itself follows ENTRIES.)
  function automatic logic [IW - 1:0] fold(logic [AW - 1:0] a);
    logic [IW - 1:0] h = '0;
    for (int k = 0; k < AW; k += IW) h ^= IW'(a >> k);
    return h;
  endfunction
  wire [IW - 1:0] widx = fold(waddr), ridx = fold(raddr);
`else
  wire [IW - 1:0] widx = waddr[IW - 1:0], ridx = raddr[IW - 1:0];
`endif
  wire [TW - 1:0] wtag = waddr[AW - 1:IW], rtag = raddr[AW - 1:IW];
  always_ff @(posedge clk) begin
    if (wen) begin
      tags[widx] <= wtag;
      data[widx] <= wdata;
    end
    if (rst) valid <= '0;
    else if (wen) valid[widx] <= 1'b1;
  end
  assign hit = valid[ridx] && tags[ridx] == rtag;
  assign rdata = hit ? data[ridx] : '0;
  // The address a write replaces: the stored tag and the index, side by side.
  assign evict = wen && valid[widx] ? {tags[widx], widx} : '0;
endmodule
module Top(input logic clk, input logic [15:0] x, output logic [15:0] y);
  logic [7:0] d [4];
  logic [11:0] ev [4];
  logic [3:0] h;
  // 64 addresses over the 12 bits (the high bits a function of the low ones),
  // so that reads meet what was written, at every size.
  function automatic logic [11:0] spread(logic [5:0] a);
    return {a[2:0] ^ a[5:3], a[1:0], a[5], a};
  endfunction
  for (genvar i = 0; i < 4; i++) begin : g
    Table u(.clk, .rst(x[15]), .wen(x[12] ^ x[13 + i % 2]), .waddr(spread(x[5:0] + 6'(i))),
            .wdata(x[7:0] ^ 8'(i * 3)), .raddr(spread(x[11:6] ^ 6'(i))), .hit(h[i]),
            .rdata(d[i]), .evict(ev[i]));
  end
  logic [15:0] r;
  always_ff @(posedge clk)
    r <= {h, 4'd0, (d[0] ^ d[1]) + (d[2] ^ d[3])} ^ {4'd0, ev[0] ^ ev[1]} ^ {ev[2] + ev[3], 4'd0};
  assign y = r;
endmodule
