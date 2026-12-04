//===- ShareAlternatives.cpp - one copy of what the alternatives do alike --===//
//
// Part of the foldsim project, under the Apache License v2.0 with LLVM Exceptions.
// See https://llvm.org/LICENSE.txt for license information.
// SPDX-License-Identifier: Apache-2.0 WITH LLVM-exception
//
//===----------------------------------------------------------------------===//
//
// foldsim-share-alternatives (FoldScout): the logic that the values of a
// run-time enable compute alike, built once. foldsim-union-alternatives puts
// the body of every value side by side in a united module and selects each
// output, register and instance input by the selected value; cse then makes
// one of what the bodies compute alike over what they share. A cone that
// reads one thing that differs -- the unit that one value has and the other
// has not, a buffer of another body -- stays two cones, the same operations
// over operands that are the same but for that one, and a select after them.
//
// This pass moves the select to where the bodies differ. For a select by
// the selected value (a mux whose condition is a function of the selector
// alone) of two results of the same operation,
//
//     mux(s, op(a1, .., an), op(b1, .., bn)) = op(mux(s, a1, b1), .., mux(s, an, bn))
//
// which holds of any operation without state for any s, and where ai is bi
// the operand is ai: the operation is built once, and the operands that
// differ are selected in turn, by the same rule. What ends the descent is an
// operand pair that is not the same operation (another operation, other
// bits, a register, an instance's result): a select, there.
//
// Bodies of other bits. Where one value's word has fewer bits (a tag of one
// bit less), the union reads it zero-extended, and so do the pairs here: a
// pair's two sides may be of different bits, each standing for its zero
// extension to the wider. A mux, AND, OR or XOR of zero-extended operands is
// the zero extension of the operation, so those merge across bits (built at
// the wider, over the operand pairs); anything else of different bits is a
// select of the two, zero-extended. A register's two next values -- the
// same hold or load by the same control in both bodies -- are then one
// load, and the select is where the two words are formed.
//
// Exact by the identities above, applied to pure operations only (the
// combinational dialect, casts and aggregate operations): nothing is said
// of what the two operands are, so nothing is to prove about the bodies.
// With the selector tied to a value the select folds and the operation
// reads that value's operands, as before the pass.
//
// Cost. The identity is applied only where it removes logic:
//   - a pair is merged only if every read of either operation is by the
//     select or by a merged pair at the same operand: both then die, and one
//     operation stands for two (an operation that something else reads would
//     stay, and the merged one be a third);
//   - and only if the selects it needs at its operands (each a LUT a pair of
//     bits) cost less than the operation saved and the select at its result.
//
// Defined on structure alone: the selector is the united module's input
// `foldscout_<param>`, or the result of the selector class
// `foldscout_sel_<param>` in the top.
//
//===----------------------------------------------------------------------===//

#include "foldsim/Passes.h"
#include "circt/Dialect/Comb/CombOps.h"
#include "circt/Dialect/HW/HWOps.h"
#include "circt/Dialect/HW/HWTypes.h"
#include "circt/Dialect/Seq/SeqOps.h"
#include "mlir/IR/ImplicitLocOpBuilder.h"
#include "mlir/Pass/Pass.h"
#include "llvm/ADT/DenseMap.h"
#include "llvm/ADT/DenseSet.h"
#include "llvm/Support/raw_ostream.h"
#include <map>
#include <tuple>

namespace foldsim {
#define GEN_PASS_DEF_SHAREALTERNATIVES
#include "foldsim/Passes.h.inc"
} // namespace foldsim

using namespace mlir;
using namespace circt;

namespace {

/// A select's condition and its two operands.
using Pair = std::tuple<void *, void *, void *>;
Pair pairOf(Value s, Value a, Value b) {
  return {s.getAsOpaquePointer(), a.getAsOpaquePointer(), b.getAsOpaquePointer()};
}

struct Sharer {
  Sharer(hw::HWModuleOp module, StringRef param) : module(module), param(param) {}
  hw::HWModuleOp module;
  StringRef param;

  /// The values that are functions of the selector alone.
  DenseSet<Value> statics;

