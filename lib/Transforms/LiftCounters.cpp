//===- LiftCounters.cpp - the design's own counters, out of band ----------===//
//
// Part of the foldsim project, under the Apache License v2.0 with LLVM Exceptions.
// See https://llvm.org/LICENSE.txt for license information.
// SPDX-License-Identifier: Apache-2.0 WITH LLVM-exception
//
//===----------------------------------------------------------------------===//
//
// FOLDSIM_PROFILE: `foldsim-lift-counters`. Designers leave counters in their
// RTL: of events, of stalls, of collisions. They are found by structure alone
// (never by a name): a register whose next value, through the selections of
// its reset, clear and enable, is itself plus or minus something. Two kinds
// are made observers' business (foldsim/Observers.h), read out of band with
// every other observer:
//
//   a dead one   (no output of its module depends on it:
//                 foldsim-remove-dead-state would delete it and its cone)
//                 becomes an observer of kind `cnt`, and the dead registers
//                 its cone reads become its `aux` state. Its reset is the
//                 target's still (a selection in its next value); before the
//                 target's first reset it is zero.
//   a read-out one (`watch`: the target only ever selects its value -- into a
//                 register, a memory's write data or an output -- and never
//                 computes, compares or addresses with it)
//                 stays the target's register, bit for bit, and is named
//                 `foldsim_obs_reg__<label>`: no observer (the target reads
//                 it), but a register the fold samples with the observers,
//                 at no state of its own.
//
// A register of a struct type counts if one of its fields does (the field's
// next value, through the structs that make or update the register's, is
// that field plus or minus something): it stays one register, and its
// counting fields are reported, each by its bits of the register's, for the
// driver to make each a field of the profile.
//
// What the pass renamed, and the name it had, is appended to the report (the
// list of docs/profiling.md, "Observers"). See Passes.td.
//
//===----------------------------------------------------------------------===//

#include "foldsim/Observers.h"
#include "foldsim/Passes.h"
#include "circt/Dialect/Comb/CombOps.h"
#include "circt/Dialect/HW/HWOps.h"
#include "circt/Dialect/Seq/SeqOps.h"
#include "mlir/IR/SymbolTable.h"
#include "mlir/Interfaces/SideEffectInterfaces.h"
#include "mlir/Pass/Pass.h"
#include "llvm/ADT/DenseSet.h"
#include "llvm/ADT/MapVector.h"
#include "llvm/ADT/SetVector.h"
#include "llvm/ADT/SmallString.h"
#include "llvm/ADT/SmallVector.h"
#include "llvm/ADT/StringMap.h"
#include "llvm/ADT/StringSet.h"
#include "llvm/Support/FileSystem.h"
#include "llvm/Support/JSON.h"
#include "llvm/Support/MemoryBuffer.h"
#include "llvm/Support/raw_ostream.h"
#include <deque>
#include <map>
#include <set>
#include <tuple>

namespace foldsim {
#define GEN_PASS_DEF_LIFTCOUNTERS
#include "foldsim/Passes.h.inc"
/// The ops of `module` foldsim-remove-dead-state keeps (RemoveDeadState.cpp).
void deadStateLive(circt::hw::HWModuleOp module, bool keepObservers,
                   llvm::DenseSet<mlir::Operation *> &live);
} // namespace foldsim

using namespace mlir;
using namespace circt;

#ifdef FOLDSIM_PROFILE

