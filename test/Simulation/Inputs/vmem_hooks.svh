// vmem_hooks.svh: the virtual memories of a static simulator (foldsim_sim.vh's FOLDSIM_VMEM_<k>_*: page words or
// rows kept off chip, --storage <model>:pages=hbm, --state-in-ram-pp rows in HBM), for a bench with VM defined,
// each served as tb_pages.sv serves its: `vmem_bytes_model`, each instance's rows zero at start, a read answered
// +lo=<n> to +hi=<n> host cycles after it is issued with the row as of its issue (writes in request order, by
// byte mask; a read and a write of a row in one host cycle read the old row), `free` low on +full=<percent> of
// the host cycles. PROTOCOL (and the run fails) for a read of an instance whose read is outstanding, or a write
// of one. Every virtual memory foldsim_sim.vh names is served (a port left undriven would only hang the run).
// In the bench: `VMEM_DECL in the module (needs `clk`, `rst`, `cyc`), `VMEM_PORTS in `dut`'s port list,
// `VMEM_OK(ok) before the verdict.
`ifdef VM
`include "foldsim_sim.vh"

module vmem_bytes_model #(parameter IW = 2, AW = 1, DW = 8, MW = 1) (
    input logic clk, rst,
    input int cyc, lo, hi, full,
    output logic rsp_valid, output logic [IW-1:0] rsp_inst, output logic [DW-1:0] rsp_data,
    output logic [15:0] free,
    input logic rd_valid, input logic [IW-1:0] rd_inst, input logic [AW-1:0] rd_row,
    input logic wr_valid, input logic [IW-1:0] wr_inst, input logic [AW-1:0] wr_row,
    input logic [DW-1:0] wr_data, input logic [MW-1:0] wr_mask,
    output bit ok);
  localparam INSTS = 1 << IW, ROWS = 1 << AW, G = DW / MW;
  logic [DW-1:0] mem [INSTS][ROWS];
  bit outstanding [INSTS];
  int due [INSTS];
  logic [DW-1:0] data [INSTS];
  initial begin
    ok = 1;
    for (int i = 0; i < INSTS; i++) begin
      outstanding[i] = 0;
      for (int r = 0; r < ROWS; r++) mem[i][r] = '0;
    end
  end
  always @(negedge clk) begin
    free = ($urandom % 100 >= full) ? 16'd64 : 16'd0;
    rsp_valid = 0;
    for (int i = 0; i < INSTS; i++)
      if (!rsp_valid && outstanding[i] && cyc >= due[i]) begin
        rsp_valid = 1; rsp_inst = IW'(i); rsp_data = data[i];
      end
  end
  always @(posedge clk) if (!rst) begin
    if (rsp_valid) outstanding[rsp_inst] = 0;
    if (wr_valid && outstanding[wr_inst]) begin
      if (ok) $display("PROTOCOL: write of instance %0d, whose read is outstanding, at host cycle %0d", wr_inst, cyc);
      ok = 0;
    end
    if (rd_valid) begin
      if (outstanding[rd_inst]) begin
        if (ok) $display("PROTOCOL: read of instance %0d at host cycle %0d", rd_inst, cyc);
        ok = 0;
      end
      outstanding[rd_inst] = 1;
      due[rd_inst] = cyc + lo + int'($urandom % (hi - lo + 1));
      data[rd_inst] = mem[rd_inst][rd_row];
    end
    if (wr_valid)
      for (int k = 0; k < MW; k++)
        if (wr_mask[k]) mem[wr_inst][wr_row][k*G +: G] = wr_data[k*G +: G];
  end
endmodule

