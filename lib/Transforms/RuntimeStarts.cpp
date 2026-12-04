// FOLDSCOUT_MULTISCHED (a schedule a group of run-time keys) takes groups of
// a producer's outputs across a reader's instances (the second half of this
// file); without it the file is the first half, the one-schedule FoldScout's.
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
