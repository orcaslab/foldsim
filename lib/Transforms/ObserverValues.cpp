//===- ObserverValues.cpp - an observer of some values of an enable -------===//
//
// Part of the foldsim project, under the Apache License v2.0 with LLVM Exceptions.
// See https://llvm.org/LICENSE.txt for license information.
// SPDX-License-Identifier: Apache-2.0 WITH LLVM-exception
//
//===----------------------------------------------------------------------===//
//
// foldsim-observer-values (FOLDSIM_PROFILE with FoldScout's run-time
// enables): in the design united over the values of an enable
// (foldsim-union-alternatives), an observer of a united module that some of
// the module's values have and others do not -- a counter in one backend of a
// class, or a label two backends share and a third lacks -- is zero while a
// value that lacks it is selected.
//
// Why. The union keeps every value's body side by side; a register that only
// some values have computes something at the others too (from their inputs
// and the state of bodies nothing reads), which the target never reads and
// which is harmless -- but an observer is sampled: its row field would carry
// that value at the others, and the RTL elaborated there has no such
// register. Held at zero it reports nothing, and where the select is a
// constant (a backend's partial region, foldsim-reconfig-region keep=region)
// the canonicalizer makes it a constant and takes out the other values'
// logic it read: each region holds its own backend's observers alone, and
// the row's other fields are constant zero in it.
//
// Which values have an observer: the values whose design (the files of
// `values`, as the union read them) has a register of its name in the
// module of that name. An observer no value's design has (one a pass made
// on the united design, such as a lifted counter) is left alone. The
// register's next value (and its reset value, where it has one) becomes
// `sel in values ? next : 0`, sel the module's input `foldscout_<param>` or,
// in the top, the selector instance's output. The target reads no observer
// and every check of the union strips them, so no check changes.
//
// A live observer wire (a trace record's valid or field, a trigger's start or
// stop, an assert's failure: the copy's live tap) is held the same way: its
// input becomes `sel in values ? input : 0`.
//
// `report`: a JSON file {"param": P, "modules": {module: {observer: [values]}},
// "registers": {module: {register: [values]}}} of the observers so held, for
// the driver's profile fields ("values"), and of the united modules' other
// registers that only some values have (for a counter foldsim-lift-counters
// makes an observer of later: its field's values, not held).
//
//===----------------------------------------------------------------------===//

#include "foldsim/Observers.h"
#include "foldsim/Passes.h"
#include "circt/Dialect/SV/SVDialect.h"
#include "circt/Dialect/Comb/CombOps.h"
#include "circt/Dialect/HW/HWOps.h"
#include "circt/Dialect/Seq/SeqOps.h"
#include "mlir/IR/BuiltinOps.h"
#include "mlir/Parser/Parser.h"
#include "mlir/Pass/Pass.h"
#include "llvm/Support/FormatVariadic.h"
#include "llvm/Support/JSON.h"
#include "llvm/Support/raw_ostream.h"
#include <map>
#include <set>

namespace foldsim {
#define GEN_PASS_DEF_OBSERVERVALUES
#include "foldsim/Passes.h.inc"
} // namespace foldsim

using namespace mlir;
using namespace circt;

namespace {
/// A live observer wire (foldsim/Observers.h): sampled by the copy's tap
/// as it is, so held at zero as a register is.
bool isLive(hw::WireOp wire) {
  auto obs = wire.getName() ? foldsim::parseObserver(*wire.getName()) : std::nullopt;
  return obs && (obs->kind == "trv" || obs->kind == "trf" || obs->kind == "trg" ||
                 obs->kind == "asf");
}

struct ObserverValuesPass
    : public foldsim::impl::ObserverValuesBase<ObserverValuesPass> {
  using ObserverValuesBase::ObserverValuesBase;
  void runOnOperation() override;
};
} // namespace

