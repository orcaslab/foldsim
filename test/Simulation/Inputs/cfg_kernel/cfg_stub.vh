// FoldScout's inputs as foldsim_sim.vh describes them (one count, 1..4),
// appended by shell-config.test to a stand-in simulator's header
// (Driver/Inputs/flow/vport_stub.py) that has no such port: the kernel's
// top with the configuration registers beside static ports, elaborated.
`define FOLDSIM_CFG_COUNT 1
`define FOLDSIM_CFG_0_NAME "count_X"
`define FOLDSIM_CFG_0_W 3
`define FOLDSIM_CFG_0_KIND 0
`define FOLDSIM_CFG_0_MIN 1
`define FOLDSIM_CFG_0_MAX 4
`define FOLDSIM_CFG_0_DEFAULT 4
`define FOLDSIM_CFG_0_NVALUES 0
`define FOLDSIM_CFG_WIDTH {8'd3}
`define FOLDSIM_CFG_KIND {4'd0}
`define FOLDSIM_CFG_MIN {32'd1}
`define FOLDSIM_CFG_MAX {32'd4}
`define FOLDSIM_CFG_DEFAULT {32'd4}
`define FOLDSIM_CFG_NVALUES {8'd0}
`define FOLDSIM_CFG_VOFF {8'd0}
`define FOLDSIM_CFG_NV_TOTAL 0
`define FOLDSIM_CFG_VALUES {32'd0}
`define FOLDSIM_CFG_SIM_PORTS(v)