  struct Node {
    /// The condition; the two sides as their reader has them (`oa`, `ob`: of
    /// one type) and without a zero extension (`a`, `b`: integers of
    /// different bits where one body's word is narrower).
    Value s, oa, ob, a, b;
    /// The same operation on both sides, without state.
    bool like = false;
    /// Merged: built once over its operands' selects.
    bool merged = false;
    /// The selects of it: muxes by s of a and b.
    SmallVector<Operation *, 1> roots;
    /// The pairs that read it, each at an operand.
    SmallVector<std::pair<unsigned, unsigned>, 2> parents;
    /// Its operand pairs that differ (the node of each).
    SmallVector<std::pair<unsigned, unsigned>, 4> children;
    /// What providing it costs beyond its two cones (cost rule above).
    double delta = 0;
    Value built;
  };
  std::vector<Node> nodes;
  std::map<Pair, unsigned> index;

  static unsigned bitsOf(Type type) {
    int64_t bits = hw::getBitWidth(type);
    return bits > 0 ? unsigned(bits) : 0;
  }
  /// LUTs of a select of `type` (a LUT6 two bits).
  static double selectCost(Type type) { return bitsOf(type) * 0.5; }
  /// LUTs of one operation, roughly as foldsim_cost counts them.
  static double opCost(Operation *op) {
    double w = bitsOf(op->getResult(0).getType());
    unsigned n = op->getNumOperands();
    if (isa<comb::MuxOp>(op))
      return w * 0.5;
    if (isa<comb::AndOp, comb::OrOp, comb::XorOp>(op))
      return n > 1 ? w * ((n + 3) / 5) : 0;
    if (isa<comb::AddOp, comb::SubOp>(op))
      return w * (n - 1);
    if (isa<comb::ICmpOp>(op))
      return bitsOf(op->getOperand(0).getType()) / 3.0 + 1;
    if (isa<comb::ShlOp, comb::ShrUOp, comb::ShrSOp>(op))
      return op->getOperand(1).getDefiningOp<hw::ConstantOp>() ? 0 : w * llvm::Log2_32_Ceil(unsigned(w) + 1) * 0.5;
    if (isa<comb::MulOp, comb::DivUOp, comb::DivSOp, comb::ModUOp, comb::ModSOp>(op))
      return w * w * 0.5;
    if (isa<comb::ParityOp>(op))
      return bitsOf(op->getOperand(0).getType()) / 5.0;
    if (isa<hw::ArrayGetOp>(op))
      return bitsOf(op->getOperand(0).getType()) * 0.5;
    if (isa<hw::ArrayInjectOp>(op))
      return w * 0.5;
    return 0;
  }
  /// An operation without state or effect, the same for the same operands.
  static bool pure(Operation *op) {
    if (op->getNumResults() != 1 || op->getNumRegions() != 0)
      return false;
    if (isa<hw::ConstantOp, hw::AggregateConstantOp>(op))
      return false;
    if (op->getName().getDialectNamespace() == "comb")
      return true;
    return isa<hw::BitcastOp, hw::ArrayGetOp, hw::ArrayCreateOp, hw::ArraySliceOp, hw::ArrayConcatOp,
               hw::ArrayInjectOp, hw::StructCreateOp, hw::StructExtractOp, hw::StructInjectOp>(op);
  }
  /// Whether `a` and `b` are results of the same operation (its name, types
  /// and attributes but for a name hint), on any operands of the same types.
  static bool sameOperation(Value a, Value b) {
    auto *x = a.getDefiningOp(), *y = b.getDefiningOp();
    if (!x || !y || x == y || x->getName() != y->getName() || !pure(x) || !pure(y))
      return false;
    if (x->getNumOperands() != y->getNumOperands())
      return false;
    if (a.getType() != b.getType()) {
      // (Of other bits: the operations that a zero extension of every
      // operand zero-extends.)
      if (!isa<IntegerType>(a.getType()) || !isa<IntegerType>(b.getType()) ||
          !isa<comb::MuxOp, comb::AndOp, comb::OrOp, comb::XorOp>(x))
        return false;
    } else {
      for (unsigned i = 0; i < x->getNumOperands(); ++i)
        if (x->getOperand(i).getType() != y->getOperand(i).getType())
          return false;
    }
    auto attrs = [](Operation *op) {
      NamedAttrList list(op->getAttrDictionary());
      list.erase("sv.namehint");
      return list.getDictionary(op->getContext());
    };
    return attrs(x) == attrs(y);
  }

