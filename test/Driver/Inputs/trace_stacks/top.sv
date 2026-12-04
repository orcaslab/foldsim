// Leaves in a chain, each a small call machine whose program counter walks a fixed RISC-V program (the ELF
// written by Driver/Inputs/profile/trace_stacks_elf.py): main calls f and g, f calls g, g calls itself up to a
// depth of 4, each call by a jal that links ra and each return by jalr x0, 0(ra). The branches before each call
// follow the data on the chain, so every instance takes its own path. A trace record `ex` (foldsim_kind = "trace")
// carries the pc of every instruction the leaf executes (none in a held cycle, none under reset). The target reads
// none of it.
`ifndef N
`define N 5
`endif
module Leaf(input logic clk, input logic rst, input logic [7:0] seed, input logic [7:0] d,
            output logic [7:0] q);
  logic [31:0] pc, rs0, rs1, rs2, rs3, top;
  logic [2:0] dep;
  logic hold, call;
  logic [31:0] ret, to;
  assign hold = d[7] & d[6];
  always_comb begin
    case (dep)
      3'd1: top = rs0;
      3'd2: top = rs1;
      3'd3: top = rs2;
      default: top = rs3;
    endcase
    call = 1'b0; ret = pc + 32'd4; to = pc + 32'd4;
    case (pc)
      32'h1004: to = (d[1] ^ seed[0]) ? 32'h100c : 32'h1008;
      32'h1008: begin call = 1'b1; to = 32'h1018; end
      32'h100c: to = d[2] ? 32'h1014 : 32'h1010;
      32'h1010: begin call = 1'b1; to = 32'h1028; end
      32'h1014: to = 32'h1000;
      32'h101c: to = d[3] ? 32'h1024 : 32'h1020;
      32'h1020: begin call = 1'b1; to = 32'h1028; end
      32'h1024: to = top;
      32'h102c: to = (d[4] | dep == 3'd4) ? 32'h1034 : 32'h1030;
      32'h1030: begin call = 1'b1; to = 32'h1028; end
      32'h1034: to = top;
      default: ;
    endcase
  end
  always_ff @(posedge clk) begin
    if (rst) begin
      pc <= 32'h1000; dep <= 3'd0;
    end else if (!hold) begin
      pc <= to;
      if (call) begin
        dep <= dep + 3'd1;
        case (dep)
          3'd0: rs0 <= ret;
          3'd1: rs1 <= ret;
          3'd2: rs2 <= ret;
          default: rs3 <= ret;
        endcase
      end else if (pc == 32'h1024 || pc == 32'h1034) dep <= dep - 3'd1;
    end
  end
  assign q = d + pc[7:0] + seed;
  (* foldsim_event = "ex", foldsim_kind = "trace" *) logic ex_v;
  assign ex_v = ~rst & ~hold;
  (* foldsim_event = "pc", foldsim_kind = "field:ex" *) logic [31:0] ex_pc;
  assign ex_pc = pc;
endmodule
module Top(input logic clk, input logic rst, input logic [7:0] x, output logic [7:0] y);
  logic [7:0] link [`N + 1];
  assign link[0] = x;
  for (genvar i = 0; i < `N; i++) begin : g
    Leaf l(.clk, .rst, .seed(8'(3 * i + 1)), .d(link[i]), .q(link[i + 1]));
  end
  logic [7:0] last;
  always_ff @(posedge clk) last <= rst ? 8'd0 : link[`N];
  assign y = last;
endmodule
