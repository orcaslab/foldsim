//===- ReconfigRegion.cpp - a class's copy as a reconfigurable region -----===//
//
// Part of the foldsim project, under the Apache License v2.0 with LLVM Exceptions.
// See https://llvm.org/LICENSE.txt for license information.
// SPDX-License-Identifier: Apache-2.0 WITH LLVM-exception
//
//===----------------------------------------------------------------------===//
//
// foldsim-reconfig-region (FoldScout, FOLDSCOUT_PR): a class whose
// RTL comes in several implementations of one interface (backends: the same
// ports and widths, any latency, state and area), each a value of a run-time
// enable (--runtime-enables), simulated with ONE backend on the FPGA at a
// time, loaded as a partial image, instead of all of them side by side.
//
// The simulator is built once as the enable's union (foldsim-union-
// alternatives): one schedule, one set of links and sequencers, one frame,
// and a copy module `<class>_static` of every backend's body that takes the
// selected value on its input `foldscout_<param>`. This pass works on that
// simulator (foldsim_sim.mlir) and cuts it at the copy module:
//
//   - keep=static: the simulator without the copy module's body (the module
//     an external one of the same ports): the part that stays on the FPGA
//     for every backend, one netlist whatever backend is loaded;
//   - keep=all: the same with the copy module kept (the union's), as the
//     resident simulator with the guard below;
//   - keep=region, value=v: the copy module alone, its input
//     `foldscout_<param>` replaced by the constant v; the canonicalizer and
//     foldsim-remove-dead-state then take the other backends' logic and
//     state out. Its ports are the union copy's and its timing in host
//     cycles too (a constant changes no register), so every backend's region
//     fits the one static part.
//
// Why each backend's region is exact. The union with its select fixed at v is
// the design elaborated at v (foldsim-bind-alternative checks that for every
// value before anything is scheduled), and the simulator matches the union
// cycle for cycle at the select's value. The select of the copy module is
// the run-time input, held from before the target's reset and changed only
// while the target is held in reset; so with v held, replacing it inside the
// copy module by the constant v changes no value the copy computes.
//
// The guard. The region and the run-time input must agree: the static part
// still selects by the input wherever else the enable changes the design (a
// parent whose delay follows the backend's latency, for instance). Each
// region therefore has an output `foldscout_rm` (the union's: its select; a
// backend's: its constant), and while it differs from the simulator's input
// `<port>`, `<port>_unlisted` is high and no frame starts -- what the
// simulator does for any value it cannot simulate.
//
//===----------------------------------------------------------------------===//

#include "foldsim/Passes.h"
#include "circt/Dialect/SV/SVDialect.h"
#include "circt/Dialect/Comb/CombOps.h"
#include "circt/Dialect/HW/HWOps.h"
#include "circt/Dialect/Seq/SeqOps.h"
#include "mlir/IR/BuiltinOps.h"
#include "mlir/IR/SymbolTable.h"
#include "mlir/Parser/Parser.h"
#include "mlir/Pass/Pass.h"
#include "llvm/ADT/MapVector.h"
#include "llvm/ADT/SetVector.h"
#include <map>

namespace foldsim {
#define GEN_PASS_DEF_RECONFIGREGION
#define GEN_PASS_DEF_PADINPUTS
#include "foldsim/Passes.h.inc"
} // namespace foldsim

using namespace mlir;
using namespace circt;

namespace {
struct ReconfigRegionPass
    : public foldsim::impl::ReconfigRegionBase<ReconfigRegionPass> {
  using ReconfigRegionBase::ReconfigRegionBase;
  void runOnOperation() override;
};
struct PadInputsPass : public foldsim::impl::PadInputsBase<PadInputsPass> {
  using PadInputsBase::PadInputsBase;
  void runOnOperation() override;
};
} // namespace

