//===- WidenPorts.cpp - A port at the most bits of any value --------------===//
//
// Part of the foldsim project, under the Apache License v2.0 with LLVM Exceptions.
// See https://llvm.org/LICENSE.txt for license information.
// SPDX-License-Identifier: Apache-2.0 WITH LLVM-exception
//
//===----------------------------------------------------------------------===//
//
// `foldsim-widen-ports` (FoldScout): FoldScout builds one simulator from the
// design at the largest value of a parameter, and a port's bits there are
// the link's in the simulator. A port's width may fall as the parameter
// grows (a word address: fewer bits where a word holds more lanes), so that
// a smaller value has bits the largest design has no wire for. This pass
// gives each named port the bits named (the most of the values listed, which
// FoldScout reads off each value's design), along its whole link:
//
//   - through a netlist, a link is an instance's argument or result wired
//     straight to another instance's port, to the netlist's own port, or to
//     a constant: every port so connected is widened alike (the netlist's
//     own port carries it to the netlist's instances, and so on);
//   - a module with logic of its own reads of a widened input the low bits
//     it had (one extract, the input named in `foldsim.widened_inputs` with
//     those bits), and gives a widened output zero-extended; an instance
//     inside such a module is fed zero-extended and read by its low bits.
//
// The design at the largest value is the same, bit for bit: every producer
// gives zeros above its own bits and every reader reads its own bits only.
// foldsim-generalize-sizes then takes the base's read of a widened input as
// the input itself (the widest, zeros above each value's bits: its relation),
// and the checks hold the model against each value's design as for any port.
//
// A port of another type of bits (an array of words whose width follows the
// parameter, a struct) becomes the word of its bits, the value's word with
// zeros above as an integer port's: a cast in a netlist between such a port
// and a word is on the link, and gone once both sides are the word.
//
// Refused by name: a port of the design's root (the design's own interface
// would change), a port of no bits, and a link that passes through a
// netlist's wiring other than a straight connection or a cast.
//
// Prints `widen-ports: <module> <port> <bits> -> <bits>` for each port.
//
//===----------------------------------------------------------------------===//

#include "foldsim/Passes.h"
#include "circt/Dialect/Comb/CombOps.h"
#include "circt/Dialect/HW/HWOps.h"
#include "circt/Dialect/HW/HWTypes.h"
#include "circt/Dialect/Seq/SeqTypes.h"
#include "llvm/ADT/SmallPtrSet.h"
#include <functional>
#include "mlir/IR/Builders.h"
#include "llvm/ADT/DenseMap.h"
#include "llvm/ADT/StringMap.h"
#include "llvm/Support/raw_ostream.h"
#include <map>
#include <tuple>

namespace foldsim {
#define GEN_PASS_DEF_WIDENPORTS
#include "foldsim/Passes.h.inc"
} // namespace foldsim

using namespace mlir;
using namespace circt;

