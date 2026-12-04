//===- UnionAlternatives.cpp - one design for every value of an enable ----===//
//
// Part of the foldsim project, under the Apache License v2.0 with LLVM Exceptions.
// See https://llvm.org/LICENSE.txt for license information.
// SPDX-License-Identifier: Apache-2.0 WITH LLVM-exception
//
//===----------------------------------------------------------------------===//
//
// foldsim-union-alternatives (FoldScout): a parameter that flips a generate
// condition -- a unit present or absent, a unit of another body, a module
// with other ports, a different number of instances of another kind -- as a
// run-time input of one simulator. Such a parameter is not a bound on
// anything: each value is another circuit. So each value's circuit is built,
// and a value selects which one the simulator is.
//
// The pass works on the design flat but for its classes (each a module of
// its own, its instances in the top or in another class), as foldsim writes
// it to flat.mlir, at every value: this module's, and the others' from files.
// Scope is the smallest one the class structure allows:
//
//   - a module that is the same at every value it is in (the same text, and
//     every class it holds the same too) stays one module: a class whose
//     body does not follow the parameter costs nothing more;
//   - any other module becomes one module of the ports of every value (a
//     port of one name has one type, else the pass refuses by name) and an
//     input `foldscout_<param>`, the selected value. Its body is the body of
//     every value side by side; each output is the selected value's;
//   - in such a module, the class instances of one name and one module at
//     several values are one instance, each input the selected value's drive
//     (a select, where the values drive it differently); an instance of a
//     name or module that the other values do not have is an instance of its
//     own, renamed <name>__<param>_<values> where the name would clash;
//   - the top keeps its ports (they must be the same at every value) and
//     takes the selected value from a module `foldscout_sel_<param>` of one
//     instance, its input tied to `value`: a class whose input the fold
//     feeds from the simulator's input param_<param> (runtime-inputs), held
//     from before the target's reset.
//
// Why it is exact. Fix the input at a value v for the whole run. Then, by
// induction over the modules from the classes up: a module the same at
// every value is v's; a united module's outputs are its v-body's outputs; its
// v-body reads only its own ports, its own state and the outputs of the
// instances v has, and each of those instances takes v's drive on each of
// its inputs. So the v-body and its instances compute what v's module does,
// cycle for cycle, from the same state; the other values' bodies and
// instances compute something too, but nothing that v's logic or a design
// output reads. foldsim-bind-alternative makes that a check rather than an
// argument: the united design with the input a constant v, the other
// values' instances and ports taken off (a placeholder that the
// canonicalizer does not remove stands for what read them, so a read that
// survives shows), and the canonicalizer and foldsim-remove-dead-state
// after it, must print as v's own elaboration does.
//
// State. The other values' state is never read while v is selected, and the
// fold resets it with v's: a switch of value is a configuration change,
// applied only while the target is held in reset (the shell's configuration
// registers), so the target restarts from its reset state at the new value.
//
// Cost. Every value's differing modules occupy the FPGA side by side, and
// every value's instances take their positions in the frame: the united
// design is the sum of what the values do not share.
//
//===----------------------------------------------------------------------===//

#include "foldsim/Passes.h"
#include "circt/Dialect/Comb/CombOps.h"
#include "circt/Dialect/HW/HWAttributes.h"
#include "circt/Dialect/HW/HWOps.h"
#include "circt/Dialect/HW/HWTypes.h"
#include "circt/Dialect/SV/SVDialect.h"
#include "circt/Dialect/Seq/SeqOps.h"
#include "mlir/IR/BuiltinOps.h"
#include "mlir/IR/IRMapping.h"
#include "mlir/IR/ImplicitLocOpBuilder.h"
#include "mlir/Parser/Parser.h"
#include "mlir/Pass/Pass.h"
#include "mlir/Pass/PassManager.h"
#include "mlir/Pass/PassRegistry.h"
#include "mlir/Transforms/Passes.h"
#include "llvm/ADT/StringExtras.h"
#include "llvm/Support/JSON.h"
#include "llvm/Support/MemoryBuffer.h"
#include "llvm/Support/raw_ostream.h"
#include <functional>
#include <map>
#include <set>

namespace foldsim {
#define GEN_PASS_DEF_UNIONALTERNATIVES
#define GEN_PASS_DEF_BINDALTERNATIVE
#define GEN_PASS_DEF_TIESELECTOR
#define GEN_PASS_DEF_UNIONSCHEDULES
#include "foldsim/Passes.h.inc"
} // namespace foldsim

using namespace mlir;
using namespace circt;

namespace {

constexpr StringLiteral kUnion = "foldscout.union";
constexpr StringLiteral kValues = "foldscout.values";
constexpr StringLiteral kInputs = "foldscout.inputs";
constexpr StringLiteral kOutputs = "foldscout.outputs";
constexpr StringLiteral kInputTypes = "foldscout.input_types";
constexpr StringLiteral kOutputTypes = "foldscout.output_types";
constexpr StringLiteral kName = "foldscout.name";
constexpr StringLiteral kSelector = "foldscout.selector";
constexpr StringLiteral kNarrow = "foldscout.narrow";

/// A module's text, without locations: two modules of one text are the same.
std::string textOf(Operation *op) {
  std::string text;
  llvm::raw_string_ostream os(text);
  op->print(os, OpPrintingFlags().elideLargeElementsAttrs(1u << 30));
  return text;
}

ArrayAttr keysAttr(MLIRContext *ctx, ArrayRef<uint64_t> keys) {
  SmallVector<Attribute> out;
  for (auto k : keys)
    out.push_back(IntegerAttr::get(IntegerType::get(ctx, 64), k));
  return ArrayAttr::get(ctx, out);
}

bool hasKey(ArrayAttr keys, uint64_t key) {
  for (auto k : keys.getAsRange<IntegerAttr>())
    if (k.getValue().getZExtValue() == key)
      return true;
  return false;
}

/// A value of `type` that no canonicalization folds: it stands for what is
/// gone, and must not survive into logic that is read.
Value placeholder(OpBuilder &b, Location loc, Type type) {
  return UnrealizedConversionCastOp::create(b, loc, TypeRange{type}, ValueRange{}).getResult(0);
}

/// Zero of `type` (an input that no value drives); null if there is none.
Value zeroOf(OpBuilder &b, Location loc, Type type) {
  if (auto it = dyn_cast<IntegerType>(type))
    return hw::ConstantOp::create(b, loc, APInt::getZero(it.getWidth()));
  int64_t bits = hw::getBitWidth(type);
  if (bits <= 0)
    return {};
  auto zero = hw::ConstantOp::create(b, loc, APInt::getZero(bits));
  return hw::BitcastOp::create(b, loc, type, zero);
}

/// The type that holds both `a` and `b` zero-extended: the wider of two
/// integers, an array of the same size of its elements' such type; null for
/// any other pair of different types.
Type widest(Type a, Type b) {
  if (a == b)
    return a;
  auto ia = dyn_cast<IntegerType>(a), ib = dyn_cast<IntegerType>(b);
  if (ia && ib)
    return ia.getWidth() >= ib.getWidth() ? a : b;
  auto aa = dyn_cast<hw::ArrayType>(a), ab = dyn_cast<hw::ArrayType>(b);
  if (aa && ab && aa.getNumElements() == ab.getNumElements())
    if (auto e = widest(aa.getElementType(), ab.getElementType()))
      return hw::ArrayType::get(e, aa.getNumElements());
  return {};
}

/// `v` as `to` (widest's relation): integers zero-extended or their low bits
/// taken, arrays element by element.
Value convert(OpBuilder &b, Location loc, Value v, Type to) {
  Type from = v.getType();
  if (from == to)
    return v;
  if (auto it = dyn_cast<IntegerType>(to)) {
    unsigned w = cast<IntegerType>(from).getWidth();
    if (it.getWidth() > w) {
      auto zeros = hw::ConstantOp::create(b, loc, APInt::getZero(it.getWidth() - w));
      return comb::ConcatOp::create(b, loc, ValueRange{zeros, v});
    }
    return comb::ExtractOp::create(b, loc, to, v, 0);
  }
  auto at = cast<hw::ArrayType>(to);
  unsigned n = at.getNumElements();
  unsigned bits = llvm::Log2_64_Ceil(n);
  SmallVector<Value> elements;
  for (unsigned i = n; i-- > 0;) {
    auto index = hw::ConstantOp::create(b, loc, APInt(bits, i));
    auto element = hw::ArrayGetOp::create(b, loc, v, index);
    elements.push_back(convert(b, loc, element, at.getElementType()));
  }
  return hw::ArrayCreateOp::create(b, loc, elements);
}

struct Port {
  std::string name;
  Type type;
  SmallVector<uint64_t> keys; // the values that have it
  std::map<uint64_t, Type> typeAt; // its type at each of them (narrower ones zero-extended)
};

/// One value's design.
struct Alternative {
  uint64_t key;
  ModuleOp top;
  std::map<std::string, hw::HWModuleOp> modules;
};

struct Union {
  ModuleOp top;
  std::string param, topName;
  SmallVector<Alternative> alts;
  unsigned selBits = 1;
  std::string error;
  // Each module's name: whether it is the same at every value it is in.
  std::map<std::string, bool> same;
  // The modules made, by name.
  std::map<std::string, hw::HWModuleOp> made;
  // The order in which modules were made (children first).
  SmallVector<std::string> order;
  llvm::json::Array report;
  // Each united module's state of one name that its values do not all
  // share (the report's `apart`).
  std::map<std::string, llvm::json::Array> apartOf;
  // The modules united.
  std::set<std::string> united;
  // (follow: what the count's largest value made.) The modules united there,
  // and each module's groups of values split apart there.
  std::set<std::string> uniteAlways;
  std::map<std::string, SmallVector<std::set<uint64_t>>> splitAlways;
  // (follow-state: the state of one name that the count's largest value did
  // not share between all the values that have it -- a memory whose words
  // have other bits at some values there, which are the same bits at a
  // smaller count: module -> "<kind>:<name>" -> the groups of values that
  // shared one there. Such state is shared here as it was there and no
  // further, so that which state the values share does not follow the count.)
  std::map<std::string, std::map<std::string, SmallVector<std::set<uint64_t>>>> stateAlways;
  /// Whether the state `what` ("<kind>:<name>") of module `name` may be one
  /// for the values `keys` here: unless the largest value kept it apart.
  bool mayShare(const std::string &name, const std::string &what, const std::set<uint64_t> &keys) const {
    auto mod = stateAlways.find(name);
    if (mod == stateAlways.end())
      return true;
    auto it = mod->second.find(what);
    return it == mod->second.end() || llvm::is_contained(it->second, keys);
  }

