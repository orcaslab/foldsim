//===- ClockGates.cpp - gated clocks as enables on their source clock -----===//
//
// Part of the foldsim project, under the Apache License v2.0 with LLVM Exceptions.
// See https://llvm.org/LICENSE.txt for license information.
// SPDX-License-Identifier: Apache-2.0 WITH LLVM-exception
//
//===----------------------------------------------------------------------===//
//
// foldsim-clock-gates: a design's clock gates as enables of the state they
// clock. A folded or cycle-based simulator has one clock; a register on a
// gated clock is a register on that clock that takes its next value only in
// the cycles the gate is open (see Passes.td).
//
//===----------------------------------------------------------------------===//

#include "circt/Dialect/Comb/CombOps.h"
#include "circt/Dialect/HW/HWOps.h"
#include "circt/Dialect/LLHD/LLHDOps.h"
#include "circt/Dialect/Seq/SeqOps.h"
#include "circt/Dialect/Sim/SimOps.h"
#include "foldsim/Passes.h"
#include "mlir/IR/IRMapping.h"
#include "mlir/Pass/Pass.h"
#include "llvm/ADT/DenseMap.h"
#include "llvm/ADT/DenseSet.h"
#include "llvm/ADT/MapVector.h"
#include "llvm/ADT/STLExtras.h"
#include "llvm/ADT/SetVector.h"
#include "llvm/ADT/TypeSwitch.h"

namespace foldsim {
#define GEN_PASS_DEF_CLOCKGATES
#include "foldsim/Passes.h.inc"
} // namespace foldsim

using namespace mlir;
using namespace circt;