namespace {

struct WidenPortsPass : public foldsim::impl::WidenPortsBase<WidenPortsPass> {
  using WidenPortsBase::WidenPortsBase;
  void runOnOperation() override;
};

void WidenPortsPass::runOnOperation() {
  auto top = getOperation();
#ifndef FOLDSCOUT_ENABLE
  top.emitError("foldsim-widen-ports is FoldScout's, which this foldsim is built "
                "without (cmake -DFOLDSCOUT_ENABLE=ON)");
  return signalPassFailure();
#else
  llvm::StringMap<hw::HWModuleOp> mods;
  for (auto m : top.getOps<hw::HWModuleOp>())
    mods[m.getModuleName()] = m;
  llvm::StringMap<SmallVector<hw::InstanceOp>> users;
  top.walk([&](hw::InstanceOp inst) {
    users[inst.getReferencedModuleName()].push_back(inst);
  });
  auto isNetlist = [](hw::HWModuleOp m) { return m->hasAttr("foldsim.netlist"); };
  auto parentOf = [](Operation *op) { return cast<hw::HWModuleOp>(op->getParentOp()); };

  // A port: (module, output?, its number among the inputs or the outputs),
  // and the bits asked of it (more than its own).
  using Port = std::tuple<Operation *, bool, unsigned>;
  std::map<Port, unsigned> want;
  // The casts on the links, in netlists: gone once both sides are the word.
  llvm::SmallPtrSet<Operation *, 8> castOps;
  struct {
    llvm::SmallPtrSet<Operation *, 8> *set;
    void insert(hw::BitcastOp c) { set->insert(c.getOperation()); }
  } casts{&castOps};
  SmallVector<Port> work;
  bool failed = false;
  auto nameOf = [](hw::HWModuleOp m, bool out, unsigned i) {
    return (out ? m.getOutputName(i) : m.getInputName(i)).str();
  };
  auto refuse = [&](hw::HWModuleOp m, bool out, unsigned i, const Twine &why) {
    if (!failed)
      m.emitError("foldsim-widen-ports: port '")
          << nameOf(m, out, i) << "' of '" << m.getModuleName() << "': " << why;
    failed = true;
  };
  auto ask = [&](hw::HWModuleOp m, bool out, unsigned i, unsigned bits) {
    Type type = out ? m.getOutputTypes()[i] : m.getInputTypes()[i];
    int64_t had = isa<seq::ClockType>(type) ? -1 : hw::getBitWidth(type);
    if (had <= 0)
      return refuse(m, out, i, "not of bits (a clock, or a type of no known width)");
    if (bits <= unsigned(had))
      return;
    auto &now = want[{m.getOperation(), out, i}];
    if (bits <= now)
      return;
    now = bits;
    work.push_back({m.getOperation(), out, i});
  };

  for (auto &item : llvm::split(ports, ',')) {
    if (item.empty())
      continue;
    auto [mod, rest] = item.split(':');
    auto [port, text] = rest.rsplit('=');
    unsigned bits = 0;
    auto it = mods.find(mod);
    if (port.empty() || text.getAsInteger(10, bits) || it == mods.end()) {
      top.emitError("foldsim-widen-ports: not MODULE:PORT=BITS of a module here: ") << item;
      return signalPassFailure();
    }
    hw::HWModuleOp m = it->second;
    bool found = false;
    for (unsigned i = 0; i < m.getNumInputPorts(); ++i)
      if (m.getInputName(i) == port) {
        ask(m, false, i, bits);
        found = true;
      }
    for (unsigned i = 0; i < m.getNumOutputPorts(); ++i)
      if (m.getOutputName(i) == port) {
        ask(m, true, i, bits);
        found = true;
      }
    if (!found) {
      top.emitError("foldsim-widen-ports: '") << mod << "' has no port '" << port << "'";
      return signalPassFailure();
    }
  }

  // The width along each link. In a netlist `p`, what gives a value (its
  // source) and what takes it (each use) are on the value's link.
  while (!work.empty() && !failed) {
    auto [op, out, i] = work.pop_back_val();
    hw::HWModuleOp m = cast<hw::HWModuleOp>(op);
    unsigned bits = want[{op, out, i}];
    auto &insts = users[m.getModuleName()];
    if (insts.empty()) {
      refuse(m, out, i, "a port of the design's root has more bits at another value than at the "
                        "largest (the design's own interface: not supported)");
      break;
    }
    auto source = [&](Value v, hw::HWModuleOp p) {
      if (!isNetlist(p))
        return;
      // (The same bits under another type: the link goes on.)
      while (auto cast = v.getDefiningOp<hw::BitcastOp>()) {
        casts.insert(cast);
        v = cast.getInput();
      }
      if (auto arg = dyn_cast<BlockArgument>(v))
        return ask(p, false, arg.getArgNumber(), bits);
      auto *def = v.getDefiningOp();
      if (isa<hw::ConstantOp>(def))
        return;
      auto inst = dyn_cast<hw::InstanceOp>(def);
      auto callee = inst ? mods.find(inst.getReferencedModuleName()) : mods.end();
      if (callee == mods.end())
        return refuse(m, out, i, "its link passes through wiring in '" + p.getModuleName() +
                                     "' (not a straight connection: not supported)");
      ask(callee->second, true, cast<OpResult>(v).getResultNumber(), bits);
    };
    std::function<void(Value, hw::HWModuleOp)> sinks = [&](Value v, hw::HWModuleOp p) {
      if (!isNetlist(p))
        return;
      for (auto &use : v.getUses()) {
        auto *owner = use.getOwner();
        if (auto cast = dyn_cast<hw::BitcastOp>(owner)) {
          casts.insert(cast);
          sinks(cast.getResult(), p);
          continue;
        }
        if (isa<hw::OutputOp>(owner)) {
          ask(p, true, use.getOperandNumber(), bits);
          continue;
        }
        auto inst = dyn_cast<hw::InstanceOp>(owner);
        auto callee = inst ? mods.find(inst.getReferencedModuleName()) : mods.end();
        if (callee == mods.end())
          return refuse(m, out, i, "its link passes through wiring in '" + p.getModuleName() +
                                       "' (not a straight connection: not supported)");
        ask(callee->second, false, use.getOperandNumber(), bits);
      }
    };
    if (out) {
      if (isNetlist(m))
        source(m.getBodyBlock()->getTerminator()->getOperand(i), m);
      for (auto inst : insts)
        sinks(inst.getResult(i), parentOf(inst));
    } else {
      for (auto inst : insts)
        source(inst.getOperand(i), parentOf(inst));
      if (isNetlist(m))
        sinks(m.getBodyBlock()->getArgument(i), m);
    }
  }
  if (failed)
    return signalPassFailure();

  // Each module's ports at their bits. A module with logic reads the low
  // bits of an input and zero-extends an output.
  auto *ctx = &getContext();
  auto wide = [&](unsigned bits) { return IntegerType::get(ctx, bits); };
  auto bitsOf = [](Value v) { return unsigned(hw::getBitWidth(v.getType())); };
  // (What read `v` reads the low bits it had, under the type it had.)
  auto lowBits = [&](Value v, OpBuilder &b, Location loc) {
    SmallVector<OpOperand *> uses;
    for (auto &use : v.getUses())
      uses.push_back(&use);
    Type type = v.getType();
    unsigned had = bitsOf(v);
    return [=, &b]() mutable {
      if (uses.empty())
        return;
      Value low = comb::ExtractOp::create(b, loc, v, 0, had);
      if (!isa<IntegerType>(type))
        low = hw::BitcastOp::create(b, loc, type, low);
      for (auto *use : uses)
        use->set(low);
    };
  };
  auto zext = [&](Value v, unsigned bits, OpBuilder &b, Location loc) -> Value {
    unsigned had = bitsOf(v);
    if (auto c = v.getDefiningOp<hw::ConstantOp>())
      return hw::ConstantOp::create(b, loc, c.getValue().zext(bits));
    if (!isa<IntegerType>(v.getType()))
      v = hw::BitcastOp::create(b, loc, IntegerType::get(ctx, had), v);
    if (had == bits)
      return v;
    Value zeros = hw::ConstantOp::create(b, loc, APInt::getZero(bits - had));
    return comb::ConcatOp::create(b, loc, zeros, v);
  };
  std::map<Operation *, bool> touched;
  for (auto &[port, bits] : want)
    touched[std::get<0>(port)] = true;
  for (auto &[op, _] : touched) {
    hw::HWModuleOp m = cast<hw::HWModuleOp>(op);
    auto *body = m.getBodyBlock();
    auto *term = body->getTerminator();
    Location loc = m.getLoc();
    auto list = m.getPortList();
    SmallVector<Attribute> names;
    if (auto prior = m->getAttrOfType<ArrayAttr>("foldsim.widened_inputs"))
      names.append(prior.begin(), prior.end());
    unsigned argNo = 0, resultNo = 0;
    for (auto &p : list) {
      bool out = p.isOutput();
      unsigned i = out ? resultNo++ : argNo++;
      auto it = want.find({op, out, i});
      if (it == want.end())
        continue;
      unsigned had = unsigned(hw::getBitWidth(p.type)), bits = it->second;
      llvm::errs() << "widen-ports: " << m.getModuleName() << " " << p.name.getValue() << " "
                   << had << " -> " << bits << "\n";
      p.type = wide(bits);
      if (out) {
        if (!isNetlist(m)) {
          OpBuilder b(term);
          term->setOperand(i, zext(term->getOperand(i), bits, b, loc));
        }
        continue;
      }
      BlockArgument arg = body->getArgument(i);
      if (isNetlist(m)) {
        arg.setType(wide(bits));
        continue;
      }
      OpBuilder b(body, body->begin());
      auto read = lowBits(arg, b, loc);
      arg.setType(wide(bits));
      read();
      names.push_back(StringAttr::get(ctx, p.name.getValue() + "=" + Twine(had)));
    }
    SmallVector<hw::ModulePort> typed;
    for (auto &p : list)
      typed.push_back({p.name, p.type, p.dir});
    m.setHWModuleType(hw::ModuleType::get(ctx, typed));
    if (!names.empty() && !isNetlist(m))
      m->setAttr("foldsim.widened_inputs", ArrayAttr::get(ctx, names));
  }
  // Each instance's results at their bits (read by their low bits inside a
  // module with logic).
  for (auto &[port, bits] : want) {
    auto [op, out, i] = port;
    if (!out)
      continue;
    for (auto inst : users[cast<hw::HWModuleOp>(op).getModuleName()]) {
      Value r = inst.getResult(i);
      if (isNetlist(parentOf(inst))) {
        r.setType(wide(bits));
        continue;
      }
      OpBuilder b(inst->getBlock(), std::next(inst->getIterator()));
      auto read = lowBits(r, b, inst.getLoc());
      r.setType(wide(bits));
      read();
    }
  }
  // A cast on a link is now of the word to the word: its operand.
  for (auto *op : castOps) {
    auto word = cast<hw::BitcastOp>(op);
    Value in = word.getInput();
    while (auto before = in.getDefiningOp<hw::BitcastOp>())
      in = before.getInput();
    if (isa<IntegerType>(in.getType()) && !in.getDefiningOp<hw::ConstantOp>())
      word.getResult().replaceAllUsesWith(in);
  }
  for (auto *op : castOps)
    if (op->use_empty())
      op->erase();
  // What is still of fewer bits than the port that takes it: a constant, or
  // a value inside a module with logic, zero-extended.
  for (auto &[port, bits] : want) {
    auto [op, out, i] = port;
    hw::HWModuleOp m = cast<hw::HWModuleOp>(op);
    if (out) {
      auto *term = m.getBodyBlock()->getTerminator();
      Value v = term->getOperand(i);
      if (bitsOf(v) < bits || !isa<IntegerType>(v.getType())) {
        OpBuilder b(term);
        term->setOperand(i, zext(v, bits, b, m.getLoc()));
      }
      continue;
    }
    for (auto inst : users[m.getModuleName()]) {
      Value v = inst.getOperand(i);
      if (bitsOf(v) < bits || !isa<IntegerType>(v.getType())) {
        OpBuilder b(inst);
        inst.setOperand(i, zext(v, bits, b, inst.getLoc()));
      }
    }
  }
#endif
}

} // namespace
