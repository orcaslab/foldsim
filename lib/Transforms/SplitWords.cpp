//===- SplitWords.cpp - A carried word as the fields it is put together of -===//
//
// Part of the foldsim project, under the Apache License v2.0 with LLVM Exceptions.
// See https://llvm.org/LICENSE.txt for license information.
// SPDX-License-Identifier: Apache-2.0 WITH LLVM-exception
//
//===----------------------------------------------------------------------===//
//
// `foldsim-split-words` (FoldScout's run-time widths, beside
// foldsim-pack-arrays): a design carries records as words -- a concatenation
// of fields put into a queue, a buffer, a pipeline register, and read back by
// extracts -- and where the fields' widths follow a parameter, each field's
// place in the word does too. foldsim-generalize-sizes relates a value's word
// to the widest by its low bits, so every field above one that grows sits at
// another offset at every value: placed by a select of shifts where the word
// is put together and found by another where it is read, at every register
// and memory the word passes through.
//
// This pass gives each field its own place. A carrier is a value that only
// moves a word: a mux of words, a read of an array of words at an index, a
// register, a memory (whole words written). Values that carriers connect are
// one network, all of one width, and nothing in it looks inside the word. The
// concatenations that enter a network cut it into fields (at every boundary
// between their operands), and the network is rebuilt a field at a time: a
// register a field (`<name>__w<i>`), a memory a field, a mux a field. A
// concatenation gives each field the part of its operand that lies there;
// any other value that enters (an input, the result of logic) is read by
// extracts; whatever else reads a carried word (an extract, an output, logic)
// reads the concatenation of its fields. Bit for bit the same design: every
// bit of every carried word is the same function, held in a register or a
// memory row of its own field instead of the word's.
//
// A field is then a value whose bits start at 0 at every value of the
// parameter, as an array's element is (foldsim-pack-arrays): where it grows
// nothing else moves. The same RTL cuts the same fields at every value, so
// the elaborations stay one logic for foldsim-generalize-sizes, and what the
// generalization is checked against at each value is that value's model
// split alike.
//
// Left whole: a network no concatenation cuts or with no state; one in which
// a concatenation puts bits of the network's own word at another place (a
// shift register: its bits move, it has no fields); a memory
// with a mask of more than one bit, an initial content or a read-write port
// (its data is not carried: read and written as any logic's).
//
// Prints `split-words: <model>: <n> networks, <r> registers and <m> memories
// of <b> bits a field each (<f> fields)`.
//
//===----------------------------------------------------------------------===//

#include "SplitWords.h"
#include "foldsim/Passes.h"
#include "circt/Dialect/Comb/CombOps.h"
#include "circt/Dialect/HW/HWOps.h"
#include "circt/Dialect/HW/HWTypes.h"
#include "circt/Dialect/Seq/SeqOps.h"
#include "mlir/IR/Builders.h"
#include "mlir/IR/Matchers.h"
#include "mlir/Interfaces/SideEffectInterfaces.h"
#include "llvm/ADT/DenseMap.h"
#include "llvm/ADT/DenseSet.h"
#include "llvm/ADT/MapVector.h"
#include "llvm/ADT/StringExtras.h"
#include "llvm/ADT/StringMap.h"
#include "llvm/ADT/StringSet.h"
#include "llvm/Support/raw_ostream.h"
#include <functional>
#include <map>
#include <optional>
#include <set>

namespace foldsim {
#define GEN_PASS_DEF_SPLITWORDS
#include "foldsim/Passes.h.inc"
} // namespace foldsim

using namespace mlir;
using namespace circt;

namespace {

struct SplitWordsPass : public foldsim::impl::SplitWordsBase<SplitWordsPass> {
  using SplitWordsBase::SplitWordsBase;
  void runOnOperation() override;
};

/// Sets of values (union-find): a value's set by its leader, none of a
/// value never put in.
struct Networks {
  DenseMap<void *, void *> parent;
  void insert(void *v) { parent.try_emplace(v, v); }
  void *find(void *v) {
    auto it = parent.find(v);
    if (it == parent.end())
      return nullptr;
    void *root = v;
    while (parent[root] != root)
      root = parent[root];
    while (parent[v] != root) {
      void *next = parent[v];
      parent[v] = root;
      v = next;
    }
    return root;
  }
  void unionSets(void *a, void *b) {
    insert(a);
    insert(b);
    parent[find(a)] = find(b);
  }
};

unsigned bitsOf(Value v) {
  auto type = dyn_cast<IntegerType>(v.getType());
  return type ? type.getWidth() : 0;
}

/// A packed struct's fields as bits of its word: (low bit, width) of each, in
/// the struct's order (its first field the highest); none of another type.
SmallVector<std::pair<unsigned, unsigned>> structFields(Type type) {
  SmallVector<std::pair<unsigned, unsigned>> list;
  auto record = dyn_cast<hw::StructType>(type);
  if (!record)
    return list;
  int64_t at = hw::getBitWidth(type);
  for (auto &element : record.getElements()) {
    int64_t width = hw::getBitWidth(element.type);
    if (width < 0 || at < width)
      return {};
    at -= width;
    list.push_back({unsigned(at), unsigned(width)});
  }
  return list;
}

/// A memory whose words are carried: no mask of more than a bit, no initial
/// content, read and written by read and write ports alone.
bool carries(seq::FirMemOp memory) {
  if (memory.getInit() || memory.getType().getMaskWidth().value_or(1) != 1)
    return false;
  for (auto *user : memory.getMemory().getUsers())
    if (!isa<seq::FirMemReadOp, seq::FirMemWriteOp>(user))
      return false;
  return true;
}

void SplitWordsPass::runOnOperation() {
  auto top = getOperation();
#ifndef FOLDSCOUT_ENABLE
  top.emitError("foldsim-split-words is FoldScout's, which this foldsim is built "
                "without (cmake -DFOLDSCOUT_ENABLE=ON)");
  return signalPassFailure();
#else
  hw::HWModuleOp model;
  for (auto module : top.getOps<hw::HWModuleOp>())
    if (module.getModuleName() == modelName)
      model = module;
  if (!model) {
    top.emitError("foldsim-split-words: no module '") << modelName << "'";
    return signalPassFailure();
  }
  foldsim::splitWords(model, /*report=*/true);
#endif
}

} // namespace

