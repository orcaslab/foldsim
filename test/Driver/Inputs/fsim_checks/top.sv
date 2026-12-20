// fsim-checks.test: prints and immediate assertions of clocked procedures,
// evaluated by fsim as Verilator evaluates them. Chk is a class of two
// instances (a parameter only its messages read: the import's dedup merges
// them); Top counts cycles. No two procedures print in one cycle (their order
// in a cycle is the simulator's).
`define ASSERT(cond, msg) assert(cond) else $error msg
`define RUNTIME_ASSERT(cond, msg) \
    always @(posedge clk) begin   \
        if (!reset) begin         \
            `ASSERT(cond, msg);   \
        end                       \
    end

module Chk #(parameter int ID = 0) (
  input  logic        clk,
  input  logic        reset,
  input  logic [7:0]  cnt,
  input  logic [69:0] wide,
  input  logic [7:0]  stop_at,
  output logic [7:0]  q
);
  always_ff @(posedge clk) begin
    if (reset) q <= 8'(ID);
    else q <= q + cnt;
  end
  always @(posedge clk) begin
    if (!reset && cnt[2:0] == 3'(ID + 3)) begin
      $display("chk%0d cnt=%0d q=%h b=%b d=%d s=%0d c=%c", ID, cnt, q, cnt[3:0], cnt, $signed(q), 8'h41 + cnt[4:0]);
      $write("wide=%h dec=%0d\n", wide, wide);
    end
    if (!reset && cnt == 8'd22 + 8'(ID))
      $warning("chk%0d warns at %0d", ID, cnt);
  end
  // initial: a parameter check that holds, and one that fails in u1 (with
  // INIT_FAIL), as Vortex's STATIC_ASSERT
  initial if (!(ID < 2)) begin $error("ID %0d out of range", ID); end
`ifdef INIT_FAIL
  initial if (!(ID < 1)) begin $error("chk%0d: ID %0d is not 0", ID, ID); end
`endif
  // a check that holds: never fires
  `RUNTIME_ASSERT(q != 8'hEE || cnt != 8'hEE, ("never %0d", q))
  // the run's end: an $error in an assertion's else, the cycle stop_at says
  // (u0's; u1's a cycle later)
  `RUNTIME_ASSERT(cnt != stop_at + 8'(ID), ("chk%0d: cnt reached %0d (q=%h)", ID, cnt, q))
endmodule

// Two instances of one module: an initial print runs once per instance.
module Leaf #(parameter int W = 3) (input logic clk);
  initial $display("leaf of width %0d", W);
endmodule

module Top (
  input  logic       clk,
  input  logic       reset,
  input  logic [7:0] stop_at,
  input  logic [7:0] bare_at,
  output logic [7:0] q0,
  output logic [7:0] q1
);
  logic [7:0] cnt;
  logic [69:0] wide;
  always_ff @(posedge clk) begin
    if (reset) begin
      cnt <= 0;
      wide <= 70'h2a_0123_4567_89ab_cdef;
    end else begin
      cnt <= cnt + 1;
      wide <= {wide[68:0], wide[69]};
    end
  end
  // an immediate assert without an action: Verilator's own message
  always @(posedge clk) if (!reset) assert (cnt != bare_at);
  Leaf l0 (.clk);
  Leaf l1 (.clk);
  Chk #(.ID(0)) u0 (.clk, .reset, .cnt, .wide, .stop_at, .q(q0));
  Chk #(.ID(1)) u1 (.clk, .reset, .cnt, .wide, .stop_at, .q(q1));
endmodule
