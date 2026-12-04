// FOLDSIM_PROFILE C9 (c): prints on a small design-independent array (N leaves of a class, and the top). With
// --profile-prints each $display / $write / $fwrite becomes a print record: its arguments in the target cycles it
// runs in, the text formatted by the host (foldsim_trace.py prints). The formats: %0d, %d (a width of the type's),
// %5d, %h, %b, %o, %c, a signed %d, a $write continued by a $display, an $fwrite to stderr, %-3h and the fields
// after it (Verilator keeps a `-` for the rest of its call). (%05d against %5d: circt-verilog imports both
// space-padded, the zero flag is read from the format's string literal; exact against the RTL in
// Simulation/shell-print.test.) REFUSE picks a refusal (a real); REFUSE_LEFT a `-` with a print after it in its
// procedure; REFUSE_WIDTH a %<w>d whose literal cannot be located (a format from a macro: no source range).
`ifdef REFUSE_WIDTH
`define LEAF_FMT "w=%5d"
`endif
module Leaf (input logic clk, input logic rst, input logic v, input logic r, input logic [3:0] d,
             output logic [3:0] q);
  logic [3:0] cnt;
  logic signed [3:0] sd;
  assign sd = d - 4'd8;
  always_ff @(posedge clk) begin
    if (rst) cnt <= 0;
    else begin
      if (v & r) begin
        cnt <= cnt + 1;
        $display("leaf cnt=%0d d=%h v=%b dd=%d", cnt, d, v, d);
      end
      if (d == 4'd3) begin
        $write("[%o|%5d|%d|%3h]", cnt, {cnt, d}, sd, d);
        $display(" s=%d c=%c", sd, 8'h41 + 8'(d));
`ifdef REFUSE_LEFT
        // (Verilator joins the two and keeps the `-` for the $display's fields: refused.)
        $write("<%-3h>", d);
        $display("%d", sd);
`endif
      end
    end
  end
  // (A `-` holds for the fields after it: "%-3h|%d|%h" left-aligns all three, a print alone in its procedure.)
  always_ff @(posedge clk) if (!rst && d == 4'd5) $display("left %-3h|%d|%h|%05d", d, cnt, cnt, d);
  always_ff @(posedge clk) if (!rst && d == 4'd7 && !v) $fwrite(32'h8000_0002, "err %0h\n", q);
`ifdef REFUSE_WIDTH
  always_ff @(posedge clk) if (d == 4'd2) $display(`LEAF_FMT, cnt);
`endif
`ifdef REFUSE
  always_ff @(posedge clk) if (d == 4'd1) $display("at %f", real'(q));
`endif
  assign q = cnt ^ d;
endmodule

module Top #(parameter int N = 4) (input logic clk, input logic rst, input logic [N-1:0] v,
                                   input logic [N-1:0] r, input logic [3:0] d, output logic [3:0] q);
  logic [3:0] qs [N];
  for (genvar i = 0; i < N; i++) begin : u
    Leaf l (.clk, .rst, .v(v[i]), .r(r[i]), .d(d ^ 4'(i)), .q(qs[i]));
  end
  always_comb begin
    q = 0;
    for (int i = 0; i < N; i++) q ^= qs[i];
  end
  // (The top's print reads a register of its own: the fold refuses observers in a module with no register.)
  logic [3:0] tq;
  always_ff @(posedge clk) tq <= q;
  always_ff @(posedge clk) if (!rst && v == 4'hf) $display("top tq=%h qs0=%0d", tq, qs[0]);
endmodule
