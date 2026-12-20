// fsim-discover.test's design: what class discovery must find with no
// manifest naming a module (discover.toml only lowers its size thresholds,
// as a small design needs).
//  - Bank x4: INSTANCE_ID (a string passed down with $sformatf) and BANK_ID
//    (only in a message) differ per instance but make no logic: labels,
//    dropped, one class of four.
//  - Unit x2 at W=8 and x2 at W=16 (MODE "B", an untyped string parameter): two parameter sets, a class each.
//  - Stage: interface ports (lifted), two per Pair; Pair x2: a class holding
//    the Stage class (nested).
//  - Big x1: a large single instance, split off for its own compilation.
//  - Offset x2: OFFSET also appears in a message, but it adds to the data:
//    not a label, so its two instances are two sets.
interface pipe_if #(parameter int W = 8);
  logic         valid;
  logic [W-1:0] data;
  logic         ready;
  modport src (output valid, output data, input ready);
  modport dst (input valid, input data, output ready);
endinterface

module Counter #(parameter string INSTANCE_ID = "") (
  input  logic       clk,
  input  logic       reset,
  input  logic       inc,
  output logic [7:0] count
);
  always_ff @(posedge clk) begin
    if (reset) count <= '0;
    else if (inc) count <= count + 8'd1;
    if (reset && inc) $display("%s: counting in reset", INSTANCE_ID);
  end
endmodule

module Bank #(parameter string INSTANCE_ID = "", parameter int BANK_ID = 0, parameter int DEPTH = 16) (
  input  logic       clk,
  input  logic       reset,
  input  logic       we,
  input  logic [3:0] addr,
  input  logic [7:0] wdata,
  output logic [7:0] rdata,
  output logic [7:0] writes
);
  localparam string LABEL = INSTANCE_ID;  // a label too: only a message reads it
  logic [7:0] mem [DEPTH];
  always_ff @(posedge clk) begin
    if (we) mem[addr] <= wdata;
    rdata <= mem[addr] + 8'(DEPTH);
    if (reset && we) $display("%s: bank %0d written in reset", LABEL, BANK_ID);
  end
  Counter #(.INSTANCE_ID($sformatf("%s-writes", INSTANCE_ID))) ctr (
    .clk(clk), .reset(reset), .inc(we), .count(writes));
endmodule

module Unit #(parameter string INSTANCE_ID = "", parameter int W = 8, parameter MODE = "A") (
  input  logic         clk,
  input  logic         reset,
  input  logic [W-1:0] in,
  output logic [W-1:0] out
);
  logic [W-1:0] r1, r2;
  always_ff @(posedge clk) begin
    r1 <= reset ? '0 : in ^ r2;
    r2 <= reset ? W'(1) : r1 + W'(3);
    if (reset && in == '1) $display("%s", INSTANCE_ID);
  end
  // MODE is untyped: its value is a string literal's, a string only as written ("B", not 8'd66).
  localparam string KIND = MODE;
  if (KIND == "B") begin : g_add
    assign out = r1 + r2;
  end else begin : g_sub
    assign out = r1 - r2;
  end
endmodule

module Stage #(parameter string INSTANCE_ID = "") (
  input logic clk,
  input logic reset,
  pipe_if.dst in,
  pipe_if.src out
);
  logic       full;
  logic [7:0] data;
  assign in.ready  = !full || out.ready;
  assign out.valid = full;
  assign out.data  = data;
  always_ff @(posedge clk) begin
    if (reset) full <= 1'b0;
    else if (in.valid && in.ready) begin
      full <= 1'b1;
      data <= in.data + 8'd1;
    end else if (out.ready) full <= 1'b0;
    if (reset && in.valid) $display("%s: valid in reset", INSTANCE_ID);
  end
endmodule