namespace {

/// Whether `v` is `reg` itself, through the struct fields of `path`.
bool isFieldOf(Value v, Value reg, ArrayRef<uint32_t> path) {
  for (uint32_t field : llvm::reverse(path)) {
    auto extract = v.getDefiningOp<hw::StructExtractOp>();
    if (!extract || extract.getFieldIndex() != field)
      return false;
    v = extract.getInput();
  }
  return v == reg;
}

/// A counter by structure: through the selections of `reg`'s next value (the
/// arms of multiplexers, the terms of AND-OR selections), a sum or difference
/// with `reg` itself as an operand. A register of a struct type: one field
/// (`path`, the indices from the outermost), its next value selected through
/// the structs that make or update the register's (a field's new value, the
/// others' old), a sum or difference with that field of `reg` itself.
bool countsAt(seq::FirRegOp reg, ArrayRef<uint32_t> path) {
  // (A value and how many of the path's fields it is already the field of.)
  llvm::DenseSet<std::pair<Operation *, unsigned>> seen;
  SmallVector<std::pair<Value, unsigned>> work{{reg.getNext(), 0}};
  while (!work.empty() && seen.size() < 256) {
    auto [v, k] = work.pop_back_val();
    auto *op = v.getDefiningOp();
    if (!op || !seen.insert({op, k}).second)
      continue;
    if (auto mux = dyn_cast<comb::MuxOp>(op)) {
      work.push_back({mux.getTrueValue(), k});
      work.push_back({mux.getFalseValue(), k});
    } else if (k < path.size()) {
      if (auto create = dyn_cast<hw::StructCreateOp>(op)) {
        work.push_back({create.getOperand(path[k]), k + 1});
      } else if (auto inject = dyn_cast<hw::StructInjectOp>(op)) {
        if (inject.getFieldIndex() == path[k])
          work.push_back({inject.getNewValue(), k + 1});
        else
          work.push_back({inject.getInput(), k});
      }
    } else if (isa<comb::AddOp, comb::SubOp>(op)) {
      if (llvm::any_of(op->getOperands(), [&](Value x) { return isFieldOf(x, reg, path); }))
        return true;
    } else if (isa<comb::AndOp, comb::OrOp>(op)) {
      for (Value x : op->getOperands())
        work.push_back({x, k});
    }
  }
  return false;
}

/// An integer field of a register (the register itself, or a leaf of its
/// struct type): its path, its name (fields joined by '.'), its bits of the
/// register's (hw.bitcast's: a struct's first field highest, as a packed
/// struct's in SystemVerilog) and whether it counts.
struct Field {
  SmallVector<uint32_t, 2> path;
  std::string name;
  unsigned lsb, width;
};

/// The integer fields of `type` at `lsb`, of two bits or more; a field of
/// another type (an array) is no counter and has none.
void fieldsOf(Type type, unsigned lsb, Field &at, SmallVectorImpl<Field> &out) {
  if (auto integer = dyn_cast<IntegerType>(type)) {
    if (integer.getWidth() >= 2) {
      out.push_back(at);
      out.back().lsb = lsb;
      out.back().width = integer.getWidth();
    }
    return;
  }
  auto st = hw::type_dyn_cast<hw::StructType>(type);
  if (!st)
    return;
  auto elements = st.getElements();
  for (unsigned i = elements.size(); i-- > 0;) {
    Field inner = at;
    inner.path.push_back(i);
    inner.name = (at.name.empty() ? "" : at.name + ".") + elements[i].name.getValue().str();
    fieldsOf(elements[i].type, lsb, inner, out);
    lsb += unsigned(std::max<int64_t>(0, hw::getBitWidth(elements[i].type)));
  }
}

/// The fields of `reg` that count (an integer register: itself, path empty).
SmallVector<Field> countingFields(seq::FirRegOp reg) {
  SmallVector<Field> all, counting;
  Field top{{}, "", 0, 0};
  fieldsOf(reg.getType(), 0, top, all);
  for (auto &f : all)
    if (countsAt(reg, f.path))
      counting.push_back(f);
  return counting;
}

bool isCounter(seq::FirRegOp reg) { return !countingFields(reg).empty(); }

/// Zero of `type`: an integer's, or an array's or a struct's from an
/// integer's bits.
Value zeroOf(OpBuilder &b, Location loc, Type type) {
  if (isa<IntegerType>(type))
    return hw::ConstantOp::create(b, loc, type, 0);
  return hw::BitcastOp::create(
      b, loc, type, hw::ConstantOp::create(b, loc, b.getIntegerType(hw::getBitWidth(type)), 0));
}

bool isState(Operation *op) {
  return isa<seq::FirRegOp, seq::CompRegOp, seq::CompRegClockEnabledOp, seq::FirMemOp,
             seq::FirMemReadOp, seq::FirMemReadWriteOp, seq::FirMemWriteOp, hw::InstanceOp>(op);
}

/// The target only selects `reg`'s value: every path from it ends at the
/// register itself (its own counting), at another register's next value, a
/// memory's write data, an instance or an output, through selections alone.
/// The counting: the logic of `reg`'s next value that nothing else reads.
llvm::DenseSet<Operation *> ownCone(seq::FirRegOp reg) {
  llvm::DenseSet<Operation *> own;
  {
    SmallVector<Operation *> cone;
    SmallVector<Value> work{reg.getNext()};
    while (!work.empty() && cone.size() < 256) {
      auto *op = work.pop_back_val().getDefiningOp();
      if (!op || isState(op) || op->getNumRegions() || !own.insert(op).second)
        continue;
      cone.push_back(op);
      work.append(op->operand_begin(), op->operand_end());
    }
    // (And the nearest logic, level by level: the depth-first walk above can
    // spend its bound deep in one operand's logic -- a struct field's event --
    // before the reads of the register's own fields next to its sums. A larger
    // cone only adds to what is the counting's own.)
    llvm::DenseSet<Operation *> reached;
    std::deque<Value> near{reg.getNext()};
    for (unsigned n = 0; !near.empty() && n < 256;) {
      auto *op = near.front().getDefiningOp();
      near.pop_front();
      if (!op || isState(op) || op->getNumRegions() || !reached.insert(op).second)
        continue;
      ++n;
      if (own.insert(op).second)
        cone.push_back(op);
      near.insert(near.end(), op->operand_begin(), op->operand_end());
    }
    for (bool changed = true; changed;) {
      changed = false;
      for (Operation *op : cone)
        if (own.contains(op) && llvm::any_of(op->getUsers(), [&](Operation *user) {
              return user != reg.getOperation() && !own.contains(user);
            })) {
          own.erase(op);
          changed = true;
        }
    }
  }
  return own;
}

bool isReadOutOnly(seq::FirRegOp reg) {
  llvm::DenseSet<Operation *> own = ownCone(reg);
  llvm::DenseSet<Operation *> seen;
  SmallVector<Value> work{reg};
  while (!work.empty()) {
    Value v = work.pop_back_val();
    for (OpOperand &use : v.getUses()) {
      Operation *user = use.getOwner();
      if (user == reg.getOperation() || own.contains(user))
        continue;
      if (seen.size() > 4096)
        return false;
      if (auto to = dyn_cast<seq::FirRegOp>(user)) {
        if (use.getOperandNumber() != 0)
          return false; // a clock, a reset, a reset value
        continue;
      }
      if (auto write = dyn_cast<seq::FirMemWriteOp>(user)) {
        if (use.get() != write.getData())
          return false;
        continue;
      }
      if (isa<hw::OutputOp, hw::InstanceOp>(user))
        continue;
      bool selects = false;
      if (auto mux = dyn_cast<comb::MuxOp>(user))
        selects = use.get() != mux.getCond();
      else if (auto get = dyn_cast<hw::ArrayGetOp>(user))
        selects = use.get() != get.getIndex();
      else
        selects = isa<comb::AndOp, comb::OrOp, comb::ConcatOp, comb::ExtractOp, hw::ArrayCreateOp,
                      hw::ArrayConcatOp, hw::StructCreateOp, hw::StructExtractOp,
                      hw::StructInjectOp, hw::BitcastOp, hw::WireOp>(user);
      if (!selects)
        return false;
      if (seen.insert(user).second)
        work.push_back(user->getResult(0));
    }
  }
  return true;
}

/// `split`: a counter's next value as selections of sums of itself and
/// terms, taken apart; and its counter per child instance, made of it.
struct Split {
  seq::FirRegOp reg;
  unsigned width;
  /// Values of the next value's logic that read the register (not through
  /// state).
  llvm::DenseMap<Value, bool> onPath;
  /// Each sum with the register (through others) as an operand: its terms,
  /// taken apart, each with the instance it is of.
  llvm::MapVector<Operation *, SmallVector<std::pair<Value, hw::InstanceOp>>> sums;
  /// The children, in the order their terms come.
  llvm::SetVector<Operation *> children;
  std::string why; // a refusal

