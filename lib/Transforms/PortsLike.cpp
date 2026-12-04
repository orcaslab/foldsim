//===- PortsLike.cpp - A rewritten design at the ports it had before ------===//
//
// Part of the foldsim project, under the Apache License v2.0 with LLVM Exceptions.
// See https://llvm.org/LICENSE.txt for license information.
// SPDX-License-Identifier: Apache-2.0 WITH LLVM-exception
//
//===----------------------------------------------------------------------===//
//
// FoldScout's check of a rewrite that runs before its per-value checks (a
// port cut into its fields, foldsim-split-wired-outputs): the design after
// the rewrite is compared, module by module, with the design before it,
// which nothing of FoldScout's has touched. Two passes bring the two to
// modules that can be compared one at a time; neither is trusted to keep
// the design: what they make is compared (foldsim-same-model, foldsim-equiv)
// and a wrong step shows as a difference.
//
// `foldsim-ports-like` (like=<file>): every module whose ports are not those
// of the module of its name in `like` is given those ports back. A port of
// `like` that the module has as several ports in its place (in the ports'
// order, each an integer named `<port>_...`, their bits the port's) is put
// together of them where the module is instantiated and taken apart again
// inside the module, by the port's type alone: a struct's fields in order,
// an array's elements from element 0, a word's pieces from the low bit (a
// word that is an element or a field: from the high bit, as a struct's
// fields lie); a port it has under its name with another type of the same
// bits (an aggregate packed into a word) is cast. The two steps are each
// other's inverse by construction (one
// plan made from the type, read both ways), so the design is the same
// whatever the plan: an instance that gives the pieces of a value to a
// module that puts the value together of them. A module whose ports cannot
// be paired so fails the pass.
//
// `foldsim-states-like` (like=<file>): a register (or a memory) that the
// module of the same name in `like` holds as several -- an array register an
// element (`<name>[i]`), a record a field (`<name>.<field>`), a word a piece
// from its low bit (`<name>__w<i>`), at any depth of these -- is made those
// here: a state a piece, each piece's next value (reset value, starting
// value, written data) the piece of the whole's, and the whole read as the
// pieces put together. One plan from the state's type and the pieces'
// names, read both ways, so the module is the same whatever the plan; the
// states of the two modules then pair by name (foldsim-equiv). A state whose
// pieces `like` does not have all of stays whole. `above`: a word `like`
// holds with fewer bits is cut there, and the bits above are a state that
// is given its own complement (no constant) -- not the module any more, but
// what foldsim-equiv shows with a state of one module alone it shows at
// whatever that state holds, so of the bits the register has there too.
//
// `foldsim-pad-array-reads`: an array read at an index that can pass its
// length (a length that is no power of two) reads zeros there, the array
// made the next power of two long with zeros. The design leaves such a read
// undefined, so any value keeps it; zeros are what the packed form reads
// (foldsim-pack-arrays). Each such read is warned of: what is then shown
// holds while no index passes its array.
//
// `foldsim-mux-fields`: a select of words of which one is put together of
// fields (a concatenation) is the fields' selects put together, and a part
// read out of a select or of a concatenation is the select of the parts, or
// the operands it covers; a part of bitwise logic is the logic of the parts,
// and the low bits of a sum, a difference or a product those of its
// operands' low bits: bit by bit the same value. A word carried whole in
// one module and a field at a time in the other then has one form in both,
// which the proof compares field by field; in the module of the two
// compared, a pair of outputs put together at other places in the two is put
// together at the places of both. (Part of the proof's own
// normal form, as the canonicalizer is: run on both modules compared.)
//
// `foldsim-open-instances`: every instance is taken out, its results inputs
// of the module that held it and its operands outputs, named
// `<instance>:<module>.<port>`. Two modules that are the same with their
// instances open are the same with any module in the instances' place; the
// instantiated modules are compared on their own.
//
//===----------------------------------------------------------------------===//

#include "foldsim/Passes.h"
#include "RuntimeStarts.h"
#include "circt/Dialect/Comb/CombOps.h"
#include "circt/Dialect/HW/HWOps.h"
#include "circt/Dialect/SV/SVDialect.h"
#include "circt/Dialect/Seq/SeqOps.h"
#include "mlir/IR/Builders.h"
#include "mlir/Parser/Parser.h"
#include "llvm/ADT/StringMap.h"
#include "llvm/ADT/StringSet.h"
#include "llvm/Support/raw_ostream.h"
#include <functional>
#include <map>
#include <set>

namespace foldsim {
#define GEN_PASS_DEF_PORTSLIKE
#define GEN_PASS_DEF_OPENINSTANCES
#define GEN_PASS_DEF_STATESLIKE
#define GEN_PASS_DEF_PADARRAYREADS
#define GEN_PASS_DEF_MUXFIELDS
#define GEN_PASS_DEF_KEYEDSTARTS
#define GEN_PASS_DEF_READKEYS
#include "foldsim/Passes.h.inc"
} // namespace foldsim

using namespace mlir;
using namespace circt;