void ReconfigRegionPass::runOnOperation() {
  auto top = getOperation();
#ifndef FOLDSCOUT_PR
  top.emitError("foldsim-reconfig-region is FOLDSCOUT_PR's (a class's backends as "
                "reconfigurable regions), which this foldsim is built without "
                "(cmake -DFOLDSCOUT_ENABLE=ON -DFOLDSCOUT_PR=ON)");
  return signalPassFailure();
#endif
  if (keep != "static" && keep != "all" && keep != "region") {
    top.emitError("foldsim-reconfig-region: keep=static, all or region");
    return signalPassFailure();
  }
  hw::HWModuleOp copy;
  for (auto m : top.getOps<hw::HWModuleOp>())
    if (m.getModuleName() == moduleName)
      copy = m;
  if (!copy) {
    top.emitError("foldsim-reconfig-region: no module '") << moduleName << "'";
    return signalPassFailure();
  }
  // The select input.
  auto ports = copy.getPortList();
  int selArg = -1;
  for (auto [k, port] : llvm::enumerate(copy.getInputNames()))
    if (cast<StringAttr>(port).getValue() == input)
      selArg = k;
  if (selArg < 0) {
    copy.emitError("foldsim-reconfig-region: ")
        << moduleName << " has no input '" << input
        << "': the class's body does not follow the enable (nothing to reconfigure)";
    return signalPassFailure();
  }
  Block *body = copy.getBodyBlock();
  Value sel = body->getArgument(selArg);
  auto selType = cast<IntegerType>(sel.getType());
  for (auto out : copy.getOutputNames())
    if (cast<StringAttr>(out).getValue() == "foldscout_rm") {
      copy.emitError("foldsim-reconfig-region: ") << moduleName << " already has foldscout_rm";
      return signalPassFailure();
    }

  // Every instance of the copy module (one per copy of the class).
  SmallVector<hw::InstanceOp> instances;
  top.walk([&](hw::InstanceOp inst) {
    if (inst.getModuleName() == moduleName)
      instances.push_back(inst);
  });
  if (instances.empty()) {
    copy.emitError("foldsim-reconfig-region: ") << moduleName << " has no instance";
    return signalPassFailure();
  }

  // The region's output foldscout_rm.
  if (keep == "region") {
    if (value >= (int64_t(1) << std::min(63u, selType.getWidth())) || value < 0) {
      copy.emitError("foldsim-reconfig-region: value ")
          << value << " does not fit the select's " << selType.getWidth() << " bits";
      return signalPassFailure();
    }
    OpBuilder b = OpBuilder::atBlockBegin(body);
    Value c = hw::ConstantOp::create(b, copy.getLoc(), selType, value);
    sel.replaceAllUsesWith(c);
    copy.appendOutputs({{b.getStringAttr("foldscout_rm"), c}});
  } else {
    OpBuilder b(copy.getContext());
    copy.appendOutputs({{b.getStringAttr("foldscout_rm"), sel}});
  }
  unsigned rmIndex = copy.getNumOutputPorts() - 1;

  if (keep == "region") {
    // The copy module and what it instantiates, nothing else.
    llvm::SetVector<Operation *> kept;
    SmallVector<Operation *> work{copy};
    SymbolTable table(top);
    while (!work.empty()) {
      Operation *op = work.pop_back_val();
      if (!kept.insert(op))
        continue;
      op->walk([&](Operation *inner) {
        for (auto attr : inner->getAttrs()) {
          SmallVector<FlatSymbolRefAttr> refs;
          attr.getValue().walk([&](FlatSymbolRefAttr ref) { refs.push_back(ref); });
          for (auto ref : refs)
            if (Operation *def = table.lookup(ref.getValue()))
              work.push_back(def);
        }
      });
    }
    for (auto &op : llvm::make_early_inc_range(*top.getBody()))
      if (!kept.contains(&op))
        op.erase();
    return;
  }

  // The static part: each instance gives its foldscout_rm; the guard.
  for (auto &old : instances) {
    OpBuilder b(old);
    SmallVector<Value> operands(old.getOperands().begin(), old.getOperands().end());
    auto fresh = hw::InstanceOp::create(b, old.getLoc(), copy, old.getInstanceNameAttr(),
                                        operands, old.getParametersAttr(),
                                        old.getInnerSymAttr());
    fresh->setDiscardableAttrs(old->getDiscardableAttrDictionary());
    for (unsigned j = 0; j < old.getNumResults(); ++j)
      old.getResult(j).replaceAllUsesWith(fresh.getResult(j));
    old.erase();
    old = fresh;
  }
  // The guard sits where the instances are: their module holds the key port
  // and `<port>_unlisted`, the register whose high value starts no frame.
  auto parent = instances.front()->getParentOfType<hw::HWModuleOp>();
  for (auto inst : instances)
    if (inst->getParentOfType<hw::HWModuleOp>() != parent) {
      inst.emitError("foldsim-reconfig-region: the copies of ")
          << moduleName << " are in several modules";
      return signalPassFailure();
    }
  int keyArg = -1;
  for (auto [k, name] : llvm::enumerate(parent.getInputNames()))
    if (cast<StringAttr>(name).getValue() == port)
      keyArg = k;
  if (keyArg < 0) {
    parent.emitError("foldsim-reconfig-region: ")
        << parent.getModuleName() << " has no input '" << port << "'";
    return signalPassFailure();
  }
  Value key = parent.getBodyBlock()->getArgument(keyArg);
  seq::FirRegOp unlisted;
  parent.walk([&](seq::FirRegOp reg) {
    if (reg.getName() == port + "_unlisted")
      unlisted = reg;
  });
  if (!unlisted) {
    parent.emitError("foldsim-reconfig-region: no register ") << port << "_unlisted";
    return signalPassFailure();
  }
  if (key.getType() != selType) {
    parent.emitError("foldsim-reconfig-region: ")
        << port << " and " << moduleName << "." << input << " differ in type";
    return signalPassFailure();
  }
  OpBuilder b(unlisted);
  Value miss = unlisted.getNext();
  for (auto inst : instances) {
    Value differs = comb::ICmpOp::create(b, unlisted.getLoc(), comb::ICmpPredicate::ne,
                                         inst.getResult(rmIndex), key);
    miss = comb::OrOp::create(b, unlisted.getLoc(), miss, differs);
  }
  unlisted.getNextMutable().assign(miss);

  if (keep == "static") {
    OpBuilder eb(copy);
    auto ext = hw::HWModuleExternOp::create(eb, copy.getLoc(), copy.getNameAttr(),
                                            copy.getPortList());
    ext.setPrivate();
    copy.erase();
  }
  (void)ports;
}

