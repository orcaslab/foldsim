add_mlir_library(FoldsimTransforms
  Chains.cpp
  BlackBoxes.cpp
  ProfileEvents.cpp
  ProfileStructural.cpp
  CollapsePipelines.cpp
  Compose.cpp
  Equiv.cpp
  LocalizeReadAddresses.cpp
  ExtractModels.cpp
  FAME5.cpp
  FindPipelines.cpp
  MemoriesToRegisters.cpp
  MergeMemories.cpp
  FuseModels.cpp
  GeneralizeSizes.cpp
  ModelWiring.cpp
  Observers.cpp
  LiftCounters.cpp
  SplitWiredOutputs.cpp
  SplitWords.cpp
  WidenPorts.cpp
  LaneScan.cpp
  LowerWideNegation.cpp
  NarrowShiftAmounts.cpp
  IndexClassInputs.cpp
  CompressAddTrees.cpp
  CsfReadySplit.cpp
  SlotSequencer.cpp
  PortsLike.cpp
  PosCounters.cpp
  AffineSlots.cpp
  CsfMailboxes.cpp
  Pipelines.cpp
  OutlineScopes.cpp
  RemoveDeadState.cpp
  RuntimeStarts.cpp
  ShareAlternatives.cpp
  SplitArrayRegisters.cpp
  ReplicateControls.cpp
  RestorePrime.cpp
  SnapshotPort.cpp
  SplitRegisterBits.cpp
  TrackRegisterBits.cpp
  TableRoms.cpp
  UnionAlternatives.cpp
  ValidateSizes.cpp
  SlrSplit.cpp
  Sort.cpp
  PassSplit.cpp
  PrepareNetlist.cpp
  ReconfigRegion.cpp
  ObserverValues.cpp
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
  MLIRParser
  MLIRPass
  MLIRTransforms
)

# FOLDSIM_PROFILE (foldsim-profile-events-import): what circt-verilog makes of
# covers, asserts and prints.
if(FOLDSIM_PROFILE)
  target_link_libraries(FoldsimTransforms PUBLIC
    CIRCTLLHD CIRCTLTL CIRCTSim CIRCTVerif MLIRControlFlowDialect
    # (foldsim-profile-covers, foldsim-moore-to-hw: circt-verilog's lowering.)
    CIRCTImportVerilog CIRCTMoore CIRCTMooreToCore CIRCTMooreTransforms
    CIRCTLLHDTransforms CIRCTDebug CIRCTTransforms MLIRArithDialect
    MLIRFuncDialect MLIRFuncInlinerExtension MLIRLLVMDialect
    MLIRLLVMIRTransforms MLIRSCFDialect MLIRUBDialect)
endif()
