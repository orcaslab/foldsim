//===- MergeBitSlices.cpp - bit-sliced logic back to word-level logic -----===//
//
// Part of the foldsim project, under the Apache License v2.0 with LLVM Exceptions.
// See https://llvm.org/LICENSE.txt for license information.
// SPDX-License-Identifier: Apache-2.0 WITH LLVM-exception
//
//===----------------------------------------------------------------------===//
//
// Consecutive operands of a concatenation that are each one bit (or slice) of
// one word-level operation become that operation on the concatenations of
// their operands: muxes with one condition, `concat(mux(c, a_i, b_i)) ->
// mux(c, concat(a_i), concat(b_i))`, and ands, ors or xors, an operand all of
// them share becoming a replicate. Only where the result has fewer
// concatenation operands in all, its new concatenations counted with what
// they fold into (consecutive extracts of one value are one, as the
// canonicalizer makes them). See Passes.td.
//
//===----------------------------------------------------------------------===//

#include "foldsim/Passes.h"
#include "circt/Dialect/Comb/CombOps.h"
#include "circt/Dialect/HW/HWOps.h"
#include "mlir/Pass/Pass.h"
#include "llvm/ADT/DenseSet.h"
#include "llvm/ADT/SmallVector.h"

namespace foldsim {
#define GEN_PASS_DEF_MERGEBITSLICES
#include "foldsim/Passes.h.inc"
} // namespace foldsim

using namespace mlir;
using namespace circt;

namespace {

/// The operation a run may merge: a mux, and, or or xor whose only use is
/// the concatenation (merging one used elsewhere would duplicate it).
Operation *mergeable(Value v) {
  Operation *op = v.getDefiningOp();
  if (!op || !op->hasOneUse() ||
      !isa<comb::MuxOp, comb::AndOp, comb::OrOp, comb::XorOp>(op))
    return nullptr;
  return op;
}

/// Whether b is the same word-level operation as a, on other bits: a mux on
/// the same condition, or the same and/or/xor with as many operands and the
/// same width.
bool sameOperation(Operation *a, Operation *b) {
  // (attributes other than twoState are names, which differ bit by bit)
  if (a->getName() != b->getName() || a->hasAttr("twoState") != b->hasAttr("twoState"))
    return false;
  if (auto m = dyn_cast<comb::MuxOp>(a))
    return m.getCond() == cast<comb::MuxOp>(b).getCond();
  return a->getNumOperands() == b->getNumOperands() &&
         a->getResult(0).getType() == b->getResult(0).getType();
}

/// Where the run of consecutive extracts of one value (most significant
/// first: their concatenation is one extract) that starts at vals[i] ends
/// (i + 1: none).
size_t sliceEnd(ArrayRef<Value> vals, size_t i) {
  auto first = vals[i].getDefiningOp<comb::ExtractOp>();
  size_t j = i + 1;
  if (!first)
    return j;
  unsigned low = first.getLowBit();
  for (; j < vals.size(); ++j) {
    auto e = vals[j].getDefiningOp<comb::ExtractOp>();
    if (!e || e.getInput() != first.getInput() ||
        e.getLowBit() + e.getType().getIntOrFloatBitWidth() != low)
      break;
    low = e.getLowBit();
  }
  return j;
}

bool allSame(ArrayRef<Value> vals) {
  return llvm::all_of(vals, [&](Value v) { return v == vals[0]; });
}

/// The operand lists of a run of operations: per operand position, the
/// values of the run's operations at it (for a mux, its arms; its condition
/// is common).
SmallVector<SmallVector<Value>> operandLists(ArrayRef<Operation *> run) {
  unsigned first = isa<comb::MuxOp>(run[0]) ? 1 : 0;
  SmallVector<SmallVector<Value>> lists(run[0]->getNumOperands() - first);
  for (Operation *op : run)
    for (unsigned i = first; i < op->getNumOperands(); ++i)
      lists[i - first].push_back(op->getOperand(i));
  return lists;
}

struct Merger {
  unsigned maxDepth;

  /// Where the run of one operation that starts at vals[i] ends (i + 1: no
  /// run).
  size_t runEnd(ArrayRef<Value> vals, size_t i) {
    Operation *a = mergeable(vals[i]);
    size_t j = i + 1;
    if (a)
      while (j < vals.size()) {
        Operation *b = mergeable(vals[j]);
        if (!b || !sameOperation(a, b))
          break;
        ++j;
      }
    return j;
  }