void PadInputsPass::runOnOperation() {
  auto top = getOperation();
#ifndef FOLDSCOUT_PR
  top.emitError("foldsim-pad-inputs is FOLDSCOUT_PR's, which this foldsim is built without "
                "(cmake -DFOLDSCOUT_ENABLE=ON -DFOLDSCOUT_PR=ON)");
  return signalPassFailure();
#endif
  hw::HWModuleOp mod;
  for (auto m : top.getOps<hw::HWModuleOp>())
    if (m.getModuleName() == moduleName)
      mod = m;
  if (!mod) {
    top.emitError("foldsim-pad-inputs: no module '") << moduleName << "'";
    return signalPassFailure();
  }
  auto outputsOf = [](hw::HWModuleLike m) {
    SmallVector<std::pair<std::string, Type>> outs;
    for (auto &p : m.getPortList())
      if (p.isOutput())
        outs.push_back({p.getName().str(), p.type});
    return outs;
  };
  auto inputsOf = [](hw::HWModuleLike m) {
    llvm::MapVector<std::string, Type, std::map<std::string, unsigned>> ins;
    for (auto &p : m.getPortList())
      if (!p.isOutput())
        ins.insert({p.getName().str(), p.type});
    return ins;
  };
  auto mine = inputsOf(mod);
  llvm::MapVector<std::string, Type, std::map<std::string, unsigned>> missing;
  std::map<std::string, unsigned> where;  // each missing input's place among the inputs of the backend that has it
  SmallVector<StringRef> files;
  StringRef(like).split(files, ',', -1, false);
  for (auto path : files) {
    auto other = parseSourceFile<ModuleOp>(path, ParserConfig(&getContext()));
    if (!other) {
      top.emitError("foldsim-pad-inputs: cannot read ") << path;
      return signalPassFailure();
    }
    hw::HWModuleOp om;
    for (auto m : other->getOps<hw::HWModuleOp>())
      if (m.getModuleName() == moduleName)
        om = m;
    if (!om) {
      top.emitError("foldsim-pad-inputs: no module '") << moduleName << "' in " << path;
      return signalPassFailure();
    }
    if (outputsOf(om) != outputsOf(mod)) {
      mod.emitError("foldsim-pad-inputs: ")
          << moduleName << "'s outputs are not those of the backend in " << path
          << " (backends must have the same outputs)";
      return signalPassFailure();
    }
    unsigned index = 0;
    for (auto &[name, type] : inputsOf(om)) {
      unsigned at = index++;
      auto it = mine.find(name);
      if (it != mine.end()) {
        if (it->second != type) {
          mod.emitError("foldsim-pad-inputs: input ")
              << name << " is " << it->second << " here and " << type << " in " << path;
          return signalPassFailure();
        }
        continue;
      }
      auto [mt, fresh] = missing.insert({name, type});
      if (fresh)
        where[name] = at;
      if (!fresh && mt->second != type) {
        mod.emitError("foldsim-pad-inputs: input ") << name << " has two types among the backends";
        return signalPassFailure();
      }
    }
  }
  if (missing.empty())
    return;
  // Each at its place in the backend that has it (the union keeps one order of the ports), in that order.
  SmallVector<std::pair<unsigned, std::pair<std::string, Type>>> order;
  for (auto &[name, type] : missing)
    order.push_back({where[name], {name, type}});
  llvm::stable_sort(order, [](auto &x, auto &y) { return x.first < y.first; });
  SmallVector<unsigned> placed;
  for (auto &[at, nt] : order) {
    unsigned i = std::min<unsigned>(at, mod.getNumInputPorts());
    mod.insertInput(i, nt.first, nt.second);
    placed.push_back(i);
  }
  SmallVector<hw::InstanceOp> instances;
  top.walk([&](hw::InstanceOp inst) {
    if (inst.getModuleName() == moduleName)
      instances.push_back(inst);
  });
  for (auto old : instances) {
    OpBuilder b(old);
    SmallVector<Value> operands(old.getOperands().begin(), old.getOperands().end());
    for (auto [k, ant] : llvm::enumerate(order)) {
      auto &[name, type] = ant.second;
      int64_t bits = hw::getBitWidth(type);
      if (bits <= 0) {
        old.emitError("foldsim-pad-inputs: input ") << name << " of " << type << " has no width";
        return signalPassFailure();
      }
      Value zero = hw::ConstantOp::create(b, old.getLoc(), b.getIntegerType(bits), 0);
      if (type != zero.getType())
        zero = hw::BitcastOp::create(b, old.getLoc(), type, zero);
      operands.insert(operands.begin() + placed[k], zero);
    }
    auto fresh = hw::InstanceOp::create(b, old.getLoc(), mod, old.getInstanceNameAttr(), operands,
                                        old.getParametersAttr(), old.getInnerSymAttr());
    fresh->setDiscardableAttrs(old->getDiscardableAttrDictionary());
    for (unsigned j = 0; j < old.getNumResults(); ++j)
      old.getResult(j).replaceAllUsesWith(fresh.getResult(j));
    old.erase();
  }
  llvm::errs() << "foldsim-pad-inputs: " << moduleName << ":";
  for (auto &[name, type] : missing)
    llvm::errs() << " " << name << " (" << type << ")";
  llvm::errs() << ", unread, zero at its " << instances.size() << " instance(s)\n";
}
