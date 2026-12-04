//===- Observers.cpp - observers of the target ----------------------------===//
//
// Part of the foldsim project, under the Apache License v2.0 with LLVM Exceptions.
// See https://llvm.org/LICENSE.txt for license information.
// SPDX-License-Identifier: Apache-2.0 WITH LLVM-exception
//
//===----------------------------------------------------------------------===//
//
// FOLDSIM_PROFILE: the observers' helpers (foldsim/Observers.h) and the two
// passes on them, `foldsim-observers` (the check that the target reads none,
// and each model's target-cycle counter) and `foldsim-strip-observers` (the
// design without them). See Passes.td.
//
//===----------------------------------------------------------------------===//

#include "foldsim/Observers.h"
#include "foldsim/Passes.h"
#include "circt/Dialect/Comb/CombOps.h"
#include "circt/Dialect/HW/HWOps.h"
#include "circt/Dialect/SV/SVAttributes.h"
#include "circt/Dialect/Seq/SeqOps.h"
#include "mlir/Interfaces/SideEffectInterfaces.h"
#include "mlir/IR/SymbolTable.h"
#include "mlir/Pass/Pass.h"
#include "llvm/ADT/DenseSet.h"
#include "llvm/ADT/SmallVector.h"
#include "llvm/ADT/StringSet.h"
#include "llvm/ADT/StringMap.h"
#include "llvm/Support/MemoryBuffer.h"
#include "llvm/Support/JSON.h"

namespace foldsim {
#define GEN_PASS_DEF_OBSERVERS
#define GEN_PASS_DEF_STRIPOBSERVERS
#include "foldsim/Passes.h.inc"
} // namespace foldsim

using namespace mlir;
using namespace circt;

#ifdef FOLDSIM_PROFILE

std::optional<foldsim::ObserverName> foldsim::parseObserver(StringRef name) {
  // (The last component follows the last `/` of flattening or `.` of a
  // generate scope, which the import joins to a name by `.`: `g_deep.foldsim_
  // obs_acc__pops`. A pass that splits an aggregate register names its
  // elements by `[i]` and `.field` after the label: `foldsim_obs_aux__hold[0]`,
  // an observer of the kind still. A `/` after the prefix is a name inside an
  // observer module's instance, `foldsim_obs_mod__gm/gap`: no observer.)
  size_t at = name.rfind(kObserverPrefix);
  if (at == StringRef::npos || (at && name[at - 1] != '/' && name[at - 1] != '.'))
    return std::nullopt;
  StringRef path = at ? name.take_front(at - 1) : StringRef();
  StringRef last = name.drop_front(at + kObserverPrefix.size());
  if (last.contains('/'))
    return std::nullopt;
  auto [kind, label] = last.split("__");
  auto word = [](StringRef s, bool lower) {
    return !s.empty() && llvm::all_of(s, [&](char c) {
      return llvm::isDigit(c) || (c >= 'a' && c <= 'z') ||
             (!lower && ((c >= 'A' && c <= 'Z') || c == '_'));
    });
  };
  // (The label, then its elements: `[digits]` or `.word`.)
  size_t end = label.find_first_of("[.");
  StringRef elements = end == StringRef::npos ? StringRef() : label.drop_front(end);
  if (!word(kind, true) || !word(label.take_front(end), false))
    return std::nullopt;
  while (!elements.empty()) {
    StringRef rest;
    if (elements.consume_front("[")) {
      size_t close = elements.find(']');
      StringRef index = elements.take_front(close);
      if (close == StringRef::npos || index.empty() || !llvm::all_of(index, llvm::isDigit))
        return std::nullopt;
      rest = elements.drop_front(close + 1);
    } else if (elements.consume_front(".")) {
      size_t next = elements.find_first_of("[.");
      if (!word(elements.take_front(next), false))
        return std::nullopt;
      rest = next == StringRef::npos ? StringRef() : elements.drop_front(next);
    } else {
      return std::nullopt;
    }
    elements = rest;
  }
  return ObserverName{path.str(), kind.str(), label.str()};
}

std::optional<StringRef> foldsim::misnamedObserver(Operation *op) {
  std::optional<StringRef> name;
  if (auto reg = dyn_cast<seq::FirRegOp>(op))
    name = reg.getName();
  else if (auto wire = dyn_cast<hw::WireOp>(op))
    name = wire.getName();
  // (Only the last `/` component: an observer module's private state is
  // named under its instance, `foldsim_obs_mod__gm/gap`, and is no observer.)
  if (!name || !name->drop_front(name->rfind('/') + 1).contains(kObserverPrefix) ||
      parseObserver(*name))
    return std::nullopt;
  return name;
}

