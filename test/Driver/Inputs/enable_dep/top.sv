// A generate flip whose effect depends on another parameter: HAS (0, 1) puts a
// buffer between a producer and a consumer; WB (0, 1) changes the buffer's
// body (it adds its input back once more), which matters only where the
// buffer is: at HAS = 0 the two values of WB are one design.
`ifndef HAS
`define HAS 1
`endif
`ifndef WB
`define WB 1
`endif
module Prod(input logic clk, input logic rst, input logic [7:0] x, output logic [7:0] q);
  logic [7:0] acc;
  always_ff @(posedge clk) if (rst) acc <= 0; else acc <= acc + x;
  assign q = acc ^ x;
endmodule
module Buf(input logic clk, input logic rst, input logic [7:0] d, output logic [7:0] q);
  logic [7:0] r, s;
  always_ff @(posedge clk) if (rst) begin r <= 0; s <= 8'h7; end else begin r <= d; s <= s + r; end
  if (`WB) begin : g_wb
    assign q = r + s + d;
  end else begin : g_wt
    assign q = r ^ s;
  end
endmodule
module Cons(input logic clk, input logic rst, input logic [7:0] d, output logic [7:0] y);
  logic [7:0] r;
  always_ff @(posedge clk) if (rst) r <= 8'h5; else r <= r + d;
  assign y = r;
endmodule
module Top(input logic clk, input logic rst, input logic [7:0] x, output logic [7:0] y);
  logic [7:0] p, m;
  Prod pr(.clk, .rst, .x, .q(p));
  if (`HAS) begin : g_buf
    Buf b(.clk, .rst, .d(p), .q(m));
  end else begin : g_wire
    assign m = p + 8'd3;
  end
  Cons c(.clk, .rst, .d(m), .y);
endmodule
