cmake_minimum_required(VERSION 3.20)
project(foldsim LANGUAGES CXX C)

set(CMAKE_CXX_STANDARD 17 CACHE STRING "C++ standard")
set(CMAKE_CXX_STANDARD_REQUIRED ON)

# foldsim builds on an installed (or built) CIRCT, as POCL builds on LLVM:
#   cmake -G Ninja -B build -DCIRCT_DIR=<circt>/lib/cmake/circt \
#     -DMLIR_DIR=<circt>/lib/cmake/mlir -DLLVM_DIR=<circt>/lib/cmake/llvm
find_package(MLIR REQUIRED CONFIG)
find_package(CIRCT REQUIRED CONFIG)
message(STATUS "Using MLIRConfig.cmake in: ${MLIR_DIR}")
message(STATUS "Using CIRCTConfig.cmake in: ${CIRCT_DIR}")

set(LLVM_RUNTIME_OUTPUT_INTDIR ${CMAKE_BINARY_DIR}/bin)
set(LLVM_LIBRARY_OUTPUT_INTDIR ${CMAKE_BINARY_DIR}/lib)
set(MLIR_BINARY_DIR ${CMAKE_BINARY_DIR})

list(APPEND CMAKE_MODULE_PATH "${MLIR_CMAKE_DIR}" "${LLVM_CMAKE_DIR}")
include(TableGen)
include(AddLLVM)
include(AddMLIR)
include(HandleLLVMOptions)

include_directories(${LLVM_INCLUDE_DIRS} ${MLIR_INCLUDE_DIRS} ${CIRCT_INCLUDE_DIRS})
include_directories(${PROJECT_SOURCE_DIR}/include ${PROJECT_BINARY_DIR}/include)
link_directories(${LLVM_BUILD_LIBRARY_DIR})
add_definitions(${LLVM_DEFINITIONS})

# foldscout build configs
# FoldScout: one simulator for a range of a design's hardware parameters (a
# run-time instance count, a run-time pipeline latency; the `foldscout` tool
# that checks a range against the design). An extension of foldsim that is
# off unless asked for: without it, foldsim-fold-static refuses FoldScout's
# options, the tool and its pass are not built in, and its tests do not run.
option(FOLDSCOUT_ENABLE "Build FoldScout (run-time hardware parameters)" OFF)
if(FOLDSCOUT_ENABLE)
  add_compile_definitions(FOLDSCOUT_ENABLE=1)
endif()
# FOLDSCOUT_MULTISCHED: a schedule a group of run-time keys, layered on
# FoldScout: each value of a run-time enable (--runtime-enables,
# --multi-schedule) or each group of a run-time count's values
# (foldscout --count-schedules, foldsim --key-schedules: run-time K) is
# scheduled on its own (its own frame) in the one simulator, for the logic of
# a sequencer and a set of links a schedule: a frame against area trade-off.
# Off unless the user asks for it (nothing turns it on or off); it needs
# FoldScout. Without it FoldScout is the one-schedule FoldScout.
option(FOLDSCOUT_MULTISCHED "Build a schedule a group of run-time keys: FoldScout's run-time enables' values, a run-time count's groups (needs FOLDSCOUT_ENABLE)" OFF)
if(FOLDSCOUT_MULTISCHED)
  if(NOT FOLDSCOUT_ENABLE)
    message(FATAL_ERROR "FOLDSCOUT_MULTISCHED (separate schedules for run-time enables) is an extension of "
                        "FoldScout: configure with -DFOLDSCOUT_ENABLE=ON too, or leave FOLDSCOUT_MULTISCHED OFF")
  endif()
  add_compile_definitions(FOLDSCOUT_MULTISCHED=1)
endif()

# FOLDSCOUT_PR: a class's backends (implementations of one interface,
# the values of a run-time enable) as reconfigurable regions: the simulator's
# static part once, and the class's copy one region per backend, loaded as a
# partial image, instead of every backend side by side (--reconfigurable).
# Off unless asked for; it needs FoldScout.
option(FOLDSCOUT_PR "Build a class's backends as reconfigurable regions (needs FOLDSCOUT_ENABLE)" OFF)
if(FOLDSCOUT_PR)
  if(NOT FOLDSCOUT_ENABLE)
    message(FATAL_ERROR "FOLDSCOUT_PR (a class's backends as reconfigurable regions) is an extension of "
                        "FoldScout: configure with -DFOLDSCOUT_ENABLE=ON too, or leave FOLDSCOUT_PR OFF")
  endif()
  add_compile_definitions(FOLDSCOUT_PR=1)
endif()

