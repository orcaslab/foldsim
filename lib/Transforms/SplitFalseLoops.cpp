//===- SplitFalseLoops.cpp - value loops that are no loops bit by bit -----===//
//
// Part of the foldsim project, under the Apache License v2.0 with LLVM Exceptions.
// See https://llvm.org/LICENSE.txt for license information.
// SPDX-License-Identifier: Apache-2.0 WITH LLVM-exception
//
//===----------------------------------------------------------------------===//
//
// foldsim-split-false-loops: a cycle of combinational values whose bits do
// not depend on themselves (an array whose element i+1 is computed from
// element i, packed in one vector) split into the parts each bit reads, so
// that a simulator ordering whole values (arcilator) can order them (see
// Passes.td).
//
//===----------------------------------------------------------------------===//

#include "circt/Dialect/Comb/CombOps.h"
#include "circt/Dialect/HW/HWOps.h"
#include "foldsim/Passes.h"
#include "mlir/Pass/Pass.h"
#include "llvm/ADT/DenseMap.h"
#include "llvm/ADT/DenseSet.h"
#include "llvm/ADT/STLExtras.h"
#include "llvm/ADT/SmallVector.h"

namespace foldsim {
#define GEN_PASS_DEF_SPLITFALSELOOPS
#include "foldsim/Passes.h.inc"
} // namespace foldsim

using namespace mlir;
using namespace circt;

