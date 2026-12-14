//===- ForwardClocks.cpp - read a passed-through clock at its source ------===//
//
// Part of the foldsim project, under the Apache License v2.0 with LLVM Exceptions.
// See https://llvm.org/LICENSE.txt for license information.
// SPDX-License-Identifier: Apache-2.0 WITH LLVM-exception
//
//===----------------------------------------------------------------------===//
//
// foldsim-forward-clocks: a clock output port that is one of the module's
// clock inputs as it is (a clock node passing its clock on, as Chisel's
// diplomacy writes clock domains; through wires and the instances below,
// transitively) is read at its source: each user of such an output of an
// instance reads the instance's matching clock input instead, and the port
// goes (unless the module is public). Foldsim's single clock then reaches every register directly, and no
// class has a clock among the outputs its parent reads.
//
// A clock that never rises (seq.const_clock: a clock input a harness ties
// low) is folded too: a private module's clock input that every instance
// ties to the same constant clock is that constant inside the module, and
// the port goes (a clock made bits and a clock again, through an IO cell's
// passthrough, counts); a register on a constant clock keeps its initial value (its preset, else
// zero: no edge ever loads it, nor a synchronous reset), and a memory write
// port on one never writes. (A register with an asynchronous reset is left.)
//
//===----------------------------------------------------------------------===//

#include "foldsim/Passes.h"
#include "circt/Dialect/HW/HWOps.h"
#include "circt/Dialect/Seq/SeqOps.h"
#include "circt/Dialect/Seq/SeqTypes.h"
#include "mlir/IR/BuiltinOps.h"
#include "mlir/Pass/Pass.h"
#include "llvm/ADT/DenseMap.h"

namespace foldsim {
#define GEN_PASS_DEF_FORWARDCLOCKS
#include "foldsim/Passes.h.inc"
} // namespace foldsim

using namespace mlir;
using namespace circt;

