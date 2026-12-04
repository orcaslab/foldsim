//===- RemoveDeadState.cpp - remove state no output observes --------------===//
//
// Part of the foldsim project, under the Apache License v2.0 with LLVM Exceptions.
// See https://llvm.org/LICENSE.txt for license information.
// SPDX-License-Identifier: Apache-2.0 WITH LLVM-exception
//
//===----------------------------------------------------------------------===//
//
// Registers and memories whose values reach no output of their module, and
// the logic that only feeds them, are removed. Canonicalization removes an
// unused value, but not a register that feeds itself (a counter whose only
// reader is its own increment): a performance counter left unconnected keeps
// its whole cone. See Passes.td.
//
//===----------------------------------------------------------------------===//

#include "foldsim/Passes.h"
#ifdef FOLDSIM_PROFILE
#include "foldsim/Observers.h"
#endif
#include "circt/Dialect/HW/HWOps.h"
#include "circt/Dialect/Seq/SeqOps.h"
#include "mlir/Interfaces/SideEffectInterfaces.h"
#include "mlir/Pass/Pass.h"
#include "llvm/ADT/DenseSet.h"
#include "llvm/ADT/SmallVector.h"

namespace foldsim {
#define GEN_PASS_DEF_REMOVEDEADSTATE
#include "foldsim/Passes.h.inc"
} // namespace foldsim

using namespace mlir;
using namespace circt;

namespace {

/// An op the pass may remove when nothing live reads it: logic without side
/// effects, and state without a symbol (a symbol may be referenced from
/// outside the module).
bool removable(Operation *op, bool keepObservers) {
  if (op->getNumRegions())
    return false;
#ifdef FOLDSIM_PROFILE
  // `keep-observers`: an observer (foldsim/Observers.h) is read out of band:
  // it and its cone stay.
  if (keepObservers && foldsim::isObserver(op))
    return false;
  // Without it, an observer wire nothing live reads goes as its registers do
  // (a `hin` wire reads only a placeholder).
  if (isa<hw::WireOp>(op) && foldsim::isObserver(op))
    return true;
#endif
  if (auto reg = dyn_cast<seq::FirRegOp>(op))
    return !reg.getInnerSymAttr();
  if (auto reg = dyn_cast<seq::CompRegOp>(op))
    return !reg.getInnerSymAttr();
  if (auto reg = dyn_cast<seq::CompRegClockEnabledOp>(op))
    return !reg.getInnerSymAttr();
  if (auto memory = dyn_cast<seq::FirMemOp>(op))
    return !memory.getInnerSymAttr();
  if (isa<seq::FirMemReadOp, seq::FirMemWriteOp, seq::FirMemReadWriteOp>(op))
    return true;
  if (isa<hw::InstanceOp, hw::OutputOp>(op))
    return false;
  return isMemoryEffectFree(op);
}

} // namespace

namespace foldsim {
/// The ops of `module` that stay: what is not removable, and all it reads.
void deadStateLive(hw::HWModuleOp module, bool keepObservers, llvm::DenseSet<Operation *> &live) {
  Block *body = module.getBodyBlock();
  SmallVector<Operation *> work;
  auto mark = [&](Operation *op) {
    if (op && op->getBlock() == body && live.insert(op).second)
      work.push_back(op);
  };
  for (auto &op : *body)
    if (!removable(&op, keepObservers))
      mark(&op);
  while (!work.empty()) {
    Operation *op = work.pop_back_val();
    for (Value operand : op->getOperands())
      mark(operand.getDefiningOp());
    // An op with regions (a process) reads what its regions use from the
    // module's body too.
    if (op->getNumRegions())
      op->walk([&](Operation *inner) {
        for (Value operand : inner->getOperands())
          mark(operand.getDefiningOp());
      });
    // A memory read is a memory whose writes matter.
    if (auto memory = dyn_cast<seq::FirMemOp>(op))
      for (Operation *user : memory->getUsers())
        if (isa<seq::FirMemWriteOp, seq::FirMemReadWriteOp>(user))
          mark(user);
  }
}
} // namespace foldsim

namespace {

struct RemoveDeadStatePass
    : public foldsim::impl::RemoveDeadStateBase<RemoveDeadStatePass> {
  using RemoveDeadStateBase::RemoveDeadStateBase;
  void runOnOperation() override {
#ifndef FOLDSIM_PROFILE
    if (keepObservers) {
      getOperation().emitError("foldsim-remove-dead-state: keep-observers is FOLDSIM_PROFILE's, "
                               "which this foldsim is built without (cmake -DFOLDSIM_PROFILE=ON)");
      return signalPassFailure();
    }
#endif
    auto module = getOperation();
    Block *body = module.getBodyBlock();
#ifdef FOLDSIM_PROFILE
    // Without keep-observers, a pin (foldsim::kObserverPin, which keeps an
    // observer or a watched register from the canonicalizer through a
    // generalization) means nothing: taken off, so that the models compare
    // as they would without it.
    if (!keepObservers)
      for (auto reg : body->getOps<seq::FirRegOp>())
        if (auto sym = reg.getInnerSymAttr();
            sym && sym.getSymName() && sym.getSymName().getValue().starts_with(foldsim::kObserverPin))
          reg.setInnerSymAttr(hw::InnerSymAttr{});
    // A register or wire named like an observer but not by the rule would go
    // as dead state unnoticed: refused by name.
    if (keepObservers)
      for (auto &op : *body)
        if (auto name = foldsim::misnamedObserver(&op)) {
          op.emitError("profile: ")
              << module.getName() << ": '" << *name
              << "' is named like an observer but not by the rule (its last component, after "
                 "the last '/' or '.', must be foldsim_obs_<kind>__<label>, kind [a-z0-9]+, label "
                 "[A-Za-z0-9_]+): it would be removed as dead state";
          return signalPassFailure();
        }
#endif
    llvm::DenseSet<Operation *> live;
    foldsim::deadStateLive(module, keepObservers, live);
    SmallVector<Operation *> dead;
    for (auto &op : *body)
      if (!live.contains(&op))
        dead.push_back(&op);
    if (dead.empty())
      return markAllAnalysesPreserved();
    // The dead read only the dead and live ops never read them: cut the
    // references (cycles through registers) before erasing.
    for (Operation *op : dead)
      op->dropAllReferences();
    for (Operation *op : dead)
      op->erase();
    numRemoved += dead.size();
  }
};

} // namespace