  bool fail(const Twine &why) {
    error = why.str();
    return false;
  }

  SmallVector<uint64_t> keysOf(StringRef name) const {
    SmallVector<uint64_t> keys;
    for (auto &alt : alts)
      if (alt.modules.count(name.str()))
        keys.push_back(alt.key);
    return keys;
  }

  /// The module names `module`'s instances name.
  static SmallVector<std::string> childrenOf(hw::HWModuleOp module) {
    SmallVector<std::string> out;
    module.walk([&](hw::InstanceOp inst) { out.push_back(inst.getModuleName().str()); });
    return out;
  }

  bool isSame(const std::string &name) {
    auto it = same.find(name);
    if (it != same.end())
      return it->second;
    same[name] = true; // (no recursion through a cycle of instances)
    bool result = true;
    std::string first;
    for (auto &alt : alts) {
      auto at = alt.modules.find(name);
      if (at == alt.modules.end())
        continue;
      for (auto &child : childrenOf(at->second))
        if (!isSame(child))
          result = false;
      std::string text = textOf(at->second);
      if (first.empty())
        first = std::move(text);
      else if (text != first)
        result = false;
    }
    if (name == topName || uniteAlways.count(name))
      result = false;
    same[name] = result;
    return result;
  }

  /// The module of `name` in this design: made, or present (the same at
  /// every value) and cloned in where this value has none.
  hw::HWModuleOp moduleIn(const std::string &name) {
    auto it = made.find(name);
    if (it != made.end())
      return it->second;
    return {};
  }

  Value selectBy(OpBuilder &b, Location loc, Value sel, ArrayRef<std::pair<uint64_t, Value>> drives,
                 Type type, const Twine &what) {
    if (drives.empty()) {
      Value zero = zeroOf(b, loc, type);
      if (!zero)
        fail(what + ": no value drives it, and it has no zero");
      return zero;
    }
    bool one = llvm::all_of(drives, [&](auto &d) { return d.second == drives[0].second; });
    if (one)
      return drives[0].second;
    if (!isa<IntegerType>(type) && hw::getBitWidth(type) <= 0) {
      fail(what + ": driven differently at different values, and of a type a select does not take (" +
           llvm::formatv("{0}", type).str() + ")");
      return {};
    }
    Value acc = drives.back().second;
    for (auto &[key, value] : llvm::reverse(drives.drop_back())) {
      auto k = hw::ConstantOp::create(b, loc, APInt(selBits, key));
      auto eq = comb::ICmpOp::create(b, loc, comb::ICmpPredicate::eq, sel, k);
      acc = comb::MuxOp::create(b, loc, eq, value, acc);
    }
    return acc;
  }


