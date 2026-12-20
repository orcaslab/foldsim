//===- MemWriteFlag.cpp - a register that says an edge wrote a memory -----===//
//
// Part of the foldsim project, under the Apache License v2.0 with LLVM Exceptions.
// See https://llvm.org/LICENSE.txt for license information.
// SPDX-License-Identifier: Apache-2.0 WITH LLVM-exception
//
//===----------------------------------------------------------------------===//
//
// foldsim-mem-write-flag: a module whose memories have write ports gains a
// register that holds, after a rising edge, whether that edge wrote a memory,
// and an output of it (see Passes.td).
//
//===----------------------------------------------------------------------===//

#include "circt/Dialect/Comb/CombOps.h"
#include "circt/Dialect/HW/HWOps.h"
#include "circt/Dialect/Seq/SeqOps.h"
#include "foldsim/Passes.h"
#include "mlir/Pass/Pass.h"
#include "llvm/ADT/SmallVector.h"

namespace foldsim {
#define GEN_PASS_DEF_MEMWRITEFLAG
#include "foldsim/Passes.h.inc"
} // namespace foldsim

using namespace circt;
using namespace mlir;

namespace {

struct MemWriteFlagPass
    : public foldsim::impl::MemWriteFlagBase<MemWriteFlagPass> {
  using MemWriteFlagBase::MemWriteFlagBase;
  void runOnOperation() override {
    hw::HWModuleOp mod = getOperation();
    SmallVector<Operation *> ports;
    Value clock;
    bool oneClock = true, instances = false;
    for (Operation &op : *mod.getBodyBlock()) {
      Value c;
      // an instance may be a memory of its own (a FIRRTL_Memory generated
      // module, which arcilator turns into one) that no flag would cover
      if (isa<hw::InstanceOp>(op))
        instances = true;
      if (auto w = dyn_cast<seq::FirMemWriteOp>(op))
        c = w.getClk();
      else if (auto rw = dyn_cast<seq::FirMemReadWriteOp>(op))
        c = rw.getClk();
      else
        continue;
      if (clock && c != clock)
        oneClock = false;
      clock = c;
      ports.push_back(&op);
    }
    // Nothing to flag, ports on several clocks (an edge of one is not an edge
    // of the other), an instance, or the name taken: the module as it is.
    bool taken = llvm::any_of(mod.getOutputNames(), [&](Attribute n) {
      return cast<StringAttr>(n).getValue() == outputName;
    });
    if (ports.empty() || !oneClock || instances || taken) {
      markAllAnalysesPreserved();
      return;
    }
    OpBuilder b = OpBuilder::atBlockTerminator(mod.getBodyBlock());
    Location loc = mod.getLoc();
    Value one = hw::ConstantOp::create(b, loc, b.getI1Type(), 1);
    auto nonzero = [&](Value mask) -> Value {
      Value zero = hw::ConstantOp::create(b, loc, mask.getType(), 0);
      return comb::ICmpOp::create(b, loc, comb::ICmpPredicate::ne, mask, zero);
    };
    // A port writes when enabled (no enable: always), a read-write port in
    // write mode, with a mask not all zero (no mask: every bit).
    SmallVector<Value> writes;
    for (Operation *op : ports) {
      SmallVector<Value> terms;
      if (auto w = dyn_cast<seq::FirMemWriteOp>(op)) {
        if (w.getEnable())
          terms.push_back(w.getEnable());
        if (w.getMask())
          terms.push_back(nonzero(w.getMask()));
      } else {
        auto rw = cast<seq::FirMemReadWriteOp>(op);
        terms.push_back(rw.getMode());
        if (rw.getEnable())
          terms.push_back(rw.getEnable());
        if (rw.getMask())
          terms.push_back(nonzero(rw.getMask()));
      }
      if (terms.empty())
        writes.push_back(one);
      else if (terms.size() == 1)
        writes.push_back(terms[0]);
      else
        writes.push_back(comb::AndOp::create(b, loc, terms, true));
    }
    Value next = writes.size() == 1 ? writes[0]
                                    : comb::OrOp::create(b, loc, writes, true);
    Value flag = seq::FirRegOp::create(b, loc, next, clock,
                                       b.getStringAttr(outputName));
    mod.appendOutput(outputName, flag);
  }
};

} // namespace
