//===- SplitWiredOutputs.cpp - An output made of fields: a port a field ---===//
//
// Part of the foldsim project, under the Apache License v2.0 with LLVM Exceptions.
// See https://llvm.org/LICENSE.txt for license information.
// SPDX-License-Identifier: Apache-2.0 WITH LLVM-exception
//
//===----------------------------------------------------------------------===//
//
// `foldsim-split-wired-outputs` (FoldScout): an output port of a module that
// is a word put together by wiring from several values (a concat of its
// classes' results, an array of packed structs whose fields are other
// instances' ports) is replaced by one port per field. A field is a maximal
// run of the port's bits that are consecutive bits of one value, through
// wiring alone (concat, extract, bitcast, wire, struct and array fields at
// constant places); the fields are counted from the port's low bit,
// `<port>_<k>`, each an integer of its bits. A port of struct type is cut
// into its leaf fields instead, by name (`<port>_<field>[_<field>...]`): a
// class's output that its holder's netlist takes apart by wiring, its fields
// at offsets in the struct's bits. Every instance of the module is rebuilt:
// its new results put back together into the old value, which what reads it
// reads as before. No logic changes, so the design is the same.
//
// Why: such a word is wiring in the module's netlist (an output that only
// wires out its classes' results is not passed through its model), fixed at
// the largest value FoldScout builds, while the fields' widths may follow a
// parameter at different rates: the offsets of the fields in the word then
// move between values, and the word at a smaller value is no function of
// the largest's that wiring can make. Field by field, each is its own
// width's (the low bits of the largest's, zeros above), as any port is; the
// reader puts the word together in its own logic, which its model holds at
// every value (a struct's fields, likewise, each where the holder's wiring
// reads it, whatever the others' widths). FoldScout names the ports
// (`ports`), those whose wiring it found to differ so between values, and
// every value's design is split by the same rule.
//
// Prints `split-wired-outputs: <module> <port> <fields>` for each port.
//
//===----------------------------------------------------------------------===//

#include "foldsim/Passes.h"
#include "circt/Dialect/Comb/CombOps.h"
#include "circt/Dialect/HW/HWOps.h"
#include "circt/Dialect/Seq/SeqOps.h"
#include "mlir/IR/Builders.h"
#include "mlir/IR/Matchers.h"
#include "llvm/ADT/DenseMap.h"
#include "llvm/ADT/StringMap.h"
#include "llvm/ADT/StringSet.h"
#include "llvm/Support/raw_ostream.h"
#include <functional>

namespace foldsim {
#define GEN_PASS_DEF_SPLITWIREDOUTPUTS
#include "foldsim/Passes.h.inc"
} // namespace foldsim

using namespace mlir;
using namespace circt;

namespace {

#ifdef FOLDSCOUT_ENABLE
int64_t widthOf(Type t) {
  if (isa<seq::ClockType>(t))
    return 1;
  return hw::getBitWidth(t);
}

int64_t fieldOffset(hw::StructType st, unsigned i) {
  int64_t off = 0;
  auto els = st.getElements();
  for (unsigned f = i + 1; f < els.size(); ++f)
    off += widthOf(els[f].type);
  return off;
}

/// Each bit of a value, through wiring: the value it is a bit of and its
/// place there (a value that is not wiring is its own).
struct Sources {
  DenseMap<Value, std::vector<std::pair<Value, int64_t>>> memo;

