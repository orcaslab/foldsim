//===- Equiv.cpp - Two flat modules that compute the same --------------===//
//
// Part of the foldsim project, under the Apache License v2.0 with LLVM Exceptions.
// See https://llvm.org/LICENSE.txt for license information.
// SPDX-License-Identifier: Apache-2.0 WITH LLVM-exception
//
//===----------------------------------------------------------------------===//
//
// `foldsim-equiv`: FoldScout's check of a design that is not the largest one
// with instances left out by its text, but may compute the same: one lane of
// a lane-scanned parent against the design with one instance (where the
// design has no reduction over one lane to scan), two implementations of one
// counter chosen by a generate. Two flat modules `a` and `b` (every module
// inlined) compute the same when, with their inputs (by name) and the state
// of their registers (by name, less the prefixes in `drop`) the same, their
// outputs and their registers' next values are the same.
//
// Two steps around the canonicalizer: `build` makes one module,
// @foldsim_equiv, of both bodies over shared inputs -- the ports, one input
// for each register's state -- whose outputs are each one's outputs and next
// values (`a:<name>`, `b:<name>`), then canonicalize and cse make one value
// of what both compute alike; `check` pairs the outputs: one value, or the
// same value at every assignment of the inputs they read (enumerated up to
// `bits` bits of them). A register that one module alone has is an input of
// its own, read by nothing the other computes, so a value that depends on it
// differs (refused); one whose reset value is a constant it keeps (its next
// value that constant whenever its state is) is that constant.
//
//===----------------------------------------------------------------------===//

#include "foldsim/Passes.h"
#include "circt/Dialect/Comb/CombOps.h"
#include "circt/Dialect/HW/HWOps.h"
#include "circt/Dialect/Seq/SeqOps.h"
#include "mlir/IR/Builders.h"
#include "mlir/IR/IRMapping.h"
#include "mlir/Pass/PassManager.h"
#include "mlir/Pass/PassRegistry.h"
#include "llvm/ADT/MapVector.h"
#include "llvm/ADT/SetVector.h"
#include "llvm/ADT/StringSet.h"
#include "llvm/Support/DJB.h"
#include "llvm/Support/Format.h"
#include "llvm/Support/raw_ostream.h"
#include <array>
#include <chrono>
#include <functional>
#include <map>
#include <set>
#include <tuple>

namespace foldsim {
#define GEN_PASS_DEF_EQUIV
#include "foldsim/Passes.h.inc"
} // namespace foldsim

using namespace mlir;
using namespace circt;

namespace {

struct EquivPass : public foldsim::impl::EquivBase<EquivPass> {
  using EquivBase::EquivBase;
  void runOnOperation() override;
  void build(ModuleOp top);
  void check(ModuleOp top);
  // (A pair of outputs checked again alone: the module of the two, and
  // whether they were shown the same.)
  hw::HWModuleOp aloneMod;
  bool alone = false, aloneSame = false;
};

/// The value of `v` with the block arguments of `env` given; false where an
/// operation is not one it evaluates (or reads an index out of its array).
static bool evaluate(Value v, DenseMap<Value, APInt> &env, APInt &out, unsigned depth = 0) {
  if (auto it = env.find(v); it != env.end()) {
    out = it->second;
    return true;
  }
  auto *op = v.getDefiningOp();
  if (!op || depth > 4000 || op->getNumResults() != 1)
    return false;
  if (auto c = dyn_cast<hw::ConstantOp>(op)) {
    out = c.getValue();
    return env[v] = out, true;
  }
  SmallVector<APInt, 4> in;
  for (Value o : op->getOperands()) {
    APInt x;
    if (!evaluate(o, env, x, depth + 1))
      return false;
    in.push_back(x);
  }
  unsigned w = hw::getBitWidth(v.getType());
  auto fold = [&](auto f) {
    APInt r = in[0];
    for (unsigned i = 1; i < in.size(); ++i)
      r = f(r, in[i]);
    return r;
  };
  if (isa<comb::AddOp>(op))
    out = fold([](const APInt &a, const APInt &b) { return a + b; });
  else if (isa<comb::MulOp>(op))
    out = fold([](const APInt &a, const APInt &b) { return a * b; });
  else if (isa<comb::AndOp>(op))
    out = fold([](const APInt &a, const APInt &b) { return a & b; });
  else if (isa<comb::OrOp>(op))
    out = fold([](const APInt &a, const APInt &b) { return a | b; });
  else if (isa<comb::XorOp>(op))
    out = fold([](const APInt &a, const APInt &b) { return a ^ b; });
  else if (isa<comb::SubOp>(op))
    out = in[0] - in[1];
  else if (isa<comb::ShlOp, comb::ShrUOp, comb::ShrSOp>(op)) {
    uint64_t s = in[1].getActiveBits() > 32 ? w : in[1].getZExtValue();
    if (isa<comb::ShlOp>(op))
      out = s >= w ? APInt(w, 0) : in[0].shl(s);
    else if (isa<comb::ShrUOp>(op))
      out = s >= w ? APInt(w, 0) : in[0].lshr(s);
    else
      out = in[0].ashr(std::min<uint64_t>(s, w - 1));
  } else if (isa<comb::DivUOp, comb::ModUOp, comb::DivSOp, comb::ModSOp>(op)) {
    if (in[1].isZero())
      return false;
    out = isa<comb::DivUOp>(op)   ? in[0].udiv(in[1])
          : isa<comb::ModUOp>(op) ? in[0].urem(in[1])
          : isa<comb::DivSOp>(op) ? in[0].sdiv(in[1])
                                  : in[0].srem(in[1]);
  } else if (auto ic = dyn_cast<comb::ICmpOp>(op)) {
    bool r;
    auto &a = in[0], &b = in[1];
    switch (ic.getPredicate()) {
    case comb::ICmpPredicate::eq: case comb::ICmpPredicate::ceq: case comb::ICmpPredicate::weq:
      r = a == b; break;
    case comb::ICmpPredicate::ne: case comb::ICmpPredicate::cne: case comb::ICmpPredicate::wne:
      r = a != b; break;
    case comb::ICmpPredicate::ult: r = a.ult(b); break;
    case comb::ICmpPredicate::ule: r = a.ule(b); break;
    case comb::ICmpPredicate::ugt: r = a.ugt(b); break;
    case comb::ICmpPredicate::uge: r = a.uge(b); break;
    case comb::ICmpPredicate::slt: r = a.slt(b); break;
    case comb::ICmpPredicate::sle: r = a.sle(b); break;
    case comb::ICmpPredicate::sgt: r = a.sgt(b); break;
    case comb::ICmpPredicate::sge: r = a.sge(b); break;
    }
    out = APInt(1, r);
  } else if (isa<comb::MuxOp>(op)) {
    out = in[0].isOne() ? in[1] : in[2];
  } else if (isa<comb::ConcatOp, hw::ArrayCreateOp, hw::StructCreateOp, hw::ArrayConcatOp>(op)) {
    // (A struct is its fields' bits, the first one's on top; an array its
    // elements', the last operand's lowest.)
    if (in.empty())
      return false;
    out = in[0];
    for (unsigned i = 1; i < in.size(); ++i)
      out = out.concat(in[i]);
  } else if (isa<hw::StructExtractOp, hw::StructInjectOp>(op)) {
    auto st = dyn_cast<hw::StructType>(hw::getCanonicalType(op->getOperand(0).getType()));
    if (!st)
      return false;
    unsigned idx = isa<hw::StructExtractOp>(op) ? cast<hw::StructExtractOp>(op).getFieldIndex()
                                                : cast<hw::StructInjectOp>(op).getFieldIndex();
    auto fields = st.getElements();
    unsigned low = 0;
    for (unsigned i = idx + 1; i < fields.size(); ++i)
      low += hw::getBitWidth(fields[i].type);
    unsigned fw = hw::getBitWidth(fields[idx].type);
    if (isa<hw::StructExtractOp>(op)) {
      out = in[0].extractBits(fw, low);
    } else {
      out = in[0];
      out.insertBits(in[1], low);
    }
  } else if (auto sl = dyn_cast<hw::ArraySliceOp>(op)) {
    auto at = cast<hw::ArrayType>(hw::getCanonicalType(sl.getInput().getType()));
    unsigned ew = hw::getBitWidth(at.getElementType());
    uint64_t i = in[1].getActiveBits() > 32 ? at.getNumElements() : in[1].getZExtValue();
    if (i * ew + w > in[0].getBitWidth())
      return false;
    out = in[0].extractBits(w, i * ew);
  } else if (auto ac = dyn_cast<hw::AggregateConstantOp>(op)) {
    // (Its fields in the order written: as array_create and struct_create.)
    std::function<bool(Attribute, Type, APInt &)> bitsOf = [&](Attribute a, Type t, APInt &r) {
      t = hw::getCanonicalType(t);
      if (auto i = dyn_cast<IntegerAttr>(a)) {
        r = i.getValue().zextOrTrunc(hw::getBitWidth(t));
        return true;
      }
      auto arr = dyn_cast<ArrayAttr>(a);
      if (!arr)
        return false;
      r = APInt::getZeroWidth();
      for (auto [k, e] : llvm::enumerate(arr)) {
        Type et;
        if (auto at = dyn_cast<hw::ArrayType>(t))
          et = at.getElementType();
        else if (auto st = dyn_cast<hw::StructType>(t); st && k < st.getElements().size())
          et = st.getElements()[k].type;
        else
          return false;
        APInt x;
        if (!bitsOf(e, et, x))
          return false;
        r = r.concat(x);
      }
      return r.getBitWidth() == unsigned(hw::getBitWidth(t));
    };
    if (!bitsOf(ac.getFields(), v.getType(), out))
      return false;
  } else if (auto ex = dyn_cast<comb::ExtractOp>(op)) {
    out = in[0].extractBits(w, ex.getLowBit());
  } else if (isa<comb::ReplicateOp>(op)) {
    unsigned n = w / in[0].getBitWidth();
    out = in[0];
    for (unsigned i = 1; i < n; ++i)
      out = out.concat(in[0]);
  } else if (isa<comb::ParityOp>(op)) {
    out = APInt(1, in[0].popcount() & 1);
  } else if (auto get = dyn_cast<hw::ArrayGetOp>(op)) {
    auto at = cast<hw::ArrayType>(get.getInput().getType());
    uint64_t n = at.getNumElements(), i = in[1].getZExtValue();
    if (i >= n)
      return false;
    out = in[0].extractBits(w, i * w);
  } else if (auto inj = dyn_cast<hw::ArrayInjectOp>(op)) {
    auto at = cast<hw::ArrayType>(hw::getCanonicalType(inj.getInput().getType()));
    unsigned ew = hw::getBitWidth(at.getElementType());
    uint64_t n = at.getNumElements(), i = in[1].getActiveBits() > 32 ? n : in[1].getZExtValue();
    if (i >= n)
      return false;
    out = in[0];
    out.insertBits(in[2], i * ew);
  } else if (isa<hw::BitcastOp>(op) && hw::getBitWidth(op->getOperand(0).getType()) == int64_t(w)) {
    out = in[0];
  } else if (isa<hw::WireOp>(op)) {
    out = in[0];
  } else {
    return false;
  }
  return env[v] = out, true;
}

/// A small package of binary decision diagrams (reduced, ordered, no
/// complement edges): a function of the variables is one node, so two values
/// are the same function where their bits are the same nodes. Node 0 is
/// false, node 1 true. `over` is set, and the results are no more to be
/// read, once it holds `limit` nodes.
struct Bdd {
  struct Node {
    unsigned var;
    int lo, hi;
  };
  std::vector<Node> nodes;
  DenseMap<std::tuple<unsigned, int, int>, int> unique;
  DenseMap<std::tuple<int, int, int>, int> cache;
  size_t limit;
  bool over = false;
  explicit Bdd(size_t limit) : limit(limit) {
    nodes.push_back({~0u, 0, 0});
    nodes.push_back({~0u, 1, 1});
  }
  int mk(unsigned v, int lo, int hi) {
    if (lo == hi)
      return lo;
    auto [it, fresh] = unique.try_emplace(std::make_tuple(v, lo, hi), int(nodes.size()));
    if (fresh) {
      nodes.push_back({v, lo, hi});
      over |= nodes.size() >= limit;
    }
    return it->second;
  }
  int var(unsigned v) { return mk(v, 0, 1); }
  int ite(int f, int g, int h) {
    if (over)
      return 0;
    if (f == 1)
      return g;
    if (f == 0)
      return h;
    if (g == h)
      return g;
    if (g == 1 && h == 0)
      return f;
    auto key = std::make_tuple(f, g, h);
    if (auto it = cache.find(key); it != cache.end())
      return it->second;
    unsigned v = std::min({nodes[f].var, nodes[g].var, nodes[h].var});
    auto co = [&](int x, bool high) {
      return nodes[x].var == v ? (high ? nodes[x].hi : nodes[x].lo) : x;
    };
    int lo = ite(co(f, false), co(g, false), co(h, false));
    int hi = ite(co(f, true), co(g, true), co(h, true));
    int r = mk(v, lo, hi);
    cache[key] = r;
    // (The answers kept are bounded with the nodes.)
    over |= cache.size() >= 4 * limit;
    return r;
  }
  int band(int a, int b) { return ite(a, b, 0); }
  int bor(int a, int b) { return ite(a, 1, b); }
  int bnot(int a) { return ite(a, 0, 1); }
  int bxor(int a, int b) { return ite(a, bnot(b), b); }
};

/// A value as the functions of its bits, the lowest first.
using Bits = std::vector<int>;

/// An and-inverter graph, for the functions too large for decision diagrams:
/// a function is a literal, 2 * node + 1 where it is inverted; node 0 is
/// false (literal 0 false, 1 true, as `Bdd`'s). An AND of two literals is one
/// node, so two values built alike are the same literals; what is not the
/// same literal is decided by `Sat`.
struct Aig {
  std::vector<std::pair<int, int>> nodes; // (an AND's literals; {-1, -1}: a variable)
  DenseMap<std::pair<int, int>, int> unique;
  size_t limit;
  bool over = false;
  explicit Aig(size_t limit) : limit(limit) { nodes.push_back({-1, -1}); }
  bool isAnd(int node) const { return nodes[node].first >= 0; }
  int fresh() {
    nodes.push_back({-1, -1});
    over |= nodes.size() >= limit;
    return 2 * int(nodes.size() - 1);
  }
  int band(int a, int b) {
    if (a > b)
      std::swap(a, b);
    if (a == 0 || (a ^ 1) == b)
      return 0;
    if (a == 1 || a == b)
      return b;
    auto [it, made] = unique.try_emplace(std::make_pair(a, b), 2 * int(nodes.size()));
    if (made) {
      nodes.push_back({a, b});
      over |= nodes.size() >= limit;
    }
    return it->second;
  }
  int bnot(int a) { return a ^ 1; }
  int bor(int a, int b) { return band(a ^ 1, b ^ 1) ^ 1; }
  int bxor(int a, int b) {
    if (a <= 1)
      return a ? b ^ 1 : b;
    if (b <= 1)
      return b ? a ^ 1 : a;
    return bor(band(a, b ^ 1), band(a ^ 1, b));
  }
  int ite(int f, int g, int h) {
    if (f <= 1)
      return f ? g : h;
    if (g == h)
      return g;
    return bor(band(f, g), band(f ^ 1, h));
  }
};

/// Whether clauses can hold together (conflict-driven clause learning, two
/// watched literals; a literal is 2 * variable + 1 where negated). Clauses
/// are added between calls of `solve`, which decides them under assumptions:
/// 0 where they cannot hold (shown: every assignment tried or ruled out by a
/// clause learned of the others), 1 where they do (the assignment in `val`
/// until `reset`), -1 past `budget` conflicts.
struct Sat {
  std::vector<std::vector<int>> clauses;
  std::vector<std::vector<int>> watches; // (by literal: the clauses that watch it)
  std::vector<signed char> val;          // (by variable: 0, 1; 2 not set)
  std::vector<int> level, reason, trail, lim, heap, pos;
  std::vector<double> act;
  std::vector<char> phase, seen;
  double inc = 1;
  size_t head = 0;
  bool ok = true;
  uint64_t conflicts = 0;

