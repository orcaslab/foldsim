// FOLDSIM_PROFILE C9: the RTL reference of Driver/Inputs/assert: `Top` with its asserts (verilator --assert) on
// Simulation/Inputs/tb_prof_events.sv's stimulus, T target cycles: inputs at time 2t, the clock's posedge at 2t + 1.
// Each failure Verilator reports ("[time] %Error: ... in <scope>.<label>") is target cycle floor(time / 2);
// vl_asserts.py turns the report into each instance's failures and first failing cycle. +marks: a line `@@ t`
// before the posedge of each cycle t, on stdout and stderr (C9 prints: the lines a cycle prints follow its mark).
module tb;
  localparam T = 600;
  function automatic logic [31:0] h(int t, int k);
    logic [31:0] x = 32'(t) * 32'h9e3779b9 + 32'(k) * 32'h85ebca6b;
    x ^= x >> 15; x *= 32'h2c1b3c6d; x ^= x >> 12;
    return x;
  endfunction
  logic clk = 0, rst;
  logic [3:0] v, r, d;
  wire [3:0] q;
  Top target(.clk, .rst, .v, .r, .d, .q);
  bit marks;
  initial begin
    marks = $test$plusargs("marks");
    for (int t = 0; t < T; t++) begin
      rst = t < 2 || h(t, 0) % 50 == 0; v = h(t, 1)[3:0]; r = h(t, 2)[3:0]; d = h(t, 3)[3:0];
      if (marks) begin $display("@@ %0d", t); $fwrite(32'h8000_0002, "@@ %0d\n", t); end
      #1 clk = 1;
      #1 clk = 0;
    end
    $finish;
  end
endmodule