  /// The united module `name`, made after the modules its instances name.
  bool unite(const std::string &name) {
    auto *ctx = top.getContext();
    SmallVector<std::pair<Alternative *, hw::HWModuleOp>> versions;
    for (auto &alt : alts) {
      auto at = alt.modules.find(name);
      if (at != alt.modules.end())
        versions.push_back({&alt, at->second});
    }
    bool isTop = name == topName;
    // The ports: every value's, by name.
    SmallVector<Port> ins, outs;
    std::map<std::string, unsigned> inAt, outAt;
    auto typeError = [&](StringRef dir, StringRef port, Type a, uint64_t ka, Type b, uint64_t kb) {
      return fail((isTop ? "the design's " : name + ": ") + dir + " '" + port + "' is " +
                  llvm::formatv("{0}", a).str() + " at " + param + "=" + Twine(ka) + " and " +
                  llvm::formatv("{0}", b).str() + " at " + param + "=" + Twine(kb) +
                  (isTop ? " (its ports must be the same at every value)" : ""));
    };
    // (In the order the first value that has each port lists it, inputs and
    // outputs mixed as a module's type has them.)
    SmallVector<std::pair<bool, unsigned>> portOrder;
    for (auto &[alt, mod] : versions) {
      for (auto &port : mod.getPortList()) {
        bool input = port.dir == hw::ModulePort::Direction::Input;
        auto &list = input ? ins : outs;
        auto [it, fresh] = (input ? inAt : outAt).try_emplace(port.getName().str(), list.size());
        if (fresh) {
          portOrder.push_back({input, unsigned(list.size())});
          list.push_back({port.getName().str(), port.type, {}, {}});
        } else if (auto w = widest(list[it->second].type, port.type); w && !isTop) {
          list[it->second].type = w;
        } else if (list[it->second].type != port.type) {
          return typeError(input ? "input" : "output", port.getName(), list[it->second].type,
                           list[it->second].keys.front(), port.type, alt->key);
        }
        list[it->second].keys.push_back(alt->key);
        list[it->second].typeAt[alt->key] = port.type;
      }
    }
    if (isTop) {
      for (auto &p : ins)
        if (p.keys.size() != alts.size()
        )
          return fail("the design's input '" + p.name + "' is at " + param + "=" +
                      llvm::join(llvm::map_range(p.keys, [](auto k) { return std::to_string(k); }), ",") +
                      " only (its ports must be the same at every value)");
      for (auto &p : outs)
        if (p.keys.size() != alts.size())
          return fail("the design's output '" + p.name + "' is at " + param + "=" +
                      llvm::join(llvm::map_range(p.keys, [](auto k) { return std::to_string(k); }), ",") +
                      " only (its ports must be the same at every value)");
    }
    std::string selName = "foldscout_" + param;
    if (inAt.count(selName))
      return fail(name + ": an input is named '" + selName + "' already");
    SmallVector<hw::PortInfo> ports;
    for (auto [input, i] : portOrder) {
      auto &p = input ? ins[i] : outs[i];
      ports.push_back({{StringAttr::get(ctx, p.name), p.type,
                        input ? hw::ModulePort::Direction::Input : hw::ModulePort::Direction::Output}});
    }
    if (!isTop)
      ports.push_back({{StringAttr::get(ctx, selName), IntegerType::get(ctx, selBits),
                        hw::ModulePort::Direction::Input}});
    OpBuilder tb(ctx);
    tb.setInsertionPointToEnd(top.getBody());
    auto first = versions.front().second;
    auto unit = hw::HWModuleOp::create(tb, first.getLoc(), StringAttr::get(ctx, name + "__union"),
                                       ports);
    // The module attributes of the first value (a netlist, a lane cell).
    for (auto attr : first->getDiscardableAttrs())
      unit->setAttr(attr.getName(), attr.getValue());
    Block *body = unit.getBodyBlock();
    auto output = cast<hw::OutputOp>(body->getTerminator());
    OpBuilder b(ctx);
    b.setInsertionPoint(output);
    Location loc = unit.getLoc();
    Value sel;
    if (isTop) {
      // The selector: a class of one instance, its input tied to this value.
      std::string selModule = "foldscout_sel_" + param;
      auto selPorts = SmallVector<hw::PortInfo>{
          {{StringAttr::get(ctx, "v"), IntegerType::get(ctx, selBits), hw::ModulePort::Direction::Input}},
          {{StringAttr::get(ctx, "q"), IntegerType::get(ctx, selBits), hw::ModulePort::Direction::Output}}};
      OpBuilder sb(ctx);
      sb.setInsertionPoint(unit);
      auto selMod = hw::HWModuleOp::create(sb, loc, StringAttr::get(ctx, selModule), selPorts);
      selMod->setAttr(kSelector, StringAttr::get(ctx, param));
      SmallVector<uint64_t> every;
      for (auto &alt : alts)
        every.push_back(alt.key);
      selMod->setAttr("foldscout.keys", keysAttr(ctx, every));
      cast<hw::OutputOp>(selMod.getBodyBlock()->getTerminator())
          .getOutputsMutable()
          .assign(selMod.getBodyBlock()->getArgument(0));
      auto tied = hw::ConstantOp::create(b, loc, APInt(selBits, alts.front().key));
      auto inst = hw::InstanceOp::create(b, loc, selMod, StringAttr::get(ctx, selModule),
                                         ArrayRef<Value>{tied});
      sel = inst.getResult(0);
    } else {
      sel = body->getArgument(ins.size());
    }
    // The instances: one of a name and a module at every value that has it.
    struct Group {
      std::string name, module;
      SmallVector<std::pair<Alternative *, hw::InstanceOp>> at;
      hw::InstanceOp made;
    };
    SmallVector<Group> groups;
    std::map<std::pair<std::string, std::string>, unsigned> groupAt;
    for (auto &version : versions)
      version.second.walk([&, alt = version.first](hw::InstanceOp inst) {
        auto key = std::make_pair(inst.getInstanceName().str(), inst.getModuleName().str());
        auto [it, fresh] = groupAt.try_emplace(key, groups.size());
        if (fresh)
          groups.push_back({key.first, key.second, {}, {}});
        groups[it->second].at.push_back({alt, inst});
      });
    std::map<std::string, unsigned> names;
    for (auto &g : groups)
      ++names[g.name];
    llvm::json::Array instances;
    for (auto &g : groups) {
      auto child = made.count(g.module) ? made[g.module] : hw::HWModuleOp();
      Operation *childOp = child ? child.getOperation() : nullptr;
      if (!childOp) {
        // A module that is not one of the design's (an extern): the same at
        // every value, by the instance's own types.
        childOp = SymbolTable::lookupSymbolIn(top, g.module);
        if (!childOp)
          return fail(name + ": instance '" + g.name + "' of '" + g.module + "', which is not in the design");
      }
      SmallVector<uint64_t> keys;
      for (auto &[alt, inst] : g.at)
        keys.push_back(alt->key);
      std::string instName = g.name;
      if (names[g.name] > 1)
        instName += "__" + param + "_" +
                    llvm::join(llvm::map_range(keys, [](auto k) { return std::to_string(k); }), "_");
      auto mod = cast<hw::HWModuleLike>(childOp);
      SmallVector<Value> operands;
      for (auto type : mod.getInputTypes())
        operands.push_back(placeholder(b, loc, type));
      auto proto = g.at.front().second;
      auto inst = hw::InstanceOp::create(b, loc, childOp, StringAttr::get(ctx, instName), operands,
                                         proto.getParametersAttr(), proto.getInnerSymAttr());
      for (auto attr : proto->getDiscardableAttrs())
        inst->setAttr(attr.getName(), attr.getValue());
      inst->setAttr(kValues, keysAttr(ctx, keys));
      if (instName != g.name)
        inst->setAttr(kName, StringAttr::get(ctx, g.name));
      g.made = inst;
      instances.push_back(llvm::json::Object{
          {"name", g.name}, {"module", g.module}, {"values", llvm::json::Array(keys)}});
    }
    // Each value's body, its instances' results the instances made.
    SmallVector<IRMapping> maps(versions.size());
    // A widened port read at a value of a narrower type is its low bits;
    // the bits above are zero at that value (its drive there was zero-
    // extended), so where the value passes it on unchanged to a port of the
    // wide type, the wide value is the same and no select is needed.
    DenseMap<Value, Value> narrowedFrom;
    auto narrow = [&](Value wide, Type to) {
      Value v = convert(b, loc, wide, to);
      if (v != wide)
        narrowedFrom[v] = wide;
      return v;
    };
    auto widen = [&](Value v, Type to) {
      auto it = narrowedFrom.find(v);
      if (it != narrowedFrom.end() && it->second.getType() == to)
        return it->second;
      return convert(b, loc, v, to);
    };
    SmallVector<Operation *> cloned;
    SmallVector<llvm::DenseSet<Operation *>> clonedOf(versions.size());
    for (auto [v, version] : llvm::enumerate(versions)) {
      auto &[alt, mod] = version;
      auto &map = maps[v];
      for (auto [i, arg] : llvm::enumerate(mod.getBodyBlock()->getArguments()))
        map.map(arg, narrow(body->getArgument(inAt[mod.getInputName(i).str()]), arg.getType()));
      for (auto &g : groups)
        for (auto &[a, inst] : g.at) {
          if (a != alt)
            continue;
          auto made = g.made;
          for (auto [r, result] : llvm::enumerate(inst.getResults())) {
            StringRef out = inst.getOutputName(r);
            std::optional<unsigned> at;
            for (unsigned k = 0; k < made.getNumResults(); ++k)
              if (made.getOutputName(k) == out)
                at = k;
            if (!at)
              return fail(name + ": instance '" + g.name + "' has no output '" + out + "' in the united '" +
                          g.module + "'");
            map.map(result, narrow(made.getResult(*at), result.getType()));
          }
        }
      for (auto &op : mod.getBodyBlock()->without_terminator()) {
        if (isa<hw::InstanceOp>(op))
          continue;
        cloned.push_back(b.clone(op, map));
        clonedOf[v].insert(cloned.back());
      }
    }
    // (A body is a graph: an operand defined further on is mapped now.)
    for (auto *op : cloned)
      op->walk([&](Operation *inner) {
        for (auto &operand : inner->getOpOperands())
          for (auto &map : maps)
            if (auto to = map.lookupOrNull(operand.get())) {
              operand.set(to);
              break;
            }
      });
    // State shared between the values: a register of one name and type in
    // several values' bodies is one register, its next value the selected
    // value's (and its reset value, where they differ), so that logic the
    // values have alike over it is one too (canonicalize and cse merge it:
    // a body that differs in a few cones costs those cones). Exact: while v
    // is selected the register is v's (its next value v's), the other
    // values' logic over it is read by nothing v reads, and a switch of
    // value is made in reset, from which v's register starts as v's does.
    // A memory of one name and type (and the same latencies, read-under-write
    // and write-under-write, no initial contents) likewise: one memory, its
    // k-th write port the selected value's k-th (none at a value with fewer:
    // its enable false there), its reads each value's own. While v is
    // selected it is written as v's is and read as v's is; what it holds
    // from before a switch is what v's own would hold from v's last run, a
    // memory's contents the reset does not set either way.
    {
      DenseMap<Value, Value> sharedAs;
      DenseMap<Operation *, uint64_t> keyOf;
      for (auto [v, version] : llvm::enumerate(versions))
        for (auto *op : clonedOf[v])
          keyOf[op] = version.first->key;
      std::map<std::tuple<std::string, const void *, bool, bool>, SmallVector<std::pair<uint64_t, seq::FirRegOp>>>
          regsOf;
      std::map<std::pair<std::string, const void *>, SmallVector<std::pair<uint64_t, seq::FirMemOp>>> memsOf;
      SmallVector<seq::FirMemOp> allMems;
      for (auto *op : cloned) {
        if (auto mem = dyn_cast<seq::FirMemOp>(op)) {
          allMems.push_back(mem);
          if (mem.getName() && !mem.getName()->empty() && !mem.getInnerSymAttr() && !mem.getInitAttr())
            memsOf[{mem.getName()->str(), mem.getType().getAsOpaquePointer()}].push_back({keyOf[op], mem});
          continue;
        }
        auto reg = dyn_cast<seq::FirRegOp>(op);
        if (!reg || reg.getName().empty() || reg.getInnerSymAttr() || hw::getBitWidth(reg.getType()) <= 0)
          continue;
        // (Integers of one name whatever their widths: the widest holds the
        // others zero-extended.)
        const void *type = isa<IntegerType>(reg.getType()) ? nullptr : reg.getType().getAsOpaquePointer();
        regsOf[{reg.getName().str(), type, bool(reg.getReset()), reg.getIsAsync()}].push_back({keyOf[op], reg});
      }
      // (Several of a name at a value -- an array the frontend split in its
      // elements, each a register of the array's name -- are shared element
      // by element where every value that has the name has as many: the k-th
      // of each value's, in body order (the order the elements are made in,
      // the same at every value), one register where they are of one type.
      // Exact for any pairing, by the argument above: while v is selected
      // each register is one of v's and nothing of another value's is read.
      // Of other counts at different values, each value's stay its own.)
      // (What is shared of each name, for the report: the state of a name
      // that not all the values that have it share is listed with the
      // groups that do -- `apart` --, which a smaller value of a count
      // beside this enable then follows (follow-state).)
      std::map<std::string, std::pair<std::multiset<uint64_t>, SmallVector<std::set<uint64_t>>>> sharing;
      for (auto &[what, all] : regsOf)
        for (auto &[key, reg] : all)
          sharing["reg:" + std::get<0>(what)].first.insert(key);
      for (auto &[what, mems] : memsOf)
        for (auto &[key, mem] : mems)
          sharing["mem:" + what.first].first.insert(key);
      SmallVector<SmallVector<std::pair<uint64_t, seq::FirRegOp>>> tuples;
      for (auto &[what, all] : regsOf) {
        std::map<uint64_t, SmallVector<seq::FirRegOp>> perKey;
        for (auto &[key, reg] : all)
          perKey[key].push_back(reg);
        if (perKey.size() < 2)
          continue;
        size_t count = perKey.begin()->second.size();
        if (llvm::any_of(perKey, [&](auto &kv) { return kv.second.size() != count; }))
          continue;
        for (size_t k = 0; k < count; ++k) {
          SmallVector<std::pair<uint64_t, seq::FirRegOp>> tuple;
          for (auto &[key, list] : perKey)
            tuple.push_back({key, list[k]});
          if (count > 1 && llvm::any_of(tuple, [&](auto &x) { return x.second.getType() != tuple[0].second.getType(); }))
            continue;
          tuples.push_back(std::move(tuple));
        }
      }
      for (auto &regs : tuples) {
        // (One a value, the same clock, reset and preset; of other widths,
        // none preset. The widest kept: a narrower value's register is its
        // low bits, the bits above zero from its reset on at that value and
        // read by nothing of it.)
        llvm::stable_sort(regs, [](auto &x, auto &y) {
          return hw::getBitWidth(x.second->getResult(0).getType()) > hw::getBitWidth(y.second->getResult(0).getType());
        });
        auto first = regs.front().second;
        Type wide = first.getType();
        bool same = true;
        std::set<uint64_t> seen;
        for (auto &[key, reg] : regs)
          same &= seen.insert(key).second && reg.getClk() == first.getClk() &&
                  reg.getReset() == first.getReset() && reg.getPresetAttr() == first.getPresetAttr() &&
                  (reg.getType() == wide || !reg.getPresetAttr());
        if (!same || !mayShare(name, "reg:" + first.getName().str(), seen))
          continue;
        sharing["reg:" + first.getName().str()].second.push_back(seen);
        SmallVector<std::pair<uint64_t, Value>> nexts, resets;
        for (auto &[key, reg] : regs) {
          nexts.push_back({key, convert(b, loc, reg.getNext(), wide)});
          if (reg.getReset())
            resets.push_back({key, convert(b, loc, reg.getResetValue(), wide)});
        }
        Value next = selectBy(b, loc, sel, nexts, first.getType(), name + ": register");
        Value rv = first.getReset() ? selectBy(b, loc, sel, resets, first.getType(), name + ": register") : Value();
        if (!next || (first.getReset() && !rv))
          return false;
        first.getNextMutable().assign(next);
        if (rv)
          first.getResetValueMutable().assign(rv);
        // (The values it is narrower at, for the check: foldsim-bind-alternative
        // takes it back to that width where nothing reads the bits above.)
        SmallVector<NamedAttribute> narrow;
        for (auto &[key, reg] : regs)
          if (reg.getType() != wide)
            narrow.push_back(NamedAttribute(StringAttr::get(ctx, std::to_string(key)),
                                            b.getI64IntegerAttr(hw::getBitWidth(reg.getType()))));
        if (!narrow.empty())
          first->setAttr(kNarrow, DictionaryAttr::get(ctx, narrow));
        for (auto &[key, reg] : llvm::drop_begin(regs)) {
          Value as = convert(b, loc, first.getResult(), reg.getType());
          reg.getResult().replaceAllUsesWith(as);
          sharedAs[reg.getResult()] = as;
          reg->erase();
        }
      }
      SmallVector<SmallVector<std::pair<uint64_t, seq::FirMemOp>>> memGroups;
      for (auto &[what, mems] : memsOf)
        if (mems.size() >= 2)
          memGroups.push_back(mems);
      for (auto &mems : memGroups) {
        auto first = mems.front().second;
        // (One a value, the same attributes; ports of write or read alone, on one clock.)
        bool same = true;
        std::set<uint64_t> seen;
        Value clock;
        std::map<uint64_t, SmallVector<seq::FirMemWriteOp>> writes;
        auto attrsBut = [](seq::FirMemOp mem) {
          SmallVector<NamedAttribute> attrs;
          for (auto attr : mem->getAttrs())
            if (attr.getName() != "name")
              attrs.push_back(attr);
          return attrs;
        };
        // (The address: the widest of the members' ports'; a narrower one
        // zero-extended, its rows the same.)
        Type addrType;
        for (auto &[key, mem] : mems)
          for (auto *user : mem->getUsers()) {
            Value addr;
            if (auto w = dyn_cast<seq::FirMemWriteOp>(user))
              addr = w.getAddress();
            else if (auto r = dyn_cast<seq::FirMemReadOp>(user))
              addr = r.getAddress();
            if (addr && (!addrType || hw::getBitWidth(addr.getType()) > hw::getBitWidth(addrType)))
              addrType = addr.getType();
          }
        for (auto &[key, mem] : mems) {
          same &= seen.insert(key).second && attrsBut(mem) == attrsBut(first) &&
                  mem.getType().getWidth() == first.getType().getWidth() &&
                  mem.getType().getMaskWidth() == first.getType().getMaskWidth() &&
                  mem.getType().getDepth() <= first.getType().getDepth();
          for (auto *user : mem->getUsers()) {
            if (isa<seq::FirMemReadWriteOp>(user))
              same = false;
            Value clk;
            if (auto w = dyn_cast<seq::FirMemWriteOp>(user)) {
              writes[key].push_back(w);
              clk = w.getClk();
            } else if (auto r = dyn_cast<seq::FirMemReadOp>(user)) {
              clk = r.getClk();
            }
            if (clk && clock && clk != clock)
              same = false;
            if (clk)
              clock = clk;
          }
        }
        // (follow-state: by the first's name; memories of other names are
        // one in a union of schedules alone, which follows nothing.)
        std::string what = "mem:" + (first.getName() ? first.getName()->str() : std::string());
        if (!same || !mayShare(name, what, seen))
          continue;
        sharing[what].second.push_back(seen);
        // (A value's write ports in its body's order.)
        DenseMap<Operation *, unsigned> order;
        for (auto [i, op] : llvm::enumerate(cloned))
          order[op] = i;
        size_t most = 0;
        for (auto &[key, list] : writes) {
          llvm::sort(list, [&](auto x, auto y) { return order.lookup(x) < order.lookup(y); });
          most = std::max(most, list.size());
        }
        auto one = [&](unsigned width, bool bit) {
          return hw::ConstantOp::create(b, loc, bit ? APInt::getAllOnes(width) : APInt::getZero(width)).getResult();
        };
        for (size_t k = 0; k < most; ++k) {
          SmallVector<std::pair<uint64_t, Value>> addrs, datas, enables, masks;
          seq::FirMemWriteOp port;
          for (auto &[key, mem] : mems) {
            auto &list = writes[key];
            if (k >= list.size()) {
              enables.push_back({key, one(1, false)});
              continue;
            }
            auto w = list[k];
            port = port ? port : w;
            addrs.push_back({key, convert(b, loc, w.getAddress(), addrType)});
            datas.push_back({key, w.getData()});
            enables.push_back({key, w.getEnable() ? Value(w.getEnable()) : one(1, true)});
            if (auto mt = first.getType(); mt.getMaskWidth())
              masks.push_back({key, w.getMask() ? Value(w.getMask()) : one(*mt.getMaskWidth(), true)});
          }
          Value addr = selectBy(b, loc, sel, addrs, addrType, name + ": memory write");
          Value data = selectBy(b, loc, sel, datas, port.getData().getType(), name + ": memory write");
          Value enable = selectBy(b, loc, sel, enables, b.getI1Type(), name + ": memory write");
          Value mask = masks.empty() ? Value()
                                     : selectBy(b, loc, sel, masks, masks.front().second.getType(),
                                                name + ": memory write");
          if (!addr || !data || !enable || (!masks.empty() && !mask))
            return false;
          seq::FirMemWriteOp::create(b, loc, first, addr, port.getClk(), enable, data, mask);
        }
        for (auto &[key, list] : writes)
          for (auto w : list)
            w->erase();
        for (auto &[key, mem] : llvm::drop_begin(mems)) {
          mem.getResult().replaceAllUsesWith(first.getResult());
          sharedAs[mem.getResult()] = first.getResult();
          mem->erase();
        }
      }
      for (auto &[what, entry] : sharing) {
        auto &[have, groups] = entry;
        std::set<uint64_t> keys(have.begin(), have.end());
        size_t shared = 0;
        bool whole = true;
        for (auto &group : groups) {
          shared += group.size();
          whole &= group == keys;
        }
        if (keys.size() < 2 || (whole && shared == have.size()))
          continue;
        llvm::json::Array lists;
        for (auto &group : groups)
          lists.push_back(llvm::json::Array(SmallVector<int64_t>(group.begin(), group.end())));
        auto [kind, state] = StringRef(what).split(':');
        apartOf[name].push_back(
            llvm::json::Object{{"kind", kind.str()}, {"state", state.str()}, {"shared", std::move(lists)}});
      }
      // (What the values' outputs and instance drives are looked up in: the
      // state taken out is the one kept.)
      for (auto &map : maps) {
        SmallVector<std::pair<Value, Value>> moved;
        for (auto &[from, to] : map.getValueMap())
          if (auto it = sharedAs.find(to); it != sharedAs.end())
            moved.push_back({from, it->second});
        for (auto &[from, to] : moved)
          map.map(from, to);
      }
    }
    // The instances' inputs: the selected value's drive.
    for (auto &g : groups) {
      auto made = g.made;
      for (unsigned i = 0; i < made.getNumOperands(); ++i) {
        StringRef in = made.getInputName(i);
        Value drive;
        // A united class: its selected value tied to this value's, which
        // the fold feeds from the simulator's input as it does the top's
        // selector (runtime-inputs): an input of the simulator makes no
        // output late, where a link from the selector would make each
        // output it selects late.
        if (in == selName && united.count(g.module))
          drive = hw::ConstantOp::create(b, loc, APInt(selBits, alts.front().key));
        if (!drive) {
          SmallVector<std::pair<uint64_t, Value>> drives;
          for (auto &[alt, inst] : g.at) {
            Alternative *of = alt;
            unsigned v = unsigned(llvm::find_if(versions, [&](auto &x) { return x.first == of; }) -
                                  versions.begin());
            for (unsigned k = 0; k < inst.getNumOperands(); ++k)
              if (inst.getInputName(k) == in)
                drives.push_back({alt->key, widen(maps[v].lookupOrDefault(inst.getOperand(k)),
                                                  made.getOperand(i).getType())});
          }
          drive = selectBy(b, loc, sel, drives, made.getOperand(i).getType(),
                           name + ": input '" + in + "' of instance '" + g.name + "'");
          if (!drive)
            return false;
        }
        auto *old = made.getOperand(i).getDefiningOp();
        made.setOperand(i, drive);
        if (old && old->use_empty())
          old->erase();
      }
    }
    // The outputs: the selected value's.
    SmallVector<Value> results;
    for (auto &p : outs) {
      SmallVector<std::pair<uint64_t, Value>> drives;
      for (auto [v, version] : llvm::enumerate(versions)) {
        auto &[alt, mod] = version;
        auto out = cast<hw::OutputOp>(mod.getBodyBlock()->getTerminator());
        for (unsigned k = 0; k < mod.getNumOutputPorts(); ++k)
          if (mod.getOutputName(k) == p.name)
            drives.push_back({alt->key, widen(maps[v].lookupOrDefault(out.getOperand(k)), p.type)});
      }
      Value drive = selectBy(b, loc, sel, drives, p.type, name + ": output '" + p.name + "'");
      if (!drive)
        return false;
      results.push_back(drive);
    }
    output.getOutputsMutable().assign(results);
    // Inner symbols the values share: renamed but for the first's.
    std::set<std::string> syms;
    unit.walk([&](Operation *op) {
      auto sym = op->getAttrOfType<hw::InnerSymAttr>("inner_sym");
      if (!sym || !sym.getSymName())
        return;
      std::string s = sym.getSymName().str();
      if (syms.insert(s).second)
        return;
      for (unsigned k = 1;; ++k) {
        std::string t = s + "__" + param + "_" + std::to_string(k);
        if (syms.insert(t).second) {
          op->setAttr("inner_sym", hw::InnerSymAttr::get(StringAttr::get(ctx, t)));
          break;
        }
      }
    });
    // What the check and the report need.
    SmallVector<uint64_t> keys = keysOf(name);
    unit->setAttr(kUnion, StringAttr::get(ctx, param));
    unit->setAttr(kValues, keysAttr(ctx, keys));
    SmallVector<Attribute> inKeys, outKeys;
    for (auto &p : ins)
      inKeys.push_back(keysAttr(ctx, p.keys));
    for (auto &p : outs)
      outKeys.push_back(keysAttr(ctx, p.keys));
    unit->setAttr(kInputs, ArrayAttr::get(ctx, inKeys));
    unit->setAttr(kOutputs, ArrayAttr::get(ctx, outKeys));
    // Each port's type at each value that has it, where one is narrower.
    auto typesOf = [&](ArrayRef<Port> list) {
      SmallVector<Attribute> out;
      for (auto &p : list) {
        SmallVector<NamedAttribute> at;
        for (auto &[k, t] : p.typeAt)
          if (t != p.type)
            at.push_back(NamedAttribute(StringAttr::get(ctx, std::to_string(k)), TypeAttr::get(t)));
        out.push_back(DictionaryAttr::get(ctx, at));
      }
      return ArrayAttr::get(ctx, out);
    };
    unit->setAttr(kInputTypes, typesOf(ins));
    unit->setAttr(kOutputTypes, typesOf(outs));
    made[name] = unit;
    order.push_back(name);
    llvm::json::Array widened;
    for (auto [input, i] : portOrder) {
      auto &p = input ? ins[i] : outs[i];
      if (llvm::any_of(p.typeAt, [&](auto &e) { return e.second != p.type; }))
        widened.push_back(p.name);
    }
    report.push_back(llvm::json::Object{{"module", name},
                                        {"united", true},
                                        {"widened", std::move(widened)},
                                        {"apart", std::move(apartOf[name])},
                                        {"values", llvm::json::Array(keys)},
                                        {"inputs", int64_t(ins.size())},
                                        {"outputs", int64_t(outs.size())},
                                        {"instances", std::move(instances)}});
    return true;
  }