`define VMEM_ONE(k) \
  logic vm``k``_rsp_valid, vm``k``_rd_valid, vm``k``_wr_valid; \
  logic [`FOLDSIM_VMEM_``k``_IW-1:0] vm``k``_rsp_inst, vm``k``_rd_inst, vm``k``_wr_inst; \
  logic [`FOLDSIM_VMEM_``k``_DW-1:0] vm``k``_rsp_data, vm``k``_wr_data; \
  logic [`FOLDSIM_VMEM_``k``_AW-1:0] vm``k``_rd_row, vm``k``_wr_row; \
  logic [`FOLDSIM_VMEM_``k``_MW-1:0] vm``k``_wr_mask; \
  logic [15:0] vm``k``_free; \
  bit vm``k``_ok; \
  vmem_bytes_model #(.IW(`FOLDSIM_VMEM_``k``_IW), .AW(`FOLDSIM_VMEM_``k``_AW), \
                     .DW(`FOLDSIM_VMEM_``k``_DW), .MW(`FOLDSIM_VMEM_``k``_MW)) vmodel``k``( \
    .clk, .rst, .cyc, .lo(vm_lo), .hi(vm_hi), .full(vm_full), .rsp_valid(vm``k``_rsp_valid), \
    .rsp_inst(vm``k``_rsp_inst), .rsp_data(vm``k``_rsp_data), .free(vm``k``_free), \
    .rd_valid(vm``k``_rd_valid), .rd_inst(vm``k``_rd_inst), .rd_row(vm``k``_rd_row), \
    .wr_valid(vm``k``_wr_valid), .wr_inst(vm``k``_wr_inst), .wr_row(vm``k``_wr_row), \
    .wr_data(vm``k``_wr_data), .wr_mask(vm``k``_wr_mask), .ok(vm``k``_ok));
`define VMEM_PORT(k) \
    .vm``k``_rsp_valid(vm``k``_rsp_valid), .vm``k``_rsp_inst(vm``k``_rsp_inst), \
    .vm``k``_rsp_data(vm``k``_rsp_data), .vm``k``_free(vm``k``_free), \
    .vm``k``_rd_valid(vm``k``_rd_valid), .vm``k``_rd_inst(vm``k``_rd_inst), .vm``k``_rd_row(vm``k``_rd_row), \
    .vm``k``_wr_valid(vm``k``_wr_valid), .vm``k``_wr_inst(vm``k``_wr_inst), .vm``k``_wr_row(vm``k``_wr_row), \
    .vm``k``_wr_data(vm``k``_wr_data), .vm``k``_wr_mask(vm``k``_wr_mask),

`ifdef FOLDSIM_VMEM_0_IW
`define VMEM_D0 `VMEM_ONE(0)
`define VMEM_P0 `VMEM_PORT(0)
`define VMEM_K0 & vm0_ok
`else
`define VMEM_D0
`define VMEM_P0
`define VMEM_K0
`endif
`ifdef FOLDSIM_VMEM_1_IW
`define VMEM_D1 `VMEM_ONE(1)
`define VMEM_P1 `VMEM_PORT(1)
`define VMEM_K1 & vm1_ok
`else
`define VMEM_D1
`define VMEM_P1
`define VMEM_K1
`endif
`ifdef FOLDSIM_VMEM_2_IW
`define VMEM_D2 `VMEM_ONE(2)
`define VMEM_P2 `VMEM_PORT(2)
`define VMEM_K2 & vm2_ok
`else
`define VMEM_D2
`define VMEM_P2
`define VMEM_K2
`endif
`ifdef FOLDSIM_VMEM_3_IW
`define VMEM_D3 `VMEM_ONE(3)
`define VMEM_P3 `VMEM_PORT(3)
`define VMEM_K3 & vm3_ok
`else
`define VMEM_D3
`define VMEM_P3
`define VMEM_K3
`endif
`ifdef FOLDSIM_VMEM_4_IW
`define VMEM_MORE initial $fatal(1, "vmem_hooks.svh serves virtual memories 0 .. 3 only");
`else
`define VMEM_MORE
`endif

`define VMEM_DECL \
  int vm_lo = 1, vm_hi = 1, vm_full = 0; \
  initial begin \
    void'($value$plusargs("lo=%d", vm_lo)); vm_hi = vm_lo; void'($value$plusargs("hi=%d", vm_hi)); \
    void'($value$plusargs("full=%d", vm_full)); \
  end \
  `VMEM_D0 `VMEM_D1 `VMEM_D2 `VMEM_D3 `VMEM_MORE
`define VMEM_PORTS `VMEM_P0 `VMEM_P1 `VMEM_P2 `VMEM_P3
`define VMEM_OK(ok_) ok_ = ok_ `VMEM_K0 `VMEM_K1 `VMEM_K2 `VMEM_K3
`else
`define VMEM_DECL
`define VMEM_PORTS
`define VMEM_OK(ok_) ok_ = ok_
`endif