  /// The selector: the input `foldscout_<param>`, the results of the
  /// selector class's instances; and what is computed of it alone.
  void findStatics() {
    std::string input = ("foldscout_" + param).str(), selector = ("foldscout_sel_" + param).str();
    SmallVector<Value> work;
    auto names = module.getInputNames();
    auto *body = module.getBodyBlock();
    for (unsigned i = 0; i < body->getNumArguments(); ++i)
      if (cast<StringAttr>(names[i]).getValue() == input)
        work.push_back(body->getArgument(i));
    for (auto inst : body->getOps<hw::InstanceOp>())
      if (inst.getModuleName() == selector)
        for (Value result : inst.getResults())
          work.push_back(result);
    for (Value v : work)
      statics.insert(v);
    while (!work.empty()) {
      Value v = work.pop_back_val();
      for (auto *user : v.getUsers()) {
        if (!pure(user) || statics.count(user->getResult(0)))
          continue;
        if (llvm::all_of(user->getOperands(), [&](Value o) {
              return statics.count(o) || o.getDefiningOp<hw::ConstantOp>();
            })) {
          statics.insert(user->getResult(0));
          work.push_back(user->getResult(0));
        }
      }
    }
  }

  /// `v` without the zeros concatenated above it.
  static Value peeled(Value v) {
    if (auto concat = v.getDefiningOp<comb::ConcatOp>(); concat && concat.getNumOperands() == 2)
      if (auto zeros = concat.getOperand(0).getDefiningOp<hw::ConstantOp>(); zeros && zeros.getValue().isZero())
        return concat.getOperand(1);
    return v;
  }
  /// `v` zero-extended to `type` (an integer of no fewer bits; else as it is).
  static Value extended(ImplicitLocOpBuilder &b, Value v, Type type) {
    if (v.getType() == type)
      return v;
    unsigned from = bitsOf(v.getType()), to = bitsOf(type);
    assert(isa<IntegerType>(type) && isa<IntegerType>(v.getType()) && from < to);
    return b.createOrFold<comb::ConcatOp>(hw::ConstantOp::create(b, APInt::getZero(to - from)).getResult(), v);
  }
  /// The type a pair is built at: the wider of its sides.
  static Type typeOf(const Node &n) {
    return bitsOf(n.a.getType()) >= bitsOf(n.b.getType()) ? n.a.getType() : n.b.getType();
  }
  /// LUTs of the select of a pair's two sides: a LUT6 two bits, of the bits
  /// that can differ (one side the other's low bits: the bits above them).
  static double selectCost(const Node &n) {
    for (bool second : {false, true}) {
      Value wide = second ? n.b : n.a, narrow = second ? n.a : n.b;
      if (auto extract = narrow.getDefiningOp<comb::ExtractOp>();
          extract && extract.getInput() == wide && extract.getLowBit() == 0)
        return (bitsOf(wide.getType()) - bitsOf(narrow.getType())) * 0.5;
    }
    return selectCost(typeOf(n));
  }

  /// The select of a pair whose one side is the other's low bits (a word a
  /// body holds in a register of the wider body's bits): the bits above
  /// them or zeros, over the low bits themselves. Null for any other pair.
  static Value lowSelect(ImplicitLocOpBuilder &b, const Node &n) {
    for (bool second : {false, true}) {
      Value wide = second ? n.b : n.a, narrow = second ? n.a : n.b;
      auto extract = narrow.getDefiningOp<comb::ExtractOp>();
      if (!extract || extract.getInput() != wide || extract.getLowBit() != 0)
        continue;
      unsigned low = bitsOf(narrow.getType()), above = bitsOf(wide.getType()) - low;
      Value top = b.createOrFold<comb::ExtractOp>(b.getIntegerType(above), wide, low);
      Value zeros = hw::ConstantOp::create(b, APInt::getZero(above));
      Value picked = second ? comb::MuxOp::create(b, n.s, zeros, top) : comb::MuxOp::create(b, n.s, top, zeros);
      return b.createOrFold<comb::ConcatOp>(picked, narrow);
    }
    return {};
  }

  unsigned node(Value s, Value a, Value b, bool &fresh) {
    auto [it, made] = index.try_emplace(pairOf(s, a, b), unsigned(nodes.size()));
    fresh = made;
    if (made) {
      Node n;
      n.s = s, n.oa = a, n.ob = b;
      n.a = isa<IntegerType>(a.getType()) ? peeled(a) : a;
      n.b = isa<IntegerType>(b.getType()) ? peeled(b) : b;
      // (Both extended from the same bits: two concatenations, as any two
      // of one operation.)
      if (n.a.getType() == n.b.getType())
        n.a = a, n.b = b;
      n.like = n.a != n.b && sameOperation(n.a, n.b);
      nodes.push_back(std::move(n));
    }
    return it->second;
  }

