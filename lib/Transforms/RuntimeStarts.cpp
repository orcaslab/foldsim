// FOLDSCOUT_MULTISCHED (a schedule a group of run-time keys) takes groups of
// a producer's outputs across a reader's instances (the second half of this
// file); without it the file is the first half, the one-schedule FoldScout's.
#ifndef FOLDSCOUT_MULTISCHED
//===- RuntimeStarts.cpp - First values that follow a run-time key --------===//
//
// Part of the foldsim project, under the Apache License v2.0 with LLVM Exceptions.
// See https://llvm.org/LICENSE.txt for license information.
// SPDX-License-Identifier: Apache-2.0 WITH LLVM-exception
//
//===----------------------------------------------------------------------===//
//
// FoldScout, a first step of foldsim-fold-static (`keyedStartOutputs`). An
// early output is written into its link at its producer's state pass for the
// next frame, and the link starts at 0: an early output whose first value is
// not 0 is written XOR that value and read XORed back (zeroStartOutputs).
// With run-time inputs the first value may follow the key -- a flag of the
// registers' first state gated by a run-time constant, the logic of one
// value's elaboration selected at that value -- and then no one constant
// masks it: the fold wrote such an output late, in its own frame, and a
// reader that feeds the producer back within the frame at one value gave
// the producer a ready pass at every value (a frame no value's own design
// has).
//
// Here such an output keeps its place. Its first value is a function s of
// the model's run-time inputs alone (its cone at the registers' first state:
// preset, else 0). The producer writes the output XOR s; each model that
// reads it is given the run-time inputs s reads (new inputs listed on the
// same ports with the same tables, tied in the netlist to the producer's
// constants; an input of its own with the same table is taken instead) and
// XORs s back at its input. The link then starts at 0 at every key and the
// reader sees the target's value in every frame: exact by construction, as
// the one-constant mask is.
//
// Defined on structure only. Left as it was (written late, as before): an
// output whose cone reads an input that is no listed run-time input, a
// memory or an instance; one not of an integer type; one read by the
// environment or through wiring other than straight connections (through
// netlists' own ports); one whose reader's input is fed by anything else in
// another instance.
//
//===----------------------------------------------------------------------===//

#include "RuntimeStarts.h"
#include "circt/Dialect/Comb/CombOps.h"
#include "circt/Dialect/HW/HWOps.h"
#include "circt/Dialect/Seq/SeqOps.h"
#include "mlir/IR/Builders.h"
#include "mlir/Interfaces/SideEffectInterfaces.h"
#include "llvm/ADT/DenseMap.h"
#include "llvm/ADT/DenseSet.h"
#include "llvm/ADT/MapVector.h"
#include "llvm/ADT/StringMap.h"
#include "llvm/Support/raw_ostream.h"
#include <map>
#include <optional>

using namespace mlir;
using namespace circt;

namespace {

/// A listed run-time input of a model: its port, its table as written (the
/// entry after `<input>=`), and the value at each key.
struct Listed {
  std::string port, spec;
  SmallVector<std::pair<uint64_t, APInt>> table;
};

/// The value of `root` with the values given (the registers at their first
/// state: preset, else 0); none if it reads anything else that is no
/// constant (an input not given, a memory, an instance).
Attribute firstValue(Value root, DenseMap<Value, Attribute> &values) {
  SmallVector<std::pair<Value, bool>> stack{{root, false}};
  while (!stack.empty()) {
    auto [value, expanded] = stack.pop_back_val();
    if (values.count(value))
      continue;
    auto *op = value.getDefiningOp();
    if (auto reg = dyn_cast_or_null<seq::FirRegOp>(op)) {
      auto type = dyn_cast<IntegerType>(reg.getType());
      if (!type)
        return {};
      APInt init = APInt::getZero(type.getWidth());
      if (auto preset = reg.getPresetAttr())
        init = preset.getValue();
      values[value] = IntegerAttr::get(type, init);
      continue;
    }
    if (!op || op->getNumRegions() || !isMemoryEffectFree(op) ||
        isa<seq::CompRegOp, seq::FirMemReadOp, hw::InstanceOp>(op))
      return {};
    if (!expanded) {
      stack.push_back({value, true});
      for (auto operand : op->getOperands())
        if (!values.count(operand))
          stack.push_back({operand, false});
      continue;
    }
    SmallVector<Attribute> operands;
    for (auto operand : op->getOperands()) {
      auto attr = values.lookup(operand);
      if (!attr)
        return {};
      operands.push_back(attr);
    }
    auto *clone = op->clone();
    SmallVector<OpFoldResult> results;
    bool folded = succeeded(clone->fold(operands, results)) &&
                  results.size() == op->getNumResults();
    SmallVector<Attribute> attrs;
    if (folded)
      for (auto result : results) {
        Attribute attr;
        if (auto a = dyn_cast<Attribute>(result))
          attr = a;
        else if (auto v = dyn_cast<Value>(result))
          for (auto [k, operand] : llvm::enumerate(clone->getOperands()))
            if (operand == v)
              attr = operands[k];
        if (!isa_and_nonnull<IntegerAttr>(attr)) {
          folded = false;
          break;
        }
        attrs.push_back(attr);
      }
    clone->destroy();
    if (!folded)
      return {};
    for (auto [r, attr] : llvm::enumerate(attrs))
      values[op->getResult(r)] = attr;
  }
  return values.lookup(root);
}

/// `root` at the registers' first state, built at `b`: its cone cloned, each
/// register its first value, each input as `map` gives it.
Value cloneFirst(OpBuilder &b, Value root, DenseMap<Value, Value> &map) {
  SmallVector<std::pair<Value, bool>> stack{{root, false}};
  while (!stack.empty()) {
    auto [value, expanded] = stack.pop_back_val();
    if (map.count(value))
      continue;
    auto *op = value.getDefiningOp();
    assert(op && "an input of the cone not mapped");
    if (auto reg = dyn_cast<seq::FirRegOp>(op)) {
      auto type = cast<IntegerType>(reg.getType());
      APInt init = APInt::getZero(type.getWidth());
      if (auto preset = reg.getPresetAttr())
        init = preset.getValue();
      map[value] = hw::ConstantOp::create(b, op->getLoc(), init);
      continue;
    }
    if (!expanded) {
      stack.push_back({value, true});
      for (auto operand : op->getOperands())
        if (!map.count(operand))
          stack.push_back({operand, false});
      continue;
    }
    auto *clone = op->clone();
    for (auto [k, operand] : llvm::enumerate(op->getOperands()))
      clone->setOperand(k, map.lookup(operand));
    // (A name is the target's: the clone is none of its values.)
    clone->removeAttr("sv.namehint");
    b.insert(clone);
    for (auto [old, fresh] : llvm::zip(op->getResults(), clone->getResults()))
      map[old] = fresh;
  }
  return map.lookup(root);
}

} // namespace

