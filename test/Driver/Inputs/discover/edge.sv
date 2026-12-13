// discover-groups.test's design: the cases where a parameter that differs
// between instances does, or does not, split their module (hw-dedup merges
// the modules equal up to constants only prints and assertions read), and
// the groups discovery leaves alone.
module Probe #(parameter int ID = 0) (input logic clk, input logic [7:0] in, output logic [7:0] out);
  always_ff @(posedge clk) out <= in + 8'd1;
endmodule

// ID is only in messages here; Edge reads it by a hierarchical name, which
// the import resolves to a constant there: the two modules merge.
module Peeked #(parameter int ID = 0) (input logic clk, input logic [7:0] in, output logic [7:0] out);
  always_ff @(posedge clk) begin
    out <= in ^ 8'h3c;
    if (in == 8'hff) $display("peeked %0d", ID);
  end
endmodule

// TAG is used only in an assertion's condition and its message: with the
// assertions dropped (the driver's import), the two modules merge.
module Checked #(parameter int TAG = 0) (input logic clk, input logic [7:0] in, output logic [7:0] out);
  always_ff @(posedge clk) begin
    out <= in - 8'd1;
    assert (in != 8'(TAG) || TAG < 0) else $error("tag %0d", TAG);
  end
endmodule

// LIMIT is in an assertion's action, which assigns state: two modules (at
// LIMIT 0 the register never changes and folds away: no state).
module Acted #(parameter int LIMIT = 0) (input logic clk, input logic [7:0] in, output logic [7:0] fails);
  always_ff @(posedge clk) assert (in != 8'hee) else fails <= fails + 8'(LIMIT);
endmodule

// MODE selects a generate branch; in the branch this design never takes,
// NAME is passed to a module the design never elaborates: one module.
module Branchy #(parameter int MODE = 0, parameter string NAME = "") (
  input logic clk, input logic [7:0] in, output logic [7:0] out);
  if (MODE == 1) begin : g_other
    Unused #(.NAME(NAME)) u (.clk(clk), .in(in), .out(out));
  end else begin : g_main
    always_ff @(posedge clk) out <= in + 8'd2;
  end
endmodule

module Unused #(parameter string NAME = "") (input logic clk, input logic [7:0] in, output logic [7:0] out);
  assign out = 8'(NAME.len()) + in;
endmodule

// No state: never a class, however many instances.
module Comb #(parameter int ID = 0) (input logic [7:0] in, output logic [7:0] out);
  assign out = {in[3:0], in[7:4]} ^ 8'h5a;
endmodule

// An unpacked port: the import keeps it an array port; a class like any other.
module Unpacked #(parameter int ID = 0) (input logic clk, input logic [7:0] in [2], output logic [7:0] out);
  always_ff @(posedge clk) out <= in[0] + in[1];
endmodule

// An inout port: the import resolves the bus in the parent and leaves Bidir
// a plain input (an inout port left on a module, hw.inout or an LLHD
// reference, is never a class).
module Bidir (input logic clk, inout wire [7:0] bus, output logic [7:0] out);
  always_ff @(posedge clk) out <= bus;
endmodule

// SetA and SetB: two parameter sets each, both instantiated in Duo, whose
// one scope then holds two set-selecting sites (their generate blocks must
// not collide). Duo is excluded in that run so that SetA and SetB are classes.
module SetA #(parameter int W = 4) (input logic clk, input logic [7:0] in, output logic [7:0] out);
  logic [W-1:0] r;
  always_ff @(posedge clk) r <= r + W'(in);
  assign out = 8'(r);
endmodule

module SetB #(parameter int W = 4) (input logic clk, input logic [7:0] in, output logic [7:0] out);
  logic [W-1:0] r;
  always_ff @(posedge clk) r <= r ^ W'(in);
  assign out = 8'(r);
endmodule

module Duo #(parameter int W = 4) (input logic clk, input logic [7:0] in, output logic [7:0] out);
  logic [7:0] a, b;
  SetA #(.W(W)) seta (.clk(clk), .in(in), .out(a));
  SetB #(.W(W)) setb (.clk(clk), .in(in), .out(b));
  assign out = a ^ b;
endmodule

// Lanes: a lane loop in an always process. The import unrolls it: the
// backend's logic, and the size discovery weighs, has one copy of its body
// per lane (Rolled: the same body once, no loop).
module Lanes #(parameter int N = 64) (input logic clk, input logic [7:0] in, output logic [7:0] out);
  logic [N-1:0][7:0] r;
  always_ff @(posedge clk) begin
    for (int i = 0; i < N; ++i) r[i] <= r[i] + in + 8'(i);
  end
  assign out = r[N-1];
endmodule

module Rolled (input logic clk, input logic [7:0] in, output logic [7:0] out);
  logic [7:0] r;
  always_ff @(posedge clk) r <= r + in + 8'd1;
  assign out = r;
endmodule

module Edge (input logic clk, input logic [7:0] in, output logic [7:0] out [16], inout wire [7:0] bus);
  for (genvar i = 0; i < 2; ++i) begin : g_probe
    Probe #(.ID(i)) probe (.clk(clk), .in(in), .out(out[i]));
  end
  for (genvar i = 0; i < 2; ++i) begin : g_peeked
    Peeked #(.ID(i)) peeked (.clk(clk), .in(in), .out(out[2 + i]));
  end
  logic [7:0] peek;
  assign peek = 8'(g_peeked[0].peeked.ID);
  logic [7:0] fails [2];
  for (genvar i = 0; i < 2; ++i) begin : g_checked
    Checked #(.TAG(i)) checked (.clk(clk), .in(in ^ peek), .out(out[4 + i]));
    Acted #(.LIMIT(i)) acted (.clk(clk), .in(in), .fails(fails[i]));
  end
  for (genvar i = 0; i < 2; ++i) begin : g_branchy
    Branchy #(.NAME($sformatf("b%0d", i))) branchy (.clk(clk), .in(in), .out(out[6 + i]));
  end
  for (genvar i = 0; i < 2; ++i) begin : g_comb
    Comb #(.ID(i)) comb (.in(in), .out(out[8 + i]));
  end
  for (genvar i = 0; i < 2; ++i) begin : g_unpacked
    Unpacked #(.ID(i)) unpacked (.clk(clk), .in('{in, fails[i]}), .out(out[10 + i]));
  end
  for (genvar i = 0; i < 2; ++i) begin : g_bidir
    Bidir bidir (.clk(clk), .bus(bus), .out(out[12 + i]));
  end
  logic [7:0] duo_out [4];
  for (genvar i = 0; i < 2; ++i) begin : g_duo_n
    Duo #(.W(4)) duo (.clk(clk), .in(in), .out(duo_out[i]));
  end
  for (genvar i = 0; i < 2; ++i) begin : g_duo_w
    Duo #(.W(8)) duo (.clk(clk), .in(in), .out(duo_out[2 + i]));
  end
  logic [7:0] lanes_out [4];
  for (genvar i = 0; i < 2; ++i) begin : g_lanes
    Lanes lanes (.clk(clk), .in(in), .out(lanes_out[i]));
    Rolled rolled (.clk(clk), .in(in), .out(lanes_out[2 + i]));
  end
  assign out[14] = duo_out[0] ^ duo_out[1] ^ lanes_out[0] ^ lanes_out[1] ^ lanes_out[2] ^ lanes_out[3];
  assign out[15] = duo_out[2] ^ duo_out[3];
endmodule