std::string foldsim::observerName(StringRef kind, StringRef label) {
  return (kObserverPrefix + kind + "__" + label).str();
}

std::optional<foldsim::ObserverName> foldsim::watchedOf(Operation *op) {
  if (auto reg = dyn_cast<seq::FirRegOp>(op))
    if (auto name = parseObserver(reg.getName()); name && name->kind == "reg")
      return name;
  return std::nullopt;
}

std::optional<foldsim::ObserverName> foldsim::observerOf(Operation *op) {
  if (auto reg = dyn_cast<seq::FirRegOp>(op)) {
    auto name = parseObserver(reg.getName());
    // (A watched register is the target's.)
    return name && name->kind == "reg" ? std::nullopt : name;
  }
  if (auto wire = dyn_cast<hw::WireOp>(op))
    if (auto name = wire.getName())
      return parseObserver(*name);
  return std::nullopt;
}

/// A register of `type`, zero at the simulator's reset, its next value to be
/// set.
static seq::FirRegOp observerReg(OpBuilder &b, Location loc, Value clock, Type type,
                                 StringRef kind, StringRef label) {
  auto bits = b.getIntegerType(hw::getBitWidth(type));
  Value zero = hw::ConstantOp::create(b, loc, bits, 0);
  if (type != bits)
    zero = hw::BitcastOp::create(b, loc, type, zero);
  return seq::FirRegOp::create(b, loc, zero, clock,
                               b.getStringAttr(foldsim::observerName(kind, label)),
                               hw::InnerSymAttr{}, b.getIntegerAttr(bits, 0));
}

/// `v` at `width` bits: zero-extended, or its low bits.
static Value fit(OpBuilder &b, Location loc, Value v, unsigned width) {
  unsigned w = hw::getBitWidth(v.getType());
  if (!isa<IntegerType>(v.getType()))
    v = hw::BitcastOp::create(b, loc, b.getIntegerType(w), v);
  if (w == width)
    return v;
  if (w > width)
    return comb::ExtractOp::create(b, loc, b.getIntegerType(width), v, 0);
  return comb::ConcatOp::create(
      b, loc, hw::ConstantOp::create(b, loc, APInt::getZero(width - w)), v);
}

Value foldsim::addAccumulator(OpBuilder &b, Location loc, Value clock, Value event,
                              StringRef label, unsigned width, StringRef kind) {
  auto reg = observerReg(b, loc, clock, b.getIntegerType(width), kind, label);
  reg->setOperand(0, comb::AddOp::create(b, loc, reg, fit(b, loc, event, width)));
  return reg;
}

Value foldsim::addValue(OpBuilder &b, Location loc, Value clock, Value signal,
                        StringRef label) {
  unsigned width = hw::getBitWidth(signal.getType());
  auto reg = observerReg(b, loc, clock, b.getIntegerType(width), "val", label);
  reg->setOperand(0, fit(b, loc, signal, width));
  return reg;
}

Value foldsim::addExtreme(OpBuilder &b, Location loc, Value clock, Value signal,
                          StringRef label, bool max) {
  unsigned width = hw::getBitWidth(signal.getType());
  auto reg = observerReg(b, loc, clock, b.getIntegerType(width), max ? "max" : "min", label);
  Value v = fit(b, loc, signal, width);
  // The smallest is kept as the largest of the inverted signal.
  if (!max)
    v = comb::XorOp::create(b, loc, v, hw::ConstantOp::create(b, loc, APInt::getAllOnes(width)));
  Value more = comb::ICmpOp::create(b, loc, comb::ICmpPredicate::ugt, v, reg);
  reg->setOperand(0, comb::MuxOp::create(b, loc, more, v, reg));
  return reg;
}

void foldsim::addHistogram(OpBuilder &b, Location loc, Value clock, Value signal,
                           Value valid, ArrayRef<uint64_t> upperBounds, StringRef label,
                           unsigned width) {
  unsigned w = hw::getBitWidth(signal.getType());
  Value v = fit(b, loc, signal, w);
  Value above;
  auto i1 = b.getI1Type();
  for (unsigned k = 0; k <= upperBounds.size(); ++k) {
    Value in = valid ? valid : Value(hw::ConstantOp::create(b, loc, i1, 1));
    if (above)
      in = comb::AndOp::create(b, loc, in, above);
    if (k < upperBounds.size()) {
      Value bound = hw::ConstantOp::create(b, loc, APInt(w, upperBounds[k]));
      in = comb::AndOp::create(
          b, loc, in, comb::ICmpOp::create(b, loc, comb::ICmpPredicate::ule, v, bound));
      above = comb::ICmpOp::create(b, loc, comb::ICmpPredicate::ugt, v, bound);
    }
    addAccumulator(b, loc, clock, in, label, width, ("hist" + Twine(k)).str());
  }
}