  /// The concatenation operands of vals once folded: (the operands of their
  /// own concatenation, the operands of the concatenations a merge makes
  /// below it).
  std::pair<unsigned, unsigned> cost(ArrayRef<Value> vals, unsigned depth) {
    if (vals.size() == 1 || allSame(vals) || sliceEnd(vals, 0) == vals.size())
      return {1, 0};
    unsigned top = 0, below = 0;
    for (size_t i = 0; i < vals.size();) {
      size_t j = runEnd(vals, i);
      unsigned c = j - i >= 2 && depth < maxDepth ? runCost(vals.slice(i, j - i), depth) : ~0u;
      if (c < j - i) {
        ++top;
        below += c - 1;
        i = j;
        continue;
      }
      // a slice (or one value): one operand
      ++top;
      i = sliceEnd(vals, i);
    }
    return {top, below};
  }

  /// A merged run's concatenation operands: its own (one) and those of the
  /// concatenations of its operand lists (none for a list of one value, a
  /// replicate, or a slice).
  unsigned runCost(ArrayRef<Value> vals, unsigned depth) {
    SmallVector<Operation *> run;
    for (Value v : vals)
      run.push_back(v.getDefiningOp());
    unsigned total = 1;
    for (auto &list : operandLists(run)) {
      if (allSame(list))
        continue;
      auto [top, below] = cost(list, depth + 1);
      total += (top > 1 ? top : 0) + below;
    }
    return total;
  }

  /// vals as one value: itself, a replicate, or a new concatenation (queued).
  Value join(OpBuilder &b, Location loc, ArrayRef<Value> vals,
             SmallVectorImpl<comb::ConcatOp> &queue) {
    if (vals.size() == 1)
      return vals[0];
    if (allSame(vals))
      return comb::ReplicateOp::create(b, loc, vals[0], vals.size());
    unsigned width = 0;
    for (Value v : vals)
      width += v.getType().getIntOrFloatBitWidth();
    auto c = comb::ConcatOp::create(b, loc, b.getIntegerType(width), vals);
    queue.push_back(c);
    return c;
  }

  /// One operation for a run of them: the same operation on the joined
  /// operand lists.
  Value merge(OpBuilder &b, Location loc, ArrayRef<Value> vals,
              SmallVectorImpl<comb::ConcatOp> &queue) {
    SmallVector<Operation *> run;
    for (Value v : vals)
      run.push_back(v.getDefiningOp());
    SmallVector<Value> operands;
    if (auto m = dyn_cast<comb::MuxOp>(run[0]))
      operands.push_back(m.getCond());
    for (auto &list : operandLists(run))
      operands.push_back(join(b, loc, list, queue));
    Type type = operands.back().getType();
    OperationState state(loc, run[0]->getName(), operands, {type});
    if (Attribute t = run[0]->getAttr("twoState"))
      state.addAttribute("twoState", t);
    return b.create(state)->getResult(0);
  }

  /// Rewrites concat's merged runs; false if it has none.
  bool rewrite(comb::ConcatOp concat, SmallVectorImpl<comb::ConcatOp> &queue) {
    SmallVector<Value> in(concat.getInputs().begin(), concat.getInputs().end());
    SmallVector<std::pair<size_t, size_t>> runs;
    for (size_t i = 0; i < in.size();) {
      size_t j = runEnd(in, i);
      if (j - i >= 2 && runCost(ArrayRef<Value>(in).slice(i, j - i), 0) < j - i) {
        runs.push_back({i, j});
        i = j;
      } else {
        ++i;
      }
    }
    if (runs.empty())
      return false;
    OpBuilder b(concat);
    Location loc = concat.getLoc();
    SmallVector<Value> out;
    SmallVector<Operation *> dead;
    size_t i = 0;
    for (auto [s, e] : runs) {
      out.append(in.begin() + i, in.begin() + s);
      out.push_back(merge(b, loc, ArrayRef<Value>(in).slice(s, e - s), queue));
      for (size_t k = s; k < e; ++k)
        dead.push_back(in[k].getDefiningOp());
      i = e;
    }
    out.append(in.begin() + i, in.end());
    Value result = out.size() == 1
                       ? out[0]
                       : comb::ConcatOp::create(b, loc, concat.getType(), out).getResult();
    if (out.size() > 1)
      queue.push_back(result.getDefiningOp<comb::ConcatOp>());
    concat.replaceAllUsesWith(result);
    concat.erase();
    for (Operation *op : dead)
      op->erase();
    return true;
  }
};

struct MergeBitSlicesPass
    : public foldsim::impl::MergeBitSlicesBase<MergeBitSlicesPass> {
  using MergeBitSlicesBase::MergeBitSlicesBase;

  void runOnOperation() override {
    Merger m{maxDepth};
    SmallVector<comb::ConcatOp> queue;
    getOperation().walk([&](comb::ConcatOp c) { queue.push_back(c); });
    // (a rewritten concatenation is erased: the queue holds each at most
    // once, and the ones a rewrite makes are pushed after it)
    for (size_t i = 0; i < queue.size(); ++i)
      m.rewrite(queue[i], queue);
  }
};
} // namespace