  /// Every module, children first: shared ones put in place, the others
  /// united.
  bool visit(const std::string &name, std::set<std::string> &seen) {
    if (!seen.insert(name).second)
      return true;
    for (auto &alt : alts) {
      auto at = alt.modules.find(name);
      if (at == alt.modules.end())
        continue;
      for (auto &child : childrenOf(at->second))
        if (!visit(child, seen))
          return false;
    }
    SmallVector<uint64_t> keys = keysOf(name);
    if (keys.empty())
      return true; // an extern, or a module none of the values has
    if (isSame(name)) {
      // The first value's that has it, here.
      hw::HWModuleOp mod;
      for (auto &alt : alts)
        if (alt.modules.count(name)) {
          mod = alt.modules[name];
          break;
        }
      hw::HWModuleOp here = mod;
      if (mod->getParentOp() != top.getOperation()) {
        here = cast<hw::HWModuleOp>(mod->clone());
        top.getBody()->push_back(here);
      }
      if (keys.size() != alts.size())
        here->setAttr(kValues, keysAttr(top.getContext(), keys));
      made[name] = here;
      report.push_back(llvm::json::Object{
          {"module", name}, {"united", false}, {"values", llvm::json::Array(keys)}});
      return true;
    }
    united.insert(name);
    return unite(name);
  }

