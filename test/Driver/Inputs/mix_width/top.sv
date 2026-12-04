// A count beside a width that truncates: a chain of `N units (a count),
// each with fields of $clog2(W) and $clog2(W+1) bits (a size whose logic is
// another function of the same inputs at a smaller W, a run-time width: a
// pointer that wraps modulo 2**LB, a popcount and a priority encoder over W
// request bits). A unit's input is the unit before's result (the first
// one's the design's input); y is the last unit's result, z the first
// one's. One simulator, built at the largest of each, must match this
// design elaborated at every combination. With JOINT defined, W is A * B:
// the unit's widths follow A and B together. With SHIFT defined the unit also
// holds a register of W bits that shifts (a reset chain W deep by its text).
`ifdef JOINT
`ifndef A
`define A 3
`endif
`ifndef B
`define B 2
`endif
`define W ((`A) * (`B))
`endif
`ifndef N
`define N 3
`endif
`ifndef W
`define W 6
`endif
`define LB ((`W) > 1 ? $clog2(`W) : 1)
`define CB ($clog2((`W) + 1))
module Unit(input logic clk, input logic [7:0] x, input logic [7:0] d, output logic [7:0] q);
  logic [`W-1:0] req;
  logic [`LB-1:0] ptr, first;
  logic [`CB-1:0] cnt, total;
  wire rst = x[7:3] == 5'b11111;
  always_comb begin
    cnt = '0;
    for (int i = 0; i < `W; i++) cnt += `CB'(req[i]);
    first = '0;
    for (int i = `W - 1; i >= 0; i--) if (req[i]) first = `LB'(i);
  end
  always_ff @(posedge clk) begin
    req <= rst ? '0 : `W'({req, d[0]} ^ {`W{d[1]}});
    ptr <= rst ? '0 : ptr + `LB'(d[3:2]);
    total <= rst ? '0 : total + cnt;
  end
`ifdef SHIFT
  // A register of W bits that shifts, read at its end: by its text a reset
  // chain W deep, beside the unit's other widths (a size all the same).
  logic [`W-1:0] sh;
  always_ff @(posedge clk) sh <= rst ? '0 : `W'({sh, d[4]});
  assign q = {4'(total), 4'(first)} ^ 8'(cnt) ^ {8'(ptr), 4'b0}[7:0] ^ {sh[`W-1], 7'b0};
`else
  assign q = {4'(total), 4'(first)} ^ 8'(cnt) ^ {8'(ptr), 4'b0}[7:0];
`endif
endmodule
module Top(input logic clk, input logic [7:0] x, output logic [7:0] y,
           output logic [7:0] z);
  logic [7:0] c [`N + 1];
  assign c[0] = x;
  for (genvar i = 0; i < `N; i++) begin : g
    Unit u(.clk, .x, .d(c[i]), .q(c[i + 1]));
  end
  assign y = c[`N];
  assign z = c[1];
endmodule