Value foldsim::addAux(OpBuilder &b, Location loc, Value clock, Type type, StringRef label) {
  return observerReg(b, loc, clock, type, "aux", label);
}

void foldsim::setAuxNext(Value aux, Value next) {
  aux.getDefiningOp()->setOperand(0, next);
}

Value foldsim::addObserverWire(OpBuilder &b, Location loc, Value v, StringRef kind,
                               StringRef label) {
  auto wire = hw::WireOp::create(b, loc, v, observerName(kind, label));
  sv::addSVAttributes(wire, {sv::SVAttributeAttr::get(b.getContext(), kObserverWireAttr)});
  return wire;
}

Value foldsim::addHostInput(OpBuilder &b, Location loc, Type type, StringRef label) {
  Value zero = hw::ConstantOp::create(b, loc, type, 0);
  return addObserverWire(b, loc, zero, "hin", label);
}

std::pair<Operation *, Operation *> foldsim::observerReader(hw::HWModuleOp module) {
  // From each observer, through logic: every reader must be an observer.
  llvm::DenseSet<Operation *> seen;
  for (auto &op : *module.getBodyBlock()) {
    if (!isObserver(&op))
      continue;
    SmallVector<Operation *> work{&op};
    while (!work.empty()) {
      Operation *at = work.pop_back_val();
      for (Operation *user : at->getUsers()) {
        if (isObserver(user) || !seen.insert(user).second)
          continue;
        // Logic passes an observer's value on; anything else (a register, a
        // memory's port, an instance, the module's output) is the target's.
        bool logic = !user->getNumRegions() && user->getNumResults() &&
                     !isa<seq::FirRegOp, seq::CompRegOp, seq::CompRegClockEnabledOp,
                          seq::FirMemOp, seq::FirMemReadOp, seq::FirMemReadWriteOp,
                          hw::InstanceOp>(user) &&
                     isMemoryEffectFree(user);
        if (!logic)
          return {user, &op};
        work.push_back(user);
      }
    }
  }
  return {nullptr, nullptr};
}