  bool path(Value v) {
    if (v == Value(reg))
      return true;
    if (auto it = onPath.find(v); it != onPath.end())
      return it->second;
    onPath[v] = false; // (a cycle through logic alone: none in a hw.module)
    auto *op = v.getDefiningOp();
    bool on = op && !isState(op) && !op->getNumRegions() &&
              llvm::any_of(op->getOperands(), [&](Value o) { return path(o); });
    return onPath[v] = on;
  }

  static bool isZero(Value v) {
    auto c = v.getDefiningOp<hw::ConstantOp>();
    return c && c.getValue().isZero();
  }
  static bool isOnes(Value v) {
    auto c = v.getDefiningOp<hw::ConstantOp>();
    return c && c.getValue().isAllOnes();
  }
  /// A mask of whole values: a bit replicated, or all ones.
  static bool isWholeMask(Value v) {
    if (isOnes(v) || isZero(v))
      return true;
    auto rep = v.getDefiningOp<comb::ReplicateOp>();
    return rep && rep.getInput().getType().getIntOrFloatBitWidth() == 1;
  }
  static std::string str(const APInt &v) {
    SmallString<16> s;
    v.toStringUnsigned(s);
    return std::string(s);
  }

  /// The arms of the next value: the register, a clear to zero, selections
  /// and sums of them.
  bool arms(Value v) {
    if (v == Value(reg))
      return true;
    if (!path(v)) {
      if (isZero(v))
        return true;
      if (auto c = v.getDefiningOp<hw::ConstantOp>())
        why = "it is set to " + str(c.getValue()) + " (no child's share of it)";
      else
        why = "a value is written into it (by software or from other state): no child's share of it";
      return false;
    }
    Operation *op = v.getDefiningOp();
    if (auto mux = dyn_cast<comb::MuxOp>(op)) {
      if (path(mux.getCond())) {
        why = "its own value selects its next (a saturating counter, or one that wraps at a bound of "
              "its own): each child's counter would select by its own count, not the counter's";
        return false;
      }
      return arms(mux.getTrueValue()) && arms(mux.getFalseValue());
    }
    if (isa<comb::AddOp>(op)) {
      Value own;
      SmallVector<std::pair<Value, hw::InstanceOp>> terms;
      for (Value o : op->getOperands()) {
        if (!path(o)) {
          if (!split(o, terms))
            return false;
          continue;
        }
        if (own) {
          why = "it adds its own value twice";
          return false;
        }
        own = o;
      }
      auto &mine = sums[op];
      if (mine.empty())
        mine = std::move(terms);
      return arms(own);
    }
    if (isa<comb::SubOp>(op)) {
      why = "it counts down (a difference): a child's share of a count down is no count of its events";
      return false;
    }
    // (AND-OR selections: whole masks of one arm each.)
    if (isa<comb::AndOp>(op)) {
      unsigned on = 0;
      for (Value o : op->getOperands()) {
        if (path(o))
          ++on;
        else if (!isWholeMask(o)) {
          why = "its next value masks its bits apart (not a selection of whole values)";
          return false;
        }
      }
      if (on != 1) {
        why = "its next value combines its own value with itself bit by bit";
        return false;
      }
      return llvm::all_of(op->getOperands(), [&](Value o) { return !path(o) || arms(o); });
    }
    if (isa<comb::OrOp>(op))
      return llvm::all_of(op->getOperands(), [&](Value o) { return arms(o); });
    why = ("it computes with its own value (" + op->getName().getStringRef() +
           "), not only selects and adds to it")
              .str();
    return false;
  }

  /// The most `v`, unsigned, can be: (2^bits - 1) of the bits that are not
  /// known zero (zero extensions, sums that cannot overflow). Saturates.
  static uint64_t most(Value v) {
    auto bits = [](Value x) { return hw::getBitWidth(x.getType()); };
    auto ones = [](int64_t n) { return n >= 63 ? UINT64_MAX : (uint64_t(1) << n) - 1; };
    Operation *op = v.getDefiningOp();
    if (auto c = dyn_cast_or_null<hw::ConstantOp>(op))
      return c.getValue().getActiveBits() >= 63 ? UINT64_MAX : c.getValue().getZExtValue();
    if (auto cat = dyn_cast_or_null<comb::ConcatOp>(op)) {
      auto operands = cat.getOperands();
      unsigned k = 0;
      while (k + 1 < operands.size() && isZero(operands[k]))
        ++k;
      int64_t below = 0;
      for (Value o : operands.drop_front(k + 1))
        below += bits(o);
      uint64_t top = most(operands[k]);
      if (below >= 63 || top > (UINT64_MAX >> below))
        return UINT64_MAX;
      return (top << below) | ones(below);
    }
    if (op && isa<comb::AddOp>(op)) {
      uint64_t sum = 0;
      for (Value o : op->getOperands()) {
        uint64_t m = most(o);
        if (m > UINT64_MAX - sum)
          return ones(bits(v));
        sum += m;
      }
      return std::min(sum, ones(bits(v)));
    }
    return ones(bits(v));
  }
  /// A sum that cannot overflow its width.
  static bool exact(comb::AddOp add) {
    auto bits = hw::getBitWidth(add.getType());
    uint64_t sum = 0;
    for (Value o : add.getOperands()) {
      uint64_t m = most(o);
      if (m > UINT64_MAX - sum)
        return false;
      sum += m;
    }
    return bits >= 64 || sum <= (uint64_t(1) << bits) - 1;
  }