/// An array of one word (a pipeline register kept as `logic [0:0][W-1:0]`)
/// is that word: its registers and muxes are rebuilt on the element, an
/// array made of one word is the word, a read of it the word. Anything else
/// that makes or reads such an array does so through a cast.
static void wordsOfOneElementArrays(hw::HWModuleOp model) {
  auto *body = model.getBodyBlock();
  auto wordType = [](Type type) -> IntegerType {
    auto array = dyn_cast<hw::ArrayType>(type);
    if (!array || array.getNumElements() != 1)
      return {};
    auto element = dyn_cast<IntegerType>(array.getElementType());
    return element && element.getWidth() >= 2 ? element : IntegerType();
  };
  // (A value cast to bits, the bits made an array of one word, and the array
  // cast back to the value's type: the value.)
  for (auto &op : llvm::make_early_inc_range(*body)) {
    auto back = dyn_cast<hw::BitcastOp>(op);
    auto create = back ? back.getInput().getDefiningOp<hw::ArrayCreateOp>() : hw::ArrayCreateOp();
    if (!create || create.getInputs().size() != 1)
      continue;
    auto bits = create.getInputs()[0].getDefiningOp<hw::BitcastOp>();
    if (bits && bits.getInput().getType() == back.getResult().getType()) {
      back.getResult().replaceAllUsesWith(bits.getInput());
      back->erase();
    }
  }
  // (A concatenation read as a record whose every field is whole operands
  // of it: the record of those operands -- a field is then read where it
  // was put, not at its place in the word.)
  {
    SmallVector<hw::BitcastOp> casts;
    for (auto &op : *body)
      if (auto cast = dyn_cast<hw::BitcastOp>(op))
        casts.push_back(cast);
    while (!casts.empty()) {
      auto cast = casts.pop_back_val();
      auto concat = cast.getInput().getDefiningOp<comb::ConcatOp>();
      auto places = structFields(cast.getResult().getType());
      if (!concat || places.empty())
        continue;
      // (Each operand's low bit.)
      SmallVector<std::pair<unsigned, Value>> operands;
      unsigned at = bitsOf(concat.getResult());
      for (auto operand : concat.getInputs()) {
        at -= bitsOf(operand);
        if (bitsOf(operand))
          operands.push_back({at, operand});
      }
      auto record = hw::type_cast<hw::StructType>(cast.getResult().getType());
      SmallVector<SmallVector<Value>> pieces(places.size());
      bool whole = true;
      for (auto [k, place] : llvm::enumerate(places)) {
        unsigned covered = 0;
        for (auto &[low, operand] : operands)
          if (low >= place.first && low + bitsOf(operand) <= place.first + place.second) {
            pieces[k].push_back(operand);
            covered += bitsOf(operand);
          }
        whole &= covered == place.second;
      }
      if (!whole)
        continue;
      OpBuilder b(cast);
      SmallVector<Value> members;
      for (auto [k, place] : llvm::enumerate(places)) {
        Type type = record.getElements()[k].type;
        Value bits = pieces[k].empty()
                         ? Value(hw::ConstantOp::create(b, cast.getLoc(), APInt::getZero(0)))
                         : pieces[k].size() == 1
                               ? pieces[k][0]
                               : Value(comb::ConcatOp::create(b, cast.getLoc(), pieces[k]));
        if (bits.getType() != type) {
          auto inner = hw::BitcastOp::create(b, cast.getLoc(), type, bits);
          casts.push_back(inner);
          bits = inner;
        }
        members.push_back(bits);
      }
      cast.getResult().replaceAllUsesWith(
          hw::StructCreateOp::create(b, cast.getLoc(), record, members));
      cast->erase();
    }
  }
  SmallVector<Operation *> ops;
  for (auto &op : *body)
    if (op.getNumResults() == 1 && wordType(op.getResult(0).getType()) &&
        (isa<comb::MuxOp>(op) ||
         (isa<seq::FirRegOp>(op) && !cast<seq::FirRegOp>(op).getInnerSymAttr() &&
          !cast<seq::FirRegOp>(op).getPresetAttr())))
      ops.push_back(&op);
  if (ops.empty())
    return;
  DenseSet<Operation *> gone(ops.begin(), ops.end());
  DenseMap<Value, Value> words;
  // The registers first, then the word of each value (a register's next
  // value may read the register).
  for (auto *op : ops)
    if (auto reg = dyn_cast<seq::FirRegOp>(op)) {
      OpBuilder b(op);
      Value zero = hw::ConstantOp::create(b, op->getLoc(),
                                          APInt::getZero(wordType(reg.getType()).getWidth()));
      // (Named as foldsim-pack-arrays names an array register's element:
      // the same register where the array has more elements at another
      // value.)
      auto name = b.getStringAttr(reg.getName() + "[0]");
      seq::FirRegOp fresh =
          reg.getReset() ? seq::FirRegOp::create(b, op->getLoc(), zero, reg.getClk(), name,
                                                 reg.getReset(), zero, hw::InnerSymAttr(),
                                                 reg.getIsAsync())
                         : seq::FirRegOp::create(b, op->getLoc(), zero, reg.getClk(), name);
      fresh->setDialectAttrs(reg->getDialectAttrs());
      words[reg.getResult()] = fresh.getResult();
    }
  auto wordOf = [&](Value root) {
    SmallVector<std::pair<Value, bool>> stack{{root, false}};
    while (!stack.empty()) {
      auto [value, expanded] = stack.pop_back_val();
      if (words.count(value))
        continue;
      auto *op = value.getDefiningOp();
      OpBuilder b(body->getTerminator());
      if (op)
        b.setInsertionPoint(op);
      if (auto create = dyn_cast_or_null<hw::ArrayCreateOp>(op)) {
        Value made = create.getInputs()[0];
        words[value] = made;
      } else if (auto cast = dyn_cast_or_null<hw::BitcastOp>(op);
                 cast && cast.getInput().getType() == wordType(value.getType())) {
        // (The word cast to the array: the word.)
        Value made = cast.getInput();
        words[value] = made;
      } else if (auto mux = dyn_cast_or_null<comb::MuxOp>(op); mux && gone.count(op)) {
        if (!expanded) {
          stack.push_back({value, true});
          stack.push_back({mux.getTrueValue(), false});
          stack.push_back({mux.getFalseValue(), false});
          continue;
        }
        // (Looked up before the entry is made: the map may grow.)
        Value high = words.lookup(mux.getTrueValue()), low = words.lookup(mux.getFalseValue());
        Value made = comb::MuxOp::create(b, op->getLoc(), mux.getCond(), high, low);
        words[value] = made;
      } else {
        Value made =
            hw::BitcastOp::create(b, value.getLoc(), wordType(value.getType()), value);
        words[value] = made;
      }
    }
    return words.lookup(root);
  };
  for (auto *op : ops) {
    if (auto reg = dyn_cast<seq::FirRegOp>(op)) {
      auto *fresh = words.lookup(reg.getResult()).getDefiningOp();
      Value next = wordOf(reg.getNext());
      fresh->setOperand(0, next);
      if (reg.getReset()) {
        Value reset = wordOf(reg.getResetValue());
        fresh->setOperand(fresh->getNumOperands() - 1, reset);
      }
    } else {
      wordOf(op->getResult(0));
    }
  }
  SmallVector<Operation *> reads;
  for (auto *op : ops) {
    Value result = op->getResult(0), word = words.lookup(result);
    Value array;
    for (auto &use : llvm::make_early_inc_range(result.getUses())) {
      auto *user = use.getOwner();
      if (gone.count(user) && !(isa<comb::MuxOp>(user) && use.getOperandNumber() == 0))
        continue;
      if (auto get = dyn_cast<hw::ArrayGetOp>(user); get && use.getOperandNumber() == 0) {
        get.getResult().replaceAllUsesWith(word);
        reads.push_back(user);
        continue;
      }
      // (The array cast to its word: the word.)
      if (auto cast = dyn_cast<hw::BitcastOp>(user);
          cast && cast.getResult().getType() == word.getType()) {
        cast.getResult().replaceAllUsesWith(word);
        reads.push_back(user);
        continue;
      }
      if (!array) {
        OpBuilder b(body->getTerminator());
        array = hw::BitcastOp::create(b, result.getLoc(), result.getType(), word);
      }
      use.set(array);
    }
  }
  for (auto *op : reads)
    op->erase();
  for (auto *op : ops)
    op->dropAllReferences();
  for (auto *op : ops)
    op->erase();
}

