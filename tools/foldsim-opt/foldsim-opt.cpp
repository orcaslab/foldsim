//===- foldsim-opt.cpp - The foldsim modular optimizer --------------------===//
//
// Part of the foldsim project, under the Apache License v2.0 with LLVM Exceptions.
// See https://llvm.org/LICENSE.txt for license information.
// SPDX-License-Identifier: Apache-2.0 WITH LLVM-exception
//
//===----------------------------------------------------------------------===//
//
// Runs foldsim's passes, with the CIRCT HW, Comb, Seq and SV dialects and
// passes a simulator's pipeline uses between them, and Beacon's passes
// (third_party/beacon) with the Synth passes `beacon-map` runs to map a design
// to a Beacon target's cells.
//
//===----------------------------------------------------------------------===//

#include "beacon/Passes.h"
#include "foldsim/Passes.h"
#include "foldsim/Version.inc"
#include "circt/Conversion/Passes.h"
#include "circt/Dialect/Comb/CombPasses.h"
#include "circt/Dialect/HW/HWPasses.h"
#include "circt/Dialect/LLHD/LLHDDialect.h"
#include "circt/Dialect/LTL/LTLDialect.h"
#include "circt/Dialect/Sim/SimDialect.h"
#include "circt/Dialect/Verif/VerifDialect.h"
#include "mlir/Dialect/ControlFlow/IR/ControlFlow.h"
#include "circt/Dialect/Debug/DebugDialect.h"
#include "circt/Dialect/Moore/MooreDialect.h"
#include "mlir/Dialect/Arith/IR/Arith.h"
#include "mlir/Dialect/Func/Extensions/InlinerExtension.h"
#include "mlir/Dialect/Func/IR/FuncOps.h"
#include "mlir/Dialect/LLVMIR/LLVMDialect.h"
#include "mlir/Dialect/LLVMIR/Transforms/InlinerInterfaceImpl.h"
#include "mlir/Dialect/SCF/IR/SCF.h"
#include "mlir/Dialect/UB/IR/UBOps.h"
#include "circt/Dialect/Emit/EmitDialect.h"
#include "circt/Dialect/OM/OMDialect.h"
#include "circt/Dialect/SV/SVDialect.h"
#include "circt/Dialect/SV/SVPasses.h"
#include "circt/Dialect/Seq/SeqPasses.h"
#include "circt/Dialect/Synth/SynthDialect.h"
#include "circt/Dialect/Synth/Transforms/SynthPasses.h"
#include "circt/Support/Version.h"
#include "mlir/Pass/PassOptions.h"
#include "mlir/Pass/PassRegistry.h"
#include "mlir/Tools/mlir-opt/MlirOptMain.h"
#include "mlir/Transforms/Passes.h"
#include "llvm/Support/raw_ostream.h"

int main(int argc, char **argv) {
  mlir::DialectRegistry registry;
  registry.insert<circt::comb::CombDialect, circt::hw::HWDialect,
                  circt::seq::SeqDialect, circt::sv::SVDialect,
                  circt::synth::SynthDialect>();
  // (What circt-verilog makes of covers, asserts, prints and DPI calls, and
  // its --ir-moore output and lowering: foldsim-moore-to-hw, in every build;
  // foldsim-profile-covers and foldsim-profile-events-import.)
  registry.insert<circt::llhd::LLHDDialect, circt::ltl::LTLDialect,
                  circt::sim::SimDialect, circt::verif::VerifDialect,
                  mlir::cf::ControlFlowDialect>();
  registry.insert<circt::moore::MooreDialect, circt::debug::DebugDialect,
                  mlir::arith::ArithDialect, mlir::func::FuncDialect,
                  mlir::LLVM::LLVMDialect, mlir::scf::SCFDialect,
                  mlir::ub::UBDialect>();
  // (What firtool --ir-hw leaves beside the design, which
  // foldsim-firrtl-to-hw erases: its OM classes and Emit ops.)
  registry.insert<circt::om::OMDialect, circt::emit::EmitDialect>();
  mlir::func::registerInlinerExtension(registry);
  mlir::LLVM::registerInlinerInterface(registry);

  foldsim::registerFoldsimPasses();
  beacon::registerBeaconPasses();
  circt::comb::registerPasses();
  circt::hw::registerPasses();
  circt::seq::registerPasses();
  circt::sv::registerPasses();
  circt::synth::registerPasses();
  circt::registerConvertCombToSynth();
  mlir::registerCanonicalizerPass();
  mlir::registerCSEPass();
  mlir::registerSymbolDCEPass();
  mlir::registerTopologicalSortPass();
  llvm::cl::AddExtraVersionPrinter([](llvm::raw_ostream &os) {
    os << circt::getCirctVersion() << '\n';
    os << "foldsim " << FOLDSIM_REVISION << '\n';
  });

  return mlir::failed(
      mlir::MlirOptMain(argc, argv, "foldsim modular optimizer", registry));
}
