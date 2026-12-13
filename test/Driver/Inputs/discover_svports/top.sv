// discover-sv-ports.test: Unit drives an interface signal it also reads
// (b.ready), which the import lowers to an output b_ready and an input
// b_ready_in, the read-back its parent ties to it. As written, Unit has three
// inputs (clk, b.valid, b.data) and three outputs (b.ready, so, q).
typedef struct packed { logic [3:0] x; logic [3:0] y; } pair_t;

interface bus_if;
  logic       valid;
  logic [7:0] data;
  logic       ready;
endinterface

module Unit (
  input  logic       clk,
  bus_if             b,
  output pair_t      so,
  output logic [7:0] q
);
  assign b.ready = b.valid & q[0];
  always_ff @(posedge clk) q <= q + b.data + {7'b0, b.ready};
  always_ff @(posedge clk) so.x <= b.data[3:0];
  always_comb so.y = q[3:0];
endmodule

module Top (
  input  logic       clk,
  input  logic       v,
  input  logic [7:0] d,
  output logic [7:0] q0,
  output logic [7:0] q1,
  output logic       r,
  output pair_t      s0
);
  bus_if b0 (), b1 ();
  assign b0.valid = v;
  assign b0.data = d;
  assign b1.valid = b0.ready;
  assign b1.data = q0;
  Unit u0 (.clk(clk), .b(b0), .so(s0), .q(q0));
  Unit u1 (.clk(clk), .b(b1), .so(), .q(q1));
  assign r = b1.ready;
endmodule
