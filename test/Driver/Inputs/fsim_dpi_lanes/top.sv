// fsim-dpi-lanes.test's design: a class (Lanes) whose ports are packed arrays
// of two 64-bit lanes, read lane by lane (slices) by DPI calls in two
// processes. Each process is a region of its own in the class's IR, and the
// printer numbers sibling regions alike, so without unique value names a slice
// of c in the first process shares its name with a slice of b in the second.
module Lanes (
  input  logic             clk,
  input  logic [1:0][63:0] a,
  input  logic [1:0][63:0] b,
  input  logic [1:0][63:0] c,
  output logic [1:0][63:0] p,
  output logic [1:0][63:0] q
);
  import "DPI-C" function void fsim_dpi_fma(input longint a, input longint b, input longint c, output longint r);
  logic [1:0][63:0] x, y;
  always @(*) begin
    for (int i = 0; i < 2; i++) fsim_dpi_fma(a[i], b[i], c[i], x[i]);
  end
  always @(*) begin
    for (int i = 0; i < 2; i++) fsim_dpi_fma(b[i], a[i], b[i], y[i]);
  end
  always_ff @(posedge clk) begin
    p <= x;
    q <= y;
  end
endmodule

module Top (
  input  logic        clk,
  input  logic        reset,
  input  logic [63:0] s,
  output logic [63:0] p0,
  output logic [63:0] p1,
  output logic [63:0] q0,
  output logic [63:0] q1
);
  logic [1:0][63:0] a, b, c, p, q;
  always_ff @(posedge clk) begin
    if (reset) begin
      a <= '0; b <= '0; c <= '0;
    end else begin
      a <= {a[0], s};
      b <= {b[0], a[1] ^ 64'h9e3779b97f4a7c15};
      c <= {c[0], b[1] + 64'd12345};
    end
  end
  Lanes lanes (.clk(clk), .a(a), .b(b), .c(c), .p(p), .q(q));
  assign p0 = p[0];
  assign p1 = p[1];
  assign q0 = q[0];
  assign q1 = q[1];
endmodule
