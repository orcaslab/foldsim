//===- ProfileStructural.cpp - events every folded design has -------------===//
//
// Part of the foldsim project, under the Apache License v2.0 with LLVM Exceptions.
// See https://llvm.org/LICENSE.txt for license information.
// SPDX-License-Identifier: Apache-2.0 WITH LLVM-exception
//
//===----------------------------------------------------------------------===//
//
// FOLDSIM_PROFILE, C4 (docs/profiling.md): events of any RTL, found by
// structure, with no annotation, as observers (foldsim/Observers.h) of each
// model of models.mlir (after foldsim-extract-models and the models'
// optimisation, before foldsim-observers):
//   active   cycles in which the instance's state changes: a register's next
//            value differs from its value, or a memory write port is enabled
//            (`acc`, 1 a cycle);
//   toggles  the register bits that change, summed (a switching-activity
//            proxy, state only: `acc` of a popcount);
//   memports per memory, the read ports and the write ports enabled in a
//            cycle (`acc` each, up to the ports' count a cycle);
//   links    per output port, cycles in which its value differs from the
//            cycle before (`acc`; an `aux` register keeps the value before).
// Observers and their logic are not the target's: they are left out of every
// event. The names carry no design name but the memory's and port's own.
//
//===----------------------------------------------------------------------===//

#include "foldsim/Observers.h"
#include "foldsim/Passes.h"
#include "circt/Dialect/Comb/CombOps.h"
#include "circt/Dialect/HW/HWOps.h"
#include "circt/Dialect/Seq/SeqOps.h"
#include "mlir/IR/Builders.h"
#include "mlir/Pass/Pass.h"
#include "llvm/ADT/StringSet.h"
#include "llvm/Support/FormatVariadic.h"
#include "llvm/Support/JSON.h"
#include "llvm/Support/MemoryBuffer.h"
#include "llvm/Support/raw_ostream.h"

namespace foldsim {
#define GEN_PASS_DEF_PROFILESTRUCTURAL
#include "foldsim/Passes.h.inc"
} // namespace foldsim

using namespace mlir;
using namespace circt;

#ifdef FOLDSIM_PROFILE

