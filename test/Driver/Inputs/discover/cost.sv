// discover-cost.test's design: where the split classes fall, by cost
// (foldsim --discover, the default policy) and by even cuts
// (--discover-split-policy even). Every module has state; the sizes come from lane loops.
//  - Core holds three functional units and little glue of its own: Front
//    (its ready output depends on its input ready in the same cycle: a Mealy
//    output, Core's too), Alu and Mul (registered outputs). Cut most evenly, Core itself
//    is the cut (a container: its glue becomes a unit of its own, between its
//    units); by cost, the units are, and Core's glue stays with the top.
//  - Reg and Pass, side by side, the same size: one has to go. Pass's outputs
//    follow its inputs in the same cycle (each cycle its unit would be
//    evaluated again to settle them); Reg's are registered. By cost, Reg.
module Alu #(parameter int N = 1024) (
  input  logic        clk,
  input  logic        reset,
  input  logic        valid,
  input  logic [31:0] a,
  input  logic [31:0] b,
  output logic        done,
  output logic [31:0] y
);
  logic [31:0] acc;
  always_ff @(posedge clk) begin
    done <= reset ? 1'b0 : valid;
    if (valid) begin
      acc = a;
      for (int i = 0; i < N; ++i) acc = (acc ^ (b >> i)) + (acc << 1) + 32'(i);
      y <= acc;
    end
  end
endmodule

module Mul #(parameter int N = 1024) (
  input  logic        clk,
  input  logic        reset,
  input  logic        valid,
  input  logic [31:0] a,
  input  logic [31:0] b,
  output logic        done,
  output logic [31:0] y
);
  logic [31:0] p;
  always_ff @(posedge clk) begin
    done <= reset ? 1'b0 : valid;
    if (valid) begin
      p = 0;
      // (Every trip real logic: a loop over b's bits past 32 would fold to
      // nothing in the import, whose size is what the backend compiles.)
      for (int i = 0; i < N; ++i) p = (p ^ (a >> (i % 32))) + (b << (i % 7)) + 32'(i);
      y <= p;
    end
  end
endmodule

module Front #(parameter int N = 1024) (
  input  logic        clk,
  input  logic        reset,
  input  logic        in_valid,
  input  logic [31:0] in_data,
  output logic        in_ready,
  output logic        out_valid,
  output logic [31:0] out_a,
  output logic [31:0] out_b,
  input  logic        out_ready
);
  logic        full;
  logic [31:0] h;
  assign in_ready  = !full || out_ready;  // Mealy: out_ready to in_ready
  assign out_valid = full;
  always_ff @(posedge clk) begin
    if (reset) full <= 1'b0;
    else if (in_valid && in_ready) begin
      full <= 1'b1;
      h = in_data;
      for (int i = 0; i < N; ++i) h = (h << 5) ^ (h >> 3) ^ 32'(i * 7);
      out_a <= h;
      out_b <= in_data;
    end else if (out_ready) full <= 1'b0;
  end
endmodule

module Core (
  input  logic        clk,
  input  logic        reset,
  input  logic        in_valid,
  input  logic [31:0] in_data,
  output logic        in_ready,
  output logic        out_valid,
  output logic [31:0] out_data,
  input  logic        out_ready
);
  logic fv, ad, md;
  logic [31:0] fa, fb, ay, my;
  Front front (.clk(clk), .reset(reset), .in_valid(in_valid), .in_data(in_data), .in_ready(in_ready),
               .out_valid(fv), .out_a(fa), .out_b(fb), .out_ready(out_ready));
  Alu alu (.clk(clk), .reset(reset), .valid(fv && fa[0]), .a(fa), .b(fb), .done(ad), .y(ay));
  Mul mul (.clk(clk), .reset(reset), .valid(fv && !fa[0]), .a(fa), .b(fb), .done(md), .y(my));
  always_ff @(posedge clk) begin
    out_valid <= reset ? 1'b0 : ad || md;
    out_data  <= ad ? ay : my;
  end
endmodule

module Reg #(parameter int N = 1536) (
  input  logic        clk,
  input  logic [31:0] in,
  output logic [31:0] out
);
  always_ff @(posedge clk) begin
    logic [31:0] v;
    v = in;
    for (int i = 0; i < N; ++i) v = (v + 32'(i)) ^ (v >> 2);
    out <= v;
  end
endmodule

module Pass #(parameter int N = 1536) (
  input  logic        clk,
  input  logic [31:0] in,
  output logic [31:0] out
);
  logic [31:0] r;
  always_ff @(posedge clk) begin
    logic [31:0] v;
    v = in;
    for (int i = 0; i < N; ++i) v = (v + 32'(i)) ^ (v >> 2);
    r <= v;
  end
  assign out = r ^ in;  // Mealy: in to out
endmodule

module CostTop (
  input  logic        clk,
  input  logic        reset,
  input  logic        in_valid,
  input  logic [31:0] in_data,
  output logic        in_ready,
  output logic        out_valid,
  output logic [31:0] out_data,
  output logic [31:0] reg_out,
  output logic [31:0] pass_out,
  input  logic        out_ready
);
  Core core (.clk(clk), .reset(reset), .in_valid(in_valid), .in_data(in_data), .in_ready(in_ready),
             .out_valid(out_valid), .out_data(out_data), .out_ready(out_ready));
  Reg  reg_u  (.clk(clk), .in(in_data ^ 32'h1234), .out(reg_out));
  Pass pass_u (.clk(clk), .in(in_data + 32'h77), .out(pass_out));
endmodule