  /// Whether every read of node `id`'s two operations is by one of its
  /// selects or by a merged pair that reads it at that operand.
  bool covered(unsigned id) {
    Node &n = nodes[id];
    for (bool second : {false, true}) {
      Value x = second ? n.ob : n.oa;
      // (Read through its zero extension alone.)
      if (Value inner = second ? n.b : n.a; inner != x && !inner.hasOneUse())
        return false;
      for (auto &use : x.getUses()) {
        auto *user = use.getOwner();
        unsigned at = use.getOperandNumber();
        if (at == (second ? 2u : 1u) && llvm::is_contained(n.roots, user))
          continue;
        bool read = false;
        for (auto [parent, operand] : n.parents) {
          Node &p = nodes[parent];
          if (p.merged && operand == at && user == (second ? p.b : p.a).getDefiningOp()) {
            read = true;
            break;
          }
        }
        if (!read)
          return false;
      }
    }
    return true;
  }

  bool run() {
    findStatics();
    if (statics.empty())
      return false;
    // The selects by the selector, and the pairs under them.
    SmallVector<unsigned> work;
    for (auto mux : module.getBodyBlock()->getOps<comb::MuxOp>()) {
      Value s = mux.getCond();
      if (!statics.count(s) || mux.getTrueValue() == mux.getFalseValue())
        continue;
      bool fresh;
      unsigned id = node(s, mux.getTrueValue(), mux.getFalseValue(), fresh);
      nodes[id].roots.push_back(mux);
      if (fresh)
        work.push_back(id);
    }
    while (!work.empty()) {
      unsigned id = work.pop_back_val();
      if (!nodes[id].like)
        continue;
      auto *x = nodes[id].a.getDefiningOp(), *y = nodes[id].b.getDefiningOp();
      Value s = nodes[id].s;
      for (unsigned i = 0; i < x->getNumOperands(); ++i) {
        if (x->getOperand(i) == y->getOperand(i))
          continue;
        bool fresh;
        unsigned child = node(s, x->getOperand(i), y->getOperand(i), fresh);
        nodes[child].parents.push_back({id, i});
        nodes[id].children.push_back({i, child});
        if (fresh)
          work.push_back(child);
      }
    }
    // Merged: the same operation, read by its selects and merged pairs
    // alone. From all of them down to the most that hold.
    for (auto &n : nodes)
      n.merged = n.like;
    SmallVector<unsigned> check;
    for (unsigned id = 0; id < nodes.size(); ++id)
      if (nodes[id].merged)
        check.push_back(id);
    while (!check.empty()) {
      unsigned id = check.pop_back_val();
      if (!nodes[id].merged || covered(id))
        continue;
      nodes[id].merged = false;
      for (auto [operand, child] : nodes[id].children)
        check.push_back(child);
    }
    // What each costs (children first: the pairs are of logic, which has no
    // cycle), and those that cost more merged than selected left selected.
    SmallVector<unsigned> order;
    {
      std::vector<char> state(nodes.size(), 0);
      for (unsigned start = 0; start < nodes.size(); ++start) {
        if (state[start])
          continue;
        SmallVector<std::pair<unsigned, unsigned>> stack{{start, 0}};
        state[start] = 1;
        while (!stack.empty()) {
          auto &[id, next] = stack.back();
          if (next < nodes[id].children.size()) {
            unsigned child = nodes[id].children[next++].second;
            if (!state[child]) {
              state[child] = 1;
              stack.push_back({child, 0});
            }
            continue;
          }
          order.push_back(id);
          stack.pop_back();
        }
      }
    }
    for (unsigned id : order) {
      Node &n = nodes[id];
      double select = selectCost(n);
      n.delta = select;
      if (!n.merged)
        continue;
      double merged = -opCost((bitsOf(n.a.getType()) >= bitsOf(n.b.getType()) ? n.a : n.b).getDefiningOp());
      for (auto [operand, child] : n.children)
        merged += nodes[child].delta;
      if (merged < select)
        n.delta = merged;
      else
        n.merged = false;
    }
    // (A pair left selected leaves its operations read: the pairs under it
    // that they read are selected too.)
    for (unsigned id = 0; id < nodes.size(); ++id)
      if (nodes[id].like && !nodes[id].merged)
        for (auto [operand, child] : nodes[id].children)
          check.push_back(child);
    while (!check.empty()) {
      unsigned id = check.pop_back_val();
      if (!nodes[id].merged || covered(id))
        continue;
      nodes[id].merged = false;
      for (auto [operand, child] : nodes[id].children)
        check.push_back(child);
    }
    // Built, children first; then each select is its pair's operation.
    bool changed = false;
    std::map<Pair, Value> selects;
    for (unsigned id : order) {
      Node &n = nodes[id];
      if (!n.merged)
        continue;
      auto *x = n.a.getDefiningOp(), *y = n.b.getDefiningOp();
      ImplicitLocOpBuilder b(x->getLoc(), x);
      // (Sides of other bits: the operation at the wider, its operands
      // zero-extended to it -- a mux's condition is a bit on both.)
      Type type = typeOf(n);
      bool mixed = n.a.getType() != n.b.getType();
      SmallVector<Value> operands;
      for (unsigned i = 0; i < x->getNumOperands(); ++i) {
        Value p = x->getOperand(i), q = y->getOperand(i);
        Type want = !mixed || (isa<comb::MuxOp>(x) && i == 0)
                        ? (bitsOf(p.getType()) >= bitsOf(q.getType()) ? p.getType() : q.getType())
                        : type;
        if (p == q) {
          operands.push_back(extended(b, p, want));
          continue;
        }
        Node &child = nodes[index.at(pairOf(n.s, p, q))];
        if (child.merged && child.built) {
          operands.push_back(extended(b, child.built, want));
          continue;
        }
        Value &select = selects[pairOf(n.s, p, q)];
        if (!select) {
          Type wider = bitsOf(p.getType()) >= bitsOf(q.getType()) ? p.getType() : q.getType();
          if (Value low = lowSelect(b, child))
            select = extended(b, low, wider);
          else
            select = !child.roots.empty() ? child.roots.front()->getResult(0)
                                          : comb::MuxOp::create(b, n.s, extended(b, p, wider), extended(b, q, wider))
                                                .getResult();
        }
        operands.push_back(extended(b, select, want));
      }
      OperationState state(x->getLoc(), x->getName());
      state.addOperands(operands);
      state.addTypes(type);
      state.addAttributes(x->getAttrs());
      n.built = b.create(state)->getResult(0);
    }
    // (A select left that is of a word and its own low bits: the bits above.)
    for (auto &n : nodes) {
      if (n.merged || n.roots.empty())
        continue;
      ImplicitLocOpBuilder b(n.roots.front()->getLoc(), n.roots.front());
      Value low = lowSelect(b, n);
      if (!low)
        continue;
      for (auto *root : n.roots) {
        if (selects.count(pairOf(n.s, n.oa, n.ob)) && selects[pairOf(n.s, n.oa, n.ob)] == root->getResult(0))
          continue;
        root->getResult(0).replaceAllUsesWith(extended(b, low, root->getResult(0).getType()));
        changed = true;
      }
    }
    for (auto &n : nodes) {
      if (!n.merged || !n.built)
        continue;
      for (auto *root : n.roots) {
        ImplicitLocOpBuilder b(root->getLoc(), root);
        root->getResult(0).replaceAllUsesWith(extended(b, n.built, root->getResult(0).getType()));
        changed = true;
      }
    }
    return changed;
  }
};

struct ShareAlternativesPass : public foldsim::impl::ShareAlternativesBase<ShareAlternativesPass> {
  using ShareAlternativesBase::ShareAlternativesBase;
  void runOnOperation() override;
};

} // namespace

void ShareAlternativesPass::runOnOperation() {
  auto top = getOperation();
#ifndef FOLDSCOUT_ENABLE
  top.emitError("foldsim-share-alternatives is FoldScout's, which this foldsim is built "
                "without (cmake -DFOLDSCOUT_ENABLE=ON)");
  return signalPassFailure();
#endif
  if (param.empty()) {
    top.emitError("foldsim-share-alternatives: no parameter (param=<name>)");
    return signalPassFailure();
  }
  bool changed = false;
  for (auto module : top.getOps<hw::HWModuleOp>())
    changed |= Sharer(module, param).run();
  if (!changed)
    markAllAnalysesPreserved();
}