  bool above(int a, int b) const { return act[a] > act[b]; }
  void up(int i) {
    int v = heap[i];
    for (; i > 0 && above(v, heap[(i - 1) / 2]); i = (i - 1) / 2) {
      heap[i] = heap[(i - 1) / 2];
      pos[heap[i]] = i;
    }
    heap[i] = v;
    pos[v] = i;
  }
  void down(int i) {
    int v = heap[i], n = heap.size();
    for (;;) {
      int c = 2 * i + 1;
      if (c >= n)
        break;
      if (c + 1 < n && above(heap[c + 1], heap[c]))
        ++c;
      if (!above(heap[c], v))
        break;
      heap[i] = heap[c];
      pos[heap[i]] = i;
      i = c;
    }
    heap[i] = v;
    pos[v] = i;
  }
  void put(int v) {
    if (pos[v] >= 0)
      return;
    heap.push_back(v);
    pos[v] = heap.size() - 1;
    up(heap.size() - 1);
  }
  int take() {
    int v = heap[0];
    pos[v] = -1;
    int last = heap.back();
    heap.pop_back();
    if (!heap.empty()) {
      heap[0] = last;
      pos[last] = 0;
      down(0);
    }
    return v;
  }
  int newVar() {
    int v = val.size();
    val.push_back(2);
    level.push_back(0);
    reason.push_back(-1);
    act.push_back(0);
    phase.push_back(0);
    seen.push_back(0);
    pos.push_back(-1);
    watches.emplace_back();
    watches.emplace_back();
    put(v);
    return v;
  }
  int value(int l) const {
    int v = val[l >> 1];
    return v == 2 ? 2 : v ^ (l & 1);
  }
  void enqueue(int l, int why) {
    val[l >> 1] = !(l & 1);
    level[l >> 1] = lim.size();
    reason[l >> 1] = why;
    trail.push_back(l);
  }
  /// The clause that cannot hold under what is set, or -1.
  int propagate() {
    while (head < trail.size()) {
      int np = trail[head++] ^ 1; // (now false)
      auto &ws = watches[np];
      size_t j = 0;
      for (size_t i = 0; i < ws.size(); ++i) {
        int ci = ws[i];
        auto &c = clauses[ci];
        if (c[0] == np)
          std::swap(c[0], c[1]);
        if (value(c[0]) == 1) {
          ws[j++] = ci;
          continue;
        }
        bool moved = false;
        for (size_t k = 2; k < c.size(); ++k)
          if (value(c[k]) != 0) {
            std::swap(c[1], c[k]);
            watches[c[1]].push_back(ci);
            moved = true;
            break;
          }
        if (moved)
          continue;
        ws[j++] = ci;
        if (value(c[0]) == 0) {
          for (++i; i < ws.size(); ++i)
            ws[j++] = ws[i];
          ws.resize(j);
          head = trail.size();
          return ci;
        }
        enqueue(c[0], ci);
      }
      ws.resize(j);
    }
    return -1;
  }
  void reset(size_t to = 0) {
    if (lim.size() <= to)
      return;
    for (size_t i = trail.size(); i-- > size_t(lim[to]);) {
      int v = trail[i] >> 1;
      phase[v] = val[v];
      val[v] = 2;
      put(v);
    }
    trail.resize(lim[to]);
    head = trail.size();
    lim.resize(to);
  }
  /// A clause more (with nothing assumed or decided).
  void add(std::vector<int> c) {
    if (!ok)
      return;
    llvm::sort(c);
    c.erase(std::unique(c.begin(), c.end()), c.end());
    std::vector<int> kept;
    for (size_t i = 0; i < c.size(); ++i) {
      if ((i + 1 < c.size() && (c[i] ^ 1) == c[i + 1]) || value(c[i]) == 1)
        return;
      if (value(c[i]) == 2)
        kept.push_back(c[i]);
    }
    if (kept.empty()) {
      ok = false;
    } else if (kept.size() == 1) {
      enqueue(kept[0], -1);
      ok = propagate() == -1;
    } else {
      watches[kept[0]].push_back(clauses.size());
      watches[kept[1]].push_back(clauses.size());
      clauses.push_back(std::move(kept));
    }
  }
  void bump(int v) {
    if ((act[v] += inc) > 1e100) {
      for (double &a : act)
        a *= 1e-100;
      inc *= 1e-100;
    }
    if (pos[v] >= 0)
      up(pos[v]);
  }
  int solve(ArrayRef<int> assumed, uint64_t budget) {
    if (!ok)
      return 0;
    uint64_t start = conflicts, since = 0, restart = 100;
    for (;;) {
      int confl = propagate();
      if (confl != -1) {
        ++conflicts;
        if (lim.empty()) {
          ok = false;
          return 0;
        }
        // The clause learned: what led to the conflict, back to the one
        // literal of this level that all of it passes through.
        std::vector<int> learnt{0};
        int open = 0, p = -1;
        size_t at = trail.size();
        do {
          auto &c = clauses[confl];
          for (size_t k = p == -1 ? 0 : 1; k < c.size(); ++k) {
            int v = c[k] >> 1;
            if (seen[v] || level[v] == 0)
              continue;
            seen[v] = 1;
            bump(v);
            if (level[v] >= int(lim.size()))
              ++open;
            else
              learnt.push_back(c[k]);
          }
          while (!seen[trail[--at] >> 1])
            ;
          p = trail[at];
          confl = reason[p >> 1];
          seen[p >> 1] = 0;
        } while (--open > 0);
        learnt[0] = p ^ 1;
        size_t back = 0;
        for (size_t k = 1; k < learnt.size(); ++k) {
          seen[learnt[k] >> 1] = 0;
          if (level[learnt[k] >> 1] > level[learnt[1] >> 1])
            std::swap(learnt[1], learnt[k]);
        }
        if (learnt.size() > 1)
          back = level[learnt[1] >> 1];
        reset(back);
        if (learnt.size() == 1) {
          enqueue(learnt[0], -1);
        } else {
          watches[learnt[0]].push_back(clauses.size());
          watches[learnt[1]].push_back(clauses.size());
          clauses.push_back(learnt);
          enqueue(learnt[0], clauses.size() - 1);
        }
        inc *= 1 / 0.95;
        if (conflicts - start > budget) {
          reset();
          return -1;
        }
        if (++since >= restart) {
          since = 0;
          restart += restart / 2;
          reset();
        }
        continue;
      }
      int next = -1;
      while (lim.size() < assumed.size()) {
        int p = assumed[lim.size()];
        if (value(p) == 1) {
          lim.push_back(trail.size());
        } else if (value(p) == 0) {
          reset();
          return 0;
        } else {
          next = p;
          break;
        }
      }
      if (next == -1) {
        while (!heap.empty()) {
          int v = take();
          if (val[v] == 2) {
            next = 2 * v + !phase[v];
            break;
          }
        }
        if (next == -1)
          return 1;
      }
      lim.push_back(trail.size());
      enqueue(next, -1);
    }
  }
};

/// Whether `blast` makes the bits of what `op` computes of its operands'.
static bool blasts(Operation *op) {
  if (op->getNumResults() != 1 || hw::getBitWidth(op->getResult(0).getType()) < 0)
    return false;
  for (Value o : op->getOperands())
    if (hw::getBitWidth(o.getType()) < 0)
      return false;
  if (auto sl = dyn_cast<hw::ArraySliceOp>(op))
    return bool(sl.getLowIndex().getDefiningOp<hw::ConstantOp>());
  return isa<hw::ConstantOp, hw::AggregateConstantOp, comb::AndOp, comb::OrOp, comb::XorOp, comb::AddOp,
             comb::SubOp, comb::MulOp, comb::ICmpOp, comb::MuxOp, comb::ConcatOp, comb::ExtractOp,
             comb::ReplicateOp, comb::ParityOp, comb::ShlOp, comb::ShrUOp, comb::ShrSOp,
             hw::ArrayCreateOp, hw::ArrayConcatOp, hw::ArrayGetOp, hw::ArrayInjectOp, hw::ArraySliceOp,
             hw::StructCreateOp, hw::StructExtractOp, hw::StructInjectOp, hw::BitcastOp, hw::WireOp>(op);
}

/// The bits of what `op` (one that `blasts`) computes of its operands' bits
/// `in`. `past`: where an index is past its array (nothing to read there).
template <class Engine>
static bool blast(Operation *op, ArrayRef<Bits> in, Bits &out, Engine &bdd, int &past) {
  unsigned w = hw::getBitWidth(op->getResult(0).getType());
  out.clear();
  auto constant = [&](const APInt &c) {
    for (unsigned i = 0; i < c.getBitWidth(); ++i)
      out.push_back(c[i]);
  };
  // (a < b, unsigned; the bits of one width.)
  auto ult = [&](const Bits &a, const Bits &b) {
    int lt = 0;
    for (unsigned i = 0; i < a.size(); ++i)
      lt = bdd.ite(bdd.bxor(a[i], b[i]), b[i], lt);
    return lt;
  };
  auto add = [&](const Bits &a, const Bits &b, int carry) {
    Bits r;
    for (unsigned i = 0; i < a.size(); ++i) {
      int x = bdd.bxor(a[i], b[i]);
      r.push_back(bdd.bxor(x, carry));
      carry = bdd.ite(x, carry, a[i]);
    }
    return r;
  };
  // (Whether the index's bits are the number i.)
  auto is = [&](const Bits &idx, uint64_t i) {
    int eq = 1;
    for (unsigned k = 0; k < idx.size(); ++k)
      eq = bdd.band(eq, k < 64 && ((i >> k) & 1) ? idx[k] : bdd.bnot(idx[k]));
    return eq;
  };
  auto beyond = [&](const Bits &idx, uint64_t n) {
    if (idx.size() >= 64 || (uint64_t(1) << idx.size()) <= n)
      return;
    Bits bound;
    for (unsigned k = 0; k < idx.size(); ++k)
      bound.push_back((n >> k) & 1);
    past = bdd.bor(past, bdd.bnot(ult(idx, bound)));
  };
  if (auto c = dyn_cast<hw::ConstantOp>(op)) {
    constant(c.getValue());
  } else if (isa<hw::AggregateConstantOp>(op)) {
    DenseMap<Value, APInt> none;
    APInt c;
    if (!evaluate(op->getResult(0), none, c))
      return false;
    constant(c);
  } else if (isa<comb::AndOp, comb::OrOp, comb::XorOp>(op)) {
    out = in[0];
    for (unsigned k = 1; k < in.size(); ++k)
      for (unsigned i = 0; i < w; ++i)
        out[i] = isa<comb::AndOp>(op)  ? bdd.band(out[i], in[k][i])
                 : isa<comb::OrOp>(op) ? bdd.bor(out[i], in[k][i])
                                       : bdd.bxor(out[i], in[k][i]);
  } else if (isa<comb::AddOp>(op)) {
    out = in[0];
    for (unsigned k = 1; k < in.size(); ++k)
      out = add(out, in[k], 0);
  } else if (isa<comb::SubOp>(op)) {
    Bits nb;
    for (int b : in[1])
      nb.push_back(bdd.bnot(b));
    out = add(in[0], nb, 1);
  } else if (isa<comb::MulOp>(op)) {
    out = in[0];
    for (unsigned k = 1; k < in.size(); ++k) {
      Bits acc(w, 0);
      for (unsigned i = 0; i < w && !bdd.over; ++i) {
        Bits term(w, 0);
        for (unsigned j = i; j < w; ++j)
          term[j] = bdd.band(out[j - i], in[k][i]);
        acc = add(acc, term, 0);
      }
      out = acc;
    }
  } else if (auto ic = dyn_cast<comb::ICmpOp>(op)) {
    Bits a = in[0], b = in[1];
    auto pred = ic.getPredicate();
    bool sign = pred == comb::ICmpPredicate::slt || pred == comb::ICmpPredicate::sle ||
                pred == comb::ICmpPredicate::sgt || pred == comb::ICmpPredicate::sge;
    if (sign && !a.empty()) {
      a.back() = bdd.bnot(a.back());
      b.back() = bdd.bnot(b.back());
    }
    int r;
    switch (pred) {
    case comb::ICmpPredicate::eq: case comb::ICmpPredicate::ceq: case comb::ICmpPredicate::weq:
    case comb::ICmpPredicate::ne: case comb::ICmpPredicate::cne: case comb::ICmpPredicate::wne: {
      r = 1;
      for (unsigned i = 0; i < a.size(); ++i)
        r = bdd.band(r, bdd.bnot(bdd.bxor(a[i], b[i])));
      if (pred == comb::ICmpPredicate::ne || pred == comb::ICmpPredicate::cne ||
          pred == comb::ICmpPredicate::wne)
        r = bdd.bnot(r);
      break;
    }
    case comb::ICmpPredicate::ult: case comb::ICmpPredicate::slt: r = ult(a, b); break;
    case comb::ICmpPredicate::ugt: case comb::ICmpPredicate::sgt: r = ult(b, a); break;
    case comb::ICmpPredicate::uge: case comb::ICmpPredicate::sge: r = bdd.bnot(ult(a, b)); break;
    case comb::ICmpPredicate::ule: case comb::ICmpPredicate::sle: r = bdd.bnot(ult(b, a)); break;
    }
    out.push_back(r);
  } else if (isa<comb::MuxOp>(op)) {
    for (unsigned i = 0; i < w; ++i)
      out.push_back(bdd.ite(in[0][0], in[1][i], in[2][i]));
  } else if (isa<comb::ConcatOp, hw::ArrayCreateOp, hw::StructCreateOp, hw::ArrayConcatOp>(op)) {
    for (unsigned k = in.size(); k-- > 0;)
      out.insert(out.end(), in[k].begin(), in[k].end());
  } else if (auto ex = dyn_cast<comb::ExtractOp>(op)) {
    out.assign(in[0].begin() + ex.getLowBit(), in[0].begin() + ex.getLowBit() + w);
  } else if (isa<comb::ReplicateOp>(op)) {
    for (unsigned i = 0; i < w; ++i)
      out.push_back(in[0][i % in[0].size()]);
  } else if (isa<comb::ParityOp>(op)) {
    int r = 0;
    for (int b : in[0])
      r = bdd.bxor(r, b);
    out.push_back(r);
  } else if (isa<comb::ShlOp, comb::ShrUOp, comb::ShrSOp>(op)) {
    out = in[0];
    int fill = isa<comb::ShrSOp>(op) && w ? in[0][w - 1] : 0;
    for (unsigned k = 0; k < in[1].size(); ++k) {
      uint64_t s = k < 32 ? (uint64_t(1) << k) : w;
      Bits moved(w, fill);
      for (unsigned i = 0; i < w; ++i) {
        if (isa<comb::ShlOp>(op)) {
          if (i >= s)
            moved[i] = out[i - s];
        } else if (i + s < w) {
          moved[i] = out[i + s];
        }
      }
      for (unsigned i = 0; i < w; ++i)
        out[i] = bdd.ite(in[1][k], moved[i], out[i]);
    }
  } else if (auto get = dyn_cast<hw::ArrayGetOp>(op)) {
    uint64_t n = cast<hw::ArrayType>(hw::getCanonicalType(get.getInput().getType())).getNumElements();
    beyond(in[1], n);
    out.assign(w, 0);
    for (uint64_t i = 0; i < n && !bdd.over; ++i) {
      int at = is(in[1], i);
      if (at == 0)
        continue;
      for (unsigned j = 0; j < w; ++j)
        out[j] = bdd.ite(at, in[0][i * w + j], out[j]);
    }
  } else if (auto inj = dyn_cast<hw::ArrayInjectOp>(op)) {
    auto at = cast<hw::ArrayType>(hw::getCanonicalType(inj.getInput().getType()));
    uint64_t n = at.getNumElements();
    unsigned ew = hw::getBitWidth(at.getElementType());
    beyond(in[1], n);
    out = in[0];
    for (uint64_t i = 0; i < n && !bdd.over; ++i) {
      int here = is(in[1], i);
      if (here == 0)
        continue;
      for (unsigned j = 0; j < ew; ++j)
        out[i * ew + j] = bdd.ite(here, in[2][j], out[i * ew + j]);
    }
  } else if (auto sl = dyn_cast<hw::ArraySliceOp>(op)) {
    auto at = cast<hw::ArrayType>(hw::getCanonicalType(sl.getInput().getType()));
    unsigned ew = hw::getBitWidth(at.getElementType());
    uint64_t low = sl.getLowIndex().getDefiningOp<hw::ConstantOp>().getValue().getZExtValue() * ew;
    if (low + w > in[0].size())
      return false;
    out.assign(in[0].begin() + low, in[0].begin() + low + w);
  } else if (isa<hw::StructExtractOp, hw::StructInjectOp>(op)) {
    auto st = dyn_cast<hw::StructType>(hw::getCanonicalType(op->getOperand(0).getType()));
    if (!st)
      return false;
    unsigned idx = isa<hw::StructExtractOp>(op) ? cast<hw::StructExtractOp>(op).getFieldIndex()
                                                : cast<hw::StructInjectOp>(op).getFieldIndex();
    auto fields = st.getElements();
    unsigned low = 0;
    for (unsigned i = idx + 1; i < fields.size(); ++i)
      low += hw::getBitWidth(fields[i].type);
    unsigned fw = hw::getBitWidth(fields[idx].type);
    if (isa<hw::StructExtractOp>(op)) {
      out.assign(in[0].begin() + low, in[0].begin() + low + fw);
    } else {
      out = in[0];
      std::copy(in[1].begin(), in[1].end(), out.begin() + low);
    }
  } else if (isa<hw::BitcastOp, hw::WireOp>(op)) {
    out = in[0];
  } else {
    return false;
  }
  return out.size() == w;
}

static uint64_t simMix(uint64_t h, uint64_t x) {
  h ^= x + 0x9e3779b97f4a7c15ULL + (h << 6) + (h >> 2);
  h *= 0xff51afd7ed558ccdULL;
  return h ^ (h >> 33);
}
static uint64_t simNumber(uint64_t h, const APInt &x) {
  unsigned words = (x.getActiveBits() + 63) / 64;
  h = simMix(h, words);
  for (unsigned i = 0; i < words; ++i)
    h = simMix(h, x.getRawData()[i]);
  return h;
}
static APInt simRandom(uint64_t seed, unsigned w) {
  APInt r(w, 0);
  for (unsigned at = 0; at < w; at += 64) {
    seed = simMix(seed, at + 1);
    r.insertBits(APInt(64, seed).trunc(std::min(64u, w - at)), at);
  }
  return r;
}

/// What the values `roots` of a module's body are with `env` given (its
/// inputs, its registers' states, its memories' reads): every operation
/// under them evaluated, operands first; one that is not evaluated is a
/// number of its own that follows its operands' values (and `salt`'s number
/// for it, where given).
static void simulate(ArrayRef<Value> roots, DenseMap<Value, APInt> &env,
                     llvm::function_ref<uint64_t(Operation *)> salt = nullptr) {
  DenseSet<Operation *> seen;
  for (Value root : roots) {
    auto *rop = root.getDefiningOp();
    if (!rop || env.count(root) || !seen.insert(rop).second)
      continue;
    SmallVector<std::pair<Operation *, unsigned>> stack{{rop, 0}};
    while (!stack.empty()) {
      Operation *op = stack.back().first;
      unsigned i = stack.back().second++;
      if (i < op->getNumOperands()) {
        Value o = op->getOperand(i);
        auto *def = o.getDefiningOp();
        if (def && !env.count(o) && seen.insert(def).second)
          stack.push_back({def, 0});
        continue;
      }
      stack.pop_back();
      for (Value x : op->getResults()) {
        int64_t w = hw::getBitWidth(x.getType());
        if (w < 0 || env.count(x))
          continue;
        APInt val;
        if (!evaluate(x, env, val)) {
          uint64_t seed = llvm::djbHash(op->getName().getStringRef());
          if (salt)
            seed = simMix(seed, salt(op));
          for (Value o : op->getOperands())
            if (auto it = env.find(o); it != env.end())
              seed = simNumber(seed, it->second);
          env[x] = simRandom(seed, unsigned(w));
        }
      }
    }
  }
}

/// What `simulate` starts from in the rounds that tell states and ports
/// apart: the inputs of `m` random by name, a register's state and what a
/// memory's reads give random by `seed` (a number for the state, the same in
/// the two modules where the two are to hold the same; a read's data follows
/// its memory's number, its address and its enable), or zero where `zero`
/// (a state of other types in the two: zero is zero at any width). `moved`:
/// a state at another value than in the round without it.
static void simStart(hw::HWModuleOp m, unsigned round, llvm::function_ref<uint64_t(Operation *)> seed,
                     llvm::function_ref<bool(Operation *)> zero, DenseMap<Value, APInt> &env,
                     DenseMap<Operation *, uint64_t> &memSalt, Operation *moved = nullptr) {
  for (auto [i, name] : llvm::enumerate(m.getInputNames())) {
    Value arg = m.getBodyBlock()->getArgument(i);
    int64_t w = hw::getBitWidth(arg.getType());
    if (w >= 0)
      env[arg] = simRandom(simMix(llvm::djbHash(cast<StringAttr>(name).getValue()), round), unsigned(w));
  }
  for (auto &op : *m.getBodyBlock()) {
    int64_t w = op.getNumResults() == 1 ? hw::getBitWidth(op.getResult(0).getType()) : -1;
    if (w < 0)
      continue;
    if (isa<seq::FirRegOp, seq::CompRegOp>(op)) {
      env[op.getResult(0)] = zero(&op) ? APInt(unsigned(w), 0)
                                       : simRandom(simMix(seed(&op), round + (&op == moved ? 1000 : 0)), unsigned(w));
    } else if (isa<seq::FirMemReadOp>(op)) {
      auto *mem = op.getOperand(0).getDefiningOp();
      if (!mem || zero(mem))
        env[op.getResult(0)] = APInt(unsigned(w), 0);
      else
        memSalt[&op] = simMix(seed(mem), round + (mem == moved ? 1000 : 0));
    }
  }
}

/// A word of fewer bits in the places `at` of one of `width` bits (bit i at
/// at[i]), zeros between.
static APInt placed(const APInt &x, unsigned width, ArrayRef<unsigned> at) {
  APInt r(width, 0);
  for (unsigned i = 0; i < x.getBitWidth(); ++i)
    if (x[i])
      r.setBit(i < at.size() ? at[i] : i);
  return r;
}

/// Reads of one memory that are one read. A model made for every value and
/// bound at one may read a memory at two ports where the design reads at one:
/// each address a function of what its own port read the cycle before (a
/// list walked through a memory of next indices), so that the two are the
/// same only by induction over the cycles, which no pass that compares
/// expressions finds. Reads with a latency of one memory are taken as one
/// class, then told apart while what they are given differs, the reads of a
/// class standing for one value in what the others are given (a partition
/// refined until it holds; hashes first, then the expressions themselves).
/// Those left in a class are given the same at every cycle if they gave the
/// same the cycle before, and start the same (one memory, registers of one
/// start): one read. Each such class keeps its first read.
static void mergeTwinReads(hw::HWModuleOp mod) {
  SmallVector<Operation *> reads;
  DenseMap<Operation *, unsigned> cls;
  {
    DenseMap<Operation *, unsigned> memId;
    for (auto &op : *mod.getBodyBlock())
      if (auto rd = dyn_cast<seq::FirMemReadOp>(op)) {
        auto mem = rd.getMemory().getDefiningOp<seq::FirMemOp>();
        if (!mem || mem.getReadLatency() == 0)
          continue;
        reads.push_back(&op);
        cls[&op] = memId.try_emplace(mem.getOperation(), memId.size()).first->second;
      }
    DenseMap<unsigned, unsigned> count;
    bool any = false;
    for (auto *r : reads)
      any |= ++count[cls[r]] > 1;
    if (!any)
      return;
  }
  auto through = [](Value v) {
    while (auto w = v.getDefiningOp<hw::WireOp>())
      v = w.getInput();
    return v;
  };
  // (A value by its expression: a read of a class by the class, a state or
  // an input by itself.)
  auto leaf = [&](Value v, uint64_t &h) {
    Operation *def = v.getDefiningOp();
    if (!def) {
      h = llvm::hash_combine(1, v.getAsOpaquePointer());
      return true;
    }
    if (auto it = cls.find(def); it != cls.end()) {
      h = llvm::hash_combine(2, it->second);
      return true;
    }
    if (isa<seq::FirRegOp, seq::CompRegOp, seq::FirMemOp, seq::FirMemReadOp>(def) || def->getNumRegions() ||
        def->getNumOperands() == 0) {
      h = llvm::hash_combine(3, v.getAsOpaquePointer());
      return true;
    }
    return false;
  };
  auto hashOf = [&](Value root, DenseMap<Value, uint64_t> &memo) {
    SmallVector<std::pair<Value, unsigned>> stack;
    stack.push_back({through(root), 0});
    while (!stack.empty()) {
      auto [v, next] = stack.back();
      uint64_t h;
      if (memo.count(v)) {
        stack.pop_back();
        continue;
      }
      if (leaf(v, h)) {
        memo[v] = h;
        stack.pop_back();
        continue;
      }
      Operation *def = v.getDefiningOp();
      if (next < def->getNumOperands()) {
        ++stack.back().second;
        Value o = through(def->getOperand(next));
        if (!memo.count(o))
          stack.push_back({o, 0});
        continue;
      }
      h = llvm::hash_combine(4, def->getName().getAsOpaquePointer(), def->getAttrDictionary().getAsOpaquePointer(),
                             v.getType().getAsOpaquePointer(), cast<OpResult>(v).getResultNumber());
      for (Value o : def->getOperands())
        h = llvm::hash_combine(h, memo.lookup(through(o)));
      memo[v] = h;
      stack.pop_back();
    }
    return memo.lookup(through(root));
  };
  auto same = [&](Value x0, Value y0) {
    SmallVector<std::pair<Value, Value>> work{{through(x0), through(y0)}};
    DenseSet<std::pair<Value, Value>> seen;
    while (!work.empty()) {
      auto [x, y] = work.pop_back_val();
      if (x == y || !seen.insert({x, y}).second)
        continue;
      Operation *dx = x.getDefiningOp(), *dy = y.getDefiningOp();
      if (!dx || !dy)
        return false;
      auto cx = cls.find(dx), cy = cls.find(dy);
      if (cx != cls.end() || cy != cls.end()) {
        if (cx == cls.end() || cy == cls.end() || cx->second != cy->second)
          return false;
        continue;
      }
      uint64_t h;
      if (leaf(x, h) || leaf(y, h) || dx->getName() != dy->getName() ||
          dx->getAttrDictionary() != dy->getAttrDictionary() || x.getType() != y.getType() ||
          dx->getNumOperands() != dy->getNumOperands() ||
          cast<OpResult>(x).getResultNumber() != cast<OpResult>(y).getResultNumber())
        return false;
      for (unsigned i = 0; i < dx->getNumOperands(); ++i)
        work.push_back({through(dx->getOperand(i)), through(dy->getOperand(i))});
    }
    return true;
  };
  unsigned fresh = reads.size();
  for (bool stable = false; !stable;) {
    stable = true;
    // (By hashes, until no class parts.)
    for (bool parted = true; parted;) {
      DenseMap<Value, uint64_t> memo;
      std::map<std::pair<unsigned, uint64_t>, unsigned> next;
      DenseMap<Operation *, unsigned> to;
      for (auto *r : reads) {
        uint64_t h = 0;
        for (unsigned i = 1; i < r->getNumOperands(); ++i)
          h = llvm::hash_combine(h, hashOf(r->getOperand(i), memo));
        to[r] = next.try_emplace({cls[r], h}, next.size()).first->second;
      }
      DenseSet<unsigned> before;
      for (auto *r : reads)
        before.insert(cls[r]);
      parted = next.size() != before.size();
      cls = std::move(to);
      fresh = next.size();
    }
    // (By the expressions: a read not given what its class's first is, apart.)
    DenseMap<unsigned, Operation *> first;
    for (auto *r : reads) {
      auto [it, isNew] = first.try_emplace(cls[r], r);
      if (isNew)
        continue;
      bool ok = r->getNumOperands() == it->second->getNumOperands();
      for (unsigned i = 1; ok && i < r->getNumOperands(); ++i)
        ok = same(r->getOperand(i), it->second->getOperand(i));
      if (!ok) {
        cls[r] = fresh++;
        stable = false;
      }
    }
  }
  DenseMap<unsigned, Operation *> first;
  for (auto *r : reads) {
    auto [it, isNew] = first.try_emplace(cls[r], r);
    if (isNew)
      continue;
    if (getenv("FOLDSIM_EQUIV_DEBUG"))
      llvm::errs() << "foldsim-equiv: two reads of mem:"
                   << r->getOperand(0).getDefiningOp()->getAttrOfType<StringAttr>("name") << " in " << mod.getName()
                   << " are one\n";
    r->replaceAllUsesWith(it->second);
    r->erase();
  }
}


/// One form for two things the passes before leave in either form, in both
/// modules alike. An operation said to be of two states is the operation (a
/// model here has no other state). An AND, OR or XOR whose operands are all
/// concatenations (or constants) cut at the same places is the concatenation
/// of that operation on each field: a word assembled field by field and
/// selected, against the selected words assembled.
static void oneForm(hw::HWModuleOp mod) {
  OpBuilder b(mod.getContext());
  for (bool more = true; more;) {
    more = false;
    SmallVector<Operation *> ops;
    for (auto &op : *mod.getBodyBlock())
      ops.push_back(&op);
    for (auto *op : ops) {
      if (op->hasAttr("twoState"))
        op->removeAttr("twoState");
      if (!isa<comb::AndOp, comb::OrOp, comb::XorOp>(op) || op->getNumOperands() < 2)
        continue;
      unsigned width = hw::getBitWidth(op->getResult(0).getType());
      // (The places every concatenation is cut at, from the low end.)
      std::set<unsigned> cuts;
      bool first = true, fits = true;
      for (Value o : op->getOperands()) {
        if (o.getDefiningOp<hw::ConstantOp>())
          continue;
        auto cat = o.getDefiningOp<comb::ConcatOp>();
        if (!cat) {
          fits = false;
          break;
        }
        std::set<unsigned> own;
        unsigned at = width;
        for (Value part : cat.getInputs()) {
          at -= hw::getBitWidth(part.getType());
          if (at)
            own.insert(at);
        }
        if (first)
          cuts = own;
        else
          for (auto it = cuts.begin(); it != cuts.end();)
            it = own.count(*it) ? std::next(it) : cuts.erase(it);
        first = false;
      }
      if (!fits || first || cuts.empty())
        continue;
      b.setInsertionPoint(op);
      Location loc = op->getLoc();
      SmallVector<Value> fields; // (the highest first)
      unsigned hi = width;
      SmallVector<unsigned> lows(cuts.rbegin(), cuts.rend());
      lows.push_back(0);
      for (unsigned lo : lows) {
        SmallVector<Value> ins;
        for (Value o : op->getOperands()) {
          if (auto c = o.getDefiningOp<hw::ConstantOp>()) {
            ins.push_back(hw::ConstantOp::create(b, loc, c.getValue().extractBits(hi - lo, lo)));
            continue;
          }
          auto cat = o.getDefiningOp<comb::ConcatOp>();
          SmallVector<Value> parts;
          unsigned at = width;
          for (Value part : cat.getInputs()) {
            at -= hw::getBitWidth(part.getType());
            if (at >= lo && at < hi)
              parts.push_back(part);
          }
          ins.push_back(parts.size() == 1 ? parts[0] : comb::ConcatOp::create(b, loc, parts).getResult());
        }
        Value field = isa<comb::AndOp>(op)  ? comb::AndOp::create(b, loc, ins, false).getResult()
                      : isa<comb::OrOp>(op) ? comb::OrOp::create(b, loc, ins, false).getResult()
                                            : comb::XorOp::create(b, loc, ins, false).getResult();
        fields.push_back(field);
        hi = lo;
      }
      op->getResult(0).replaceAllUsesWith(comb::ConcatOp::create(b, loc, fields).getResult());
      op->erase();
      more = true;
    }
  }
}


/// Values as literals of one and-inverter graph, each made once: an
/// operation that `blast` computes of its operands' bits; anything else (an
/// input, an operation with no bits to compute, an array read whose index
/// may pass the array) free bits of its own.
struct Blaster {
  Aig aig{size_t(1) << 28};
  DenseMap<Value, Bits> blasted;
  std::vector<Value> opaque; // (the values of free bits that are no inputs)
  bool bits(Value root) {
    SmallVector<Value> stack{root};
    while (!stack.empty()) {
      Value x = stack.back();
      if (blasted.count(x)) {
        stack.pop_back();
        continue;
      }
      int64_t width = hw::getBitWidth(x.getType());
      if (width < 0)
        return false;
      auto *op = x.getDefiningOp();
      bool computed = op && blasts(op);
      if (computed) {
        bool ready = true;
        for (Value o : op->getOperands())
          if (!blasted.count(o)) {
            stack.push_back(o);
            ready = false;
          }
        if (!ready)
          continue;
        SmallVector<Bits, 4> in;
        for (Value o : op->getOperands())
          in.push_back(blasted[o]);
        Bits bitsOut;
        int past = 0;
        computed = blast(op, in, bitsOut, aig, past) && past == 0;
        if (computed)
          blasted[x] = std::move(bitsOut);
      }
      if (!computed) {
        Bits free;
        for (int64_t i = 0; i < width; ++i)
          free.push_back(aig.fresh());
        blasted[x] = std::move(free);
        if (!isa<BlockArgument>(x))
          opaque.push_back(x);
      }
      stack.pop_back();
      if (aig.over)
        return false;
    }
    return true;
  }
};

/// Two literals of a graph decided by a solver of their own, given the
/// logic under them a few levels at a time (what is below is left free, so
/// two shown the same over free values are the same; two that differ there
/// are tried again with more of the logic, down to the variables). The
/// nodes of `zero` are what it gives them throughout (what is taken as
/// known). 1: the
/// same; 2: they differ, at the assignment left in `sat` (of the nodes
/// `vars` names by its variables, `varAt` their variables); 0: not decided
/// within the solver's budget.
struct LiteralSolver {
  Aig &aig;
  std::vector<int> varAt, givenAt; // (by node: its variable in the solver at work, the solver given it)
  int solvers = 0;
  uint64_t solved = 0, deepened = 0;
  Sat sat;
  std::vector<int> vars;
  /// Nodes shown the same as a literal (with nothing taken as known): told
  /// to every solver that meets one, so that what a bit of a sum was shown
  /// is there for the bit above it.
  DenseMap<int, int> shown;
  explicit LiteralSolver(Aig &aig) : aig(aig) {}
  /// What each node gives at some random assignments of the variables (64 a
  /// word): two literals that differ there are not the same.
  std::vector<uint64_t> sig;
  uint64_t at(int l) {
    for (size_t n = sig.size(); n < aig.nodes.size(); ++n) {
      auto [a, b] = aig.nodes[n];
      uint64_t h = (n + 1) * 0x9e3779b97f4a7c15ULL;
      h ^= h >> 29;
      h *= 0xbf58476d1ce4e5b9ULL;
      h ^= h >> 32;
      sig.push_back(n == 0 ? 0
                    : a < 0 ? h
                            : (sig[a >> 1] ^ (a & 1 ? ~uint64_t(0) : 0)) & (sig[b >> 1] ^ (b & 1 ? ~uint64_t(0) : 0)));
    }
    return sig[l >> 1] ^ (l & 1 ? ~uint64_t(0) : 0);
  }
  /// `same`, after the gates under the two taken together, where both are
  /// gates of two inputs that agree pairwise at the random assignments:
  /// each such pair shown first (and kept in `shown`), so that two cones of
  /// one shape that part far below are shown from where they part upward,
  /// once for every bit that reads them.
  DenseMap<std::pair<int, int>, int> tried;
  int together(int x, int y, unsigned depth = 0) {
    if (x == y)
      return 1;
    if (x > y)
      std::swap(x, y);
    if (at(x) != at(y))
      return depth ? 2 : same(x, y);
    auto [it, fresh] = tried.try_emplace(std::make_pair(x, y), 0);
    if (!fresh)
      return it->second;
    int nx = x >> 1, ny = y >> 1;
    if (depth < 1500 && (x & 1) == (y & 1) && aig.isAnd(nx) && aig.isAnd(ny)) {
      auto [a, b] = aig.nodes[nx];
      auto [c, d] = aig.nodes[ny];
      if (at(a) == at(c) && at(b) == at(d)) {
        together(a, c, depth + 1);
        together(b, d, depth + 1);
      } else if (at(a) == at(d) && at(b) == at(c)) {
        together(a, d, depth + 1);
        together(b, c, depth + 1);
      }
    }
    int r = same(x, y);
    return tried[{x, y}] = r;
  }
  bool has(int node) const {
    return varAt[node] >= 0 && size_t(varAt[node]) < vars.size() && vars[varAt[node]] == node;
  }
  int same(int x, int y, const DenseMap<int, bool> *zero = nullptr) {
    varAt.resize(aig.nodes.size(), -1);
    givenAt.resize(aig.nodes.size(), -1);
    sat = Sat();
    vars.clear();
    int mine = ++solvers;
    std::function<int(int)> lit = [&](int l) -> int {
      int node = l >> 1;
      if (!has(node)) {
        varAt[node] = sat.newVar();
        vars.push_back(node);
        if (node == 0)
          sat.add({2 * varAt[node] + 1});
        else if (zero)
          if (auto it = zero->find(node); it != zero->end())
            sat.add({2 * varAt[node] + (it->second ? 0 : 1)});
        if (auto it = shown.find(node); it != shown.end()) {
          int mine_ = 2 * varAt[node], other = lit(it->second);
          sat.add({mine_ ^ 1, other});
          sat.add({mine_, other ^ 1});
        }
      }
      return 2 * varAt[node] + (l & 1);
    };
    std::vector<int> frontier{x >> 1, y >> 1};
    auto deepen = [&](unsigned levels) {
      for (unsigned l = 0; l < levels && !frontier.empty(); ++l) {
        std::vector<int> next;
        for (int n : frontier) {
          if (!aig.isAnd(n) || givenAt[n] == mine)
            continue;
          givenAt[n] = mine;
          auto [a, b] = aig.nodes[n];
          int ln = lit(2 * n), la = lit(a), lb = lit(b);
          sat.add({ln ^ 1, la});
          sat.add({ln ^ 1, lb});
          sat.add({ln, la ^ 1, lb ^ 1});
          next.push_back(a >> 1);
          next.push_back(b >> 1);
        }
        frontier = std::move(next);
      }
      llvm::erase_if(frontier, [&](int n) { return !aig.isAnd(n) || givenAt[n] == mine; });
    };
    int lx = lit(x), ly = lit(y);
    for (unsigned levels = 6;; levels *= 3) {
      deepen(levels);
      ++deepened;
      bool deeper = false;
      for (int side : {0, 1}) {
        ++solved;
        int r = sat.solve({lx ^ side, ly ^ side ^ 1}, 200000);
        if (r == 0)
          continue;
        if (r == -1)
          return 0;
        if (frontier.empty())
          return 2;
        sat.reset();
        deeper = true;
        break;
      }
      if (!deeper) {
        if (!zero && x > 1 && y > 1) {
          shown.try_emplace(x >> 1, y ^ (x & 1));
          shown.try_emplace(y >> 1, x ^ (y & 1));
        }
        return 1;
      }
    }
  }
};

void EquivPass::build(ModuleOp top) {
  auto ma = top.lookupSymbol<hw::HWModuleOp>(a);
  auto mb = top.lookupSymbol<hw::HWModuleOp>(b);
  if (!ma || !mb) {
    top.emitError("foldsim-equiv: no module ") << (ma ? b : a);
    return signalPassFailure();
  }
  // (A wire is its input: one kept for its attributes -- a fanout hint --
  // and written twice where a model was inlined twice is no value of its
  // own, which the check would take as an input it cannot see through.)
  for (auto mod : {ma, mb}) {
    SmallVector<hw::WireOp> wires(mod.getBodyBlock()->getOps<hw::WireOp>());
    for (auto wire : wires) {
      wire.getResult().replaceAllUsesWith(wire.getInput());
      wire.erase();
    }
  }
  mergeTwinReads(ma);
  mergeTwinReads(mb);
  oneForm(ma);
  oneForm(mb);
  // A register's name, less a prefix of `drop`; one of b paired with one of
  // a (below): a's.
  DenseMap<Operation *, std::string> paired;
  auto regName = [&](Operation *reg) {
    if (auto it = paired.find(reg); it != paired.end())
      return it->second;
    StringRef n = reg->getAttrOfType<StringAttr>("name")
                      ? reg->getAttrOfType<StringAttr>("name").getValue()
                      : StringRef();
    for (auto &p : drop)
      if (n.starts_with(p))
        return n.drop_front(p.size()).str();
    // (An instance of `inside` anywhere on the way to the register: the
    // name without it.)
    if (!inside.empty()) {
      SmallVector<StringRef> parts;
      n.split(parts, '/');
      std::string kept;
      for (auto [i, part] : llvm::enumerate(parts)) {
        if (i + 1 < parts.size() && llvm::is_contained(inside, part.str()))
          continue;
        kept += (kept.empty() ? "" : "/") + part.str();
      }
      return kept;
    }
    return n.str();
  };
  // Registers (and memories) of one name in a module (an array of registers
  // split into its elements, each with the array's name; a memory split in
  // banks): each one a state of its own,
  // `<name>#<k>`, and one of b the state of the one of a it stands for. Which
  // one is found by what each computes, not by the order they are written in
  // (the passes before leave the elements in either order): a register's
  // colour is its name and type, then, round by round, its next value's
  // shape (and its reset's) over the ports by name and the registers by
  // their colours, until no round tells more apart; those of one colour in
  // the two are paired in the order written, as are the ones left. Any
  // pairing is sound -- it is the states assumed alike, and a wrong one fails
  // the check.
  {
    hw::HWModuleOp mods[2] = {ma, mb};
    llvm::StringMap<SmallVector<Operation *>> byName[2];
    bool any = false;
    for (unsigned k : {0u, 1u})
      for (auto &op : *mods[k].getBodyBlock())
        if (isa<seq::FirRegOp, seq::CompRegOp, seq::FirMemOp>(op)) {
          auto &v = byName[k][regName(&op)];
          v.push_back(&op);
          any |= v.size() > 1;
        }
    if (any && ordered) {
      // (`ordered`: the two write their states of one name in one order --
      // a design before and after a step that keeps them --, so each is
      // the other's of its place; nothing is searched.)
      for (unsigned k : {0u, 1u})
        for (auto &[n, v] : byName[k])
          if (v.size() > 1 || (byName[1 - k].count(n) && byName[1 - k][n].size() > 1))
            for (auto [i, r] : llvm::enumerate(v))
              paired[r] = n.str() + "#" + std::to_string(i);
    } else if (any) {
      DenseMap<Operation *, llvm::hash_code> colour;
      auto distinct = [&] {
        DenseSet<size_t> seen[2];
        for (unsigned k : {0u, 1u})
          for (auto &[n, v] : byName[k])
            for (auto *r : v)
              seen[k].insert(size_t(colour.lookup(r)));
        return seen[0].size() + seen[1].size();
      };
      for (unsigned k : {0u, 1u})
        for (auto &[n, v] : byName[k])
          for (auto *r : v)
            colour.try_emplace(r, llvm::hash_combine(StringRef(n), r->getResult(0).getType()));
      size_t classes = distinct();
      for (unsigned round = 0; round < 64; ++round) {
        DenseMap<Operation *, llvm::hash_code> nextColour;
        for (unsigned k : {0u, 1u}) {
          DenseMap<Value, llvm::hash_code> memo;
          for (auto [i, name] : llvm::enumerate(mods[k].getInputNames()))
            memo.try_emplace(mods[k].getBodyBlock()->getArgument(i),
                             llvm::hash_combine(cast<StringAttr>(name).getValue(),
                                                mods[k].getInputTypes()[i]));
          for (auto &[n, v] : byName[k])
            for (auto *r : v)
              memo.try_emplace(r->getResult(0), colour.lookup(r));
          // (The body is a graph: each value's shape once its operands' are.)
          auto shape = [&](Value root) {
            SmallVector<Value> todo{root};
            DenseSet<Value> open;
            while (!todo.empty()) {
              Value x = todo.back();
              if (memo.count(x)) {
                todo.pop_back();
                continue;
              }
              auto *op = x.getDefiningOp();
              open.insert(x);
              bool ready = true;
              for (Value o : op->getOperands())
                if (!memo.count(o)) {
                  // (A loop through no register, or a value that no
                  // operation here makes: left as its type.)
                  if (open.count(o) || !o.getDefiningOp())
                    memo.try_emplace(o, mlir::hash_value(o.getType()));
                  else
                    todo.push_back(o), ready = false;
                }
              if (!ready)
                continue;
              todo.pop_back();
              open.erase(x);
              SmallVector<size_t> in;
              for (Value o : op->getOperands())
                in.push_back(size_t(memo.lookup(o)));
              if (isa<comb::AndOp, comb::OrOp, comb::XorOp, comb::AddOp, comb::MulOp>(op))
                llvm::sort(in);
              llvm::hash_code h = llvm::hash_combine(op->getName().getStringRef(), x.getType(),
                                                     cast<OpResult>(x).getResultNumber(),
                                                     llvm::hash_combine_range(in.begin(), in.end()));
              for (auto attr : op->getAttrs())
                if (attr.getName() != "sv.namehint" && attr.getName() != "name")
                  h = llvm::hash_combine(h, attr.getName().getValue(), attr.getValue());
              memo.try_emplace(x, h);
            }
            return memo.lookup(root);
          };
          for (auto &[n, v] : byName[k])
            for (auto *r : v) {
              llvm::hash_code h = colour.lookup(r);
              for (Value o : r->getOperands())
                if (hw::getBitWidth(o.getType()) >= 0)
                  h = llvm::hash_combine(h, shape(o));
              // (A memory's next contents: its write ports' operands, in
              // the order written.)
              if (isa<seq::FirMemOp>(r))
                for (auto *user : r->getResult(0).getUsers())
                  if (isa<seq::FirMemWriteOp>(user))
                    for (Value o : user->getOperands())
                      if (o != r->getResult(0) && hw::getBitWidth(o.getType()) >= 0)
                        h = llvm::hash_combine(h, shape(o));
              nextColour[r] = h;
            }
        }
        colour = std::move(nextColour);
        size_t now = distinct();
        if (now == classes)
          break;
        classes = now;
      }
      // The two modules may be two forms of one function (a model
      // generalized and bound at a value against the value's own; each a
      // union of an enable's bodies, with the states of one name of every
      // body): shapes then tell nothing across the two. A second colour, by
      // what each state is given: its name and type, then, round by round,
      // its next value (reset value, written data) at random inputs and
      // states -- a state of one name alone its name's number, one of
      // several its colour's, one of other types in the two zero -- until
      // no round tells more apart. States left by their shapes are paired
      // by these, the rest in the order written.
      DenseMap<Operation *, uint64_t> given;
      {
        llvm::StringMap<Type> typeOf;
        llvm::StringSet<> mixed;
        for (unsigned k : {0u, 1u})
          for (auto &[n, v] : byName[k])
            for (auto *r : v) {
              auto [it, fresh] = typeOf.try_emplace(n, r->getResult(0).getType());
              if (!fresh && it->second != r->getResult(0).getType())
                mixed.insert(n);
            }
        auto several = [&](StringRef n) {
          auto x = byName[0].find(n), y = byName[1].find(n);
          return (x != byName[0].end() && x->second.size() > 1) || (y != byName[1].end() && y->second.size() > 1);
        };
        SmallVector<Operation *> group[2];
        DenseMap<Operation *, std::string> nameOf;
        auto isMixed = [&](Operation *state) { return mixed.count(nameOf.lookup(state)) > 0; };
        // (A state's number: its colour, or its name's where it is the one of its name.)
        auto seedOf = [&](Operation *state) {
          auto it = given.find(state);
          return it != given.end() ? it->second : uint64_t(llvm::djbHash(nameOf.lookup(state)));
        };
        for (unsigned k : {0u, 1u})
          for (auto &[n, v] : byName[k])
            for (auto *r : v) {
              nameOf[r] = n.str();
              if (several(n) && !mixed.count(n)) {
                group[k].push_back(r);
                given[r] = simMix(llvm::djbHash(n), size_t(mlir::hash_value(r->getResult(0).getType())));
              }
            }
        auto classes = [&] {
          DenseSet<uint64_t> seen;
          for (auto &[r, c] : given)
            seen.insert(c);
          return seen.size();
        };
        size_t before = classes();
        const unsigned rounds = 4;
        for (unsigned pass = 0; pass < 64 && !given.empty(); ++pass) {
          DenseMap<Operation *, uint64_t> next;
          for (unsigned k : {0u, 1u}) {
            // (What each is given: a register's next and reset values, a
            // memory's write ports' operands.)
            SmallVector<std::pair<Operation *, Value>> roots;
            for (auto *r : group[k]) {
              if (auto reg = dyn_cast<seq::FirRegOp>(r)) {
                roots.push_back({r, reg.getNext()});
                if (reg.hasReset())
                  roots.push_back({r, reg.getResetValue()});
              } else if (auto reg = dyn_cast<seq::CompRegOp>(r)) {
                roots.push_back({r, reg.getInput()});
              } else {
                for (auto *user : r->getResult(0).getUsers())
                  if (isa<seq::FirMemWriteOp>(user))
                    for (Value o : user->getOperands())
                      if (o != r->getResult(0) && hw::getBitWidth(o.getType()) >= 0)
                        roots.push_back({r, o});
              }
              next[r] = given.lookup(r);
            }
            SmallVector<Value> values;
            for (auto &[r, v] : roots)
              values.push_back(v);
            for (unsigned round = 0; round < rounds; ++round) {
              DenseMap<Value, APInt> env;
              DenseMap<Operation *, uint64_t> memSalt;
              simStart(mods[k], round, seedOf, isMixed, env, memSalt);
              simulate(values, env, [&](Operation *op) { return memSalt.lookup(op); });
              for (auto &[r, v] : roots)
                if (auto it = env.find(v); it != env.end())
                  next[r] = simNumber(next[r], it->second);
            }
          }
          given = std::move(next);
          size_t now = classes();
          if (now == before)
            break;
          before = now;
        }
        // States of one name given the same (the copies of one register
        // in the bodies of a union, each written as the other) are told
        // apart by what reads them: with one of them alone at another
        // value, the outputs and next values that move (by name; a state
        // of several by its colour) and what they move to.
        hw::HWModuleOp sides[2] = {ma, mb};
        DenseMap<Operation *, uint64_t> read;
        for (unsigned k : {0u, 1u}) {
          std::map<std::pair<std::string, uint64_t>, unsigned> count;
          for (auto *r : group[k])
            ++count[{nameOf.lookup(r), given.lookup(r)}];
          SmallVector<Operation *> ties;
          for (auto *r : group[k])
            if (count[{nameOf.lookup(r), given.lookup(r)}] > 1)
              ties.push_back(r);
          if (ties.empty())
            continue;
          SmallVector<std::pair<uint64_t, Value>> roots;
          for (auto &op : *sides[k].getBodyBlock()) {
            auto key = [&](Operation *state) {
              auto it = given.find(state);
              return it != given.end() ? it->second : uint64_t(llvm::djbHash("next:" + nameOf.lookup(state)));
            };
            if (auto reg = dyn_cast<seq::FirRegOp>(op))
              roots.push_back({key(&op), reg.getNext()});
            else if (auto reg = dyn_cast<seq::CompRegOp>(op))
              roots.push_back({key(&op), reg.getInput()});
            else if (auto wr = dyn_cast<seq::FirMemWriteOp>(op)) {
              for (auto &use : op.getOpOperands())
                if (use.get() != wr.getMemory() && hw::getBitWidth(use.get().getType()) >= 0)
                  roots.push_back({simMix(key(wr.getMemory().getDefiningOp()), use.getOperandNumber()), use.get()});
            } else if (auto o = dyn_cast<hw::OutputOp>(op))
              for (auto [i, v] : llvm::enumerate(o.getOperands()))
                if (hw::getBitWidth(v.getType()) >= 0)
                  roots.push_back({llvm::djbHash(("out:" + sides[k].getOutputName(i)).str()), v});
          }
          SmallVector<Value> values;
          for (auto &[key, v] : roots)
            values.push_back(v);
          for (unsigned round = 0; round < 6; ++round) {
            // (`moved`: the state at another value, or none.)
            auto run = [&](Operation *moved, DenseMap<Value, APInt> &env) {
              DenseMap<Operation *, uint64_t> memSalt;
              simStart(sides[k], round, seedOf, isMixed, env, memSalt, moved);
              simulate(values, env, [&](Operation *op) { return memSalt.lookup(op); });
            };
            DenseMap<Value, APInt> base;
            run(nullptr, base);
            for (auto *r : ties) {
              DenseMap<Value, APInt> env;
              run(r, env);
              std::vector<uint64_t> moves;
              for (auto &[key, v] : roots) {
                auto x = base.find(v), y = env.find(v);
                if (x != base.end() && y != env.end() && x->second != y->second)
                  moves.push_back(simNumber(key, y->second));
              }
              llvm::sort(moves);
              uint64_t h = simMix(read.lookup(r), moves.size());
              for (uint64_t m : moves)
                h = simMix(h, m);
              read[r] = h;
            }
          }
        }
        for (auto &[r, h] : read)
          given[r] = simMix(given.lookup(r), h);
        // Those still alike (a read that few inputs let through moves
        // nothing in a few rounds) by where they are read: the selects on
        // the way from the state to an output or a state's next value, each
        // as the condition its arm is taken at (the condition's values over
        // the rounds; a copy read by the body selected at a value goes
        // through the arm of that value), and the outputs and states the
        // way ends at (a state by its colour). The two modules' forms may
        // differ in some selects, so the ones of a name and colour are
        // paired by the most in common, where one has more than any other,
        // and coloured so; pass by pass, a state read by states told apart
        // the pass before is told apart too.
        const unsigned condRounds = 32;
        const uint64_t allRounds = (uint64_t(1) << condRounds) - 1;
        DenseMap<Value, uint64_t> taken;
        auto conditions = [&](unsigned k) {
          SmallVector<Value> conds;
          for (auto &op : *sides[k].getBodyBlock())
            if (auto mux = dyn_cast<comb::MuxOp>(op))
              conds.push_back(mux.getCond());
          for (unsigned round = 0; round < condRounds; ++round) {
            DenseMap<Value, APInt> env;
            DenseMap<Operation *, uint64_t> memSalt;
            simStart(sides[k], round, seedOf, isMixed, env, memSalt);
            simulate(conds, env, [&](Operation *op) { return memSalt.lookup(op); });
            for (Value c : conds)
              if (auto it = env.find(c); it != env.end() && it->second.isOne())
                taken[c] |= uint64_t(1) << round;
          }
        };
        bool conditionsMade = false;
        for (unsigned pass = 0; pass < 16; ++pass) {
          std::map<std::pair<std::string, uint64_t>, SmallVector<Operation *>> alike[2];
          for (unsigned k : {0u, 1u}) {
            std::map<std::pair<std::string, uint64_t>, SmallVector<Operation *>> classOf;
            for (auto *r : group[k])
              classOf[{nameOf.lookup(r), given.lookup(r)}].push_back(r);
            for (auto &[what, rs] : classOf)
              if (rs.size() > 1)
                alike[k][what] = rs;
          }
          if (alike[0].empty() || alike[1].empty())
            break;
          // (The conditions' values once, at the colours before the first
          // pass: those alike then hold one value, as those of a pair do.)
          if (!conditionsMade) {
            conditions(0);
            conditions(1);
            conditionsMade = true;
          }
          DenseMap<Operation *, std::vector<uint64_t>> ways;
          for (unsigned k : {0u, 1u})
            for (auto &[what, rs] : alike[k])
              for (auto *r : rs) {
                std::set<uint64_t> at;
                auto state = [&](Operation *st) {
                  auto it = given.find(st);
                  at.insert(simMix(0x57a7e, it != given.end() ? it->second
                                                             : uint64_t(llvm::djbHash(nameOf.lookup(st)))));
                };
                SmallVector<Value> todo{r->getResult(0)};
                DenseSet<Operation *> seen;
                while (!todo.empty() && seen.size() < 20000) {
                  Value x = todo.pop_back_val();
                  for (auto &use : x.getUses()) {
                    auto *user = use.getOwner();
                    if (auto mux = dyn_cast<comb::MuxOp>(user); mux && use.getOperandNumber() > 0) {
                      uint64_t when = taken.lookup(mux.getCond());
                      at.insert(use.getOperandNumber() == 1 ? when : ~when & allRounds);
                    }
                    if (isa<seq::FirRegOp, seq::CompRegOp>(user)) {
                      if (user != r)
                        state(user);
                    } else if (auto wr = dyn_cast<seq::FirMemWriteOp>(user)) {
                      state(wr.getMemory().getDefiningOp());
                    } else if (isa<hw::OutputOp>(user)) {
                      at.insert(llvm::djbHash(("out:" + sides[k].getOutputName(use.getOperandNumber())).str()));
                    } else if (!isa<seq::FirMemReadOp>(user) && seen.insert(user).second) {
                      for (Value y : user->getResults())
                        todo.push_back(y);
                    }
                  }
                }
                ways[r].assign(at.begin(), at.end());
              }
          bool told = false;
          unsigned nth = 0;
          for (auto &[what, as] : alike[0]) {
            auto it = alike[1].find(what);
            if (it == alike[1].end() || it->second.size() != as.size())
              continue;
            auto &bs = it->second;
            auto share = [&](Operation *ra, Operation *rb) {
              auto &x = ways[ra], &y = ways[rb];
              std::vector<uint64_t> common;
              std::set_intersection(x.begin(), x.end(), y.begin(), y.end(), std::back_inserter(common));
              size_t either = x.size() + y.size() - common.size();
              return either ? double(common.size()) / double(either) : 1.0;
            };
            // (One of a with the one of b it shares the most with, where no
            // other of either shares as much with it; the last two left
            // with each other if all the others were told.)
            if (getenv("FOLDSIM_EQUIV_DEBUG")) {
              llvm::errs() << "foldsim-equiv: pass " << pass << ": " << what.first << ": " << as.size() << " alike:";
              for (auto *ra : as) {
                llvm::errs() << " [" << ways[ra].size() << ":";
                for (auto *rb : bs)
                  llvm::errs() << " " << llvm::format("%.3f", share(ra, rb));
                llvm::errs() << "]";
              }
              llvm::errs() << "\n";
            }
            SmallVector<int> partner(as.size(), -1);
            SmallVector<bool> used(bs.size(), false);
            unsigned left = as.size();
            for (auto [i, ra] : llvm::enumerate(as)) {
              // (Among those of its shape, where the other has some: the
              // elements of one register in a body are told apart by their
              // shapes, the bodies by where they are read.)
              llvm::hash_code shape = colour.lookup(ra);
              bool shaped = llvm::any_of(bs, [&](Operation *rb) { return colour.lookup(rb) == shape; });
              auto among = [&](Operation *other) { return !shaped || colour.lookup(other) == shape; };
              int best = -1;
              double most = -1, next = -1;
              for (auto [j, rb] : llvm::enumerate(bs)) {
                if (!among(rb))
                  continue;
                double sh = share(ra, rb);
                if (sh > most)
                  next = most, most = sh, best = j;
                else if (sh > next)
                  next = sh;
              }
              bool alone = best >= 0 && most > next && !used[best];
              for (auto [i2, ra2] : llvm::enumerate(as))
                alone &= i2 == i || !among(ra2) || share(ra2, bs[best]) < most;
              if (!alone)
                continue;
              partner[i] = best;
              used[best] = true;
              --left;
            }
            if (left == 1)
              for (auto [i, ra] : llvm::enumerate(as))
                for (unsigned j = 0; partner[i] < 0 && j < bs.size(); ++j)
                  if (!used[j])
                    partner[i] = j, used[j] = true;
            for (auto [i, ra] : llvm::enumerate(as))
              if (partner[i] >= 0) {
                given[ra] = given[bs[partner[i]]] = simMix(simMix(what.second, 0x9e37 + pass), ++nth);
                told = true;
              }
          }
          if (!told)
            break;
        }
      }
      // (Where states of one name are bits of one word each -- an array of
      // flags, a register an entry, read put together in the entries'
      // order -- the places in the words their bits reach, through 1-bit
      // logic, tell them apart: the same in both modules, whatever order
      // either wrote them in.)
      auto placesOf = [&](Operation *reg) {
        std::vector<std::pair<unsigned, unsigned>> out;
        if (reg->getNumResults() != 1 || hw::getBitWidth(reg->getResult(0).getType()) != 1)
          return out;
        SmallVector<std::pair<Value, unsigned>> todo{{reg->getResult(0), 0}};
        DenseSet<Value> seen;
        while (!todo.empty()) {
          auto [v, depth] = todo.pop_back_val();
          if (!seen.insert(v).second || depth > 4)
            continue;
          for (auto &use : v.getUses()) {
            auto *user = use.getOwner();
            if (auto cat = dyn_cast<comb::ConcatOp>(user)) {
              unsigned at = 0;
              for (unsigned k = cat.getNumOperands(); k-- > use.getOperandNumber() + 1;)
                at += unsigned(hw::getBitWidth(cat.getOperand(k).getType()));
              out.push_back({unsigned(hw::getBitWidth(cat.getType())), at});
            } else if (isa<comb::AndOp, comb::OrOp, comb::XorOp>(user) && user->getNumResults() == 1 &&
                       hw::getBitWidth(user->getResult(0).getType()) == 1) {
              todo.push_back({user->getResult(0), depth + 1});
            }
          }
        }
        llvm::sort(out);
        out.erase(std::unique(out.begin(), out.end()), out.end());
        return out;
      };
      for (auto &[n, as] : byName[0]) {
        auto it = byName[1].find(n);
        SmallVector<Operation *> none;
        auto &bs = it == byName[1].end() ? none : it->second;
        if (as.size() < 2 && bs.size() < 2)
          continue;
        std::string name = n.str();
        SmallVector<bool> taken(bs.size(), false);
        SmallVector<int> partner(as.size(), -1);
        // (Both colours; what it is given and read by; its shape; the order.)
        // (`swap`: those whose first fit is not one alone paired from the
        // other end -- a retry where the first paired them wrongly.)
        bool reversed = llvm::is_contained(swap, name);
        // (By the places their bits reach in words, where each one's are
        // its own in both.)
        {
          std::map<std::vector<std::pair<unsigned, unsigned>>, SmallVector<unsigned>> at[2];
          for (auto [i, ra] : llvm::enumerate(as))
            if (auto p = placesOf(ra); !p.empty())
              at[0][p].push_back(unsigned(i));
          for (auto [j, rb] : llvm::enumerate(bs))
            if (auto p = placesOf(rb); !p.empty())
              at[1][p].push_back(unsigned(j));
          for (auto &[p, is] : at[0]) {
            auto jt = at[1].find(p);
            if (is.size() != 1 || jt == at[1].end() || jt->second.size() != 1 || taken[jt->second[0]])
              continue;
            partner[is[0]] = int(jt->second[0]);
            taken[jt->second[0]] = true;
            if (getenv("FOLDSIM_EQUIV_DEBUG"))
              llvm::errs() << "foldsim-equiv: " << name << "#" << is[0] << " of a is b's " << jt->second[0]
                           << " by the places its bits reach\n";
          }
        }
        for (unsigned by : {0u, 1u, 2u, 3u})
          for (auto [i, ra] : llvm::enumerate(as))
            for (unsigned jj = 0; partner[i] < 0 && jj < bs.size(); ++jj) {
              // (`swap`: the first that fits taken from the other end.)
              unsigned j = reversed ? unsigned(bs.size()) - 1 - jj : jj;
              bool shape = colour.lookup(ra) == colour.lookup(bs[j]);
              bool value = given.count(ra) && given.lookup(ra) == given.lookup(bs[j]);
              if (!taken[j] && (by == 0 ? shape && value : by == 1 ? value : by == 2 ? shape : true)) {
                partner[i] = j;
                taken[j] = true;
                if (getenv("FOLDSIM_EQUIV_DEBUG"))
                  llvm::errs() << "foldsim-equiv: " << name << "#" << i << " of a is b's " << j
                               << (by == 0   ? " by its shape and what it is given\n"
                                   : by == 1 ? " by what it is given\n"
                                   : by == 2 ? " by its shape\n"
                                             : " by the order written\n");
              }
            }
        for (auto [i, ra] : llvm::enumerate(as)) {
          paired[ra] = name + "#" + std::to_string(i);
          if (partner[i] >= 0)
            paired[bs[partner[i]]] = name + "#" + std::to_string(i);
        }
        unsigned extra = as.size();
        for (auto [j, rb] : llvm::enumerate(bs))
          if (!taken[j])
            paired[rb] = name + "#" + std::to_string(extra++);
      }
      for (auto &[n, bs] : byName[1])
        if (bs.size() > 1 && !byName[0].count(n))
          for (auto [j, rb] : llvm::enumerate(bs))
            paired[rb] = n.str() + "#" + std::to_string(j);
    }
  }
  // The shared inputs: the ports, then each register's state, by name.
  std::vector<std::pair<std::string, Type>> inputs;
  llvm::StringMap<unsigned> argOf;
  // (False: the name is there with another type.)
  auto add = [&](const std::string &name, Type t) {
    auto [it, fresh] = argOf.try_emplace(name, inputs.size());
    if (fresh)
      inputs.push_back({name, t});
    return fresh || inputs[it->second].second == t;
  };
  for (auto m : {ma, mb}) {
    for (auto [i, name] : llvm::enumerate(m.getInputNames())) {
      Type t = m.getInputTypes()[i];
      if (!add(cast<StringAttr>(name).str(), t)) {
        m.emitError("foldsim-equiv: input ") << name << " is of other types in the two";
        return signalPassFailure();
      }
    }
  }
  // A register of both of other widths (a size that follows the count): one
  // state of the fewer bits, the wider one's state those bits with zeros
  // above, and its next value (and reset value) compared with the narrower
  // one's with zeros above -- the zeros above an invariant shown by
  // induction with the rest (from the reset value, kept by the next value
  // wherever the state holds it).
  // (An integer, or an array of integers of one number of elements.)
  llvm::StringMap<Type> narrow, wide;
  auto elems = [](Type t) -> std::pair<unsigned, IntegerType> {
    if (auto i = dyn_cast<IntegerType>(t))
      return {0, i};
    if (auto at = dyn_cast<hw::ArrayType>(t))
      if (auto i = dyn_cast<IntegerType>(at.getElementType()))
        return {unsigned(at.getNumElements()), i};
    return {0, IntegerType()};
  };
  {
    llvm::StringMap<Type> seen;
    for (auto m : {ma, mb})
      for (auto &op : *m.getBodyBlock())
        if (isa<seq::FirRegOp, seq::CompRegOp>(op)) {
          Type t = op.getResult(0).getType();
          auto [it, fresh] = seen.try_emplace(regName(&op), t);
          auto [nx, x] = elems(it->second);
          auto [ny, y] = elems(t);
          if (!fresh && x && y && nx == ny && x != y) {
            bool less = x.getWidth() < y.getWidth();
            narrow[it->first()] = less ? it->second : t;
            wide[it->first()] = less ? t : it->second;
          }
        }
  }
  auto stateType = [&](Operation *op) -> Type {
    auto it = narrow.find(regName(op));
    return it == narrow.end() ? op->getResult(0).getType() : it->second;
  };
  for (auto m : {ma, mb})
    for (auto &op : *m.getBodyBlock())
      if (isa<seq::FirRegOp, seq::CompRegOp>(op)) {
        std::string n = "reg:" + regName(&op);
        if (!add(n, stateType(&op))) {
          op.emitError("foldsim-equiv: register ") << n << " is of other types in the two";
          return signalPassFailure();
        }
      } else if (isa<hw::InstanceOp>(op)) {
        op.emitError("foldsim-equiv: an instance in a module to compare (flatten first)");
        return signalPassFailure();
      }
  // A register of one alone paired with one of the other alone of its type
  // and its name's last part (`g_select_step.size_r`, `g_wide_step.size_r`:
  // a generate that names its scope for its implementation), where that
  // pairs each once: one state.
  {
    auto leaf = [](StringRef n) { return n.substr(n.find_last_of("./") + 1); };
    llvm::StringMap<SmallVector<Operation *>> mine[2];
    llvm::StringSet<> names[2];
    for (auto [k, m] : llvm::enumerate(SmallVector<hw::HWModuleOp>{ma, mb}))
      for (auto &op : *m.getBodyBlock())
        if (isa<seq::FirRegOp, seq::CompRegOp>(op))
          names[k].insert(regName(&op));
    for (auto [k, m] : llvm::enumerate(SmallVector<hw::HWModuleOp>{ma, mb}))
      for (auto &op : *m.getBodyBlock())
        if (isa<seq::FirRegOp, seq::CompRegOp>(op) && !names[1 - k].count(regName(&op)))
          mine[k][leaf(regName(&op))].push_back(&op);
    for (auto &[l, as] : mine[0]) {
      auto it = mine[1].find(l);
      if (as.size() != 1 || it == mine[1].end() || it->second.size() != 1 ||
          as[0]->getResult(0).getType() != it->second[0]->getResult(0).getType())
        continue;
      paired[it->second[0]] = regName(as[0]);
    }
  }
  // A memory of both (one of its name in each, of one depth up to a power
  // of two and one kind,
  // with as many read ports): its contents a state the two share as a
  // register's is. What a read port gives is then a shared input (each
  // side's k-th read, in the order written), and what each side's ports are
  // given -- a read's address and enable, a write's address, enable, data
  // and mask -- are values to compare as next values are: where b reads and
  // writes as a does, its ports give what a's do, now (a read with no
  // latency: its data a function of the contents and the address) and after
  // (one with a latency: its registers as a's). Words of other widths (a
  // size that follows the count): the state the fewer bits, the wider one's
  // those with zeros above, its written data compared at the wider width.
  auto wordOf = [](Operation *mem) { return cast<seq::FirMemType>(mem->getResult(0).getType()).getWidth(); };
  // A memory's ports of one kind (0: read, 1: write, 2: another), in the
  // order written; those of b's in the order of a's they stand for, where
  // found below.
  DenseMap<Operation *, std::array<SmallVector<Operation *, 2>, 3>> portOrder;
  // (A memory's reads that stand for none of the other's: below.)
  DenseMap<Operation *, SmallVector<Operation *, 2>> readsAlone;
  auto kindOf = [](Operation *port) { return isa<seq::FirMemReadOp>(port) ? 0u : isa<seq::FirMemWriteOp>(port) ? 1u : 2u; };
  auto portsOf = [&](Operation *mem, unsigned kind) {
    if (auto it = portOrder.find(mem); it != portOrder.end())
      return it->second[kind];
    SmallVector<Operation *, 2> ports;
    for (auto *user : mem->getResult(0).getUsers())
      if (kindOf(user) == kind)
        ports.push_back(user);
    llvm::sort(ports, [](Operation *x, Operation *y) { return x->isBeforeInBlock(y); });
    return ports;
  };
  auto readsOf = [&](Operation *mem) { return portsOf(mem, 0); };
  // A memory of both with several ports of one kind (a memory read at two
  // places: once in each body of a module united over an enable's values,
  // the passes before leaving the two in either order): which port of b
  // stands for which of a is found by what each is given, not by the order
  // written -- at random inputs and states, the same by name in the two (a
  // register of other widths in the two at zero, which is zero at any
  // width; a read's data a number that follows its memory, address and
  // enable), the ports of one kind given the same values over the rounds
  // are paired, the ones left in the order written. Any pairing is sound:
  // it names the values compared, and a wrong one fails the check.
  {
    hw::HWModuleOp mods[2] = {ma, mb};
    llvm::StringMap<SmallVector<Operation *>> mems[2];
    for (unsigned k : {0u, 1u})
      for (auto &op : *mods[k].getBodyBlock())
        if (isa<seq::FirMemOp>(op))
          mems[k][regName(&op)].push_back(&op);
    SmallVector<std::pair<Operation *, Operation *>> both;
    for (auto &[n, as] : mems[0]) {
      auto it = mems[1].find(n);
      if (as.size() != 1 || it == mems[1].end() || it->second.size() != 1)
        continue;
      for (unsigned kind : {0u, 1u})
        if ((portsOf(as[0], kind).size() > 1 && portsOf(as[0], kind).size() == portsOf(it->second[0], kind).size()) ||
            (kind == 0 && !portsOf(as[0], 0).empty() && !portsOf(it->second[0], 0).empty() &&
             portsOf(as[0], 0).size() != portsOf(it->second[0], 0).size())) {
          both.push_back({as[0], it->second[0]});
          break;
        }
    }
    if (!both.empty()) {
      const unsigned rounds = 8;
      DenseMap<Operation *, std::vector<uint64_t>> given;
      for (unsigned k : {0u, 1u}) {
        DenseMap<Operation *, uint64_t> memSalt;
        llvm::StringMap<unsigned> words[2];
        for (unsigned s : {0u, 1u})
          for (auto &[n, v] : mems[s])
            if (v.size() == 1)
              words[s][n] = wordOf(v[0]);
        SmallVector<Value> roots;
        SmallVector<Operation *> ports;
        for (auto &pr : both) {
          Operation *mem = k ? pr.second : pr.first;
          for (unsigned kind : {0u, 1u})
            for (auto *port : portsOf(mem, kind)) {
              ports.push_back(port);
              for (Value o : port->getOperands())
                if (o != mem->getResult(0) && hw::getBitWidth(o.getType()) >= 0)
                  roots.push_back(o);
            }
        }
        for (unsigned round = 0; round < rounds; ++round) {
          DenseMap<Value, APInt> env;
          // (A register of other widths in the two, a memory of other
          // words or of one alone: zero.)
          simStart(
              mods[k], round, [&](Operation *state) { return uint64_t(llvm::djbHash(regName(state))); },
              [&](Operation *state) {
                if (!isa<seq::FirMemOp>(state))
                  return narrow.count(regName(state)) > 0;
                auto x = words[0].find(regName(state)), y = words[1].find(regName(state));
                return x == words[0].end() || y == words[1].end() || x->second != y->second;
              },
              env, memSalt);
          simulate(roots, env, [&](Operation *op) { return memSalt.lookup(op); });
          for (auto *port : ports) {
            auto *mem = port->getOperand(0).getDefiningOp();
            auto wr = dyn_cast<seq::FirMemWriteOp>(port);
            bool other = words[0].lookup(regName(mem)) != words[1].lookup(regName(mem));
            for (auto &use : port->getOpOperands()) {
              // (Written data of other widths in the two: not told by.)
              if (wr && other && &use == &wr.getDataMutable())
                continue;
              if (auto it = env.find(use.get()); it != env.end())
                given[port].push_back(simNumber(use.getOperandNumber(), it->second));
            }
          }
        }
      }
      for (auto &[x, y] : both) {
        // More read ports in one than in the other. Two reads at addresses
        // that are one value in the other (its passes having made them one
        // read): each stands for the read of the other given the same
        // values, which is then listed once for each -- one shared input for
        // them all, the address and enable of each compared with that
        // read's. A read that stands for none of the other's (a read of a
        // model made for every value, of use at other values than the one
        // bound): its data an input of its own, which nothing of the other
        // reads, so that whatever depends on it differs; what it is given is
        // not compared. Sound as any pairing is: reads shown the same
        // address and enable give the same data, and a read on which nothing
        // compared depends is read by nothing.
        if (auto ra = portsOf(x, 0), rb = portsOf(y, 0); ra.size() != rb.size()) {
          bool aMore = ra.size() > rb.size();
          auto &more = aMore ? ra : rb;
          auto &fewer = aMore ? rb : ra;
          SmallVector<Operation *, 2> kept, listed, alone;
          SmallVector<bool> taken(fewer.size(), false);
          for (auto *port : more) {
            unsigned j = 0;
            while (j < fewer.size() && given.lookup(port) != given.lookup(fewer[j]))
              ++j;
            if (j == fewer.size()) {
              alone.push_back(port);
              continue;
            }
            kept.push_back(port);
            listed.push_back(fewer[j]);
            taken[j] = true;
          }
          if (llvm::all_of(taken, [](bool t) { return t; })) {
            Operation *m = aMore ? x : y, *f = aMore ? y : x;
            std::array<SmallVector<Operation *, 2>, 3> om = {kept, portsOf(m, 1), portsOf(m, 2)};
            std::array<SmallVector<Operation *, 2>, 3> of = {listed, portsOf(f, 1), portsOf(f, 2)};
            portOrder[m] = std::move(om);
            portOrder[f] = std::move(of);
            if (!alone.empty())
              readsAlone[m] = alone;
            if (getenv("FOLDSIM_EQUIV_DEBUG"))
              llvm::errs() << "foldsim-equiv: mem:" << regName(x) << ": " << kept.size() << " reads of "
                           << (aMore ? "a" : "b") << " stand for " << fewer.size() << " of the other, "
                           << alone.size() << " for none\n";
          }
          continue;
        }
        std::array<SmallVector<Operation *, 2>, 3> order;
        for (unsigned kind : {0u, 1u, 2u}) {
          auto as = portsOf(x, kind), bs = portsOf(y, kind);
          SmallVector<int> partner(as.size(), -1);
          SmallVector<bool> taken(bs.size(), false);
          if (kind < 2 && as.size() == bs.size())
            for (auto [i, pa] : llvm::enumerate(as))
              for (unsigned j = 0; partner[i] < 0 && j < bs.size(); ++j)
                if (!taken[j] && given.lookup(pa) == given.lookup(bs[j])) {
                  partner[i] = j;
                  taken[j] = true;
                }
          for (unsigned i = 0; i < as.size() && i < bs.size(); ++i) {
            if (partner[i] < 0)
              for (unsigned j = 0; j < bs.size(); ++j)
                if (!taken[j]) {
                  partner[i] = j;
                  taken[j] = true;
                  break;
                }
            order[kind].push_back(bs[partner[i]]);
            if (getenv("FOLDSIM_EQUIV_DEBUG") && unsigned(partner[i]) != i)
              llvm::errs() << "foldsim-equiv: ports of mem:" << regName(x) << ": "
                           << (kind == 0 ? "read" : "write") << i << " of a is b's " << partner[i] << "\n";
          }
          for (unsigned j = 0; j < bs.size(); ++j)
            if (!taken[j])
              order[kind].push_back(bs[j]);
        }
        portOrder[y] = std::move(order);
      }
    }
  }
  DenseMap<Operation *, std::pair<unsigned, unsigned>> memBoth; // (a memory of both: fewest, most bits)
  DenseMap<Operation *, unsigned> readArg;                      // (a read port of one: its input)
  {
    llvm::StringMap<SmallVector<Operation *>> mems[2];
    for (auto [k, m] : llvm::enumerate(SmallVector<hw::HWModuleOp>{ma, mb}))
      for (auto &op : *m.getBodyBlock())
        if (isa<seq::FirMemOp>(op))
          mems[k][regName(&op)].push_back(&op);
    auto plain = [](Operation *mem) {
      NamedAttrList attrs(mem->getAttrDictionary());
      attrs.erase("name");
      attrs.erase("sv.namehint");
      // (`foldsim.cleared_bits`, foldsim-bind-sizes: what the simulator
      // clears the memory to at an apply -- a start among those the design's
      // undefined rows have, no part of what the memory is given or gives,
      // and left out as foldsim-same-model leaves it out.)
      attrs.erase("foldsim.cleared_bits");
      bool ports = true;
      for (auto *user : mem->getResult(0).getUsers())
        ports &= isa<seq::FirMemReadOp, seq::FirMemWriteOp>(user);
      auto t = cast<seq::FirMemType>(mem->getResult(0).getType());
      // (The depth rounded up to a power of two, as foldsim-same-model
      // compares it: rows past the depth are undefined in the design, and a
      // model bound at a value has the rows its address can name.)
      return std::make_tuple(attrs.getDictionary(mem->getContext()), ports,
                             llvm::PowerOf2Ceil(t.getDepth()), t.getMaskWidth().value_or(0));
    };
    for (auto &[n, as] : mems[0]) {
      auto it = mems[1].find(n);
      if (as.size() != 1 || it == mems[1].end() || it->second.size() != 1)
        continue;
      Operation *x = as[0], *y = it->second[0];
      if (plain(x) != plain(y) || !std::get<1>(plain(x)) || readsOf(x).size() != readsOf(y).size())
        continue;
      // (A mask of several bits over words of other widths: not paired.)
      if (wordOf(x) != wordOf(y) && std::get<3>(plain(x)) > 1)
        continue;
      // Rows that one has and the other has not: the same only while no
      // address reaches them, which is not checked here. Said, so that who
      // relies on the result knows its condition.
      uint64_t dx = cast<seq::FirMemType>(x->getResult(0).getType()).getDepth(),
               dy = cast<seq::FirMemType>(y->getResult(0).getType()).getDepth();
      if (dx != dy)
        mlir::emitWarning(x->getLoc())
            << "foldsim-equiv: memory '" << n << "': " << std::min(dx, dy) << " rows against "
            << std::max(dx, dy) << ", the same if no address is past row " << std::min(dx, dy) - 1;
      unsigned lo = std::min(wordOf(x), wordOf(y)), hi = std::max(wordOf(x), wordOf(y));
      // (Each on its own: a reference into the map does not outlive the next insertion.)
      memBoth[x] = {lo, hi};
      memBoth[y] = {lo, hi};
      auto ra = readsOf(x), rb = readsOf(y);
      for (unsigned k = 0; k < ra.size(); ++k) {
        // (A read listed for several of the other's: one input for them all.)
        unsigned first = 0;
        while (ra[first] != ra[k] && rb[first] != rb[k])
          ++first;
        std::string name = "mem:" + n.str() + ":read" + std::to_string(first);
        if (first == k)
          add(name, IntegerType::get(top.getContext(), lo));
        unsigned arg = argOf.lookup(name);
        readArg[ra[k]] = arg;
        readArg[rb[k]] = arg;
      }
      // (A read that stands for none of the other's: an input of its own.)
      for (Operation *mem : {x, y})
        if (auto it = readsAlone.find(mem); it != readsAlone.end())
          for (auto [i, port] : llvm::enumerate(it->second)) {
            std::string name = "mem:" + n.str() + ":read" + std::to_string(ra.size() + i);
            add(name, IntegerType::get(top.getContext(), wordOf(mem)));
            readArg[port] = argOf.lookup(name);
          }
    }
  }
  // A state of other widths in the two (a register, a memory's word): the
  // narrower one's bits sit in the wider one at places that keep their
  // order, zeros between -- on top where the word is one field, inside it
  // where it is several and one of them grows (a tag beside its data). The
  // places are found by what the two write: at random inputs and states
  // (the states whose places are not known yet at zero, which is zero in
  // any places) the columns of the narrower one's next value are matched in
  // order with those of the wider one's, the columns left over all zero;
  // states found then carry values to the ones that read them, pass by
  // pass. The places are what the two are assumed to hold alike, as a
  // pairing is: the check compares next and reset values through them, so
  // a wrong choice fails it.
  llvm::StringMap<std::vector<unsigned>> places;
  {
    struct State {
      std::string name;               // (the shared input's)
      unsigned lo, hi, count;         // (bits of an element, elements)
      Value given[2];                 // (what each side writes: a next value, written data)
      bool wideSide[2];
      bool known = false;
    };
    std::vector<State> states;
    llvm::StringMap<unsigned> stateOf;
    hw::HWModuleOp mods[2] = {ma, mb};
    for (unsigned k : {0u, 1u})
      for (auto &op : *mods[k].getBodyBlock()) {
        std::string name;
        unsigned w = 0, count = 1, lo = 0, hi = 0;
        Value given;
        if (isa<seq::FirRegOp, seq::CompRegOp>(op)) {
          auto it = narrow.find(regName(&op));
          if (it == narrow.end())
            continue;
          name = "reg:" + regName(&op);
          auto [n, t] = elems(op.getResult(0).getType());
          count = std::max(1u, n);
          w = t.getWidth();
          lo = elems(it->second).second.getWidth();
          hi = elems(wide.lookup(regName(&op))).second.getWidth();
          given = isa<seq::FirRegOp>(op) ? cast<seq::FirRegOp>(op).getNext()
                                         : cast<seq::CompRegOp>(op).getInput();
        } else if (auto wr = dyn_cast<seq::FirMemWriteOp>(op)) {
          auto *mem = wr.getMemory().getDefiningOp();
          auto it = memBoth.find(mem);
          if (it == memBoth.end() || it->second.first == it->second.second)
            continue;
          name = "mem:" + regName(mem);
          w = wordOf(mem);
          lo = it->second.first;
          hi = it->second.second;
          given = wr.getData();
        } else {
          continue;
        }
        auto [it, fresh] = stateOf.try_emplace(name, states.size());
        if (fresh)
          states.push_back({name, lo, hi, count, {Value(), Value()}, {false, false}});
        State &st = states[it->second];
        // (One writer a side: a memory written at two ports keeps zeros above.)
        if (st.given[k])
          st.count = 0;
        st.given[k] = given;
        st.wideSide[k] = w == hi;
      }
    llvm::erase_if(states, [](State &st) { return !st.count || !st.given[0] || !st.given[1]; });
    stateOf.clear();
    for (auto [x, st] : llvm::enumerate(states))
      stateOf[st.name] = x;
    for (auto &st : states) {
      auto &at = places[st.name];
      for (unsigned i = 0; i < st.lo; ++i)
        at.push_back(i);
    }
    const unsigned rounds = 24;
    for (unsigned pass = 0; pass < 12 && !states.empty(); ++pass) {
      // Each state's columns over the rounds: bit i of every element.
      std::vector<std::vector<std::string>> cols[2];
      for (unsigned k : {0u, 1u})
        cols[k].resize(states.size());
      for (unsigned round = 0; round < rounds; ++round)
        for (unsigned k : {0u, 1u}) {
          DenseMap<Value, APInt> env;
          auto shared = [&](StringRef name, unsigned count, unsigned own, uint64_t salt = 0) {
            // (The state by its name; in its places where this side's is wider.)
            auto it = stateOf.find(name);
            bool sized = it != stateOf.end() && it->second < states.size() && states[it->second].name == name;
            if (!sized)
              return simRandom(simMix(llvm::djbHash(name), round), own * count);
            State &st = states[it->second];
            APInt r(own * count, 0);
            if (!st.known)
              return r;
            APInt word = simRandom(simMix(simMix(llvm::djbHash(name), round), salt), st.lo * count);
            for (unsigned e = 0; e < count; ++e) {
              APInt el = word.extractBits(st.lo, e * st.lo);
              r.insertBits(own == st.lo ? el : placed(el, own, places[st.name]), e * own);
            }
            return r;
          };
          for (auto [i, name] : llvm::enumerate(mods[k].getInputNames())) {
            Value arg = mods[k].getBodyBlock()->getArgument(i);
            int64_t w = hw::getBitWidth(arg.getType());
            if (w >= 0)
              env[arg] = simRandom(simMix(llvm::djbHash(cast<StringAttr>(name).getValue()), round), unsigned(w));
          }
          SmallVector<Value> roots;
          for (auto &op : *mods[k].getBodyBlock()) {
            int64_t w = op.getNumResults() == 1 ? hw::getBitWidth(op.getResult(0).getType()) : -1;
            if (isa<seq::FirRegOp, seq::CompRegOp>(op) && w >= 0) {
              auto [n, t] = elems(op.getResult(0).getType());
              env[op.getResult(0)] = t && narrow.count(regName(&op))
                                         ? shared("reg:" + regName(&op), std::max(1u, n), t.getWidth())
                                         : simRandom(simMix(llvm::djbHash("reg:" + regName(&op)), round), unsigned(w));
            } else if (auto it = readArg.find(&op); it != readArg.end() && w >= 0) {
              auto *mem = op.getOperand(0).getDefiningOp();
              // (Its k-th read: the input's name less the memory's.)
              env[op.getResult(0)] =
                  memBoth.lookup(mem).first != memBoth.lookup(mem).second
                      ? shared("mem:" + regName(mem), 1, unsigned(w), llvm::djbHash(inputs[it->second].first))
                      : simRandom(simMix(llvm::djbHash(inputs[it->second].first), round), unsigned(w));
            }
          }
          for (auto &st : states)
            roots.push_back(st.given[k]);
          simulate(roots, env);
          for (auto [x, st] : llvm::enumerate(states)) {
            unsigned own = st.wideSide[k] ? st.hi : st.lo;
            auto &c = cols[k][x];
            c.resize(own);
            auto it = env.find(st.given[k]);
            for (unsigned i = 0; i < own; ++i)
              for (unsigned e = 0; e < st.count; ++e)
                c[i].push_back(it != env.end() && it->second[e * own + i] ? '1' : '0');
          }
        }
      bool news = false, waiting = false;
      for (unsigned accept : {0u, 1u}) {
        for (auto [x, st] : llvm::enumerate(states)) {
          if (st.known)
            continue;
          unsigned nk = st.wideSide[0] ? 1 : 0, wk = 1 - nk;
          auto &a = cols[nk][x], &b = cols[wk][x];
          std::string zero(a.empty() ? 0 : a[0].size(), '0');
          // (The narrower one's columns into the wider one's, in order, the
          // lowest places that fit; the ones passed over zero.)
          std::vector<std::vector<char>> fits(st.lo + 1, std::vector<char>(st.hi + 1, 0));
          for (unsigned j = st.hi + 1; j-- > 0;)
            fits[st.lo][j] = j == st.hi || (b[j] == zero && fits[st.lo][j + 1]);
          for (unsigned i = st.lo; i-- > 0;)
            for (unsigned j = st.hi; j-- > 0;)
              fits[i][j] = (a[i] == b[j] && fits[i + 1][j + 1]) || (b[j] == zero && fits[i][j + 1]);
          if (!fits[0][0])
            continue;
          // (A column that never moved fits anywhere: left for a later pass,
          // when what it reads is known, unless no pass tells more.)
          bool still = llvm::any_of(a, [&](const std::string &c) {
            return c.find('1') == std::string::npos || c.find('0') == std::string::npos;
          });
          if (still && !accept) {
            waiting = true;
            continue;
          }
          auto &at = places[st.name];
          at.clear();
          for (unsigned i = 0, j = 0; i < st.lo; ++j)
            if (a[i] == b[j] && fits[i + 1][j + 1]) {
              at.push_back(j);
              ++i;
            }
          st.known = true;
          news = true;
        }
        if (news || !waiting)
          break;
      }
      if (!news)
        break;
    }
    if (getenv("FOLDSIM_EQUIV_DEBUG"))
      for (auto &st : states) {
        llvm::errs() << "foldsim-equiv: places of " << st.name << " (" << st.lo << " in " << st.hi
                     << " bits): " << (st.known ? "found, past" : "not found; zeros above");
        auto &at = places[st.name];
        for (unsigned i = 0; st.known && i < at.size(); ++i)
          if (at[i] != i + (i ? at[i - 1] - (i - 1) : 0))
            llvm::errs() << " " << i;
        llvm::errs() << "\n";
      }
    // (Zeros above is no places to note.)
    for (auto &st : states) {
      auto &at = places[st.name];
      bool plain = true;
      for (unsigned i = 0; i < at.size(); ++i)
        plain &= at[i] == i;
      if (plain)
        places.erase(st.name);
    }
  }
  OpBuilder b(top.getContext());
  b.setInsertionPointToEnd(top.getBody());
  SmallVector<hw::PortInfo> ports;
  for (auto &[name, t] : inputs)
    ports.push_back({{b.getStringAttr(name), t, hw::ModulePort::Direction::Input}});
  // (Outputs added once the bodies are in.)
  SmallVector<std::pair<std::string, Value>> outs;
  auto mod = hw::HWModuleOp::create(b, top.getLoc(), b.getStringAttr("foldsim_equiv"), ports);
  auto *body = mod.getBodyBlock();
  body->getTerminator()->erase();
  for (auto [side, m] : llvm::enumerate(SmallVector<hw::HWModuleOp>{ma, mb})) {
    std::string tag = side ? "b:" : "a:";
    IRMapping map;
    for (auto [i, name] : llvm::enumerate(m.getInputNames()))
      map.map(m.getBodyBlock()->getArgument(i),
              body->getArgument(argOf.lookup(cast<StringAttr>(name).getValue())));
    OpBuilder ob = OpBuilder::atBlockEnd(body);
    // (A value of a register of other widths at the wider type: each
    // integer with zeros above.)
    auto toType = [&](Operation *reg, Value v, Type type) -> Value {
      if (v.getType() == type)
        return v;
      Location loc = reg->getLoc();
      // (The state's places in the wider word, where they are not its low bits.)
      const std::vector<unsigned> *at = nullptr;
      {
        Operation *mem = isa<seq::FirMemReadOp, seq::FirMemWriteOp>(reg) ? reg->getOperand(0).getDefiningOp() : nullptr;
        auto it = places.find(mem ? "mem:" + regName(mem) : "reg:" + regName(reg));
        if (it != places.end())
          at = &it->second;
      }
      auto zext = [&](Value x, IntegerType to) -> Value {
        unsigned have = hw::getBitWidth(x.getType());
        if (have >= to.getWidth())
          return x;
        if (!at || at->size() != have)
          return comb::ConcatOp::create(ob, loc, hw::ConstantOp::create(ob, loc, APInt(to.getWidth() - have, 0)), x)
              .getResult();
        // (Runs of its bits and of zeros, the highest first.)
        SmallVector<Value> parts;
        unsigned top = to.getWidth();
        for (unsigned i = have; i > 0;) {
          unsigned end = i, pos = (*at)[i - 1];
          if (pos + 1 < top)
            parts.push_back(hw::ConstantOp::create(ob, loc, APInt(top - pos - 1, 0)));
          while (i > 1 && (*at)[i - 2] + 1 == (*at)[i - 1])
            --i;
          --i;
          parts.push_back(comb::ExtractOp::create(ob, loc, x, i, end - i));
          top = (*at)[i];
        }
        if (top)
          parts.push_back(hw::ConstantOp::create(ob, loc, APInt(top, 0)));
        return parts.size() == 1 ? parts[0] : comb::ConcatOp::create(ob, loc, parts).getResult();
      };
      auto [n, to] = elems(type);
      if (!n)
        return zext(v, to);
      // (One element: through its bits, no index of no bits to read.)
      if (n == 1) {
        auto from = elems(v.getType()).second;
        Value bits = hw::BitcastOp::create(ob, loc, from, v);
        return hw::BitcastOp::create(ob, loc, type, zext(bits, to));
      }
      SmallVector<Value> parts;
      for (unsigned i = n; i-- > 0;) {
        unsigned iw = llvm::Log2_32_Ceil(n);
        Value e = hw::ArrayGetOp::create(ob, loc, v,
                                         hw::ConstantOp::create(ob, loc, APInt(std::max(1u, iw), i).trunc(iw)));
        parts.push_back(zext(e, to));
      }
      return hw::ArrayCreateOp::create(ob, loc, parts);
    };
    // (The shared state at the register's own type; a value at the wider.)
    auto widen = [&](Operation *reg, Value v) {
      return toType(reg, v, reg->getResult(0).getType());
    };
    auto atWidest = [&](Operation *reg, Value v) {
      auto it = wide.find(regName(reg));
      return it == wide.end() ? v : toType(reg, v, it->second);
    };
    // A next value to compare. Of a register of other widths in the two, at
    // the wider type, in two parts: the bits the narrower one has (`next:`),
    // and the bits above them (`above:`), which are zeros in the narrower
    // one's -- so that what differs says which: a next value that is
    // another, or bits above that are not kept zero.
    auto nextOf = [&](Operation *reg, Value next) {
      std::string n = regName(reg);
      Value at = atWidest(reg, next);
      auto it = wide.find(n);
      int64_t bitsWide = it == wide.end() ? -1 : hw::getBitWidth(it->second);
      int64_t bitsNarrow = it == wide.end() ? -1 : hw::getBitWidth(narrow[n]);
      if (bitsWide <= 0 || bitsNarrow <= 0 || at.getType() != it->second) {
        outs.push_back({tag + "next:" + n, at});
        return;
      }
      Location loc = reg->getLoc();
      Type nt = narrow[n];
      Value ones = hw::ConstantOp::create(ob, loc, APInt::getAllOnes(bitsNarrow));
      if (!isa<IntegerType>(nt))
        ones = hw::BitcastOp::create(ob, loc, nt, ones);
      auto bitsOf = [&](Value v) -> Value {
        if (isa<IntegerType>(v.getType()))
          return v;
        return hw::BitcastOp::create(ob, loc, IntegerType::get(top.getContext(), bitsWide), v);
      };
      Value has = bitsOf(toType(reg, ones, it->second)), all = bitsOf(at);
      Value rest = comb::XorOp::create(ob, loc, has, hw::ConstantOp::create(ob, loc, APInt::getAllOnes(bitsWide)));
      outs.push_back({tag + "next:" + n, comb::AndOp::create(ob, loc, all, has)});
      outs.push_back({tag + "above:" + n, comb::AndOp::create(ob, loc, all, rest)});
    };
    for (auto &op : *m.getBodyBlock())
      if (isa<seq::FirRegOp, seq::CompRegOp>(op))
        map.map(op.getResult(0), widen(&op, body->getArgument(argOf.lookup("reg:" + regName(&op)))));
      else if (auto it = readArg.find(&op); it != readArg.end())
        map.map(op.getResult(0), toType(&op, body->getArgument(it->second), op.getResult(0).getType()));
    SmallVector<Operation *> cloned;
    for (auto &op : *m.getBodyBlock()) {
      if (isa<seq::FirRegOp, seq::CompRegOp, hw::OutputOp>(op))
        continue;
      // (A memory of both and its ports: compared below, not made.)
      if (memBoth.count(&op) ||
          (isa<seq::FirMemReadOp, seq::FirMemWriteOp>(op) && memBoth.count(op.getOperand(0).getDefiningOp())))
        continue;
      cloned.push_back(ob.clone(op, map));
    }
    // (A graph region: an operand defined after its user, mapped now.)
    for (auto *op : cloned)
      for (auto &use : op->getOpOperands())
        if (Value v = map.lookupOrNull(use.get()))
          use.set(v);
    for (auto &op : *m.getBodyBlock()) {
      if (auto reg = dyn_cast<seq::FirRegOp>(op)) {
        nextOf(&op, map.lookup(reg.getNext()));
        if (reg.hasReset()) {
          outs.push_back({tag + "reset:" + regName(&op), map.lookup(reg.getReset())});
          outs.push_back({tag + "resetvalue:" + regName(&op),
                          atWidest(&op, map.lookup(reg.getResetValue()))});
        }
        // (What it starts at, where that is not zero: compared as its
        // reset value is.)
        if (auto preset = reg.getPresetAttr(); preset && !preset.getValue().isZero() &&
                                              isa<IntegerType>(op.getResult(0).getType()))
          outs.push_back({tag + "start:" + regName(&op),
                          atWidest(&op, hw::ConstantOp::create(ob, op.getLoc(), preset.getValue()))});
      } else if (auto reg = dyn_cast<seq::CompRegOp>(op)) {
        nextOf(&op, map.lookup(reg.getInput()));
      } else if (auto o = dyn_cast<hw::OutputOp>(op)) {
        for (auto [i, v] : llvm::enumerate(o.getOperands()))
          outs.push_back({tag + "out:" + m.getOutputName(i).str(), map.lookup(v)});
      } else if (isa<seq::FirMemOp>(op)) {
        // (What its ports are given, each kind in the order written, or
        // the order found above.)
        SmallVector<Operation *> ports;
        for (unsigned kind : {0u, 1u, 2u})
          ports.append(portsOf(&op, kind));
        unsigned nth[3] = {0, 0, 0};
        for (auto *port : ports) {
          unsigned kind = kindOf(port);
          std::string pn = tag + "mem:" + regName(&op) + ":" + (kind == 0 ? "read" : kind == 1 ? "write" : "port") +
                           std::to_string(nth[kind]++) + ":";
          for (unsigned i = 0; i < port->getNumOperands(); ++i) {
            if (port->getOperand(i) == op.getResult(0))
              continue;
            Value given = map.lookup(port->getOperand(i));
            // (Written data at the wider one's width.)
            if (auto wr = dyn_cast<seq::FirMemWriteOp>(port); wr && memBoth.count(&op) &&
                                                               &port->getOpOperand(i) == &wr.getDataMutable())
              given = toType(port, given, IntegerType::get(top.getContext(), memBoth.lookup(&op).second));
            outs.push_back({pn + std::to_string(i), given});
          }
        }
      }
    }
  }
  SmallVector<Value> vals;
  SmallVector<hw::PortInfo> outPorts;
  for (auto &[name, v] : outs) {
    vals.push_back(v);
    outPorts.push_back({{b.getStringAttr(name), v.getType(), hw::ModulePort::Direction::Output}});
  }
  // The outputs: rebuild the module's type with them.
  auto modTy = mod.getHWModuleType();
  SmallVector<hw::ModulePort> all(modTy.getPorts().begin(), modTy.getPorts().end());
  for (auto &p : outPorts)
    all.push_back({p.name, p.type, hw::ModulePort::Direction::Output});
  mod.setHWModuleType(hw::ModuleType::get(top.getContext(), all));
  // (Port locations: one each.)
  SmallVector<Attribute> locs(all.size(), mod.getLoc());
  mod.setAllPortLocsAttrs(locs);
  OpBuilder ob = OpBuilder::atBlockEnd(body);
  hw::OutputOp::create(ob, mod.getLoc(), vals);
  // (A name a value was given is no part of what it computes: two values
  // that differ in it alone are one for cse.)
  mod.walk([](Operation *op) { op->removeAttr("sv.namehint"); });
  // The two modules go: what remains is the one that holds both.
  ma.erase();
  mb.erase();
}

void EquivPass::check(ModuleOp top) {
  auto mod = alone ? aloneMod : top.lookupSymbol<hw::HWModuleOp>("foldsim_equiv");
  if (!mod) {
    top.emitError("foldsim-equiv: no module foldsim_equiv (step build first)");
    return signalPassFailure();
  }
  auto *out = mod.getBodyBlock()->getTerminator();
  llvm::StringMap<Value> byName;
  for (auto [i, v] : llvm::enumerate(out->getOperands()))
    byName[mod.getOutputName(i)] = v;
  auto *body = mod.getBodyBlock();
  auto began = std::chrono::steady_clock::now();
  // The inputs a value reads.
  auto support = [&](Value v, llvm::SetVector<Value> &args) {
    SmallVector<Value> todo{v};
    DenseSet<Value> seen;
    while (!todo.empty()) {
      Value x = todo.pop_back_val();
      if (!seen.insert(x).second)
        continue;
      if (auto arg = dyn_cast<BlockArgument>(x)) {
        args.insert(arg);
        continue;
      }
      if (auto *op = x.getDefiningOp())
        for (Value o : op->getOperands())
          todo.push_back(o);
    }
  };
  // A register that holds one constant: one that a 1-bit port sets to it
  // from any state (a synchronous reset), and that keeps it -- its next
  // value at that state is that constant at every assignment of the inputs
  // it reads (in either module: a register of both holds the same state in
  // both, so what one proves of it holds of the other's).
  DenseMap<Value, APInt> constants;
  // (Looked for only where something is left to show: a pair that is not
  // one value, or an output of one module alone.)
  bool open = false;
  for (auto [i, v] : llvm::enumerate(out->getOperands())) {
    StringRef name = mod.getOutputName(i);
    Value w = byName.lookup(((name.starts_with("a:") ? "b:" : "a:") + name.drop_front(2)).str());
    open |= !w || w != v;
  }
  // (Each tried first at a few random assignments, which most fail; what
  // those leave is shown by the solver, at every assignment.)
  {
    Blaster cb;
    LiteralSolver cs(cb.aig);
    auto known = [&](DenseMap<int, bool> &fixed, Value x, const APInt &c) {
      if (!cb.bits(x))
        return false;
      const Bits &bitsOf = cb.blasted[x];
      for (unsigned k = 0; k < bitsOf.size() && k < c.getBitWidth(); ++k)
        fixed[bitsOf[k] >> 1] = c[k] ^ bool(bitsOf[k] & 1);
      return true;
    };
    // Whether `next` is `c` at every assignment with `fixed` at `at_`
    // (and the constants found).
    auto always = [&](Value next, ArrayRef<Value> args, Value fixed, const APInt &at_, const APInt *c_,
                      std::optional<APInt> &found) {
      for (unsigned round = 0; round < 3; ++round) {
        DenseMap<Value, APInt> env;
        for (Value x : args) {
          int64_t w = hw::getBitWidth(x.getType());
          if (w <= 0)
            return false; // (a clock: no value to give)
          if (auto it = constants.find(x); it != constants.end())
            env[x] = it->second;
          else if (x == fixed)
            env[x] = at_;
          else
            env[x] = simRandom(round * 7919 + cast<BlockArgument>(x).getArgNumber() + 1, w);
        }
        APInt r;
        if (!evaluate(next, env, r) || (c_ && r != *c_) || (found && *found != r))
          return false;
        found = r;
      }
      DenseMap<int, bool> fix;
      for (auto &[x, c] : constants)
        if (!known(fix, x, c))
          return false;
      if (!known(fix, fixed, at_) || !cb.bits(next))
        return false;
      const Bits &bitsOf = cb.blasted[next];
      for (unsigned k = 0; k < bitsOf.size(); ++k)
        if (int want = (*found)[k]; bitsOf[k] != want && cs.same(bitsOf[k], want, &fix) != 1)
          return false;
      return true;
    };
    for (bool more = open; more;) {
      more = false;
      for (auto [i, name] : llvm::enumerate(mod.getInputNames())) {
        StringRef n = cast<StringAttr>(name).getValue();
        if (!n.consume_front("reg:"))
          continue;
        Value arg = body->getArgument(i);
        for (const char *side : {"a:next:", "b:next:"}) {
          Value next = byName.lookup((side + n).str());
          // (A register of other widths in the two: its next value is at the
          // wider one, not its state's.)
          if (!next || constants.count(arg) || next.getType() != arg.getType() ||
              !isa<IntegerType>(arg.getType()))
            continue;
          llvm::SetVector<Value> args;
          support(next, args);
          args.insert(arg);
          for (Value port : args) {
            auto pa = dyn_cast<BlockArgument>(port);
            if (!pa || constants.count(port) || hw::getBitWidth(port.getType()) != 1 ||
                mod.getInputName(pa.getArgNumber()).starts_with("reg:"))
              continue;
            for (unsigned pol : {1u, 0u}) {
              std::optional<APInt> c, kept;
              if (!always(next, args.getArrayRef(), port, APInt(1, pol), nullptr, c))
                continue;
              if (always(next, args.getArrayRef(), arg, *c, &*c, kept)) {
                constants[arg] = *c;
                more = true;
                break;
              }
            }
            if (constants.count(arg))
              break;
          }
        }
      }
    }
  }
  if (getenv("FOLDSIM_EQUIV_DEBUG"))
    llvm::errs() << "foldsim-equiv: " << constants.size() << " constant registers looked for in "
                 << llvm::format("%.1f", std::chrono::duration<double>(std::chrono::steady_clock::now() - began).count()) << " s\n";
  // `zeros`: a register of one module alone (the other was shown not to
  // need it) is zero in every cycle where it starts at zero (no other
  // start, no other reset value) and its next value is zero whenever it and
  // the others taken so are: an induction over the cycles from the state the
  // simulator starts in. All such registers are taken zero at first; one
  // whose next value is not zero then (decided by the solver, the other
  // states and the inputs free) is taken out, and the rest tried again,
  // until those left keep one another zero. What is left is that constant;
  // one taken out stays a state of its own, on which nothing compared may
  // depend.
  if (zeros && open && !alone) {
    Blaster bl;
    LiteralSolver ls(bl.aig);
    std::vector<std::pair<Value, Value>> held; // (the state, its next value)
    for (auto [i, name] : llvm::enumerate(mod.getInputNames())) {
      StringRef n = cast<StringAttr>(name).getValue();
      Value arg = body->getArgument(i);
      if (!n.consume_front("reg:") || constants.count(arg) || !isa<IntegerType>(arg.getType()))
        continue;
      Value na = byName.lookup(("a:next:" + n).str()), nb = byName.lookup(("b:next:" + n).str());
      if (bool(na) == bool(nb))
        continue;
      StringRef side = na ? "a:" : "b:";
      Value next = na ? na : nb, resetValue = byName.lookup((side + "resetvalue:" + n).str());
      auto zero = [](Value v) {
        auto c = v.getDefiningOp<hw::ConstantOp>();
        return c && c.getValue().isZero();
      };
      if (next.getType() != arg.getType() || byName.count((side + "start:" + n).str()) ||
          (resetValue && !zero(resetValue)) || !bl.bits(arg) || !bl.bits(next))
        continue;
      held.push_back({arg, next});
    }
    size_t taken = held.size();
    for (bool again = !held.empty(); again;) {
      again = false;
      DenseMap<int, bool> zero;
      for (auto &[arg, next] : held)
        for (int b : bl.blasted[arg])
          zero[b >> 1] = false;
      // (A round: every one whose next value is not zero with all of the
      // round's taken zero goes; those left are shown again without them.)
      std::vector<std::pair<Value, Value>> kept;
      for (auto &[arg, next] : held) {
        bool keeps = true;
        for (int b : bl.blasted[next])
          if (b != 0 && ls.same(b, 0, &zero) != 1) {
            keeps = false;
            break;
          }
        if (keeps)
          kept.push_back({arg, next});
      }
      again = kept.size() != held.size();
      held = std::move(kept);
    }
    for (auto &[arg, next] : held)
      constants[arg] = APInt(cast<IntegerType>(arg.getType()).getWidth(), 0);
    if (getenv("FOLDSIM_EQUIV_DEBUG"))
      llvm::errs() << "foldsim-equiv: " << held.size() << " of " << taken
                   << " registers of one module alone zero in every cycle (" << ls.solved << " calls, at "
                   << llvm::format("%.1f", std::chrono::duration<double>(std::chrono::steady_clock::now() - began).count())
                   << " s)\n";
  }
  // (A pair alone: nothing taken from the other outputs.)
  if (alone)
    constants.clear();
  // The constants in, and the values made one again.
  if (!constants.empty()) {
    OpBuilder cb = OpBuilder::atBlockBegin(body);
    for (auto &[arg, c] : constants)
      arg.replaceAllUsesWith(hw::ConstantOp::create(cb, mod.getLoc(), c));
    OpPassManager pm(ModuleOp::getOperationName());
    if (failed(parsePassPipeline("canonicalize,foldsim-sort,cse,canonicalize,foldsim-sort,cse", pm)) ||
        failed(runPipeline(pm, top)))
      return signalPassFailure();
    out = mod.getBodyBlock()->getTerminator();
    byName.clear();
    for (auto [i, v] : llvm::enumerate(out->getOperands()))
      byName[mod.getOutputName(i)] = v;
  }
  unsigned compared = 0, enumerated = 0;
  // The bits of the inputs a value reads (an input read through extracts
  // alone: those bits).
  auto usedBits = [&](Value v, llvm::MapVector<Value, APInt> &used) {
    SmallVector<Value> todo{v};
    DenseSet<Value> seen;
    while (!todo.empty()) {
      Value x = todo.pop_back_val();
      if (!seen.insert(x).second)
        continue;
      auto *op = x.getDefiningOp();
      if (!op)
        continue;
      for (Value o : op->getOperands()) {
        if (!isa<BlockArgument>(o)) {
          todo.push_back(o);
          continue;
        }
        if (hw::getBitWidth(o.getType()) <= 0) {
          used.try_emplace(o, APInt(1, 0)); // (marked: not enumerable)
          continue;
        }
        unsigned w = hw::getBitWidth(o.getType());
        auto [it, _] = used.try_emplace(o, APInt(w, 0));
        if (auto ex = dyn_cast<comb::ExtractOp>(op))
          it->second.setBits(ex.getLowBit(), ex.getLowBit() + hw::getBitWidth(ex.getType()));
        else
          it->second.setAllBits();
      }
    }
  };
  // Values shown the same, by cuts. Where the two modules write one thing
  // two ways (a select as an indexed read or as a chain of compares, a count
  // as two trees, a pointer in the bits of each one's count), the outputs
  // read too many input bits to enumerate, but the values a little below
  // are the same again. Those are found first: every value is computed at
  // some random inputs, and values that agree there as numbers (one of
  // fewer bits against one of more with zeros above, too) are candidates;
  // each is then shown the same as the first of its kind, from the inputs
  // up, as functions (decision diagrams) of a cut below it -- the inputs,
  // the values already shown the same (each read as the one that stands for
  // its kind), and the values both read. A cut's values are taken as free,
  // so what holds over them holds of the modules; where it does not hold
  // over a cut, a deeper one is tried.
  bool debug = getenv("FOLDSIM_EQUIV_DEBUG");
  DenseMap<Value, Value> standsFor; // (x is the bits of standsFor[x], zeros above)
  DenseSet<Value> stands;
  auto find = [&](Value x) {
    // (To the one that stands for it, and on from there: a value that stood
    // for others may be shown the same as another later.)
    for (auto it = standsFor.find(x); it != standsFor.end(); it = standsFor.find(x))
      x = it->second;
    return x;
  };
  auto widthOf = [](Value x) { return unsigned(std::max<int64_t>(0, hw::getBitWidth(x.getType()))); };
  // (prove's refinement: the values that stand for others it reads through.)
  const DenseSet<Value> *opened = nullptr;
  struct Walk {
    std::vector<Operation *> order;
    llvm::SetVector<Value> cuts;
    DenseSet<Value> seen;
    bool big = false;
  };
  // The operations under `root` down to a cut, operands first. Level 2: the
  // inputs alone (and what is no function of bits); 1: also the values that
  // stand for others; 0: also the values in `both`.
  auto walk = [&](Value root, Value v, Value w, unsigned level, const DenseSet<Value> *both, Walk &out) {
    auto isCut = [&](Value c) {
      auto *op = c.getDefiningOp();
      if (!op || !blasts(op))
        return true;
      if (c == v || c == w || (opened && opened->count(c)))
        return false;
      return (level <= 1 && stands.count(c)) || (level == 0 && both && both->count(c));
    };
    auto *rop = root.getDefiningOp();
    if (!rop || !blasts(rop)) {
      out.cuts.insert(root);
      return;
    }
    if (!out.seen.insert(root).second)
      return;
    SmallVector<std::pair<Operation *, unsigned>> stack{{rop, 0}};
    while (!stack.empty()) {
      Operation *op = stack.back().first;
      unsigned i = stack.back().second++;
      if (i == op->getNumOperands()) {
        out.order.push_back(op);
        stack.pop_back();
        continue;
      }
      Value c = level < 2 ? find(op->getOperand(i)) : op->getOperand(i);
      if (isCut(c)) {
        out.cuts.insert(c);
        continue;
      }
      if (out.seen.insert(c).second) {
        if (out.seen.size() > 400000) {
          out.big = true;
          return;
        }
        stack.push_back({c.getDefiningOp(), 0});
      }
    }
  };
  // Whether v and w are one number over the cut of `wk` (1; 0: not, -1: not
  // decided -- too large). `cex`: where they are not, if the cut is inputs.
  auto decide = [&](Value v, Value w, unsigned level, Walk &wk, size_t limit, std::string *cex) -> int {
    if (wk.big || wk.order.size() > limit / 8)
      return -1;
    Bdd bdd(limit);
    std::vector<Value> vars(wk.cuts.begin(), wk.cuts.end());
    llvm::stable_sort(vars, [&](Value x, Value y) { return widthOf(x) < widthOf(y); });
    DenseMap<Value, Bits> table;
    std::vector<std::pair<Value, unsigned>> varOf;
    unsigned widest = 0, total = 0;
    for (Value x : vars) {
      table[x].assign(widthOf(x), 0);
      widest = std::max(widest, widthOf(x));
      total += widthOf(x);
    }
    if (total > 100000)
      return -1;
    // (Narrow values first, each whole; the bits of the wide ones dealt
    // in turn, so that sums and compares of them stay small.)
    for (Value x : vars)
      if (widthOf(x) <= 8)
        for (unsigned b = 0; b < widthOf(x); ++b) {
          table[x][b] = bdd.var(varOf.size());
          varOf.push_back({x, b});
        }
    for (unsigned b = 0; b < widest; ++b)
      for (Value x : vars)
        if (widthOf(x) > 8 && b < widthOf(x)) {
          table[x][b] = bdd.var(varOf.size());
          varOf.push_back({x, b});
        }
    bool missing = false;
    auto bitsOf = [&](Value o) {
      Value c = level < 2 ? find(o) : o;
      if (c != v && c != w && c != o && !table.count(c))
        c = o;
      auto it = table.find(c);
      Bits b;
      if (it == table.end())
        missing = true;
      else
        b = it->second;
      b.resize(widthOf(o), 0);
      return b;
    };
    int past = 0;
    for (auto *op : wk.order) {
      SmallVector<Bits, 4> in;
      for (Value o : op->getOperands())
        in.push_back(bitsOf(o));
      Bits out;
      if (missing || !blast(op, in, out, bdd, past) || bdd.over)
        return -1;
      table[op->getResult(0)] = std::move(out);
    }
    auto rootBits = [&](Value x) {
      auto it = table.find(x);
      if (it == table.end())
        missing = true;
      return it == table.end() ? Bits() : it->second;
    };
    Bits bv = rootBits(v), bw = rootBits(w);
    if (missing || bdd.over)
      return -1;
    unsigned n = std::max(bv.size(), bw.size());
    bv.resize(n, 0);
    bw.resize(n, 0);
    int differ = past;
    for (unsigned j = 0; j < n && !differ; ++j)
      if (bv[j] != bw[j])
        differ = bdd.bxor(bv[j], bw[j]);
    if (bdd.over)
      return -1;
    if (!differ)
      return 1;
    if (cex) {
      // (One assignment of the cut where they part.)
      DenseMap<Value, APInt> at;
      for (int x = differ; x > 1;) {
        auto &nd = bdd.nodes[x];
        auto [val, bit] = varOf[nd.var];
        auto [it, _] = at.try_emplace(val, APInt(widthOf(val), 0));
        if (nd.hi != 0) {
          it->second.setBit(bit);
          x = nd.hi;
        } else {
          x = nd.lo;
        }
      }
      llvm::raw_string_ostream os(*cex);
      os << (past ? "an index past its array at" : "not one value at");
      unsigned shown = 0;
      for (Value x : vars) {
        auto it = at.find(x);
        if (it == at.end())
          continue;
        if (++shown > 12) {
          os << " ...";
          break;
        }
        if (auto arg = dyn_cast<BlockArgument>(x))
          os << " " << mod.getInputName(arg.getArgNumber()) << "=" << it->second;
        else
          os << " (a value)=" << it->second;
      }
    }
    return 0;
  };
  unsigned proofs = 0, tried = 0;
  // Whether two values agreed at the random inputs below (-1: not known).
  std::function<int(Value, Value)> agree = [](Value, Value) { return -1; };
  // A value's place among the values (operands first) and what it gave at
  // the random inputs, as a key; false where it is none of them.
  std::function<bool(Value, unsigned &, std::pair<uint64_t, uint64_t> &)> placed =
      [](Value, unsigned &, std::pair<uint64_t, uint64_t> &) { return false; };
  // v and w one number (the wider with zeros above): shown over a cut, the
  // nearest first, to level `deepest`.
  auto prove = [&](Value v, Value w, unsigned deepest, size_t limit, std::string *cex, unsigned refine = 0) {
    v = find(v);
    w = find(w);
    if (v == w)
      return true;
    ++tried;
    // (One function of bits that is not followed into -- a union's field, a
    // division -- of operands shown the same.)
    {
      auto *x = v.getDefiningOp(), *y = w.getDefiningOp();
      if (x && y && isa<hw::UnionCreateOp, hw::UnionExtractOp, comb::DivUOp, comb::ModUOp, comb::DivSOp, comb::ModSOp>(x) &&
          x->getName() == y->getName() && x->getAttrDictionary() == y->getAttrDictionary() &&
          v.getType() == w.getType() && x->getNumOperands() == y->getNumOperands()) {
        bool same = true;
        for (unsigned i = 0; same && i < x->getNumOperands(); ++i) {
          Value a = x->getOperand(i), b = y->getOperand(i);
          same = a == b || (a.getType() == b.getType() && find(a) == find(b));
        }
        if (same) {
          ++proofs;
          return true;
        }
      }
    }
    Walk wv, ww;
    walk(v, v, w, 1, nullptr, wv);
    walk(w, v, w, 1, nullptr, ww);
    if (wv.big || ww.big)
      return false;
    DenseSet<Value> both;
    for (Value x : wv.seen)
      if (ww.seen.count(x))
        both.insert(x);
    for (unsigned level = 0; level <= deepest; ++level) {
      Walk wk;
      if (level == 0 && both.empty())
        continue;
      Value rv = v, rw = w;
      walk(rv, rv, rw, level, &both, wk);
      walk(rw, rv, rw, level, &both, wk);
      std::string why;
      int r = decide(rv, rw, level, wk, limit, level == 2 && cex ? &why : nullptr);
      if (r == 1) {
        ++proofs;
        return true;
      }
      if (level == 2 && cex && r == 0)
        *cex = why;
    }
    // (refine: a value that stands for others is free over the cuts above,
    // so two that put the same logic together across it another way -- an
    // AND of three against an AND of one of them with the AND of the other
    // two, which stands for its kind -- are not one number over them. The
    // cut is then moved down: the standing values it has are read through,
    // a round at a time, while the two stay small.)
    DenseSet<Value> through;
    for (unsigned round = 0; round < refine; ++round) {
      // (The cut values one of the two reads and the other does not: the
      // ones both read are the same variables to both, and stay.)
      Walk wv, ww;
      opened = &through;
      walk(v, v, w, 1, nullptr, wv);
      walk(w, v, w, 1, nullptr, ww);
      opened = nullptr;
      bool more = false;
      for (auto *side : {&wv, &ww})
        for (Value c : side->cuts)
          if (auto *op = c.getDefiningOp(); op && blasts(op) && !(wv.cuts.count(c) && ww.cuts.count(c)))
            more |= through.insert(c).second;
      // (And of the cut values both read, those that read another cut value
      // themselves -- "any bit of the mask" beside the mask: free of each
      // other over the cut, they are not.)
      for (Value c : wv.cuts) {
          auto *op = c.getDefiningOp();
          if (!op || !blasts(op) || !ww.cuts.count(c))
            continue;
          Walk wc;
          opened = &through;
          walk(c, c, c, 1, nullptr, wc);
          opened = nullptr;
          if (wc.big)
            continue;
          for (Value d : wc.cuts)
            if (d != c && (wv.cuts.count(d) || ww.cuts.count(d))) {
              more |= through.insert(c).second;
              break;
            }
        }
      if (!more)
        break;
      Walk next;
      opened = &through;
      walk(v, v, w, 1, nullptr, next);
      walk(w, v, w, 1, nullptr, next);
      opened = nullptr;
      int r = decide(v, w, 1, next, limit, nullptr);
      if (debug)
        llvm::errs() << "foldsim-equiv: cut moved down, round " << round << ": " << through.size() << " values read through, "
                     << next.order.size() << " operations over " << next.cuts.size() << " cut values: "
                     << (r == 1 ? "the same" : r == 0 ? "not the same over them" : "too large") << "\n";
      if (r == 1) {
        ++proofs;
        return true;
      }
      if (r < 0)
        break;
    }
    return false;
  };
  // First, every pair that is not one value by its bits: the two as
  // and-inverter graphs over the inputs' bits (a value built alike in both
  // is one literal), and each bit where the literals differ decided by the
  // solver -- no assignment of what the two read makes them differ. The
  // logic under a pair is given to the solver a few levels at a time from
  // the pair down; what is below is left free, so a pair shown the same over
  // free values is the same, and one that differs there is tried again with
  // more of the logic, down to the inputs: there an assignment is a
  // counterexample, and it is checked by computing both at it. An operation
  // with no bits to compute (or an array read whose index may pass the
  // array) is free bits of its own. What this leaves undecided (the
  // solver's budget, a counterexample that cannot be computed) goes to the
  // search below; where it leaves nothing, that search is not made.
  DenseSet<unsigned> satSame;
  DenseMap<unsigned, std::string> satDiffer;
  bool satAll = true;
  {
    Blaster bl;
    LiteralSolver ls(bl.aig);
    // 1: the same; 2: they differ (`cex`); 0: not decided.
    auto decideBySat = [&](Value v, Value w, std::string &cex) -> int {
      if (!bl.bits(v) || !bl.bits(w))
        return 0;
      const Bits &bv = bl.blasted[v], &bw = bl.blasted[w];
      if (bv.size() != bw.size())
        return 0;
      llvm::SetVector<std::pair<int, int>> pairs;
      for (size_t j = 0; j < bv.size(); ++j)
        if (bv[j] != bw[j])
          pairs.insert({bv[j], bw[j]});
      // A bit a solver of its own, given the logic under that bit alone:
      // what the pair's other bits are made of is not its concern.
      for (auto [x, y] : pairs) {
        int r = ls.together(x, y);
        if (r == 1)
          continue;
        if (r == 0)
          return 0;
        // (The assignment where the two bits differ: the solver's of them.)
        if (ls.same(x, y) != 2)
          return 0;
        // An assignment of the inputs at which the two differ, if nothing
        // free but the inputs is read: both computed there.
        DenseMap<Value, APInt> env;
        bool free = false;
        for (Value o : bl.opaque)
          for (int b : bl.blasted[o])
            free |= ls.has(b >> 1);
        std::string at;
        llvm::raw_string_ostream os(at);
        unsigned said = 0;
        for (Value arg : body->getArguments()) {
          int64_t width = hw::getBitWidth(arg.getType());
          if (width < 0)
            continue;
          APInt c(std::max<int64_t>(width, 1), 0);
          if (auto it = bl.blasted.find(arg); it != bl.blasted.end())
            for (int64_t b = 0; b < width; ++b)
              if (int node = it->second[b] >> 1; ls.has(node) && ls.sat.val[ls.varAt[node]] == 1)
                c.setBit(b);
          if (width == 0)
            c = APInt(0, uint64_t(0));
          if (!c.isZero() && ++said <= 12)
            os << " " << mod.getInputName(cast<BlockArgument>(arg).getArgNumber()) << "=" << c;
          env[arg] = c;
        }
        APInt r1, r2;
        if (free || !evaluate(v, env, r1) || !evaluate(w, env, r2) || r1 == r2)
          return 0;
        llvm::raw_string_ostream(cex) << r1 << " against " << r2 << " at" << os.str()
                                      << (said > 12 ? " ..." : "") << (said ? "" : " zeros")
                                      << (said ? ", the other inputs zeros" : "");
        return 2;
      }
      return 1;
    };
    uint64_t &solved = ls.solved, &deepened = ls.deepened;
    Aig &aig = bl.aig;
    unsigned bySat = 0;
    for (auto [i, v] : llvm::enumerate(out->getOperands())) {
      StringRef name = mod.getOutputName(i);
      if (!name.starts_with("a:"))
        continue;
      Value w = byName.lookup(("b:" + name.drop_front(2)).str());
      if (!w || v == w || v.getType() != w.getType())
        continue;
      std::string cex;
      auto from = std::chrono::steady_clock::now();
      uint64_t calls = solved;
      int r = decideBySat(v, w, cex);
      if (double took = std::chrono::duration<double>(std::chrono::steady_clock::now() - from).count();
          took > 1 && getenv("FOLDSIM_EQUIV_DEBUG"))
        llvm::errs() << "foldsim-equiv: solver: " << name.drop_front(2).take_back(80) << ": " << (r == 1 ? "the same" : r == 2 ? "differ" : "not decided")
                     << ", " << solved - calls << " calls, " << llvm::format("%.1f", took) << " s\n";
      if (r == 1) {
        satSame.insert(i);
        ++bySat;
      } else if (r == 2) {
        satDiffer[i] = cex;
      } else {
        satAll = false;
      }
    }
    if (getenv("FOLDSIM_EQUIV_DEBUG"))
      llvm::errs() << "foldsim-equiv: " << bySat << " pairs the same and " << satDiffer.size()
                   << " that differ by the solver (" << solved << " calls, " << deepened << " depths, "
                   << aig.nodes.size() << " nodes, at "
                   << llvm::format("%.1f", std::chrono::duration<double>(std::chrono::steady_clock::now() - began).count())
                   << " s)" << (satAll ? "" : "; some not decided") << "\n";
  }
  if (!satAll) {
    // Every value under the outputs, operands first.
    std::vector<Value> values;
    DenseMap<Value, unsigned> place;
    {
      DenseSet<Operation *> seen;
      for (Value arg : body->getArguments())
        values.push_back(arg);
      for (Value root : out->getOperands()) {
        auto *rop = root.getDefiningOp();
        if (!rop || !seen.insert(rop).second)
          continue;
        SmallVector<std::pair<Operation *, unsigned>> stack{{rop, 0}};
        while (!stack.empty()) {
          Operation *op = stack.back().first;
          unsigned i = stack.back().second++;
          if (i == op->getNumOperands()) {
            for (Value r : op->getResults())
              values.push_back(r);
            stack.pop_back();
            continue;
          }
          auto *def = op->getOperand(i).getDefiningOp();
          if (def && seen.insert(def).second)
            stack.push_back({def, 0});
        }
      }
      for (auto [i, x] : llvm::enumerate(values))
        place[x] = i;
    }
    // What each computes at random inputs: its values there as numbers,
    // hashed. (A value that is no function of bits -- a memory's read, an
    // operation not evaluated: a number of its own.)
    auto mix = [](uint64_t h, uint64_t x) {
      h ^= x + 0x9e3779b97f4a7c15ULL + (h << 6) + (h >> 2);
      h *= 0xff51afd7ed558ccdULL;
      return h ^ (h >> 33);
    };
    auto number = [&](uint64_t h, const APInt &x) {
      unsigned words = (x.getActiveBits() + 63) / 64;
      h = mix(h, words);
      for (unsigned i = 0; i < words; ++i)
        h = mix(h, x.getRawData()[i]);
      return h;
    };
    auto random = [&](uint64_t seed, unsigned w) {
      APInt r(w, 0);
      for (unsigned at = 0; at < w; at += 64) {
        seed = mix(seed, at + 1);
        r.insertBits(APInt(64, seed).trunc(std::min(64u, w - at)), at);
      }
      return r;
    };
    const unsigned rounds = 48;
    std::vector<std::array<uint64_t, 3>> sig(values.size(), {1, 2, 0});
    std::vector<bool> varies(values.size(), false);
    for (unsigned round = 0; round < rounds; ++round) {
      DenseMap<Value, APInt> env;
      for (auto [i, x] : llvm::enumerate(values)) {
        if (hw::getBitWidth(x.getType()) < 0)
          continue;
        unsigned w = widthOf(x);
        APInt val;
        auto *op = x.getDefiningOp();
        if (!op) {
          // (All zeros and all ones among the rounds: the ends of a range.)
          val = round == 0 ? APInt(w, 0) : round == 1 ? APInt::getAllOnes(w) : random(mix(round, i), w);
          env[x] = val;
        } else if (!evaluate(x, env, val)) {
          // (A function of its operands' values where it has them.)
          uint64_t seed = llvm::djbHash(op->getName().getStringRef());
          for (Value o : op->getOperands())
            if (auto it = env.find(o); it != env.end())
              seed = number(seed, it->second);
            else
              seed = mix(mix(seed, i), round);
          val = random(seed, w);
          env[x] = val;
        }
        uint64_t h = number(7, val);
        if (round && h != sig[i][2])
          varies[i] = true;
        if (!round)
          sig[i][2] = h;
        sig[i][0] = number(sig[i][0], val);
        sig[i][1] = number(mix(sig[i][1], 99), val);
      }
    }
    // The values that agree, in kinds; each kind's first of the fewest bits
    // stands for it.
    std::map<std::tuple<uint64_t, uint64_t, const void *>, std::vector<unsigned>> kinds;
    for (auto [i, x] : llvm::enumerate(values)) {
      if (hw::getBitWidth(x.getType()) <= 0 || !varies[i])
        continue;
      const void *type = isa<IntegerType>(x.getType()) ? nullptr : x.getType().getAsOpaquePointer();
      kinds[{sig[i][0], sig[i][1], type}].push_back(i);
    }
    // Each kind's members in turn, operands first, against the values that
    // stand for the kind so far (its first of the fewest bits, then every
    // member shown the same as none of them: a kind may hold a value that
    // is the same function but not shown so -- its cone another shape down
    // to the inputs --, and the others must still be shown the same among
    // themselves, as the two modules' own values are). A member shown the
    // same as none stands for the kind too. Again while that shows more:
    // what is shown later may be the cut an earlier pair needed.
    struct Kind {
      std::vector<unsigned> members;
      SmallVector<unsigned, 4> standing;
    };
    std::vector<Kind> kindList;
    std::vector<std::pair<unsigned, unsigned>> candidates; // (a member, its kind)
    for (auto &[key, members] : kinds) {
      if (members.size() < 2)
        continue;
      unsigned first = members[0];
      for (unsigned m : members)
        if (widthOf(values[m]) < widthOf(values[first]))
          first = m;
      for (unsigned m : members)
        if (m != first)
          candidates.push_back({m, unsigned(kindList.size())});
      kindList.push_back({members, {first}});
    }
    llvm::sort(candidates);
    const unsigned mostStanding = 4;
    std::vector<bool> shown(candidates.size(), false);
    for (unsigned pass = 0; pass < 3; ++pass) {
      bool more = false;
      for (auto [c, candidate] : llvm::enumerate(candidates)) {
        if (shown[c])
          continue;
        auto [m, k] = candidate;
        auto &standing = kindList[k].standing;
        if (llvm::is_contained(standing, m))
          continue;
        for (unsigned first : standing)
          if (widthOf(values[first]) <= widthOf(values[m]) &&
              prove(values[m], values[first], 1, 200000, nullptr)) {
            standsFor[values[m]] = values[first];
            stands.insert(values[first]);
            shown[c] = more = true;
            break;
          }
        if (!shown[c] && pass == 0 && standing.size() < mostStanding)
          standing.push_back(m);
      }
      if (!more)
        break;
    }
    agree = [place, sig](Value x, Value y) -> int {
      auto i = place.find(x), j = place.find(y);
      if (i == place.end() || j == place.end())
        return -1;
      return sig[i->second] == sig[j->second];
    };
    placed = [place, sig](Value x, unsigned &at, std::pair<uint64_t, uint64_t> &key) {
      auto i = place.find(x);
      if (i == place.end())
        return false;
      at = i->second;
      key = {sig[at][0], sig[at][1]};
      return true;
    };
    if (debug)
      llvm::errs() << "foldsim-equiv: " << values.size() << " values, " << candidates.size()
                   << " candidates, " << standsFor.size() << " shown the same (" << tried << " tried)\n";
  }
  // The bits of the inputs that the bits `mask` of `v` depend on: demanded
  // bits, backward. Bit for bit through concats, extracts, bitwise
  // operations, muxes and replicates; a sum's bit on the bits at and below
  // it; anything else on every bit of its operands. False where an input is
  // not of bits.
  auto demanded = [&](Value root, const APInt &rootMask, llvm::MapVector<Value, APInt> &used) {
    DenseMap<Value, APInt> want;
    SmallVector<Value> todo;
    auto ask = [&](Value x, const APInt &mask) {
      if (mask.isZero())
        return;
      auto [it, fresh] = want.try_emplace(x, mask);
      if (!fresh) {
        if (mask.isSubsetOf(it->second))
          return;
        it->second |= mask;
      }
      todo.push_back(x);
    };
    ask(root, rootMask);
    while (!todo.empty()) {
      Value x = todo.pop_back_val();
      APInt mask = want.lookup(x);
      unsigned width = mask.getBitWidth();
      auto *op = x.getDefiningOp();
      if (!op) {
        if (!isa<IntegerType>(x.getType()))
          return false;
        auto [it, fresh] = used.try_emplace(x, mask);
        if (!fresh)
          it->second |= mask;
        continue;
      }
      auto all = [&]() {
        for (Value o : op->getOperands()) {
          int64_t w = hw::getBitWidth(o.getType());
          if (w < 0 || !isa<IntegerType>(o.getType()))
            return false;
          if (w)
            ask(o, APInt::getAllOnes(unsigned(w)));
        }
        return true;
      };
      if (isa<hw::ConstantOp>(op))
        continue;
      if (isa<comb::AndOp, comb::OrOp, comb::XorOp>(op)) {
        for (Value o : op->getOperands())
          ask(o, mask);
      } else if (isa<comb::MuxOp>(op)) {
        ask(op->getOperand(0), APInt(1, 1));
        ask(op->getOperand(1), mask);
        ask(op->getOperand(2), mask);
      } else if (isa<comb::ConcatOp>(op)) {
        unsigned low = width;
        for (Value o : op->getOperands()) {
          unsigned w = unsigned(hw::getBitWidth(o.getType()));
          low -= w;
          if (w)
            ask(o, mask.extractBits(w, low));
        }
      } else if (auto ex = dyn_cast<comb::ExtractOp>(op)) {
        unsigned from = unsigned(hw::getBitWidth(ex.getInput().getType()));
        ask(ex.getInput(), mask.zext(from).shl(ex.getLowBit()));
      } else if (isa<comb::ReplicateOp>(op)) {
        unsigned w = unsigned(hw::getBitWidth(op->getOperand(0).getType()));
        APInt folded(w, 0);
        for (unsigned at = 0; at < width; at += w)
          folded |= mask.extractBits(w, at);
        ask(op->getOperand(0), folded);
      } else if (isa<comb::AddOp, comb::SubOp, comb::MulOp>(op)) {
        APInt below = APInt::getLowBitsSet(width, mask.getActiveBits());
        for (Value o : op->getOperands())
          ask(o, below);
      } else if (auto get = dyn_cast<hw::ArrayGetOp>(op);
                 get && get.getInput().getDefiningOp<hw::ArrayCreateOp>() &&
                 isa<IntegerType>(get.getType()) && isa<IntegerType>(get.getIndex().getType())) {
        // (An element picked by a run-time index from an array put together
        // here: the bits `mask` of every element, and the whole index.)
        ask(get.getIndex(), APInt::getAllOnes(unsigned(hw::getBitWidth(get.getIndex().getType()))));
        for (Value element : get.getInput().getDefiningOp<hw::ArrayCreateOp>().getOperands())
          ask(element, mask);
      } else if (!all()) {
        return false;
      }
    }
    return true;
  };
  // Every block argument of bits at zero: an assignment's rest.
  auto zeros = [&](DenseMap<Value, APInt> &env) {
    for (auto arg : body->getArguments())
      if (hw::getBitWidth(arg.getType()) > 0)
        env[arg] = APInt::getZero(unsigned(hw::getBitWidth(arg.getType())));
  };
  // The bits [low, low + count) of `v` and `w` the same: at every assignment
  // of the inputs' bits they depend on (the others at zero: they do not
  // depend on them); halved where those are too many.
  std::function<bool(Value, Value, unsigned, unsigned, std::string &)> pieces =
      [&](Value v, Value w, unsigned low, unsigned count, std::string &why) -> bool {
    unsigned width = unsigned(hw::getBitWidth(v.getType()));
    APInt mask = APInt::getBitsSet(width, low, low + count);
    llvm::MapVector<Value, APInt> used;
    if (!demanded(v, mask, used) || !demanded(w, mask, used)) {
      why = "reads a value of no bits to enumerate";
      return false;
    }
    unsigned total = 0;
    for (auto &[a, m] : used)
      total += m.popcount();
    if (total > bits) {
      if (count == 1) {
        why = ("bit " + Twine(low) + " over " + Twine(total) + " bits of inputs").str();
        return false;
      }
      return pieces(v, w, low, count / 2, why) &&
             pieces(v, w, low + count / 2, count - count / 2, why);
    }
    for (uint64_t k = 0; k < (uint64_t(1) << total); ++k) {
      DenseMap<Value, APInt> env;
      zeros(env);
      unsigned at = 0;
      for (auto &[a, m] : used) {
        APInt val(m.getBitWidth(), 0);
        for (unsigned bit = 0; bit < m.getBitWidth(); ++bit)
          if (m[bit] && ((k >> at++) & 1))
            val.setBit(bit);
        env[a] = val;
      }
      DenseMap<Value, APInt> other = env;
      APInt r1, r2;
      if (!evaluate(v, env, r1) || !evaluate(w, other, r2)) {
        why = "an operation not evaluated";
        return false;
      }
      if (r1.extractBits(count, low) != r2.extractBits(count, low)) {
        llvm::raw_string_ostream os(why);
        os << "bits " << low << " to " << (low + count - 1) << ": " << r1.extractBits(count, low)
           << " against " << r2.extractBits(count, low) << " at";
        for (auto &[a, m] : used)
          os << " " << mod.getInputName(cast<BlockArgument>(a).getArgNumber()) << "=" << env[a];
        return false;
      }
    }
    return true;
  };
  DenseMap<std::pair<Value, Value>, bool> memo;
  unsigned equalDepth = 0;
  std::function<bool(Value, Value, std::string &)> equal = [&](Value v, Value w,
                                                               std::string &why) -> bool {
    if (v == w)
      return true;
    if (auto it = memo.find({v, w}); it != memo.end())
      return it->second;
    if (v.getType() != w.getType()) {
      why = "values of other types";
      return memo[{v, w}] = false;
    }
    auto *x = v.getDefiningOp(), *y = w.getDefiningOp();
    // (Down one shape to a depth: a chain of thousands of operations -- a
    // priority select over every lane -- is not walked on the stack.)
    if (x && y && x->getName() == y->getName() && x->getAttrDictionary() == y->getAttrDictionary() &&
        x->getResultTypes() == y->getResultTypes() && x->getNumOperands() == y->getNumOperands() &&
        x->getNumResults() == 1 && equalDepth < 2000) {
      std::string inner;
      bool all = true;
      ++equalDepth;
      for (unsigned i = 0; all && i < x->getNumOperands(); ++i)
        all = equal(x->getOperand(i), y->getOperand(i), inner);
      --equalDepth;
      if (all)
        return memo[{v, w}] = true;
    }
    llvm::MapVector<Value, APInt> used;
    usedBits(v, used);
    usedBits(w, used);
    for (Value a : {v, w})
      if (isa<BlockArgument>(a))
        used[a] = APInt::getAllOnes(hw::getBitWidth(a.getType()));
    unsigned total = 0;
    for (auto &[a, m] : used) {
      // (An array or a struct is its bits, as evaluate() reads it.)
      if (hw::getBitWidth(a.getType()) <= 0) {
        why = ("reads " + mod.getInputName(cast<BlockArgument>(a).getArgNumber()) +
               ", a value of no bits to enumerate (a clock)").str();
        return memo[{v, w}] = false;
      }
      total += m.popcount();
    }
    if (total > bits) {
      // A word of many inputs' bits whose fields each read few (a packed
      // array, each element a function of its own state): in pieces, each
      // enumerated over the bits it reads.
      std::string inner;
      if (isa<IntegerType>(v.getType()) && pieces(v, w, 0, hw::getBitWidth(v.getType()), inner)) {
        ++enumerated;
        return memo[{v, w}] = true;
      }
      why = ("not one value, over " + Twine(total) + " bits of inputs (more than " + Twine(bits) +
             " to enumerate)" + (inner.empty() ? "" : "; in pieces: " + inner))
                .str();
      return memo[{v, w}] = false;
    }
    ++enumerated;
    for (uint64_t k = 0; k < (uint64_t(1) << total); ++k) {
      DenseMap<Value, APInt> env;
      unsigned at = 0;
      for (auto &[a, m] : used) {
        APInt val(m.getBitWidth(), 0);
        for (unsigned bit = 0; bit < m.getBitWidth(); ++bit)
          if (m[bit] && ((k >> at++) & 1))
            val.setBit(bit);
        env[a] = val;
      }
      APInt r1, r2;
      if (!evaluate(v, env, r1) || !evaluate(w, env, r2)) {
        why = "an operation not evaluated";
        return memo[{v, w}] = false;
      }
      if (r1 != r2) {
        llvm::raw_string_ostream os(why);
        os << r1 << " against " << r2 << " at";
        for (auto &[a, m] : used)
          os << " " << mod.getInputName(cast<BlockArgument>(a).getArgNumber()) << "=" << env[a];
        return memo[{v, w}] = false;
      }
    }
    return memo[{v, w}] = true;
  };

  DenseSet<std::pair<Value, Value>> notReconciled;
  unsigned reconcileBudget = 0;
  std::function<bool(Value, Value, unsigned)> reconcile = [&](Value x, Value y, unsigned depth) -> bool {
    x = find(x);
    y = find(y);
    if (x == y)
      return true;
    if (x.getType() != y.getType() || agree(x, y) != 1 || depth > 300 || notReconciled.count({x, y}))
      return false;
    auto same = [&]() {
      // (A bounded effort an output pair: the walk is a search, and what it
      // does not show within it is refused as before.)
      if (reconcileBudget == 0)
        return false;
      --reconcileBudget;
      if (!prove(x, y, 1, 200000, nullptr, 24))
        return false;
      Value a = find(x), b = find(y);
      if (a != b) {
        standsFor[a] = b;
        stands.insert(b);
      }
      return true;
    };
    if (same())
      return true;
    auto *ox = x.getDefiningOp(), *oy = y.getDefiningOp();
    bool below = false;
    if (ox && oy && ox->getName() == oy->getName() && blasts(ox) && blasts(oy)) {
      if (isa<comb::AndOp, comb::OrOp, comb::XorOp>(ox)) {
        SmallVector<Value> left(oy->getOperands());
        for (Value a : ox->getOperands())
          for (auto it = left.begin(); it != left.end(); ++it)
            if (find(a) == find(*it) || agree(find(a), find(*it)) == 1) {
              below |= reconcile(a, *it, depth + 1);
              left.erase(it);
              break;
            }
      } else if (ox->getNumOperands() == oy->getNumOperands()) {
        for (unsigned i = 0; i < ox->getNumOperands(); ++i)
          below |= reconcile(ox->getOperand(i), oy->getOperand(i), depth + 1);
      }
    }
    if (below && same())
      return true;
    // Two of other shapes (an AND of a gate with "any bit of the mask"
    // against an OR of the mask's bits each ANDed with the gate): the
    // values under the one and under the other that agreed at the random
    // inputs are paired, operands first, each pair shown the same as
    // above; then the two over that cut.
    if (depth == 0) {
      auto under = [&](Value root, std::vector<std::pair<unsigned, Value>> &out) {
        DenseSet<Value> seen;
        SmallVector<Value> todo{root};
        while (!todo.empty() && out.size() < 4000) {
          Value z = find(todo.pop_back_val());
          auto *op = z.getDefiningOp();
          if (!op || !blasts(op) || !seen.insert(z).second)
            continue;
          unsigned at;
          std::pair<uint64_t, uint64_t> key;
          if (placed(z, at, key))
            out.push_back({at, z});
          for (Value o : op->getOperands())
            todo.push_back(o);
        }
        llvm::sort(out, [](auto &a, auto &b) { return a.first < b.first; });
      };
      std::vector<std::pair<unsigned, Value>> ux, uy;
      under(x, ux);
      under(y, uy);
      std::map<std::pair<uint64_t, uint64_t>, SmallVector<Value, 2>> byKey;
      for (auto &[at, z] : uy) {
        unsigned place_;
        std::pair<uint64_t, uint64_t> key;
        if (placed(z, place_, key))
          byKey[key].push_back(z);
      }
      bool paired = false;
      for (auto &[at, z] : ux) {
        unsigned place_;
        std::pair<uint64_t, uint64_t> key;
        if (z == x || !placed(z, place_, key))
          continue;
        auto it = byKey.find(key);
        if (it == byKey.end())
          continue;
        for (Value other : it->second)
          if (other != y && find(z) != find(other) && reconcile(z, other, 1)) {
            paired = true;
            break;
          }
      }
      if (paired && same())
        return true;
    }
    notReconciled.insert({x, y});
    return false;
  };
  SmallVector<std::string> loneStates;
  SmallVector<std::pair<unsigned, std::string>> again;
  unsigned shownAlone = 0;
  SmallVector<std::string> differ;
  for (auto [i, v] : llvm::enumerate(out->getOperands())) {
    StringRef name = mod.getOutputName(i);
    if (!name.starts_with("a:"))
      continue;
    std::string other = ("b:" + name.drop_front(2)).str();
    // (Of this module alone: below, with the other's.)
    if (!byName.count(other))
      continue;
    Value w = byName.lookup(other);
    ++compared;
    if (v == w || satSame.count(i))
      continue;
    if (auto it = satDiffer.find(i); it != satDiffer.end()) {
      differ.push_back((name.drop_front(2) + ": " + it->second).str());
      continue;
    }
    if (v.getType() != w.getType()) {
      differ.push_back((name.drop_front(2) + ": another type").str());
      continue;
    }
    // Where the two have one shape (one operation on operands each the
    // same), down to the operands that differ; where they part, enumerated:
    // every assignment of the bits of the inputs they read.
    std::string why, cex;
    if (prove(v, w, 2, 2000000, &cex))
      continue;
    // Not shown over the cuts found so far (each kind's members were held
    // against the values that stand for the kind, not against each other):
    // down the two together, where they have one shape -- one operation,
    // its operands paired by place, or for an AND, OR or XOR by what they
    // gave at the random inputs --, each pair of operands shown the same
    // first and then standing for one another, and the pair above again
    // over that cut.
    reconcileBudget = 3000;
    if (reconcile(v, w, 0))
      continue;
    if (!equal(v, w, why)) {
      std::string said =
          (name.drop_front(2) + ": " + (cex.empty() || why.find(" against ") != std::string::npos ? why : cex)).str();
      // (With a counterexample over the inputs: they differ.)
      if (alone || why.find(" against ") != std::string::npos)
        differ.push_back(said);
      else
        again.push_back({i, said});
    }
  }
  // A pair not shown the same among all the others: again alone, in a module
  // of the two and what they read. The search above is one over every value
  // of the two modules -- the values that stand for a kind, the proofs a
  // pair may take, the order -- and a pair it leaves may be shown where the
  // search is its own. What is assumed there is less (nothing that the other
  // outputs gave), so what it shows holds.
  for (auto &[i, said] : again) {
    StringRef name = mod.getOutputName(i);
    Value v = out->getOperand(i), w = byName.lookup(("b:" + name.drop_front(2)).str());
    OpBuilder b(top.getContext());
    b.setInsertionPointToEnd(top.getBody());
    SmallVector<hw::PortInfo> ports;
    for (auto [k, n] : llvm::enumerate(mod.getInputNames()))
      ports.push_back({{cast<StringAttr>(n), body->getArgument(k).getType(), hw::ModulePort::Direction::Input}});
    ports.push_back({{b.getStringAttr(name), v.getType(), hw::ModulePort::Direction::Output}});
    ports.push_back({{b.getStringAttr("b:" + name.drop_front(2)), w.getType(), hw::ModulePort::Direction::Output}});
    auto two = hw::HWModuleOp::create(b, top.getLoc(), b.getStringAttr("foldsim_equiv_alone"), ports);
    auto *tb = two.getBodyBlock();
    tb->getTerminator()->erase();
    IRMapping map;
    for (unsigned k = 0; k < body->getNumArguments(); ++k)
      map.map(body->getArgument(k), tb->getArgument(k));
    // (A memory under them comes with every port it has, and what those
    // read: a memory is what its writes make it. Left with its reads alone
    // it is one that nothing writes, whose reads the canonicalizer below
    // makes zero -- in both of the two, whatever each did with the data.)
    DenseSet<Operation *> cone;
    SmallVector<Operation *> todo;
    for (Value x : {v, w})
      if (auto *def = x.getDefiningOp())
        todo.push_back(def);
    while (!todo.empty()) {
      auto *def = todo.pop_back_val();
      if (!cone.insert(def).second)
        continue;
      for (Value o : def->getOperands())
        if (auto *under = o.getDefiningOp())
          todo.push_back(under);
      for (Value r : def->getResults())
        if (isa<seq::FirMemType>(r.getType()))
          for (auto *port : r.getUsers())
            todo.push_back(port);
    }
    OpBuilder ob = OpBuilder::atBlockEnd(tb);
    SmallVector<Operation *> cloned;
    for (auto &op : *body)
      if (cone.count(&op))
        cloned.push_back(ob.clone(op, map));
    for (auto *op : cloned)
      for (auto &use : op->getOpOperands())
        if (Value x = map.lookupOrNull(use.get()))
          use.set(x);
    hw::OutputOp::create(ob, top.getLoc(), ValueRange{map.lookupOrDefault(v), map.lookupOrDefault(w)});
    // (The two as their passes leave them with no other reader: a value that
    // kept another form for another output's sake takes the one form.)
    {
      OpPassManager pm(hw::HWModuleOp::getOperationName());
      if (failed(parsePassPipeline("canonicalize,foldsim-sort,cse,canonicalize,foldsim-sort,cse", pm)) ||
          failed(runPipeline(pm, two)))
        return signalPassFailure();
    }
    EquivPass one;
    one.alone = true;
    one.bits = bits.getValue();
    one.aloneMod = two;
    one.check(top);
    two.erase();
    if (getenv("FOLDSIM_EQUIV_DEBUG"))
      llvm::errs() << "foldsim-equiv: alone: " << name.drop_front(2).take_front(300) << ": "
                   << (one.aloneSame ? "the same" : "not shown") << "\n";
    if (one.aloneSame)
      ++shownAlone;
    else
      differ.push_back(said);
  }
  // A register of one module alone: unread where nothing compared reads
  // it (through the next values of such registers read), else it must be
  // a constant (above).
  DenseSet<Value> read;
  {
    llvm::SetVector<Value> args;
    for (auto [i, v] : llvm::enumerate(out->getOperands())) {
      StringRef name = mod.getOutputName(i);
      if (name.starts_with("a:") && byName.count(("b:" + name.drop_front(2)).str())) {
        support(v, args);
        support(byName.lookup(("b:" + name.drop_front(2)).str()), args);
      }
    }
    for (size_t k = 0; k < args.size(); ++k) {
      Value x = args[k];
      read.insert(x);
      auto arg = dyn_cast<BlockArgument>(x);
      if (!arg)
        continue;
      StringRef n = mod.getInputName(arg.getArgNumber());
      if (!n.consume_front("reg:"))
        continue;
      for (const char *side : {"a:next:", "b:next:"})
        if (Value nx = byName.lookup((side + n).str()))
          support(nx, args);
    }
  }
  for (auto [i, v] : llvm::enumerate(out->getOperands())) {
    StringRef name = mod.getOutputName(i);
    StringRef other = name.starts_with("a:") ? "b:" : "a:";
    if (byName.count((other + name.drop_front(2)).str()))
      continue;
    StringRef n = name.drop_front(2);
    if (n.consume_front("next:") || n.consume_front("reset:") || n.consume_front("resetvalue:") ||
        n.consume_front("start:")) {
      bool ok = false;
      for (auto [j, nm] : llvm::enumerate(mod.getInputNames()))
        if (cast<StringAttr>(nm).getValue() == ("reg:" + n).str())
          ok = constants.count(body->getArgument(j)) || !read.count(body->getArgument(j));
      if (ok)
        continue;
    }
    // A state of one module alone that something compared reads: no
    // difference by itself. It is an input of its own in what is compared,
    // which the other does not read: where every pair compared is shown the
    // same, at every value of it, nothing compared depends on it (the logic
    // that reads it gives what the other's gives without it), and what it
    // holds or is given changes nothing. Said only with another difference.
    if (name.drop_front(2).starts_with("next:") || name.drop_front(2).starts_with("reset:") ||
        name.drop_front(2).starts_with("resetvalue:") || name.drop_front(2).starts_with("start:") ||
        name.drop_front(2).starts_with("mem:")) {
      loneStates.push_back((name.drop_front(2) + ": in one module alone").str());
      continue;
    }
    differ.push_back((name.drop_front(2) + ": in one module alone").str());
  }
  if (!differ.empty())
    differ.append(loneStates.begin(), loneStates.end());
  if (alone) {
    aloneSame = differ.empty();
    return;
  }
  if (!differ.empty()) {
    // (`list`: every difference a line, for a caller that reads them all.)
    if (list || getenv("FOLDSIM_EQUIV_DEBUG"))
      for (auto &d : differ)
        llvm::errs() << "foldsim-equiv: differ: " << StringRef(d).take_front(getenv("FOLDSIM_EQUIV_DEBUG") ? 8000 : 400)
                     << "\n";
    auto diag = top.emitError("foldsim-equiv: the two modules differ: ");
    for (auto [k, d] : llvm::enumerate(differ)) {
      if (k == 8) {
        diag << "; ... (" << differ.size() - 8 << " more)";
        break;
      }
      diag << (k ? "; " : "") << d;
    }
    return signalPassFailure();
  }
  llvm::errs() << "foldsim-equiv: the same: " << compared << " values, " << proofs
               << " shown over cuts, " << enumerated << " enumerated, " << constants.size()
               << " registers of one module constant"
               << (satSame.empty() ? "" : ", " + std::to_string(satSame.size()) + " shown by the solver") << (shownAlone ? ", " + std::to_string(shownAlone) + " shown alone" : "")
               << (loneStates.empty() ? "" : ", " + std::to_string(loneStates.size()) + " next values or ports of states of one module alone, on which nothing compared depends")
               << "\n";
}

void EquivPass::runOnOperation() {
#ifndef FOLDSCOUT_ENABLE
  getOperation().emitError("foldsim-equiv is FoldScout's, which this foldsim is built without "
                           "(cmake -DFOLDSCOUT_ENABLE=ON)");
  return signalPassFailure();
#endif
  if (step == "build")
    build(getOperation());
  else if (step == "check")
    check(getOperation());
  else {
    getOperation().emitError("foldsim-equiv: step is build or check");
    signalPassFailure();
  }
}

} // namespace