  /// A module whose ports have another type at another value is not one
  /// module: the values are grouped by ports that agree (each port of one
  /// name one type), and the module of every group but the first renamed
  /// <name>__<param>_<values> in its values' designs (its instances there
  /// too), the original name kept for the check. Instances of two such
  /// modules are not shared.
  bool splitConflicts() {
    std::set<std::string> names;
    for (auto &alt : alts)
      for (auto &[name, mod] : alt.modules)
        names.insert(name);
    for (auto &name : names) {
      if (name == topName)
        continue;
      SmallVector<SmallVector<Alternative *>> groups;
      SmallVector<std::map<std::pair<bool, std::string>, Type>> ports;
      for (auto &alt : alts) {
        auto at = alt.modules.find(name);
        if (at == alt.modules.end())
          continue;
        std::map<std::pair<bool, std::string>, Type> mine;
        hw::ModulePortInfo list(at->second.getPortList());
        for (auto &port : list.getInputs())
          mine[{true, port.getName().str()}] = port.type;
        for (auto &port : list.getOutputs())
          mine[{false, port.getName().str()}] = port.type;
        unsigned g = 0;
        for (; g < groups.size(); ++g)
          if (llvm::all_of(mine, [&](auto &p) {
                auto it = ports[g].find(p.first);
                return it == ports[g].end() || widest(it->second, p.second);
              }))
            break;
        if (g == groups.size()) {
          groups.emplace_back();
          ports.emplace_back();
        }
        groups[g].push_back(&alt);
        for (auto &p : mine) {
          auto [it, fresh] = ports[g].insert(p);
          if (!fresh)
            it->second = widest(it->second, p.second);
        }
      }
      // (follow: the values split apart at the count's largest value, a
      // group of their own here too, whether or not their ports agree.)
      llvm::SmallPtrSet<Alternative *, 4> followed;
      for (auto &keys : splitAlways[name]) {
        if (keys.count(alts.front().key))
          return fail("'" + name + "' split at another value of the count from this design's own: not followed");
        SmallVector<Alternative *> mine;
        for (auto &group : groups)
          llvm::erase_if(group, [&](Alternative *a) {
            if (!keys.count(a->key))
              return false;
            mine.push_back(a);
            followed.insert(a);
            return true;
          });
        llvm::erase_if(groups, [](auto &group) { return group.empty(); });
        if (!mine.empty())
          groups.push_back(std::move(mine));
      }
      for (auto &group : ArrayRef(groups).drop_front()) {
        std::string to = name + "__" + param + "_" +
                         llvm::join(llvm::map_range(group, [](auto *a) { return std::to_string(a->key); }), "_");
        for (auto *alt : group) {
          if (alt->modules.count(to))
            return fail("'" + to + "' is a module of the design at " + param + "=" + Twine(alt->key));
          auto mod = alt->modules[name];
          alt->top.walk([&](hw::InstanceOp inst) {
            if (inst.getModuleName() == name)
              inst.setModuleNameAttr(FlatSymbolRefAttr::get(top.getContext(), to));
          });
          mod.setName(to);
          mod->setAttr(kName, StringAttr::get(top.getContext(), name));
          alt->modules.erase(name);
          alt->modules[to] = mod;
        }
        report.push_back(llvm::json::Object{
            {"module", name},
            {"split", to},
            {"why", (followed.count(group.front()) ? "split so at the count's largest value, at " + param + "="
                                                    : "its ports have other types at " + param + "=") +
                        llvm::join(llvm::map_range(group, [](auto *a) { return std::to_string(a->key); }), ",")}});
      }
    }
    return true;
  }

