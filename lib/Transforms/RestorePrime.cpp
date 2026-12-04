//===- RestorePrime.cpp - A target input that holds every state element ---===//
//
// `foldsim-restore-prime` (state restore, C10): the design gains an input
// `port` (1 bit) on its top, passed down to every module that keeps state;
// while it is 1, every register keeps its value (its next value is itself,
// its reset is off), no memory is written and no registered read takes a new
// word. While it is 0 the design is the design.
//
// Why: a static simulator keeps, besides the target's state, values that are
// a function of it from one frame to the next (an early output is written at
// its producer's state pass for the next frame; an output token of the next
// cycle is pushed with it). After its stores are written with a snapshot (the
// restore engine, foldsim-snapshot-restore), one target cycle with the input
// at 1 makes the simulator compute all of those from the restored state by
// its own logic, whatever form they take, and leaves the state as it is: the
// next target cycle is the snapshot's. The host discards that cycle's output
// tokens.
//
// Refused by name: an instance of a module without a body (its state is not
// the design's to hold), an asynchronous reset, read-write memory ports and
// state of a form this pass does not know.
//
//===----------------------------------------------------------------------===//

#include "foldsim/Passes.h"
#include "circt/Dialect/Comb/CombOps.h"
#include "circt/Dialect/HW/HWOps.h"
#include "circt/Dialect/Seq/SeqOps.h"
#include "mlir/Pass/Pass.h"
#include "mlir/IR/IRMapping.h"
#include "llvm/ADT/StringMap.h"
#include "llvm/Support/FormatVariadic.h"
#include "llvm/Support/JSON.h"
#include "llvm/Support/raw_ostream.h"
#include <set>

namespace foldsim {
#define GEN_PASS_DEF_RESTOREPRIME
#include "foldsim/Passes.h.inc"
} // namespace foldsim

using namespace mlir;
using namespace circt;

namespace {
struct RestorePrimePass
    : public foldsim::impl::RestorePrimeBase<RestorePrimePass> {
  using RestorePrimeBase::RestorePrimeBase;
  void runOnOperation() override;
};
} // namespace