  /// A term of a sum taken apart into terms modulo 2^width: through sums
  /// (at least `width` wide, or narrower ones that cannot overflow), low bits
  /// at least `width` wide and zero extensions.
  bool split(Value v, SmallVectorImpl<std::pair<Value, hw::InstanceOp>> &terms) {
    auto bits = [](Value x) { return hw::getBitWidth(x.getType()); };
    if (isZero(v))
      return true;
    Operation *op = v.getDefiningOp();
    if (auto add = dyn_cast_or_null<comb::AddOp>(op); add && (bits(v) >= int64_t(width) || exact(add))) {
      for (Value o : op->getOperands())
        if (!split(o, terms))
          return false;
      return true;
    }
    if (auto ex = dyn_cast_or_null<comb::ExtractOp>(op); ex && ex.getLowBit() == 0 && bits(v) >= int64_t(width))
      return split(ex.getInput(), terms);
    if (auto cat = dyn_cast_or_null<comb::ConcatOp>(op); cat && cat.getNumOperands() >= 2) {
      Value low = cat.getOperands().back();
      if (llvm::all_of(cat.getOperands().drop_back(), [](Value o) { return isZero(o); }))
        return split(low, terms);
    }
    auto child = childOf(v);
    if (!child)
      return false;
    terms.push_back({v, child});
    children.insert(child);
    return true;
  }

  /// The one instance whose ports the term's logic reads (through registers,
  /// bit by bit through concatenations and extractions).
  hw::InstanceOp childOf(Value term) {
    llvm::SetVector<Operation *> found;
    std::set<std::tuple<void *, int64_t, int64_t>> seen;
    SmallVector<std::tuple<Value, int64_t, int64_t>> work{{term, 0, hw::getBitWidth(term.getType())}};
    while (!work.empty()) {
      auto [v, lo, hi] = work.pop_back_val();
      if (!seen.insert({v.getAsOpaquePointer(), lo, hi}).second)
        continue;
      if (seen.size() > 65536) {
        why = "a term's logic is too large to attribute";
        return {};
      }
      Operation *op = v.getDefiningOp();
      if (!op)
        continue; // (an input of the module: the parent's, a gate)
      auto whole = [&](Value x) { work.push_back({x, 0, hw::getBitWidth(x.getType())}); };
      if (auto inst = dyn_cast<hw::InstanceOp>(op)) {
        found.insert(inst);
      } else if (auto other = dyn_cast<seq::FirRegOp>(op)) {
        whole(other.getNext());
        if (other.getReset())
          whole(other.getReset()), whole(other.getResetValue());
      } else if (isState(op) || op->getNumRegions()) {
        why = ("a term reads " + op->getName().getStringRef() +
               " state (a memory): whose child it is, is not known")
                  .str();
        return {};
      } else if (auto ex = dyn_cast<comb::ExtractOp>(op)) {
        work.push_back({ex.getInput(), lo + ex.getLowBit(), hi + ex.getLowBit()});
      } else if (auto cat = dyn_cast<comb::ConcatOp>(op)) {
        // (Operands from the high bits down.)
        int64_t at = 0;
        for (Value o : llvm::reverse(cat.getOperands())) {
          int64_t n = hw::getBitWidth(o.getType());
          if (at < hi && lo < at + n)
            work.push_back({o, std::max<int64_t>(lo, at) - at, std::min<int64_t>(hi, at + n) - at});
          at += n;
        }
      } else {
        for (Value o : op->getOperands())
          whole(o);
      }
    }
    if (found.size() == 1)
      return cast<hw::InstanceOp>(found[0]);
    if (found.empty()) {
      why = "a term reads no child instance's port (the module's own event, or a child flattened into "
            "it: a child whose module is a class keeps its ports)";
    } else {
      why = "a term reads the ports of ";
      for (auto [k, inst] : llvm::enumerate(found))
        why += (k ? (k + 1 == found.size() ? " and " : ", ") : "") +
               cast<hw::InstanceOp>(inst).getInstanceName().str();
      why += " (an event several children share: no one child's)";
    }
    return {};
  }

  /// The next value of `child`'s counter `mine`: the counter's, with the
  /// register `mine` and each sum the child's terms alone.
  Value clone(OpBuilder &b, Value v, Operation *child, Value mine, llvm::DenseMap<Value, Value> &done) {
    if (v == Value(reg))
      return mine;
    if (!path(v))
      return v;
    if (auto it = done.find(v); it != done.end())
      return it->second;
    Operation *op = v.getDefiningOp();
    Location loc = op->getLoc();
    Value result;
    if (auto mux = dyn_cast<comb::MuxOp>(op)) {
      result = comb::MuxOp::create(b, loc, mux.getCond(), clone(b, mux.getTrueValue(), child, mine, done),
                                   clone(b, mux.getFalseValue(), child, mine, done));
    } else if (isa<comb::AddOp>(op)) {
      SmallVector<Value> operands;
      for (Value o : op->getOperands())
        if (path(o))
          operands.push_back(clone(b, o, child, mine, done));
      // (Each term at the counter's width: its low bits, or zero extended.)
      for (auto &[term, inst] : sums[op]) {
        if (inst.getOperation() != child)
          continue;
        int64_t n = hw::getBitWidth(term.getType());
        Value t = term;
        if (n > int64_t(width))
          t = comb::ExtractOp::create(b, loc, b.getIntegerType(width), term, 0);
        else if (n < int64_t(width))
          t = comb::ConcatOp::create(b, loc, hw::ConstantOp::create(b, loc, b.getIntegerType(width - n), 0),
                                     term);
        operands.push_back(t);
      }
      result = operands.size() == 1 ? operands[0] : comb::AddOp::create(b, loc, operands, false).getResult();
    } else {
      SmallVector<Value> operands;
      for (Value o : op->getOperands())
        operands.push_back(clone(b, o, child, mine, done));
      if (isa<comb::AndOp>(op))
        result = comb::AndOp::create(b, loc, operands, false);
      else
        result = comb::OrOp::create(b, loc, operands, false);
    }
    return done[v] = result;
  }
};

struct LiftCountersPass : public foldsim::impl::LiftCountersBase<LiftCountersPass> {
  using LiftCountersBase::LiftCountersBase;