  bool run() {
    // The modules of every value; the externs (and anything else with a
    // symbol) of the others brought here where this one has none.
    for (auto &alt : alts)
      for (auto mod : alt.top.getOps<hw::HWModuleOp>())
        alt.modules[mod.getModuleName().str()] = mod;
    if (!splitConflicts())
      return false;
    for (auto &alt : MutableArrayRef(alts).drop_front())
      for (auto &op : alt.top.getBody()->getOperations()) {
        if (isa<hw::HWModuleOp>(op))
          continue;
        auto sym = op.getAttrOfType<StringAttr>(SymbolTable::getSymbolAttrName());
        if (!sym)
          continue;
        if (auto *here = SymbolTable::lookupSymbolIn(top, sym)) {
          if (textOf(here) != textOf(&op))
            return fail("'" + sym.getValue() + "' is not the same at " + param + "=" +
                        Twine(alts.front().key) + " and " + param + "=" + Twine(alt.key));
          continue;
        }
        top.getBody()->push_back(op.clone());
      }
    for (auto &alt : alts)
      if (!alt.modules.count(topName))
        return fail("no module '" + topName + "' at " + param + "=" + Twine(alt.key));
    uint64_t most = 0;
    for (auto &alt : alts)
      most = std::max(most, alt.key);
    selBits = std::max(1u, unsigned(llvm::Log2_64_Ceil(most + 1)));
    std::set<std::string> seen;
    if (!visit(topName, seen))
      return false;
    // This value's modules that were united: replaced, the united ones
    // renamed into their place.
    auto &here = alts.front().modules;
    for (auto &name : order)
      if (here.count(name))
        here[name].erase();
    for (auto &name : order)
      made[name].setName(name);
    // (The instances made before name the united modules by their names
    // while they were made.)
    top.walk([&](hw::InstanceOp inst) {
      StringRef to = inst.getModuleName();
      if (to.consume_back("__union") && made.count(to.str()))
        inst.setModuleNameAttr(FlatSymbolRefAttr::get(top.getContext(), to));
    });
    // Modules none of the values instantiates are left as they were (none
    // after flattening).
    return true;
  }
};

struct UnionAlternativesPass
    : public foldsim::impl::UnionAlternativesBase<UnionAlternativesPass> {
  using UnionAlternativesBase::UnionAlternativesBase;
  void runOnOperation() override;
};

struct BindAlternativePass
    : public foldsim::impl::BindAlternativeBase<BindAlternativePass> {
  using BindAlternativeBase::BindAlternativeBase;
  void runOnOperation() override;
};

struct UnionSchedulesPass : public foldsim::impl::UnionSchedulesBase<UnionSchedulesPass> {
  using UnionSchedulesBase::UnionSchedulesBase;
  void runOnOperation() override;
};

struct TieSelectorPass : public foldsim::impl::TieSelectorBase<TieSelectorPass> {
  using TieSelectorBase::TieSelectorBase;
  void runOnOperation() override;
};

} // namespace

void UnionAlternativesPass::runOnOperation() {
  auto top = getOperation();
#ifndef FOLDSCOUT_ENABLE
  top.emitError("foldsim-union-alternatives is FoldScout's, which this foldsim is built "
                "without (cmake -DFOLDSCOUT_ENABLE=ON)");
  return signalPassFailure();
#endif
  if (param.empty() || topName.empty() ||
      !llvm::all_of(param, [](char c) { return llvm::isAlnum(c) || c == '_'; })) {
    top.emitError("foldsim-union-alternatives: a parameter (letters, digits, _) and a top");
    return signalPassFailure();
  }
  Union u;
  u.top = top;
  u.param = param;
  u.topName = topName;
  u.alts.push_back({value, top, {}});
  for (auto &entry : follow) {
    // (<name>__<param>_<k>_<k>...: a group split; any other a module united.)
    std::string mark = "__" + std::string(param) + "_";
    size_t at = entry.rfind(mark);
    std::set<uint64_t> keys;
    if (at != std::string::npos && at > 0) {
      SmallVector<StringRef> parts;
      StringRef(entry).substr(at + mark.size()).split(parts, '_');
      for (auto part : parts) {
        uint64_t k = 0;
        if (part.getAsInteger(10, k)) {
          keys.clear();
          break;
        }
        keys.insert(k);
      }
    }
    if (!keys.empty())
      u.splitAlways[entry.substr(0, at)].push_back(std::move(keys));
    else
      u.uniteAlways.insert(entry);
  }
  if (!followState.empty()) {
    auto buffer = llvm::MemoryBuffer::getFile(followState);
    auto parsed = buffer ? llvm::json::parse((*buffer)->getBuffer())
                         : llvm::Expected<llvm::json::Value>(llvm::json::Value(nullptr));
    auto *modules = parsed && parsed->getAsObject() ? parsed->getAsObject()->getArray("modules") : nullptr;
    if (!parsed)
      llvm::consumeError(parsed.takeError());
    if (!modules) {
      top.emitError("foldsim-union-alternatives: follow-state: no report of a union in '") << followState << "'";
      return signalPassFailure();
    }
    for (auto &m : *modules) {
      auto *mod = m.getAsObject();
      auto *apart = mod ? mod->getArray("apart") : nullptr;
      auto module = mod ? mod->getString("module") : std::nullopt;
      if (!apart || !module)
        continue;
      for (auto &entry : *apart) {
        auto *state = entry.getAsObject();
        if (!state || !state->getString("kind") || !state->getString("state"))
          continue;
        auto &groups =
            u.stateAlways[module->str()][(*state->getString("kind") + ":" + *state->getString("state")).str()];
        if (auto *shared = state->getArray("shared"))
          for (auto &group : *shared) {
            std::set<uint64_t> keys;
            if (auto *list = group.getAsArray())
              for (auto &k : *list)
                if (auto n = k.getAsInteger())
                  keys.insert(uint64_t(*n));
            groups.push_back(std::move(keys));
          }
      }
    }
  }
  std::vector<OwningOpRef<ModuleOp>> others;
  for (auto &entry : variants) {
    auto [key, path] = StringRef(entry).split('=');
    uint64_t k = 0;
    if (key.getAsInteger(10, k) || path.empty() ||
        llvm::any_of(u.alts, [&](auto &a) { return a.key == k; })) {
      top.emitError("foldsim-union-alternatives: variants: '")
          << entry << "' is not <value>=<file>, each value once";
      return signalPassFailure();
    }
    auto other = parseSourceFile<ModuleOp>(path, ParserConfig(&getContext()));
    if (!other) {
      top.emitError("foldsim-union-alternatives: cannot read '") << path << "'";
      return signalPassFailure();
    }
    u.alts.push_back({k, other.get(), {}});
    others.push_back(std::move(other));
  }
  if (u.alts.size() < 2) {
    top.emitError("foldsim-union-alternatives: one value: nothing to unite");
    return signalPassFailure();
  }
  if (!u.run()) {
    top.emitError("foldsim-union-alternatives: ") << param << ": " << u.error;
    return signalPassFailure();
  }
  if (!report.empty()) {
    SmallVector<uint64_t> keys;
    for (auto &alt : u.alts)
      keys.push_back(alt.key);
    llvm::json::Object out{{"param", std::string(param)},
                           {"values", llvm::json::Array(keys)},
                           {"tied", int64_t(value)},
                           {"bits", int64_t(u.selBits)},
                           {"selector", "foldscout_sel_" + std::string(param)},
                           {"modules", std::move(u.report)}};
    std::error_code ec;
    llvm::raw_fd_ostream file(report, ec);
    if (ec) {
      top.emitError("report: ") << ec.message();
      return signalPassFailure();
    }
    file << llvm::formatv("{0:2}\n", llvm::json::Value(std::move(out)));
  }
}