namespace {

/// Whether `v` is the clock `clock` as a bit: `seq.from_clock clock`.
static bool isClockBit(Value v, Value clock) {
  auto bit = v.getDefiningOp<seq::FromClockOp>();
  return bit && bit.getInput() == clock;
}

/// Whether `v` is `clock` low: `comb.xor (seq.from_clock clock), true`.
static bool isClockLow(Value v, Value clock) {
  auto x = v.getDefiningOp<comb::XorOp>();
  if (!x || x.getNumOperands() != 2 || !x.isBinaryNot())
    return false;
  return isClockBit(x.getOperand(0), clock);
}

/// Logic `isClockLow` and the copies below follow: combinational, no
/// regions, no state.
static bool isLogic(Operation *op) {
  if (op->getNumRegions() || isa<hw::InstanceOp>(op))
    return false;
  auto ns = op->getDialect() ? op->getDialect()->getNamespace() : "";
  return ns == "comb" || ns == "hw";
}

/// `v` as it is while `clock` is low: a copy of the logic of v that reads
/// `seq.from_clock clock`, with that bit 0. Values that do not read the clock
/// combinationally are themselves.
static Value whileLow(OpBuilder &b, Value v, Value clock,
                      DenseMap<Value, Value> &memo) {
  if (auto it = memo.find(v); it != memo.end())
    return it->second;
  memo[v] = v; // (a combinational loop reads itself unchanged)
  Operation *op = v.getDefiningOp();
  if (!op)
    return v;
  if (isClockBit(v, clock)) {
    Value zero = hw::ConstantOp::create(b, op->getLoc(), APInt(1, 0));
    return memo[v] = zero;
  }
  if (!isLogic(op))
    return v;
  IRMapping map;
  bool changed = false;
  for (Value operand : op->getOperands()) {
    Value low = whileLow(b, operand, clock, memo);
    changed |= low != operand;
    map.map(operand, low);
  }
  if (!changed)
    return v;
  Operation *copy = b.clone(*op, map);
  for (auto [old, fresh] : llvm::zip(op->getResults(), copy->getResults()))
    memo[old] = fresh;
  return memo[v];
}

/// A latch-based integrated clock gate as a `seq.clock_gate`, or null:
///   %g = seq.to_clock (comb.and (seq.from_clock %clk), (llhd.prb %latch))
/// where %latch is driven only by `llhd.assign %latch, %d if ~clk`: a latch
/// transparent while the clock is low. The gate's output follows the clock
/// in the cycles where the enable, %d as it is while the clock is low, held
/// at the rising edge; that is a `seq.clock_gate %clk, %d|clk=0`.
static seq::ClockGateOp gateOfLatch(seq::ToClockOp toClock) {
  auto both = toClock.getInput().getDefiningOp<comb::AndOp>();
  if (!both || both.getNumOperands() != 2)
    return {};
  for (unsigned i = 0; i < 2; ++i) {
    auto bit = both.getOperand(i).getDefiningOp<seq::FromClockOp>();
    auto probe = both.getOperand(1 - i).getDefiningOp<llhd::ProbeOp>();
    if (!bit || !probe)
      continue;
    Value clock = bit.getInput();
    auto latch = probe.getSignal().getDefiningOp<llhd::SignalOp>();
    if (!latch)
      continue;
    llhd::AssignOp drive;
    bool plain = true;
    for (Operation *user : latch->getUsers()) {
      if (isa<llhd::ProbeOp>(user))
        continue;
      auto assign = dyn_cast<llhd::AssignOp>(user);
      if (!assign || drive || assign.getSignal() != latch.getResult()) {
        plain = false;
        break;
      }
      drive = assign;
    }
    if (!plain || !drive || !drive.getEnable() ||
        !isClockLow(drive.getEnable(), clock))
      continue;
    OpBuilder b(toClock);
    DenseMap<Value, Value> memo;
    Value enable = whileLow(b, drive.getValue(), clock, memo);
    return seq::ClockGateOp::create(b, toClock.getLoc(), clock, enable);
  }
  return {};
}

/// Gates nothing uses, clock bits and logic nothing reads, and latches
/// nothing reads (signals only assigned), removed.
static void removeDead(ArrayRef<hw::HWModuleOp> modules) {
  for (auto m : modules) {
    auto *body = m.getBodyBlock();
    for (bool erased = true; erased;) {
      SmallVector<Operation *> dead;
      for (Operation &op : *body) {
        bool logic = isa_and_nonnull<comb::CombDialect>(op.getDialect());
        if ((logic ||
             isa<seq::ClockGateOp, seq::FromClockOp, llhd::ProbeOp>(op)) &&
            op.use_empty()) {
          dead.push_back(&op);
        } else if (auto latch = dyn_cast<llhd::SignalOp>(op)) {
          if (llvm::all_of(latch->getUsers(), [](Operation *u) {
                return isa<llhd::AssignOp>(u);
              })) {
            llvm::append_range(dead, latch->getUsers());
            dead.push_back(latch);
          }
        }
      }
      for (Operation *op : dead)
        op->erase();
      erased = !dead.empty();
    }
  }
}

struct ClockGatesPass : public foldsim::impl::ClockGatesBase<ClockGatesPass> {
  void runOnOperation() override;

private:
  /// The clock `gate` gates at its root (through gates of gates) and the
  /// enable of all of them, built before `at`.
  static std::pair<Value, Value> root(seq::ClockGateOp gate, OpBuilder &b);
  /// The users of `gate` but instances, on its root clock and enabled by its
  /// enable; instances are left for their module.
  LogicalResult sink(seq::ClockGateOp gate);
};

std::pair<Value, Value> ClockGatesPass::root(seq::ClockGateOp gate,
                                             OpBuilder &b) {
  Value clock = gate.getInput();
  Value enable = gate.getEnable();
  auto loc = gate.getLoc();
  if (Value test = gate.getTestEnable())
    enable = b.createOrFold<comb::OrOp>(loc, enable, test, true);
  while (auto inner = clock.getDefiningOp<seq::ClockGateOp>()) {
    Value e = inner.getEnable();
    if (Value test = inner.getTestEnable())
      e = b.createOrFold<comb::OrOp>(loc, e, test, true);
    enable = b.createOrFold<comb::AndOp>(loc, enable, e, true);
    clock = inner.getInput();
  }
  return {clock, enable};
}

LogicalResult ClockGatesPass::sink(seq::ClockGateOp gate) {
  OpBuilder b(gate);
  auto [clock, enable] = root(gate, b);
  auto loc = gate.getLoc();
  auto both = [&](Value a) -> Value {
    return a ? b.createOrFold<comb::AndOp>(loc, a, enable, true) : enable;
  };
  for (OpOperand &use :
       llvm::make_early_inc_range(gate.getOutput().getUses())) {
    Operation *user = use.getOwner();
    b.setInsertionPoint(user);
    bool ok =
        TypeSwitch<Operation *, bool>(user)
            .Case<seq::FirRegOp>([&](auto reg) {
              if (use.get() != reg.getClk() || reg.getNext() == use.get())
                return false;
              // Holds its value in the cycles the gate is closed; a
              // synchronous reset acts only at an edge it lets through, an
              // asynchronous one at any time.
              reg.getNextMutable().assign(comb::MuxOp::create(
                  b, loc, enable, reg.getNext(), reg.getResult()));
              if (reg.getReset() && !reg.getIsAsync())
                reg.getResetMutable().assign(both(reg.getReset()));
              reg.getClkMutable().assign(clock);
              return true;
            })
            .Case<seq::CompRegOp>([&](auto reg) {
              if (use.get() != reg.getClk() || reg.getInput() == use.get())
                return false;
              reg.getInputMutable().assign(comb::MuxOp::create(
                  b, loc, enable, reg.getInput(), reg.getResult()));
              if (reg.getReset())
                reg.getResetMutable().assign(both(reg.getReset()));
              reg.getClkMutable().assign(clock);
              return true;
            })
            .Case<seq::CompRegClockEnabledOp, seq::ShiftRegOp>([&](auto reg) {
              if (use.get() != reg.getClk())
                return false;
              reg.getClockEnableMutable().assign(both(reg.getClockEnable()));
              if (reg.getReset())
                reg.getResetMutable().assign(both(reg.getReset()));
              reg.getClkMutable().assign(clock);
              return true;
            })
            .Case<seq::FirMemReadOp>([&](auto port) {
              if (use.get() != port.getClk())
                return false;
              // A read of latency 0 is combinational: its clock times
              // nothing.
              auto memory =
                  port.getMemory().template getDefiningOp<seq::FirMemOp>();
              if (!memory || memory.getReadLatency() > 0)
                port.getEnableMutable().assign(both(port.getEnable()));
              port.getClkMutable().assign(clock);
              return true;
            })
            .Case<seq::FirMemWriteOp, seq::FirMemReadWriteOp>([&](auto port) {
              if (use.get() != port.getClk())
                return false;
              port.getEnableMutable().assign(both(port.getEnable()));
              port.getClkMutable().assign(clock);
              return true;
            })
            .Case<sim::DPICallOp>([&](auto call) {
              if (use.get() != call.getClock())
                return false;
              call.getEnableMutable().assign(both(call.getEnable()));
              call.getClockMutable().assign(clock);
              return true;
            })
            .Case<seq::ClockGateOp>([&](auto inner) {
              if (use.get() != inner.getInput())
                return false;
              inner.getEnableMutable().assign(both(inner.getEnable()));
              inner.getInputMutable().assign(clock);
              return true;
            })
            .Case<hw::InstanceOp>([&](auto) { return true; })
            .Default([](Operation *) { return false; });
    if (!ok) {
      auto d = user->emitError()
               << "a gated clock used by '" << user->getName()
               << "': only registers, memory ports, clocked calls, clock "
                  "gates and instances can be clocked by a clock gate";
      d.attachNote(gate.getLoc()) << "the clock gate";
      return failure();
    }
  }
  return success();
}

void ClockGatesPass::runOnOperation() {
  auto top = getOperation();
  SmallVector<hw::HWModuleOp> modules(top.getOps<hw::HWModuleOp>());
  DenseMap<StringAttr, hw::HWModuleOp> byName;
  for (auto m : modules)
    byName[m.getModuleNameAttr()] = m;

  // 1. Latch-based clock gates as seq.clock_gate.
  bool any = false;
  for (auto m : modules) {
    SmallVector<seq::ToClockOp> clocks(
        m.getBodyBlock()->getOps<seq::ToClockOp>());
    for (auto toClock : clocks)
      if (auto gate = gateOfLatch(toClock)) {
        // The gate's AND and the latch's read, unused now, go; the latch
        // too once nothing reads it (step 4).
        auto both = toClock.getInput().getDefiningOp();
        toClock.getResult().replaceAllUsesWith(gate.getOutput());
        toClock.erase();
        if (both->use_empty()) {
          SmallVector<Operation *> reads;
          for (Value o : both->getOperands())
            if (auto probe = o.getDefiningOp<llhd::ProbeOp>())
              reads.push_back(probe);
          both->erase();
          for (Operation *probe : reads)
            if (probe->use_empty())
              probe->erase();
        }
        any = true;
      }
    any |= !m.getBodyBlock()->getOps<seq::ClockGateOp>().empty();
  }
  if (!any)
    return markAllAnalysesPreserved();
  // (A recognized latch's own logic reads the clock as a bit: gone first, so
  // that gating a module's clock input below finds only the clock's users.)
  removeDead(modules);

  // 2. Modules, parents before children; each module's instances.
  DenseMap<Operation *, SmallVector<hw::InstanceOp>> sites;
  DenseMap<Operation *, SmallVector<Operation *>> children;
  for (auto m : modules)
    m.walk([&](hw::InstanceOp inst) {
      auto child = byName.lookup(inst.getModuleNameAttr().getAttr());
      if (!child)
        return;
      sites[child].push_back(inst);
      children[m].push_back(child);
    });
  SmallVector<hw::HWModuleOp> order;
  DenseSet<Operation *> seen;
  std::function<void(hw::HWModuleOp)> visit = [&](hw::HWModuleOp m) {
    if (!seen.insert(m).second)
      return;
    for (Operation *c : children[m])
      visit(cast<hw::HWModuleOp>(c));
    order.push_back(m);
  };
  for (auto m : modules)
    visit(m);
  std::reverse(order.begin(), order.end());

  // 3. Each module: a clock input that an instance feeds with a gated clock
  //    gets an enable input beside it (every other instance feeds it true)
  //    and is gated by it inside; then every gate of the module drives its
  //    root clock, its enable moved into what it clocks.
  OpBuilder b(&getContext());
  for (auto m : order) {
    auto *body = m.getBodyBlock();
    SmallVector<unsigned> gated;
    for (unsigned i = 0, e = m.getNumInputPorts(); i < e; ++i) {
      if (!isa<seq::ClockType>(body->getArgument(i).getType()))
        continue;
      if (llvm::any_of(sites[m], [&](hw::InstanceOp inst) {
            return inst.getOperand(i).getDefiningOp<seq::ClockGateOp>();
          }))
        gated.push_back(i);
    }
    if (!gated.empty()) {
      unsigned before = m.getNumInputPorts();
      for (unsigned i : gated) {
        auto arg = body->getArgument(i);
        auto en =
            m.appendInput(m.getInputName(i) + "_foldsim_enable", b.getI1Type())
                .second;
        b.setInsertionPointToStart(body);
        auto gate = seq::ClockGateOp::create(b, m.getLoc(), arg, en);
        arg.replaceAllUsesExcept(gate.getOutput(), gate);
      }
      for (auto &old : sites[m]) {
        OpBuilder ib(old);
        SmallVector<Value> operands(old.getOperands());
        for (unsigned i : gated) {
          Value enable;
          if (auto gate = operands[i].getDefiningOp<seq::ClockGateOp>()) {
            auto [clock, en] = root(gate, ib);
            operands[i] = clock;
            enable = en;
          } else {
            enable = hw::ConstantOp::create(ib, old.getLoc(), APInt(1, 1));
          }
          operands.push_back(enable);
        }
        assert(operands.size() == m.getNumInputPorts() &&
               operands.size() == before + gated.size());
        (void)before;
        auto fresh = hw::InstanceOp::create(
            ib, old.getLoc(), m, old.getInstanceNameAttr(), operands,
            old.getParametersAttr(), old.getInnerSymAttr());
        fresh->setDiscardableAttrs(old->getDiscardableAttrDictionary());
        old.replaceAllUsesWith(fresh.getResults());
        // The instance's site in its parent's list of children is the same
        // module; the fresh op takes the old one's place for later lookups.
        old.erase();
        old = fresh;
      }
    }
    SmallVector<seq::ClockGateOp> gates(body->getOps<seq::ClockGateOp>());
    for (auto gate : gates)
      if (failed(sink(gate)))
        return signalPassFailure();
  }

  // 4. Gates every user has left, and latches no one reads, removed.
  removeDead(modules);
}

} // namespace
