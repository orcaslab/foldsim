// discover-glue.test's design: what discovery counts and where it does not cut.
//  - Cache holds two Banks (a shared class: two instances) and the logic that
//    spreads requests over them and gathers their responses (its in_ready
//    follows in_addr through the banks' ready in the same cycle). Cut, its
//    unit would be that logic alone, in series with the banks; it is glue
//    around the banks' instances and stays in the top's unit.
//  - Unit is a functional unit with registered outputs: cut by cost.
//  - Gen's generate if takes its small branch (BIG = 0): the large branch,
//    which slang keeps unelaborated, adds nothing to its size.
module Bank #(parameter int N = 1024) (
  input  logic        clk,
  input  logic        reset,
  input  logic        req_valid,
  input  logic [31:0] req_data,
  output logic        req_ready,
  output logic        rsp_valid,
  output logic [31:0] rsp_data
);
  logic        busy;
  logic [31:0] h;
  assign req_ready = !busy;
  always_ff @(posedge clk) begin
    if (reset) begin
      busy <= 1'b0;
      rsp_valid <= 1'b0;
    end else begin
      rsp_valid <= req_valid && !busy;
      busy <= req_valid && !busy;
      if (req_valid && !busy) begin
        h = req_data;
        for (int i = 0; i < N; ++i) h = (h << 3) ^ (h >> 5) ^ 32'(i);
        rsp_data <= h;
      end
    end
  end
endmodule

module Gen #(parameter bit BIG = 0, parameter int N = 256) (
  input  logic        clk,
  input  logic [31:0] d,
  output logic [31:0] q
);
  if (BIG) begin : g_big
    always_ff @(posedge clk) begin
      logic [31:0] h;
      h = d;
      for (int i = 0; i < 64 * N; ++i) h = (h ^ (h << 7)) + 32'(i);
      q <= h;
    end
  end else begin : g_small
    always_ff @(posedge clk) begin
      logic [31:0] h;
      h = d;
      for (int i = 0; i < N; ++i) h = (h ^ (h << 7)) + 32'(i);
      q <= h;
    end
  end
endmodule

module Cache #(parameter int N = 1024) (
  input  logic        clk,
  input  logic        reset,
  input  logic        in_valid,
  input  logic [31:0] in_addr,
  output logic        in_ready,
  output logic        out_valid,
  output logic [31:0] out_data,
  output logic [31:0] stat
);
  logic        ready0, ready1, valid0, valid1;
  logic [31:0] data0, data1;
  wire         sel = in_addr[0];
  Bank #(.N(N)) bank0 (.clk, .reset, .req_valid(in_valid && !sel), .req_data(in_addr), .req_ready(ready0),
                       .rsp_valid(valid0), .rsp_data(data0));
  Bank #(.N(N)) bank1 (.clk, .reset, .req_valid(in_valid && sel), .req_data(in_addr), .req_ready(ready1),
                       .rsp_valid(valid1), .rsp_data(data1));
  assign in_ready  = sel ? ready1 : ready0;
  assign out_valid = valid0 || valid1;
  assign out_data  = valid0 ? data0 : data1;
  // the glue's own state: a statistic over the requests
  always_ff @(posedge clk) begin
    logic [31:0] h;
    if (reset) stat <= 0;
    else if (in_valid && in_ready) begin
      h = stat ^ in_addr;
      for (int i = 0; i < 2 * N; ++i) h = (h + (h >> 2)) ^ 32'(i * 3);
      stat <= h;
    end
  end
endmodule

module Unit #(parameter int N = 1024) (
  input  logic        clk,
  input  logic        reset,
  input  logic        valid,
  input  logic [31:0] a,
  output logic        done,
  output logic [31:0] y
);
  always_ff @(posedge clk) begin
    logic [31:0] acc;
    done <= reset ? 1'b0 : valid;
    if (valid) begin
      acc = a;
      for (int i = 0; i < N; ++i) acc = (acc ^ (a >> (i & 31))) + (acc << 1) + 32'(i);
      y <= acc;
    end
  end
endmodule

module GlueTop (
  input  logic        clk,
  input  logic        reset,
  input  logic        in_valid,
  input  logic [31:0] in_addr,
  output logic        in_ready,
  output logic        out_valid,
  output logic [31:0] out_data,
  output logic [31:0] stat,
  output logic        unit_done,
  output logic [31:0] unit_y,
  output logic [31:0] gen_q,
  output logic [31:0] top_q
);
  always_ff @(posedge clk) begin  // the top's own logic
    logic [31:0] h;
    h = in_addr;
    for (int i = 0; i < 2048; ++i) h = (h - (h << 3)) ^ 32'(i * 5);
    top_q <= h;
  end
  Cache cache (.clk, .reset, .in_valid, .in_addr, .in_ready, .out_valid, .out_data, .stat);
  Unit unit (.clk, .reset, .valid(in_valid), .a(in_addr), .done(unit_done), .y(unit_y));
  Gen gen (.clk, .d(in_addr), .q(gen_q));
endmodule