void BindAlternativePass::runOnOperation() {
  auto top = getOperation();
#ifndef FOLDSCOUT_ENABLE
  top.emitError("foldsim-bind-alternative is FoldScout's, which this foldsim is built "
                "without (cmake -DFOLDSCOUT_ENABLE=ON)");
  return signalPassFailure();
#endif
  auto *ctx = &getContext();
  OpBuilder b(ctx);
  SmallVector<hw::HWModuleOp> erase, unions;
  for (auto mod : top.getOps<hw::HWModuleOp>()) {
    if (auto of = mod->getAttrOfType<StringAttr>(kSelector)) {
      if (of.getValue() == param)
        erase.push_back(mod);
      continue;
    }
    auto keys = mod->getAttrOfType<ArrayAttr>(kValues);
    if (keys && !hasKey(keys, value)) {
      erase.push_back(mod);
      continue;
    }
    auto of = mod->getAttrOfType<StringAttr>(kUnion);
    if (of && of.getValue() == param)
      unions.push_back(mod);
  }
  std::set<std::string> gone;
  for (auto mod : erase)
    gone.insert(mod.getModuleName().str());
  std::string selName = "foldscout_" + param.getValue();
  // The selected value a constant; the instances of other values gone.
  for (auto mod : unions) {
    Block *body = mod.getBodyBlock();
    b.setInsertionPointToStart(body);
    SmallVector<hw::InstanceOp> instances;
    mod.walk([&](hw::InstanceOp inst) { instances.push_back(inst); });
    for (auto inst : instances) {
      b.setInsertionPoint(inst);
      if (gone.count(inst.getModuleName().str())) {
        // (Its selector, or an instance of a module no instance at the value
        // has: what reads it is another value's logic.)
        auto *selMod = SymbolTable::lookupSymbolIn(top, inst.getModuleNameAttr());
        bool isSel = selMod && selMod->hasAttr(kSelector);
        for (auto result : inst.getResults()) {
          Value with = isSel ? Value(hw::ConstantOp::create(
                                   b, inst.getLoc(),
                                   APInt(cast<IntegerType>(result.getType()).getWidth(), value)))
                             : placeholder(b, inst.getLoc(), result.getType());
          result.replaceAllUsesWith(with);
        }
        inst.erase();
        continue;
      }
      auto keys = inst->getAttrOfType<ArrayAttr>(kValues);
      if (keys && !hasKey(keys, value)) {
        for (auto result : inst.getResults())
          result.replaceAllUsesWith(placeholder(b, inst.getLoc(), result.getType()));
        inst.erase();
        continue;
      }
      if (auto old = inst->getAttrOfType<StringAttr>(kName))
        inst.setInstanceName(old.getValue());
      inst->removeAttr(kName);
      inst->removeAttr(kValues);
    }
  }
  for (auto mod : erase)
    mod.erase();
  // The ports of other values, and the selector's, taken off.
  for (auto mod : unions) {
    Block *body = mod.getBodyBlock();
    auto inKeys = mod->getAttrOfType<ArrayAttr>(kInputs);
    auto outKeys = mod->getAttrOfType<ArrayAttr>(kOutputs);
    b.setInsertionPointToStart(body);
    SmallVector<unsigned> keptIn, erasedIn, keptOut, erasedOut;
    for (unsigned i = 0; i < mod.getNumInputPorts(); ++i) {
      bool keep;
      if (mod.getInputName(i) == selName) {
        Value arg = body->getArgument(i);
        arg.replaceAllUsesWith(hw::ConstantOp::create(
            b, mod.getLoc(), APInt(cast<IntegerType>(arg.getType()).getWidth(), value)));
        keep = false;
      } else {
        keep = i < inKeys.size() && hasKey(cast<ArrayAttr>(inKeys[i]), value);
        if (!keep)
          body->getArgument(i).replaceAllUsesWith(
              placeholder(b, mod.getLoc(), body->getArgument(i).getType()));
      }
      (keep ? keptIn : erasedIn).push_back(i);
    }
    for (unsigned i = 0; i < mod.getNumOutputPorts(); ++i)
      (i < outKeys.size() && hasKey(cast<ArrayAttr>(outKeys[i]), value) ? keptOut : erasedOut)
          .push_back(i);
    // A port's type at the value, where it is narrower than the united one's.
    auto typeAt = [&](StringLiteral attr, unsigned i, Type type) -> Type {
      auto all = mod->getAttrOfType<ArrayAttr>(attr);
      if (!all || i >= all.size())
        return type;
      if (auto t = cast<DictionaryAttr>(all[i]).getAs<TypeAttr>(std::to_string(value)))
        return t.getValue();
      return type;
    };
    auto output = cast<hw::OutputOp>(body->getTerminator());
    SmallVector<Value> outs;
    b.setInsertionPoint(output);
    for (unsigned i : keptOut)
      outs.push_back(convert(b, mod.getLoc(), output.getOperand(i),
                             typeAt(kOutputTypes, i, output.getOperand(i).getType())));
    output.getOutputsMutable().assign(outs);
    // An input of a narrower type at the value: the argument of that type,
    // zero-extended where the body reads it.
    b.setInsertionPointToStart(body);
    for (unsigned i : keptIn) {
      Value arg = body->getArgument(i);
      Type wide = arg.getType(), narrow = typeAt(kInputTypes, i, wide);
      if (narrow == wide)
        continue;
      SmallVector<OpOperand *> readers;
      for (auto &use : arg.getUses())
        readers.push_back(&use);
      arg.setType(narrow);
      Value widened = convert(b, mod.getLoc(), arg, wide);
      for (auto *use : readers)
        use->set(widened);
    }
    // (The ports kept in their order, inputs and outputs mixed as they were:
    // modifyPorts would put the inputs first.)
    SmallVector<hw::ModulePort> keptPorts;
    unsigned in = 0, out = 0;
    for (auto port : mod.getHWModuleType().getPorts()) {
      bool input = port.dir == hw::ModulePort::Direction::Input;
      unsigned at = input ? in++ : out++;
      if (llvm::is_contained(input ? erasedIn : erasedOut, at))
        continue;
      port.type = typeAt(input ? kInputTypes : kOutputTypes, at, port.type);
      keptPorts.push_back(port);
    }
    mod.setHWModuleType(hw::ModuleType::get(ctx, keptPorts));
    mod->removeAttr("per_port_attrs");
    mod->setAttr("result_locs",
                 ArrayAttr::get(ctx, SmallVector<Attribute>(keptOut.size(), UnknownLoc::get(ctx))));
    for (unsigned i : llvm::reverse(erasedIn))
      body->eraseArgument(i);
    for (auto attr : {kUnion, kValues, kInputs, kOutputs, kInputTypes, kOutputTypes})
      mod->removeAttr(attr);
    // Its instances, with the ports kept.
    SmallVector<hw::InstanceOp> instances;
    top.walk([&](hw::InstanceOp inst) {
      if (inst.getModuleName() == mod.getModuleName())
        instances.push_back(inst);
    });
    for (auto old : instances) {
      b.setInsertionPoint(old);
      SmallVector<Value> operands;
      auto types = mod.getInputTypes();
      for (auto [k, i] : llvm::enumerate(keptIn))
        operands.push_back(convert(b, old.getLoc(), old.getOperand(i), types[k]));
      auto fresh = hw::InstanceOp::create(b, old.getLoc(), mod, old.getInstanceNameAttr(), operands,
                                          old.getParametersAttr(), old.getInnerSymAttr());
      fresh->setDiscardableAttrs(old->getDiscardableAttrDictionary());
      for (auto [k, r] : llvm::enumerate(keptOut))
        old.getResult(r).replaceAllUsesWith(
            convert(b, old.getLoc(), fresh.getResult(k), old.getResult(r).getType()));
      for (unsigned r : erasedOut)
        old.getResult(r).replaceAllUsesWith(placeholder(b, old.getLoc(), old.getResult(r).getType()));
      old.erase();
    }
  }
  for (auto mod : top.getOps<hw::HWModuleOp>())
    mod->removeAttr(kValues);
  // A module split for its ports takes its name back, where the value has it.
  for (auto mod : top.getOps<hw::HWModuleOp>()) {
    auto old = mod->getAttrOfType<StringAttr>(kName);
    if (!old)
      continue;
    StringAttr from = mod.getModuleNameAttr();
    top.walk([&](hw::InstanceOp inst) {
      if (inst.getModuleNameAttr().getAttr() == from)
        inst.setModuleNameAttr(FlatSymbolRefAttr::get(ctx, old));
    });
    mod.setName(old.getValue());
    mod->removeAttr(kName);
  }
  // A register the values share at another width (foldscout.narrow): at a
  // value it is narrower at, where its next and reset values are its width
  // there zero-extended and nothing reads the bits above it, a register of
  // that width (the united design makes it so, and the canonicalizer, which
  // runs between this pass's two runs in the check, shows it: until then it
  // is left as it is, and differs).
  SmallVector<seq::FirRegOp> widened;
  top.walk([&](seq::FirRegOp reg) {
    if (reg->hasAttr(kNarrow))
      widened.push_back(reg);
  });
  for (auto reg : widened) [&] {
    auto narrow = reg->getAttrOfType<DictionaryAttr>(kNarrow);
    auto at = narrow.getAs<IntegerAttr>(std::to_string(value));
    if (!at) {
      reg->removeAttr(kNarrow);
      return;
    }
    unsigned w = at.getInt();
    auto type = dyn_cast<IntegerType>(reg.getType());
    if (!type || w >= type.getWidth())
      return;
    // (A value whose bits from w up are zero: a constant, or zeros above a
    // value of w bits.)
    auto low = [&](Value v) -> Value {
      if (auto c = v.getDefiningOp<hw::ConstantOp>()) {
        if (c.getValue().getActiveBits() > w)
          return {};
        b.setInsertionPoint(reg);
        return hw::ConstantOp::create(b, reg.getLoc(), c.getValue().trunc(w));
      }
      auto cat = v.getDefiningOp<comb::ConcatOp>();
      if (!cat || cat.getNumOperands() != 2 || hw::getBitWidth(cat.getOperand(1).getType()) != w)
        return {};
      auto zeros = cat.getOperand(0).getDefiningOp<hw::ConstantOp>();
      return zeros && zeros.getValue().isZero() ? cat.getOperand(1) : Value();
    };
    SmallVector<comb::ExtractOp> reads;
    for (auto *user : reg->getUsers()) {
      auto ex = dyn_cast<comb::ExtractOp>(user);
      if (!ex || ex.getLowBit() + hw::getBitWidth(ex.getType()) > w)
        return;
      reads.push_back(ex);
    }
    Value next = low(reg.getNext());
    Value reset = reg.getReset() ? low(reg.getResetValue()) : Value();
    if (!next || (reg.getReset() && !reset))
      return;
    b.setInsertionPoint(reg);
    auto made = reg.getReset() ? seq::FirRegOp::create(b, reg.getLoc(), next, reg.getClk(), reg.getNameAttr(),
                                                       reg.getReset(), reset, hw::InnerSymAttr(), reg.getIsAsync())
                               : seq::FirRegOp::create(b, reg.getLoc(), next, reg.getClk(), reg.getNameAttr());
    for (auto ex : reads) {
      b.setInsertionPoint(ex);
      ex.replaceAllUsesWith(comb::ExtractOp::create(b, ex.getLoc(), ex.getType(), made, ex.getLowBit()).getResult());
      ex.erase();
    }
    reg.erase();
  }();
  // Names are no part of what a circuit computes, and the canonicalizer
  // picks among equal ops by their order, so two values' bodies side by side
  // may leave a value under the other body's name: both designs compared
  // without them (an instance keeps its name, which the check compares).
  // A wire is a name too, and one that foldsim-remove-dead-state keeps (it
  // has no side effects declared): another value's dead body would stay
  // alive through it. Its input in its place.
  if (stripSyms) {
    SmallVector<hw::WireOp> wires;
    top.walk([&](hw::WireOp wire) { wires.push_back(wire); });
    for (auto wire : wires) {
      wire.getResult().replaceAllUsesWith(wire.getInput());
      wire.erase();
    }
  }
  // An array put back together from its own elements in order (what a
  // port's widening and narrowing leave, which the canonicalizer does not
  // fold for every size): the array.
  if (stripSyms) {
    SmallVector<hw::ArrayCreateOp> creates;
    top.walk([&](hw::ArrayCreateOp create) { creates.push_back(create); });
    for (auto create : creates) {
      Value whole;
      unsigned n = create.getNumOperands();
      bool same = true;
      for (unsigned k = 0; k < n && same; ++k) {
        // (Operand k is element n - 1 - k.)
        auto get = create.getOperand(k).getDefiningOp<hw::ArrayGetOp>();
        auto index = get ? get.getIndex().getDefiningOp<hw::ConstantOp>() : hw::ConstantOp();
        same = get && index && index.getValue().getZExtValue() == n - 1 - k &&
               get.getInput().getType() == create.getType() && (!whole || whole == get.getInput());
        if (same)
          whole = get.getInput();
      }
      if (same && whole) {
        create.getResult().replaceAllUsesWith(whole);
        create.erase();
      }
    }
  }
  if (stripSyms)
    top.walk([&](Operation *op) {
      if (op->hasAttr("inner_sym"))
        op->removeAttr("inner_sym");
      op->removeAttr("sv.namehint");
      // (Two-state, `bin`, says what an X does, and the simulator has none:
      // the canonicalizer keeps it on some folds and not others, so a
      // register the values share may leave a mux with it or without it.)
      if (isa_and_nonnull<comb::CombDialect>(op->getDialect()))
        op->removeAttr("twoState");
      if (!isa<hw::InstanceOp, hw::HWModuleOp>(op) && isa_and_nonnull<StringAttr>(op->getAttr("name")))
        op->setAttr("name", StringAttr::get(ctx, ""));
    });
}