void RestorePrimePass::runOnOperation() {
  auto root = getOperation();
  bool failed = false;
  auto fail = [&](Operation *at, const Twine &why) {
    at->emitError("foldsim-restore-prime: ") << why;
    failed = true;
  };
  llvm::StringMap<hw::HWModuleOp> modules;
  llvm::StringMap<Operation *> externs;
  for (auto &op : *root.getBody()) {
    if (auto m = dyn_cast<hw::HWModuleOp>(op))
      modules[m.getName()] = m;
    else if (auto e = dyn_cast<hw::HWModuleExternOp>(op))
      externs[e.getName()] = &op;
  }
  auto topIt = modules.find(top);
  if (topIt == modules.end()) {
    root.emitError("foldsim-restore-prime: no module '") << top << "'";
    return signalPassFailure();
  }

  // The modules that keep state, themselves or below them.
  llvm::StringMap<bool> needs;
  auto isState = [](Operation &op) {
    return isa<seq::FirRegOp, seq::CompRegOp, seq::CompRegClockEnabledOp, seq::FirMemOp>(op);
  };
  for (auto &e : modules)
    needs[e.getKey()] = llvm::any_of(*e.getValue().getBodyBlock(), isState);
  for (bool changed = true; changed;) {
    changed = false;
    for (auto &e : modules) {
      StringRef name = e.getKey();
      if (needs[name])
        continue;
      for (auto inst : e.getValue().getBodyBlock()->getOps<hw::InstanceOp>())
        if (needs.lookup(inst.getModuleName()) || externs.count(inst.getModuleName())) {
          needs[name] = changed = true;
          break;
        }
    }
  }
  needs[top] = true;

  auto *ctx = &getContext();
  auto i1 = IntegerType::get(ctx, 1);
  llvm::StringMap<Value> primeOf;
  // Per module, each memory's registered reads under the hold: read again
  // (a retimed register) or kept (the report).
  llvm::json::Object readsOf, throughOf;
  for (auto &e : modules) {
    StringRef name = e.getKey();
    hw::HWModuleOp m = e.getValue();
    if (!needs[name])
      continue;
    for (auto p : m.getPortList())
      if (p.getName() == port) {
        fail(m, "module " + name + " has a port '" + port + "' already");
        return signalPassFailure();
      }
    primeOf[name] = m.appendInput(port, i1).second;
  }

  for (auto &e : modules) {
    StringRef name = e.getKey();
    hw::HWModuleOp m = e.getValue();
    if (!needs[name])
      continue;
    Value prime = primeOf[name];
    auto *body = m.getBodyBlock();
    ImplicitLocOpBuilder b(m.getLoc(), body, body->begin());
    Value held;
    auto notPrime = [&]() -> Value {
      if (!held) {
        OpBuilder::InsertionGuard g(b);
        b.setInsertionPointToStart(body);
        held = comb::XorOp::create(b, prime, hw::ConstantOp::create(b, i1, 1));
      }
      return held;
    };
    // (An enable gated by the hold: off under it.)
    auto gate = [&](Operation *op, Value enable) -> Value {
      b.setInsertionPoint(op);
      return enable ? Value(comb::AndOp::create(b, enable, notPrime())) : notPrime();
    };
    SmallVector<Operation *> ops;
    for (auto &op : *body)
      ops.push_back(&op);
    // Each register's next value under the hold (itself), made once; and which
    // register a value is the next value of (one only).
    DenseMap<Value, seq::FirRegOp> nextOf;
    DenseSet<Value> shared;
    for (auto *op : ops)
      if (auto reg = dyn_cast<seq::FirRegOp>(op)) {
        if (!nextOf.try_emplace(reg.getNext(), reg).second)
          shared.insert(reg.getNext());
      }
    DenseMap<Operation *, Value> heldNext;
    auto heldOf = [&](seq::FirRegOp reg) -> Value {
      Value &v = heldNext[reg];
      if (!v) {
        OpBuilder::InsertionGuard g(b);
        b.setInsertionPoint(reg);
        // (A register under an enable keeps that form, its enable off under
        // the hold: a folded pipeline's stage is still one.)
        auto mux = reg.getNext().getDefiningOp<comb::MuxOp>();
        if (mux && mux.getFalseValue() == reg.getResult())
          v = comb::MuxOp::create(b, comb::AndOp::create(b, mux.getCond(), notPrime()),
                                  mux.getTrueValue(), reg.getResult());
        else if (mux && mux.getTrueValue() == reg.getResult())
          v = comb::MuxOp::create(b, comb::OrOp::create(b, mux.getCond(), prime), reg.getResult(),
                                  mux.getFalseValue());
        else
          v = comb::MuxOp::create(b, prime, reg.getResult(), reg.getNext());
      }
      return v;
    };
    // A registered read whose address (and enable) is logic of registers'
    // next values and constants alone is a register retimed into the memory
    // (`mem[r]`, read as the design reads it, combinationally): under the
    // hold it reads again at its registers' held next values -- their values
    // -- and so shows the word the restored state selects. Its cone with
    // those next values held; null if it reads anything else.
    DenseMap<Value, Value> retimedOf;
    std::function<Value(Value)> retimed = [&](Value v) -> Value {
      auto it = retimedOf.find(v);
      if (it != retimedOf.end())
        return it->second;
      Value out;
      if (nextOf.count(v) && !shared.count(v)) {
        out = heldOf(nextOf[v]);
      } else if (auto *def = v.getDefiningOp();
                 def && (isa<hw::ConstantOp, hw::AggregateConstantOp>(def))) {
        out = v;
      } else if (def && def->getNumRegions() == 0 && def->getNumResults() == 1 &&
                 (def->getDialect()->getNamespace() == "comb" ||
                  isa<hw::ArrayGetOp, hw::ArrayCreateOp, hw::ArraySliceOp, hw::ArrayConcatOp,
                      hw::StructCreateOp, hw::StructExtractOp, hw::BitcastOp>(def))) {
        IRMapping mapping;
        bool changed = false, ok = true;
        for (auto operand : def->getOperands()) {
          Value r = retimed(operand);
          if (!r) {
            ok = false;
            break;
          }
          changed |= r != operand;
          mapping.map(operand, r);
        }
        if (ok)
          out = changed ? [&] {
            OpBuilder::InsertionGuard g(b);
            b.setInsertionPointAfter(def);
            return b.clone(*def, mapping)->getResult(0);
          }() : v;
      }
      retimedOf[v] = out;
      return out;
    };
    // The registers whose next values a retimed read's cone reads (the
    // registers it is read through, by the read port's own structure).
    auto leavesOf = [&](Value root, std::set<std::string> &names) {
      SmallVector<Value> work{root};
      DenseSet<Value> seen;
      while (!work.empty()) {
        Value v = work.pop_back_val();
        if (!v || !seen.insert(v).second)
          continue;
        if (nextOf.count(v) && !shared.count(v)) {
          names.insert(nextOf[v].getName().str());
          continue;
        }
        if (auto *def = v.getDefiningOp())
          for (auto operand : def->getOperands())
            work.push_back(operand);
      }
    };
    llvm::json::Object reads, through;
    for (auto *op : ops) {
      if (auto reg = dyn_cast<seq::FirRegOp>(op)) {
        if (reg.getIsAsync()) {
          fail(op, "register '" + reg.getName() + "' of " + name +
                       ": an asynchronous reset cannot be held");
          continue;
        }
        reg.getNextMutable().assign(heldOf(reg));
        if (reg.getReset())
          reg.getResetMutable().assign(gate(op, reg.getReset()));
      } else if (auto reg = dyn_cast<seq::CompRegOp>(op)) {
        b.setInsertionPoint(op);
        reg.getInputMutable().assign(
            comb::MuxOp::create(b, prime, reg.getResult(), reg.getInput()));
        if (reg.getReset())
          reg.getResetMutable().assign(gate(op, reg.getReset()));
      } else if (auto reg = dyn_cast<seq::CompRegClockEnabledOp>(op)) {
        reg.getClockEnableMutable().assign(gate(op, reg.getClockEnable()));
        if (reg.getReset())
          reg.getResetMutable().assign(gate(op, reg.getReset()));
      } else if (auto write = dyn_cast<seq::FirMemWriteOp>(op)) {
        write.getEnableMutable().assign(gate(op, write.getEnable()));
      } else if (auto read = dyn_cast<seq::FirMemReadOp>(op)) {
        auto mem = read.getMemory().getDefiningOp<seq::FirMemOp>();
        if (mem && mem.getReadLatency() == 0)
          continue;
        // A retimed register reads again (above); any other registered read
        // keeps its word (its read register is the design's, restored).
        Value original = read.getAddress(), originalEnable = read.getEnable();
        Value address = retimed(original);
        Value enable = read.getEnable() ? retimed(read.getEnable()) : Value();
        std::string memName = mem ? mem.getName().value_or("").str() : "";
        if (address && (enable || !read.getEnable()) && mem && mem.getReadLatency() == 1) {
          std::set<std::string> names;
          leavesOf(original, names);
          if (originalEnable)
            leavesOf(originalEnable, names);
          llvm::json::Array list;
          for (auto &n : names)
            list.push_back(n);
          through[memName] = std::move(list);
          read.getAddressMutable().assign(address);
          if (enable)
            read.getEnableMutable().assign(enable);
          reads[memName] = "reread";
        } else {
          read.getEnableMutable().assign(gate(op, read.getEnable()));
          if (!reads.get(memName))
            reads[memName] = "hold";
        }
      } else if (isa<seq::FirMemReadWriteOp>(op)) {
        fail(op, "a read-write port of a memory in " + name + ": not held (not built)");
      } else if (isa<seq::HLMemOp, seq::FIFOOp, seq::ShiftRegOp>(op)) {
        fail(op, "state of the form " + op->getName().getStringRef() + " in " + name +
                     ": not held (not built)");
      } else if (op->getDialect() && op->getDialect()->getNamespace() == "sv") {
        fail(op, "an sv operation (" + op->getName().getStringRef() + ") in " + name +
                     ": not held (not built)");
      } else if (auto inst = dyn_cast<hw::InstanceOp>(op)) {
        StringRef callee = inst.getModuleName();
        if (externs.count(callee)) {
          fail(op, "instance '" + inst.getInstanceName() + "' of " + callee +
                       ", a module without a body: its state cannot be held");
          continue;
        }
        if (!needs.lookup(callee))
          continue;
        SmallVector<Value> operands(inst.getOperands());
        operands.push_back(prime);
        b.setInsertionPoint(op);
        auto fresh = hw::InstanceOp::create(b, modules[callee], inst.getInstanceNameAttr(),
                                            operands, inst.getParametersAttr(),
                                            inst.getInnerSymAttr());
        fresh->setDiscardableAttrs(inst->getDiscardableAttrDictionary());
        for (unsigned j = 0; j < inst.getNumResults(); ++j)
          inst.getResult(j).replaceAllUsesWith(fresh.getResult(j));
        inst.erase();
      }
    }
    if (!reads.empty())
      readsOf[name] = std::move(reads);
    if (!through.empty())
      throughOf[name] = std::move(through);
  }
  if (failed)
    return signalPassFailure();
  if (report.empty())
    return;
  std::error_code ec;
  llvm::raw_fd_ostream os(report, ec);
  if (ec) {
    root.emitError("foldsim-restore-prime: cannot write '") << report << "'";
    return signalPassFailure();
  }
  // (`#through`: each re-read memory's registers, by module.)
  if (!throughOf.empty())
    readsOf["#through"] = std::move(throughOf);
  os << llvm::formatv("{0:1}", llvm::json::Value(std::move(readsOf))) << "\n";
}
