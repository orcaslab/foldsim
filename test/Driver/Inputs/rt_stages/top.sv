// A chain of stages whose number and whose per-stage work follow N, read at
// its end. An array of N entries enters the chain with entry 0 seeded from
// the data and the rest zero; each stage computes the next STEP entries from
// the one before (a step that wraps to zero at a bound carried down the chain
// beside the data), STEP = 2 at N <= 8 and 1 above, so the chain has
// ceil((N - 1) / STEP) stages; the entries are of $clog2(N) + 1 bits. The
// bound a stage forwards is read only by the stages after it, so the last
// stage has none. The output folds the last stage's entries where the valid
// bit carried beside them is set (the entries themselves are not reset). At another N
// the chain is another function (another depth, other entries computed at
// each stage, other widths): no stages of delay alone.
`ifndef N
`define N 8
`endif
`define STEP ((`N) > 8 ? 1 : 2)
`define STAGES (((`N) - 1 + `STEP - 1) / `STEP)
`define TW ($clog2(`N) + 1)
module Unit(input logic clk, input logic rst, input logic [7:0] d, output logic [7:0] q);
  typedef logic [`N-1:0][`TW-1:0] arr_t;
  arr_t tid [`STAGES + 1];
  logic [`STAGES:0] v;
  logic [`STAGES:0][`TW-1:0] last;
  // (The step of entry i: a constant that follows N and the position.)
  function automatic logic [`TW-1:0] nxt(input logic [`TW-1:0] p, input logic [`TW-1:0] l, input int i);
    return (p >= l) ? '0 : p + `TW'((i * `N) % 3 + 1);
  endfunction
  assign tid[0] = arr_t'(d[`TW-1:0]);
  assign v[0] = d[7];
  assign last[0] = `TW'(d[6:4]) | `TW'(`N / 2);
  for (genvar s = 1; s <= `STAGES; s++) begin : g_st
    arr_t n;
    always_comb begin
      n = tid[s-1];
      for (int k = 0; k < `STEP; k++)
        if ((s-1) * `STEP + k + 1 < `N)
          n[(s-1) * `STEP + k + 1] = nxt(n[(s-1) * `STEP + k], last[s-1], (s-1) * `STEP + k);
    end
    logic v_r;
    logic [`TW-1:0] last_r;
    arr_t t_r;
    always_ff @(posedge clk) begin
      v_r <= rst ? 1'b0 : v[s-1];
      t_r <= n;
      last_r <= last[s-1];
    end
    assign tid[s] = t_r;
    assign v[s] = v_r;
    assign last[s] = last_r;
  end
  logic [7:0] fold;
  always_comb begin
    fold = '0;
    for (int i = 0; i < `N; i++) fold = {fold[6:0], fold[7]} ^ 8'(tid[`STAGES][i]);
  end
  logic [7:0] acc;
  always_ff @(posedge clk) acc <= rst ? '0 : v[`STAGES] ? acc + fold : acc;
  assign q = (v[`STAGES] ? fold : 8'(0)) ^ acc;
endmodule
module Top(input logic clk, input logic [15:0] x, output logic [15:0] y);
  logic [7:0] c [3];
  assign c[0] = x[7:0];
  for (genvar i = 0; i < 2; i++) begin : g
    Unit u(.clk, .rst(x[15]), .d(c[i] ^ x[14:7] ^ 8'(i)), .q(c[i + 1]));
  end
  assign y = {c[1], c[2]};
endmodule
