// State snapshot (C10): register bits the compiler moves or removes, followed to the simulator.
// (1) A vector written by an always block per bit, and an unpacked array by one per element: the import makes a
//     register of each part (named after its part with --snapshot), not of the vector.
// (2) Bits the compiler finds constant without a constant reset: a pipeline without a reset whose first stage's flag
//     is 0 after the first edge and is ANDed into the next stages' bits (seq-reg-const-prop finds those constant
//     stage after stage; the model has them as constants, the design as register bits).
// (3) A register that only ever takes one constant, written under an enable with its reset value (canonicalize
//     removes it), and the low bits of a counter that only counts in fours (seq-reg-const-prop).
// (4) Bits without a reset that are only ever written 1 (`t`, written now and then): the compiler has them as 1 from
//     the start (their initial value is x: a value it may choose), the design as 0 until first written, unless its
//     run starts with them 1 (every run of the design that a snapshot is compared with: check's, --rehold's).
// (5) A register of a module flattened into Lane that only holds a constant once its input is tied (`u_h.h`, its
//     input a constant in Lane): the canonicalizer removes it when the design is made flat, after the import.
// N instances of Lane (default 3).
module Hold(input logic clk, input logic rst, input logic e, input logic [3:0] d, output logic [3:0] o);
  logic [3:0] h;
  always_ff @(posedge clk) if (rst) h <= 4'd9; else if (e) h <= d;
  assign o = h;
endmodule
module Lane(input logic clk, input logic rst, input logic [7:0] a, input logic [7:0] b, input logic en,
            output logic [7:0] q);
  logic [3:0] inv;
  for (genvar i = 0; i < 4; i++) begin : g_inv
    always_ff @(posedge clk) if (en) inv[i] <= a[i] ^ b[3 - i];
  end
  logic [7:0] w [0:2];
  for (genvar i = 0; i < 3; i++) begin : g_w
    always_ff @(posedge clk) if (rst) w[i] <= 8'(i + 1); else if (b[i]) w[i] <= w[i] + a;
  end
  typedef struct packed { logic f; logic [6:0] d; } s1_t;
  s1_t s1;
  logic [8:0] s2;
  logic [9:0] s3;
  logic never;
  assign never = 1'b0;
  always_ff @(posedge clk) begin
    s1 <= {never & a[7], a[6:0] ^ b[6:0]};
    s2 <= {s1.f & b[0], s1.f | s1.d[6], s1.d};
    s3 <= {s2[8] | b[2], s2[8], s2[7:0] + {7'd0, s1.f}};
  end
  logic [5:0] k;
  logic [7:0] cnt;
  always_ff @(posedge clk) begin
    if (rst) k <= 6'd37; else if (a[0]) k <= 6'd37;
    if (rst) cnt <= 8'd4; else if (b[7]) cnt <= cnt + 8'd4;
  end
  logic [3:0] t;
  always_ff @(posedge clk) if (a[7:4] == 4'h5 && b[7:6] == 2'b11) t <= {3'b101, b[0]};
  logic [3:0] hq;
  Hold u_h(.clk, .rst, .e(b[3]), .d(4'd9), .o(hq));
  assign q = {hq, 4'd0} ^ {inv, inv} ^ w[0] ^ w[1] ^ w[2] ^ s3[7:0] ^ {s3[9:8], k} ^ cnt ^ {4'd0, t};
endmodule
`ifndef N
`define N 3
`endif
module Top(input logic clk, input logic rst, input logic [7:0] x, input logic en, output logic [7:0] y);
  logic [7:0] c [0:`N];
  assign c[0] = x;
  for (genvar i = 0; i < `N; i++) begin : g_lane
    Lane u(.clk, .rst, .a(c[i]), .b(c[i] ^ 8'(i * 37)), .en(en ^ i[0]), .q(c[i+1]));
  end
  assign y = c[`N];
endmodule
