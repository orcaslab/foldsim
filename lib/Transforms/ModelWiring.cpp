//===- ModelWiring.cpp - A netlist's wiring into its module's model -------===//
//
// FoldScout (foldsim-model-wiring), after foldsim-extract-models. A module
// whose instances are models is a netlist: its own logic is in `<module>_model`
// and what is left is wiring, straight from a port or another instance into
// an instance's input. Wiring is not always the same at every value of a
// parameter: a field of $clog2(N) bits padded with zeros into a lane's input
// is a slice of another width at another N, and a value that is logic at one
// N (the model's output) is plain wiring at another (the model has no such
// output there). The count check holds the wiring of every value against the
// largest design's, so wiring that follows the parameter has no place in it:
// it belongs to the model, where the size path generalizes it.
//
// `inputs` names the instance inputs to move, `<module>:<class>:<port>` each:
// in <module>, the input <port> of every instance of <class>. Where it is not
// already a result of the module's model instance, the wiring that makes it
// (and any logic left there) is cloned into the model, which gets an output
// `<instance>_<port>` for it, as foldsim-extract-models names a model's
// outputs. What the wiring reads is the model's own value where it is one of
// its outputs, the model's input where the model already takes that value,
// and else a new input named for its source (the module's port, or
// `<instance>_<result>`). A module with no model, and wiring that reads state
// or an instance through anything but its results, are left as they are (the
// check reports them).
//
// The ports made are named as foldsim-extract-models names a model's ports
// (the instance's name as an identifier), and an output of the model that
// only the wiring moved read -- the input's value before a cast to the
// port's type -- is replaced by the output made, under its name: an input
// that is the model's own at one value and wiring at another is one port of
// one name at both, which the count check compares by name.
//
// Prints `model-wiring: <module> <instance> <port>` for each input moved.
//
//===----------------------------------------------------------------------===//

#include "foldsim/Passes.h"
#include "circt/Dialect/Comb/CombOps.h"
#include "circt/Dialect/HW/HWOps.h"
#include "circt/Dialect/Seq/SeqOps.h"
#include "mlir/IR/Builders.h"
#include "llvm/ADT/DenseMap.h"
#include "llvm/ADT/StringExtras.h"
#include "llvm/ADT/StringSet.h"
#include "llvm/Support/raw_ostream.h"
#include <functional>
#include <map>
#include <set>

namespace foldsim {
#define GEN_PASS_DEF_MODELWIRING
#include "foldsim/Passes.h.inc"
} // namespace foldsim

using namespace mlir;
using namespace circt;