/// The networks of `model` that can be split (`found`, where given: nothing
/// else is done), or the split itself: of the networks in `agreed` (each
/// with its number of fields, or of runs of fields of one width each one
/// field, but for the `low` lowest and `high` highest fields; every network
/// that can be where null), the names of the registers and memories made
/// into `made`.
namespace {
struct Agreement {
  unsigned fields = 0;
  bool byRuns = false;
  unsigned low = 0, high = 0;
  /// By fields: the cuts kept ('1' a cut kept, from the lowest), where
  /// fields that keep their places at every value are one field; empty:
  /// all.
  std::string keep;
};
} // namespace
static void run(hw::HWModuleOp model, const llvm::StringMap<Agreement> *agreed,
                std::vector<foldsim::WordNetwork> *found, std::vector<std::string> *made,
                bool report, llvm::StringSet<> *states = nullptr) {
  StringRef modelName = model.getModuleName();
  wordsOfOneElementArrays(model);
  auto *body = model.getBodyBlock();

  // The networks: the values carriers connect.
  Networks nets;
  auto key = [](Value v) { return v.getAsOpaquePointer(); };
  auto join = [&](Value a, Value b) {
    if (!a.getDefiningOp<hw::ConstantOp>() && !b.getDefiningOp<hw::ConstantOp>())
      nets.unionSets(key(a), key(b));
  };
  // (A memory's words: its ports' data, joined at the memory's own value.)
  auto arrayOf = [](hw::ArrayGetOp get) {
    auto create = get.getInput().getDefiningOp<hw::ArrayCreateOp>();
    return create && bitsOf(get.getResult()) >= 2 ? create : hw::ArrayCreateOp();
  };
  SmallVector<Operation *> carriers;
  for (auto &op : *body) {
    if (auto mux = dyn_cast<comb::MuxOp>(op)) {
      if (bitsOf(mux.getResult()) < 2)
        continue;
      nets.insert(key(mux.getResult()));
      join(mux.getResult(), mux.getTrueValue());
      join(mux.getResult(), mux.getFalseValue());
      carriers.push_back(&op);
    } else if (auto get = dyn_cast<hw::ArrayGetOp>(op)) {
      auto create = arrayOf(get);
      if (!create)
        continue;
      nets.insert(key(get.getResult()));
      for (auto element : create.getInputs())
        join(get.getResult(), element);
      carriers.push_back(&op);
    } else if (auto reg = dyn_cast<seq::FirRegOp>(op)) {
      if (bitsOf(reg.getResult()) < 2 || reg.getInnerSymAttr())
        continue;
      nets.insert(key(reg.getResult()));
      join(reg.getResult(), reg.getNext());
      if (reg.getReset())
        join(reg.getResult(), reg.getResetValue());
      carriers.push_back(&op);
    } else if (auto memory = dyn_cast<seq::FirMemOp>(op)) {
      if (memory.getType().getWidth() < 2 || !carries(memory) || memory.getInnerSymAttr())
        continue;
      nets.insert(key(memory.getMemory()));
      for (auto *user : memory.getMemory().getUsers()) {
        if (auto read = dyn_cast<seq::FirMemReadOp>(user))
          nets.unionSets(key(memory.getMemory()), key(read.getData()));
        else
          join(memory.getMemory(), cast<seq::FirMemWriteOp>(user).getData());
        carriers.push_back(user);
      }
      carriers.push_back(&op);
    }
  }
  auto netOf = [&](Value v) -> void * {
    return nets.find(key(v));
  };
  // Each network's cuts (the boundaries of the concatenations in it) and
  // whether it has state.
  DenseMap<void *, std::set<unsigned>> cuts;
  DenseSet<void *> stateful, moved;
  // (A network by name: its registers' and memories' names, each once in
  // the module; its key the first of them.)
  DenseMap<void *, std::vector<std::string>> names;
  DenseMap<void *, unsigned> widths;
  llvm::StringMap<unsigned> named;
  DenseSet<void *> nameless;
  auto state = [&](void *net, StringRef name, unsigned width) {
    stateful.insert(net);
    widths[net] = width;
    if (name.empty())
      nameless.insert(net);
    names[net].push_back(name.str());
  };
  for (auto &op : *body) {
    if (auto concat = dyn_cast<comb::ConcatOp>(op)) {
      auto *net = netOf(concat.getResult());
      if (!net)
        continue;
      unsigned at = bitsOf(concat.getResult());
      for (auto operand : concat.getInputs()) {
        at -= bitsOf(operand);
        if (at)
          cuts[net].insert(at);
        // (Bits of the network's own word put at another place: a shift, a
        // rotation. The word is not carried there, and has no fields.)
        if (auto extract = operand.getDefiningOp<comb::ExtractOp>())
          if (netOf(extract.getInput()) == net && extract.getLowBit() != at)
            moved.insert(net);
      }
    } else if (auto cast = dyn_cast<hw::BitcastOp>(op)) {
      // (A record as bits: its fields. And bits read as a record.)
      if (auto *net = netOf(cast.getResult()))
        for (auto [low, width] : structFields(cast.getInput().getType()))
          if (low)
            cuts[net].insert(low);
      if (auto *net = netOf(cast.getInput()))
        for (auto [low, width] : structFields(cast.getResult().getType()))
          if (low)
            cuts[net].insert(low);
    } else if (auto reg = dyn_cast<seq::FirRegOp>(op)) {
      ++named[reg.getName()];
      if (auto *net = netOf(op.getResult(0)))
        state(net, reg.getName(), bitsOf(reg.getResult()));
    } else if (auto memory = dyn_cast<seq::FirMemOp>(op)) {
      StringRef name = memory.getNameAttr() ? memory.getNameAttr().getValue() : StringRef();
      ++named[name];
      if (auto *net = netOf(memory.getMemory()))
        state(net, name, memory.getType().getWidth());
    }
  }
  // A word put together of parts of another carried word (a record with a
  // new head on the rest of the one before it): the fields of each are the
  // other's there, so that a field goes from one to the other whole.
  struct Part {
    void *from, *to;
    unsigned low, at, width, fromWidth, toWidth;
  };
  SmallVector<Part> parts;
  DenseMap<void *, unsigned> partWidths;
  for (auto &op : *body) {
    auto concat = dyn_cast<comb::ConcatOp>(op);
    auto *net = concat ? netOf(concat.getResult()) : nullptr;
    if (!net)
      continue;
    unsigned at = bitsOf(concat.getResult());
    for (auto operand : concat.getInputs()) {
      unsigned width = bitsOf(operand);
      at -= width;
      Value source = operand;
      unsigned low = 0;
      if (auto extract = operand.getDefiningOp<comb::ExtractOp>()) {
        source = extract.getInput();
        low = extract.getLowBit();
      }
      if (auto *from = netOf(source); from && !(from == net && low == at)) {
        parts.push_back({from, net, low, at, width, bitsOf(source), bitsOf(concat.getResult())});
        partWidths[from] = bitsOf(source);
        partWidths[net] = bitsOf(concat.getResult());
      }
    }
  }
  for (bool changed = true; changed;) {
    changed = false;
    for (auto &part : parts) {
      auto &a = cuts[part.from], &b = cuts[part.to];
      auto put = [&](std::set<unsigned> &into, unsigned cut, unsigned width) {
        if (cut && cut < width)
          changed |= into.insert(cut).second;
      };
      put(a, part.low, part.fromWidth);
      put(a, part.low + part.width, part.fromWidth);
      for (unsigned cut : SmallVector<unsigned>(a.begin(), a.end()))
        if (cut > part.low && cut < part.low + part.width)
          put(b, cut - part.low + part.at, part.toWidth);
      for (unsigned cut : SmallVector<unsigned>(b.begin(), b.end()))
        if (cut > part.at && cut < part.at + part.width)
          put(a, cut - part.at + part.low, part.fromWidth);
    }
  }
  auto boundsOf = [&](void *net, unsigned width) {
    SmallVector<unsigned> bounds{0};
    for (unsigned c : cuts[net])
      if (c < width)
        bounds.push_back(c);
    bounds.push_back(width);
    return bounds;
  };
  // (The bounds with each run of neighbouring fields of one width one
  // field: a piece an instance -- a bit a lane of a mask -- is as many
  // fields as a parameter says, the run of them one field at every value.)
  auto runsOf = [&](void *net, unsigned width, unsigned low = 0, unsigned high = 0) {
    auto bounds = boundsOf(net, width);
    unsigned n = bounds.size() - 1;
    SmallVector<unsigned> merged{0};
    for (unsigned i = 1; i < n; ++i) {
      unsigned before = bounds[i] - bounds[i - 1], after = bounds[i + 1] - bounds[i];
      if (before != after || i <= low || i >= n - high)
        merged.push_back(bounds[i]);
    }
    merged.push_back(width);
    return merged;
  };
  DenseMap<void *, Agreement> coarse;
  DenseMap<void *, unsigned> coarseWidths;
  auto takes = [&](StringRef key, void *net, unsigned width) {
    if (!agreed)
      return true;
    Agreement want = agreed->lookup(key);
    if (!want.byRuns) {
      if (want.fields != boundsOf(net, width).size() - 1)
        return false;
      if (!want.keep.empty()) {
        coarse[net] = want;
        coarseWidths[net] = width;
      }
      return true;
    }
    if (want.fields != runsOf(net, width, want.low, want.high).size() - 1)
      return false;
    coarse[net] = want;
    coarseWidths[net] = width;
    return true;
  };
  // What can be split: a network with state, cut, none of its bits moved,
  // and known by name.
  DenseMap<void *, std::string> keys, known;
  for (auto &[net, list] : names) {
    if (nameless.count(net) ||
        llvm::any_of(list, [&](const std::string &name) { return named.lookup(name) != 1; }))
      continue;
    llvm::sort(list);
    known[net] = list.front();
    if (boundsOf(net, widths[net]).size() <= 2 || moved.count(net))
      continue;
    unsigned count = boundsOf(net, widths[net]).size() - 1;
    if (found) {
      auto bounds = boundsOf(net, widths[net]);
      std::vector<unsigned> sizes;
      for (unsigned i = 0; i + 1 < bounds.size(); ++i)
        sizes.push_back(bounds[i + 1] - bounds[i]);
      found->push_back({list.front(), llvm::join(list, "\n"), count,
                        unsigned(runsOf(net, widths[net]).size() - 1), sizes});
    }
    if (takes(list.front(), net, widths[net]))
      keys[net] = list.front();
  }
  // A network with no state (the words an arbiter selects among, between
  // two queues) has no name of its own: it is known by the fields of the
  // named networks its word is a part of or has parts of -- `<` or `>`, the
  // network's key and the field's number there -- where no other network
  // of the module is known by the same.
  {
    auto fieldAt = [&](void *net, unsigned bit) {
      unsigned n = 0;
      for (unsigned c : cuts[net])
        n += c <= bit;
      return n;
    };
    std::map<void *, std::set<std::string>> links;
    for (auto &part : parts) {
      if (!stateful.count(part.from) && known.count(part.to))
        links[part.from].insert(">" + known[part.to] + "#" +
                                std::to_string(fieldAt(part.to, part.at)));
      if (!stateful.count(part.to) && known.count(part.from))
        links[part.to].insert("<" + known[part.from] + "#" +
                              std::to_string(fieldAt(part.from, part.low)));
    }
    std::map<std::string, std::vector<void *>> byKey;
    for (auto &[net, list] : links)
      byKey["~" + llvm::join(list, "|")].push_back(net);
    for (auto &[key, list] : byKey) {
      void *net = list.front();
      unsigned width = partWidths.lookup(net);
      if (list.size() != 1 || !width || boundsOf(net, width).size() <= 2 || moved.count(net))
        continue;
      unsigned count = boundsOf(net, width).size() - 1;
      if (found) {
        auto bounds = boundsOf(net, width);
        std::vector<unsigned> sizes;
        for (unsigned i = 0; i + 1 < bounds.size(); ++i)
          sizes.push_back(bounds[i + 1] - bounds[i]);
        found->push_back({key, key, count, count, sizes});
      }
      if (!agreed || (!agreed->lookup(key).byRuns && takes(key, net, width)))
        keys[net] = key;
    }
  }
  if (states)
    for (auto &entry : named)
      states->insert(entry.getKey());
  if (found)
    return;
  // (A network split by its runs: its cuts are theirs.)
  for (auto &[net, want] : coarse) {
    if (!want.byRuns) {
      // (Fields that keep their places at every value: one field.)
      auto bounds = boundsOf(net, coarseWidths[net]);
      std::set<unsigned> kept;
      for (unsigned i = 1; i + 1 < bounds.size(); ++i)
        if (i - 1 < want.keep.size() && want.keep[i - 1] == '1')
          kept.insert(bounds[i]);
      cuts[net] = std::move(kept);
      continue;
    }
    auto merged = runsOf(net, coarseWidths[net], want.low, want.high);
    cuts[net] = std::set<unsigned>(merged.begin() + 1, merged.end() - 1);
  }
  auto split = [&](void *net) { return net && keys.count(net); };

  // The carriers of the networks split, and each one's fields.
  DenseSet<Operation *> gone;
  for (auto *op : carriers) {
    Value in;
    if (auto write = dyn_cast<seq::FirMemWriteOp>(op))
      in = write.getMemory();
    else if (auto read = dyn_cast<seq::FirMemReadOp>(op))
      in = read.getMemory();
    else
      in = op->getResult(0);
    if (split(netOf(in)))
      gone.insert(op);
  }
  if (gone.empty())
    return;
  // (By value and network: a constant is of every network that reads it.)
  DenseMap<std::pair<Value, void *>, SmallVector<Value>> fields;
  DenseMap<Operation *, SmallVector<Value>> memories;
  unsigned numNets = 0, numRegs = 0, numMems = 0, numFields = 0;
  uint64_t numBits = 0;
  {
    DenseSet<void *> counted;
    for (auto *op : gone)
      if (isa<seq::FirRegOp, seq::FirMemOp>(op)) {
        auto *net = netOf(op->getResult(0));
        if (counted.insert(net).second) {
          ++numNets;
          numFields += cuts[net].size() + 1;
        }
      }
  }
  // The state first (a register's next value and a memory's writes come
  // after: they may read the state).
  for (auto &op : llvm::make_early_inc_range(*body)) {
    if (!gone.count(&op))
      continue;
    OpBuilder b(&op);
    if (auto reg = dyn_cast<seq::FirRegOp>(op)) {
      unsigned width = bitsOf(reg.getResult());
      auto bounds = boundsOf(netOf(reg.getResult()), width);
      ++numRegs;
      numBits += width;
      auto &list = fields[{reg.getResult(), netOf(reg.getResult())}];
      for (unsigned i = 0; i + 1 < bounds.size(); ++i) {
        unsigned low = bounds[i], w = bounds[i + 1] - low;
        Value zero = hw::ConstantOp::create(b, reg.getLoc(), APInt::getZero(w));
        auto name = b.getStringAttr(reg.getName() + "__w" + Twine(i));
        IntegerAttr preset;
        if (auto p = reg.getPresetAttr())
          preset = b.getIntegerAttr(zero.getType(), p.getValue().extractBits(w, low));
        // (The next value and the reset value: set below.)
        seq::FirRegOp fresh =
            reg.getReset() ? seq::FirRegOp::create(b, reg.getLoc(), zero, reg.getClk(), name,
                                                   reg.getReset(), zero, hw::InnerSymAttr(),
                                                   reg.getIsAsync(), preset)
            : preset ? seq::FirRegOp::create(b, reg.getLoc(), zero, reg.getClk(), name,
                                             hw::InnerSymAttr(), preset)
                     : seq::FirRegOp::create(b, reg.getLoc(), zero, reg.getClk(), name);
        fresh->setDialectAttrs(reg->getDialectAttrs());
        fresh->setAttr("foldsim.field", b.getUnitAttr());
        list.push_back(fresh.getResult());
        if (made)
          made->push_back(name.getValue().str());
      }
    } else if (auto memory = dyn_cast<seq::FirMemOp>(op)) {
      auto type = memory.getType();
      auto bounds = boundsOf(netOf(memory.getMemory()), type.getWidth());
      ++numMems;
      numBits += uint64_t(type.getWidth()) * type.getDepth();
      auto &list = memories[&op];
      for (unsigned i = 0; i + 1 < bounds.size(); ++i) {
        auto part = seq::FirMemType::get(b.getContext(), type.getDepth(),
                                         bounds[i + 1] - bounds[i], type.getMaskWidth());
        StringAttr name;
        if (auto n = memory.getNameAttr())
          name = b.getStringAttr(n.getValue() + "__w" + Twine(i));
        auto fresh = seq::FirMemOp::create(b, memory.getLoc(), part, memory.getReadLatency(),
                                           memory.getWriteLatency(), memory.getRuw(),
                                           memory.getWuw(), name, {}, {},
                                           memory.getPrefixAttr(), memory.getOutputFileAttr());
        fresh->setDialectAttrs(memory->getDialectAttrs());
        fresh->setAttr("foldsim.field", b.getUnitAttr());
        list.push_back(fresh.getMemory());
        if (made && name)
          made->push_back(name.getValue().str());
      }
    }
  }
  // (A read's memory comes before it or after: once every memory is made.)
  for (auto &op : llvm::make_early_inc_range(*body)) {
    auto read = dyn_cast<seq::FirMemReadOp>(op);
    if (!read || !gone.count(&op))
      continue;
    OpBuilder b(&op);
    auto &list = fields[{read.getData(), netOf(read.getData())}];
    for (auto memory : memories[read.getMemory().getDefiningOp()])
      list.push_back(seq::FirMemReadOp::create(b, read.getLoc(), memory, read.getAddress(),
                                               read.getClk(), read.getEnable()));
  }

  // The fields of a value of a network split: a carrier's by its operands'
  // (built before it), a concatenation's by the operand each lies in, any
  // other value's by extracts.
  std::function<ArrayRef<Value>(Value)> fieldsOf;
  // Bits [low, low + width) of `value`: of its fields where it is a carried
  // word split (one field's, the cuts being each other's across networks).
  auto slice = [&](OpBuilder &b, Location loc, Value value, unsigned low, unsigned width) -> Value {
    if (auto extract = value.getDefiningOp<comb::ExtractOp>()) {
      low += extract.getLowBit();
      value = extract.getInput();
    }
    if (low == 0 && width == bitsOf(value) && !split(netOf(value)))
      return value;
    if (!split(netOf(value)) || value.getDefiningOp<hw::ConstantOp>())
      return comb::ExtractOp::create(b, loc, value, low, width);
    SmallVector<Value> list(fieldsOf(value));
    auto bounds = boundsOf(netOf(value), bitsOf(value));
    SmallVector<Value> pieces;
    for (unsigned i = 0; i + 1 < bounds.size(); ++i) {
      unsigned from = std::max(low, bounds[i]), to = std::min(low + width, bounds[i + 1]);
      if (from >= to)
        continue;
      pieces.push_back(from == bounds[i] && to == bounds[i + 1]
                           ? list[i]
                           : Value(comb::ExtractOp::create(b, loc, list[i], from - bounds[i],
                                                           to - from)));
    }
    std::reverse(pieces.begin(), pieces.end());
    return pieces.size() == 1 ? pieces[0] : Value(comb::ConcatOp::create(b, loc, pieces));
  };
  fieldsOf = [&](Value root) -> ArrayRef<Value> {
    void *net = netOf(root);
    SmallVector<std::pair<Value, bool>> stack{{root, false}};
    while (!stack.empty()) {
      auto [value, expanded] = stack.pop_back_val();
      if (fields.count({value, net}))
        continue;
      unsigned width = bitsOf(value);
      auto bounds = boundsOf(net, width);
      auto *op = value.getDefiningOp();
      OpBuilder b(body->getTerminator());
      if (op)
        b.setInsertionPoint(op);
      SmallVector<Value> list;
      if (auto constant = dyn_cast_or_null<hw::ConstantOp>(op)) {
        for (unsigned i = 0; i + 1 < bounds.size(); ++i)
          list.push_back(hw::ConstantOp::create(
              b, op->getLoc(),
              constant.getValue().extractBits(bounds[i + 1] - bounds[i], bounds[i])));
      } else if (op && gone.count(op) && isa<comb::MuxOp, hw::ArrayGetOp>(op)) {
        SmallVector<Value> operands;
        if (auto mux = dyn_cast<comb::MuxOp>(op))
          operands = {mux.getTrueValue(), mux.getFalseValue()};
        else
          operands.assign(arrayOf(cast<hw::ArrayGetOp>(op)).getInputs().begin(),
                          arrayOf(cast<hw::ArrayGetOp>(op)).getInputs().end());
        if (!expanded) {
          stack.push_back({value, true});
          for (auto operand : operands)
            if (!fields.count({operand, net}))
              stack.push_back({operand, false});
          continue;
        }
        for (unsigned i = 0; i + 1 < bounds.size(); ++i) {
          if (auto mux = dyn_cast<comb::MuxOp>(op)) {
            list.push_back(comb::MuxOp::create(b, op->getLoc(), mux.getCond(),
                                               fields[{operands[0], net}][i],
                                               fields[{operands[1], net}][i]));
          } else {
            SmallVector<Value> elements;
            for (auto operand : operands)
              elements.push_back(fields[{operand, net}][i]);
            list.push_back(hw::ArrayGetOp::create(
                b, op->getLoc(), hw::ArrayCreateOp::create(b, op->getLoc(), elements),
                cast<hw::ArrayGetOp>(op).getIndex()));
          }
        }
      } else if (auto cast = dyn_cast_or_null<hw::BitcastOp>(op);
                 cast && !structFields(cast.getInput().getType()).empty()) {
        // (A record's bits: each field lies in one field of the record.)
        auto record = hw::type_cast<hw::StructType>(cast.getInput().getType());
        auto places = structFields(record);
        // (Where a run of fields is one, the parts of the record's fields
        // it covers.)
        SmallVector<SmallVector<Value>> pieces(bounds.size() - 1);
        for (auto [k, place] : llvm::enumerate(places)) {
          if (!place.second)
            continue;
          Value field = hw::StructExtractOp::create(b, op->getLoc(), cast.getInput(),
                                                    record.getElements()[k].name);
          Value bits = isa<IntegerType>(field.getType())
                           ? field
                           : Value(hw::BitcastOp::create(
                                 b, op->getLoc(),
                                 IntegerType::get(field.getContext(), place.second), field));
          for (unsigned i = 0; i + 1 < bounds.size(); ++i) {
            unsigned from = std::max(bounds[i], place.first),
                     to = std::min(bounds[i + 1], place.first + place.second);
            if (from < to)
              pieces[i].push_back(to - from == place.second
                                      ? bits
                                      : Value(comb::ExtractOp::create(
                                            b, op->getLoc(), bits, from - place.first, to - from)));
          }
        }
        for (auto &list_ : pieces) {
          // (High first already: the record lists its first field highest,
          // and the concatenation takes its operands high first.)
          list.push_back(list_.size() == 1 ? list_[0]
                                           : Value(comb::ConcatOp::create(b, op->getLoc(), list_)));
        }
      } else if (auto concat = dyn_cast_or_null<comb::ConcatOp>(op)) {
        // (Each field the parts of the operands it covers: one, but where
        // a run of fields is one.)
        SmallVector<std::pair<unsigned, Value>> operands;
        unsigned top = width;
        for (auto operand : concat.getInputs()) {
          top -= bitsOf(operand);
          operands.push_back({top, operand});
        }
        for (unsigned i = 0; i + 1 < bounds.size(); ++i) {
          SmallVector<Value> pieces;
          for (auto &[low, operand] : operands) {
            unsigned from = std::max(bounds[i], low),
                     to = std::min(bounds[i + 1], low + bitsOf(operand));
            if (from < to)
              pieces.push_back(slice(b, op->getLoc(), operand, from - low, to - from));
          }
          list.push_back(pieces.size() == 1 ? pieces[0]
                                            : Value(comb::ConcatOp::create(b, op->getLoc(), pieces)));
        }
      } else {
        for (unsigned i = 0; i + 1 < bounds.size(); ++i)
          list.push_back(comb::ExtractOp::create(b, value.getLoc(), value, bounds[i],
                                                 bounds[i + 1] - bounds[i]));
      }
      fields[{value, net}] = std::move(list);
    }
    return fields[{root, net}];
  };

  // Each register's next and reset values, each memory's writes, and what
  // else reads a carried word: the concatenation of its fields.
  DenseMap<Value, Value> wholes;
  auto whole = [&](Value value, Operation *before) {
    Value &known = wholes[value];
    if (!known) {
      auto list = fieldsOf(value);
      SmallVector<Value> high(list.rbegin(), list.rend());
      OpBuilder b(before);
      known = comb::ConcatOp::create(b, value.getLoc(), high);
    }
    return known;
  };
  SmallVector<Operation *> extracts;
  SmallVector<Operation *> old(gone.begin(), gone.end());
  llvm::sort(old, [](Operation *a, Operation *b) { return a->isBeforeInBlock(b); });
  for (auto *op : old) {
    if (auto reg = dyn_cast<seq::FirRegOp>(op)) {
      SmallVector<Value> made(fields[{reg.getResult(), netOf(reg.getResult())}]);
      SmallVector<Value> next(fieldsOf(reg.getNext()));
      SmallVector<Value> reset;
      if (reg.getReset())
        reset.assign(fieldsOf(reg.getResetValue()).begin(), fieldsOf(reg.getResetValue()).end());
      for (auto [i, field] : llvm::enumerate(made)) {
        auto fresh = cast<seq::FirRegOp>(field.getDefiningOp());
        // (Its operands: the next value, the clock, the reset, its value.)
        fresh->setOperand(0, next[i]);
        if (reg.getReset())
          fresh->setOperand(fresh->getNumOperands() - 1, reset[i]);
      }
    } else if (auto write = dyn_cast<seq::FirMemWriteOp>(op)) {
      SmallVector<Value> data(fieldsOf(write.getData()));
      OpBuilder b(op);
      for (auto [i, memory] : llvm::enumerate(memories[write.getMemory().getDefiningOp()]))
        seq::FirMemWriteOp::create(b, write.getLoc(), memory, write.getAddress(), write.getClk(),
                                   write.getEnable(), data[i], write.getMask());
    } else if (!isa<seq::FirMemOp>(op)) {
      (void)fieldsOf(op->getResult(0));
    }
  }
  for (auto *op : old) {
    if (isa<seq::FirMemOp, seq::FirMemWriteOp>(op))
      continue;
    Value result = op->getResult(0);
    for (auto &use : llvm::make_early_inc_range(result.getUses())) {
      auto *user = use.getOwner();
      // (A carrier that goes: its fields are built of its operands' fields.)
      if (gone.count(user))
        continue;
      // (An array of words read at an index: the array's elements.)
      if (auto create = dyn_cast<hw::ArrayCreateOp>(user))
        if (llvm::all_of(create.getResult().getUsers(),
                         [&](Operation *get) { return gone.count(get); }))
          continue;
      // (An extract: of the fields it reads, each at its own bits -- a field
      // is read at its place, not through the word's.)
      if (auto extract = dyn_cast<comb::ExtractOp>(user)) {
        auto list = fieldsOf(result);
        auto bounds = boundsOf(netOf(result), bitsOf(result));
        unsigned low = extract.getLowBit(), high = low + bitsOf(extract.getResult());
        SmallVector<Value> parts;
        OpBuilder b(user);
        for (unsigned i = 0; i + 1 < bounds.size(); ++i) {
          unsigned from = std::max(low, bounds[i]), to = std::min(high, bounds[i + 1]);
          if (from >= to)
            continue;
          parts.push_back(from == bounds[i] && to == bounds[i + 1]
                              ? list[i]
                              : Value(comb::ExtractOp::create(b, user->getLoc(), list[i],
                                                              from - bounds[i], to - from)));
        }
        std::reverse(parts.begin(), parts.end());
        Value read = parts.size() == 1 ? parts[0]
                                       : Value(comb::ConcatOp::create(b, user->getLoc(), parts));
        extract.getResult().replaceAllUsesWith(read);
        extracts.push_back(user);
        continue;
      }
      // (Bits read as a record: the record of its fields' bits.)
      if (auto cast = dyn_cast<hw::BitcastOp>(user);
          cast && !structFields(cast.getResult().getType()).empty()) {
        auto record = hw::type_cast<hw::StructType>(cast.getResult().getType());
        auto list = fieldsOf(result);
        auto bounds = boundsOf(netOf(result), bitsOf(result));
        OpBuilder b(user);
        SmallVector<Value> members;
        for (auto [k, place] : llvm::enumerate(structFields(record))) {
          SmallVector<Value> pieces;
          for (unsigned i = 0; i + 1 < bounds.size(); ++i) {
            unsigned from = std::max(bounds[i], place.first),
                     to = std::min(bounds[i + 1], place.first + place.second);
            if (from < to)
              pieces.push_back(from == bounds[i] && to == bounds[i + 1]
                                   ? list[i]
                                   : Value(comb::ExtractOp::create(b, user->getLoc(), list[i],
                                                                   from - bounds[i], to - from)));
          }
          std::reverse(pieces.begin(), pieces.end());
          Value bits = pieces.empty()
                           ? Value(hw::ConstantOp::create(b, user->getLoc(), APInt::getZero(0)))
                           : pieces.size() == 1
                                 ? pieces[0]
                                 : Value(comb::ConcatOp::create(b, user->getLoc(), pieces));
          Type type = record.getElements()[k].type;
          members.push_back(bits.getType() == type
                                ? bits
                                : Value(hw::BitcastOp::create(b, user->getLoc(), type, bits)));
        }
        cast.getResult().replaceAllUsesWith(
            hw::StructCreateOp::create(b, user->getLoc(), record, members));
        extracts.push_back(user);
        continue;
      }
      use.set(whole(result, body->getTerminator()));
    }
  }
  for (auto *op : extracts)
    op->erase();
  for (auto *op : old)
    op->dropAllReferences();
  for (auto *op : old) {
    // (An array left with no read.)
    for (auto result : op->getResults())
      for (auto *user : llvm::make_early_inc_range(result.getUsers()))
        if (isa<hw::ArrayCreateOp>(user) && user->use_empty())
          user->erase();
    op->erase();
  }
  if (report)
    llvm::errs() << "split-words: " << modelName << ": " << numNets << " networks, " << numRegs
                 << " registers and " << numMems << " memories of " << numBits
                 << " bits a field each (" << numFields << " fields)\n";
}

