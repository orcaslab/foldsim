# The driver: elaborates a design with CIRCT and builds its simulator.
configure_file(foldsim.py ${CMAKE_BINARY_DIR}/bin/foldsim COPYONLY)
install(PROGRAMS foldsim.py DESTINATION bin RENAME foldsim)
# FOLDSIM_PROFILE: the events of a tap file (--events).
if(FOLDSIM_PROFILE)
  configure_file(foldsim_events.py ${CMAKE_BINARY_DIR}/bin/foldsim_events.py COPYONLY)
  install(PROGRAMS foldsim_events.py DESTINATION bin)
else()
  file(REMOVE ${CMAKE_BINARY_DIR}/bin/foldsim_events.py)
endif()
# FoldScout: one simulator for a range of a design parameter (a run-time
# count), checked against the design elaborated across the range.
# Its overhead in the simulator by Beacon, each mechanism with and without it.
if(FOLDSCOUT_ENABLE)
  configure_file(foldscout.py ${CMAKE_BINARY_DIR}/bin/foldscout COPYONLY)
  install(PROGRAMS foldscout.py DESTINATION bin RENAME foldscout)
  configure_file(foldscout_overhead.py ${CMAKE_BINARY_DIR}/bin/foldscout_overhead.py COPYONLY)
  install(PROGRAMS foldscout_overhead.py DESTINATION bin)
  configure_file(foldscout_function.py ${CMAKE_BINARY_DIR}/bin/foldscout_function.py COPYONLY)
  install(PROGRAMS foldscout_function.py DESTINATION bin)
  configure_file(foldscout_jobs.py ${CMAKE_BINARY_DIR}/bin/foldscout_jobs.py COPYONLY)
  install(PROGRAMS foldscout_jobs.py DESTINATION bin)
  # The simulator FoldScout built, run against the RTL at every value of its run matrix.
  configure_file(foldscout_gate.py ${CMAKE_BINARY_DIR}/bin/foldscout_gate.py COPYONLY)
  install(PROGRAMS foldscout_gate.py DESTINATION bin)
  # FOLDSCOUT_PR: a reconfigurable class resident and as partial regions, priced side by side.
  if(FOLDSCOUT_PR)
    configure_file(reconfig_compare.py ${CMAKE_BINARY_DIR}/bin/reconfig_compare.py COPYONLY)
    install(PROGRAMS reconfig_compare.py DESTINATION bin)
  endif()
endif()
# The design-space tools: FOLDSCOUT_DSE_PRUNE (profile-guided pruning), FOLDSCOUT_DSE_BO (Bayesian optimisation),
# their shared space module with either, their comparison with both.
set(_dse_tools "")
if(FOLDSCOUT_ENABLE AND (FOLDSCOUT_DSE_PRUNE OR FOLDSCOUT_DSE_BO))
  list(APPEND _dse_tools foldscout_dse_space.py)
endif()
if(FOLDSCOUT_ENABLE AND FOLDSCOUT_DSE_PRUNE)
  list(APPEND _dse_tools foldscout_dse_prune.py)
endif()
if(FOLDSCOUT_ENABLE AND FOLDSCOUT_DSE_BO)
  list(APPEND _dse_tools foldscout_dse_bo.py)
endif()
if(FOLDSCOUT_ENABLE AND FOLDSCOUT_DSE_PRUNE AND FOLDSCOUT_DSE_BO)
  list(APPEND _dse_tools foldscout_dse_compare.py)
endif()
foreach(t foldscout_dse_space.py foldscout_dse_prune.py foldscout_dse_bo.py foldscout_dse_compare.py)
  if(t IN_LIST _dse_tools)
    configure_file(${t} ${CMAKE_BINARY_DIR}/bin/${t} COPYONLY)
    install(PROGRAMS ${t} DESTINATION bin)
  else()
    file(REMOVE ${CMAKE_BINARY_DIR}/bin/${t})
  endif()
endforeach()
if(NOT FOLDSCOUT_ENABLE)
  file(REMOVE ${CMAKE_BINARY_DIR}/bin/foldscout ${CMAKE_BINARY_DIR}/bin/foldscout_overhead.py
       ${CMAKE_BINARY_DIR}/bin/foldscout_function.py ${CMAKE_BINARY_DIR}/bin/foldscout_jobs.py
       ${CMAKE_BINARY_DIR}/bin/foldscout_gate.py)