namespace {

/// An instance's name as foldsim-extract-models writes it in a port's name
/// (its `sanitize`): a port made here for an instance's input or result has
/// the name that pass gives it where the value is the model's own already
/// (logic at one value of a parameter, wiring at another), so the two are
/// one port to the count check.
[[maybe_unused]] std::string portPrefix(StringRef name) {
  std::string result = name.str();
  for (auto &c : result)
    if (!llvm::isAlnum(c) && c != '_')
      c = '_';
  return result;
}

/// Whether `op` is logic with no state and no effect, cloned as it is.
[[maybe_unused]] bool isPlainLogic(Operation *op) {
  if (op->getNumRegions() || op->getNumResults() != 1)
    return false;
  auto ns = op->getName().getDialectNamespace();
  if (ns == "comb")
    return true;
  return isa<hw::ConstantOp, hw::AggregateConstantOp, hw::BitcastOp,
             hw::ArrayGetOp, hw::ArraySliceOp, hw::ArrayCreateOp,
             hw::ArrayConcatOp, hw::ArrayInjectOp, hw::StructCreateOp,
             hw::StructExtractOp, hw::StructInjectOp>(op);
}

struct ModelWiringPass
    : public foldsim::impl::ModelWiringBase<ModelWiringPass> {
  using ModelWiringBase::ModelWiringBase;
  void runOnOperation() override;
};

void ModelWiringPass::runOnOperation() {
#ifndef FOLDSCOUT_ENABLE
  getOperation().emitError("foldsim-model-wiring is FoldScout's, which this "
                           "foldsim is built without (cmake "
                           "-DFOLDSCOUT_ENABLE=ON)");
  return signalPassFailure();
#else
  // module -> class -> ports.
  std::map<std::string, std::map<std::string, std::set<std::string>>> wanted;
  SmallVector<StringRef> items;
  StringRef(inputs).split(items, ',', -1, false);
  for (auto item : items) {
    SmallVector<StringRef> f;
    item.split(f, ':');
    if (f.size() != 3) {
      getOperation().emitError("model-wiring: inputs: <module>:<class>:<port>"
                               " expected, got '")
          << item << "'";
      return signalPassFailure();
    }
    wanted[f[0].str()][f[1].str()].insert(f[2].str());
  }
  llvm::StringMap<hw::HWModuleOp> mods;
  for (auto m : getOperation().getOps<hw::HWModuleOp>())
    mods[m.getName()] = m;

  // `reader`: the wiring made in the READER, where the instance is the only
  // one of its module in the design: the module takes the wiring's sources
  // (the holder's ports, the instances' outputs) as inputs of its own, in
  // place of the port, and makes the value itself -- a flat module in its
  // logic; a netlist as its own wiring, which goes on into the instances
  // that read it there. The link is then producer to reader, as the wiring
  // was, with no pass of the holder's model between them. What cannot go
  // there (a module with several instances) is the holder's model's, below.
  if (reader) {
    llvm::StringMap<unsigned> instances;
    for (auto &kv : mods)
      for (auto inst : kv.second.getBodyBlock()->getOps<hw::InstanceOp>())
        ++instances[inst.getModuleName()];
    std::function<void(StringRef, hw::InstanceOp, ArrayRef<unsigned>)> into =
        [&](StringRef holderName, hw::InstanceOp inst, ArrayRef<unsigned> ports) {
          auto holder = mods.lookup(holderName);
          auto target = mods.lookup(inst.getModuleName());
          if (!holder || !target || instances.lookup(inst.getModuleName()) != 1)
            return;
          auto *body = target.getBodyBlock();
          // (What can be made there: wiring and plain logic over the
          // holder's ports and instances' outputs.)
          std::function<bool(Value)> fits = [&](Value v) {
            auto *op = v.getDefiningOp();
            if (!op || isa<hw::InstanceOp>(op))
              return !isa<seq::ClockType>(v.getType());
            if (!isPlainLogic(op))
              return false;
            for (auto o : op->getOperands())
              if (!fits(o))
                return false;
            return true;
          };
          SmallVector<unsigned> moved;
          for (unsigned i : ports)
            if (!isa<seq::ClockType>(inst.getOperand(i).getType()) && fits(inst.getOperand(i)))
              moved.push_back(i);
          if (moved.empty())
            return;
          llvm::SmallDenseSet<unsigned> gone(moved.begin(), moved.end());
          // (The ports that go leave their names: a source of the same
          // name as the port it was wired to takes it.)
          llvm::StringSet<> portNames;
          for (auto p : target.getPortList())
            if (p.isOutput() || !gone.count(unsigned(p.argNum)))
              portNames.insert(p.getName());
          auto fresh = [&](std::string base) {
            std::string name = base;
            for (unsigned k = 0; portNames.count(name); ++k)
              name = base + "_w" + std::to_string(k);
            portNames.insert(name);
            return name;
          };
          DenseMap<Value, Value> inTarget;
          SmallVector<Value> newOperands;
          SmallVector<Operation *> made;
          OpBuilder b(body, body->begin());
          std::function<Value(Value)> clone = [&](Value v) -> Value {
            if (auto it = inTarget.find(v); it != inTarget.end())
              return it->second;
            Value value;
            auto *op = v.getDefiningOp();
            if (!op || isa<hw::InstanceOp>(op)) {
              // A value the module takes already (on a port it keeps).
              for (unsigned j = 0; j < inst.getNumOperands() && !value; ++j)
                if (inst.getOperand(j) == v && !gone.count(j))
                  value = body->getArgument(j);
              if (!value) {
                std::string name;
                if (auto arg = dyn_cast<BlockArgument>(v)) {
                  name = holder.getInputName(arg.getArgNumber()).str();
                } else {
                  auto from = cast<hw::InstanceOp>(op);
                  name = (from.getInstanceName() + "_" +
                          cast<StringAttr>(
                              from.getResultNames()[cast<OpResult>(v).getResultNumber()])
                              .getValue())
                             .str();
                }
                value = target.appendInput(fresh(name), v.getType()).second;
                newOperands.push_back(v);
              }
            } else {
              SmallVector<Value> operands;
              for (auto o : op->getOperands())
                operands.push_back(clone(o));
              auto *copy = b.clone(*op);
              copy->setOperands(operands);
              made.push_back(copy);
              value = copy->getResult(0);
            }
            return inTarget[v] = value;
          };
          // (What the ports that go are made of here: the values given
          // in their place, whether wiring made here or a source as it is
          // -- at a value where the wiring is none, a channel of one --, so
          // that a netlist passes every one on alike at every value.)
          DenseSet<Value> given;
          for (unsigned i : moved) {
            Value value = clone(inst.getOperand(i));
            given.insert(value);
            body->getArgument(i).replaceAllUsesWith(value);
            llvm::errs() << "model-wiring: " << holderName << " " << inst.getInstanceName() << " "
                         << cast<StringAttr>(inst.getArgNames()[i]).getValue() << " (in "
                         << target.getName() << ")\n";
          }
          llvm::sort(moved);
          target.modifyPorts({}, {}, moved, {});
          for (unsigned k = moved.size(); k-- > 0;)
            body->eraseArgument(moved[k]);
          SmallVector<Value> operands;
          for (unsigned j = 0; j < inst.getNumOperands(); ++j)
            if (!gone.count(j))
              operands.push_back(inst.getOperand(j));
          operands.append(newOperands.begin(), newOperands.end());
          OpBuilder hb(inst);
          auto again = hw::InstanceOp::create(hb, inst.getLoc(), target, inst.getInstanceNameAttr(),
                                              operands);
          inst.replaceAllUsesWith(again.getResults());
          inst.erase();
          // A netlist: its wiring now, on into the instances that read it.
          if (!target->hasAttr("foldsim.netlist"))
            return;
          llvm::SmallPtrSet<Operation *, 16> ours(made.begin(), made.end());
          SmallVector<std::pair<hw::InstanceOp, SmallVector<unsigned>>> next;
          for (auto inner : body->getOps<hw::InstanceOp>()) {
            SmallVector<unsigned> at;
            for (unsigned j = 0; j < inner.getNumOperands(); ++j)
              if (auto *d = inner.getOperand(j).getDefiningOp();
                  (d && ours.count(d)) || given.count(inner.getOperand(j)))
                at.push_back(j);
            if (!at.empty())
              next.push_back({inner, at});
          }
          for (auto &[inner, at] : next)
            into(target.getName(), inner, at);
          for (unsigned k = made.size(); k-- > 0;)
            if (made[k]->use_empty())
              made[k]->erase();
        };
    for (auto &[holderName, byClass] : wanted) {
      auto holder = mods.lookup(holderName);
      if (!holder)
        continue;
      SmallVector<std::pair<hw::InstanceOp, SmallVector<unsigned>>> todo;
      for (auto inst : holder.getBodyBlock()->getOps<hw::InstanceOp>()) {
        auto it = byClass.find(inst.getModuleName().str());
        if (it == byClass.end())
          continue;
        SmallVector<unsigned> at;
        auto names = inst.getArgNames();
        for (unsigned i = 0; i < inst.getNumOperands(); ++i)
          if (it->second.count(cast<StringAttr>(names[i]).getValue().str()))
            at.push_back(i);
        if (!at.empty())
          todo.push_back({inst, at});
      }
      for (auto &[inst, at] : todo)
        into(holderName, inst, at);
    }
  }

  for (auto &[holderName, byClass] : wanted) {
    auto holder = mods.lookup(holderName);
    auto model = mods.lookup(holderName + "_model");
    if (!holder || !model)
      continue;
    hw::InstanceOp logic;
    unsigned modelUsers = 0;
    for (auto inst : holder.getBodyBlock()->getOps<hw::InstanceOp>())
      if (inst.getModuleName() == model.getName()) {
        logic = inst;
        ++modelUsers;
      }
    if (modelUsers != 1)
      continue;
    // (The model has this one instance: its ports are ours to add to.)
    bool elsewhere = false;
    for (auto &kv : mods)
      if (kv.second != holder)
        for (auto inst : kv.second.getBodyBlock()->getOps<hw::InstanceOp>())
          elsewhere |= inst.getModuleName() == model.getName();
    if (elsewhere)
      continue;

    // The inputs to move: (instance, operand index).
    SmallVector<std::pair<hw::InstanceOp, unsigned>> targets;
    for (auto inst : holder.getBodyBlock()->getOps<hw::InstanceOp>()) {
      auto it = byClass.find(inst.getModuleName().str());
      if (it == byClass.end())
        continue;
      auto names = inst.getArgNames();
      for (unsigned i = 0; i < inst.getNumOperands(); ++i) {
        if (!it->second.count(cast<StringAttr>(names[i]).getValue().str()))
          continue;
        if (inst.getOperand(i).getDefiningOp() == logic.getOperation())
          continue;
        if (isa<seq::ClockType>(inst.getOperand(i).getType()))
          continue;
        targets.push_back({inst, i});
      }
    }
    if (targets.empty())
      continue;

    auto *modelOut = model.getBodyBlock()->getTerminator();
    llvm::StringSet<> portNames;
    for (auto p : model.getPortList())
      portNames.insert(p.getName());
    auto fresh = [&](std::string base) {
      std::string name = base;
      for (unsigned k = 0; portNames.count(name); ++k)
        name = base + "_w" + std::to_string(k);
      portNames.insert(name);
      return name;
    };
    // The model's value for a value of the holder: what was cloned, the
    // leaves, the inputs added (with the holder's value for each).
    DenseMap<Value, Value> inModel;
    SmallVector<Value> newOperands;
    SmallVector<std::pair<StringAttr, Value>> newOutputs;
    SmallVector<std::pair<hw::InstanceOp, unsigned>> moved;
    OpBuilder mb(modelOut);
    auto &ctx = getContext();

    std::function<Value(Value)> leaf = [&](Value v) -> Value {
      // The model's own output: its value inside.
      if (auto r = dyn_cast<OpResult>(v);
          r && r.getOwner() == logic.getOperation())
        return modelOut->getOperand(r.getResultNumber());
      // A value the model already takes.
      for (unsigned j = 0; j < logic.getNumOperands(); ++j)
        if (logic.getOperand(j) == v)
          return model.getBodyBlock()->getArgument(j);
      std::string name;
      if (auto arg = dyn_cast<BlockArgument>(v)) {
        name = holder.getInputName(arg.getArgNumber()).str();
      } else if (auto inst = dyn_cast<hw::InstanceOp>(v.getDefiningOp())) {
        auto r = cast<OpResult>(v).getResultNumber();
        name = (portPrefix(inst.getInstanceName()) + "_" +
                cast<StringAttr>(inst.getResultNames()[r]).getValue())
                   .str();
      } else {
        return Value();
      }
      auto added = model.appendInput(fresh(name), v.getType());
      newOperands.push_back(v);
      return added.second;
    };
    std::function<Value(Value)> clone = [&](Value v) -> Value {
      if (auto it = inModel.find(v); it != inModel.end())
        return it->second;
      Value made;
      auto *op = v.getDefiningOp();
      if (!op || isa<hw::InstanceOp>(op)) {
        made = leaf(v);
      } else if (isPlainLogic(op)) {
        SmallVector<Value> operands;
        for (auto o : op->getOperands()) {
          auto c = clone(o);
          if (!c)
            return inModel[v] = Value();
          operands.push_back(c);
        }
        auto *copy = mb.clone(*op);
        copy->setOperands(operands);
        made = copy->getResult(0);
      }
      return inModel[v] = made;
    };

    SmallVector<Value> madeFor;
    for (auto [inst, i] : targets) {
      auto made = clone(inst.getOperand(i));
      if (!made)
        continue;
      madeFor.push_back(made);
      moved.push_back({inst, i});
    }
    // An output of the model that only the wiring moved reads (the model's
    // value for the input, cast to the port's type in the holder) has no
    // reader left: the output made for the input takes its place and its
    // name, which is the input's as foldsim-extract-models names it -- the
    // one port the input has where it is the model's own at another value.
    // (replaces[r]: the input moved whose output takes result r's place.)
    std::set<std::pair<Operation *, unsigned>> movedSet;
    for (auto &m : moved)
      movedSet.insert({m.first.getOperation(), m.second});
    DenseMap<Value, bool> diesMemo;
    std::function<bool(Value)> dies = [&](Value v) -> bool {
      if (auto it = diesMemo.find(v); it != diesMemo.end())
        return it->second;
      diesMemo[v] = false;
      bool all = true;
      for (auto &use : v.getUses()) {
        auto *user = use.getOwner();
        if (movedSet.count({user, use.getOperandNumber()}))
          continue;
        if (user != logic.getOperation() && isPlainLogic(user) &&
            inModel.count(user->getResult(0)) && dies(user->getResult(0)))
          continue;
        all = false;
        break;
      }
      return diesMemo[v] = all;
    };
    llvm::StringMap<unsigned> outputOf;
    for (unsigned r = 0; r < logic.getNumResults(); ++r)
      outputOf[cast<StringAttr>(logic.getResultNames()[r]).getValue()] = r;
    DenseMap<unsigned, unsigned> replaces;
    SmallVector<int64_t> takes(moved.size(), -1);
    for (auto [k, m] : llvm::enumerate(moved)) {
      auto [inst, i] = m;
      auto port = cast<StringAttr>(inst.getArgNames()[i]).getValue();
      auto base = (portPrefix(inst.getInstanceName()) + "_" + port).str();
      StringAttr name;
      if (auto it = outputOf.find(base);
          it != outputOf.end() && !replaces.count(it->second) &&
          dies(logic.getResult(it->second))) {
        replaces[it->second] = k;
        takes[k] = it->second;
        name = StringAttr::get(&ctx, base);
      } else {
        name = StringAttr::get(&ctx, fresh(base));
      }
      newOutputs.push_back({name, madeFor[k]});
      llvm::errs() << "model-wiring: " << holderName << " "
                   << inst.getInstanceName() << " " << port << "\n";
    }
    if (moved.empty() && newOperands.empty())
      continue;
    // The new outputs among the model's, in foldsim-extract-models' order:
    // the module's own first, then each instance's inputs, the instances
    // and their inputs in order. (An output's place is its first reader's.)
    DenseMap<Operation *, unsigned> instOrder;
    for (auto inst : holder.getBodyBlock()->getOps<hw::InstanceOp>())
      instOrder[inst.getOperation()] = instOrder.size();
    using Key = std::pair<int64_t, int64_t>;
    // (order[k]: the key, and the old result or ~the new output's index.)
    SmallVector<std::pair<Key, int64_t>> order;
    for (unsigned r = 0; r < logic.getNumResults(); ++r) {
      Key key{-1, -1};
      bool any = false;
      for (auto &use : logic.getResult(r).getUses())
        if (auto inst = dyn_cast<hw::InstanceOp>(use.getOwner())) {
          Key k{instOrder[inst.getOperation()], use.getOperandNumber()};
          key = any ? std::min(key, k) : k;
          any = true;
        }
      // (Kept in the order they are in: never before an earlier one.)
      if (!order.empty())
        key = std::max(key, order.back().first);
      order.push_back({key, r});
    }
    for (auto [k, m] : llvm::enumerate(moved)) {
      if (takes[k] >= 0) {
        // (In the place of the output it replaces: the port again, of the
        // input's type, and the value made here.)
        unsigned at = 0;
        while (order[at].second != takes[k])
          ++at;
        order[at].second = ~int64_t(k);
        hw::PortInfo port;
        port.name = newOutputs[k].first;
        port.dir = hw::ModulePort::Direction::Output;
        port.type = newOutputs[k].second.getType();
        model.modifyPorts({}, {{at, port}}, {}, {at});
        model.getBodyBlock()->getTerminator()->setOperand(at, newOutputs[k].second);
        continue;
      }
      Key key{instOrder[m.first.getOperation()], m.second};
      unsigned at = 0;
      while (at < order.size() && !(key < order[at].first))
        ++at;
      order.insert(order.begin() + at, {key, ~int64_t(k)});
      model.insertOutputs(at, {newOutputs[k]});
    }

    // The model's instance again, with the inputs and outputs added.
    SmallVector<Value> operands(logic.getOperands());
    operands.append(newOperands.begin(), newOperands.end());
    OpBuilder hb(logic);
    auto again = hw::InstanceOp::create(hb, logic.getLoc(), model,
                                        logic.getInstanceNameAttr(), operands);
    for (auto [at, o] : llvm::enumerate(order)) {
      if (o.second >= 0)
        logic.getResult(o.second).replaceAllUsesWith(again.getResult(at));
      else
        moved[~o.second].first->setOperand(moved[~o.second].second,
                                           again.getResult(at));
    }
    // (The holder's wiring that was moved and has no reader left goes, and
    // with it the last reads of an output replaced.)
    for (bool changed = true; changed;) {
      changed = false;
      for (auto &kv : inModel) {
        // (A value with none in the model: not cloned, or gone already.)
        if (!kv.second)
          continue;
        auto *op = kv.first.getDefiningOp();
        if (!op || !isPlainLogic(op) || !op->use_empty())
          continue;
        op->erase();
        kv.second = Value();
        changed = true;
      }
    }
    logic.erase();
  }
#endif
}

} // namespace