  /// The run-time enable's hold of a register only some values have (named
  /// `was` in the RTL): zero while another value is selected.
  LogicalResult holdPartial(hw::HWModuleOp module, seq::FirRegOp reg, StringRef was) {
    auto m = partial.find(module.getName().str());
    if (m == partial.end())
      return success();
    auto r = m->second.find(was.str());
    if (r == m->second.end())
      return success();
    Value sel = selectOf(module);
    if (!sel)
      return module.emitError("foldsim-lift-counters: ")
             << module.getName() << ": no select of " << param << " for " << was;
    OpBuilder b(reg);
    Location loc = reg.getLoc();
    Value ours = hw::ConstantOp::create(b, loc, b.getI1Type(), 0);
    for (int64_t v : r->second)
      ours = comb::OrOp::create(
          b, loc, ours,
          comb::ICmpOp::create(b, loc, comb::ICmpPredicate::eq, sel,
                               hw::ConstantOp::create(b, loc, sel.getType(), v)));
    // (Zero of the register's type: an array's or a struct's from an integer's
    // bits.)
    Value zero = zeroOf(b, loc, reg.getType());
    reg.getNextMutable().assign(comb::MuxOp::create(b, loc, ours, reg.getNext(), zero));
    return success();
  }

  /// `split`: the named counters of `module` (`splits`: register name ->
  /// instead), each a counter per child. Refused by name.
  LogicalResult splitCounters(hw::HWModuleOp module, const llvm::StringMap<bool> &splits,
                              llvm::StringSet<> &names,
                              DenseMap<Operation *, std::pair<unsigned, bool>> &partOf,
                              llvm::DenseSet<Operation *> &instead, llvm::json::Array &lifted) {
    SmallVector<seq::FirRegOp> regs;
    llvm::StringSet<> found;
    for (auto reg : module.getBodyBlock()->getOps<seq::FirRegOp>())
      if (splits.count(reg.getName())) {
        regs.push_back(reg);
        found.insert(reg.getName());
      }
    for (auto &entry : splits)
      if (!found.contains(entry.getKey())) {
        // (A field of a register of a struct type, REG.FIELD: refused by
        // name. Each counting field of it is lifted whole, its children's
        // events summed: no child's share of a field is kept.)
        StringRef key = entry.getKey();
        for (size_t dot = key.find('.'); dot != StringRef::npos; dot = key.find('.', dot + 1))
          for (auto reg : module.getBodyBlock()->getOps<seq::FirRegOp>())
            if (reg.getName() == key.take_front(dot) && !isa<IntegerType>(reg.getType()))
              return module.emitError("foldsim-lift-counters split: ")
                     << module.getName() << "." << key
                     << " cannot be split into its children's counters: it is a field of "
                     << reg.getName() << ", a register of type " << reg.getType()
                     << " (a field of an aggregate is not split; --lift-counters lifts its counting fields "
                        "whole)";
        return module.emitError("foldsim-lift-counters split: ")
               << module.getName() << " has no register " << entry.getKey();
      }
    for (auto reg : regs) {
      std::string was = reg.getName().str();
      auto refuse = [&](const Twine &why) {
        return module.emitError("foldsim-lift-counters split: ")
               << module.getName() << "." << was << " cannot be split into its children's counters: "
               << why.str();
      };
      if (foldsim::parseObserver(reg.getName()))
        return refuse("it is an observer already");
      auto type = dyn_cast<IntegerType>(reg.getType());
      if (!type)
        return refuse("it is of type " + [&] {
          std::string t;
          llvm::raw_string_ostream os(t);
          os << reg.getType();
          return t;
        }() + " (a register of an aggregate type is not split; --lift-counters lifts its counting fields "
                    "whole)");
      if (!isCounter(reg))
        return refuse("it is no counter (its next value is not itself plus something, under its reset, "
                      "clear and enable)");
      if (auto preset = reg.getPreset(); preset && !preset->isZero())
        return refuse("it starts at " + Split::str(*preset) + " (no child's share of it)");
      Split s{reg, type.getWidth(), {}, {}, {}, ""};
      if (reg.getReset() && !Split::isZero(reg.getResetValue()))
        return refuse(reg.getResetValue().getDefiningOp<hw::ConstantOp>()
                          ? "its reset sets it to a value other than zero (no child's share of it)"
                          : "its reset loads a value (no child's share of it)");
      if (!s.arms(reg.getNext()))
        return refuse(s.why);
      if (s.children.empty())
        return refuse("no sum of it has a term");
      if (splits.lookup(reg.getName()))
        instead.insert(reg);
      auto part = partOf.lookup(reg);
      for (Operation *child : s.children) {
        auto inst = cast<hw::InstanceOp>(child);
        OpBuilder b(reg);
        Location loc = reg.getLoc();
        StringRef full = reg.getName();
        auto [path, last] = full.rsplit('/');
        if (!full.contains('/'))
          last = full, path = "";
        // (The child by its name beside the counter: an instance of a module
        // flattened into this one is named by that module's path.)
        StringRef rel = inst.getInstanceName();
        if (!path.empty() && rel.starts_with((path + "/").str()))
          rel = rel.drop_front(path.size() + 1);
        std::string label = (last + "_" + rel).str();
        auto mine = seq::FirRegOp::create(b, loc, hw::ConstantOp::create(b, loc, type, 0), reg.getClk(),
                                          b.getStringAttr((path.empty() ? "" : path + "/") + label));
        llvm::DenseMap<Value, Value> done;
        Value next = s.clone(b, reg.getNext(), child, mine, done);
        // (An observer has no reset of its own: the target's, a selection.)
        if (reg.getReset())
          next = comb::MuxOp::create(b, loc, reg.getReset(), hw::ConstantOp::create(b, loc, type, 0), next);
        mine.getNextMutable().assign(next);
        if (failed(holdPartial(module, mine, was)))
          return failure();
        std::string name = rename(mine, "cnt", names);
        llvm::json::Object event{
            {"name", name},
            {"module", module.getName().str()},
            {"label", foldsim::parseObserver(name)->label},
            {"kind", "cnt"},
            {"width", int64_t(type.getWidth())},
            {"split_of", was},
            {"child", rel.str()},
            {"desc", "the share of " + inst.getInstanceName().str() + "'s events in the design's counter " + was},
            {"source", "split"}};
        if (part.second)
          event["split_lsb"] = int64_t(part.first);
        lifted.push_back(std::move(event));
        ++numSplit;
      }
    }
    return success();
  }

