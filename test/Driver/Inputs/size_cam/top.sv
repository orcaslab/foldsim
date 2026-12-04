// Four small fully associative tables of `ENTRIES entries (8 by default), as
// a miss table or a TLB is: a valid bit and a key an entry, every entry
// compared at once, a new key put in the lowest free entry, the entries a
// looked-up key matches dropped on request. ENTRIES is not a size as a
// queue's depth is: the elaborated logic has a comparator and a write an
// entry, so it is not the same logic at another ENTRIES. It is a bound on
// the entries in use: the table of the most entries behaves as the one of n
// if entries past n are never made valid.
//
// With MASKED the table takes that bound on an input, `usable` (a bit an
// entry it may use, 8 bits whatever ENTRIES), which the design ties to
// ENTRIES ones: the free entries are those of `usable` alone. The table of 8
// entries with usable = n ones is then the table of n entries -- a claim
// about every reachable state (no entry past n is ever valid), which
// foldscout checks before it makes `usable` a run-time input.
`ifndef ENTRIES
`define ENTRIES 8
`endif
module Cam #(parameter int ENTRIES = `ENTRIES)
  (input logic clk, input logic rst, input logic put, input logic [7:0] key,
   input logic drop, input logic [7:0] look,
`ifdef MASKED
   input logic [7:0] usable,
`endif
   output logic hit, output logic full);
  logic [ENTRIES - 1:0] valid, free, lowest, match;
  logic [ENTRIES - 1:0][7:0] keys;
`ifdef LEAKY
  // (LEAKY: the bound applied to `full` alone. A put into a full table then
  // takes an entry past the bound: the table of 8 with usable = n ones is
  // not the table of n, which drops the put.)
  assign free = ~valid;
  assign full = (free & usable[ENTRIES - 1:0]) == '0;
`elsif MASKED
  assign free = ~valid & usable[ENTRIES - 1:0];
  assign full = free == '0;
`else
  assign free = ~valid;
  assign full = free == '0;
`endif
  // The lowest free entry, one hot.
  assign lowest = free & (~free + 1'b1);
  for (genvar i = 0; i < ENTRIES; i++) begin : e
    assign match[i] = valid[i] && keys[i] == look;
    always_ff @(posedge clk) if (put && lowest[i]) keys[i] <= key;
  end
  assign hit = |match;
  always_ff @(posedge clk)
    if (rst) valid <= '0;
    else valid <= (valid & ~(drop ? match : '0)) | (put ? lowest : '0);
endmodule
module Top(input logic clk, input logic [15:0] x, output logic [15:0] y);
  logic [3:0] h, f;
  logic [7:0] seen;
  for (genvar i = 0; i < 4; i++) begin : g
    Cam u(.clk, .rst(x[15]), .put(x[12] ^ x[8 + i]), .key({4'd0, x[3:0]} + 8'(i)),
          .drop(x[13] & x[(i + 1) % 4 + 8]), .look({4'd0, x[7:4]}),
`ifdef MASKED
          .usable(8'((1 << `ENTRIES) - 1)),
`endif
          .hit(h[i]), .full(f[i]));
  end
  logic [15:0] r;
  always_ff @(posedge clk) begin
    seen <= x[15] ? '0 : seen + {4'd0, h};
    r <= {h, f, seen};
  end
  assign y = r;
endmodule
