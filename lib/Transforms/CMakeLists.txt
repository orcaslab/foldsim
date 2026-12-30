add_mlir_library(FoldsimTransforms
  BlackBoxes.cpp
  ClockGates.cpp
  DiscoveryStats.cpp
  FirrtlImport.cpp
  ForwardClocks.cpp
  ProfileEvents.cpp
  ProfileStructural.cpp
  Compose.cpp
  LocalizeReadAddresses.cpp
  ExtractModels.cpp
  FAME5.cpp
  FindPipelines.cpp
  MemoriesToRegisters.cpp
  MemWriteFlag.cpp
  MergeMemories.cpp
  FuseModels.cpp
  Observers.cpp
  LiftCounters.cpp
  LaneScan.cpp
  LowerWideNegation.cpp
  MergeBitSlices.cpp
  NarrowShiftAmounts.cpp
  IndexClassInputs.cpp
  CompressAddTrees.cpp
  CsfReadySplit.cpp
  SlotSequencer.cpp
  PosCounters.cpp
  AffineSlots.cpp
  CsfMailboxes.cpp
  Pipelines.cpp
  OutlineScopes.cpp
  RemoveDeadState.cpp
  SplitArrayRegisters.cpp
  SplitFalseLoops.cpp
  ReplicateControls.cpp
  RestorePrime.cpp
  SnapshotPort.cpp
  SplitRegisterBits.cpp
  TrackRegisterBits.cpp
  TableRoms.cpp
  SlrSplit.cpp
  Sort.cpp
  PassSplit.cpp
  PrepareNetlist.cpp
  StaticFold.cpp
  VmemRings.cpp

  DEPENDS
  FoldsimPassesIncGen
  BeaconPassesIncGen

  LINK_LIBS PUBLIC
  BeaconTransforms
  CIRCTComb
  CIRCTDatapath
  CIRCTHW
  CIRCTHWTransforms
  CIRCTSeq
  CIRCTSV
  CIRCTSupport
  CIRCTSynth
  MLIRIR
  MLIRPass
  MLIRTransforms
)

# foldsim-moore-to-hw (every build: the import in two steps, discovery's
# sv-ports) runs circt-verilog's lowering; FOLDSIM_PROFILE's passes
# (foldsim-profile-covers, foldsim-profile-events-import) read what it makes
# of covers, asserts and prints.
target_link_libraries(FoldsimTransforms PUBLIC
  CIRCTLLHD CIRCTLTL CIRCTSim CIRCTVerif MLIRControlFlowDialect
  CIRCTImportVerilog CIRCTMoore CIRCTMooreToCore CIRCTMooreTransforms
  CIRCTLLHDTransforms CIRCTDebug CIRCTTransforms MLIRArithDialect
  MLIRFuncDialect MLIRFuncInlinerExtension MLIRLLVMDialect
  MLIRLLVMIRTransforms MLIRSCFDialect MLIRUBDialect)