void ObserverValuesPass::runOnOperation() {
  auto top = getOperation();
#if !defined(FOLDSIM_PROFILE) || !defined(FOLDSCOUT_ENABLE)
  top.emitError("foldsim-observer-values is FOLDSIM_PROFILE's under FoldScout's run-time "
                "enables, which this foldsim is built without (cmake -DFOLDSIM_PROFILE=ON "
                "-DFOLDSCOUT_ENABLE=ON)");
  return signalPassFailure();
#else
  // Each value's design: module -> its observer registers' names; and its
  // other registers' (for `report`'s "registers").
  std::map<int64_t, std::map<std::string, std::set<std::string>>> has, hasRegs;
  SmallVector<StringRef> items;
  StringRef(values).split(items, ',', -1, false);
  for (auto item : items) {
    auto [key, path] = item.split('=');
    int64_t v;
    if (key.getAsInteger(10, v) || path.empty()) {
      top.emitError("foldsim-observer-values: values: '") << item << "' is not VALUE=FILE";
      return signalPassFailure();
    }
    auto design = parseSourceFile<ModuleOp>(path, ParserConfig(&getContext()));
    if (!design) {
      top.emitError("foldsim-observer-values: cannot read ") << path;
      return signalPassFailure();
    }
    auto &mods = has[v];
    for (auto m : design->getOps<hw::HWModuleOp>()) {
      auto &regs = mods[m.getModuleName().str()];
      auto &others = hasRegs[v][m.getModuleName().str()];
      m.walk([&](seq::FirRegOp reg) {
        (foldsim::isObserver(reg) ? regs : others).insert(reg.getName().str());
      });
      // (And its live observer wires: a trace record, a trigger's start or
      // stop, an assert's failure -- the copy's live tap.)
      m.walk([&](hw::WireOp wire) {
        if (isLive(wire))
          regs.insert(wire.getName()->str());
      });
    }
  }

  llvm::json::Object report, registers;
  unsigned held = 0;
  for (auto mod : top.getOps<hw::HWModuleOp>()) {
    auto unionOf = mod->getAttrOfType<StringAttr>("foldscout.union");
    auto modValues = mod->getAttrOfType<ArrayAttr>("foldscout.values");
    if (!unionOf || unionOf.getValue() != param || !modValues)
      continue;
    std::string name = mod.getModuleName().str();
    // The selected value: the module's input, or (the top) the selector's output.
    Value sel;
    for (auto [k, port] : llvm::enumerate(mod.getInputNames()))
      if (cast<StringAttr>(port).getValue() == "foldscout_" + param)
        sel = mod.getBodyBlock()->getArgument(k);
    if (!sel)
      mod.walk([&](hw::InstanceOp inst) {
        auto *def = SymbolTable::lookupNearestSymbolFrom(inst, inst.getModuleNameAttr());
        if (def && def->getAttrOfType<StringAttr>("foldscout.selector") &&
            def->getAttrOfType<StringAttr>("foldscout.selector").getValue() == param &&
            inst.getNumResults() == 1)
          sel = inst.getResult(0);
      });
    llvm::json::Object mine;
    SmallVector<Operation *> regs;
    mod.walk([&](seq::FirRegOp reg) {
      if (foldsim::isObserver(reg))
        regs.push_back(reg);
    });
    mod.walk([&](hw::WireOp wire) {
      if (isLive(wire))
        regs.push_back(wire);
    });
    for (auto *op : regs) {
      auto reg = dyn_cast<seq::FirRegOp>(op);
      auto wire = dyn_cast<hw::WireOp>(op);
      std::string rname = reg ? reg.getName().str() : wire.getName()->str();
      SmallVector<int64_t> in;
      unsigned of = 0;
      for (auto attr : modValues.getAsRange<IntegerAttr>()) {
        int64_t v = attr.getInt();
        auto at = has.find(v);
        if (at == has.end()) {
          mod.emitError("foldsim-observer-values: no design of ")
              << param << "=" << v << " (values)";
          return signalPassFailure();
        }
        ++of;
        auto m = at->second.find(name);
        if (m != at->second.end() && m->second.count(rname))
          in.push_back(v);
      }
      // (In every value's design: nothing to hold. In none: not the
      // values' own; left as it is.)
      if (in.empty() || in.size() == of)
        continue;
      if (!sel) {
        mod.emitError("foldsim-observer-values: ")
            << name << ": no select of " << param << " (an input foldscout_" << param
            << " or the selector's output) for its observer " << rname;
        return signalPassFailure();
      }
      OpBuilder b(op);
      Location loc = op->getLoc();
      auto selType = cast<IntegerType>(sel.getType());
      Value ours = hw::ConstantOp::create(b, loc, b.getI1Type(), 0);
      for (int64_t v : in) {
        Value c = hw::ConstantOp::create(b, loc, selType, v);
        Value eq = comb::ICmpOp::create(b, loc, comb::ICmpPredicate::eq, sel, c);
        ours = comb::OrOp::create(b, loc, ours, eq);
      }
      Type type = op->getResult(0).getType();
      auto bits = hw::getBitWidth(type);
      if (bits <= 0) {
        op->emitError("foldsim-observer-values: observer ") << rname << " has no width";
        return signalPassFailure();
      }
      auto zeroOf = [&]() -> Value {
        Value z = hw::ConstantOp::create(b, loc, b.getIntegerType(bits), 0);
        if (z.getType() != type)
          z = hw::BitcastOp::create(b, loc, type, z);
        return z;
      };
      if (wire) {
        wire.getInputMutable().assign(
            comb::MuxOp::create(b, loc, ours, wire.getInput(), zeroOf()));
      } else {
        reg.getNextMutable().assign(
            comb::MuxOp::create(b, loc, ours, reg.getNext(), zeroOf()));
        if (reg.getResetValue())
          reg.getResetValueMutable().assign(
              comb::MuxOp::create(b, loc, ours, reg.getResetValue(), zeroOf()));
      }
      llvm::json::Array vs;
      for (int64_t v : in)
        vs.push_back(v);
      mine[rname] = std::move(vs);
      ++held;
    }
    if (!mine.empty())
      report[name] = std::move(mine);
    // The module's other registers some values have and others lack, and
    // their values: a register a later pass makes an observer of in place
    // (foldsim-lift-counters: a design's counter, which the target may read
    // and so is not held) is the RTL's at those values alone; at the others
    // it is a body nothing reads, on the inputs the selected body has
    // (`registers`, for the driver's profile fields: "values", not held).
    llvm::json::Object theirs;
    mod.walk([&](seq::FirRegOp reg) {
      if (foldsim::isObserver(reg))
        return;
      std::string rname = reg.getName().str();
      llvm::json::Array in;
      unsigned of = 0;
      for (auto attr : modValues.getAsRange<IntegerAttr>()) {
        ++of;
        auto &mods = hasRegs[attr.getInt()];
        auto m = mods.find(name);
        if (m != mods.end() && m->second.count(rname))
          in.push_back(attr.getInt());
      }
      if (!in.empty() && in.size() < of)
        theirs[rname] = std::move(in);
    });
    if (!theirs.empty())
      registers[name] = std::move(theirs);
  }
  if (!reportFile.empty()) {
    std::error_code ec;
    llvm::raw_fd_ostream file(reportFile, ec);
    if (ec) {
      top.emitError("foldsim-observer-values: cannot write ") << reportFile;
      return signalPassFailure();
    }
    file << llvm::formatv("{0:1}", llvm::json::Value(llvm::json::Object{
                                       {"param", param}, {"modules", std::move(report)},
                                       {"registers", std::move(registers)}}))
         << "\n";
  }
  llvm::errs() << "foldsim-observer-values: " << held << " observer(s) of some values of "
               << param << " held at zero at the others\n";
#endif
}