namespace {

/// `v` as an integer of its bits.
Value bits(OpBuilder &b, Location loc, Value v) {
  if (isa<IntegerType>(v.getType()))
    return v;
  return hw::BitcastOp::create(
      b, loc, b.getIntegerType(hw::getBitWidth(v.getType())), v);
}

/// The sum of `ones`' bits, as few bits as it needs: a balanced tree.
Value popcount(OpBuilder &b, Location loc, Value ones) {
  unsigned w = hw::getBitWidth(ones.getType());
  SmallVector<Value> terms;
  for (unsigned i = 0; i < w; ++i)
    terms.push_back(comb::ExtractOp::create(b, loc, b.getI1Type(), ones, i));
  unsigned width = 1;
  while (terms.size() > 1) {
    SmallVector<Value> next;
    for (unsigned i = 0; i < terms.size(); i += 2) {
      auto widen = [&](Value t) -> Value {
        unsigned tw = hw::getBitWidth(t.getType());
        if (tw == width + 1)
          return t;
        return comb::ConcatOp::create(
            b, loc, hw::ConstantOp::create(b, loc, APInt::getZero(width + 1 - tw)),
            t);
      };
      if (i + 1 == terms.size()) {
        next.push_back(widen(terms[i]));
        continue;
      }
      next.push_back(comb::AddOp::create(b, loc, widen(terms[i]),
                                         widen(terms[i + 1]), true));
    }
    terms = std::move(next);
    ++width;
  }
  return terms.empty() ? Value() : terms[0];
}

/// A name of letters, digits and `_` (an observer's label).
std::string labelOf(StringRef s) {
  std::string l;
  for (char c : s)
    l += (isalnum(c) || c == '_') ? c : '_';
  return l;
}

struct ProfileStructuralPass
    : public foldsim::impl::ProfileStructuralBase<ProfileStructuralPass> {
  using ProfileStructuralBase::ProfileStructuralBase;

  void runOnOperation() override {
    llvm::StringSet<> known{"active", "toggles", "memports", "links"};
    llvm::StringSet<> want;
    for (StringRef e : llvm::split(StringRef(events), ',')) {
      e = e.trim();
      if (e.empty())
        continue;
      if (!known.contains(e)) {
        getOperation().emitError("foldsim-profile-structural: event '")
            << e << "': not active, toggles, memports or links";
        return signalPassFailure();
      }
      want.insert(e);
    }
    if (width < 1 || width > 64) {
      getOperation().emitError("foldsim-profile-structural: width is 1 to 64");
      return signalPassFailure();
    }
    llvm::StringSet<> only;
    for (StringRef m : llvm::split(StringRef(modules), ','))
      if (!m.trim().empty())
        only.insert(m.trim());
    llvm::StringSet<> seen;
    llvm::json::Array added;
    bool failed = false;
    for (auto module : getOperation().getOps<hw::HWModuleOp>()) {
      StringRef name = module.getModuleName();
      if (module->hasAttr("foldsim.netlist") ||
          (!only.empty() && !only.contains(name)))
        continue;
      seen.insert(name);
      SmallVector<Value> clocks;
      for (Value arg : module.getBodyBlock()->getArguments())
        if (isa<seq::ClockType>(arg.getType()))
          clocks.push_back(arg);
      if (clocks.size() != 1) {
        if (!only.empty()) {
          module.emitError("foldsim-profile-structural: ")
              << name << " has " << clocks.size()
              << " clock inputs: its events count target cycles of one clock";
          failed = true;
        }
        continue;
      }
      Value clock = clocks[0];
      // The target's state: registers and memories that are no observer.
      SmallVector<seq::FirRegOp> regs;
      SmallVector<seq::FirMemOp> mems;
      for (Operation &op : *module.getBodyBlock()) {
        if (auto r = dyn_cast<seq::FirRegOp>(op); r && !foldsim::isObserver(r))
          regs.push_back(r);
        if (auto m = dyn_cast<seq::FirMemOp>(op))
          mems.push_back(m);
      }
      auto *term = module.getBodyBlock()->getTerminator();
      OpBuilder b(term);
      Location loc = module.getLoc();
      auto record = [&](StringRef label, StringRef kind, unsigned w,
                        uint64_t maxInc, StringRef desc) {
        added.push_back(llvm::json::Object{
            {"name", foldsim::observerName(kind, label)},
            {"module", name.str()},
            {"label", label.str()},
            {"kind", kind.str()},
            {"width", w},
            {"max_inc", maxInc},
            {"desc", desc.str()},
            {"source", "structural"}});
      };
      // The value a register takes at the edge.
      auto nextOf = [&](seq::FirRegOp r) -> Value {
        Value n = r.getNext();
        if (r.hasReset())
          n = comb::MuxOp::create(b, loc, r.getReset(), r.getResetValue(), n);
        return n;
      };
      // Each memory's write enables (a read-write port writes in mode 1).
      SmallVector<Value> writes;
      SmallVector<std::pair<seq::FirMemOp, std::pair<SmallVector<Value>, SmallVector<Value>>>>
          ports;
      for (auto m : mems) {
        SmallVector<Value> rd, wr;
        auto en = [&](Value e) -> Value {
          return e ? e : hw::ConstantOp::create(b, loc, b.getI1Type(), 1);
        };
        for (Operation *u : m->getUsers()) {
          if (auto p = dyn_cast<seq::FirMemReadOp>(u))
            rd.push_back(en(p.getEnable()));
          else if (auto p = dyn_cast<seq::FirMemWriteOp>(u))
            wr.push_back(en(p.getEnable()));
          else if (auto p = dyn_cast<seq::FirMemReadWriteOp>(u)) {
            Value e = en(p.getEnable());
            wr.push_back(comb::AndOp::create(b, loc, e, p.getMode(), true));
            Value notMode = comb::XorOp::create(
                b, loc, p.getMode(), hw::ConstantOp::create(b, loc, b.getI1Type(), 1), true);
            rd.push_back(comb::AndOp::create(b, loc, e, notMode, true));
          }
        }
        writes.append(wr.begin(), wr.end());
        ports.push_back({m, {rd, wr}});
      }

      if (want.contains("active") && (!regs.empty() || !writes.empty())) {
        SmallVector<Value> any;
        for (auto r : regs)
          any.push_back(comb::ICmpOp::create(b, loc, comb::ICmpPredicate::ne,
                                             bits(b, loc, nextOf(r)),
                                             bits(b, loc, r), true));
        any.append(writes.begin(), writes.end());
        Value e = any.size() == 1 ? any[0]
                                  : Value(comb::OrOp::create(b, loc, any, true));
        foldsim::addAccumulator(b, loc, clock, e, "active", width);
        record("active", "acc", width, 1,
               "target cycles in which the instance's state changes");
      }
      if (want.contains("toggles") && !regs.empty()) {
        SmallVector<Value> diffs;
        unsigned total = 0;
        for (auto r : regs) {
          Value cur = bits(b, loc, r);
          total += hw::getBitWidth(cur.getType());
          diffs.push_back(comb::XorOp::create(b, loc, bits(b, loc, nextOf(r)),
                                              cur, true));
        }
        Value all = diffs.size() == 1
                        ? diffs[0]
                        : Value(comb::ConcatOp::create(b, loc, diffs));
        if (!togglesChunk || togglesChunk >= total) {
          Value count = popcount(b, loc, all);
          foldsim::addAccumulator(b, loc, clock, count, "toggles", width);
          record("toggles", "acc", width, total,
                 ("register bits that change, summed (" + Twine(total) +
                  " state bits)").str());
        } else {
          // toggles-chunk: a counter a chunk (low bits first), each popcount
          // over at most togglesChunk bits; the host sums the group.
          for (unsigned lo = 0, k = 0; lo < total; lo += togglesChunk, ++k) {
            unsigned n = std::min<unsigned>(togglesChunk, total - lo);
            Value part = comb::ExtractOp::create(b, loc, b.getIntegerType(n), all, lo);
            std::string label = "toggles_" + std::to_string(k);
            foldsim::addAccumulator(b, loc, clock, popcount(b, loc, part), label, width);
            record(label, "acc", width, n,
                   ("register bits that change, state bits " + Twine(lo) + ".." +
                    Twine(lo + n - 1) + " of " + Twine(total) + " (group toggles)")
                       .str());
            added.back().getAsObject()->insert({"group", "toggles"});
          }
        }
      }
      if (want.contains("memports")) {
        unsigned k = 0;
        for (auto &[m, rw] : ports) {
          std::string mem = labelOf(m.getName() ? *m.getName()
                                                : ("mem" + Twine(k)).str());
          ++k;
          for (auto [dir, list] :
               {std::pair<StringRef, ArrayRef<Value>>{"reads", rw.first},
                std::pair<StringRef, ArrayRef<Value>>{"writes", rw.second}}) {
            if (list.empty())
              continue;
            SmallVector<Value> ones(list.begin(), list.end());
            Value all = ones.size() == 1
                            ? ones[0]
                            : Value(comb::ConcatOp::create(b, loc, ones));
            std::string label = "mem_" + mem + "_" + dir.str();
            foldsim::addAccumulator(b, loc, clock, popcount(b, loc, all), label,
                                    width);
            record(label, "acc", width, ones.size(),
                   "ports of memory " + mem + " that " +
                       (dir == "reads" ? "read" : "write") + " in a cycle");
          }
        }
      }
      if (want.contains("links")) {
        auto ports = module.getPortList();
        unsigned o = 0;
        for (auto &p : ports) {
          if (!p.isOutput())
            continue;
          Value v = term->getOperand(o++);
          if (hw::getBitWidth(v.getType()) <= 0 ||
              isa<seq::ClockType>(v.getType()))
            continue;
          std::string label = "out_" + labelOf(p.getName());
          Value cur = bits(b, loc, v);
          Value prev = foldsim::addAux(b, loc, clock, cur.getType(), label);
          foldsim::setAuxNext(prev, cur);
          Value changed =
              comb::ICmpOp::create(b, loc, comb::ICmpPredicate::ne, cur, prev, true);
          foldsim::addAccumulator(b, loc, clock, changed, label, width);
          record(label, "acc", width, 1,
                 "cycles in which output " + p.getName().str() +
                     " differs from the cycle before");
        }
      }
    }
    for (auto &m : only)
      if (!seen.contains(m.getKey())) {
        getOperation().emitError("foldsim-profile-structural: no model ")
            << m.getKey();
        failed = true;
      }
    if (failed)
      return signalPassFailure();
    if (!report.empty()) {
      llvm::json::Array all;
      if (auto buf = llvm::MemoryBuffer::getFile(report)) {
        auto parsed = llvm::json::parse((*buf)->getBuffer());
        if (!parsed || !parsed->getAsArray()) {
          getOperation().emitError("foldsim-profile-structural: ")
              << report << " is not a JSON list";
          return signalPassFailure();
        }
        all = std::move(*parsed->getAsArray());
      }
      for (auto &e : added)
        all.push_back(std::move(e));
      std::error_code ec;
      llvm::raw_fd_ostream os(report, ec);
      if (ec) {
        getOperation().emitError("foldsim-profile-structural: cannot write ")
            << report;
        return signalPassFailure();
      }
      os << llvm::formatv("{0:2}", llvm::json::Value(std::move(all))) << "\n";
    }
  }
};

} // namespace

#else // !FOLDSIM_PROFILE

namespace {
struct ProfileStructuralPass
    : public foldsim::impl::ProfileStructuralBase<ProfileStructuralPass> {
  using ProfileStructuralBase::ProfileStructuralBase;
  void runOnOperation() override {
    getOperation().emitError(
        "foldsim-profile-structural is FOLDSIM_PROFILE's, which this foldsim "
        "is built without (cmake -DFOLDSIM_PROFILE=ON)");
    signalPassFailure();
  }
};
} // namespace

#endif // FOLDSIM_PROFILE