  const std::vector<std::pair<Value, int64_t>> &of(Value v) {
    auto it = memo.find(v);
    if (it != memo.end())
      return it->second;
    int64_t w = std::max<int64_t>(widthOf(v.getType()), 0);
    std::vector<std::pair<Value, int64_t>> bits;
    for (int64_t j = 0; j < w; ++j)
      bits.push_back({v, j});
    // (A placeholder while this value is followed: a loop through wiring
    // stops at it.)
    memo[v] = bits;
    Operation *d = v.getDefiningOp();
    APInt c;
    if (!d) {
    } else if (auto ex = dyn_cast<comb::ExtractOp>(d)) {
      auto is = of(ex.getInput());
      for (int64_t j = 0; j < w; ++j)
        bits[j] = is[ex.getLowBit() + j];
    } else if (isa<hw::BitcastOp, hw::WireOp>(d) &&
               widthOf(d->getOperand(0).getType()) == w) {
      bits = of(d->getOperand(0));
    } else if (isa<comb::ConcatOp, hw::StructCreateOp, hw::ArrayCreateOp>(d)) {
      int64_t off = 0;
      for (unsigned q = d->getNumOperands(); q-- > 0;) {
        auto is = of(d->getOperand(q));
        for (int64_t j = 0; j < (int64_t)is.size() && off + j < w; ++j)
          bits[off + j] = is[j];
        off += is.size();
      }
    } else if (auto se = dyn_cast<hw::StructExtractOp>(d)) {
      auto st = cast<hw::StructType>(se.getInput().getType());
      auto is = of(se.getInput());
      int64_t off = fieldOffset(st, se.getFieldIndex());
      for (int64_t j = 0; j < w; ++j)
        bits[j] = is[off + j];
    } else if (auto ag = dyn_cast<hw::ArrayGetOp>(d)) {
      auto at = cast<hw::ArrayType>(ag.getInput().getType());
      if (matchPattern(ag.getIndex(), m_ConstantInt(&c)) &&
          c.getZExtValue() < at.getNumElements()) {
        auto is = of(ag.getInput());
        int64_t off = c.getZExtValue() * widthOf(at.getElementType());
        for (int64_t j = 0; j < w; ++j)
          bits[j] = is[off + j];
      }
    }
    return memo[v] = std::move(bits);
  }
};

/// A struct's leaf fields, each with the field indices that reach it, its
/// name and its low bit; the first field in the high bits.
struct Leaf {
  SmallVector<unsigned> path;
  std::string name;
  int64_t lo, w;
  Type type;
  /// (A port that is an array of records: the element the leaf is of.)
  int elem = -1;
  hw::StructType record = {};
};
void leaves(Type t, SmallVector<unsigned> &path, const std::string &name,
            int64_t base, std::vector<Leaf> &out) {
  if (auto st = dyn_cast<hw::StructType>(t)) {
    auto els = st.getElements();
    for (unsigned i = 0; i < els.size(); ++i) {
      path.push_back(i);
      leaves(els[i].type, path, name + "_" + els[i].name.getValue().str(),
             base + fieldOffset(st, i), out);
      path.pop_back();
    }
    return;
  }
  // (A leaf as bits: a union or an array is its bits on the port, the
  // module and the holder casting.)
  out.push_back({path, name, base, widthOf(t), IntegerType::get(t.getContext(), widthOf(t))});
}

Value asInt(OpBuilder &b, Location loc, Value v) {
  if (isa<IntegerType>(v.getType()))
    return v;
  return hw::BitcastOp::create(b, loc, b.getIntegerType(widthOf(v.getType())),
                               v);
}

/// The record of each element of a port that is an array of records: the
/// element type where it is a struct; for an array of words, the struct
/// type every word is cast from where the module makes the port (an
/// output: an array_create of casts of structs of one type) or cast to
/// where it reads it (an input: its elements, at constant indices, cast to
/// structs of one type). Null where there is none, or more than one.
hw::StructType recordOf(hw::ArrayType at, Value v, bool output) {
  if (auto st = dyn_cast<hw::StructType>(at.getElementType()))
    return st;
  if (!isa<IntegerType>(at.getElementType()))
    return {};
  hw::StructType found;
  bool agree = true;
  auto take = [&](Type t) {
    auto st = dyn_cast<hw::StructType>(t);
    if (!st || widthOf(st) != widthOf(at.getElementType()))
      return false;
    agree &= !found || found == st;
    found = st;
    return true;
  };
  if (output) {
    // (The value that is exactly bits [lo, lo + w) of `x`, through wiring:
    // an element of an array_create, an operand of a concat, a cast.)
    std::function<Value(Value, int64_t, int64_t)> exactly = [&](Value x, int64_t lo,
                                                               int64_t w) -> Value {
      if (lo == 0 && widthOf(x.getType()) == w)
        if (auto cast = x.getDefiningOp<hw::BitcastOp>(); cast && isa<hw::StructType>(cast.getInput().getType()))
          return x;
      Operation *d = x.getDefiningOp();
      if (!d)
        return {};
      if (isa<hw::WireOp, hw::BitcastOp>(d) && widthOf(d->getOperand(0).getType()) == widthOf(x.getType()))
        return exactly(d->getOperand(0), lo, w);
      if (isa<comb::ConcatOp, hw::ArrayCreateOp>(d)) {
        int64_t off = 0;
        for (unsigned q = d->getNumOperands(); q-- > 0;) {
          int64_t n = widthOf(d->getOperand(q).getType());
          if (lo >= off && lo + w <= off + n)
            return exactly(d->getOperand(q), lo - off, w);
          off += n;
        }
      }
      return {};
    };
    int64_t w = widthOf(at.getElementType());
    for (unsigned i = 0; i < at.getNumElements(); ++i) {
      Value e = exactly(v, int64_t(i) * w, w);
      if (!e || !take(e.getDefiningOp<hw::BitcastOp>().getInput().getType()))
        return {};
    }
  } else {
    for (Operation *user : v.getUsers())
      if (auto get = dyn_cast<hw::ArrayGetOp>(user))
        for (Operation *reader : get->getUsers())
          if (auto cast = dyn_cast<hw::BitcastOp>(reader))
            if (isa<hw::StructType>(cast.getType()))
              take(cast.getType());
  }
  return agree ? found : hw::StructType();
}

/// Element `i` of the array `v`, as its record `st`.
Value elementAs(OpBuilder &b, Location loc, Value v, unsigned i, hw::StructType st) {
  auto at = cast<hw::ArrayType>(v.getType());
  unsigned bits = llvm::Log2_64_Ceil(at.getNumElements());
  Value index = hw::ConstantOp::create(b, loc, APInt(bits, i));
  Value e = hw::ArrayGetOp::create(b, loc, v, index);
  return e.getType() == st ? e : Value(hw::BitcastOp::create(b, loc, st, e));
}
#endif

struct SplitWiredOutputsPass
    : public foldsim::impl::SplitWiredOutputsBase<SplitWiredOutputsPass> {
  using SplitWiredOutputsBase::SplitWiredOutputsBase;
  void runOnOperation() override;
};

void SplitWiredOutputsPass::runOnOperation() {
#ifndef FOLDSCOUT_ENABLE
  getOperation().emitError("foldsim-split-wired-outputs is FoldScout's, which "
                           "this foldsim is built without (cmake "
                           "-DFOLDSCOUT_ENABLE=ON)");
  return signalPassFailure();
#else
  ModuleOp top = getOperation();
  // MODULE:PORT,...
  llvm::StringMap<llvm::StringSet<>> wanted;
  SmallVector<StringRef> items;
  StringRef(ports).split(items, ',', -1, false);
  for (StringRef item : items) {
    auto [mod, port] = item.split(':');
    if (mod.empty() || port.empty()) {
      top.emitError("split-wired-outputs: not MODULE:PORT: ") << item;
      return signalPassFailure();
    }
    wanted[mod].insert(port);
  }
  // (`structs`: every port of struct type of these modules, inputs too.)
  llvm::StringSet<> whole;
  items.clear();
  StringRef(structs).split(items, ',', -1, false);
  for (StringRef item : items)
    whole.insert(item);
  llvm::StringMap<SmallVector<hw::InstanceOp>> users;
  top.walk([&](hw::InstanceOp inst) {
    users[inst.getReferencedModuleName()].push_back(inst);
  });
  SmallVector<hw::HWModuleOp> mods(top.getOps<hw::HWModuleOp>());
  // (The modules that hold an instance of a module cut.)
  llvm::StringSet<> holders;
  for (hw::HWModuleOp m : mods) {
    auto w = wanted.find(m.getModuleName());
    bool structPorts = whole.contains(m.getModuleName());
    auto ports_ = m.getPortList();
    // (`structs`: a port a leaf, as bits -- a union or an array leaf cast
    // on either side, so that no port is of a type the checks cannot take
    // apart; a struct with a leaf of no bits stays whole.)
    auto leafy = [&](Type type) {
      std::vector<Leaf> ls;
      SmallVector<unsigned> path;
      leaves(type, path, "", 0, ls);
      return llvm::all_of(ls, [](Leaf &l) { return l.w > 0; });
    };
    // (`structs`: a port that is an array of records, each element's
    // leaves: `<port>_<element>_<field>`.)
    llvm::StringMap<hw::StructType> records;
    if (structPorts) {
      unsigned in = 0, out = 0;
      for (auto &p : ports_) {
        bool output = p.dir == hw::ModulePort::Direction::Output;
        Value v = output ? m.getBodyBlock()->getTerminator()->getOperand(out++)
                         : m.getBodyBlock()->getArgument(in++);
        auto at = dyn_cast<hw::ArrayType>(p.type);
        if (!at || widthOf(p.type) <= 0)
          continue;
        // (Not a record with a union: a union leaf as bits is cast back
        // to the union, which the size generalization cannot take apart.)
        std::function<bool(Type)> unions = [&](Type t) -> bool {
          if (isa<hw::UnionType>(t))
            return true;
          if (auto st = dyn_cast<hw::StructType>(t))
            return llvm::any_of(st.getElements(), [&](auto &e) { return unions(e.type); });
          if (auto a = dyn_cast<hw::ArrayType>(t))
            return unions(a.getElementType());
          return false;
        };
        if (auto st = recordOf(at, v, output); st && leafy(st) && !unions(st))
          records[p.name.getValue()] = st;
      }
    }
    auto recordAt = [&](hw::PortInfo &p) {
      auto it = records.find(p.name.getValue());
      return it == records.end() ? hw::StructType() : it->second;
    };
    auto cut = [&](hw::PortInfo &p) {
      return widthOf(p.type) > 0 &&
             ((structPorts && isa<hw::StructType>(p.type) && leafy(p.type)) || recordAt(p) ||
              (w != wanted.end() && w->second.count(p.name.getValue()) &&
               p.dir == hw::ModulePort::Direction::Output && !isa<seq::ClockType>(p.type)));
    };
    if (llvm::none_of(ports_, cut))
      continue;
    auto *body = m.getBodyBlock();
    Operation *term = body->getTerminator();
    // Each input of struct type cut: its leaf fields by name, the first
    // field first; none where the input stays.
    std::vector<std::vector<Leaf>> inFields;
    for (auto &p : ports_) {
      if (p.dir == hw::ModulePort::Direction::Output)
        continue;
      std::vector<Leaf> ls;
      if (auto st = recordAt(p)) {
        unsigned n = unsigned(cast<hw::ArrayType>(p.type).getNumElements());
        for (unsigned i = 0; i < n; ++i) {
          SmallVector<unsigned> path;
          size_t first = ls.size();
          leaves(st, path, (p.name.getValue() + "_" + Twine(i)).str(), 0, ls);
          for (size_t k = first; k < ls.size(); ++k) {
            ls[k].elem = int(i);
            ls[k].record = st;
          }
        }
        llvm::errs() << "split-wired-outputs: " << m.getModuleName() << " "
                     << p.name.getValue() << " " << ls.size() << " (input, " << n << " records)\n";
      } else if (structPorts && cut(p)) {
        SmallVector<unsigned> path;
        leaves(p.type, path, p.name.getValue().str(), 0, ls);
        llvm::errs() << "split-wired-outputs: " << m.getModuleName() << " "
                     << p.name.getValue() << " " << ls.size() << " (input)\n";
      }
      inFields.push_back(std::move(ls));
    }
    // Each output's fields: (value, low bit, bits), low first, or (a struct
    // port) its leaf fields by name, the first field first; none where the
    // output is not named.
    struct Field {
      Value src;
      int64_t lo, w;
      std::string name;
      SmallVector<unsigned> path;
      Type type = {};
      /// (A port of records: the element, and its record.)
      int elem = -1;
      hw::StructType record = {};
    };
    std::vector<std::vector<Field>> fields;
    Sources sources;
    unsigned no = 0;
    for (auto &p : ports_) {
      if (p.dir != hw::ModulePort::Direction::Output)
        continue;
      Value v = term->getOperand(no++);
      std::vector<Field> fs;
      if (auto st = recordAt(p)) {
        unsigned n = unsigned(cast<hw::ArrayType>(p.type).getNumElements());
        for (unsigned i = 0; i < n; ++i) {
          std::vector<Leaf> ls;
          SmallVector<unsigned> path;
          leaves(st, path, (p.name.getValue() + "_" + Twine(i)).str(), 0, ls);
          for (auto &l : ls)
            fs.push_back({v, l.lo, l.w, l.name, l.path, l.type, int(i), st});
        }
        llvm::errs() << "split-wired-outputs: " << m.getModuleName() << " "
                     << p.name.getValue() << " " << fs.size() << " (" << n << " records)\n";
      } else if (cut(p)) {
        if (isa<hw::StructType>(p.type)) {
          // (A struct: its leaf fields, which name themselves; a field
          // never moves when another's width changes, by name.)
          std::vector<Leaf> ls;
          SmallVector<unsigned> path;
          leaves(p.type, path, p.name.getValue().str(), 0, ls);
          for (auto &l : ls)
            fs.push_back({v, l.lo, l.w, l.name, l.path, structPorts ? l.type : Type()});
        } else {
          auto bits = sources.of(v);
          for (auto [src, at] : bits) {
            if (!fs.empty() && fs.back().src == src &&
                fs.back().lo + fs.back().w == at)
              ++fs.back().w;
            else
              fs.push_back({src, at, 1, "", {}});
          }
          for (auto [k, f] : llvm::enumerate(fs))
            f.name = (p.name.getValue() + "_" + Twine(k)).str();
        }
        llvm::errs() << "split-wired-outputs: " << m.getModuleName() << " "
                     << p.name.getValue() << " " << fs.size() << "\n";
      }
      fields.push_back(std::move(fs));
    }
    // The new ports.
    MLIRContext *ctx = m.getContext();
    Location loc = m.getLoc();
    llvm::StringSet<> names;
    for (auto &p : ports_)
      names.insert(p.name.getValue());
    SmallVector<hw::PortInfo> np;
    no = 0;
    unsigned ni = 0;
    for (auto &p : ports_) {
      if (p.dir != hw::ModulePort::Direction::Output) {
        auto &ls = inFields[ni++];
        if (ls.empty())
          np.push_back(p);
        for (auto &l : ls) {
          std::string nm = l.name;
          while (names.count(nm))
            nm += "_";
          names.insert(nm);
          hw::PortInfo q;
          q.name = StringAttr::get(ctx, nm);
          q.dir = p.dir;
          q.type = l.type;
          np.push_back(q);
        }
        continue;
      }
      if (fields[no++].empty()) {
        np.push_back(p);
        continue;
      }
      auto &fs = fields[no - 1];
      for (auto &f : fs) {
        std::string nm = f.name;
        while (names.count(nm))
          nm += "_";
        names.insert(nm);
        hw::PortInfo q;
        q.name = StringAttr::get(ctx, nm);
        q.dir = p.dir;
        q.type = f.type ? f.type : Type(IntegerType::get(ctx, f.w));
        np.push_back(q);
      }
    }
    OpBuilder rb(m);
    auto nm = hw::HWModuleOp::create(rb, loc, m.getNameAttr(),
                                     hw::ModulePortInfo(np));
    if (auto vis = m->getAttr("sym_visibility"))
      nm->setAttr("sym_visibility", vis);
    auto *nb = nm.getBodyBlock();
    nb->getTerminator()->erase();
    {
      // (An input cut: the struct put together of its leaf ports, a leaf of
      // no bits a constant.)
      OpBuilder ab(nb, nb->begin());
      unsigned n = 0;
      for (unsigned a = 0; a < body->getNumArguments(); ++a) {
        Value old = body->getArgument(a);
        if (inFields[a].empty()) {
          old.replaceAllUsesWith(nb->getArgument(n++));
          continue;
        }
        std::function<Value(Type)> make = [&](Type type) -> Value {
          if (auto st = dyn_cast<hw::StructType>(type)) {
            SmallVector<Value> members;
            for (auto &element : st.getElements())
              members.push_back(make(element.type));
            return hw::StructCreateOp::create(ab, loc, type, members);
          }
          Value bits = nb->getArgument(n++);
          return bits.getType() == type ? bits : Value(hw::BitcastOp::create(ab, loc, type, bits));
        };
        if (inFields[a].front().elem >= 0) {
          // (An array of records: each element of its record's leaves, as
          // the element's type; array_create takes the last first.)
          auto at = cast<hw::ArrayType>(old.getType());
          auto st = inFields[a].front().record;
          SmallVector<Value> elements;
          for (unsigned i = 0; i < at.getNumElements(); ++i) {
            Value e = make(st);
            elements.push_back(e.getType() == at.getElementType()
                                   ? e
                                   : Value(hw::BitcastOp::create(ab, loc, at.getElementType(), e)));
          }
          std::reverse(elements.begin(), elements.end());
          old.replaceAllUsesWith(hw::ArrayCreateOp::create(ab, loc, elements).getResult());
          continue;
        }
        old.replaceAllUsesWith(make(old.getType()));
      }
    }
    {
      OpBuilder ob(term);
      SmallVector<Value> outs;
      for (unsigned o = 0; o < term->getNumOperands(); ++o) {
        if (fields[o].empty()) {
          outs.push_back(term->getOperand(o));
          continue;
        }
        for (auto &f : fields[o]) {
          if (f.elem >= 0) {
            Value x = elementAs(ob, loc, f.src, unsigned(f.elem), f.record);
            for (unsigned i : f.path)
              x = hw::StructExtractOp::create(
                  ob, loc, x, cast<hw::StructType>(x.getType()).getElements()[i]);
            outs.push_back(asInt(ob, loc, x));
            continue;
          }
          if (isa<hw::StructType>(f.src.getType())) {
            // (A leaf field by its struct fields, which fold with the
            // struct that made it.)
            Value x = f.src;
            for (unsigned i : f.path)
              x = hw::StructExtractOp::create(
                  ob, loc, x, cast<hw::StructType>(x.getType()).getElements()[i]);
            outs.push_back(asInt(ob, loc, x));
            continue;
          }
          Value s = asInt(ob, loc, f.src);
          if (f.lo == 0 && widthOf(s.getType()) == f.w)
            outs.push_back(s);
          else
            outs.push_back(comb::ExtractOp::create(ob, loc, s, f.lo, f.w));
        }
      }
      hw::OutputOp::create(ob, loc, outs);
      term->erase();
    }
    nb->getOperations().splice(nb->end(), body->getOperations());
    // Every instance rebuilt: the old value put back together.
    for (auto inst : users[m.getModuleName()]) {
      holders.insert(inst->getParentOfType<hw::HWModuleOp>().getModuleName());
      OpBuilder ib(inst);
      Location iloc = inst.getLoc();
      SmallVector<Value> ops;
      for (unsigned a = 0; a < inst.getNumOperands(); ++a) {
        if (inFields[a].empty()) {
          ops.push_back(inst.getOperand(a));
          continue;
        }
        for (auto &l : inFields[a]) {
          Value x = inst.getOperand(a);
          if (l.elem >= 0)
            x = elementAs(ib, iloc, x, unsigned(l.elem), l.record);
          for (unsigned i : l.path)
            x = hw::StructExtractOp::create(
                ib, iloc, x, cast<hw::StructType>(x.getType()).getElements()[i]);
          ops.push_back(asInt(ib, iloc, x));
        }
      }
      auto fresh = hw::InstanceOp::create(ib, iloc, nm,
                                          inst.getInstanceNameAttr(), ops);
      unsigned r = 0;
      for (unsigned o = 0; o < inst.getNumResults(); ++o) {
        if (fields[o].empty()) {
          inst.getResult(o).replaceAllUsesWith(fresh.getResult(r++));
          continue;
        }
        if (fields[o].front().elem >= 0) {
          // (An array of records: each element its record of the leaf
          // results, as the element's type.)
          auto at = cast<hw::ArrayType>(inst.getResult(o).getType());
          hw::StructType st = fields[o].front().record;
          std::function<Value(Type)> make = [&](Type type) -> Value {
            auto s = dyn_cast<hw::StructType>(type);
            if (!s) {
              Value bits = fresh.getResult(r++);
              return bits.getType() == type ? bits
                                            : Value(hw::BitcastOp::create(ib, iloc, type, bits));
            }
            SmallVector<Value> members;
            for (auto &element : s.getElements())
              members.push_back(make(element.type));
            return hw::StructCreateOp::create(ib, iloc, type, members);
          };
          SmallVector<Value> elements;
          for (unsigned i = 0; i < at.getNumElements(); ++i) {
            Value e = make(st);
            elements.push_back(e.getType() == at.getElementType()
                                   ? e
                                   : Value(hw::BitcastOp::create(ib, iloc, at.getElementType(), e)));
          }
          std::reverse(elements.begin(), elements.end());
          inst.getResult(o).replaceAllUsesWith(hw::ArrayCreateOp::create(ib, iloc, elements).getResult());
          continue;
        }
        // (High first: wiring fields come low first, a struct's leaves
        // high first.)
        if (fields[o].front().type) {
          // (Leaf ports of the leaves' types: the struct of them.)
          std::function<Value(Type)> make = [&](Type type) -> Value {
            auto st = dyn_cast<hw::StructType>(type);
            if (!st) {
              Value bits = fresh.getResult(r++);
              return bits.getType() == type ? bits
                                            : Value(hw::BitcastOp::create(ib, iloc, type, bits));
            }
            SmallVector<Value> members;
            for (auto &element : st.getElements())
              members.push_back(make(element.type));
            return hw::StructCreateOp::create(ib, iloc, type, members);
          };
          inst.getResult(o).replaceAllUsesWith(make(inst.getResult(o).getType()));
          continue;
        }
        SmallVector<Value> parts;
        for (unsigned k = 0; k < fields[o].size(); ++k)
          parts.push_back(fresh.getResult(r++));
        if (!isa<hw::StructType>(inst.getResult(o).getType()))
          std::reverse(parts.begin(), parts.end());
        Value whole = parts.size() == 1
                          ? parts[0]
                          : comb::ConcatOp::create(ib, iloc, parts).getResult();
        Type t = inst.getResult(o).getType();
        if (whole.getType() != t)
          whole = hw::BitcastOp::create(ib, iloc, t, whole);
        inst.getResult(o).replaceAllUsesWith(whole);
      }
      inst.erase();
    }
    m.erase();
  }
  // A record taken out of an array of them by a run-time index and read by
  // its fields (an arbiter's pick of one record of several, each now put
  // together of a class's leaf ports): each field read is the field of each
  // element, picked by the same index. A field of a select is the select of
  // the fields, so the design is the same; each field then reads the value
  // it is wired from (a leaf port), at no offset that another field's width
  // moves.
  for (auto m : top.getOps<hw::HWModuleOp>()) {
    if (!holders.contains(m.getModuleName()))
      continue;
    Sources sources;
    SmallVector<hw::ArrayGetOp> gets(m.getBodyBlock()->getOps<hw::ArrayGetOp>());
    for (auto get : gets) {
      Value from = get.getInput();
      while (auto wire = from.getDefiningOp<hw::WireOp>())
        from = wire.getInput();
      auto create = from.getDefiningOp<hw::ArrayCreateOp>();
      if (!create || matchPattern(get.getIndex(), m_Constant()))
        continue;
      // (Each read: the operation, the low bit of the element it reads,
      // its bits.)
      SmallVector<std::tuple<Operation *, int64_t, int64_t>> reads;
      bool fields = !get->use_empty();
      for (Operation *user : get->getUsers()) {
        if (auto ex = dyn_cast<comb::ExtractOp>(user)) {
          reads.push_back({ex, int64_t(ex.getLowBit()), widthOf(ex.getType())});
        } else if (auto asStruct = dyn_cast<hw::BitcastOp>(user);
                   asStruct && isa<hw::StructType>(asStruct.getType()) && !asStruct->use_empty()) {
          auto st = cast<hw::StructType>(asStruct.getType());
          for (Operation *reader : asStruct->getUsers()) {
            auto se = dyn_cast<hw::StructExtractOp>(reader);
            if (!se) {
              fields = false;
              break;
            }
            reads.push_back({se, fieldOffset(st, se.getFieldIndex()), widthOf(se.getType())});
          }
        } else {
          fields = false;
        }
        if (!fields)
          break;
      }
      if (!fields || reads.empty())
        continue;
      for (auto [op, lo, w] : reads) {
        if (w <= 0)
          continue;
        OpBuilder b(op);
        Location loc = op->getLoc();
        SmallVector<Value> picked;
        for (Value e : create.getInputs()) {
          // (The field's bits of the element: the value they are a run of,
          // through wiring, or else the element's bits.)
          auto &bits = sources.of(e);
          Value src = bits[lo].first;
          int64_t at = bits[lo].second;
          bool run = true;
          for (int64_t j = 1; j < w && run; ++j)
            run = bits[lo + j].first == src && bits[lo + j].second == at + j;
          Value field;
          if (run && widthOf(src.getType()) > 0) {
            Value s = asInt(b, loc, src);
            field = at == 0 && widthOf(s.getType()) == w ? s : Value(comb::ExtractOp::create(b, loc, s, at, w));
          } else {
            field = comb::ExtractOp::create(b, loc, asInt(b, loc, e), lo, w);
          }
          picked.push_back(field);
        }
        Value array = hw::ArrayCreateOp::create(b, loc, picked);
        Value one = hw::ArrayGetOp::create(b, loc, array, get.getIndex());
        Type t = op->getResult(0).getType();
        if (one.getType() != t)
          one = hw::BitcastOp::create(b, loc, t, one);
        op->getResult(0).replaceAllUsesWith(one);
        op->erase();
      }
      for (Operation *user : llvm::make_early_inc_range(get->getUsers()))
        if (user->use_empty())
          user->erase();
      if (get->use_empty())
        get->erase();
    }
  }
#endif
}

} // namespace