unsigned foldsim::keyedStartOutputs(ModuleOp top, ArrayRef<std::string> specs) {
  auto *ctx = top.getContext();
  llvm::StringMap<hw::HWModuleOp> modules;
  llvm::StringMap<SmallVector<hw::InstanceOp>> instancesOf;
  DenseSet<Operation *> netlists;
  for (auto module : top.getOps<hw::HWModuleOp>()) {
    modules[module.getModuleName()] = module;
    module.walk([&](hw::InstanceOp instance) {
      instancesOf[instance.getModuleName()].push_back(instance);
      netlists.insert(module.getOperation());
    });
  }
  auto moduleOf = [&](hw::InstanceOp instance) {
    return modules.lookup(instance.getModuleName());
  };
  auto listedOf = [&](hw::HWModuleOp model, llvm::StringMap<Listed> &listed,
                      llvm::StringSet<> &unlisted) {
    // The model's own entries (<input>[=<port>][@<key>=<value>/...]) and the
    // option's (<model>:<input>...); the port, where not given, the fold's
    // default.
    SmallVector<std::string> entries;
    if (auto own = model->getAttrOfType<ArrayAttr>("foldsim.runtime_inputs"))
      for (auto entry : own.getAsValueRange<StringAttr>())
        entries.push_back(entry.str());
    for (auto &spec : specs)
      if (auto [name, entry] = StringRef(spec).split(':'); name == model.getModuleName())
        entries.push_back(entry.str());
    for (auto &entry : entries) {
      auto [head, table] = StringRef(entry).split('@');
      auto [name, given] = head.split('=');
      if (table.empty()) {
        unlisted.insert(name);
        continue;
      }
      Listed l;
      l.port = given.empty() ? (model.getModuleName() + "_" + name).str() : given.str();
      l.spec = l.port + "@" + table.str();
      bool ok = true;
      SmallVector<StringRef> rows;
      table.split(rows, '/');
      for (auto row : rows) {
        auto [k, v] = row.split('=');
        uint64_t key = 0;
        APInt value;
        if (k.getAsInteger(10, key) || v.getAsInteger(0, value)) {
          ok = false;
          break;
        }
        l.table.push_back({key, value});
      }
      if (ok)
        listed[name] = std::move(l);
      else
        unlisted.insert(name);
    }
  };

  /// An output to rewrite: the producer's output, the run-time inputs its
  /// first value reads (argument indices), and its readers (model, input).
  struct Plan {
    hw::HWModuleOp producer;
    unsigned output;
    SmallVector<unsigned> reads;
    SmallVector<std::pair<hw::HWModuleOp, unsigned>> readers;
  };
  SmallVector<Plan> plans;
  DenseSet<std::pair<Operation *, unsigned>> taken;

  for (auto producer : top.getOps<hw::HWModuleOp>()) {
    if (netlists.count(producer.getOperation()) ||
        instancesOf.lookup(producer.getModuleName()).empty())
      continue;
    llvm::StringMap<Listed> listed;
    llvm::StringSet<> unlisted;
    listedOf(producer, listed, unlisted);
    if (listed.empty())
      continue;
    auto *body = producer.getBodyBlock();
    auto *output = body->getTerminator();
    auto &instances = instancesOf[producer.getModuleName()];
    for (unsigned o = 0; o < output->getNumOperands(); ++o) {
      Value value = output->getOperand(o);
      auto type = dyn_cast<IntegerType>(value.getType());
      if (!type || type.getWidth() == 0)
        continue;
      // Its cone: registers, constants and logic over listed run-time
      // inputs alone.
      SmallVector<unsigned> reads;
      bool ok = true;
      {
        DenseSet<Value> seen;
        SmallVector<Value> stack{value};
        while (!stack.empty() && ok) {
          Value v = stack.pop_back_val();
          if (!seen.insert(v).second)
            continue;
          if (auto arg = dyn_cast<BlockArgument>(v)) {
            StringRef name = producer.getInputName(arg.getArgNumber());
            if (!listed.count(name) || !isa<IntegerType>(arg.getType()))
              ok = false;
            else
              reads.push_back(arg.getArgNumber());
            continue;
          }
          auto *op = v.getDefiningOp();
          if (auto reg = dyn_cast<seq::FirRegOp>(op)) {
            ok &= isa<IntegerType>(reg.getType());
            continue;
          }
          if (op->getNumRegions() || !isMemoryEffectFree(op) ||
              isa<seq::CompRegOp, seq::FirMemReadOp, hw::InstanceOp>(op)) {
            ok = false;
            break;
          }
          for (auto operand : op->getOperands())
            stack.push_back(operand);
        }
      }
      if (!ok || reads.empty())
        continue;
      llvm::sort(reads);
      // Its first value at every combination of its ports' keys (the
      // tables of a port on the same keys): the same at all, the fold's own
      // mask serves.
      std::map<std::string, SmallVector<uint64_t>> ports;
      for (unsigned i : reads) {
        auto &l = listed[producer.getInputName(i)];
        SmallVector<uint64_t> keys;
        for (auto &[k, v] : l.table)
          keys.push_back(k);
        auto [it, fresh] = ports.try_emplace(l.port, keys);
        ok &= fresh || it->second == keys;
      }
      uint64_t rows = 1;
      for (auto &[port, keys] : ports)
        rows = std::min<uint64_t>(rows * keys.size(), 1u << 20);
      if (!ok || rows > 4096)
        continue;
      std::optional<APInt> first;
      bool differs = false;
      for (uint64_t row = 0; row < rows && ok; ++row) {
        DenseMap<Value, Attribute> values;
        for (unsigned i : reads) {
          auto &l = listed[producer.getInputName(i)];
          uint64_t at = row;
          for (auto &[port, keys] : ports) {
            if (port == l.port)
              break;
            at /= keys.size();
          }
          auto argType = cast<IntegerType>(body->getArgument(i).getType());
          values[body->getArgument(i)] = IntegerAttr::get(
              argType, l.table[at % l.table.size()].second.zextOrTrunc(argType.getWidth()));
        }
        auto attr = dyn_cast_or_null<IntegerAttr>(firstValue(value, values));
        if (!attr) {
          ok = false;
          break;
        }
        differs |= first && *first != attr.getValue();
        first = attr.getValue();
      }
      if (!ok || !differs)
        continue;
      // The constants the netlist ties the inputs to: one in every instance.
      for (unsigned i : reads) {
        std::optional<APInt> tied;
        for (auto instance : instances) {
          auto constant = instance.getOperand(i).getDefiningOp<hw::ConstantOp>();
          ok &= constant && (!tied || *tied == constant.getValue());
          if (constant)
            tied = constant.getValue();
        }
      }
      if (!ok)
        continue;
      // Its readers, through straight connections and netlists' own ports.
      llvm::SmallMapVector<std::pair<Operation *, unsigned>, hw::HWModuleOp, 4> readers;
      std::function<void(Value)> forward = [&](Value v) {
        for (auto &use : v.getUses()) {
          if (!ok)
            return;
          auto *user = use.getOwner();
          if (auto instance = dyn_cast<hw::InstanceOp>(user)) {
            auto module = moduleOf(instance);
            if (!module)
              ok = false;
            else if (netlists.count(module.getOperation()))
              forward(module.getBodyBlock()->getArgument(use.getOperandNumber()));
            else
              readers[{module.getOperation(), use.getOperandNumber()}] = module;
          } else if (isa<hw::OutputOp>(user)) {
            auto parent = cast<hw::HWModuleOp>(user->getParentOp());
            auto &outer = instancesOf[parent.getModuleName()];
            // (The netlist folded: the environment reads it.)
            if (outer.empty())
              ok = false;
            for (auto instance : outer)
              forward(instance.getResult(use.getOperandNumber()));
          } else {
            ok = false;
          }
        }
      };
      for (auto instance : instances)
        forward(instance.getResult(o));
      // Each reader's input: this output in every instance of the reader.
      std::function<bool(Value)> backward = [&](Value v) -> bool {
        if (auto arg = dyn_cast<BlockArgument>(v)) {
          auto parent = cast<hw::HWModuleOp>(arg.getOwner()->getParentOp());
          auto &outer = instancesOf[parent.getModuleName()];
          return !outer.empty() && llvm::all_of(outer, [&](hw::InstanceOp instance) {
            return backward(instance.getOperand(arg.getArgNumber()));
          });
        }
        auto instance = dyn_cast<hw::InstanceOp>(v.getDefiningOp());
        if (!instance)
          return false;
        auto module = moduleOf(instance);
        unsigned r = cast<OpResult>(v).getResultNumber();
        if (!module)
          return false;
        if (netlists.count(module.getOperation()))
          return backward(module.getBodyBlock()->getTerminator()->getOperand(r));
        return module == producer && r == o;
      };
      for (auto &[at, reader] : readers) {
        if (!ok)
          break;
        ok &= reader.getBodyBlock()->getArgument(at.second).getType() == Type(type) &&
              !taken.count(at);
        for (auto instance : instancesOf[reader.getModuleName()])
          ok = ok && backward(instance.getOperand(at.second));
      }
      if (!ok || readers.empty())
        continue;
      Plan plan{producer, o, reads, {}};
      for (auto &[at, reader] : readers) {
        plan.readers.push_back({reader, at.second});
        taken.insert(at);
      }
      plans.push_back(std::move(plan));
    }
  }

  // The inputs added to each reader: by (reader, producer, producer's input).
  std::map<std::tuple<Operation *, Operation *, unsigned>, Value> given;
  for (auto &plan : plans) {
    auto producer = plan.producer;
    auto *body = producer.getBodyBlock();
    auto *output = body->getTerminator();
    Value value = output->getOperand(plan.output);
    llvm::StringMap<Listed> listed;
    llvm::StringSet<> unlisted;
    listedOf(producer, listed, unlisted);
    // The readers first (the producer may read itself: its uses as they are).
    for (auto &[reader, input] : plan.readers) {
      auto *rbody = reader.getBodyBlock();
      DenseMap<Value, Value> map;
      llvm::StringMap<Listed> own;
      llvm::StringSet<> ownUnlisted;
      listedOf(reader, own, ownUnlisted);
      SmallVector<Attribute> entries;
      if (auto attr = reader->getAttrOfType<ArrayAttr>("foldsim.runtime_inputs"))
        entries.append(attr.begin(), attr.end());
      SmallVector<APInt> tied;
      for (unsigned i : plan.reads) {
        Value arg = body->getArgument(i);
        if (reader == producer) {
          map[arg] = arg;
          continue;
        }
        auto key = std::make_tuple(reader.getOperation(), producer.getOperation(), i);
        if (Value known = given[key]) {
          map[arg] = known;
          continue;
        }
        auto &l = listed[producer.getInputName(i)];
        // (An input of the reader's own with the same table on the port.)
        Value same;
        for (unsigned j = 0; j < reader.getNumInputPorts() && !same; ++j)
          if (auto it = own.find(reader.getInputName(j));
              it != own.end() && it->second.spec == l.spec &&
              rbody->getArgument(j).getType() == arg.getType())
            same = rbody->getArgument(j);
        if (!same) {
          std::string name = (reader.getInputName(input) + "__start_" +
                              producer.getInputName(i)).str();
          auto added = reader.appendInput(name, arg.getType());
          same = added.second;
          entries.push_back(StringAttr::get(ctx, added.first.getValue() + "=" + l.spec));
          tied.push_back(instancesOf[producer.getModuleName()][0]
                             .getOperand(i)
                             .getDefiningOp<hw::ConstantOp>()
                             .getValue());
        }
        given[key] = same;
        map[arg] = same;
      }
      if (!tied.empty()) {
        reader->setAttr("foldsim.runtime_inputs", ArrayAttr::get(ctx, entries));
        auto &instances = instancesOf[reader.getModuleName()];
        for (auto &old : instances) {
          OpBuilder b(old);
          SmallVector<Value> operands(old.getOperands());
          for (auto &v : tied)
            operands.push_back(hw::ConstantOp::create(b, old.getLoc(), v));
          auto fresh = hw::InstanceOp::create(b, old.getLoc(), reader, old.getInstanceNameAttr(),
                                              operands, old.getParametersAttr(),
                                              old.getInnerSymAttr());
          fresh->setDiscardableAttrs(old->getDiscardableAttrDictionary());
          for (unsigned r = 0; r < old.getNumResults(); ++r)
            old.getResult(r).replaceAllUsesWith(fresh.getResult(r));
          old.erase();
          old = fresh;
        }
      }
      Value arg = rbody->getArgument(input);
      SmallVector<OpOperand *> uses;
      for (auto &use : arg.getUses())
        uses.push_back(&use);
      OpBuilder rb = OpBuilder::atBlockBegin(rbody);
      Value start = cloneFirst(rb, value, map);
      Value back = comb::XorOp::create(rb, arg.getLoc(), arg, start);
      for (auto *use : uses)
        use->set(back);
    }
    OpBuilder b(output);
    DenseMap<Value, Value> map;
    for (unsigned i : plan.reads)
      map[body->getArgument(i)] = body->getArgument(i);
    Value start = cloneFirst(b, value, map);
    // (Read here after the readers: a producer that reads itself has its
    // input XORed back above, and the output is the one written.)
    output->setOperand(plan.output,
                       comb::XorOp::create(b, output->getLoc(),
                                           output->getOperand(plan.output), start));
  }
  if (!plans.empty())
    llvm::errs() << "foldsim-fold-static: zero-start: " << plans.size()
                 << " early outputs whose first value follows a run-time key written XOR it "
                    "(their readers XOR it back by the key)\n";
  return plans.size();
}
#else // FOLDSCOUT_MULTISCHED
//===- RuntimeStarts.cpp - First values that follow a run-time key --------===//
//
// Part of the foldsim project, under the Apache License v2.0 with LLVM Exceptions.
// See https://llvm.org/LICENSE.txt for license information.
// SPDX-License-Identifier: Apache-2.0 WITH LLVM-exception
//
//===----------------------------------------------------------------------===//
//
// FoldScout, a first step of foldsim-fold-static (`keyedStartOutputs`). An
// early output is written into its link at its producer's state pass for the
// next frame, and the link starts at 0: an early output whose first value is
// not 0 is written XOR that value and read XORed back (zeroStartOutputs).
// With run-time inputs the first value may follow the key -- a flag of the
// registers' first state gated by a run-time constant, the logic of one
// value's elaboration selected at that value -- and then no one constant
// masks it: the fold wrote such an output late, in its own frame, and a
// reader that feeds the producer back within the frame at one value gave
// the producer a ready pass at every value (a frame no value's own design
// has).
//
// Here such an output keeps its place. Its first value is a function s of
// the model's run-time inputs alone (its cone at the registers' first state:
// preset, else 0). The producer writes the output XOR s; each model that
// reads it is given the run-time inputs s reads (new inputs listed on the
// same ports with the same tables, tied in the netlist to the producer's
// constants; an input of its own with the same table is taken instead) and
// XORs s back at its input. The link then starts at 0 at every key and the
// reader sees the target's value in every frame: exact by construction, as
// the one-constant mask is.
//
// A reader's input may be fed by another output of the producer in each of
// the reader's instances (a parent's output an instance of its children):
// those outputs are rewritten together. Outputs with the same first value at
// every key (by enumeration of the listed keys) are one kind; where the
// reader's instances read more than one kind, each instance is given the
// kind it reads as a constant of its own (an input tied in the netlist) and
// XORs back that kind's s.
//
// An output whose cone has no register is s itself in every frame (a
// constant at each key, as a constant output is one at every key): its link
// would hold 0 from the producer's first state pass on, and the first frame
// would read it unwritten while the target has the value from its first
// cycle (and may use it in reset). Its readers take s alone, reading no
// link, and the producer writes 0: exact from any content of the storage.
// Such outputs are kinds of their own.
//
// Defined on structure only. Left as it was (written late, as before): an
// output whose cone reads an input that is no listed run-time input, a
// memory or an instance; one not of an integer type; one read by the
// environment or through wiring other than straight connections (through
// netlists' own ports and casts of the same bits to another type); one whose reader's input is fed by anything but
// such an output of the same producer in another instance.
//
//===----------------------------------------------------------------------===//