namespace {

struct ObserversPass : public foldsim::impl::ObserversBase<ObserversPass> {
  using ObserversBase::ObserversBase;
  void runOnOperation() override {
    if (tickBits < 1 || tickBits > 20) {
      getOperation().emitError("foldsim-observers: tick-bits is 1 to 20");
      return signalPassFailure();
    }
    for (auto module : getOperation().getOps<hw::HWModuleOp>()) {
      // (Pins of observer registers through a canonicalizer: taken off.)
      module.walk([](seq::FirRegOp reg) {
        if (auto sym = reg.getInnerSymAttr();
            sym && sym.getSymName() && sym.getSymName().getValue().starts_with(foldsim::kObserverPin))
          reg.setInnerSymAttr(hw::InnerSymAttr{});
      });
      Value clock;
      bool hasTick = false, any = false;
      llvm::StringSet<> names;
      for (auto &op : *module.getBodyBlock()) {
        if (auto bad = foldsim::misnamedObserver(&op)) {
          op.emitError("profile: ") << module.getName() << ": '" << *bad
                                    << "' is named like an observer but not by the rule "
                                       "(foldsim_obs_<kind>__<label> after the last '/' or '.')";
          return signalPassFailure();
        }
        auto name = foldsim::observerOf(&op);
        if (!name && foldsim::watchedOf(&op)) {
          // The target's register, sampled: all it needs is the module's
          // target cycle.
          any = true;
          if (!clock)
            clock = cast<seq::FirRegOp>(op).getClk();
          if (!names.insert(cast<seq::FirRegOp>(op).getName()).second) {
            op.emitError("profile: ") << module.getName() << ": two registers named '"
                                      << cast<seq::FirRegOp>(op).getName() << "'";
            return signalPassFailure();
          }
        }
        if (!name)
          continue;
        any = true;
        StringRef full = isa<seq::FirRegOp>(op) ? cast<seq::FirRegOp>(op).getName()
                                                : *cast<hw::WireOp>(op).getName();
        if (!names.insert(full).second) {
          op.emitError("profile: ") << module.getName() << ": two observers named '" << full << "'";
          return signalPassFailure();
        }
        if (name->kind == "tick")
          hasTick = true;
        if (auto reg = dyn_cast<seq::FirRegOp>(op)) {
          if (!clock)
            clock = reg.getClk();
          if (reg.getClk() != clock || reg.getReset()) {
            op.emitError("profile: ") << module.getName() << ": observer '" << full
                                      << "' is on another clock than the module's other "
                                         "observers, or has a reset";
            return signalPassFailure();
          }
        }
      }
      if (!any)
        continue;
      if (auto [reader, observer] = foldsim::observerReader(module); reader) {
        auto name = isa<seq::FirRegOp>(observer) ? cast<seq::FirRegOp>(observer).getName()
                                                 : *cast<hw::WireOp>(observer).getName();
        auto diag = reader->emitError("profile: ")
                    << module.getName() << ": the target reads observer '" << name << "'";
        if (auto reg = dyn_cast<seq::FirRegOp>(reader))
          diag << " (register '" << reg.getName() << "')";
        return signalPassFailure();
      }
      if (!clock)
        for (auto reg : module.getBodyBlock()->getOps<seq::FirRegOp>()) {
          clock = reg.getClk();
          break;
        }
      if (!clock) {
        module.emitError("profile: ") << module.getName()
                                      << ": observers in a module with no register (no clock)";
        return signalPassFailure();
      }
      ++numModules;
      if (hasTick)
        continue;
      // The model's target cycle: an accumulator of one.
      auto b = OpBuilder::atBlockTerminator(module.getBodyBlock());
      foldsim::addAccumulator(b, module.getLoc(), clock,
                              hw::ConstantOp::create(b, module.getLoc(), b.getI1Type(), 1),
                              "t", tickBits, "tick");
    }
  }
};

struct StripObserversPass : public foldsim::impl::StripObserversBase<StripObserversPass> {
  using StripObserversBase::StripObserversBase;
  void runOnOperation() override {
    // `names`: each watched register's RTL name, by its name here.
    llvm::StringMap<std::string> rtlOf;
    if (!names.empty()) {
      auto text = llvm::MemoryBuffer::getFile(names);
      auto json = text ? llvm::json::parse((*text)->getBuffer())
                       : llvm::Expected<llvm::json::Value>(llvm::createStringError("unreadable"));
      auto *list = json ? json->getAsArray() : nullptr;
      if (!list) {
        if (!json)
          llvm::consumeError(json.takeError());
        getOperation().emitError("foldsim-strip-observers: names: cannot read ") << names;
        return signalPassFailure();
      }
      for (auto &entry : *list)
        if (auto *e = entry.getAsObject(); e && e->getString("kind") == "reg")
          if (auto name = e->getString("name"), rtl = e->getString("rtl"); name && rtl)
            rtlOf[*name] = rtl->str();
    }
    if (!rtlOf.empty())
      getOperation().walk([&](seq::FirRegOp reg) {
        if (auto it = rtlOf.find(reg.getName()); it != rtlOf.end() && foldsim::watchedOf(reg))
          reg.setName(it->second);
      });
    // Run-time inputs (`foldsim.runtime_inputs`) that only observers read --
    // a size's bit that an observer some values lack is held at zero by
    // (foldsim-generalize-sizes) -- by module: the observers' too.
    llvm::DenseMap<Operation *, SmallVector<unsigned>> theirs;
    for (auto module : getOperation().getOps<hw::HWModuleOp>()) {
      auto *body = module.getBodyBlock();
      SmallVector<Operation *> observers;
      for (auto &op : *body)
        if (foldsim::isObserver(&op))
          observers.push_back(&op);
      if (observers.empty())
        continue;
      llvm::StringSet<> runtime;
      if (auto list = module->getAttrOfType<ArrayAttr>("foldsim.runtime_inputs"))
        for (auto entry : list.getAsValueRange<StringAttr>())
          runtime.insert(entry.split('=').first);
      SmallVector<unsigned> read;
      for (auto [i, name] : llvm::enumerate(module.getInputNames()))
        if (runtime.contains(cast<StringAttr>(name).getValue()) &&
            !body->getArgument(i).use_empty())
          read.push_back(unsigned(i));
      if (auto [reader, observer] = foldsim::observerReader(module); reader) {
        reader->emitError("profile: ") << module.getName() << ": the target reads an observer";
        return signalPassFailure();
      }
      // The observers, the logic between them, then the logic only they
      // read.
      llvm::DenseSet<Operation *> dead(observers.begin(), observers.end());
      SmallVector<Operation *> work(observers.begin(), observers.end());
      while (!work.empty())
        for (Operation *user : work.pop_back_val()->getUsers())
          if (dead.insert(user).second)
            work.push_back(user);
      SmallVector<Operation *> inputs;
      for (Operation *op : dead)
        for (Value operand : op->getOperands())
          if (auto *def = operand.getDefiningOp(); def && !dead.contains(def))
            inputs.push_back(def);
      for (Operation *op : dead)
        op->dropAllReferences();
      for (Operation *op : dead)
        op->erase();
      numRemoved += dead.size();
      llvm::DenseSet<Operation *> gone;
      while (!inputs.empty()) {
        Operation *op = inputs.pop_back_val();
        if (gone.contains(op) || !op->use_empty() || op->getNumRegions() ||
            op->getBlock() != body || !op->getNumResults() ||
            isa<seq::FirRegOp, seq::CompRegOp, seq::CompRegClockEnabledOp, seq::FirMemOp,
                hw::InstanceOp>(op) ||
            !isMemoryEffectFree(op))
          continue;
        for (Value operand : op->getOperands())
          if (auto *def = operand.getDefiningOp())
            inputs.push_back(def);
        gone.insert(op);
        op->erase();
        ++numRemoved;
      }
      for (unsigned i : read)
        if (body->getArgument(i).use_empty())
          theirs[module].push_back(i);
    }
    if (theirs.empty())
      return;
    // Those inputs gone, from each module, its run-time inputs' list and
    // its instances.
    SmallVector<hw::InstanceOp> instances;
    getOperation().walk([&](hw::InstanceOp inst) {
      auto *def = SymbolTable::lookupNearestSymbolFrom(inst, inst.getModuleNameAttr());
      if (def && theirs.count(def))
        instances.push_back(inst);
    });
    for (auto &[op, erased] : theirs) {
      auto module = cast<hw::HWModuleOp>(op);
      llvm::StringSet<> names;
      for (unsigned i : erased)
        names.insert(module.getInputName(i));
      SmallVector<Attribute> kept;
      for (auto entry : module->getAttrOfType<ArrayAttr>("foldsim.runtime_inputs"))
        if (!names.contains(cast<StringAttr>(entry).getValue().split('=').first))
          kept.push_back(entry);
      module->setAttr("foldsim.runtime_inputs", ArrayAttr::get(&getContext(), kept));
      module.modifyPorts({}, {}, erased, {});
      for (unsigned i : llvm::reverse(erased))
        module.getBodyBlock()->eraseArgument(i);
    }
    for (auto old : instances) {
      auto *def = SymbolTable::lookupNearestSymbolFrom(old, old.getModuleNameAttr());
      auto &erased = theirs[def];
      SmallVector<Value> operands;
      for (auto [j, operand] : llvm::enumerate(old.getOperands()))
        if (!llvm::is_contained(erased, unsigned(j)))
          operands.push_back(operand);
      OpBuilder b(old);
      auto fresh = hw::InstanceOp::create(b, old.getLoc(), def, old.getInstanceNameAttr(), operands,
                                          old.getParametersAttr(), old.getInnerSymAttr());
      fresh->setDiscardableAttrs(old->getDiscardableAttrDictionary());
      old->replaceAllUsesWith(fresh->getResults());
      old.erase();
    }
  }
};

} // namespace

#else // !FOLDSIM_PROFILE

namespace {
struct ObserversPass : public foldsim::impl::ObserversBase<ObserversPass> {
  using ObserversBase::ObserversBase;
  void runOnOperation() override {
    getOperation().emitError("foldsim-observers is FOLDSIM_PROFILE's, which this foldsim is "
                             "built without (cmake -DFOLDSIM_PROFILE=ON)");
    signalPassFailure();
  }
};
struct StripObserversPass : public foldsim::impl::StripObserversBase<StripObserversPass> {
  using StripObserversBase::StripObserversBase;
  void runOnOperation() override {
    getOperation().emitError("foldsim-strip-observers is FOLDSIM_PROFILE's, which this foldsim "
                             "is built without (cmake -DFOLDSIM_PROFILE=ON)");
    signalPassFailure();
  }
};
} // namespace

#endif // FOLDSIM_PROFILE