namespace {

/// Combinational ops: an edge from each operand to the op. State, instances
/// and anything with regions or effects cut.
static bool isLogic(Operation *op) {
  if (op->getNumRegions() || isa<hw::InstanceOp>(op) ||
      op->hasTrait<OpTrait::IsTerminator>())
    return false;
  auto *dialect = op->getDialect();
  if (!dialect)
    return false;
  auto ns = dialect->getNamespace();
  return ns == "comb" || ns == "hw";
}

/// The ops of `body` that lie on a cycle of combinational values (Tarjan's
/// strongly connected components, iterative).
static DenseSet<Operation *> opsOnCycles(Block *body) {
  DenseMap<Operation *, unsigned> index, low;
  DenseSet<Operation *> onStack, cyclic;
  SmallVector<Operation *> stack;
  unsigned next = 0;
  struct Frame {
    Operation *op;
    SmallVector<Operation *> succs;
    unsigned i;
  };
  auto succsOf = [](Operation *op) {
    SmallVector<Operation *> s;
    for (Value r : op->getResults())
      for (Operation *u : r.getUsers())
        if (isLogic(u))
          s.push_back(u);
    return s;
  };
  for (Operation &root : *body) {
    if (!isLogic(&root) || index.count(&root))
      continue;
    SmallVector<Frame> frames;
    auto open = [&](Operation *op) {
      index[op] = low[op] = next++;
      stack.push_back(op);
      onStack.insert(op);
      frames.push_back({op, succsOf(op), 0});
    };
    open(&root);
    while (!frames.empty()) {
      auto &f = frames.back();
      if (f.i < f.succs.size()) {
        Operation *s = f.succs[f.i++];
        if (!index.count(s))
          open(s);
        else if (onStack.count(s))
          low[f.op] = std::min(low[f.op], index[s]);
        continue;
      }
      Operation *op = f.op;
      frames.pop_back();
      if (!frames.empty())
        low[frames.back().op] = std::min(low[frames.back().op], low[op]);
      if (low[op] != index[op])
        continue;
      SmallVector<Operation *> scc;
      Operation *w;
      do {
        w = stack.pop_back_val();
        onStack.erase(w);
        scc.push_back(w);
      } while (w != op);
      bool selfLoop = llvm::any_of(op->getResults(), [&](Value r) {
        return llvm::is_contained(r.getUsers(), op);
      });
      if (scc.size() > 1 || selfLoop)
        cyclic.insert(scc.begin(), scc.end());
    }
  }
  return cyclic;
}

/// Bits [lo, lo+width) of `v`, built before `at`: the value itself when it is
/// all of it, the part of a concatenation it falls in, else an extract.
static Value bitsOf(OpBuilder &b, Location loc, Value v, unsigned lo,
                    unsigned width) {
  if (lo == 0 && hw::getBitWidth(v.getType()) == (int64_t)width)
    return v;
  if (auto cat = v.getDefiningOp<comb::ConcatOp>()) {
    // Operands from the most significant; the parts the range covers.
    SmallVector<Value> parts;
    unsigned hi = lo + width, top = hw::getBitWidth(cat.getType());
    for (Value part : cat.getInputs()) {
      unsigned w = hw::getBitWidth(part.getType());
      unsigned partLo = top - w;
      unsigned from = std::max(lo, partLo), to = std::min(hi, top);
      if (from < to)
        parts.push_back(bitsOf(b, loc, part, from - partLo, to - from));
      top = partLo;
    }
    return parts.size() == 1
               ? parts[0]
               : comb::ConcatOp::create(b, loc, parts).getResult();
  }
  if (auto inner = v.getDefiningOp<comb::ExtractOp>())
    return bitsOf(b, loc, inner.getInput(), inner.getLowBit() + lo, width);
  return comb::ExtractOp::create(b, loc, v, lo, width);
}

/// `extract` of an op it can be pushed through, as the op of its operands'
/// bits; null if it cannot.
static Value pushExtract(comb::ExtractOp extract) {
  Operation *op = extract.getInput().getDefiningOp();
  if (!op)
    return {};
  unsigned lo = extract.getLowBit();
  unsigned width = hw::getBitWidth(extract.getType());
  OpBuilder b(extract);
  auto loc = extract.getLoc();
  auto bits = [&](Value v) { return bitsOf(b, loc, v, lo, width); };
  if (isa<comb::ConcatOp, comb::ExtractOp>(op))
    return bitsOf(b, loc, extract.getInput(), lo, width);
  if (auto mux = dyn_cast<comb::MuxOp>(op))
    return comb::MuxOp::create(b, loc, mux.getCond(), bits(mux.getTrueValue()),
                               bits(mux.getFalseValue()), mux.getTwoState());
  if (isa<comb::AndOp, comb::OrOp, comb::XorOp>(op)) {
    SmallVector<Value> operands;
    for (Value o : op->getOperands())
      operands.push_back(bits(o));
    OperationState state(loc, op->getName());
    state.addOperands(operands);
    state.addTypes(extract.getType());
    state.addAttributes(op->getAttrs());
    return b.create(state)->getResult(0);
  }
  // The low bits of a sum, a difference or a product are those of the low
  // bits of its operands.
  if (lo == 0 && isa<comb::AddOp, comb::SubOp, comb::MulOp>(op)) {
    SmallVector<Value> operands;
    for (Value o : op->getOperands())
      operands.push_back(bits(o));
    OperationState state(loc, op->getName());
    state.addOperands(operands);
    state.addTypes(extract.getType());
    state.addAttributes(op->getAttrs());
    return b.create(state)->getResult(0);
  }
  if (auto rep = dyn_cast<comb::ReplicateOp>(op)) {
    unsigned w = hw::getBitWidth(rep.getInput().getType());
    if (w && lo / w == (lo + width - 1) / w)
      return bitsOf(b, loc, rep.getInput(), lo % w, width);
  }
  return {};
}

struct SplitFalseLoopsPass
    : public foldsim::impl::SplitFalseLoopsBase<SplitFalseLoopsPass> {
  using SplitFalseLoopsBase::SplitFalseLoopsBase;
  void runOnOperation() override {
    auto *body = getOperation().getBodyBlock();
    bool any = false;
    // Each round pushes the extracts on a cycle one op further toward the
    // bits they read; a cycle left when none moves is a loop bit by bit.
    for (unsigned round = 0; round < maxRounds; ++round) {
      auto cyclic = opsOnCycles(body);
      if (cyclic.empty())
        break;
      // In the block's order, not the set's (its order is the ops' addresses):
      // the ops a push creates and their order in the output depend on it.
      SmallVector<comb::ExtractOp> extracts;
      for (Operation &op : *body)
        if (cyclic.count(&op))
          if (auto e = dyn_cast<comb::ExtractOp>(&op))
            if (Operation *d = e.getInput().getDefiningOp(); d && cyclic.count(d))
              extracts.push_back(e);
      bool changed = false;
      for (auto e : extracts)
        if (Value v = pushExtract(e)) {
          e.getResult().replaceAllUsesWith(v);
          e.erase();
          changed = true;
        }
      if (!changed)
        break;
      any = true;
      // Logic nothing reads any more, removed so the next round does not
      // see the old cycle through it.
      bool erased = true;
      while (erased) {
        erased = false;
        for (Operation &op : llvm::make_early_inc_range(llvm::reverse(*body)))
          if (isLogic(&op) && op.use_empty() && isMemoryEffectFree(&op)) {
            op.erase();
            erased = true;
          }
      }
    }
    if (!any)
      markAllAnalysesPreserved();
  }
};

} // namespace
