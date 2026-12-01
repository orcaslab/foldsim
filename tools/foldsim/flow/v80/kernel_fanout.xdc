# kernel_fanout.xdc: synthesis constraints of the kernel (the AFU's out-of-context run), for register nets Vivado
# merges or leaves unreplicated, each driving LUTRAM address / CE pins spread over an SLR:
#  - the pass enables (pp_pass<p>_en<k>): the compiler's copies, merged back by synthesis;
#  - the RAM rings' read-entry registers (<ram>_ring_uentry<k>): Vivado merges the equivalent ring position registers
#    of different rings into one (a 16-SM image: one bit drove 24,241 LUTRAM read-address pins, -0.7 to -2.6 ns);
#  - the vport response instance (rsp_inst) the simulator's LUTRAMs take as a write address (2,600+ end points);
#  - the vport write-beat select s_rb (fan-out 453 into the 512-bit m_wdata mux, -3.1 ns).
# MAX_FANOUT replicates after the merge (KEEP / DONT_TOUCH do not stop it). Bound 512 as the compiler's.
set_property MAX_FANOUT 512 [get_nets -hierarchical -regexp {.*pp_pass[0-9]+_en[0-9]+}]
set_property MAX_FANOUT 512 [get_nets -hierarchical -regexp {.*_ring_uentry[0-9]+(\[[0-9]+\])?}]
set_property MAX_FANOUT 256 [get_nets -hierarchical -regexp {.*g_vport\.vport/rsp_inst(_reg_n_0_)?(\[[0-9]+\])?}]
set_property MAX_FANOUT 64 [get_nets -hierarchical -regexp {.*g_vport\.vport/port/s_rb(_reg_n_0_)?(\[[0-9]+\])?}]
# The kernel's host-control block keeps its boundary: with -flatten_hierarchy rebuilt, synthesis moved the simulator's
# vmem room logic (vm<k>_free = vmem_on ? free : 0, > 11, AND) into inst/ctrl, which no SLR group owns (97 of its leaves
# placed in SLR0 between SLR2 sources and loads, -3.148 ns). escape_pblock.tcl places leaves that still escape.
set_property KEEP_HIERARCHY SOFT [get_cells -hierarchical -filter {REF_NAME =~ foldsim_ctrl*}]
