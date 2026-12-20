// fsim's synthetic design (fsim.test): every kind of top port a harness
// meets (unpacked arrays of either range direction, narrow and wide elements,
// wide scalars), combinational paths from the top's inputs to its outputs
// through a chain of instances of one class, and a DPI call.
import "DPI-C" function void fsim_test_mix(input int a, input int b, output int r);

module Stage #(parameter W = 8) (
  input  logic         clk,
  input  logic         reset,
  input  logic [W-1:0] in,
  input  logic         in_valid,
  output logic [W-1:0] acc,
  output logic         acc_valid,
  output logic [W-1:0] pass
);
  logic [W-1:0] r;
  logic v;
  always_ff @(posedge clk) begin
    if (reset) begin
      r <= '0;
      v <= 1'b0;
    end else begin
      if (in_valid) r <= r + in;
      v <= in_valid;
    end
  end
  assign acc = r;
  assign acc_valid = v;
  assign pass = in ^ r;  // Mealy: the next stage's input in the same cycle
endmodule

module Top (
  input  logic        clk,
  input  logic        reset,
  input  logic [7:0]  a [4],
  input  logic        vld [3:0],
  input  logic [2:0]  sel [0:2],
  input  logic [69:0] wide_in,
  input  logic        req,
  output logic [7:0]  q [4],
  output logic [7:0]  m [3:0],
  output logic [2:0]  sel_o [0:2],
  output logic [69:0] wide_out,
  output logic [31:0] cnt,
  output logic [31:0] mix,
  output logic        ack,
  output logic [7:0]  chain
);
  logic [7:0] link [5];
  assign link[0] = a[0];
  for (genvar i = 0; i < 4; ++i) begin : g_stage
    logic [7:0] acc;
    logic       acc_valid;
    Stage #(.W(8)) stage (
      .clk(clk), .reset(reset), .in(link[i]), .in_valid(vld[i]),
      .acc(acc), .acc_valid(acc_valid), .pass(link[i+1]));
    always_ff @(posedge clk) q[i] <= reset ? 8'(i) : acc + a[i] + 8'(acc_valid);
    assign m[i] = a[i] ^ 8'(i * 16 + 1) ^ acc;
  end
  assign chain = link[4];
  for (genvar i = 0; i < 3; ++i) begin : g_sel
    assign sel_o[i] = sel[i] + 3'(vld[i]) + 3'(i);
  end
  // a DPI call as the RTL makes them: combinational, its result registered
  int mixed;
  always @(*) begin
    fsim_test_mix(mix, cnt, mixed);
  end
  always_ff @(posedge clk) begin
    if (reset) begin
      cnt <= '0;
      wide_out <= '0;
      mix <= 32'h1234;
    end else begin
      cnt <= cnt + 32'(req);
      wide_out <= {wide_out[68:0], wide_out[69]} ^ wide_in;
      mix <= mixed;
    end
  end
  assign ack = req & cnt[0];  // Mealy, read by the harness to drive req
endmodule