void TieSelectorPass::runOnOperation() {
  auto top = getOperation();
#ifndef FOLDSCOUT_ENABLE
  top.emitError("foldsim-tie-selector is FoldScout's, which this foldsim is built "
                "without (cmake -DFOLDSCOUT_ENABLE=ON)");
  return signalPassFailure();
#endif
  auto *ctx = &getContext();
  hw::HWModuleOp selector;
  for (auto mod : top.getOps<hw::HWModuleOp>())
    if (auto of = mod->getAttrOfType<StringAttr>(kSelector); of && of.getValue() == param)
      selector = mod;
  if (!selector)
    return;
  auto keys = selector->getAttrOfType<ArrayAttr>("foldscout.keys");
  // (In ascending order, as the classes' own entries list them: one port, one list of keys.)
  SmallVector<uint64_t> sorted;
  for (auto k : keys.getAsRange<IntegerAttr>())
    sorted.push_back(k.getValue().getZExtValue());
  // (FOLDSCOUT_PR --reserve-values: keys of no backend yet, in the table all
  // the same, as the classes' own entries list them.)
  // A reserved value is taken to have every instance (a backend replaces the
  // class's body, not the design's instances): each instance that some values
  // lack (`foldscout.values`) has it too. A later backend that lacks one makes
  // another static part, which --static-part refuses.
  SmallVector<uint64_t> reserved;
  for (StringRef rest = reserve; !rest.empty();) {
    auto [one, after] = rest.split(',');
    rest = after;
    uint64_t v;
    if (one.trim().getAsInteger(10, v)) {
      top.emitError("foldsim-tie-selector: reserve=") << reserve << ": not a list of values";
      return signalPassFailure();
    }
    if (!llvm::is_contained(sorted, v)) {
      sorted.push_back(v);
      reserved.push_back(v);
    }
  }
  if (!reserved.empty())
    top.walk([&](hw::InstanceOp inst) {
      auto values = inst->getAttrOfType<ArrayAttr>("foldscout.values");
      if (!values)
        return;
      SmallVector<Attribute> all(values.begin(), values.end());
      auto type = values.empty() ? IntegerType::get(ctx, 64)
                                 : cast<IntegerAttr>(values[0]).getType();
      for (uint64_t v : reserved)
        all.push_back(IntegerAttr::get(type, v));
      inst->setAttr("foldscout.values", ArrayAttr::get(ctx, all));
    });
  llvm::sort(sorted);
  std::string table;
  for (auto k : sorted)
    table += (table.empty() ? "" : "/") + std::to_string(k) + "=" + std::to_string(k);
  std::string port = "param_" + param.getValue();
  SmallVector<hw::InstanceOp> instances;
  top.walk([&](hw::InstanceOp inst) {
    if (inst.getModuleName() == selector.getModuleName())
      instances.push_back(inst);
  });
  for (auto inst : instances) {
    auto tied = inst.getOperand(0).getDefiningOp<hw::ConstantOp>();
    if (!tied) {
      inst.emitError("foldsim-tie-selector: the selector's input is not tied to a constant");
      return signalPassFailure();
    }
    // Each reader: a model's input, which the netlist now ties to the value
    // and the fold feeds from param_<P> (its own run-time input).
    OpBuilder b(inst);
    for (auto &use : llvm::make_early_inc_range(inst.getResult(0).getUses())) {
      auto reader = dyn_cast<hw::InstanceOp>(use.getOwner());
      auto model = reader ? dyn_cast_or_null<hw::HWModuleOp>(
                                SymbolTable::lookupSymbolIn(top, reader.getModuleNameAttr()))
                          : hw::HWModuleOp();
      if (!model) {
        use.getOwner()->emitError("foldsim-tie-selector: the selected value is read by other than a model");
        return signalPassFailure();
      }
      use.set(hw::ConstantOp::create(b, inst.getLoc(), tied.getValue()));
      std::string entry = reader.getInputName(use.getOperandNumber()).str() + "=" + port + "@" + table;
      SmallVector<Attribute> entries;
      if (auto own = model->getAttrOfType<ArrayAttr>("foldsim.runtime_inputs"))
        entries.append(own.begin(), own.end());
      if (!llvm::is_contained(entries, StringAttr::get(ctx, entry)))
        entries.push_back(StringAttr::get(ctx, entry));
      model->setAttr("foldsim.runtime_inputs", ArrayAttr::get(ctx, entries));
    }
    inst.erase();
  }
  selector.erase();
}


// FOLDSCOUT_MULTISCHED: separate schedules for run-time enables. The simulators
// foldsim-fold-static built for each value of an enable alone
// (enable-schedule), each exact at its value, united as the values of a
// design are: the simulator the top, its input `port` the selected value.
// Exact as foldsim-union-alternatives is: with the input at v for a run
// (it changes only in reset, hostReset), every output is v's simulator's,
// computed by v's sequencer and links from copies that compute, at v, what
// v's copies do (a copy the same at every value is v's; a united one's
// outputs are its v-body's), and the state the values share starts from
// v's reset as v's own does.
// One sequencer: the values' registers shared (shareRegisters,
// shareAlike), so that the position counter, its pipeline, the slot tables'
// registers and the links' control are one state; the selects by the value
// left among like logic made selects of operands (factorSelects: a table
// read at (value, position), a compare with the selected value's frame end,
// a channel's readiness and of every value at once) and compares with values
// of the selector alone tables (tabulateCompares). Each step is an identity
// of the logic (the same function of the same inputs) or the sharing argued
// above, so the united simulator is v's at v as before.
void UnionSchedulesPass::runOnOperation() {
  auto top = getOperation();
  top.emitError("foldsim-union-schedules is FOLDSCOUT_MULTISCHED's (separate schedules for run-time "
                "enables), which this foldsim is built without (cmake -DFOLDSCOUT_MULTISCHED=ON)");
  return signalPassFailure();
}