endif()
# Profiling's host tools (C8): call stacks and flame graphs from instruction traces, for any ELF program.
configure_file(foldsim_profile_stacks.py ${CMAKE_BINARY_DIR}/bin/foldsim_profile_stacks.py COPYONLY)
install(PROGRAMS foldsim_profile_stacks.py DESTINATION bin)
# FOLDSIM_PROFILE: its compiled core (foldsim_profile_stacks.py --core compiled), beside the script; plain C++17,
# no LLVM. The script is the reference and runs without it.
if(FOLDSIM_PROFILE)
  add_executable(foldsim_profile_stacks_core foldsim_profile_stacks_core.cpp)
  set_target_properties(foldsim_profile_stacks_core PROPERTIES RUNTIME_OUTPUT_DIRECTORY ${CMAKE_BINARY_DIR}/bin
                        CXX_STANDARD 17 CXX_STANDARD_REQUIRED ON)
  install(TARGETS foldsim_profile_stacks_core RUNTIME DESTINATION bin)
endif()
# ... and counter samples (profile.csv) as tables by RTL path, per-instance heatmaps and a cycle-accounting view.
foreach(t foldsim_profile_table.py foldsim_profile_heatmap.py foldsim_profile_topdown.py foldsim_profile_matrix.py
          foldsim_profile_search.py foldsim_profile_sweep.py)
  configure_file(${t} ${CMAKE_BINARY_DIR}/bin/${t} COPYONLY)
  install(PROGRAMS ${t} DESTINATION bin)
endforeach()
# The fold-degree search (--copies auto): prices each class with foldsim-opt's
# beacon-estimate-area, the one area model.
configure_file(foldsim_degree.py ${CMAKE_BINARY_DIR}/bin/foldsim_degree.py COPYONLY)
configure_file(foldsim_cost.py ${CMAKE_BINARY_DIR}/bin/foldsim_cost.py COPYONLY)
# FOLDSIM_PROFILE: the profile stream's decoder.
if(FOLDSIM_PROFILE)
  configure_file(foldsim_profile.py ${CMAKE_BINARY_DIR}/bin/foldsim_profile.py COPYONLY)
  install(PROGRAMS foldsim_profile.py DESTINATION bin)
  # C6: the trace records' decoder and reference generator.
  configure_file(foldsim_trace.py ${CMAKE_BINARY_DIR}/bin/foldsim_trace.py COPYONLY)
  install(PROGRAMS foldsim_trace.py DESTINATION bin)
endif()
configure_file(foldsim_storage.py ${CMAKE_BINARY_DIR}/bin/foldsim_storage.py COPYONLY)
# Target manifests: a design's whole recipe in one file (--manifest).
configure_file(foldsim_manifest.py ${CMAKE_BINARY_DIR}/bin/foldsim_manifest.py COPYONLY)
install(PROGRAMS foldsim_manifest.py DESTINATION bin)
# The design-independent steps of an image flow from a manifest (boundary
# lifting, the kernel shell's header).
configure_file(foldsim_flow.py ${CMAKE_BINARY_DIR}/bin/foldsim_flow.py COPYONLY)
install(PROGRAMS foldsim_flow.py DESTINATION bin)
# The build's options the flow reads, beside it (FOLDSIM_HBM_LANES); a flow without the file has them OFF.
if(FOLDSIM_HBM_LANES)
  set(FOLDSIM_HBM_LANES_JSON true)
else()
  set(FOLDSIM_HBM_LANES_JSON false)