  /// `reg` under the name of an observer of `kind`: beside it in its path,
  /// labelled by its own name (made a label, and unique). Returns the name.
  std::string rename(seq::FirRegOp reg, StringRef kind, llvm::StringSet<> &names) {
    StringRef full = reg.getName();
    auto [path, last] = full.rsplit('/');
    if (!full.contains('/'))
      last = full, path = "";
    std::string label;
    for (char c : last)
      label += llvm::isAlnum(c) ? c : '_';
    // (`__` ends the kind in an observer's name: none in a label's front.)
    if (label.empty())
      label = "r";
    std::string name;
    for (unsigned n = 0;; ++n) {
      name = ((path.empty() ? "" : path + "/") +
              foldsim::observerName(kind, n ? label + "_" + Twine(n).str() : label))
                 .str();
      if (names.insert(name).second)
        break;
    }
    reg->setAttr("name", StringAttr::get(reg.getContext(), name));
    return name;
  }

  /// `cut`: no count may depend on a readout. Forward from every read-out
  /// counter's readout (its value's uses but its own counting), through
  /// logic, registers, memories, module outputs to the instances' results
  /// and instance operands to the module's arguments: no counter of the
  /// design and no observer may be reached. Refused by name otherwise.
  LogicalResult checkCut() {
    DenseMap<StringAttr, SmallVector<hw::InstanceOp>> instancesOf;
    DenseMap<StringAttr, hw::HWModuleOp> modules;
    for (auto module : getOperation().getOps<hw::HWModuleOp>()) {
      modules[module.getModuleNameAttr()] = module;
      module.walk([&](hw::InstanceOp inst) {
        instancesOf[inst.getModuleNameAttr().getAttr()].push_back(inst);
      });
    }
    for (auto module : getOperation().getOps<hw::HWModuleOp>()) {
      llvm::DenseSet<Operation *> live;
      foldsim::deadStateLive(module, /*keepObservers=*/true, live);
      for (auto from : module.getBodyBlock()->getOps<seq::FirRegOp>()) {
        if (foldsim::parseObserver(from.getName()) || from.getInnerSymAttr() ||
            from.getPreset() || !isCounter(from) || !live.contains(from) ||
            !isReadOutOnly(from))
          continue;
        llvm::DenseSet<Operation *> own = ownCone(from);
        llvm::DenseSet<Value> seen;
        SmallVector<Value> work;
        // What a use makes differ: a user's results; an output, the
        // instances' results; an instance operand, the module's argument; a
        // memory write, the memory (its reads).
        auto visit = [&](OpOperand &use) {
          Operation *user = use.getOwner();
          unsigned k = use.getOperandNumber();
          if (isa<hw::OutputOp>(user)) {
            auto parent = user->getParentOfType<hw::HWModuleOp>();
            for (auto inst : instancesOf.lookup(parent.getModuleNameAttr()))
              work.push_back(inst.getResult(k));
          } else if (auto inst = dyn_cast<hw::InstanceOp>(user)) {
            if (auto callee = modules.lookup(inst.getModuleNameAttr().getAttr()))
              work.push_back(callee.getBodyBlock()->getArgument(k));
          } else {
            if (auto write = dyn_cast<seq::FirMemWriteOp>(user))
              work.push_back(write.getMemory());
            else if (auto rw = dyn_cast<seq::FirMemReadWriteOp>(user))
              work.push_back(rw.getMemory());
            llvm::append_range(work, user->getResults());
          }
        };
        for (OpOperand &use : from.getResult().getUses())
          if (use.getOwner() != from.getOperation() && !own.contains(use.getOwner()))
            visit(use);
        while (!work.empty()) {
          Value v = work.pop_back_val();
          if (!seen.insert(v).second)
            continue;
          if (auto reg = v.getDefiningOp<seq::FirRegOp>();
              reg && (isCounter(reg) || foldsim::parseObserver(reg.getName()))) {
            module.emitError("foldsim-lift-counters cut: the readout of ")
                << from.getName() << " feeds the count of " << reg.getName()
                << ": cutting it would change that count (not exact); use watch";
            return failure();
          }
          for (OpOperand &use : v.getUses())
            visit(use);
        }
      }
    }
    return success();
  }

  /// `values`: foldsim-observer-values' report -- the run-time enable's
  /// parameter and, by module, the registers only some values have.
  std::string param;
  std::map<std::string, std::map<std::string, SmallVector<int64_t>>> partial;
  LogicalResult loadValues() {
    if (values.empty())
      return success();
    auto buffer = llvm::MemoryBuffer::getFile(values);
    if (!buffer)
      return getOperation().emitError("foldsim-lift-counters: cannot read ") << values;
    auto parsed = llvm::json::parse((*buffer)->getBuffer());
    if (!parsed) {
      llvm::consumeError(parsed.takeError());
      return getOperation().emitError("foldsim-lift-counters: ") << values << ": not JSON";
    }
    auto *top = parsed->getAsObject();
    if (!top || !top->getString("param"))
      return getOperation().emitError("foldsim-lift-counters: ") << values << ": no param";
    param = top->getString("param")->str();
    if (auto *regs = top->getObject("registers"))
      for (auto &[module, list] : *regs)
        if (auto *o = list.getAsObject())
          for (auto &[reg, vs] : *o)
            if (auto *a = vs.getAsArray())
              for (auto &v : *a)
                if (auto i = v.getAsInteger())
                  partial[module.str()][reg.str()].push_back(*i);
    return success();
  }

  /// The selected value of `param` in `module`: its input foldscout_<param>,
  /// or (the top) the selector instance's output.
  Value selectOf(hw::HWModuleOp module) {
    for (auto [k, port] : llvm::enumerate(module.getInputNames()))
      if (cast<StringAttr>(port).getValue() == "foldscout_" + param)
        return module.getBodyBlock()->getArgument(k);
    Value sel;
    module.walk([&](hw::InstanceOp inst) {
      auto *def = SymbolTable::lookupNearestSymbolFrom(inst, inst.getModuleNameAttr());
      if (def && def->getAttrOfType<StringAttr>("foldscout.selector") &&
          def->getAttrOfType<StringAttr>("foldscout.selector").getValue() == param &&
          inst.getNumResults() == 1)
        sel = inst.getResult(0);
    });
    return sel;
  }

