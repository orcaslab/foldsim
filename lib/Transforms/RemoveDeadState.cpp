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
#include "llvm/ADT/BitVector.h"
#include "llvm/ADT/DenseMap.h"
#include "llvm/ADT/DenseSet.h"
#include "llvm/ADT/StringMap.h"
#include "llvm/ADT/SmallVector.h"

namespace foldsim {
#define GEN_PASS_DEF_REMOVEDEADSTATE
#define GEN_PASS_DEF_REMOVEDEADPORTS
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
void deadStateLive(hw::HWModuleOp module, bool keepObservers, llvm::DenseSet<Operation *> &live,
                   bool keepMemories);

/// The ops of `module` that stay: what is not removable, and all it reads.
void deadStateLive(hw::HWModuleOp module, bool keepObservers, llvm::DenseSet<Operation *> &live) {
  deadStateLive(module, keepObservers, live, /*keepMemories=*/false);
}

/// The same, with every memory live (and its writes) when keepMemories.
void deadStateLive(hw::HWModuleOp module, bool keepObservers, llvm::DenseSet<Operation *> &live,
                   bool keepMemories) {
  Block *body = module.getBodyBlock();
  SmallVector<Operation *> work;
  auto mark = [&](Operation *op) {
    if (op && op->getBlock() == body && live.insert(op).second)
      work.push_back(op);
  };
  // (keep-memories: every memory is live, and so are its writes.)
  for (auto &op : *body)
    if (!removable(&op, keepObservers) || (keepMemories && isa<seq::FirMemOp>(op)))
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
    foldsim::deadStateLive(module, keepObservers, live, keepMemories);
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

namespace {

/// foldsim-remove-dead-ports: foldsim-remove-dead-state over the instance
/// hierarchy (see Passes.td).
struct RemoveDeadPortsPass
    : public foldsim::impl::RemoveDeadPortsBase<RemoveDeadPortsPass> {
  using RemoveDeadPortsBase::RemoveDeadPortsBase;

  llvm::StringMap<hw::HWModuleOp> byName;
  // Per module: its live input and output ports.
  llvm::DenseMap<Operation *, llvm::BitVector> liveIn, liveOut;

  // Modules an instance with a symbol takes: their ports stay.
  llvm::DenseSet<Operation *> pinned;

  bool fixed(hw::HWModuleOp m) const {
    return (top.empty() ? m.isPublic() : m.getModuleName() == top) || pinned.contains(m.getOperation());
  }
  /// The module whose ports an instance's follow, or null: all its ports
  /// live (a module of a fixed interface, outside this design, or an
  /// instance with a symbol).
  hw::HWModuleOp tracked(hw::InstanceOp inst) const {
    if (inst.getInnerSymAttr())
      return {};
    auto it = byName.find(inst.getModuleName());
    if (it == byName.end() || fixed(it->second))
      return {};
    return it->second;
  }

  /// The live ops of `m`'s body under the current port liveness; the inputs
  /// they read into `in`; the outputs of tracked instances they read into
  /// `want` (per module).
  void compute(hw::HWModuleOp m, llvm::DenseSet<Operation *> &live, llvm::BitVector &in,
               llvm::DenseMap<Operation *, llvm::BitVector> &want) {
    Block *body = m.getBodyBlock();
    in = liveIn[m.getOperation()];
    SmallVector<Operation *> work;
    auto markOp = [&](Operation *op) {
      if (live.insert(op).second)
        work.push_back(op);
    };
    auto markValue = [&](Value v) {
      if (auto arg = dyn_cast<BlockArgument>(v)) {
        if (arg.getOwner() == body)
          in.set(arg.getArgNumber());
        return;
      }
      Operation *def = v.getDefiningOp();
      if (!def || def->getBlock() != body)
        return;
      if (auto inst = dyn_cast<hw::InstanceOp>(def))
        if (auto callee = tracked(inst)) {
          auto &w = want[callee.getOperation()];
          if (w.empty())
            w.resize(liveOut[callee.getOperation()].size());
          w.set(cast<OpResult>(v).getResultNumber());
          return;
        }
      markOp(def);
    };
    Operation *output = body->getTerminator();
    const llvm::BitVector &outs = liveOut[m.getOperation()];
    for (auto &op : *body) {
      if (&op == output) {
        for (unsigned k : outs.set_bits())
          markValue(op.getOperand(k));
      } else if (auto inst = dyn_cast<hw::InstanceOp>(op)) {
        if (auto callee = tracked(inst)) {
          for (unsigned j : liveIn[callee.getOperation()].set_bits())
            markValue(inst.getOperand(j));
        } else {
          markOp(&op);
        }
      } else if (!removable(&op, keepObservers) || (keepMemories && isa<seq::FirMemOp>(op))) {
        markOp(&op);
      }
    }
    while (!work.empty()) {
      Operation *op = work.pop_back_val();
      for (Value operand : op->getOperands())
        markValue(operand);
      if (op->getNumRegions())
        op->walk([&](Operation *inner) {
          for (Value operand : inner->getOperands())
            markValue(operand);
        });
      if (auto memory = dyn_cast<seq::FirMemOp>(op))
        for (Operation *user : memory->getUsers())
          if (isa<seq::FirMemWriteOp, seq::FirMemReadWriteOp>(user))
            markOp(user);
    }
  }

  void runOnOperation() override {
#ifndef FOLDSIM_PROFILE
    if (keepObservers) {
      getOperation().emitError("foldsim-remove-dead-ports: keep-observers is FOLDSIM_PROFILE's, "
                               "which this foldsim is built without (cmake -DFOLDSIM_PROFILE=ON)");
      return signalPassFailure();
    }
#endif
    SmallVector<hw::HWModuleOp> mods(getOperation().getOps<hw::HWModuleOp>());
    for (auto m : mods)
      byName[m.getModuleName()] = m;
    // (and those an instance inside another op's region takes: only the
    // instances in a body are rewritten)
    for (auto m : mods)
      m.walk([&](hw::InstanceOp inst) {
        auto it = byName.find(inst.getModuleName());
        if (it != byName.end() && (inst.getInnerSymAttr() || inst->getBlock() != m.getBodyBlock()))
          pinned.insert(it->second.getOperation());
      });
    if (!top.empty() && !byName.count(top)) {
      getOperation().emitError("foldsim-remove-dead-ports: no module ") << top;
      return signalPassFailure();
    }
    // A fixed module's ports, an inout port's module, a port with a symbol
    // and a clock input are live from the start.
    for (auto m : mods) {
      Block *body = m.getBodyBlock();
      unsigned nin = body->getNumArguments(), nout = body->getTerminator()->getNumOperands();
      bool all = fixed(m);
      llvm::BitVector in(nin, all), out(nout, all);
      for (auto &p : m.getPortList()) {
        bool keep = !p.isInput() && !p.isOutput();
        if (auto sym = p.getSym(); sym && !sym.empty())
          keep = true;
        if (p.isInput() && isa<seq::ClockType>(p.type))
          keep = true;
        if (!keep)
          continue;
        if (!p.isInput() && !p.isOutput()) {
          in.set();
          out.set();
        } else if (p.isOutput()) {
          out.set(p.argNum);
        } else {
          in.set(p.argNum);
        }
      }
      liveIn[m.getOperation()] = in;
      liveOut[m.getOperation()] = out;
    }
    // To the fixed point: port liveness only grows.
    for (bool changed = true; changed;) {
      changed = false;
      llvm::DenseMap<Operation *, llvm::BitVector> want;
      for (auto m : mods) {
        llvm::DenseSet<Operation *> live;
        llvm::BitVector in;
        compute(m, live, in, want);
        auto &old = liveIn[m.getOperation()];
        if (in != old) {
          old |= in;
          changed = true;
        }
      }
      for (auto &[op, w] : want) {
        auto &old = liveOut[op];
        llvm::BitVector merged = old;
        merged |= w;
        if (merged != old) {
          old = merged;
          changed = true;
        }
      }
    }
    // Each body: its dead outputs and dead ops gone, its tracked instances
    // with their live ports alone.
    for (auto m : mods) {
      llvm::DenseSet<Operation *> live;
      llvm::BitVector in;
      llvm::DenseMap<Operation *, llvm::BitVector> want;
      compute(m, live, in, want);
      Block *body = m.getBodyBlock();
      Operation *output = body->getTerminator();
      const llvm::BitVector &outs = liveOut[m.getOperation()];
      for (unsigned k = output->getNumOperands(); k-- > 0;)
        if (!outs.test(k))
          output->eraseOperand(k);
      SmallVector<Operation *> dead, old;
      for (auto &op : *body) {
        if (&op == output || live.contains(&op))
          continue;
        auto inst = dyn_cast<hw::InstanceOp>(op);
        auto callee = inst ? tracked(inst) : hw::HWModuleOp{};
        if (!callee) {
          dead.push_back(&op);
          continue;
        }
        const auto &ci = liveIn[callee.getOperation()], &co = liveOut[callee.getOperation()];
        if (ci.all() && co.all())
          continue;
        SmallVector<Value> operands;
        SmallVector<Attribute> argNames, resultNames;
        SmallVector<Type> types;
        for (unsigned j : ci.set_bits()) {
          operands.push_back(inst.getOperand(j));
          argNames.push_back(inst.getArgNames()[j]);
        }
        for (unsigned k : co.set_bits()) {
          types.push_back(inst.getResult(k).getType());
          resultNames.push_back(inst.getResultNames()[k]);
        }
        OpBuilder b(inst);
        auto repl = hw::InstanceOp::create(b, inst.getLoc(), types, inst.getInstanceNameAttr(),
                                           inst.getModuleNameAttr().getAttr(), operands,
                                           b.getArrayAttr(argNames), b.getArrayAttr(resultNames),
                                           inst.getParameters(), inst.getInnerSymAttr());
        repl->setDiscardableAttrs(inst->getDiscardableAttrDictionary());
        unsigned r = 0;
        for (unsigned k : co.set_bits())
          inst.getResult(k).replaceAllUsesWith(repl.getResult(r++));
        old.push_back(inst);
      }
      // (the replaced instances read dead values too, and the dead may read
      // their dead results: every reference cut before erasing)
      for (Operation *op : old)
        op->dropAllReferences();
      for (Operation *op : dead)
        op->dropAllReferences();
      for (Operation *op : dead)
        op->erase();
      for (Operation *op : old)
        op->erase();
      numRemoved += dead.size();
    }
    // The modules' dead ports.
    for (auto m : mods) {
      if (fixed(m))
        continue;
      const auto &ci = liveIn[m.getOperation()], &co = liveOut[m.getOperation()];
      llvm::BitVector deadIn = ci, deadOut = co;
      deadIn.flip();
      deadOut.flip();
      if (deadIn.none() && deadOut.none())
        continue;
      // (the outputs' operands are gone already)
      m.erasePorts(SmallVector<unsigned>(deadIn.set_bits()), SmallVector<unsigned>(deadOut.set_bits()));
      m.getBodyBlock()->eraseArguments(deadIn);
      numPorts += deadIn.count() + deadOut.count();
    }
  }
};

} // namespace
