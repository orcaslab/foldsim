// A unit with three implementations of one interface (backends), picked at
// elaboration by BK (0, 1, 2), each a module of its own name, of another
// latency and another state: Mac (BK = 0) one stage and an accumulator; Mac_pipe
// (BK = 1) three stages, an accumulator and a stage register of its own;
// Mac_mem (BK = 2) two stages and a memory of eight entries written at a
// counter. The parent follows the backend's latency (a valid bit delayed by
// it, as a pipeline's issue logic does). Four instances of the unit, folded on
// one copy.
`ifndef BK
`define BK 0
`endif
module Mac(input logic clk, input logic rst, input logic [7:0] a, input logic [7:0] b,
           output logic [7:0] d);
  logic [7:0] acc;
  always_ff @(posedge clk) if (rst) acc <= 8'h1; else acc <= acc + a * b;
  assign d = acc;
endmodule
module Mac_pipe(input logic clk, input logic rst, input logic [7:0] a, input logic [7:0] b,
                output logic [7:0] d);
  logic [7:0] p1, p2, acc;
  always_ff @(posedge clk)
    if (rst) begin p1 <= 0; p2 <= 0; acc <= 8'h1; end
    else begin p1 <= a * b; p2 <= p1 + {a[3:0], b[3:0]}; acc <= acc ^ p2; end
  assign d = acc;
endmodule
module Mac_mem(input logic clk, input logic rst, input logic [7:0] a, input logic [7:0] b,
               output logic [7:0] d);
  logic [2:0] wptr;
  logic [3:0] cnt;
  logic [7:0] hist [8];
  logic [7:0] r;
  always_ff @(posedge clk)
    if (rst) begin wptr <= 0; cnt <= 0; end
    else begin wptr <= wptr + 3'd1; if (cnt != 4'd8) cnt <= cnt + 4'd1; end
  always_ff @(posedge clk) if (!rst) hist[wptr] <= a + b;
  always_ff @(posedge clk) if (rst) r <= 8'h2; else r <= r + (cnt > 4'd2 ? hist[3'(wptr - 3'd2)] : a);
  assign d = r;
endmodule
// An input more (BK = 3): the other backends are given it, unread (foldsim-pad-inputs).
module Mac_bad(input logic clk, input logic rst, input logic [7:0] a, input logic [7:0] b,
               input logic c, output logic [7:0] d);
  logic [7:0] acc;
  always_ff @(posedge clk) if (rst) acc <= 0; else acc <= acc + (c ? a : b);
  assign d = acc;
endmodule
// An output more (BK = 4): not the interface, refused as a backend of Mac.
module Mac_out(input logic clk, input logic rst, input logic [7:0] a, input logic [7:0] b,
               output logic [7:0] d, output logic e);
  logic [7:0] acc;
  always_ff @(posedge clk) if (rst) acc <= 0; else acc <= acc - a + b;
  assign d = acc;
  assign e = ^acc;
endmodule
module Top(input logic clk, input logic rst, input logic [7:0] x, output logic [7:0] y);
  localparam int LAT = `BK == 0 || `BK >= 3 ? 1 : `BK == 1 ? 3 : 2;
  logic [7:0] d [4];
  logic [LAT-1:0] v;
  always_ff @(posedge clk) if (rst) v <= '0; else v <= {v[LAT-2 >= 0 ? LAT-2 : 0:0], x[0]};
  for (genvar i = 0; i < 4; i++) begin : g
    if (`BK == 0) begin : b
      Mac u(.clk, .rst, .a(x + 8'(i * 3)), .b(x ^ 8'(i)), .d(d[i]));
    end else if (`BK == 1) begin : b
      Mac_pipe u(.clk, .rst, .a(x + 8'(i * 3)), .b(x ^ 8'(i)), .d(d[i]));
    end else if (`BK == 4) begin : b
      Mac_out u(.clk, .rst, .a(x + 8'(i * 3)), .b(x ^ 8'(i)), .d(d[i]), .e());
    end else if (`BK == 3) begin : b
      Mac_bad u(.clk, .rst, .a(x + 8'(i * 3)), .b(x ^ 8'(i)), .c(x[i]), .d(d[i]));
    end else begin : b
      Mac_mem u(.clk, .rst, .a(x + 8'(i * 3)), .b(x ^ 8'(i)), .d(d[i]));
    end
  end
  always_ff @(posedge clk)
    if (rst) y <= 0; else y <= (d[0] ^ d[1]) + (d[2] ^ d[3]) + (v[LAT-1] ? 8'h55 : 8'h0);
endmodule