/// What is read, the fields named in `fields` being state nothing has to
/// keep: every other register and memory stays, with what it reads.
static DenseSet<Operation *> liveOps(Block *body, const llvm::StringSet<> &fields) {
  auto field = [&](Operation *op) {
    if (op->hasAttr("inner_sym") || op->hasAttr("innerSym"))
      return false;
    if (auto reg = dyn_cast<seq::FirRegOp>(op))
      return fields.contains(reg.getName());
    if (auto memory = dyn_cast<seq::FirMemOp>(op))
      return memory.getNameAttr() && fields.contains(memory.getNameAttr().getValue());
    return false;
  };
  auto removable = [&](Operation *op) {
    if (op->getNumRegions() || op->hasAttr("inner_sym") || op->hasAttr("innerSym"))
      return false;
    if (isa<seq::FirRegOp, seq::FirMemOp>(op))
      return field(op);
    if (auto read = dyn_cast<seq::FirMemReadOp>(op))
      return field(read.getMemory().getDefiningOp());
    if (auto write = dyn_cast<seq::FirMemWriteOp>(op))
      return field(write.getMemory().getDefiningOp());
    return op->getNumResults() && isMemoryEffectFree(op);
  };
  DenseSet<Operation *> live;
  SmallVector<Operation *> work;
  auto mark = [&](Operation *op) {
    if (op && op->getBlock() == body && live.insert(op).second)
      work.push_back(op);
  };
  for (auto &op : *body)
    if (!removable(&op))
      mark(&op);
  while (!work.empty()) {
    auto *op = work.pop_back_val();
    for (auto operand : op->getOperands())
      mark(operand.getDefiningOp());
    // (A memory read: its writes.)
    if (auto memory = dyn_cast<seq::FirMemOp>(op))
      for (auto *user : memory.getMemory().getUsers())
        if (isa<seq::FirMemWriteOp>(user))
          mark(user);
  }
  return live;
}