# FOLDSCOUT_DSE_PRUNE: profile-guided design-space pruning. FoldScout still
# sweeps a design space on the card, but a few probe configurations run first
# from the same image, and their exact counters (FOLDSIM_PROFILE profiles) discard the
# points that general rules show to be wasteful; the rest is swept
# exhaustively (foldscout_dse_prune.py, and foldscout_dse_compare.py for its
# evaluation against Bayesian optimisation). Host tools only. Off unless the
# user asks for it (never automatic); it needs FoldScout. Without it the tools
# are neither built nor installed and the other tools are unchanged.
option(FOLDSCOUT_DSE_PRUNE "Build profile-guided design-space pruning (foldscout_dse_prune.py; needs FOLDSCOUT_ENABLE)" OFF)
if(FOLDSCOUT_DSE_PRUNE AND NOT FOLDSCOUT_ENABLE)
  message(FATAL_ERROR "FOLDSCOUT_DSE_PRUNE (profile-guided design-space pruning) is an extension of "
                      "FoldScout: configure with -DFOLDSCOUT_ENABLE=ON too, or leave FOLDSCOUT_DSE_PRUNE OFF")
endif()

# FOLDSCOUT_DSE_BO: Bayesian optimisation over the same design space
# (foldscout_dse_bo.py: single-objective GP / random forest / GP + size,
# multi-objective ParEGO and EHVI; the next configurations to run from the
# profiles of those run so far). A switch of its own because it needs numpy,
# scipy and scikit-learn on the host (refused by name without them), which
# pruning does not. With FOLDSCOUT_DSE_PRUNE too, the kept set of pruning is a
# space BO searches (prune, then BO over the kept set) and
# foldscout_dse_compare.py evaluates the two. Host tools only. Off unless the
# user asks for it; it needs FoldScout. FOLDSCOUT_DSE_BO_PYTHON: the Python with
# those packages that the tests run the tool with (default python3).
option(FOLDSCOUT_DSE_BO "Build Bayesian optimisation over FoldScout design spaces (foldscout_dse_bo.py; needs FOLDSCOUT_ENABLE)" OFF)
set(FOLDSCOUT_DSE_BO_PYTHON "python3" CACHE STRING "A Python with numpy, scipy and scikit-learn, for the FOLDSCOUT_DSE_BO tests")
if(FOLDSCOUT_DSE_BO AND NOT FOLDSCOUT_ENABLE)
  message(FATAL_ERROR "FOLDSCOUT_DSE_BO (Bayesian optimisation over design spaces) is an extension of "
                      "FoldScout: configure with -DFOLDSCOUT_ENABLE=ON too, or leave FOLDSCOUT_DSE_BO OFF")
endif()

# FOLDSIM_PROFILE: profiling of the target, out of band (observers: counters
# and other state the target cannot read, folded with the class they watch;
# sampled at an exact target cycle and drained on a stream of their own;
# --profile and the options beside it). Plain FoldSim: it needs no FoldScout.
# Off unless asked for: without it the options are refused by name and none
# of its code is built; with it and none of the options, the output is the
# same.
option(FOLDSIM_PROFILE "Build the target's out-of-band profiling (observers, --profile)" OFF)
if(FOLDSIM_PROFILE)
  add_compile_definitions(FOLDSIM_PROFILE=1)
endif()

# FOLDSIM_HBM_LANES: the direct-HBM lane flow, for designs with heavy HBM load
# (the [platform] hbm_* keys: static ports and virtual memories on direct HBM
# masters, lanes, the same-clock crossing, the linker's cdc root). Off unless
# asked for: without it the flow refuses those keys by name and its outputs
# are the NoC path's (windows, beats, pools stay on). No compiled code
# depends on it: switching it is a reconfigure, not a rebuild.
option(FOLDSIM_HBM_LANES "Build the direct-HBM lane flow for designs with heavy HBM load (direct masters, lanes, same-clock crossing, cdc root)" OFF)

# The revision foldsim-opt --version prints, refreshed on every build.
set(FOLDSIM_VERSION_INC ${PROJECT_BINARY_DIR}/include/foldsim/Version.inc)
add_custom_target(foldsim-version
  COMMAND ${CMAKE_COMMAND} -DSRC=${PROJECT_SOURCE_DIR}
          -DOUT=${FOLDSIM_VERSION_INC}
          -P ${PROJECT_SOURCE_DIR}/cmake/GenerateVersion.cmake
  BYPRODUCTS ${FOLDSIM_VERSION_INC}
  COMMENT "Checking the foldsim revision")

# Beacon (orcaslab/beacon, a submodule): its passes map a class's model for
# depth (stage-levels-mapped) and area (--degree-estimator beacon-area).
if(NOT EXISTS ${PROJECT_SOURCE_DIR}/third_party/beacon/CMakeLists.txt)
  message(FATAL_ERROR "third_party/beacon is missing: git submodule update --init")
endif()
add_subdirectory(third_party/beacon)
include_directories(${PROJECT_SOURCE_DIR}/third_party/beacon/include
                    ${PROJECT_BINARY_DIR}/third_party/beacon/include)

add_subdirectory(include/foldsim)
add_subdirectory(lib)
add_subdirectory(tools)
add_subdirectory(test)
add_subdirectory(shell)
