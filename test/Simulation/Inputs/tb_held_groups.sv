// Drives `Guarded` and `Masked` (held-groups.mlir) with the same tokens, each
// at its own pace: `reset` in the second token only, `ce` and `d` from an
// LFSR; compares the first 60 tokens of their `q`.
module tb;
  localparam N = 64, T = 60;
  logic clk = 0, rst = 1;
  always #5 clk = ~clk;
  logic        rs_v [N];
  logic [23:0] ce_v [N];
  logic [47:0] d_v [N];
  initial begin
    logic [63:0] x = 64'h9e3779b97f4a7c15;
    for (int i = 0; i < N; i++) begin
      x = x ^ (x << 13); x = x ^ (x >> 7); x = x ^ (x << 17);
      rs_v[i] = i == 1;
      ce_v[i] = x[23:0] & x[47:24];
      x = x ^ (x << 13); x = x ^ (x >> 7); x = x ^ (x << 17);
      d_v[i] = x[47:0];
    end
  end
  int irs[2] = '{0, 0}, ice[2] = '{0, 0}, id[2] = '{0, 0}, iq[2] = '{0, 0}, cyc = 0;
  logic [47:0] q [2][N];
  wire rs_ready[2], ce_ready[2], d_ready[2], q_valid[2];
  wire [47:0] q_bits[2];
  Guarded_threaded_Guarded g(.hostClock(clk), .hostReset(rst),
    .reset_sink_valid(irs[0] < N), .reset_sink_bits(rs_v[irs[0] % N]), .reset_sink_ready(rs_ready[0]),
    .ce_sink_valid(ice[0] < N), .ce_sink_bits(ce_v[ice[0] % N]), .ce_sink_ready(ce_ready[0]),
    .d_sink_valid(id[0] < N), .d_sink_bits(d_v[id[0] % N]), .d_sink_ready(d_ready[0]),
    .q_source_ready(1'b1), .q_source_valid(q_valid[0]), .q_source_bits(q_bits[0]));
  Masked_threaded_Masked m(.hostClock(clk), .hostReset(rst),
    .reset_sink_valid(irs[1] < N), .reset_sink_bits(rs_v[irs[1] % N]), .reset_sink_ready(rs_ready[1]),
    .ce_sink_valid(ice[1] < N), .ce_sink_bits(ce_v[ice[1] % N]), .ce_sink_ready(ce_ready[1]),
    .d_sink_valid(id[1] < N), .d_sink_bits(d_v[id[1] % N]), .d_sink_ready(d_ready[1]),
    .q_source_ready(1'b1), .q_source_valid(q_valid[1]), .q_source_bits(q_bits[1]));
  always @(posedge clk) begin
    cyc <= cyc + 1;
    if (cyc == 4) rst <= 0;
    if (!rst)
      for (int k = 0; k < 2; k++) begin
        if (irs[k] < N && rs_ready[k]) irs[k] <= irs[k] + 1;
        if (ice[k] < N && ce_ready[k]) ice[k] <= ice[k] + 1;
        if (id[k] < N && d_ready[k]) id[k] <= id[k] + 1;
        if (q_valid[k] && iq[k] < N) begin q[k][iq[k]] <= q_bits[k]; iq[k] <= iq[k] + 1; end
      end
    if (cyc == 2000) begin
      int bad = 0;
      for (int i = 0; i < T; i++) if (q[0][i] !== q[1][i]) bad++;
      $display("tokens %0d, mismatches %0d", (iq[0] < iq[1] ? iq[0] : iq[1]) >= T ? T : -1, bad);
      $finish;
    end
  end
endmodule