/// The fields of `fields` that the model has and something reads even once
/// all of them are let go.
static std::vector<std::string> stillRead(hw::HWModuleOp model, const llvm::StringSet<> &fields) {
  auto live = liveOps(model.getBodyBlock(), fields);
  std::vector<std::string> list;
  for (auto &op : *model.getBodyBlock()) {
    if (!live.count(&op))
      continue;
    StringRef name;
    if (auto reg = dyn_cast<seq::FirRegOp>(op))
      name = reg.getName();
    else if (auto memory = dyn_cast<seq::FirMemOp>(op))
      name = memory.getNameAttr() ? memory.getNameAttr().getValue() : StringRef();
    if (!name.empty() && fields.contains(name))
      list.push_back(name.str());
  }
  return list;
}

/// Takes out the fields of `fields` that nothing reads, with the logic that
/// only feeds them (a field nothing reads is state no output observes, as
/// foldsim-remove-dead-state takes a whole register out).
static void sweep(hw::HWModuleOp model, const llvm::StringSet<> &fields) {
  auto live = liveOps(model.getBodyBlock(), fields);
  SmallVector<Operation *> dead;
  for (auto &op : *model.getBodyBlock())
    if (!live.count(&op))
      dead.push_back(&op);
  for (auto *op : dead)
    op->dropAllReferences();
  for (auto *op : dead)
    op->erase();
}