  void runOnOperation() override {
    llvm::json::Array lifted;
    if (failed(loadValues()))
      return signalPassFailure();
    if ((cut || cutOnly) && failed(checkCut()))
      return signalPassFailure();
    // `split`: MODULE.REG[:instead], by module.
    std::map<std::string, llvm::StringMap<bool>> splits;
    if (!cutOnly)
      for (const std::string &item : split) {
        StringRef what = item;
        auto [name, how] = what.split(':');
        auto [mod, reg] = name.split('.');
        if (mod.empty() || reg.empty() || (!how.empty() && how != "instead")) {
          getOperation().emitError("foldsim-lift-counters split: ")
              << item << ": not MODULE.REG or MODULE.REG:instead";
          return signalPassFailure();
        }
        splits[mod.str()][reg] = !how.empty();
      }
    for (auto &[mod, _] : splits)
      if (!getOperation().lookupSymbol<hw::HWModuleOp>(mod)) {
        getOperation().emitError("foldsim-lift-counters split: no module ")
            << mod << " (a module flattened into its parent keeps no counter of its own name: name the "
            << "module the counter is in after flattening, or make the child a class)";
        return signalPassFailure();
      }
    for (auto module : getOperation().getOps<hw::HWModuleOp>()) {
      auto *body = module.getBodyBlock();
      llvm::StringSet<> names;
      SmallVector<seq::FirRegOp> dead, readOut;
      // Registers of one name: the parts the import split a packed register
      // into, in its order (the low element first). Each part's place in
      // the register it was, for a reference by the RTL's name.
      llvm::StringMap<unsigned> partBits;
      DenseMap<Operation *, std::pair<unsigned, bool>> partOf;
      for (auto reg : body->getOps<seq::FirRegOp>()) {
        unsigned &at = partBits[reg.getName()];
        partOf[reg] = {at, false};
        at += unsigned(std::max<int64_t>(0, hw::getBitWidth(reg.getType())));
      }
      for (auto reg : body->getOps<seq::FirRegOp>())
        partOf[reg].second =
            partBits[reg.getName()] != unsigned(std::max<int64_t>(0, hw::getBitWidth(reg.getType())));
      // `split` first: a counter per child of each named counter (observers
      // the dead state below keeps); `instead`, the counters not lifted.
      llvm::DenseSet<Operation *> instead;
      if (auto it = splits.find(module.getName().str()); it != splits.end()) {
        for (auto reg : body->getOps<seq::FirRegOp>())
          names.insert(reg.getName());
        if (failed(splitCounters(module, it->second, names, partOf, instead, lifted)))
          return signalPassFailure();
      }
      if (splitOnly)
        continue;
      llvm::DenseSet<Operation *> live;
      foldsim::deadStateLive(module, /*keepObservers=*/true, live);
      for (auto reg : body->getOps<seq::FirRegOp>()) {
        names.insert(reg.getName());
        if (foldsim::parseObserver(reg.getName()) || reg.getInnerSymAttr() || reg.getPreset() ||
            !isCounter(reg) || instead.contains(reg))
          continue;
        if (!live.contains(reg))
          dead.push_back(reg);
        else if ((watch || cut || cutOnly) && isReadOutOnly(reg))
          readOut.push_back(reg);
      }
      // `cut`: the target's readout of each read-out counter (every use of its
      // value but its own counting) becomes zero, so the counter is dead and
      // lifted as a dead one is. Exact only if no count depends on a readout:
      // what the readouts feed (through any logic, register or memory) must
      // reach no counter of the design; otherwise refused by name.
      llvm::DenseSet<Operation *> cutRegs;
      if ((cut || cutOnly) && !readOut.empty()) {
        SmallVector<std::pair<seq::FirRegOp, OpOperand *>> readouts;
        for (auto reg : readOut) {
          llvm::DenseSet<Operation *> own = ownCone(reg);
          for (OpOperand &use : reg.getResult().getUses())
            if (use.getOwner() != reg.getOperation() && !own.contains(use.getOwner()))
              readouts.push_back({reg, &use});
        }
        for (auto &[reg, use] : readouts) {
          OpBuilder b(use->getOwner());
          use->set(zeroOf(b, reg.getLoc(), reg.getType()));
          cutRegs.insert(reg);
        }
        if (cutOnly)
          continue;
        // Dead now: lifted with the dead, in the design's order.
        live.clear();
        foldsim::deadStateLive(module, /*keepObservers=*/true, live);
        dead.clear();
        for (auto reg : body->getOps<seq::FirRegOp>())
          if (!live.contains(reg) && !foldsim::parseObserver(reg.getName()) &&
              !reg.getInnerSymAttr() && !reg.getPreset() && isCounter(reg) && !instead.contains(reg))
            dead.push_back(reg);
        for (auto reg : readOut)
          if (live.contains(reg)) {
            module.emitError("foldsim-lift-counters cut: ")
                << reg.getName() << " is still read by the target once its readout is cut";
            return signalPassFailure();
          }
        readOut.clear();
      }
      if (cutOnly)
        continue;
      // A dead counter's cone: the dead registers it reads are its private
      // state. Dead state of another shape (a memory, a register that is no
      // integer) keeps the counter with the dead.
      llvm::DenseSet<Operation *> aux, counters;
      for (auto reg : dead) {
        llvm::DenseSet<Operation *> seen;
        SmallVector<Operation *> mine;
        SmallVector<Value> work{reg.getNext()};
        if (reg.getReset())
          work.append({reg.getReset(), reg.getResetValue()});
        bool ok = true;
        while (ok && !work.empty()) {
          auto *op = work.pop_back_val().getDefiningOp();
          if (!op || op == reg.getOperation() || live.contains(op) || !seen.insert(op).second)
            continue;
          if (auto other = dyn_cast<seq::FirRegOp>(op)) {
            if (hw::getBitWidth(other.getType()) <= 0 || other.getPreset())
              ok = false;
            mine.push_back(op);
            work.push_back(other.getNext());
            if (other.getReset())
              work.append({other.getReset(), other.getResetValue()});
          } else if (isState(op) || op->getNumRegions() || !isMemoryEffectFree(op)) {
            ok = false;
          } else {
            work.append(op->operand_begin(), op->operand_end());
          }
        }
        if (!ok) {
          if (cutRegs.contains(reg)) {
            module.emitError("foldsim-lift-counters cut: ")
                << reg.getName()
                << ": its count reads state of another shape (a memory, a register that is no "
                   "integer), which a lifted counter cannot keep (not exact); use watch";
            return signalPassFailure();
          }
          ++numLeft;
          continue;
        }
        counters.insert(reg);
        aux.insert(mine.begin(), mine.end());
      }
      auto record = [&](seq::FirRegOp reg, StringRef was, StringRef name, StringRef kind,
                        std::pair<unsigned, bool> part) {
        auto parsed = *foldsim::parseObserver(name);
        llvm::json::Object event{
            {"name", name.str()},
            {"module", module.getName().str()},
            {"label", parsed.label},
            {"kind", kind.str()},
            {"width", int64_t(hw::getBitWidth(reg.getType()))},
            {"rtl", was.str()},
            {"desc", kind == "aux"
                         ? ("the design's register " + was + ", which only lifted counters read").str()
                         : ("the design's counter " + was).str()},
            // (An aux register is no sample of the profile: only the snapshot
            // reads its record, under a source of its own.)
            {"source", kind == "aux" ? "lifted-aux" : "lifted"}};
        // (One of several registers of the name: its low bit in the RTL's.)
        if (part.second)
          event["rtl_lsb"] = int64_t(part.first);
        // (A register of a struct type: its counting fields, each by its
        // bits of the register's; the driver makes each a field of the
        // profile, at its bits of the RTL's.)
        if (kind != "aux" && !isa<IntegerType>(reg.getType())) {
          llvm::json::Array fields;
          for (auto &f : countingFields(reg))
            fields.push_back(llvm::json::Object{
                {"field", f.name}, {"lsb", int64_t(f.lsb)}, {"width", int64_t(f.width)}});
          event["fields"] = std::move(fields);
        }
        // (A read-out counter whose readout was cut: the target reads zero.)
        if (cutRegs.contains(reg))
          event["readout"] = "cut";
        lifted.push_back(std::move(event));
      };
      // An observer has no reset of its own (the simulator's zeroes it): the
      // target's becomes a selection of its next value.
      bool failedHold = false;
      auto observer = [&](seq::FirRegOp reg, StringRef kind) {
        std::string was = reg.getName().str();
        auto part = partOf.lookup(reg);
        if (reg.getReset()) {
          OpBuilder b(reg);
          Value next = comb::MuxOp::create(b, reg.getLoc(), reg.getReset(), reg.getResetValue(),
                                           reg.getNext());
          auto plain = seq::FirRegOp::create(b, reg.getLoc(), next, reg.getClk(),
                                             reg.getNameAttr());
          reg.replaceAllUsesWith(plain.getResult());
          reg.erase();
          reg = plain;
        }
        // (A register only some values of the run-time enable have: zero
        // while another is selected, as foldsim-observer-values holds an
        // observer, so a backend's region keeps its own alone.)
        if (failed(holdPartial(module, reg, was)))
          failedHold = true;
        std::string name = rename(reg, kind, names);
        // (An aux register too, unsampled: its RTL name, for the snapshot.)
        record(reg, was, name, kind, part);
      };
      SmallVector<seq::FirRegOp> all(body->getOps<seq::FirRegOp>());
      for (auto reg : all) {
        if (counters.contains(reg)) {
          observer(reg, "cnt");
          ++numLifted;
        } else if (aux.contains(reg)) {
          observer(reg, "aux");
        }
      }
      if (failedHold)
        return signalPassFailure();
      for (auto reg : readOut) {
        std::string was = reg.getName().str();
        record(reg, was, rename(reg, "reg", names), "reg", partOf.lookup(reg));
        ++numWatched;
      }
    }
    if (report.empty() || lifted.empty())
      return;
    // The report: each pass appends (here, over what an earlier run of this
    // pass on the same design wrote).
    llvm::json::Array events;
    if (auto buffer = llvm::MemoryBuffer::getFile(report)) {
      auto parsed = llvm::json::parse((*buffer)->getBuffer());
      if (!parsed) {
        llvm::consumeError(parsed.takeError());
        getOperation().emitError("foldsim-lift-counters: ") << report << ": not JSON";
        return signalPassFailure();
      }
      llvm::StringSet<> mine;
      for (auto &e : lifted)
        mine.insert(*e.getAsObject()->getString("name"));
      if (auto *list = parsed->getAsArray())
        for (auto &e : *list)
          if (auto *o = e.getAsObject(); !o || !mine.contains(o->getString("name").value_or("")))
            events.push_back(e);
    }
    for (auto &e : lifted)
      events.push_back(std::move(e));
    std::error_code ec;
    llvm::raw_fd_ostream os(report, ec);
    if (ec) {
      getOperation().emitError("foldsim-lift-counters: ") << report << ": " << ec.message();
      return signalPassFailure();
    }
    os << llvm::formatv("{0:1}", llvm::json::Value(std::move(events))) << "\n";
  }
};

} // namespace

#else // !FOLDSIM_PROFILE

namespace {
struct LiftCountersPass : public foldsim::impl::LiftCountersBase<LiftCountersPass> {
  using LiftCountersBase::LiftCountersBase;
  void runOnOperation() override {
    getOperation().emitError("foldsim-lift-counters is FOLDSIM_PROFILE's, which this foldsim is "
                             "built without (cmake -DFOLDSIM_PROFILE=ON)");
    signalPassFailure();
  }
};
} // namespace

#endif // FOLDSIM_PROFILE