endif()
file(WRITE ${CMAKE_BINARY_DIR}/bin/foldsim_build.json "{\"FOLDSIM_HBM_LANES\": ${FOLDSIM_HBM_LANES_JSON}}\n")
install(FILES ${CMAKE_BINARY_DIR}/bin/foldsim_build.json DESTINATION bin)
# The flow's scripts (flow/: lift_boundaries.py; v80/: vmem_ports.py, package_ip.tcl, the implementation
# hooks, portfold_gen.sh; platform/: gen_platform.py and the card descriptors) and the kernel shell
# (shell/rtl, also reached as rtl/kernel: the memory and control endpoints, the virtual-memory controllers,
# foldsim_afu.sv.in),
# beside the tools in the build and the install.
file(GLOB_RECURSE FOLDSIM_FLOW_FILES RELATIVE ${CMAKE_CURRENT_SOURCE_DIR} CONFIGURE_DEPENDS
     ${CMAKE_CURRENT_SOURCE_DIR}/flow/*)
foreach(f ${FOLDSIM_FLOW_FILES})
  configure_file(${f} ${CMAKE_BINARY_DIR}/bin/${f} COPYONLY)
endforeach()
install(DIRECTORY flow DESTINATION bin USE_SOURCE_PERMISSIONS)
# The area models' calibrations (calibrations/*.json: --state auto's default, state-v80-*.json, among them).
file(GLOB FOLDSIM_CALIBRATIONS RELATIVE ${CMAKE_CURRENT_SOURCE_DIR} CONFIGURE_DEPENDS
     ${CMAKE_CURRENT_SOURCE_DIR}/calibrations/*.json)
foreach(f ${FOLDSIM_CALIBRATIONS})
  configure_file(${f} ${CMAKE_BINARY_DIR}/bin/${f} COPYONLY)
endforeach()
install(DIRECTORY calibrations DESTINATION bin FILES_MATCHING PATTERN "*.json")
file(GLOB FOLDSIM_KERNEL_RTL RELATIVE ${PROJECT_SOURCE_DIR} CONFIGURE_DEPENDS ${PROJECT_SOURCE_DIR}/rtl/kernel/*)
foreach(f ${FOLDSIM_KERNEL_RTL})
  configure_file(${PROJECT_SOURCE_DIR}/${f} ${CMAKE_BINARY_DIR}/bin/${f} COPYONLY)
endforeach()
install(DIRECTORY ${PROJECT_SOURCE_DIR}/shell/rtl/ DESTINATION bin/rtl/kernel)
# State snapshot and replay (FOLDSIM_PROFILE): a held simulator's state as the
# design's, replayed in Verilator (the harness is built per design).
if(FOLDSIM_PROFILE)
  configure_file(foldsim_snapshot.py ${CMAKE_BINARY_DIR}/bin/foldsim_snapshot.py COPYONLY)
  configure_file(foldsim_replay.cpp ${CMAKE_BINARY_DIR}/bin/foldsim_replay.cpp COPYONLY)
  install(PROGRAMS foldsim_snapshot.py DESTINATION bin)
  install(FILES foldsim_replay.cpp DESTINATION bin)
endif()
# A design's simulator gated against its own RTL in Verilator, by its ports.
configure_file(foldsim_gate.py ${CMAKE_BINARY_DIR}/bin/foldsim_gate.py COPYONLY)
install(PROGRAMS foldsim_gate.py DESTINATION bin)
install(PROGRAMS foldsim_degree.py DESTINATION bin)
install(FILES foldsim_cost.py DESTINATION bin)
install(PROGRAMS foldsim_storage.py DESTINATION bin)
# Judges a logic screen's end points with the multicycle paths per host cycle.
configure_file(foldsim_mc_judge.py ${CMAKE_BINARY_DIR}/bin/foldsim_mc_judge.py COPYONLY)
install(PROGRAMS foldsim_mc_judge.py DESTINATION bin)
configure_file(ready_choice.py ${CMAKE_BINARY_DIR}/bin/ready_choice.py COPYONLY)
install(PROGRAMS ready_choice.py DESTINATION bin)
# The SLLs an existing netlist needs against the region's budget (from its logged fold pipeline).
configure_file(foldsim_sll_check.py ${CMAKE_BINARY_DIR}/bin/foldsim_sll_check.py COPYONLY)
install(PROGRAMS foldsim_sll_check.py DESTINATION bin)
# A floorplan that pins each class copy to its SLR from a given assignment (judged by foldsim_sll_check --floorplan).
configure_file(foldsim_pin_copies.py ${CMAKE_BINARY_DIR}/bin/foldsim_pin_copies.py COPYONLY)
install(PROGRAMS foldsim_pin_copies.py DESTINATION bin)
configure_file(foldsim_hybrid_h.py ${CMAKE_BINARY_DIR}/bin/foldsim_hybrid_h.py COPYONLY)
install(PROGRAMS foldsim_hybrid_h.py DESTINATION bin)
configure_file(foldsim_locality.py ${CMAKE_BINARY_DIR}/bin/foldsim_locality.py COPYONLY)
configure_file(foldsim_s28_axi_check.py ${CMAKE_BINARY_DIR}/bin/foldsim_s28_axi_check.py COPYONLY)
install(PROGRAMS foldsim_s28_axi_check.py DESTINATION bin)
install(PROGRAMS foldsim_locality.py DESTINATION bin)
configure_file(foldsim_xcheck.py ${CMAKE_BINARY_DIR}/bin/foldsim_xcheck.py COPYONLY)
install(PROGRAMS foldsim_xcheck.py DESTINATION bin)
configure_file(foldsim_site_check.py ${CMAKE_BINARY_DIR}/bin/foldsim_site_check.py COPYONLY)
install(PROGRAMS foldsim_site_check.py DESTINATION bin)
# The part's RAM sites per column and clock region (foldsim_site_check.py's --device default).
configure_file(foldsim_v80_ram_sites.json ${CMAKE_BINARY_DIR}/bin/foldsim_v80_ram_sites.json COPYONLY)
install(FILES foldsim_v80_ram_sites.json DESTINATION bin)
# The fit calibration database (every synthesis of a netlist against its count) and the bound check of a fold
# against its region (floor, median, upper bound; per copy against the SLRs; the image's post-synthesis gate).
configure_file(foldsim_fitdb.py ${CMAKE_BINARY_DIR}/bin/foldsim_fitdb.py COPYONLY)
install(PROGRAMS foldsim_fitdb.py DESTINATION bin)
configure_file(foldsim_scratch_built.py ${CMAKE_BINARY_DIR}/bin/foldsim_scratch_built.py COPYONLY)
install(PROGRAMS foldsim_scratch_built.py DESTINATION bin)
configure_file(foldsim_link_kinds.py ${CMAKE_BINARY_DIR}/bin/foldsim_link_kinds.py COPYONLY)
install(PROGRAMS foldsim_link_kinds.py DESTINATION bin)
configure_file(foldsim_slr_glue.py ${CMAKE_BINARY_DIR}/bin/foldsim_slr_glue.py COPYONLY)
install(PROGRAMS foldsim_slr_glue.py DESTINATION bin)
configure_file(foldsim_pp_columns.py ${CMAKE_BINARY_DIR}/bin/foldsim_pp_columns.py COPYONLY)
install(PROGRAMS foldsim_pp_columns.py DESTINATION bin)
configure_file(foldsim_fit_bound.py ${CMAKE_BINARY_DIR}/bin/foldsim_fit_bound.py COPYONLY)
install(PROGRAMS foldsim_fit_bound.py DESTINATION bin)
configure_file(foldsim_sv_limits.py ${CMAKE_BINARY_DIR}/bin/foldsim_sv_limits.py COPYONLY)
install(PROGRAMS foldsim_sv_limits.py DESTINATION bin)
# Beacon's routing terms (beacon_terms.py) and its driver come with Beacon
# (third_party/beacon), into the same bin.
# The V80 builds that calibrate the fold degree's area and period
# (foldsim_degree.py calibrate), the default of --copies auto.
configure_file(foldsim_v80.json ${CMAKE_BINARY_DIR}/bin/foldsim_v80.json COPYONLY)
install(FILES foldsim_v80.json DESTINATION bin)
# The V80 builds that calibrate the routability term (foldsim_storage.py fit-route).
configure_file(foldsim_v80_route.csv ${CMAKE_BINARY_DIR}/bin/foldsim_v80_route.csv COPYONLY)
install(FILES foldsim_v80_route.csv DESTINATION bin)
# The V80 compute shell's dynamic region per SLR (foldsim --slr-region v80).
configure_file(foldsim_v80_slr.json ${CMAKE_BINARY_DIR}/bin/foldsim_v80_slr.json COPYONLY)
install(FILES foldsim_v80_slr.json DESTINATION bin)
# The Alveo U55C's dynamic region per SLR (--slr-groups --slr-region, the SLR check's --region).
configure_file(foldsim_u55c_slr.json ${CMAKE_BINARY_DIR}/bin/foldsim_u55c_slr.json COPYONLY)
install(FILES foldsim_u55c_slr.json DESTINATION bin)
configure_file(foldsim_v80_asl9_slr.json ${CMAKE_BINARY_DIR}/bin/foldsim_v80_asl9_slr.json COPYONLY)
install(FILES foldsim_v80_asl9_slr.json DESTINATION bin)
# Interface boundary lifting: plain-port wrappers that let interface-port units
# be classes, on a rewritten copy of the sources (needs pyslang).
configure_file(foldsim_lift.py ${CMAKE_BINARY_DIR}/bin/foldsim-lift COPYONLY)
install(PROGRAMS foldsim_lift.py DESTINATION bin RENAME foldsim-lift)
# The gate checks beside the tools: the LUT-RAM write-enable control sets of a netlist per SLR group, with
# its family's calibration (calibrations/ctrl-sets-*.json), and a gate's H against the generation's II and projection.
foreach(t foldsim_ctrl_check.py foldsim_h_check.py)
  configure_file(${t} ${CMAKE_BINARY_DIR}/bin/${t} COPYONLY)
  install(PROGRAMS ${t} DESTINATION bin)
endforeach()