void foldsim::splitWords(hw::HWModuleOp model, bool report) {
  std::vector<std::string> made;
  run(model, nullptr, nullptr, &made, report);
  llvm::StringSet<> fields;
  for (auto &name : made)
    fields.insert(name);
  sweep(model, fields);
}

std::vector<std::string> foldsim::splitWordsAlike(ArrayRef<hw::HWModuleOp> models,
                                                  std::vector<std::string> &fields) {
  // The networks that every model has of the same registers and memories
  // and the same number of fields -- or has nothing of: none of its
  // registers and memories (a network of what a value does not elaborate).
  using Network = std::tuple<std::string, unsigned, unsigned, std::vector<unsigned>>;
  std::vector<std::map<std::string, Network>> here(models.size());
  std::vector<llvm::StringSet<>> states(models.size());
  std::map<std::string, Network> all;
  for (auto [i, model] : llvm::enumerate(models)) {
    std::vector<WordNetwork> found;
    run(model, nullptr, &found, nullptr, false, &states[i]);
    for (auto &network : found) {
      here[i][network.key] = {network.members, network.fields, network.runs, network.sizes};
      all.insert({network.key, {network.members, network.fields, network.runs, network.sizes}});
    }
  }
  // (The names a network is known by: its registers' and memories', or --
  // one with no state -- those of the networks its key names.)
  auto namesOf = [](StringRef key, StringRef members) {
    SmallVector<StringRef> names;
    if (!key.starts_with("~")) {
      members.split(names, '\n');
      return names;
    }
    SmallVector<StringRef> links;
    key.drop_front().split(links, '|');
    for (auto link : links)
      names.push_back(link.drop_front().rsplit('#').first);
    return names;
  };
  // (Runs but for the lowest and highest fields, which every value has
  // apart: those below the first place where a run starts at every value,
  // and above the last where one ends -- two neighbours of one width at one
  // value only, a field that follows the parameter beside another, are two
  // fields. The number of fields so, where it is the same at every value.)
  auto anchored = [](ArrayRef<std::vector<unsigned>> lists, Agreement &made) {
    if (lists.empty())
      return false;
    auto first = [&](bool top) -> std::optional<unsigned> {
      for (unsigned i = 0;; ++i)
        for (auto &s : lists) {
          if (i + 1 >= s.size())
            return std::nullopt;
          unsigned a = top ? s[s.size() - 1 - i] : s[i], b = top ? s[s.size() - 2 - i] : s[i + 1];
          if (a != b)
            break;
          if (&s == &lists.back())
            return i;
        }
    };
    auto low = first(false), high = first(true);
    if (!low || !high)
      return false;
    std::optional<unsigned> count;
    for (auto &s : lists) {
      if (*low + *high + 2 > s.size())
        return false;
      unsigned n = *low + *high + 1;
      for (unsigned i = *low + 1; i < s.size() - *high; ++i)
        n += s[i] != s[i - 1];
      if (count && *count != n)
        return false;
      count = n;
    }
    made = {*count, true, *low, *high};
    return *count > 1;
  };
  llvm::StringMap<Agreement> counts;
  std::vector<std::string> spec;
  for (auto &[key, network] : all) {
    // (By its fields, else -- a piece an instance -- by its runs of fields
    // of one width, each one field.)
    auto &members = std::get<0>(network);
    unsigned fine = std::get<1>(network), coarse = std::get<2>(network);
    bool byFields = true, byRuns = coarse > 1, alikeAll = true;
    std::vector<std::vector<unsigned>> lists;
    // (Its registers and memories at every value, each counted where the
    // value elaborates it: a network of one register an instance, of more
    // instances at another value, is the same network there. One with no
    // state is known by its links alone.)
    std::set<std::string> every;
    if (!StringRef(key).starts_with("~"))
      for (unsigned i = 0; i < models.size(); ++i)
        if (auto same = here[i].find(key); same != here[i].end()) {
          SmallVector<StringRef> names;
          StringRef(std::get<0>(same->second)).split(names, '\n');
          for (auto name : names)
            every.insert(name.str());
        }
    auto alikeAt = [&](unsigned i, const std::string &those) {
      if (StringRef(key).starts_with("~"))
        return those == members;
      SmallVector<StringRef> names;
      StringRef(those).split(names, '\n');
      std::set<std::string> have;
      for (auto name : names)
        have.insert(name.str());
      for (auto &name : every)
        if (states[i].contains(name) != bool(have.count(name)))
          return false;
      return true;
    };
    for (unsigned i = 0; i < models.size(); ++i) {
      auto same = here[i].find(key);
      if (same != here[i].end()) {
        bool alike = alikeAt(i, std::get<0>(same->second));
        byFields &= alike && std::get<1>(same->second) == fine;
        byRuns &= alike && std::get<2>(same->second) == coarse;
        alikeAll &= alike;
        lists.push_back(std::get<3>(same->second));
      } else if (llvm::any_of(namesOf(key, members),
                              [&](StringRef name) { return states[i].contains(name); })) {
        byFields = byRuns = alikeAll = false;
      }
    }
    Agreement ends;
    if (byFields) {
      // A cut is kept only where the field below it has another width at
      // some value: the fields above it move there. Fields of one width at
      // every value keep their places, and those beside each other are one
      // field (a register a field costs the fold a store of its own).
      std::string keep;
      for (unsigned i = 1; i < fine; ++i)
        keep += llvm::any_of(lists, [&](auto &s) {
                  return s.size() != lists.front().size() || s[i - 1] != lists.front()[i - 1];
                }) ? '1' : '0';
      if (keep.find('1') == std::string::npos)
        continue;
      Agreement a;
      a.fields = fine;
      a.keep = keep;
      counts[key] = a;
      spec.push_back(key + "=" + std::to_string(fine) + "@" + keep);
    } else if (StringRef(key).starts_with("~")) {
      continue;
    } else if (byRuns) {
      counts[key] = {coarse, true};
      spec.push_back(key + "=~" + std::to_string(coarse));
    } else if (alikeAll && anchored(lists, ends)) {
      counts[key] = ends;
      spec.push_back(key + "=~" + std::to_string(ends.fields) + "/" + std::to_string(ends.low) +
                     "/" + std::to_string(ends.high));
    }
  }
  llvm::StringSet<> seen;
  for (auto model : models) {
    std::vector<std::string> made;
    run(model, &counts, nullptr, &made, false);
    for (auto &name : made)
      if (seen.insert(name).second)
        fields.push_back(name);
  }
  return spec;
}

