//===- FirrtlImport.cpp - firtool's core IR as the Verilog import's -------===//
//
// Part of the foldsim project, under the Apache License v2.0 with LLVM Exceptions.
// See https://llvm.org/LICENSE.txt for license information.
// SPDX-License-Identifier: Apache-2.0 WITH LLVM-exception
//
//===----------------------------------------------------------------------===//
//
// foldsim-firrtl-to-hw: a design given as FIRRTL is lowered by firtool
// (--ir-hw --lower-to-core) to hw, comb and seq; this pass leaves of it what
// the Verilog import leaves of a design: no prints, assertions, covers or
// stops (the Verilog import erases them in Moore IR), no emission metadata.
//
//===----------------------------------------------------------------------===//

#include "foldsim/Passes.h"
#include "circt/Dialect/Comb/CombDialect.h"
#include "circt/Dialect/HW/HWDialect.h"
#include "circt/Dialect/HW/HWOps.h"
#include "circt/Dialect/Seq/SeqOps.h"
#include "circt/Dialect/Sim/SimDialect.h"
#include "circt/Dialect/Sim/SimOps.h"
#include "circt/Dialect/Verif/VerifDialect.h"
#include "mlir/IR/BuiltinOps.h"
#include "mlir/Pass/Pass.h"
#include "llvm/ADT/SetVector.h"

namespace foldsim {
#define GEN_PASS_DEF_FIRRTLTOHW
#include "foldsim/Passes.h.inc"
} // namespace foldsim

using namespace mlir;
using namespace circt;

namespace {

/// What firtool makes of printf, assert, assume, cover and stop: erased with
/// whatever it holds. (Its operands are cleaned up after, where only it
/// read them.)
bool isVerification(Operation *op) {
  if (isa<verif::VerifDialect>(op->getDialect()))
    return true;
  return isa<sim::TriggeredOp, sim::PrintFormattedOp, sim::PrintFormattedProcOp,
             sim::ClockedTerminateOp, sim::ClockedPauseOp, sim::TerminateOp,
             sim::PauseOp>(op);
}

/// A value-only op a print or an assertion may have read: erased once nothing
/// reads it. (A DPI call, a plusarg or any op with an effect stays.)
bool isCleanup(Operation *op) {
  if (op->getNumRegions() || op->getNumResults() == 0)
    return false;
  if (isa<sim::FormatLiteralOp, sim::FormatStringOp, sim::FormatHexOp,
          sim::FormatOctOp, sim::FormatBinOp, sim::FormatScientificOp,
          sim::FormatFloatOp, sim::FormatGeneralOp, sim::FormatDecOp,
          sim::FormatCharOp, sim::FormatCurrentTimeOp, sim::FormatHierPathOp,
          sim::FormatStringConcatOp, sim::StdoutStreamOp, sim::StderrStreamOp,
          seq::FromClockOp>(op))
    return true;
  // (The combinational logic only an assertion's condition read.)
  return isa<comb::CombDialect, hw::HWDialect>(op->getDialect()) &&
         !isa<hw::InstanceOp, hw::WireOp>(op) && isMemoryEffectFree(op);
}

struct FirrtlToHWPass : public foldsim::impl::FirrtlToHWBase<FirrtlToHWPass> {
  void runOnOperation() override {
    ModuleOp top = getOperation();
    // Emission metadata: the OM classes and the Emit dialect's ops (files,
    // verbatim), at the top level only.
    for (Operation &op : llvm::make_early_inc_range(*top.getBody())) {
      StringRef ns = op.getName().getDialectNamespace();
      if (ns == "om" || ns == "emit")
        op.erase();
    }
    for (auto module : top.getOps<hw::HWModuleOp>()) {
      SmallVector<Operation *> erase;
      module.walk<WalkOrder::PreOrder>([&](Operation *op) {
        if (!isVerification(op))
          return WalkResult::advance();
        erase.push_back(op);
        return WalkResult::skip();
      });
      llvm::SetVector<Operation *> worklist;
      auto drop = [&](Operation *op) {
        // (Operands defined inside op go with it.)
        op->walk([&](Operation *inner) {
          for (Value v : inner->getOperands())
            if (Operation *def = v.getDefiningOp())
              if (!op->isAncestor(def))
                worklist.insert(def);
        });
        worklist.remove(op);
        op->dropAllUses();
        op->erase();
      };
      // (A result another of them reads goes first with its reader; one
      // that logic of the design reads is refused.)
      for (bool progress = true; progress && !erase.empty();) {
        progress = false;
        for (Operation *&op : erase)
          if (op && op->use_empty()) {
            drop(op);
            op = nullptr;
            progress = true;
          }
        llvm::erase(erase, nullptr);
      }
      if (!erase.empty()) {
        erase.front()->emitError("foldsim-firrtl-to-hw: a verification op "
                                 "whose result the design's logic reads");
        return signalPassFailure();
      }
      while (!worklist.empty()) {
        Operation *op = worklist.pop_back_val();
        if (!op->use_empty() || !isCleanup(op))
          continue;
        drop(op);
      }
    }
  }
};

} // namespace