namespace {

#ifdef FOLDSCOUT_ENABLE
int64_t bitsOfType(Type t) {
  if (isa<seq::ClockType>(t))
    return 1;
  return hw::getBitWidth(t);
}

/// How a value of `type` is made of pieces (integers, numbered in the order
/// of the ports that carry them).
struct Plan {
  enum Kind { Whole, Struct, Array, Bits } kind = Whole;
  Type type;
  std::vector<Plan> parts;
  /// Whole: one piece; Bits: several, the first the lowest (`lowFirst`) or
  /// the highest.
  std::vector<unsigned> pieces;
  bool lowFirst = false;
};

/// The plan of `type` from piece `at` on (`widths`: every piece's bits);
/// false where the pieces are not this type's.
bool planOf(Type type, bool top, ArrayRef<int64_t> widths, unsigned &at, Plan &plan) {
  int64_t w = bitsOfType(type);
  plan.type = type;
  plan.parts.clear();
  plan.pieces.clear();
  if (w <= 0)
    return false;
  if (at < widths.size() && widths[at] == w) {
    plan.kind = Plan::Whole;
    plan.pieces = {at++};
    return true;
  }
  unsigned start = at;
  if (auto st = dyn_cast<hw::StructType>(type)) {
    plan.kind = Plan::Struct;
    bool fits = true;
    for (auto &element : st.getElements()) {
      plan.parts.emplace_back();
      if (!planOf(element.type, false, widths, at, plan.parts.back())) {
        fits = false;
        break;
      }
    }
    if (fits)
      return true;
  } else if (auto arr = dyn_cast<hw::ArrayType>(type)) {
    plan.kind = Plan::Array;
    bool fits = true;
    for (uint64_t i = 0; i < arr.getNumElements() && fits; ++i) {
      plan.parts.emplace_back();
      fits = planOf(arr.getElementType(), false, widths, at, plan.parts.back());
    }
    if (fits)
      return true;
  }
  // A word of several pieces.
  at = start;
  plan.parts.clear();
  if (!top && !isa<IntegerType>(type))
    return false;
  plan.kind = Plan::Bits;
  plan.lowFirst = top;
  int64_t sum = 0;
  while (at < widths.size() && sum < w) {
    sum += widths[at];
    plan.pieces.push_back(at++);
  }
  return sum == w;
}

/// The value of the plan's type put together of the pieces.
Value join(OpBuilder &b, Location loc, const Plan &plan, ArrayRef<Value> pieces) {
  auto as = [&](Value v) {
    return v.getType() == plan.type ? v : Value(hw::BitcastOp::create(b, loc, plan.type, v));
  };
  switch (plan.kind) {
  case Plan::Whole:
    return as(pieces[plan.pieces[0]]);
  case Plan::Struct: {
    SmallVector<Value> members;
    for (auto &part : plan.parts)
      members.push_back(join(b, loc, part, pieces));
    return hw::StructCreateOp::create(b, loc, plan.type, members);
  }
  case Plan::Array: {
    // (array_create takes the last element first.)
    SmallVector<Value> elements;
    for (auto &part : llvm::reverse(plan.parts))
      elements.push_back(join(b, loc, part, pieces));
    return hw::ArrayCreateOp::create(b, loc, elements);
  }
  case Plan::Bits: {
    SmallVector<Value> high;
    for (unsigned p : plan.pieces)
      high.push_back(pieces[p]);
    if (plan.lowFirst)
      std::reverse(high.begin(), high.end());
    return as(high.size() == 1 ? high[0] : Value(comb::ConcatOp::create(b, loc, high)));
  }
  }
  return {};
}

/// The pieces a plan gives (their numbers).
void piecesOf(const Plan &plan, SmallVectorImpl<unsigned> &out) {
  out.append(plan.pieces.begin(), plan.pieces.end());
  for (auto &part : plan.parts)
    piecesOf(part, out);
}

/// The pieces of `v`, a value of the plan's type: join's inverse. A piece of
/// a select is the select of the pieces (a register that holds or loads: each
/// piece holds or loads), so that a piece's next value has the shape it has
/// where the pieces are registers of their own.
void explode(OpBuilder &b, Location loc, const Plan &plan, Value v, ArrayRef<int64_t> widths,
             MutableArrayRef<Value> pieces) {
  if (auto mux = v.getDefiningOp<comb::MuxOp>(); mux && plan.kind != Plan::Whole) {
    SmallVector<Value> high(pieces.size()), low(pieces.size());
    explode(b, loc, plan, mux.getTrueValue(), widths, high);
    explode(b, loc, plan, mux.getFalseValue(), widths, low);
    SmallVector<unsigned> mine;
    piecesOf(plan, mine);
    for (unsigned p : mine)
      pieces[p] = comb::MuxOp::create(b, loc, mux.getCond(), high[p], low[p], mux.getTwoState());
    return;
  }
  auto bits = [&](Value x) {
    Type t = b.getIntegerType(unsigned(bitsOfType(x.getType())));
    return x.getType() == t ? x : Value(hw::BitcastOp::create(b, loc, t, x));
  };
  switch (plan.kind) {
  case Plan::Whole:
    pieces[plan.pieces[0]] = bits(v);
    return;
  case Plan::Struct: {
    auto st = cast<hw::StructType>(plan.type);
    for (auto [i, part] : llvm::enumerate(plan.parts))
      explode(b, loc, part, hw::StructExtractOp::create(b, loc, v, st.getElements()[i]), widths, pieces);
    return;
  }
  case Plan::Array: {
    auto arr = cast<hw::ArrayType>(plan.type);
    unsigned indexBits = llvm::Log2_64_Ceil(arr.getNumElements());
    for (auto [i, part] : llvm::enumerate(plan.parts)) {
      Value index = hw::ConstantOp::create(b, loc, APInt(indexBits, i));
      explode(b, loc, part, hw::ArrayGetOp::create(b, loc, v, index), widths, pieces);
    }
    return;
  }
  case Plan::Bits: {
    Value word = bits(v);
    int64_t total = bitsOfType(plan.type), lo = plan.lowFirst ? 0 : total;
    for (unsigned p : plan.pieces) {
      if (!plan.lowFirst)
        lo -= widths[p];
      pieces[p] = plan.pieces.size() == 1
                      ? word
                      : Value(comb::ExtractOp::create(b, loc, word, unsigned(lo), unsigned(widths[p])));
      if (plan.lowFirst)
        lo += widths[p];
    }
    return;
  }
  }
}
#endif

struct PortsLikePass : public foldsim::impl::PortsLikeBase<PortsLikePass> {
  using PortsLikeBase::PortsLikeBase;
  void runOnOperation() override;
};

void PortsLikePass::runOnOperation() {
  ModuleOp top = getOperation();
#ifndef FOLDSCOUT_ENABLE
  top.emitError("foldsim-ports-like is FoldScout's, which this foldsim is built without "
                "(cmake -DFOLDSCOUT_ENABLE=ON)");
  return signalPassFailure();
#else
  auto other = parseSourceFile<ModuleOp>(like, ParserConfig(&getContext()));
  if (!other) {
    top.emitError("foldsim-ports-like: like: cannot read ") << like;
    return signalPassFailure();
  }
  llvm::StringMap<hw::HWModuleOp> before;
  for (auto m : other.get().getOps<hw::HWModuleOp>())
    before[m.getModuleName()] = m;
  llvm::StringMap<SmallVector<hw::InstanceOp>> users;
  top.walk([&](hw::InstanceOp inst) { users[inst.getReferencedModuleName()].push_back(inst); });
  SmallVector<hw::HWModuleOp> mods(top.getOps<hw::HWModuleOp>());
  for (hw::HWModuleOp m : mods) {
    auto found = before.find(m.getModuleName());
    if (found == before.end())
      continue;
    auto mine = m.getPortList(), theirs = found->second.getPortList();
    auto output = [](const hw::PortInfo &p) { return p.dir == hw::ModulePort::Direction::Output; };
    // Each of `like`'s ports: this module's port, or the ports in its place.
    struct Port {
      bool same = false, cast = false;
      unsigned first = 0, count = 0;
      Plan plan;
      std::vector<int64_t> widths;
    };
    std::vector<Port> ports(theirs.size());
    unsigned at = 0;
    bool all = true, fits = true;
    for (auto [k, p] : llvm::enumerate(theirs)) {
      Port &port = ports[k];
      port.first = at;
      if (at < mine.size() && mine[at].name == p.name && mine[at].dir == p.dir && mine[at].type == p.type) {
        port.same = true;
        port.count = 1;
        ++at;
        continue;
      }
      all = false;
      // (The port with another type of the same bits -- an aggregate packed
      // into a word: cast.)
      if (at < mine.size() && mine[at].name == p.name && mine[at].dir == p.dir &&
          bitsOfType(p.type) > 0 && bitsOfType(mine[at].type) == bitsOfType(p.type)) {
        port.cast = true;
        port.count = 1;
        ++at;
        continue;
      }
      int64_t need = bitsOfType(p.type), sum = 0;
      std::string prefix = (p.name.getValue() + "_").str();
      while (at < mine.size() && sum < need && mine[at].dir == p.dir && isa<IntegerType>(mine[at].type) &&
             mine[at].name.getValue().starts_with(prefix)) {
        port.widths.push_back(bitsOfType(mine[at].type));
        sum += port.widths.back();
        ++at;
      }
      port.count = at - port.first;
      unsigned piece = 0;
      // (Pieces numbered `<port>_0`, `<port>_1`, ...: runs of the port's
      // bits from its low bit, whatever its type.)
      bool numbered = port.count > 1;
      for (unsigned i = 0; i < port.count && numbered; ++i)
        numbered = mine[port.first + i].name.getValue() == prefix + std::to_string(i);
      if (numbered && sum == need) {
        port.plan.kind = Plan::Bits;
        port.plan.type = p.type;
        port.plan.lowFirst = true;
        for (unsigned i = 0; i < port.count; ++i)
          port.plan.pieces.push_back(i);
        continue;
      }
      if (need <= 0 || sum != need || !planOf(p.type, true, port.widths, piece, port.plan) ||
          piece != port.count) {
        m.emitError("foldsim-ports-like: '")
            << m.getModuleName() << "': port '" << p.name.getValue() << "' of " << like
            << " is not this module's port, nor ports in its place";
        fits = false;
        break;
      }
    }
    if (!fits)
      return signalPassFailure();
    if (at != mine.size()) {
      m.emitError("foldsim-ports-like: '")
          << m.getModuleName() << "': port '" << mine[at].name.getValue() << "' is no port of " << like;
      return signalPassFailure();
    }
    if (all)
      continue;
    auto castTo = [](OpBuilder &b, Location l, Type t, Value v) {
      return v.getType() == t ? v : Value(hw::BitcastOp::create(b, l, t, v));
    };
    // (A port's number among the inputs, or among the outputs.)
    std::vector<unsigned> ordinal(mine.size());
    unsigned ins = 0, outs = 0;
    for (auto [i, p] : llvm::enumerate(mine))
      ordinal[i] = output(p) ? outs++ : ins++;
    Location loc = m.getLoc();
    OpBuilder rb(m);
    auto nm = hw::HWModuleOp::create(rb, loc, m.getNameAttr(), hw::ModulePortInfo(theirs));
    if (auto vis = m->getAttr("sym_visibility"))
      nm->setAttr("sym_visibility", vis);
    for (auto attr : m->getAttrs())
      if (attr.getName().getValue().starts_with("foldsim."))
        nm->setAttr(attr.getName(), attr.getValue());
    Block *body = m.getBodyBlock(), *nb = nm.getBodyBlock();
    nb->getTerminator()->erase();
    {
      // An input: taken apart into the pieces the module reads.
      OpBuilder ab(nb, nb->begin());
      unsigned arg = 0;
      for (auto [k, p] : llvm::enumerate(theirs)) {
        if (output(p))
          continue;
        Port &port = ports[k];
        Value given = nb->getArgument(arg++);
        if (port.same) {
          body->getArgument(ordinal[port.first]).replaceAllUsesWith(given);
          continue;
        }
        if (port.cast) {
          Value old = body->getArgument(ordinal[port.first]);
          old.replaceAllUsesWith(castTo(ab, loc, old.getType(), given));
          continue;
        }
        SmallVector<Value> pieces(port.count);
        explode(ab, loc, port.plan, given, port.widths, pieces);
        for (unsigned i = 0; i < port.count; ++i)
          body->getArgument(ordinal[port.first + i]).replaceAllUsesWith(pieces[i]);
      }
    }
    {
      // An output: put together of the pieces the module gives.
      Operation *term = body->getTerminator();
      OpBuilder ob(term);
      SmallVector<Value> results;
      for (auto [k, p] : llvm::enumerate(theirs)) {
        if (!output(p))
          continue;
        Port &port = ports[k];
        if (port.same) {
          results.push_back(term->getOperand(ordinal[port.first]));
          continue;
        }
        if (port.cast) {
          results.push_back(castTo(ob, loc, p.type, term->getOperand(ordinal[port.first])));
          continue;
        }
        SmallVector<Value> pieces;
        for (unsigned i = 0; i < port.count; ++i)
          pieces.push_back(term->getOperand(ordinal[port.first + i]));
        results.push_back(join(ob, loc, port.plan, pieces));
      }
      hw::OutputOp::create(ob, loc, results);
      term->erase();
    }
    nb->getOperations().splice(nb->end(), body->getOperations());
    // Every instance: the operands put together, the results taken apart.
    for (auto inst : users[m.getModuleName()]) {
      OpBuilder ib(inst);
      Location iloc = inst.getLoc();
      SmallVector<Value> operands;
      for (auto [k, p] : llvm::enumerate(theirs)) {
        if (output(p))
          continue;
        Port &port = ports[k];
        if (port.same) {
          operands.push_back(inst.getOperand(ordinal[port.first]));
          continue;
        }
        if (port.cast) {
          operands.push_back(castTo(ib, iloc, p.type, inst.getOperand(ordinal[port.first])));
          continue;
        }
        SmallVector<Value> pieces;
        for (unsigned i = 0; i < port.count; ++i)
          pieces.push_back(inst.getOperand(ordinal[port.first + i]));
        operands.push_back(join(ib, iloc, port.plan, pieces));
      }
      auto fresh = hw::InstanceOp::create(ib, iloc, nm, inst.getInstanceNameAttr(), operands);
      unsigned result = 0;
      for (auto [k, p] : llvm::enumerate(theirs)) {
        if (!output(p))
          continue;
        Port &port = ports[k];
        Value given = fresh.getResult(result++);
        if (port.same) {
          inst.getResult(ordinal[port.first]).replaceAllUsesWith(given);
          continue;
        }
        if (port.cast) {
          Value old = inst.getResult(ordinal[port.first]);
          old.replaceAllUsesWith(castTo(ib, iloc, old.getType(), given));
          continue;
        }
        SmallVector<Value> pieces(port.count);
        explode(ib, iloc, port.plan, given, port.widths, pieces);
        for (unsigned i = 0; i < port.count; ++i)
          inst.getResult(ordinal[port.first + i]).replaceAllUsesWith(pieces[i]);
      }
      inst.erase();
    }
    m.erase();
  }
#endif
}

struct StatesLikePass : public foldsim::impl::StatesLikeBase<StatesLikePass> {
  using StatesLikeBase::StatesLikeBase;
  void runOnOperation() override;
};

void StatesLikePass::runOnOperation() {
  ModuleOp top = getOperation();
#ifndef FOLDSCOUT_ENABLE
  top.emitError("foldsim-states-like is FoldScout's, which this foldsim is built without "
                "(cmake -DFOLDSCOUT_ENABLE=ON)");
  return signalPassFailure();
#else
  auto other = parseSourceFile<ModuleOp>(like, ParserConfig(&getContext()));
  if (!other) {
    top.emitError("foldsim-states-like: like: cannot read ") << like;
    return signalPassFailure();
  }
  auto nameOf = [](Operation *op) {
    auto n = op->getAttrOfType<StringAttr>("name");
    return n ? n.getValue() : StringRef();
  };
  auto memory = [](Operation *op) { return isa<seq::FirMemOp>(op); };
  auto bitsOfState = [&](Operation *op) -> int64_t {
    if (memory(op))
      return cast<seq::FirMemType>(op->getResult(0).getType()).getWidth();
    return bitsOfType(op->getResult(0).getType());
  };
  SmallVector<hw::HWModuleOp> mods(top.getOps<hw::HWModuleOp>());
  for (hw::HWModuleOp m : mods) {
    hw::HWModuleOp theirs;
    for (auto x : other.get().getOps<hw::HWModuleOp>())
      if (x.getModuleName() == m.getModuleName())
        theirs = x;
    if (!theirs)
      continue;
    // The other's states by name (a name of two: no piece), and this
    // module's names.
    llvm::StringMap<Operation *> pieces;
    llvm::StringSet<> twice, mine;
    for (auto &op : *theirs.getBodyBlock())
      if (isa<seq::FirRegOp, seq::FirMemOp>(op) && !nameOf(&op).empty())
        if (!pieces.try_emplace(nameOf(&op), &op).second)
          twice.insert(nameOf(&op));
    SmallVector<Operation *> states;
    for (auto &op : *m.getBodyBlock())
      if (isa<seq::FirRegOp, seq::FirMemOp>(op) && !nameOf(&op).empty()) {
        if (!mine.insert(nameOf(&op)).second)
          twice.insert(nameOf(&op));
        states.push_back(&op);
      }
    for (Operation *state : states) {
      std::string whole = nameOf(state).str();
      if (twice.count(whole))
        continue;
      bool mem = memory(state);
      // (`above`: the other's state of this name has fewer bits.)
      Operation *fewer = nullptr;
      if (auto it = pieces.find(whole); it != pieces.end()) {
        if (!llvm::is_contained(above, whole) || memory(it->second) != mem ||
            bitsOfState(it->second) >= bitsOfState(state) || bitsOfState(it->second) <= 0 ||
            (!mem && !isa<IntegerType>(state->getResult(0).getType())) ||
            mine.count(whole + ":above"))
          continue;
        fewer = it->second;
      }
      // The plan: by the type, each piece the other's state of that name.
      std::vector<std::string> names;
      std::vector<int64_t> widths;
      std::function<bool(const std::string &, Type, int64_t, Plan &)> planFor =
          [&](const std::string &name, Type type, int64_t w, Plan &plan) -> bool {
        plan.type = type;
        plan.parts.clear();
        plan.pieces.clear();
        if (w <= 0)
          return false;
        auto piece = [&](const std::string &n) -> Operation * {
          auto it = pieces.find(n);
          if (it == pieces.end() || twice.count(n) || mine.count(n) || memory(it->second) != mem)
            return nullptr;
          return it->second;
        };
        if (name != whole)
          if (auto *p = piece(name); p && bitsOfState(p) == w) {
            plan.kind = Plan::Whole;
            plan.pieces = {unsigned(names.size())};
            names.push_back(name);
            widths.push_back(w);
            return true;
          }
        size_t start = names.size();
        if (auto st = dyn_cast_or_null<hw::StructType>(type)) {
          plan.kind = Plan::Struct;
          bool fits = true;
          for (auto &element : st.getElements()) {
            plan.parts.emplace_back();
            if (!planFor(name + "." + element.name.getValue().str(), element.type,
                         bitsOfType(element.type), plan.parts.back())) {
              fits = false;
              break;
            }
          }
          if (fits)
            return true;
        } else if (auto arr = dyn_cast_or_null<hw::ArrayType>(type)) {
          plan.kind = Plan::Array;
          bool fits = true;
          for (uint64_t i = 0; i < arr.getNumElements() && fits; ++i) {
            plan.parts.emplace_back();
            fits = planFor(name + "[" + std::to_string(i) + "]", arr.getElementType(),
                           bitsOfType(arr.getElementType()), plan.parts.back());
          }
          if (fits)
            return true;
        }
        names.resize(start);
        widths.resize(start);
        plan.parts.clear();
        // A word of pieces from its low bit.
        plan.kind = Plan::Bits;
        plan.lowFirst = true;
        int64_t sum = 0;
        for (unsigned i = 0; sum < w; ++i) {
          std::string n = name + "__w" + std::to_string(i);
          auto *p = piece(n);
          if (!p)
            break;
          plan.pieces.push_back(unsigned(names.size()));
          names.push_back(n);
          widths.push_back(bitsOfState(p));
          sum += widths.back();
        }
        if (sum == w && plan.pieces.size() > 1)
          return true;
        names.resize(start);
        widths.resize(start);
        plan.pieces.clear();
        // An element or a field the other does not hold at all (nothing
        // reads it there): a piece all the same, a state of this module
        // alone. (A word's pieces have no bits to go by: all or none.)
        if (name != whole && !pieces.count(name) && !mine.count(name) && !twice.count(name) &&
            !isa_and_nonnull<hw::StructType, hw::ArrayType>(type) && sum == 0) {
          plan.kind = Plan::Whole;
          plan.pieces = {unsigned(names.size())};
          names.push_back(name);
          widths.push_back(w);
          return true;
        }
        return false;
      };
      Plan plan;
      Type type = mem ? Type(IntegerType::get(top.getContext(), unsigned(bitsOfState(state))))
                      : state->getResult(0).getType();
      if (fewer) {
        plan.type = type;
        plan.kind = Plan::Bits;
        plan.lowFirst = true;
        plan.pieces = {0, 1};
        names = {whole, whole + ":above"};
        widths = {bitsOfState(fewer), bitsOfState(state) - bitsOfState(fewer)};
      } else if (!planFor(whole, type, bitsOfState(state), plan)) {
        continue;
      }
      Location loc = state->getLoc();
      OpBuilder b(state);
      auto named = [&](unsigned i) { return b.getStringAttr(names[i]); };
      if (auto reg = dyn_cast<seq::FirRegOp>(state)) {
        // (A register reads its own next value's logic: the pieces first,
        // their next values once the whole is the pieces put together.)
        SmallVector<seq::FirRegOp> parts;
        SmallVector<Value> read;
        std::vector<int64_t> lows(names.size(), 0);
        // (Each piece's low bit in the whole: for the starting value.)
        std::function<void(const Plan &, int64_t)> place = [&](const Plan &p, int64_t lo) {
          int64_t w = bitsOfType(p.type);
          switch (p.kind) {
          case Plan::Whole:
            lows[p.pieces[0]] = lo;
            return;
          case Plan::Struct: {
            int64_t hi = lo + w;
            for (auto &part : p.parts) {
              hi -= bitsOfType(part.type);
              place(part, hi);
            }
            return;
          }
          case Plan::Array: {
            int64_t at = lo;
            for (auto &part : p.parts) {
              place(part, at);
              at += bitsOfType(part.type);
            }
            return;
          }
          case Plan::Bits: {
            int64_t at = p.lowFirst ? lo : lo + w;
            for (unsigned k : p.pieces) {
              if (!p.lowFirst)
                at -= widths[k];
              lows[k] = at;
              if (p.lowFirst)
                at += widths[k];
            }
            return;
          }
          }
        };
        place(plan, 0);
        for (unsigned i = 0; i < names.size(); ++i) {
          Type t = b.getIntegerType(unsigned(widths[i]));
          Value zero = hw::ConstantOp::create(b, loc, APInt(unsigned(widths[i]), 0));
          Attribute preset;
          if (auto p = reg.getPreset())
            preset = b.getIntegerAttr(t, p->extractBits(unsigned(widths[i]), unsigned(lows[i])));
          // (`above`: the bits above are a state of this module alone that
          // takes any value: what is shown with it free is shown of the
          // bits the register has there.)
          bool hold = fewer && i == 1;
          auto part = hold ? seq::FirRegOp::create(b, loc, zero, reg.getClk(), named(i))
                      : reg.getReset()
                          ? seq::FirRegOp::create(b, loc, zero, reg.getClk(), named(i), reg.getReset(),
                                                  zero, hw::InnerSymAttr(), reg.getIsAsync(), preset)
                          : seq::FirRegOp::create(b, loc, zero, reg.getClk(), named(i),
                                                  hw::InnerSymAttr(), preset);
          part->setDialectAttrs(reg->getDialectAttrs());
          parts.push_back(part);
          read.push_back(part.getResult());
        }
        reg.getResult().replaceAllUsesWith(join(b, loc, plan, read));
        // (Before the terminator: after everything the next value reads.)
        OpBuilder nb(m.getBodyBlock()->getTerminator());
        SmallVector<Value> next(names.size()), reset(names.size());
        explode(nb, loc, plan, reg.getNext(), widths, next);
        if (reg.getReset())
          explode(nb, loc, plan, reg.getResetValue(), widths, reset);
        for (unsigned i = 0; i < names.size(); ++i) {
          if (fewer && i == 1) {
            // (Its own complement: no value it keeps, so that nothing shows
            // it a constant -- the bits above are any bits.)
            Value ones = hw::ConstantOp::create(nb, loc, APInt::getAllOnes(unsigned(widths[i])));
            parts[i].getNextMutable().assign(comb::XorOp::create(nb, loc, parts[i].getResult(), ones));
            continue;
          }
          parts[i].getNextMutable().assign(next[i]);
          if (reg.getReset())
            parts[i].getResetValueMutable().assign(reset[i]);
        }
        reg.erase();
        continue;
      }
      // A memory: a memory a piece, each read the pieces' reads put
      // together, each write the pieces of the data. (Other ports, or a
      // mask of several bits: left whole.)
      auto memOp = cast<seq::FirMemOp>(state);
      auto memType = memOp.getType();
      bool plain = memType.getMaskWidth().value_or(1) <= 1;
      for (Operation *user : memOp.getMemory().getUsers())
        plain &= isa<seq::FirMemReadOp, seq::FirMemWriteOp>(user);
      if (!plain)
        continue;
      SmallVector<Value> parts;
      for (unsigned i = 0; i < names.size(); ++i) {
        auto partType = seq::FirMemType::get(b.getContext(), memType.getDepth(), unsigned(widths[i]),
                                             memType.getMaskWidth());
        auto fresh = seq::FirMemOp::create(b, loc, partType, memOp.getReadLatency(), memOp.getWriteLatency(),
                                           memOp.getRuw(), memOp.getWuw(), named(i), {}, {},
                                           memOp.getPrefixAttr(), memOp.getOutputFileAttr());
        fresh->setDialectAttrs(memOp->getDialectAttrs());
        parts.push_back(fresh.getMemory());
      }
      SmallVector<Operation *> users(memOp.getMemory().getUsers());
      for (Operation *user : users) {
        OpBuilder ub(user);
        if (auto rd = dyn_cast<seq::FirMemReadOp>(user)) {
          SmallVector<Value> data;
          for (Value part : parts)
            data.push_back(seq::FirMemReadOp::create(ub, rd.getLoc(), part, rd.getAddress(), rd.getClk(),
                                                     rd.getEnable()));
          rd.getData().replaceAllUsesWith(join(ub, rd.getLoc(), plan, data));
          rd.erase();
        } else {
          auto wr = cast<seq::FirMemWriteOp>(user);
          SmallVector<Value> data(names.size());
          explode(ub, wr.getLoc(), plan, wr.getData(), widths, data);
          for (unsigned i = 0; i < names.size(); ++i)
            seq::FirMemWriteOp::create(ub, wr.getLoc(), parts[i], wr.getAddress(), wr.getClk(),
                                       wr.getEnable(), data[i], wr.getMask());
          wr.erase();
        }
      }
      memOp.erase();
    }
  }
#endif
}

struct PadArrayReadsPass : public foldsim::impl::PadArrayReadsBase<PadArrayReadsPass> {
  using PadArrayReadsBase::PadArrayReadsBase;
  void runOnOperation() override {
    ModuleOp top = getOperation();
#ifndef FOLDSCOUT_ENABLE
    top.emitError("foldsim-pad-array-reads is FoldScout's, which this foldsim is built without "
                  "(cmake -DFOLDSCOUT_ENABLE=ON)");
    return signalPassFailure();
#else
    for (auto m : top.getOps<hw::HWModuleOp>()) {
      SmallVector<hw::ArrayGetOp> gets(m.getBodyBlock()->getOps<hw::ArrayGetOp>());
      llvm::StringSet<> said;
      for (auto get : gets) {
        auto arr = dyn_cast<hw::ArrayType>(get.getInput().getType());
        unsigned bits = hw::getBitWidth(get.getIndex().getType());
        if (!arr || bits >= 32 || get.getIndex().getDefiningOp<hw::ConstantOp>())
          continue;
        uint64_t n = arr.getNumElements(), full = uint64_t(1) << bits;
        int64_t w = hw::getBitWidth(arr.getElementType());
        if (full <= n || w <= 0)
          continue;
        OpBuilder b(get);
        Location loc = get.getLoc();
        Type pad = hw::ArrayType::get(arr.getElementType(), full - n);
        Value zeros = hw::BitcastOp::create(
            b, loc, pad, hw::ConstantOp::create(b, loc, APInt(unsigned(w * (full - n)), 0)));
        // (array_concat takes the high elements first.)
        Value padded = hw::ArrayConcatOp::create(b, loc, ArrayRef<Value>{zeros, get.getInput()});
        get.getInputMutable().assign(padded);
        std::string what = (Twine(n) + " elements read at an index of " + Twine(bits) + " bits").str();
        if (said.insert(what).second)
          m.emitWarning("foldsim-pad-array-reads: '")
              << m.getModuleName() << "': an array of " << what
              << ": the same while no index passes its array";
      }
    }
#endif
  }
};

struct MuxFieldsPass : public foldsim::impl::MuxFieldsBase<MuxFieldsPass> {
  using MuxFieldsBase::MuxFieldsBase;
  void runOnOperation() override {
    ModuleOp top = getOperation();
#ifndef FOLDSCOUT_ENABLE
    top.emitError("foldsim-mux-fields is FoldScout's, which this foldsim is built without "
                  "(cmake -DFOLDSCOUT_ENABLE=ON)");
    return signalPassFailure();
#else
    for (auto m : top.getOps<hw::HWModuleOp>()) {
      Block *body = m.getBodyBlock();
      auto width = [](Value v) -> unsigned {
        auto t = dyn_cast<IntegerType>(v.getType());
        return t ? t.getWidth() : 0;
      };
      std::map<std::tuple<void *, unsigned, unsigned>, Value> memo;
      SmallVector<Operation *> work;
      // Bits [lo, lo + w) of `x`.
      std::function<Value(Value, unsigned, unsigned)> slice = [&](Value x, unsigned lo, unsigned w) -> Value {
        if (lo == 0 && w == width(x))
          return x;
        auto key = std::make_tuple(x.getAsOpaquePointer(), lo, w);
        if (auto it = memo.find(key); it != memo.end())
          return it->second;
        OpBuilder b(body->getTerminator());
        Location loc = m.getLoc();
        Value r;
        Operation *d = x.getDefiningOp();
        if (auto e = dyn_cast_or_null<comb::ExtractOp>(d)) {
          r = slice(e.getInput(), e.getLowBit() + lo, w);
        } else if (auto c = dyn_cast_or_null<comb::ConcatOp>(d)) {
          SmallVector<Value> parts; // (low first)
          unsigned off = 0;
          for (unsigned q = c.getNumOperands(); q-- > 0;) {
            Value o = c.getOperand(q);
            unsigned n = width(o), from = std::max(lo, off), to = std::min(lo + w, off + n);
            if (from < to)
              parts.push_back(slice(o, from - off, to - from));
            off += n;
          }
          std::reverse(parts.begin(), parts.end());
          r = parts.size() == 1 ? parts[0] : Value(comb::ConcatOp::create(b, loc, parts));
        } else if (auto mux = dyn_cast_or_null<comb::MuxOp>(d)) {
          auto made = comb::MuxOp::create(b, loc, mux.getCond(), slice(mux.getTrueValue(), lo, w),
                                          slice(mux.getFalseValue(), lo, w), mux.getTwoState());
          work.push_back(made);
          r = made;
        } else if (auto k = dyn_cast_or_null<hw::ConstantOp>(d)) {
          r = hw::ConstantOp::create(b, loc, k.getValue().extractBits(w, lo));
        } else if (d && (isa<comb::AndOp, comb::OrOp, comb::XorOp>(d) ||
                         (lo == 0 && isa<comb::AddOp, comb::MulOp, comb::SubOp>(d)))) {
          // (Bit by bit; a sum's, a difference's or a product's low bits
          // are those of its operands' low bits.)
          SmallVector<Value> operands;
          for (Value o : d->getOperands())
            operands.push_back(slice(o, lo, w));
          OperationState state(loc, d->getName());
          state.addOperands(operands);
          state.addTypes(b.getIntegerType(w));
          state.addAttributes(d->getAttrs());
          r = b.create(state)->getResult(0);
        } else {
          r = comb::ExtractOp::create(b, loc, x, lo, w);
        }
        return memo[key] = r;
      };
      for (auto &op : *body)
        if (isa<comb::MuxOp, comb::ExtractOp>(op))
          work.push_back(&op);
      DenseSet<Operation *> gone;
      for (size_t at = 0; at < work.size(); ++at) {
        Operation *op = work[at];
        if (gone.count(op))
          continue;
        if (auto e = dyn_cast<comb::ExtractOp>(op)) {
          if (!e.getInput().getDefiningOp() ||
              !isa<comb::MuxOp, comb::ConcatOp, comb::ExtractOp, comb::AndOp, comb::OrOp, comb::XorOp, comb::AddOp,
                   comb::MulOp, comb::SubOp>(e.getInput().getDefiningOp()))
            continue;
          Value r = slice(e.getInput(), e.getLowBit(), width(e.getResult()));
          if (r != e.getResult()) {
            e.getResult().replaceAllUsesWith(r);
            // (Its slices are remembered by the value: kept until the end.)
          }
          continue;
        }
        auto mux = cast<comb::MuxOp>(op);
        unsigned w = width(mux.getResult());
        if (w < 2)
          continue;
        // The places where either operand is put together.
        std::set<unsigned> cuts;
        for (Value side : {mux.getTrueValue(), mux.getFalseValue()})
          if (auto c = side.getDefiningOp<comb::ConcatOp>()) {
            unsigned off = 0;
            for (unsigned q = c.getNumOperands(); q-- > 1;) {
              off += width(c.getOperand(q));
              cuts.insert(off);
            }
          }
        if (cuts.empty())
          continue;
        cuts.insert(w);
        OpBuilder b(body->getTerminator());
        SmallVector<Value> parts;
        unsigned lo = 0;
        for (unsigned hi : cuts) {
          auto part = comb::MuxOp::create(b, mux.getLoc(), mux.getCond(), slice(mux.getTrueValue(), lo, hi - lo),
                                          slice(mux.getFalseValue(), lo, hi - lo), mux.getTwoState());
          work.push_back(part);
          parts.push_back(part);
          lo = hi;
        }
        std::reverse(parts.begin(), parts.end());
        Value whole = comb::ConcatOp::create(b, mux.getLoc(), parts);
        // (What was sliced out of this select reads the new parts.)
        mux.getResult().replaceAllUsesWith(whole);
      }
      // In the module of two compared (foldsim-equiv's, outputs `a:<name>`
      // and `b:<name>`): a pair put together at other places in the two is
      // put together at the places of both, each part of one then against
      // the part of the other.
      Operation *term = body->getTerminator();
      llvm::StringMap<unsigned> outputs;
      for (unsigned i = 0; i < term->getNumOperands(); ++i)
        outputs[m.getOutputName(i)] = i;
      auto cutsOf = [&](Value v, std::set<unsigned> &cuts) {
        if (auto c = v.getDefiningOp<comb::ConcatOp>()) {
          unsigned off = 0;
          for (unsigned q = c.getNumOperands(); q-- > 1;) {
            off += width(c.getOperand(q));
            cuts.insert(off);
          }
        }
      };
      for (auto &entry : outputs) {
        StringRef name = entry.first();
        if (!name.starts_with("a:"))
          continue;
        auto other = outputs.find(("b:" + name.drop_front(2)).str());
        if (other == outputs.end())
          continue;
        Value x = term->getOperand(entry.second), y = term->getOperand(other->second);
        unsigned w = width(x);
        if (w < 2 || width(y) != w || x == y)
          continue;
        std::set<unsigned> mine, theirs;
        cutsOf(x, mine);
        cutsOf(y, theirs);
        if (mine == theirs)
          continue;
        std::set<unsigned> cuts(mine);
        cuts.insert(theirs.begin(), theirs.end());
        cuts.insert(w);
        OpBuilder b(term);
        for (auto [operand, v] : {std::pair<unsigned, Value>{entry.second, x}, {other->second, y}}) {
          SmallVector<Value> parts;
          unsigned lo = 0;
          for (unsigned hi : cuts) {
            parts.push_back(slice(v, lo, hi - lo));
            lo = hi;
          }
          std::reverse(parts.begin(), parts.end());
          term->setOperand(operand, comb::ConcatOp::create(b, m.getLoc(), parts));
        }
      }
    }
#endif
  }
};

struct OpenInstancesPass : public foldsim::impl::OpenInstancesBase<OpenInstancesPass> {
  using OpenInstancesBase::OpenInstancesBase;
  void runOnOperation() override;
};

void OpenInstancesPass::runOnOperation() {
  ModuleOp top = getOperation();
#ifndef FOLDSCOUT_ENABLE
  top.emitError("foldsim-open-instances is FoldScout's, which this foldsim is built without "
                "(cmake -DFOLDSCOUT_ENABLE=ON)");
  return signalPassFailure();
#else
  SmallVector<hw::HWModuleOp> mods(top.getOps<hw::HWModuleOp>());
  for (hw::HWModuleOp m : mods) {
    Block *body = m.getBodyBlock();
    SmallVector<hw::InstanceOp> instances(body->getOps<hw::InstanceOp>());
    if (instances.empty())
      continue;
    MLIRContext *ctx = m.getContext();
    Location loc = m.getLoc();
    auto old = m.getPortList();
    SmallVector<hw::PortInfo> inputs, outputs;
    llvm::StringSet<> names;
    for (auto &p : old) {
      (p.dir == hw::ModulePort::Direction::Output ? outputs : inputs).push_back(p);
      names.insert(p.name.getValue());
    }
    unsigned ownInputs = inputs.size();
    bool unique = true;
    auto port = [&](hw::InstanceOp inst, StringRef name, Type type, bool out) {
      hw::PortInfo q;
      std::string full =
          (inst.getInstanceName() + ":" + inst.getReferencedModuleName() + "." + name).str();
      if (!names.insert(full).second) {
        inst.emitError("foldsim-open-instances: '") << m.getModuleName() << "': two ports " << full;
        unique = false;
      }
      q.name = StringAttr::get(ctx, full);
      q.dir = out ? hw::ModulePort::Direction::Output : hw::ModulePort::Direction::Input;
      q.type = type;
      (out ? outputs : inputs).push_back(q);
    };
    SmallVector<Value> given;
    for (auto inst : instances) {
      for (unsigned r = 0; r < inst.getNumResults(); ++r)
        port(inst, inst.getOutputName(r), inst.getResult(r).getType(), false);
      for (unsigned a = 0; a < inst.getNumOperands(); ++a) {
        port(inst, inst.getInputName(a), inst.getOperand(a).getType(), true);
        given.push_back(inst.getOperand(a));
      }
    }
    if (!unique)
      return signalPassFailure();
    SmallVector<hw::PortInfo> all(inputs);
    all.append(outputs.begin(), outputs.end());
    OpBuilder rb(m);
    auto nm = hw::HWModuleOp::create(rb, loc, m.getNameAttr(), hw::ModulePortInfo(all));
    if (auto vis = m->getAttr("sym_visibility"))
      nm->setAttr("sym_visibility", vis);
    Block *nb = nm.getBodyBlock();
    nb->getTerminator()->erase();
    for (unsigned a = 0; a < body->getNumArguments(); ++a)
      body->getArgument(a).replaceAllUsesWith(nb->getArgument(a));
    unsigned arg = ownInputs;
    for (auto inst : instances)
      for (unsigned r = 0; r < inst.getNumResults(); ++r)
        inst.getResult(r).replaceAllUsesWith(nb->getArgument(arg++));
    // (After the replacement: an instance that read another's result gives
    // the input in its place.)
    given.clear();
    for (auto inst : instances)
      for (unsigned a = 0; a < inst.getNumOperands(); ++a)
        given.push_back(inst.getOperand(a));
    Operation *term = body->getTerminator();
    SmallVector<Value> results(term->getOperands());
    results.append(given.begin(), given.end());
    for (auto inst : instances)
      inst.erase();
    OpBuilder ob(term);
    hw::OutputOp::create(ob, loc, results);
    term->erase();
    nb->getOperations().splice(nb->end(), body->getOperations());
    m.erase();
  }
#endif
}

struct KeyedStartsPass : public foldsim::impl::KeyedStartsBase<KeyedStartsPass> {
  using KeyedStartsBase::KeyedStartsBase;
  void runOnOperation() override;
};

void KeyedStartsPass::runOnOperation() {
  ModuleOp top = getOperation();
#ifndef FOLDSCOUT_ENABLE
  top.emitError("foldsim-keyed-starts is FoldScout's, which this foldsim is built without "
                "(cmake -DFOLDSCOUT_ENABLE=ON)");
  return signalPassFailure();
#else
  SmallVector<std::string> specs(inputs.begin(), inputs.end());
  unsigned n = foldsim::keyedStartOutputs(top, specs);
  llvm::errs() << "foldsim-keyed-starts: " << n << " outputs rewritten\n";
#endif
}

struct ReadKeysPass : public foldsim::impl::ReadKeysBase<ReadKeysPass> {
  using ReadKeysBase::ReadKeysBase;
  void runOnOperation() override;
};

void ReadKeysPass::runOnOperation() {
  ModuleOp top = getOperation();
#ifndef FOLDSCOUT_ENABLE
  top.emitError("foldsim-read-keys is FoldScout's, which this foldsim is built without "
                "(cmake -DFOLDSCOUT_ENABLE=ON)");
  return signalPassFailure();
#else
  MLIRContext *ctx = top.getContext();
  /// A table: the value at each key, in the order listed.
  using Table = SmallVector<std::pair<uint64_t, APInt>>;
  auto rowsOf = [](StringRef text, Table &table) {
    SmallVector<StringRef> rows;
    text.split(rows, '/');
    for (auto row : rows) {
      auto [k, v] = row.split('=');
      uint64_t key = 0;
      APInt value;
      if (k.getAsInteger(10, key) || v.getAsInteger(0, value))
        return false;
      table.push_back({key, value});
    }
    return !table.empty();
  };
  /// An input of a model read from a table.
  struct Read {
    unsigned arg;
    std::string port;
    Table table;
  };
  llvm::StringMap<hw::HWModuleOp> modules;
  SmallVector<hw::HWModuleOp> order;
  for (auto m : top.getOps<hw::HWModuleOp>())
    modules[m.getModuleName()] = m;
  std::map<std::string, SmallVector<Read>> reads;
  std::map<std::string, std::vector<uint64_t>> keysOf;
  bool ok = true;
  auto keyed = [&](hw::HWModuleOp m, StringRef port, const Table &table) {
    std::vector<uint64_t> keys;
    for (auto &row : table)
      keys.push_back(row.first);
    std::sort(keys.begin(), keys.end());
    auto [it, fresh] = keysOf.emplace(port.str(), keys);
    if (!fresh && it->second != keys) {
      m.emitError("foldsim-read-keys: '")
          << m.getModuleName() << "': a table of " << port << " lists other keys than another";
      ok = false;
    }
  };
  auto argOf = [](hw::HWModuleOp m, StringRef name) -> int {
    for (unsigned i = 0; i < m.getNumInputPorts(); ++i)
      if (m.getInputName(i) == name)
        return int(i);
    return -1;
  };
  for (auto m : top.getOps<hw::HWModuleOp>()) {
    SmallVector<std::string> entries;
    if (auto own = m->getAttrOfType<ArrayAttr>("foldsim.runtime_inputs"))
      for (auto entry : own.getAsValueRange<StringAttr>())
        entries.push_back(entry.str());
    for (auto &spec : inputs)
      if (auto [name, entry] = StringRef(spec).split(':'); name == m.getModuleName())
        entries.push_back(entry.str());
    llvm::StringSet<> seen;
    for (auto &entry : entries) {
      auto [head, text] = StringRef(entry).split('@');
      auto [name, given] = head.split('=');
      Read r;
      int arg = argOf(m, name);
      if (text.empty() || arg < 0 || !rowsOf(text, r.table) ||
          !isa<IntegerType>(m.getBodyBlock()->getArgument(arg).getType()) ||
          !seen.insert(name).second)
        continue;
      r.arg = unsigned(arg);
      r.port = given.empty() ? (m.getModuleName() + "_" + name).str() : given.str();
      keyed(m, r.port, r.table);
      reads[m.getModuleName().str()].push_back(std::move(r));
    }
  }
  if (!ok)
    return signalPassFailure();
  // The ports each module needs: its own tables' and those of the modules
  // it holds; the modules it holds first.
  std::map<std::string, std::set<std::string>> need;
  llvm::StringSet<> visited;
  std::function<void(hw::HWModuleOp)> visit = [&](hw::HWModuleOp m) {
    if (!visited.insert(m.getModuleName()).second)
      return;
    auto &mine = need[m.getModuleName().str()];
    for (auto &r : reads[m.getModuleName().str()])
      mine.insert(r.port);
    SmallVector<hw::InstanceOp> instances(m.getBodyBlock()->getOps<hw::InstanceOp>());
    for (auto inst : instances)
      if (auto child = modules.lookup(inst.getReferencedModuleName())) {
        visit(child);
        auto &theirs = need[child.getModuleName().str()];
        need[m.getModuleName().str()].insert(theirs.begin(), theirs.end());
      }
    order.push_back(m);
  };
  SmallVector<hw::HWModuleOp> all(top.getOps<hw::HWModuleOp>());
  for (auto m : all)
    visit(m);
  auto bitsOf = [&](const std::string &port) {
    uint64_t most = keysOf[port].back();
    unsigned bits = 1;
    while (bits < 64 && (most >> bits))
      ++bits;
    return bits;
  };
  /// The table's value at the key `key` carries, of `width` bits.
  auto pick = [&](OpBuilder &b, Location loc, Value key, const Table &table, unsigned width) {
    unsigned bits = cast<IntegerType>(key.getType()).getWidth();
    Value value = hw::ConstantOp::create(b, loc, table[0].second.zextOrTrunc(width));
    for (auto &row : llvm::drop_begin(table)) {
      Value at = hw::ConstantOp::create(b, loc, APInt(bits, row.first));
      Value is = comb::ICmpOp::create(b, loc, comb::ICmpPredicate::eq, key, at);
      Value v = hw::ConstantOp::create(b, loc, row.second.zextOrTrunc(width));
      value = comb::MuxOp::create(b, loc, is, v, value);
    }
    return value;
  };
  for (auto m : order) {
    auto &mine = need[m.getModuleName().str()];
    if (mine.empty())
      continue;
    Block *body = m.getBodyBlock();
    Location loc = m.getLoc();
    llvm::StringMap<Value> key;
    for (auto &port : mine) {
      if (argOf(m, port) >= 0) {
        m.emitError("foldsim-read-keys: '") << m.getModuleName() << "' has a port " << port;
        return signalPassFailure();
      }
      key[port] = m.appendInput(port, IntegerType::get(ctx, bitsOf(port))).second;
    }
    OpBuilder b = OpBuilder::atBlockBegin(body);
    for (auto &r : reads[m.getModuleName().str()]) {
      Value arg = body->getArgument(r.arg);
      arg.replaceAllUsesWith(
          pick(b, loc, key[r.port], r.table, cast<IntegerType>(arg.getType()).getWidth()));
    }
    SmallVector<hw::InstanceOp> instances(body->getOps<hw::InstanceOp>());
    for (auto old : instances) {
      auto child = modules.lookup(old.getReferencedModuleName());
      if (!child)
        continue;
      auto &theirs = need[child.getModuleName().str()];
      if (theirs.empty())
        continue;
      OpBuilder ib(old);
      SmallVector<Value> operands(old.getOperands());
      for (auto &port : theirs)
        operands.push_back(key[port]);
      auto fresh = hw::InstanceOp::create(ib, old.getLoc(), child, old.getInstanceNameAttr(),
                                          operands, old.getParametersAttr(), old.getInnerSymAttr());
      fresh->setDiscardableAttrs(old->getDiscardableAttrDictionary());
      for (unsigned r = 0; r < old.getNumResults(); ++r)
        old.getResult(r).replaceAllUsesWith(fresh.getResult(r));
      old.erase();
    }
  }
#endif
}

} // namespace