std::vector<std::string> foldsim::sweepFieldsAlike(ArrayRef<hw::HWModuleOp> models,
                                                   ArrayRef<std::string> made) {
  // The largest set of fields that, let go together, nothing reads in any
  // model that has them.
  llvm::StringSet<> fields;
  for (auto &name : made)
    fields.insert(name);
  for (bool changed = true; changed && !fields.empty();) {
    changed = false;
    for (auto model : models)
      for (auto &name : stillRead(model, fields)) {
        fields.erase(name);
        changed = true;
      }
  }
  std::vector<std::string> gone;
  for (auto &entry : fields)
    gone.push_back("-" + entry.getKey().str());
  llvm::sort(gone);
  for (auto model : models)
    sweep(model, fields);
  return gone;
}

void foldsim::splitWordsAs(hw::HWModuleOp model, ArrayRef<std::string> spec) {
  llvm::StringMap<Agreement> counts;
  for (auto &entry : spec) {
    if (StringRef(entry).starts_with("-"))
      continue;
    auto [key, count] = StringRef(entry).rsplit('=');
    Agreement a;
    a.byRuns = count.consume_front("~");
    if (auto [n, keep] = count.split('@'); !keep.empty()) {
      a.keep = keep.str();
      count = n;
    }
    SmallVector<StringRef> numbers;
    count.split(numbers, '/');
    if (numbers[0].getAsInteger(10, a.fields) ||
        (numbers.size() == 3 &&
         (numbers[1].getAsInteger(10, a.low) || numbers[2].getAsInteger(10, a.high))) ||
        (numbers.size() != 1 && numbers.size() != 3))
      continue;
    counts[key] = a;
  }
  if (!counts.empty())
    run(model, &counts, nullptr, nullptr, false);
}

void foldsim::sweepFieldsAs(hw::HWModuleOp model, ArrayRef<std::string> spec) {
  llvm::StringSet<> fields;
  for (auto &entry : spec)
    if (StringRef(entry).starts_with("-"))
      fields.insert(StringRef(entry).drop_front());
  if (!fields.empty())
    sweep(model, fields);
}