module Pair #(parameter string INSTANCE_ID = "") (
  input  logic       clk,
  input  logic       reset,
  input  logic       in_valid,
  input  logic [7:0] in_data,
  output logic       in_ready,
  output logic       out_valid,
  output logic [7:0] out_data,
  input  logic       out_ready
);
  pipe_if #(.W(8)) p0 (), p1 (), p2 ();
  assign p0.valid = in_valid;
  assign p0.data  = in_data;
  assign in_ready = p0.ready;
  Stage #(.INSTANCE_ID($sformatf("%s-s0", INSTANCE_ID))) s0 (.clk(clk), .reset(reset), .in(p0), .out(p1));
  Stage #(.INSTANCE_ID($sformatf("%s-s1", INSTANCE_ID))) s1 (.clk(clk), .reset(reset), .in(p1), .out(p2));
  assign out_valid = p2.valid;
  assign out_data  = p2.data;
  assign p2.ready  = out_ready;
  logic [7:0] seen;
  always_ff @(posedge clk) seen <= reset ? '0 : seen + 8'(out_valid);
endmodule

module Big (
  input  logic        clk,
  input  logic        reset,
  input  logic [31:0] in,
  output logic [31:0] out
);
  logic [31:0] r [32];
  for (genvar i = 0; i < 32; ++i) begin : g_r
    always_ff @(posedge clk)
      r[i] <= reset ? 32'(i) : (i == 0 ? in : r[i - 1]) * 32'(2 * i + 1) + (r[(i + 7) % 32] >> (i % 5));
  end
  assign out = r[31] ^ r[15];
endmodule

module Offset #(parameter int OFFSET = 0) (
  input  logic       clk,
  input  logic [7:0] in,
  output logic [7:0] out
);
  always_ff @(posedge clk) begin
    out <= in + 8'(OFFSET);
    if (in == 8'hff && out == 8'hff && OFFSET < 0) $display("offset %0d", OFFSET);
  end
endmodule

module Top (
  input  logic        clk,
  input  logic        reset,
  input  logic        we,
  input  logic [3:0]  addr,
  input  logic [7:0]  wdata,
  input  logic [15:0] x,
  input  logic        in_valid,
  input  logic        out_ready,
  output logic [31:0] banks,
  output logic [31:0] writes,
  output logic [47:0] units,
  output logic        in_ready,
  output logic [1:0]  out_valid,
  output logic [15:0] out_data,
  output logic [31:0] big,
  output logic [15:0] offs
);
  // The lift edits this file below a multibyte character (slang offsets are bytes); a string keeps it
  // through preprocessing.
  localparam string NOTE = "banks — four";
  for (genvar i = 0; i < 4; ++i) begin : g_bank
    Bank #(.INSTANCE_ID($sformatf("bank%0d", i)), .BANK_ID(i)) bank (
      .clk(clk), .reset(reset), .we(we && addr[1:0] == 2'(i)), .addr(addr), .wdata(wdata ^ 8'(i)),
      .rdata(banks[8 * i +: 8]), .writes(writes[8 * i +: 8]));
  end
  for (genvar i = 0; i < 2; ++i) begin : g_narrow
    Unit #(.INSTANCE_ID($sformatf("narrow%0d", i)), .W(8)) unit (
      .clk(clk), .reset(reset), .in(x[7:0] + 8'(i)), .out(units[8 * i +: 8]));
  end
  for (genvar i = 0; i < 2; ++i) begin : g_wide
    Unit #(.INSTANCE_ID($sformatf("wide%0d", i)), .W(16), .MODE("B")) unit (
      .clk(clk), .reset(reset), .in(x + 16'(i)), .out(units[16 + 16 * i +: 16]));
  end
  logic [1:0] pr;
  for (genvar i = 0; i < 2; ++i) begin : g_pair
    Pair #(.INSTANCE_ID($sformatf("pair%0d", i))) pair (
      .clk(clk), .reset(reset), .in_valid(in_valid && x[i]), .in_data(wdata + 8'(i)), .in_ready(pr[i]),
      .out_valid(out_valid[i]), .out_data(out_data[8 * i +: 8]), .out_ready(out_ready ^ x[i + 2]));
  end
  assign in_ready = &pr;
  Big big_u (.clk(clk), .reset(reset), .in({x, x ^ 16'h5a5a}), .out(big));
  Offset #(.OFFSET(3)) off0 (.clk(clk), .in(wdata), .out(offs[7:0]));
  Offset #(.OFFSET(5)) off1 (.clk(clk), .in(wdata), .out(offs[15:8]));
endmodule