#include "RuntimeStarts.h"
#include "circt/Dialect/Comb/CombOps.h"
#include "circt/Dialect/HW/HWOps.h"
#include "circt/Dialect/Seq/SeqOps.h"
#include "mlir/IR/Builders.h"
#include "mlir/Interfaces/SideEffectInterfaces.h"
#include "llvm/ADT/DenseMap.h"
#include "llvm/ADT/DenseSet.h"
#include "llvm/ADT/MapVector.h"
#include "llvm/ADT/StringMap.h"
#include "llvm/Support/raw_ostream.h"
#include <map>
#include <optional>

using namespace mlir;
using namespace circt;

namespace {

/// A listed run-time input of a model: its port, its table as written (the
/// entry after `<input>=`), and the value at each key.
struct Listed {
  std::string port, spec;
  SmallVector<std::pair<uint64_t, APInt>> table;
};

/// The value of `root` with the values given (the registers at their first
/// state: preset, else 0); none if it reads anything else that is no
/// constant (an input not given, a memory, an instance).
Attribute firstValue(Value root, DenseMap<Value, Attribute> &values) {
  SmallVector<std::pair<Value, bool>> stack{{root, false}};
  while (!stack.empty()) {
    auto [value, expanded] = stack.pop_back_val();
    if (values.count(value))
      continue;
    auto *op = value.getDefiningOp();
    if (auto reg = dyn_cast_or_null<seq::FirRegOp>(op)) {
      auto type = dyn_cast<IntegerType>(reg.getType());
      if (!type)
        return {};
      APInt init = APInt::getZero(type.getWidth());
      if (auto preset = reg.getPresetAttr())
        init = preset.getValue();
      values[value] = IntegerAttr::get(type, init);
      continue;
    }
    if (!op || op->getNumRegions() || !isMemoryEffectFree(op) ||
        isa<seq::CompRegOp, seq::FirMemReadOp, hw::InstanceOp>(op))
      return {};
    if (!expanded) {
      stack.push_back({value, true});
      for (auto operand : op->getOperands())
        if (!values.count(operand))
          stack.push_back({operand, false});
      continue;
    }
    SmallVector<Attribute> operands;
    for (auto operand : op->getOperands()) {
      auto attr = values.lookup(operand);
      if (!attr)
        return {};
      operands.push_back(attr);
    }
    auto *clone = op->clone();
    SmallVector<OpFoldResult> results;
    bool folded = succeeded(clone->fold(operands, results)) &&
                  results.size() == op->getNumResults();
    SmallVector<Attribute> attrs;
    if (folded)
      for (auto result : results) {
        Attribute attr;
        if (auto a = dyn_cast<Attribute>(result))
          attr = a;
        else if (auto v = dyn_cast<Value>(result))
          for (auto [k, operand] : llvm::enumerate(clone->getOperands()))
            if (operand == v)
              attr = operands[k];
        if (!isa_and_nonnull<IntegerAttr>(attr)) {
          folded = false;
          break;
        }
        attrs.push_back(attr);
      }
    clone->destroy();
    if (!folded)
      return {};
    for (auto [r, attr] : llvm::enumerate(attrs))
      values[op->getResult(r)] = attr;
  }
  return values.lookup(root);
}

/// `root` at the registers' first state, built at `b`: its cone cloned, each
/// register its first value, each input as `map` gives it.
Value cloneFirst(OpBuilder &b, Value root, DenseMap<Value, Value> &map) {
  SmallVector<std::pair<Value, bool>> stack{{root, false}};
  while (!stack.empty()) {
    auto [value, expanded] = stack.pop_back_val();
    if (map.count(value))
      continue;
    auto *op = value.getDefiningOp();
    assert(op && "an input of the cone not mapped");
    if (auto reg = dyn_cast<seq::FirRegOp>(op)) {
      auto type = cast<IntegerType>(reg.getType());
      APInt init = APInt::getZero(type.getWidth());
      if (auto preset = reg.getPresetAttr())
        init = preset.getValue();
      map[value] = hw::ConstantOp::create(b, op->getLoc(), init);
      continue;
    }
    if (!expanded) {
      stack.push_back({value, true});
      for (auto operand : op->getOperands())
        if (!map.count(operand))
          stack.push_back({operand, false});
      continue;
    }
    auto *clone = op->clone();
    for (auto [k, operand] : llvm::enumerate(op->getOperands()))
      clone->setOperand(k, map.lookup(operand));
    // (A name is the target's: the clone is none of its values.)
    clone->removeAttr("sv.namehint");
    b.insert(clone);
    for (auto [old, fresh] : llvm::zip(op->getResults(), clone->getResults()))
      map[old] = fresh;
  }
  return map.lookup(root);
}

/// A model's listed run-time inputs.
static void listedInputs(hw::HWModuleOp model, ArrayRef<std::string> specs,
                       llvm::StringMap<Listed> &listed, llvm::StringSet<> &unlisted) {
  // The model's own entries (<input>[=<port>][@<key>=<value>/...]) and the
  // option's (<model>:<input>...); the port, where not given, the fold's
  // default.
  SmallVector<std::string> entries;
  if (auto own = model->getAttrOfType<ArrayAttr>("foldsim.runtime_inputs"))
    for (auto entry : own.getAsValueRange<StringAttr>())
      entries.push_back(entry.str());
  for (auto &spec : specs)
    if (auto [name, entry] = StringRef(spec).split(':'); name == model.getModuleName())
      entries.push_back(entry.str());
  for (auto &entry : entries) {
    auto [head, table] = StringRef(entry).split('@');
    auto [name, given] = head.split('=');
    if (table.empty()) {
      unlisted.insert(name);
      continue;
    }
    Listed l;
    l.port = given.empty() ? (model.getModuleName() + "_" + name).str() : given.str();
    l.spec = l.port + "@" + table.str();
    bool ok = true;
    SmallVector<StringRef> rows;
    table.split(rows, '/');
    for (auto row : rows) {
      auto [k, v] = row.split('=');
      uint64_t key = 0;
      APInt value;
      if (k.getAsInteger(10, key) || v.getAsInteger(0, value)) {
        ok = false;
        break;
      }
      l.table.push_back({key, value});
    }
    if (ok)
      listed[name] = std::move(l);
    else
      unlisted.insert(name);
  }
}

} // namespace