void foldsim::foldFieldReads(hw::HWModuleOp model) {
  // An extract of a concatenation is the operands it covers (an extract
  // of one, the one or an extract of it; of several, the concatenation of
  // those parts); an extract of an extract, one extract. Nothing else: no
  // constant folds, no merging of neighbours, which may differ by value.
  // Only where the bits come from fields (the registers and memories the
  // split made, marked `foldsim.field` until here): the rest of the model
  // is as it was.
  // (By value: a value that goes is forgotten, for a value made after may
  // lie where it lay.)
  DenseMap<Value, bool> known;
  std::function<bool(Value)> ofFields = [&](Value v) -> bool {
    if (auto it = known.find(v); it != known.end())
      return it->second;
    known[v] = false;
    bool yes = false;
    auto *op = v.getDefiningOp();
    if (!op)
      yes = true;
    else if (isa_and_nonnull<seq::FirRegOp>(op))
      yes = op->hasAttr("foldsim.field");
    else if (auto read = dyn_cast_or_null<seq::FirMemReadOp>(op))
      yes = read.getMemory().getDefiningOp()->hasAttr("foldsim.field");
    else if (isa_and_nonnull<comb::ExtractOp, hw::BitcastOp>(op))
      yes = ofFields(op->getOperand(0));
    else if (isa_and_nonnull<comb::ConcatOp, comb::AndOp, comb::OrOp, comb::XorOp>(op))
      yes = llvm::any_of(op->getOperands(), ofFields);
    else if (auto mux = dyn_cast_or_null<comb::MuxOp>(op))
      yes = ofFields(mux.getTrueValue()) || ofFields(mux.getFalseValue());
    known[v] = yes;
    return yes;
  };
  // A word made by bitwise logic of words (an AND, an OR, an XOR, a mux's
  // arms: the AND-OR pick of one of several records, gated by who holds
  // the bus) that is read only by extracts, no bit by two, is that logic a
  // slice at a time: each extract the same logic of the operands' slices.
  // The same bits, the same functions; the extracts then go on to the
  // concatenations the records were put together of, and a field is read
  // where it was put. (Generalized whole, such a word has every field above
  // one whose width follows a parameter at a place that follows it too:
  // placed by a select of shifts in each record, found by a shift.)
  std::map<std::tuple<const void *, size_t, unsigned, unsigned>, Value> slices;
  auto sliced = [&](Operation *op) {
    if (!op || !isa<comb::AndOp, comb::OrOp, comb::XorOp, comb::MuxOp>(op) || op->use_empty())
      return false;
    unsigned width = bitsOf(op->getResult(0));
    if (width < 2 || !ofFields(op->getResult(0)))
      return false;
    SmallVector<comb::ExtractOp> reads;
    for (auto *user : op->getUsers()) {
      auto extract = dyn_cast<comb::ExtractOp>(user);
      if (!extract)
        return false;
      reads.push_back(extract);
    }
    // (The slices made of this word are its readers, which go now; so do
    // those made of the readers.)
    auto forget = [&](Value gone) {
      const void *at = gone.getAsOpaquePointer();
      slices.erase(slices.lower_bound({at, 0, 0, 0}), slices.upper_bound({at, ~size_t(0), ~0u, ~0u}));
    };
    forget(op->getResult(0));
    for (auto extract : reads)
      forget(extract.getResult());
    auto spanOf = [&](comb::ExtractOp e) {
      return std::make_pair(unsigned(e.getLowBit()), unsigned(e.getLowBit() + bitsOf(e.getResult())));
    };
    // (A read that lies within another -- a part of a field -- is read out
    // of that one: the widest that holds it, the first of those; reads of
    // the same bits, out of the first.)
    DenseMap<Operation *, comb::ExtractOp> holder;
    SmallVector<std::pair<unsigned, unsigned>> spans;
    for (auto [i, extract] : llvm::enumerate(reads)) {
      auto [low, high] = spanOf(extract);
      comb::ExtractOp best;
      for (auto [j, other] : llvm::enumerate(reads)) {
        auto [l, h] = spanOf(other);
        if (i == j || l > low || h < high || (l == low && h == high && j > i))
          continue;
        if (!best || h - l > spanOf(best).second - spanOf(best).first)
          best = other;
      }
      if (best)
        holder[extract] = best;
      else
        spans.push_back({low, high});
    }
    llvm::sort(spans);
    for (unsigned i = 1; i < spans.size(); ++i)
      if (spans[i].first < spans[i - 1].second)
        return false;
    // (In the readers' order: what is built does not hang on where
    // operations lie in memory.)
    for (auto extract : reads) {
      if (!holder.count(extract))
        continue;
      comb::ExtractOp by = holder.lookup(extract);
      // (The holder's own holder, where it has one: the widest of the chain.)
      while (holder.count(by))
        by = holder.lookup(by);
      OpBuilder b(extract);
      Value inner = comb::ExtractOp::create(b, extract.getLoc(), by.getResult(),
                                            spanOf(extract).first - spanOf(by).first,
                                            bitsOf(extract.getResult()));
      extract.getResult().replaceAllUsesWith(inner);
      known.erase(extract->getResult(0));
      extract->erase();
    }
    // (The slices of each operand: an extract, of a constant the constant.)
    for (auto *user : llvm::make_early_inc_range(op->getUsers())) {
      auto extract = cast<comb::ExtractOp>(user);
      OpBuilder b(extract);
      Location loc = extract.getLoc();
      unsigned low = extract.getLowBit(), bits = bitsOf(extract.getResult());
      auto slice = [&](Value v) -> Value {
        // (Each slice made once: the same bits of the same value are one
        // value, as cse would have them.)
        APInt constant;
        auto copies = v.getDefiningOp<comb::ReplicateOp>();
        bool bit = copies && bitsOf(copies.getInput()) == 1;
        bool fixed = matchPattern(v, m_ConstantInt(&constant));
        auto key = std::make_tuple(
            fixed ? nullptr : (bit ? copies.getInput() : v).getAsOpaquePointer(),
            fixed ? llvm::hash_value(constant.extractBits(bits, low)) : llvm::hash_code(0),
            bit ? 0u : low, bits);
        Value &made = slices[key];
        if (made && (!fixed || made.getDefiningOp<hw::ConstantOp>().getValue() ==
                                   constant.extractBits(bits, low)))
          return made;
        OpBuilder top(model.getBodyBlock(), model.getBodyBlock()->begin());
        if (fixed)
          made = hw::ConstantOp::create(top, loc, constant.extractBits(bits, low));
        // (A bit made a word -- a gate ANDed in -- is that bit at any width.)
        else if (bit)
          made = comb::ReplicateOp::create(b, loc, b.getIntegerType(bits), copies.getInput());
        else
          made = comb::ExtractOp::create(b, loc, v, low, bits);
        return made;
      };
      Value made;
      if (auto mux = dyn_cast<comb::MuxOp>(op)) {
        made = comb::MuxOp::create(b, loc, mux.getCond(), slice(mux.getTrueValue()),
                                   slice(mux.getFalseValue()), mux.getTwoState());
      } else {
        SmallVector<Value> operands;
        for (Value operand : op->getOperands())
          operands.push_back(slice(operand));
        OperationState state(loc, op->getName());
        state.addOperands(operands);
        state.addTypes(extract.getType());
        state.addAttributes(op->getAttrs());
        made = b.create(state)->getResult(0);
      }
      extract.getResult().replaceAllUsesWith(made);
      known.erase(extract->getResult(0));
      extract->erase();
    }
    known.erase(op->getResult(0));
    op->erase();
    return true;
  };
  for (bool changed = true; changed;) {
    changed = false;
    SmallVector<Operation *> ops;
    for (auto &op : *model.getBodyBlock())
      if (isa<comb::AndOp, comb::OrOp, comb::XorOp, comb::MuxOp>(op))
        ops.push_back(&op);
    // (Readers first: a word's operands are sliced once their own readers
    // are the slices' extracts. A word sliced goes, and the extracts that
    // read it: none of these is one of the words listed -- in a graph
    // region a reader may come before what it reads.)
    for (auto *op : llvm::reverse(ops))
      changed |= sliced(op);
  }
  SmallVector<comb::ExtractOp> work;
  model.getBodyBlock()->walk([&](comb::ExtractOp op) {
    if (ofFields(op.getInput()))
      work.push_back(op);
  });
  while (!work.empty()) {
    auto extract = work.pop_back_val();
    Value input = extract.getInput();
    unsigned low = extract.getLowBit(), width = bitsOf(extract.getResult());
    OpBuilder b(extract);
    Value read;
    if (auto inner = input.getDefiningOp<comb::ExtractOp>()) {
      auto made = comb::ExtractOp::create(b, extract.getLoc(), inner.getInput(),
                                          inner.getLowBit() + low, width);
      work.push_back(made);
      read = made;
    } else if (auto concat = input.getDefiningOp<comb::ConcatOp>()) {
      SmallVector<Value> parts;
      unsigned top = bitsOf(input);
      for (auto operand : concat.getInputs()) {
        unsigned bits = bitsOf(operand), at = top - bits;
        top = at;
        unsigned from = std::max(low, at), to = std::min(low + width, at + bits);
        if (from >= to)
          continue;
        if (from == at && to == at + bits) {
          parts.push_back(operand);
          continue;
        }
        auto made = comb::ExtractOp::create(b, extract.getLoc(), operand, from - at, to - from);
        work.push_back(made);
        parts.push_back(made);
      }
      read = parts.size() == 1 ? parts[0] : Value(comb::ConcatOp::create(b, extract.getLoc(), parts));
    } else {
      continue;
    }
    extract.getResult().replaceAllUsesWith(read);
    known.erase(extract->getResult(0));
    extract->erase();
  }
  model.getBodyBlock()->walk([](Operation *op) { op->removeAttr("foldsim.field"); });
}
