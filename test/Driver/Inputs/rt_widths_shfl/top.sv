// Vortex's warp shuffle (VX_alu_int.sv, generate block g_shfl, verbatim
// between the markers) over NUM_LANES = `N lanes, behind ports of MAXL
// lanes (lanes at and above N pass a through), its result registered.
`ifndef N
`define N 8
`endif
`ifndef MAXL
`define MAXL 32
`endif
module Unit(input logic clk, input logic [1:0] op, input logic [`MAXL-1:0] tm,
            input logic [`MAXL-1:0][31:0] a, input logic [`MAXL-1:0][31:0] b,
            output logic [`MAXL-1:0][31:0] q);
    localparam NUM_LANES = `N;
    localparam LANE_BITS = $clog2(NUM_LANES);
    localparam INST_SHFL_UP = 2'b00, INST_SHFL_DOWN = 2'b01, INST_SHFL_BFLY = 2'b10;
    wire [NUM_LANES-1:0][32-1:0] alu_in1 = a[NUM_LANES-1:0];
    wire [NUM_LANES-1:0][32-1:0] alu_in2 = b[NUM_LANES-1:0];
    wire [1:0] alu_op = op;
    wire [NUM_LANES-1:0] tmask = tm[NUM_LANES-1:0];
    wire [NUM_LANES-1:0][32-1:0] shfl_result;
    // ---- VX_alu_int.sv g_shfl (tmask for execute_if.data.header.tmask) ----
    if (NUM_LANES > 1) begin : g_shfl
        for (genvar i = 0; i < NUM_LANES; ++i) begin : g_i
            wire [LANE_BITS-1:0] bval = alu_in2[i][0 +: LANE_BITS];
            wire [LANE_BITS-1:0] cval = alu_in2[i][6 +: LANE_BITS];
            wire [LANE_BITS-1:0] mask = alu_in2[i][12 +: LANE_BITS];
            wire [LANE_BITS-1:0] minLane = (LANE_BITS'(i) & mask);
            wire [LANE_BITS-1:0] maxLane = minLane | (cval & ~(mask));
            wire [LANE_BITS:0]   lane_up   = LANE_BITS'(i) - bval;
            wire [LANE_BITS:0]   lane_down = LANE_BITS'(i) + bval;
            wire [LANE_BITS-1:0] lane_bfly = LANE_BITS'(i) ^ bval;
            wire [LANE_BITS-1:0] lane_idx  = minLane | (bval & ~mask);
            reg [LANE_BITS-1:0] lane;
            reg in_bounds;
            always @(*) begin
                case (alu_op[1:0])
                    INST_SHFL_UP: begin
                        lane      = lane_up[LANE_BITS-1:0];
                        in_bounds = ($signed(lane_up) >= $signed({1'b0, minLane}));
                    end
                    INST_SHFL_DOWN: begin
                        lane      = lane_down[LANE_BITS-1:0];
                        in_bounds = (lane_down <= {1'b0, maxLane});
                    end
                    INST_SHFL_BFLY: begin
                        lane      = lane_bfly;
                        in_bounds = (lane_bfly <= maxLane);
                    end
                    default: begin
                        lane      = lane_idx;
                        in_bounds = (lane_idx <= maxLane);
                    end
                endcase
            end
            wire take_lane = in_bounds && tmask[lane];
            assign shfl_result[i] = take_lane ? alu_in1[lane] : alu_in1[i];
        end
    end else begin : g_shfl_0
        assign shfl_result[0] = alu_in1[0];
    end
    // ---- end of g_shfl ----
    // (Lanes at and above N pass their input through: nothing outside
    // follows N.)
    always_ff @(posedge clk)
        for (int i = 0; i < `MAXL; i++)
            q[i] <= i < NUM_LANES ? shfl_result[i] : a[i];
endmodule
// Top: 16 bits in and out (tb_param.sv): the lane words are shift registers
// fed from the input, the result folded to 16 bits; two units in a row.
module Top(input logic clk, input logic [15:0] x, output logic [15:0] y);
  logic [`MAXL-1:0][31:0] a, b;
  logic [`MAXL-1:0] tm;
  always_ff @(posedge clk) if (x[15]) begin
    a <= '0; b <= '0; tm <= '0;
  end else begin
    a <= {a[`MAXL-2:0], {x, x ^ 16'h5a5a}};
    b <= {b[`MAXL-2:0], {b[`MAXL-1][15:0], x[15:0] ^ {x[7:0], x[15:8]}}};
    tm <= {tm[`MAXL-2:0], x[3] ^ tm[`MAXL-1]};
  end
  logic [`MAXL-1:0][31:0] q0, q1;
  Unit u0(.clk, .op(x[1:0]), .tm, .a, .b, .q(q0));
  Unit u1(.clk, .op(x[5:4]), .tm(~tm), .a(q0), .b(a ^ b), .q(q1));
  logic [31:0] f;
  always_comb begin
    f = '0;
    for (int i = 0; i < `MAXL; i++) f ^= q1[i] ^ (q0[i] << (i % 7));
  end
  assign y = f[31:16] ^ f[15:0];
endmodule