namespace {

struct ForwardClocksPass
    : public foldsim::impl::ForwardClocksBase<ForwardClocksPass> {
  /// Per module, per output that is an input as it is: that input's index.
  /// (Clocks are forwarded; a passthrough of bits serves to trace a clock a
  /// module turns into bits and back, as an IO cell does.)
  DenseMap<StringAttr, DenseMap<unsigned, unsigned>> through;

  /// What `v` is in its module, through wires and the passthroughs of the
  /// instances below found so far.
  Value local(Value v) {
    for (;;) {
      Operation *def = v.getDefiningOp();
      if (auto wire = dyn_cast_or_null<hw::WireOp>(def)) {
        v = wire.getInput();
        continue;
      }
      if (auto inst = dyn_cast_or_null<hw::InstanceOp>(def)) {
        auto it = through.find(inst.getModuleNameAttr().getAttr());
        if (it == through.end())
          return v;
        auto out = it->second.find(cast<OpResult>(v).getResultNumber());
        if (out == it->second.end())
          return v;
        v = inst.getOperand(out->second);
        continue;
      }
      return v;
    }
  }

  /// The input of its module that `v` is, or none.
  std::optional<unsigned> source(Value v) {
    if (auto arg = dyn_cast<BlockArgument>(local(v)))
      return arg.getArgNumber();
    return std::nullopt;
  }

  /// The instances of each module.
  DenseMap<StringAttr, SmallVector<hw::InstanceOp>> instances(
      ArrayRef<hw::HWModuleOp> modules) {
    DenseMap<StringAttr, SmallVector<hw::InstanceOp>> users;
    for (auto module : modules)
      module.walk([&](hw::InstanceOp inst) {
        users[inst.getModuleNameAttr().getAttr()].push_back(inst);
      });
    return users;
  }

  /// Erase ports of `module` (indices ascending; an erased input no longer
  /// read inside, an erased output no longer read by any instance), and
  /// rebuild its instances to match.
  static void erasePorts(hw::HWModuleOp module, ArrayRef<hw::InstanceOp> insts,
                         ArrayRef<unsigned> inputs, ArrayRef<unsigned> outputs) {
    Block *body = module.getBodyBlock();
    auto output = cast<hw::OutputOp>(body->getTerminator());
    SmallVector<Value> results;
    for (auto [i, v] : llvm::enumerate(output.getOperands()))
      if (!llvm::is_contained(outputs, i))
        results.push_back(v);
    output->setOperands(results);
    module.modifyPorts({}, {}, inputs, outputs);
    for (unsigned i : llvm::reverse(inputs))
      body->eraseArgument(i);
    for (auto inst : insts) {
      SmallVector<Value> operands;
      for (auto [i, v] : llvm::enumerate(inst.getOperands()))
        if (!llvm::is_contained(inputs, i))
          operands.push_back(v);
      OpBuilder b(inst);
      auto repl = hw::InstanceOp::create(b, inst.getLoc(), module,
                                         inst.getInstanceNameAttr(), operands,
                                         inst.getParametersAttr(),
                                         inst.getInnerSymAttr());
      repl->setDiscardableAttrs(inst->getDiscardableAttrDictionary());
      unsigned k = 0;
      for (auto [i, r] : llvm::enumerate(inst.getResults()))
        if (!llvm::is_contained(outputs, i))
          r.replaceAllUsesWith(repl.getResult(k++));
      inst.erase();
    }
  }

  void runOnOperation() override {
    auto modules = llvm::to_vector(getOperation().getOps<hw::HWModuleOp>());
    // The passthroughs, to a fixed point (a module's may rest on those of
    // the modules it instantiates).
    for (bool changed = true; changed;) {
      changed = false;
      for (auto module : modules) {
        auto output = cast<hw::OutputOp>(module.getBodyBlock()->getTerminator());
        auto &known = through[module.getModuleNameAttr()];
        for (auto [index, value] : llvm::enumerate(output.getOperands())) {
          if (known.count(index))
            continue;
          if (auto in = source(value)) {
            known[index] = *in;
            changed = true;
          }
        }
      }
    }
    // Every reader of such a clock output reads the instance's input instead,
    // and a private module's port goes.
    auto users = instances(modules);
    for (auto module : modules) {
      auto it = through.find(module.getModuleNameAttr());
      SmallVector<unsigned> clocks;
      auto types = module.getOutputTypes();
      for (auto [out, in] : it->second)
        if (isa<seq::ClockType>(types[out]))
          clocks.push_back(out);
      llvm::sort(clocks);
      auto &insts = users[module.getModuleNameAttr()];
      for (auto inst : insts)
        for (unsigned out : clocks)
          inst.getResult(out).replaceAllUsesWith(
              inst.getOperand(it->second[out]));
      if (!clocks.empty() && module.isPrivate())
        erasePorts(module, insts, {}, clocks);
    }
    foldConstantClocks(modules);
  }

  /// The constant a clock is, if it never rises: a constant clock, or a
  /// constant or a constant clock made bits and a clock again (through
  /// passthroughs).
  std::optional<bool> constantClock(Value v) {
    v = local(v);
    if (auto c = v.getDefiningOp<seq::ConstClockOp>())
      return c.getValue() == seq::ClockConst::High;
    if (auto clock = v.getDefiningOp<seq::ToClockOp>()) {
      Value bits = local(clock.getInput());
      if (auto k = bits.getDefiningOp<hw::ConstantOp>())
        return k.getValue().getBoolValue();
      if (auto from = bits.getDefiningOp<seq::FromClockOp>())
        return constantClock(from.getInput());
    }
    return std::nullopt;
  }

  void foldConstantClocks(ArrayRef<hw::HWModuleOp> modules) {
    // Constant clock inputs, from the top down, to a fixed point (a constant
    // a module receives may go on to the modules it instantiates).
    for (bool changed = true; changed;) {
      changed = false;
      auto users = instances(modules);
      for (auto module : modules) {
        auto &insts = users[module.getModuleNameAttr()];
        if (module.isPublic() || insts.empty())
          continue;
        SmallVector<unsigned> erase;
        Block *body = module.getBodyBlock();
        for (unsigned i = 0, e = module.getNumInputPorts(); i < e; ++i) {
          if (!isa<seq::ClockType>(body->getArgument(i).getType()))
            continue;
          auto first = constantClock(insts.front().getOperand(i));
          if (!first || llvm::any_of(insts, [&](hw::InstanceOp inst) {
                return constantClock(inst.getOperand(i)) != first;
              }))
            continue;
          OpBuilder b = OpBuilder::atBlockBegin(body);
          auto c = seq::ConstClockOp::create(
              b, module.getLoc(),
              *first ? seq::ClockConst::High : seq::ClockConst::Low);
          body->getArgument(i).replaceAllUsesWith(c);
          erase.push_back(i);
        }
        if (erase.empty())
          continue;
        changed = true;
        erasePorts(module, insts, erase, {});
      }
    }
    // What a constant clock clocks.
    for (auto module : modules) {
      SmallVector<Operation *> erase;
      module.walk([&](Operation *op) {
        if (auto reg = dyn_cast<seq::FirRegOp>(op)) {
          if (!constantClock(reg.getClk()) || reg.getIsAsync() ||
              !isa<IntegerType>(reg.getType()))
            return;
          auto width = cast<IntegerType>(reg.getType()).getWidth();
          APInt init(width, 0);
          if (auto preset = reg.getPresetAttr())
            init = preset.getValue().zextOrTrunc(width);
          OpBuilder b(reg);
          reg.replaceAllUsesWith(
              hw::ConstantOp::create(b, reg.getLoc(), init).getResult());
          erase.push_back(reg);
        } else if (auto reg = dyn_cast<seq::CompRegOp>(op)) {
          if (!constantClock(reg.getClk()) || !isa<IntegerType>(reg.getType()))
            return;
          if (reg.getInitialValue())
            return;  // (an initial value of its own: left)
          APInt init(cast<IntegerType>(reg.getType()).getWidth(), 0);
          OpBuilder b(reg);
          reg.replaceAllUsesWith(
              hw::ConstantOp::create(b, reg.getLoc(), init).getResult());
          erase.push_back(reg);
        } else if (auto port = dyn_cast<seq::FirMemWriteOp>(op)) {
          if (constantClock(port.getClk()))
            erase.push_back(port);
        }
      });
      for (Operation *op : erase)
        op->erase();
    }
  }
};

} // namespace