unsigned foldsim::keyedStartOutputs(ModuleOp top, ArrayRef<std::string> specs) {
  auto *ctx = top.getContext();
  llvm::StringMap<hw::HWModuleOp> modules;
  llvm::StringMap<SmallVector<hw::InstanceOp>> instancesOf;
  DenseSet<Operation *> netlists;
  for (auto module : top.getOps<hw::HWModuleOp>()) {
    modules[module.getModuleName()] = module;
    module.walk([&](hw::InstanceOp instance) {
      instancesOf[instance.getModuleName()].push_back(instance);
      netlists.insert(module.getOperation());
    });
  }
  auto moduleOf = [&](hw::InstanceOp instance) {
    return modules.lookup(instance.getModuleName());
  };
  auto listedOf = [&](hw::HWModuleOp model, llvm::StringMap<Listed> &listed,
                      llvm::StringSet<> &unlisted) {
    listedInputs(model, specs, listed, unlisted);
  };

  /// A group of outputs of one producer to rewrite: the outputs, the
  /// run-time inputs their first values read (argument indices), the kinds
  /// of first value among them (outputs of one kind have the same first
  /// value at every key; `kindOf` by output of the group), and their readers
  /// (model, input) with, by instance of the reader, the kind it reads.
  struct Plan {
    hw::HWModuleOp producer;
    SmallVector<unsigned> outputs;
    SmallVector<unsigned> reads;
    SmallVector<unsigned> kindOf, kindFirst;
    /// By kind: its outputs' cones have no register (s is the value).
    SmallVector<bool> kindConstant;
    struct Reader {
      hw::HWModuleOp model;
      unsigned input;
      SmallVector<unsigned> kinds;
      /// Whether its instances read more than one kind.
      bool several;
    };
    SmallVector<Reader> readers;
  };
  std::vector<Plan> plans;
  DenseSet<std::pair<Operation *, unsigned>> taken;

  for (auto producer : top.getOps<hw::HWModuleOp>()) {
    if (netlists.count(producer.getOperation()) ||
        instancesOf.lookup(producer.getModuleName()).empty())
      continue;
    llvm::StringMap<Listed> listed;
    llvm::StringSet<> unlisted;
    listedOf(producer, listed, unlisted);
    if (listed.empty())
      continue;
    auto *body = producer.getBodyBlock();
    auto *output = body->getTerminator();
    auto &instances = instancesOf[producer.getModuleName()];
    unsigned numOutputs = output->getNumOperands();
    // Each output's cone: registers, constants and logic over listed
    // run-time inputs alone (`reads`; none: not such an output).
    std::vector<std::optional<SmallVector<unsigned>>> cone(numOutputs);
    // (Whether a cone has no register: the output is its first value.)
    std::vector<bool> constantAtKey(numOutputs, false);
    for (unsigned o = 0; o < numOutputs; ++o) {
      Value value = output->getOperand(o);
      auto type = dyn_cast<IntegerType>(value.getType());
      if (!type || type.getWidth() == 0)
        continue;
      SmallVector<unsigned> reads;
      bool ok = true, registers = false;
      DenseSet<Value> seen;
      SmallVector<Value> stack{value};
      while (!stack.empty() && ok) {
        Value v = stack.pop_back_val();
        if (!seen.insert(v).second)
          continue;
        if (auto arg = dyn_cast<BlockArgument>(v)) {
          StringRef name = producer.getInputName(arg.getArgNumber());
          if (!listed.count(name) || !isa<IntegerType>(arg.getType()))
            ok = false;
          else
            reads.push_back(arg.getArgNumber());
          continue;
        }
        auto *op = v.getDefiningOp();
        if (auto reg = dyn_cast<seq::FirRegOp>(op)) {
          ok &= isa<IntegerType>(reg.getType());
          registers = true;
          continue;
        }
        if (op->getNumRegions() || !isMemoryEffectFree(op) ||
            isa<seq::CompRegOp, seq::FirMemReadOp, hw::InstanceOp>(op)) {
          ok = false;
          break;
        }
        for (auto operand : op->getOperands())
          stack.push_back(operand);
      }
      if (!ok)
        continue;
      constantAtKey[o] = !registers;
      llvm::sort(reads);
      cone[o] = std::move(reads);
    }
    // (FOLDSIM_START_LOG: why an output whose first value reads run-time
    // inputs is left as it was.)
    static const bool log = getenv("FOLDSIM_START_LOG");
    auto why = [&](unsigned o, const char *text) {
      if (log && cone[o] && !cone[o]->empty())
        llvm::errs() << "keyed-start: " << producer.getModuleName() << " "
                     << producer.getOutputName(o) << ": " << text << "\n";
    };
    // Each output's readers, through straight connections and netlists' own
    // ports (none: read by the environment or through other wiring).
    using At = std::pair<Operation *, unsigned>;
    std::vector<std::optional<SmallVector<At>>> readersOf(numOutputs);
    DenseMap<Operation *, hw::HWModuleOp> readerModule;
    for (unsigned o = 0; o < numOutputs; ++o) {
      if (!cone[o])
        continue;
      bool ok = true;
      llvm::SmallMapVector<At, hw::HWModuleOp, 4> readers;
      std::function<void(Value)> forward = [&](Value v) {
        for (auto &use : v.getUses()) {
          if (!ok)
            return;
          auto *user = use.getOwner();
          if (auto instance = dyn_cast<hw::InstanceOp>(user)) {
            auto module = moduleOf(instance);
            if (!module)
              ok = false;
            else if (netlists.count(module.getOperation()))
              forward(module.getBodyBlock()->getArgument(use.getOperandNumber()));
            else
              readers[{module.getOperation(), use.getOperandNumber()}] = module;
          } else if (isa<hw::BitcastOp>(user)) {
            // (The same bits as another type: an array's or a struct's.)
            forward(user->getResult(0));
          } else if (isa<hw::OutputOp>(user)) {
            auto parent = cast<hw::HWModuleOp>(user->getParentOp());
            auto &outer = instancesOf[parent.getModuleName()];
            // (The netlist folded: the environment reads it.)
            if (outer.empty())
              ok = false;
            for (auto instance : outer)
              forward(instance.getResult(use.getOperandNumber()));
          } else {
            ok = false;
          }
        }
      };
      for (auto instance : instances)
        forward(instance.getResult(o));
      if (!ok || readers.empty()) {
        why(o, "read by the environment, through other wiring, or by no model");
        continue;
      }
      SmallVector<At> list;
      for (auto &[at, reader] : readers) {
        list.push_back(at);
        readerModule[at.first] = reader;
      }
      readersOf[o] = std::move(list);
    }
    // The outputs of the producer a reader's input is fed by, one for each
    // instance the reader's instance stands for (through netlists' own
    // ports: a netlist of several instances gives one each; false: fed by
    // anything else somewhere).
    std::function<bool(Value, SmallVectorImpl<unsigned> &)> backward =
        [&](Value v, SmallVectorImpl<unsigned> &from) -> bool {
      if (auto arg = dyn_cast<BlockArgument>(v)) {
        auto parent = cast<hw::HWModuleOp>(arg.getOwner()->getParentOp());
        auto &outer = instancesOf[parent.getModuleName()];
        if (outer.empty())
          return false;
        for (auto instance : outer)
          if (!backward(instance.getOperand(arg.getArgNumber()), from))
            return false;
        return true;
      }
      if (auto cast = dyn_cast_or_null<hw::BitcastOp>(v.getDefiningOp()))
        return backward(cast.getInput(), from);
      auto instance = dyn_cast_or_null<hw::InstanceOp>(v.getDefiningOp());
      if (!instance)
        return false;
      auto module = moduleOf(instance);
      unsigned r = cast<OpResult>(v).getResultNumber();
      if (!module)
        return false;
      if (netlists.count(module.getOperation()))
        return backward(module.getBodyBlock()->getTerminator()->getOperand(r), from);
      if (module != producer)
        return false;
      from.push_back(r);
      return true;
    };
    // The groups: outputs that share a reader's input (each instance of a
    // reader may read another output of the producer) are rewritten
    // together or not at all.
    SmallVector<bool> grouped(numOutputs, false);
    for (unsigned seed = 0; seed < numOutputs; ++seed) {
      if (grouped[seed] || !cone[seed] || !readersOf[seed])
        continue;
      bool ok = true;
      SmallVector<unsigned> outputs{seed};
      // (By reader's input: by instance of the reader in its netlist, the
      // outputs read.)
      llvm::SmallMapVector<At, SmallVector<SmallVector<unsigned>>, 4> inputs;
      grouped[seed] = true;
      for (unsigned k = 0; k < outputs.size() && ok; ++k)
        for (auto &at : *readersOf[outputs[k]]) {
          if (inputs.count(at))
            continue;
          auto &from = inputs[at];
          for (auto instance : instancesOf[readerModule[at.first].getModuleName()]) {
            SmallVector<unsigned> read;
            ok = ok && backward(instance.getOperand(at.second), read);
            for (unsigned o : read)
              ok = ok && cone[o] && readersOf[o];
            if (!ok)
              break;
            for (unsigned o : read)
              if (!grouped[o]) {
                grouped[o] = true;
                outputs.push_back(o);
              }
            from.push_back(std::move(read));
          }
          if (!ok)
            break;
        }
      if (!ok) {
        why(seed, "a reader's input is fed by something else in another instance");
        continue;
      }
      llvm::sort(outputs);
      Type type = output->getOperand(seed).getType();
      SmallVector<unsigned> reads;
      for (unsigned o : outputs) {
        ok &= output->getOperand(o).getType() == type;
        for (unsigned i : *cone[o])
          if (!llvm::is_contained(reads, i))
            reads.push_back(i);
      }
      for (auto &[at, from] : inputs)
        ok &= hw::getBitWidth(
                  readerModule[at.first].getBodyBlock()->getArgument(at.second).getType()) ==
                  int64_t(cast<IntegerType>(type).getWidth()) &&
              !taken.count(at);
      if (!ok || reads.empty()) {
        why(seed, "types differ, or a reader's input is taken");
        continue;
      }
      llvm::sort(reads);
      // Their first values at every combination of the ports' keys (the
      // tables of a port on the same keys): each the same at all and in
      // every output, the fold's own mask serves.
      std::map<std::string, SmallVector<uint64_t>> ports;
      for (unsigned i : reads) {
        auto &l = listed[producer.getInputName(i)];
        SmallVector<uint64_t> keys;
        for (auto &[k, v] : l.table)
          keys.push_back(k);
        auto [it, fresh] = ports.try_emplace(l.port, keys);
        ok &= fresh || it->second == keys;
      }
      uint64_t rows = 1;
      for (auto &[port, keys] : ports)
        rows = std::min<uint64_t>(rows * keys.size(), 1u << 20);
      if (!ok || rows > 4096) {
        why(seed, "the tables' keys differ on a port, or too many rows");
        continue;
      }
      std::vector<SmallVector<APInt>> firsts(outputs.size());
      bool differs = false;
      for (uint64_t row = 0; row < rows && ok; ++row) {
        DenseMap<Value, Attribute> values;
        for (unsigned i : reads) {
          auto &l = listed[producer.getInputName(i)];
          uint64_t at = row;
          for (auto &[port, keys] : ports) {
            if (port == l.port)
              break;
            at /= keys.size();
          }
          auto argType = cast<IntegerType>(body->getArgument(i).getType());
          values[body->getArgument(i)] = IntegerAttr::get(
              argType, l.table[at % l.table.size()].second.zextOrTrunc(argType.getWidth()));
        }
        for (auto [k, o] : llvm::enumerate(outputs)) {
          DenseMap<Value, Attribute> at = values;
          auto attr = dyn_cast_or_null<IntegerAttr>(firstValue(output->getOperand(o), at));
          if (!attr) {
            ok = false;
            break;
          }
          differs |= !firsts[k].empty() && firsts[k].back() != attr.getValue();
          firsts[k].push_back(attr.getValue());
        }
      }
      if (!ok || !differs) {
        why(seed, ok ? "the same first value at every key" : "no first value");
        continue;
      }
      // The constants the netlist ties the inputs to: one in every instance.
      for (unsigned i : reads) {
        std::optional<APInt> tied;
        for (auto instance : instances) {
          auto constant = instance.getOperand(i).getDefiningOp<hw::ConstantOp>();
          ok &= constant && (!tied || *tied == constant.getValue());
          if (constant)
            tied = constant.getValue();
        }
      }
      if (!ok) {
        why(seed, "an input not tied to one constant");
        continue;
      }
      Plan plan;
      plan.producer = producer;
      plan.outputs = outputs;
      plan.reads = reads;
      for (unsigned k = 0; k < outputs.size(); ++k) {
        unsigned kind = 0;
        while (kind < plan.kindFirst.size() &&
               (firsts[plan.kindFirst[kind]] != firsts[k] ||
                plan.kindConstant[kind] != constantAtKey[outputs[k]]))
          ++kind;
        if (kind == plan.kindFirst.size()) {
          plan.kindFirst.push_back(k);
          plan.kindConstant.push_back(constantAtKey[outputs[k]]);
        }
        plan.kindOf.push_back(kind);
      }
      // Each reader's kinds, by instance of the reader in its netlist (the
      // first of those it stands for; where they are of several kinds the
      // kind comes down through the netlists' instances, below).
      for (auto &[at, from] : inputs) {
        Plan::Reader reader{readerModule[at.first], at.second, {}, false};
        std::optional<unsigned> one;
        for (auto &read : from) {
          auto kind = [&](unsigned o) {
            return plan.kindOf[llvm::find(outputs, o) - outputs.begin()];
          };
          for (unsigned o : read) {
            reader.several |= one && *one != kind(o);
            one = kind(o);
          }
          reader.kinds.push_back(kind(read[0]));
        }
        plan.readers.push_back(std::move(reader));
      }
      for (auto &[at, from] : inputs)
        taken.insert(at);
      if (log)
        llvm::errs() << "keyed-start: " << producer.getModuleName() << " "
                     << producer.getOutputName(seed) << ": taken, " << outputs.size()
                     << " outputs of " << plan.kindFirst.size() << " kinds\n";
      plans.push_back(std::move(plan));
    }
  }

  // The inputs added to each reader: by (reader, producer, producer's input).
  std::map<std::tuple<Operation *, Operation *, unsigned>, Value> given;
  unsigned rewritten = 0, constants = 0;
  for (auto &plan : plans) {
    auto producer = plan.producer;
    auto *body = producer.getBodyBlock();
    auto *output = body->getTerminator();
    llvm::StringMap<Listed> listed;
    llvm::StringSet<> unlisted;
    listedOf(producer, listed, unlisted);
    unsigned kinds = plan.kindFirst.size();
    // The readers first (the producer may read itself: its uses as they are).
    // The kind an instance's input reads, as a value where the instance is:
    // a constant where every instance it stands for reads one kind; where a
    // netlist of several instances feeds it from its own port, a new port of
    // the netlist, given in each of the netlist's instances the same way.
    auto kindOfOutput = [&](unsigned o) {
      return plan.kindOf[llvm::find(plan.outputs, o) - plan.outputs.begin()];
    };
    std::function<void(Value, SmallVectorImpl<unsigned> &)> kindsRead =
        [&](Value v, SmallVectorImpl<unsigned> &read) {
      if (auto arg = dyn_cast<BlockArgument>(v)) {
        auto parent = cast<hw::HWModuleOp>(arg.getOwner()->getParentOp());
        for (auto instance : instancesOf[parent.getModuleName()])
          kindsRead(instance.getOperand(arg.getArgNumber()), read);
        return;
      }
      if (auto cast = v.getDefiningOp<hw::BitcastOp>())
        return kindsRead(cast.getInput(), read);
      auto instance = cast<hw::InstanceOp>(v.getDefiningOp());
      auto module = moduleOf(instance);
      unsigned r = cast<OpResult>(v).getResultNumber();
      if (netlists.count(module.getOperation()))
        return kindsRead(module.getBodyBlock()->getTerminator()->getOperand(r), read);
      read.push_back(kindOfOutput(r));
    };
    unsigned whichBits = std::max(1u, llvm::Log2_32_Ceil(kinds));
    DenseMap<Value, Value> kindPorts;
    std::function<Value(OpBuilder &, Location, Value)> kindValue =
        [&](OpBuilder &b, Location loc, Value v) -> Value {
      SmallVector<unsigned> read;
      kindsRead(v, read);
      if (llvm::all_of(read, [&](unsigned k) { return k == read[0]; }))
        return hw::ConstantOp::create(b, loc, APInt(whichBits, read[0]));
      while (auto cast = v.getDefiningOp<hw::BitcastOp>())
        v = cast.getInput();
      // (Several kinds through one value: a netlist's own port.)
      auto arg = cast<BlockArgument>(v);
      if (Value known = kindPorts.lookup(v))
        return known;
      auto parent = cast<hw::HWModuleOp>(arg.getOwner()->getParentOp());
      Value port = parent.appendInput((parent.getInputName(arg.getArgNumber()) + "__start_kind").str(),
                                      IntegerType::get(ctx, whichBits)).second;
      kindPorts[v] = port;
      for (auto &old : instancesOf[parent.getModuleName()]) {
        OpBuilder ob(old);
        SmallVector<Value> operands(old.getOperands());
        operands.push_back(kindValue(ob, old.getLoc(), old.getOperand(arg.getArgNumber())));
        auto fresh = hw::InstanceOp::create(ob, old.getLoc(), parent, old.getInstanceNameAttr(),
                                            operands, old.getParametersAttr(),
                                            old.getInnerSymAttr());
        fresh->setDiscardableAttrs(old->getDiscardableAttrDictionary());
        for (unsigned r = 0; r < old.getNumResults(); ++r)
          old.getResult(r).replaceAllUsesWith(fresh.getResult(r));
        old.erase();
        old = fresh;
      }
      return port;
    };
    for (auto &[reader, input, readKinds, several] : plan.readers) {
      auto *rbody = reader.getBodyBlock();
      DenseMap<Value, Value> map;
      llvm::StringMap<Listed> own;
      llvm::StringSet<> ownUnlisted;
      listedOf(reader, own, ownUnlisted);
      SmallVector<Attribute> entries;
      if (auto attr = reader->getAttrOfType<ArrayAttr>("foldsim.runtime_inputs"))
        entries.append(attr.begin(), attr.end());
      SmallVector<APInt> tied;
      for (unsigned i : plan.reads) {
        Value arg = body->getArgument(i);
        if (reader == producer) {
          map[arg] = arg;
          continue;
        }
        auto key = std::make_tuple(reader.getOperation(), producer.getOperation(), i);
        if (Value known = given[key]) {
          map[arg] = known;
          continue;
        }
        auto &l = listed[producer.getInputName(i)];
        // (An input of the reader's own with the same table on the port.)
        Value same;
        for (unsigned j = 0; j < reader.getNumInputPorts() && !same; ++j)
          if (auto it = own.find(reader.getInputName(j));
              it != own.end() && it->second.spec == l.spec &&
              rbody->getArgument(j).getType() == arg.getType())
            same = rbody->getArgument(j);
        if (!same) {
          std::string name = (reader.getInputName(input) + "__start_" +
                              producer.getInputName(i)).str();
          auto added = reader.appendInput(name, arg.getType());
          same = added.second;
          entries.push_back(StringAttr::get(ctx, added.first.getValue() + "=" + l.spec));
          tied.push_back(instancesOf[producer.getModuleName()][0]
                             .getOperand(i)
                             .getDefiningOp<hw::ConstantOp>()
                             .getValue());
        }
        given[key] = same;
        map[arg] = same;
      }
      // Where the reader's instances read outputs of more than one kind: the
      // kind an instance reads, a constant of its own (an input tied in the
      // netlist, as an instance's number is).
      Value which;
      if (several)
        which = reader.appendInput((reader.getInputName(input) + "__start_kind").str(),
                                   IntegerType::get(ctx, whichBits)).second;
      if (!tied.empty() || several) {
        if (!tied.empty())
          reader->setAttr("foldsim.runtime_inputs", ArrayAttr::get(ctx, entries));
        auto &instances = instancesOf[reader.getModuleName()];
        for (auto &old : instances) {
          OpBuilder b(old);
          SmallVector<Value> operands(old.getOperands());
          for (auto &v : tied)
            operands.push_back(hw::ConstantOp::create(b, old.getLoc(), v));
          if (several)
            operands.push_back(kindValue(b, old.getLoc(), old.getOperand(input)));
          auto fresh = hw::InstanceOp::create(b, old.getLoc(), reader, old.getInstanceNameAttr(),
                                              operands, old.getParametersAttr(),
                                              old.getInnerSymAttr());
          fresh->setDiscardableAttrs(old->getDiscardableAttrDictionary());
          for (unsigned r = 0; r < old.getNumResults(); ++r)
            old.getResult(r).replaceAllUsesWith(fresh.getResult(r));
          old.erase();
          old = fresh;
        }
      }
      Value arg = rbody->getArgument(input);
      SmallVector<OpOperand *> uses;
      for (auto &use : arg.getUses())
        uses.push_back(&use);
      OpBuilder rb = OpBuilder::atBlockBegin(rbody);
      // The value of the kind read: the link XOR the kind's first value, or
      // the first value alone where the kind is a constant at each key (no
      // link read); one kind's, or each kind's chosen by the instance's
      // constant. (An input of another type of the same bits: XORed as bits.)
      Value bits, back;
      for (unsigned kind = 0; kind < kinds; ++kind) {
        if (!several && kind != readKinds[0])
          continue;
        DenseMap<Value, Value> at = map;
        Value value = cloneFirst(rb, output->getOperand(plan.outputs[plan.kindFirst[kind]]), at);
        if (!plan.kindConstant[kind]) {
          if (!bits) {
            bits = arg;
            if (arg.getType() != value.getType())
              bits = hw::BitcastOp::create(rb, arg.getLoc(), value.getType(), arg);
          }
          value = comb::XorOp::create(rb, arg.getLoc(), bits, value);
        }
        if (!back) {
          back = value;
          continue;
        }
        Value is = comb::ICmpOp::create(
            rb, arg.getLoc(), comb::ICmpPredicate::eq, which,
            hw::ConstantOp::create(rb, arg.getLoc(), APInt(whichBits, kind)));
        back = comb::MuxOp::create(rb, arg.getLoc(), is, value, back);
      }
      if (arg.getType() != back.getType())
        back = hw::BitcastOp::create(rb, arg.getLoc(), arg.getType(), back);
      for (auto *use : uses)
        use->set(back);
    }
    // (Read here after the readers: a producer that reads itself has its
    // input XORed back above, and the output is the one written.)
    for (unsigned o : plan.outputs) {
      OpBuilder b(output);
      // (A constant at each key: every reader computes it; the link, where a
      // reader of several kinds keeps one, holds 0.)
      if (plan.kindConstant[kindOfOutput(o)]) {
        output->setOperand(o, hw::ConstantOp::create(
                                  b, output->getLoc(),
                                  APInt(cast<IntegerType>(output->getOperand(o).getType()).getWidth(), 0)));
        ++constants;
        continue;
      }
      DenseMap<Value, Value> map;
      for (unsigned i : plan.reads)
        map[body->getArgument(i)] = body->getArgument(i);
      Value start = cloneFirst(b, output->getOperand(o), map);
      output->setOperand(o, comb::XorOp::create(b, output->getLoc(),
                                                output->getOperand(o), start));
      ++rewritten;
    }
  }
  if (rewritten)
    llvm::errs() << "foldsim-fold-static: zero-start: " << rewritten
                 << " early outputs whose first value follows a run-time key written XOR it "
                    "(their readers XOR it back by the key)\n";
  if (constants)
    llvm::errs() << "foldsim-fold-static: zero-start: " << constants
                 << " outputs that are constants at each run-time key computed by their "
                    "readers from the key (no link read)\n";
  return rewritten + constants;
}
#endif // FOLDSCOUT_MULTISCHED
