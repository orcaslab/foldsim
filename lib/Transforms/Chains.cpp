//===- Chains.cpp - reset shift chains of a model -------------------------===//
//
// Part of the foldsim project, under the Apache License v2.0 with LLVM Exceptions.
// See https://llvm.org/LICENSE.txt for license information.
// SPDX-License-Identifier: Apache-2.0 WITH LLVM-exception
//
//===----------------------------------------------------------------------===//
//
// Each register bit's update is followed back through wiring, muxes and logic
// with constants to a tree: muxes on control values, at the leaves the bit
// itself, constants and one other bit (the one before). Bits whose trees are
// the same, each taking the one before, chain; a chain's first bit takes a
// bit that is not such a one, its input. A tree with no constant (a pipeline
// stage, a plain delay) is no chain's: the chains are what has a reset.
//
// The reads of a chain are found bit by bit, back from everything that is not
// combinational logic (registers' updates, memories, instances, outputs) but
// the chains' own updates, which read the one before and themselves alone.
//
//===----------------------------------------------------------------------===//

#include "Chains.h"
#include "circt/Dialect/Comb/CombOps.h"
#include "circt/Dialect/HW/HWOps.h"
#include "circt/Dialect/HW/HWTypes.h"
#include "circt/Dialect/Seq/SeqOps.h"
#include "mlir/IR/Matchers.h"
#include "llvm/ADT/BitVector.h"
#include "llvm/ADT/DenseMap.h"
#include "llvm/Support/raw_ostream.h"
#include <map>

using namespace mlir;
using namespace circt;

namespace {

/// A node of a bit's update tree, in preorder: a mux on `cond` (its true
/// side next, its false side at `f`), or a leaf.
enum Kind : uint8_t { kMux, kSelf, kPred, kZero, kOne };
struct Node {
  Kind kind;
  Value cond;
  int f = -1;
};

int64_t widthOf(Value v) { return hw::getBitWidth(v.getType()); }

/// The bits of an aggregate constant of `type`: fields and elements in the
/// order they are listed, the first the most significant, as `hw.bitcast`
/// lays them out.
APInt aggregateBits(Attribute attr, Type type) {
  if (auto integer = dyn_cast<IntegerAttr>(attr))
    return integer.getValue().zextOrTrunc(hw::getBitWidth(type));
  auto fields = cast<ArrayAttr>(attr);
  SmallVector<Type> types;
  if (auto structType = hw::type_dyn_cast<hw::StructType>(type))
    for (auto field : structType.getElements())
      types.push_back(field.type);
  else
    types.assign(fields.size(),
                 hw::type_cast<hw::ArrayType>(type).getElementType());
  std::optional<APInt> bits;
  for (auto [field, fieldType] : llvm::zip(fields, types)) {
    auto fieldBits = aggregateBits(field, fieldType);
    bits = bits ? bits->concat(fieldBits) : fieldBits;
  }
  return *bits;
}

/// The update tree of bit `selfBit` of the register `self`.
struct Walk {
  Value self;
  unsigned selfBit = 0;
  SmallVector<Node> nodes;
  Value ref;
  unsigned refBit = 0;
  bool bad = false, constant = false;

  int leaf(Kind kind) {
    nodes.push_back({kind, Value(), -1});
    return int(nodes.size()) - 1;
  }
  int walk(Value value, unsigned bit, unsigned depth = 0);
};

} // namespace

int Walk::walk(Value value, unsigned bit, unsigned depth) {
  if (bad || depth > 64 || nodes.size() > 64) {
    bad = true;
    return -1;
  }
  if (value == self && bit == selfBit)
    return leaf(kSelf);
  auto *op = value.getDefiningOp();
  APInt index;
  if (op && !isa<seq::FirRegOp>(op)) {
    if (auto c = dyn_cast<hw::ConstantOp>(op)) {
      constant = true;
      return leaf(c.getValue()[bit] ? kOne : kZero);
    }
    if (auto c = dyn_cast<hw::AggregateConstantOp>(op)) {
      constant = true;
      return leaf(aggregateBits(c.getFieldsAttr(), c.getType())[bit] ? kOne
                                                                     : kZero);
    }
    if (auto extract = dyn_cast<comb::ExtractOp>(op))
      return walk(extract.getInput(), extract.getLowBit() + bit, depth + 1);
    if (isa<hw::BitcastOp>(op))
      return walk(op->getOperand(0), bit, depth + 1);
    if (auto replicate = dyn_cast<comb::ReplicateOp>(op))
      return walk(replicate.getInput(),
                  bit % unsigned(widthOf(replicate.getInput())), depth + 1);
    if (isa<comb::ConcatOp, hw::ArrayCreateOp, hw::ArrayConcatOp,
            hw::StructCreateOp>(op)) {
      for (auto operand : llvm::reverse(op->getOperands())) {
        auto w = unsigned(widthOf(operand));
        if (bit < w)
          return walk(operand, bit, depth + 1);
        bit -= w;
      }
      bad = true;
      return -1;
    }
    if (auto get = dyn_cast<hw::ArrayGetOp>(op);
        get && matchPattern(get.getIndex(), m_ConstantInt(&index))) {
      auto size = hw::type_cast<hw::ArrayType>(get.getInput().getType())
                      .getNumElements();
      if (index.getZExtValue() < size)
        return walk(get.getInput(),
                    unsigned(index.getZExtValue() * widthOf(get)) + bit,
                    depth + 1);
    }
    if (auto slice = dyn_cast<hw::ArraySliceOp>(op);
        slice && matchPattern(slice.getLowIndex(), m_ConstantInt(&index))) {
      auto element = hw::getBitWidth(
          hw::type_cast<hw::ArrayType>(slice.getType()).getElementType());
      return walk(slice.getInput(),
                  unsigned(index.getZExtValue() * element) + bit, depth + 1);
    }
    if (auto extract = dyn_cast<hw::StructExtractOp>(op)) {
      auto elements = hw::type_cast<hw::StructType>(extract.getInput().getType())
                          .getElements();
      for (auto &element : elements.drop_front(extract.getFieldIndex() + 1))
        bit += unsigned(hw::getBitWidth(element.type));
      return walk(extract.getInput(), bit, depth + 1);
    }
    if (auto mux = dyn_cast<comb::MuxOp>(op)) {
      APInt cond;
      if (matchPattern(mux.getCond(), m_ConstantInt(&cond)))
        return walk(cond.isOne() ? mux.getTrueValue() : mux.getFalseValue(),
                    bit, depth + 1);
      int at = int(nodes.size());
      nodes.push_back({kMux, mux.getCond(), -1});
      walk(mux.getTrueValue(), bit, depth + 1);
      int f = walk(mux.getFalseValue(), bit, depth + 1);
      if (bad)
        return -1;
      nodes[at].f = f;
      return at;
    }
    if (isa<comb::AndOp, comb::OrOp, comb::XorOp>(op)) {
      // The operands that are not the identity's constant; an absorbing
      // constant decides it.
      bool isAnd = isa<comb::AndOp>(op), isXor = isa<comb::XorOp>(op);
      unsigned identity = isAnd ? 1 : 0, flips = 0, others = 0;
      Value other;
      bool absorbed = false;
      for (auto operand : op->getOperands()) {
        APInt c;
        if (matchPattern(operand, m_ConstantInt(&c))) {
          if (unsigned(c[bit]) == identity)
            continue;
          if (isXor)
            ++flips;
          else
            absorbed = true;
          continue;
        }
        other = operand;
        ++others;
      }
      if (absorbed) {
        constant = true;
        return leaf(isAnd ? kZero : kOne);
      }
      if (others == 0) {
        constant = true;
        return leaf((isXor ? flips % 2 : identity) ? kOne : kZero);
      }
      if (others == 1 && flips % 2 == 0)
        return walk(other, bit, depth + 1);
    }
  }
  // Any other bit: the one the bit takes, of which there is one.
  if (ref && (ref != value || refBit != bit)) {
    bad = true;
    return -1;
  }
  ref = value;
  refBit = bit;
  return leaf(kPred);
}

//===----------------------------------------------------------------------===//
// The analysis
//===----------------------------------------------------------------------===//

struct foldsim::ChainAnalysis::Impl {
  explicit Impl(hw::HWModuleOp model) : model(model) {}
  hw::HWModuleOp model;
  /// The trees, each once: a shape is a tree, its constants included; a
  /// skeleton the same without them (a group's chains share one).
  std::vector<SmallVector<Node>> shapes;
  std::vector<unsigned> skeletonOf;
  /// Whether a shape's root is its register's reset (a mux on the reset to
  /// the reset value: not rebuilt, the new register has the reset too).
  std::vector<char> resetRooted;
  std::map<std::vector<std::pair<int, const void *>>, unsigned> shapeIds,
      skeletonIds;
  DenseMap<std::pair<Operation *, unsigned>, std::pair<unsigned, unsigned>>
      elementAt;
};

foldsim::ChainAnalysis::ChainAnalysis(hw::HWModuleOp model)
    : impl(std::make_unique<Impl>(model)) {}
foldsim::ChainAnalysis::~ChainAnalysis() = default;

void foldsim::ChainAnalysis::run() {
  auto &d = *impl;
  auto *body = d.model.getBodyBlock();
  SmallVector<seq::FirRegOp> regs(body->getOps<seq::FirRegOp>());
  DenseMap<Operation *, unsigned> regIndex;
  for (auto [i, reg] : llvm::enumerate(regs))
    regIndex[reg] = unsigned(i);

  // Each bit's tree: a shape and the bit it takes.
  struct Info {
    int shape = -1;
    Value ref;
    unsigned refBit = 0;
  };
  DenseMap<std::pair<Operation *, unsigned>, Info> info;
  auto intern = [&](const SmallVector<Node> &nodes, bool rooted) -> unsigned {
    std::vector<std::pair<int, const void *>> key, skeleton;
    key.push_back({rooted ? -1 : -2, nullptr});
    skeleton.push_back(key.back());
    for (auto &n : nodes) {
      key.push_back({int(n.kind), n.cond.getAsOpaquePointer()});
      skeleton.push_back({n.kind == kOne ? int(kZero) : int(n.kind),
                          n.cond.getAsOpaquePointer()});
    }
    auto [it, inserted] = d.shapeIds.try_emplace(key, d.shapes.size());
    if (inserted) {
      d.shapes.push_back(nodes);
      d.resetRooted.push_back(rooted);
      auto [sk, skNew] =
          d.skeletonIds.try_emplace(skeleton, d.skeletonIds.size());
      d.skeletonOf.push_back(sk->second);
    }
    return it->second;
  };
  for (auto reg : regs) {
    auto width = hw::getBitWidth(reg.getType());
    // (A register of a preset or an asynchronous reset is no chain's; nor
    // is one too wide to look at bit by bit.)
    if (width <= 0 || width > 65536 || reg.getPreset() || reg.getIsAsync())
      continue;
    for (unsigned bit = 0; bit < unsigned(width); ++bit) {
      Walk w;
      w.self = reg.getResult();
      w.selfBit = bit;
      bool rooted = false;
      if (reg.getReset()) {
        // The reset as a mux at the root, its value a constant bit.
        Walk r;
        r.walk(reg.getResetValue(), bit);
        if (r.bad || r.ref || r.nodes.size() != 1)
          continue;
        w.nodes.push_back({kMux, reg.getReset(), -1});
        w.nodes.push_back(r.nodes[0]);
        w.constant = true;
        w.nodes[0].f = int(w.nodes.size());
        rooted = true;
      }
      w.walk(reg.getNext(), bit);
      if (w.bad || !w.ref || !w.constant)
        continue;
      info[{reg, bit}] = {int(intern(w.nodes, rooted)), w.ref, w.refBit};
    }
  }

  // Each bit takes the one before where that one is a register's bit of the
  // same shape, on the same clock.
  using Key = std::pair<Operation *, unsigned>;
  DenseMap<Key, Key> pred;
  DenseMap<Key, unsigned> succs;
  for (auto &[key, i] : info) {
    auto from = i.ref.getDefiningOp<seq::FirRegOp>();
    if (!from)
      continue;
    auto it = info.find({from, i.refBit});
    if (it == info.end() || it->second.shape != i.shape ||
        from.getClk() != cast<seq::FirRegOp>(key.first).getClk())
      continue;
    pred[key] = {from, i.refBit};
    ++succs[{from, i.refBit}];
  }
  // A chain from each bit that takes none of them, while each has one
  // taking it; a bit taken by two is a fork, and its chains none.
  DenseMap<Key, Key> next;
  for (auto &[key, from] : pred)
    next[from] = key;
  SmallVector<std::pair<std::pair<unsigned, unsigned>, BitChain>> found;
  for (auto &[key, count] : succs) {
    if (pred.count(key))
      continue;
    BitChain chain;
    bool fork = false;
    for (Key at = key;;) {
      if (succs.lookup(at) > 1)
        fork = true;
      chain.elements.push_back({cast<seq::FirRegOp>(at.first), at.second});
      auto it = next.find(at);
      if (it == next.end() || chain.elements.size() > 1u << 20)
        break;
      at = it->second;
    }
    if (fork || chain.elements.size() < 2)
      continue;
    auto &first = info[{chain.elements[0].reg, chain.elements[0].bit}];
    chain.input = first.ref;
    chain.inputBit = first.refBit;
    chain.shape = unsigned(first.shape);
    auto &last = chain.elements.back();
    found.push_back({{regIndex[last.reg], last.bit}, std::move(chain)});
  }
  llvm::sort(found, [](auto &x, auto &y) { return x.first < y.first; });
  std::map<std::pair<unsigned, unsigned>, unsigned> groupOf;
  for (auto &[at, chain] : found) {
    auto [it, inserted] = groupOf.try_emplace(
        {chain.depth(), d.skeletonOf[chain.shape]}, groups.size());
    if (inserted)
      groups.push_back({chain.depth(), {}});
    chain.group = it->second;
    groups[it->second].chains.push_back(unsigned(chains.size()));
    for (auto [k, e] : llvm::enumerate(chain.elements))
      d.elementAt[{e.reg, e.bit}] = {unsigned(chains.size()), unsigned(k)};
    chains.push_back(std::move(chain));
  }
}

std::optional<std::pair<unsigned, unsigned>>
foldsim::ChainAnalysis::elementOf(Value value, unsigned bit) const {
  auto reg = value.getDefiningOp<seq::FirRegOp>();
  if (!reg)
    return std::nullopt;
  auto it = impl->elementAt.find({reg, bit});
  if (it == impl->elementAt.end())
    return std::nullopt;
  return it->second;
}

std::string foldsim::ChainAnalysis::signature() const {
  std::string text;
  llvm::raw_string_ostream os(text);
  for (auto &chain : chains) {
    os << "group " << chain.group << " depth " << chain.depth() << ":";
    for (auto e : chain.elements)
      os << " " << e.reg.getName() << "[" << e.bit << "]";
    os << "\n";
  }
  return text;
}

//===----------------------------------------------------------------------===//
// Reads
//===----------------------------------------------------------------------===//

/// Whether `op` is combinational logic the reads are followed through.
static bool transparent(Operation *op) {
  if (op->getNumRegions() || isa<hw::InstanceOp, hw::OutputOp>(op))
    return false;
  auto ns = op->getDialect()->getNamespace();
  return ns == "comb" || ns == "hw";
}

std::vector<SmallVector<unsigned>> foldsim::ChainAnalysis::reads() {
  auto &d = *impl;
  auto *body = d.model.getBodyBlock();
  DenseMap<Value, llvm::BitVector> demand;
  SmallVector<std::pair<Value, llvm::BitVector>> work;
  auto need = [&](Value v, const llvm::BitVector &bits) {
    auto w = widthOf(v);
    if (w <= 0 || bits.none())
      return;
    auto &have = demand[v];
    if (have.empty())
      have.resize(unsigned(w));
    llvm::BitVector added = bits;
    added.resize(unsigned(w));
    added.reset(have);
    if (added.none())
      return;
    have |= added;
    work.push_back({v, std::move(added)});
  };
  auto needAll = [&](Value v) {
    auto w = widthOf(v);
    if (w > 0)
      need(v, llvm::BitVector(unsigned(w), true));
  };
  auto needBit = [&](Value v, unsigned bit) {
    auto w = widthOf(v);
    if (w <= 0 || bit >= unsigned(w))
      return;
    llvm::BitVector bits(static_cast<unsigned>(w));
    bits.set(bit);
    need(v, bits);
  };
  // The chains' bits, by register: their updates read the one before (or
  // the input) and the controls alone.
  DenseMap<Operation *, llvm::BitVector> chainBits;
  for (auto &[key, at] : d.elementAt) {
    auto &bits = chainBits[key.first];
    if (bits.empty())
      bits.resize(unsigned(hw::getBitWidth(
          cast<seq::FirRegOp>(key.first).getType())));
    bits.set(key.second);
  }
  for (auto &chain : chains) {
    needBit(chain.input, chain.inputBit);
    for (auto &n : d.shapes[chain.shape])
      if (n.kind == kMux)
        needAll(n.cond);
  }
  for (auto &op : body->getOperations()) {
    if (transparent(&op))
      continue;
    if (auto reg = dyn_cast<seq::FirRegOp>(op)) {
      auto it = chainBits.find(reg);
      if (it != chainBits.end()) {
        llvm::BitVector rest = it->second;
        rest.flip();
        need(reg.getNext(), rest);
        if (reg.getReset()) {
          needAll(reg.getReset());
          needAll(reg.getResetValue());
        }
        continue;
      }
    }
    for (auto operand : op.getOperands())
      needAll(operand);
  }
  // Back through the logic, bit by bit where it is wiring.
  while (!work.empty()) {
    auto [value, bits] = work.pop_back_val();
    auto *op = value.getDefiningOp();
    if (!op || !transparent(op))
      continue;
    auto onRange = [&](Value operand, int64_t offset, int64_t count) {
      // Result bits [offset, offset + count) are the operand's from 0.
      auto w = widthOf(operand);
      if (w <= 0)
        return;
      llvm::BitVector out(static_cast<unsigned>(w));
      for (int64_t i = 0; i < count; ++i)
        if (offset + i < int64_t(bits.size()) && bits.test(unsigned(offset + i)) &&
            i < w)
          out.set(unsigned(i));
      need(operand, out);
    };
    auto shifted = [&](Value operand, int64_t from) {
      // Result bit i is the operand's bit from + i.
      auto w = widthOf(operand);
      if (w <= 0)
        return;
      llvm::BitVector out(static_cast<unsigned>(w));
      for (int i = bits.find_first(); i >= 0; i = bits.find_next(i))
        if (from + i < w)
          out.set(unsigned(from + i));
      need(operand, out);
    };
    APInt index;
    if (isa<hw::ConstantOp, hw::AggregateConstantOp>(op))
      continue;
    if (auto extract = dyn_cast<comb::ExtractOp>(op)) {
      shifted(extract.getInput(), extract.getLowBit());
    } else if (isa<hw::BitcastOp>(op)) {
      shifted(op->getOperand(0), 0);
    } else if (auto replicate = dyn_cast<comb::ReplicateOp>(op)) {
      auto w = widthOf(replicate.getInput());
      llvm::BitVector out(static_cast<unsigned>(w));
      for (int i = bits.find_first(); i >= 0; i = bits.find_next(i))
        out.set(unsigned(i % w));
      need(replicate.getInput(), out);
    } else if (isa<comb::ConcatOp, hw::ArrayCreateOp, hw::ArrayConcatOp,
                   hw::StructCreateOp>(op)) {
      int64_t at = 0;
      for (auto operand : llvm::reverse(op->getOperands())) {
        auto w = widthOf(operand);
        onRange(operand, at, w);
        at += std::max<int64_t>(w, 0);
      }
    } else if (auto get = dyn_cast<hw::ArrayGetOp>(op);
               get && matchPattern(get.getIndex(), m_ConstantInt(&index))) {
      auto w = widthOf(get);
      auto from = int64_t(index.getZExtValue()) * w;
      shifted(get.getInput(), from);
    } else if (auto slice = dyn_cast<hw::ArraySliceOp>(op);
               slice &&
               matchPattern(slice.getLowIndex(), m_ConstantInt(&index))) {
      auto element = hw::getBitWidth(
          hw::type_cast<hw::ArrayType>(slice.getType()).getElementType());
      shifted(slice.getInput(), int64_t(index.getZExtValue()) * element);
    } else if (auto extract = dyn_cast<hw::StructExtractOp>(op)) {
      auto elements = hw::type_cast<hw::StructType>(extract.getInput().getType())
                          .getElements();
      int64_t at = 0;
      for (auto &element : elements.drop_front(extract.getFieldIndex() + 1))
        at += hw::getBitWidth(element.type);
      shifted(extract.getInput(), at);
    } else if (auto mux = dyn_cast<comb::MuxOp>(op)) {
      shifted(mux.getTrueValue(), 0);
      shifted(mux.getFalseValue(), 0);
      needAll(mux.getCond());
    } else if (isa<comb::AndOp, comb::OrOp, comb::XorOp>(op)) {
      for (auto operand : op->getOperands())
        shifted(operand, 0);
    } else {
      for (auto operand : op->getOperands())
        needAll(operand);
    }
  }
  std::vector<SmallVector<unsigned>> out(chains.size());
  for (auto [c, chain] : llvm::enumerate(chains)) {
    unsigned depth = chain.depth();
    for (auto [k, e] : llvm::enumerate(chain.elements)) {
      auto it = demand.find(e.reg.getResult());
      if (it != demand.end() && it->second.test(e.bit))
        out[c].push_back(depth - 1 - unsigned(k));
    }
    llvm::sort(out[c]);
  }
  return out;
}

std::optional<unsigned>
foldsim::ChainAnalysis::gateGroup(ArrayRef<Value> enables) const {
  std::optional<unsigned> group;
  for (auto enable : enables) {
    SmallVector<Value> factors{enable};
    std::optional<unsigned> found;
    unsigned count = 0;
    while (!factors.empty()) {
      Value v = factors.pop_back_val();
      if (auto andOp = v.getDefiningOp<comb::AndOp>();
          andOp && andOp.getType().isInteger(1)) {
        factors.append(andOp.getInputs().begin(), andOp.getInputs().end());
        continue;
      }
      // Through wiring to a register's bit.
      Walk w;
      w.walk(v, 0);
      if (w.bad || !w.ref || w.nodes.size() != 1)
        continue;
      if (auto at = elementOf(w.ref, w.refBit)) {
        found = chains[at->first].group;
        ++count;
      }
    }
    if (count != 1 || (group && *group != *found))
      return std::nullopt;
    group = found;
  }
  return group;
}

//===----------------------------------------------------------------------===//
// Rebuilding
//===----------------------------------------------------------------------===//

/// `value`'s bits as an integer.
static Value asInt(ImplicitLocOpBuilder &b, Value value) {
  auto type = b.getIntegerType(unsigned(widthOf(value)));
  return value.getType() == type ? value : b.createOrFold<hw::BitcastOp>(type, value);
}

/// The value made of runs of bits of other values: (value, low bit, count),
/// the least significant run first.
static Value fromRuns(ImplicitLocOpBuilder &b,
                      ArrayRef<std::tuple<Value, unsigned, unsigned>> runs) {
  SmallVector<Value> pieces;
  for (auto &[value, low, count] : llvm::reverse(runs)) {
    Value v = asInt(b, value);
    if (low == 0 && count == unsigned(widthOf(v)))
      pieces.push_back(v);
    else
      pieces.push_back(
          b.createOrFold<comb::ExtractOp>(b.getIntegerType(count), v, low));
  }
  return pieces.size() == 1 ? pieces[0] : b.createOrFold<comb::ConcatOp>(pieces);
}

static void addBit(SmallVectorImpl<std::tuple<Value, unsigned, unsigned>> &runs,
                   Value value, unsigned bit) {
  if (!runs.empty()) {
    auto &[v, low, count] = runs.back();
    if (v == value && low + count == bit) {
      ++count;
      return;
    }
  }
  runs.push_back({value, bit, 1});
}

void foldsim::ChainAnalysis::rebuild(ArrayRef<char> selected,
                                     ArrayRef<SmallVector<unsigned>> reads,
                                     bool keepAll, TapFn tap) {
  auto &d = *impl;
  auto *body = d.model.getBodyBlock();
  ImplicitLocOpBuilder b(d.model.getLoc(), body->getTerminator());
  // The elements kept of each chain: from `first` on.
  SmallVector<unsigned> first(chains.size(), 0);
  for (auto [c, chain] : llvm::enumerate(chains))
    if (!keepAll)
      first[c] = reads[c].empty() ? chain.depth()
                                  : chain.depth() - 1 - reads[c].back();
  auto chosen = [&](Operation *reg, unsigned bit)
      -> std::optional<std::pair<unsigned, unsigned>> {
    auto it = d.elementAt.find({reg, bit});
    if (it == d.elementAt.end() || !selected[chains[it->second.first].group])
      return std::nullopt;
    return it->second;
  };

  // Each register with bits of a chosen chain: a new register of the
  // elements kept, one of its other bits.
  struct Plan {
    seq::FirRegOp reg;
    SmallVector<std::pair<unsigned, std::pair<unsigned, unsigned>>> kept;
    SmallVector<unsigned> other;
    Value newReg, otherReg;
    std::unique_ptr<BackedgeBuilder> edges;
    Backedge next, otherNext;
  };
  std::vector<Plan> plans;
  DenseMap<std::pair<unsigned, unsigned>, std::pair<unsigned, unsigned>> newBit;
  for (auto reg : body->getOps<seq::FirRegOp>()) {
    auto width = hw::getBitWidth(reg.getType());
    if (width <= 0)
      continue;
    Plan plan;
    plan.reg = reg;
    bool any = false;
    for (unsigned bit = 0; bit < unsigned(width); ++bit) {
      if (auto at = chosen(reg, bit)) {
        any = true;
        if (at->second >= first[at->first])
          plan.kept.push_back({bit, *at});
      } else {
        plan.other.push_back(bit);
      }
    }
    if (any)
      plans.push_back(std::move(plan));
  }
  if (plans.empty())
    return;
  for (auto [p, plan] : llvm::enumerate(plans)) {
    auto reg = plan.reg;
    plan.edges = std::make_unique<BackedgeBuilder>(b, reg.getLoc());
    auto make = [&](ArrayRef<unsigned> bits, Backedge &next) -> Value {
      auto type = b.getIntegerType(bits.size());
      next = plan.edges->get(type);
      if (!reg.getReset())
        return seq::FirRegOp::create(b, next, reg.getClk(), reg.getNameAttr());
      SmallVector<std::tuple<Value, unsigned, unsigned>> runs;
      for (auto bit : bits)
        addBit(runs, reg.getResetValue(), bit);
      return seq::FirRegOp::create(b, next, reg.getClk(), reg.getNameAttr(),
                                   reg.getReset(), fromRuns(b, runs));
    };
    if (!plan.kept.empty()) {
      SmallVector<unsigned> bits;
      for (auto [i, k] : llvm::enumerate(plan.kept)) {
        bits.push_back(k.first);
        newBit[k.second] = {unsigned(p), unsigned(i)};
      }
      plan.newReg = make(bits, plan.next);
    }
    if (!plan.other.empty())
      plan.otherReg = make(plan.other, plan.otherNext);
  }
  auto bitValue = [&](std::pair<unsigned, unsigned> element)
      -> std::pair<Value, unsigned> {
    auto [p, i] = newBit.lookup(element);
    return {plans[p].newReg, i};
  };

  // The kept elements' updates, a word per register and skeleton.
  for (auto &plan : plans) {
    if (plan.kept.empty())
      continue;
    std::map<unsigned, SmallVector<unsigned>> bySkeleton;
    for (auto [i, k] : llvm::enumerate(plan.kept))
      bySkeleton[d.skeletonOf[chains[k.second.first].shape]].push_back(
          unsigned(i));
    SmallVector<Value> bitWord(plan.kept.size());
    SmallVector<unsigned> bitAt(plan.kept.size());
    for (auto &[skeleton, members] : bySkeleton) {
      auto shapeOf = [&](unsigned i) -> const SmallVector<Node> & {
        return d.shapes[chains[plan.kept[i].second.first].shape];
      };
      auto &nodes = shapeOf(members[0]);
      unsigned width = members.size();
      std::function<Value(int)> build = [&](int n) -> Value {
        auto &node = nodes[n];
        SmallVector<std::tuple<Value, unsigned, unsigned>> runs;
        switch (node.kind) {
        case kMux:
          return b.createOrFold<comb::MuxOp>(node.cond, build(n + 1),
                                             build(node.f));
        case kSelf:
          for (auto i : members) {
            auto [v, bit] = bitValue(plan.kept[i].second);
            addBit(runs, v, bit);
          }
          return fromRuns(b, runs);
        case kPred:
          for (auto i : members) {
            auto [c, k] = plan.kept[i].second;
            if (k == first[c]) {
              addBit(runs, chains[c].input, chains[c].inputBit);
            } else {
              auto [v, bit] = bitValue({c, k - 1});
              addBit(runs, v, bit);
            }
          }
          return fromRuns(b, runs);
        default: {
          APInt bits(width, 0);
          for (auto [j, i] : llvm::enumerate(members))
            if (shapeOf(i)[n].kind == kOne)
              bits.setBit(unsigned(j));
          return hw::ConstantOp::create(b, bits);
        }
        }
      };
      // (A reset of the register's own is the new one's too.)
      bool rooted = d.resetRooted[chains[plan.kept[members[0]].second.first].shape];
      Value word = build(rooted ? nodes[0].f : 0);
      for (auto [j, i] : llvm::enumerate(members)) {
        bitWord[i] = word;
        bitAt[i] = unsigned(j);
      }
    }
    SmallVector<std::tuple<Value, unsigned, unsigned>> runs;
    for (unsigned i = 0; i < plan.kept.size(); ++i)
      addBit(runs, bitWord[i], bitAt[i]);
    plan.next.setValue(fromRuns(b, runs));
  }
  for (auto &plan : plans)
    if (plan.otherReg) {
      SmallVector<std::tuple<Value, unsigned, unsigned>> runs;
      for (auto bit : plan.other)
        addBit(runs, plan.reg.getNext(), bit);
      plan.otherNext.setValue(fromRuns(b, runs));
    }

  // What every other read of a register reads: its other bits, and each
  // element read, tapped or kept.
  std::map<std::pair<unsigned, unsigned>, std::pair<Value, SmallVector<unsigned>>> taps;
  auto tapped = [&](unsigned c, unsigned distance) -> std::pair<Value, unsigned> {
    unsigned g = chains[c].group;
    auto [it, inserted] = taps.try_emplace({g, distance});
    auto &[word, order] = it->second;
    if (inserted) {
      for (auto x : groups[g].chains)
        if (llvm::is_contained(reads[x], distance))
          order.push_back(x);
      SmallVector<Value> elements;
      for (unsigned k = 0; k < groups[g].depth; ++k) {
        SmallVector<std::tuple<Value, unsigned, unsigned>> runs;
        for (auto x : order) {
          auto [v, bit] = bitValue({x, k});
          addBit(runs, v, bit);
        }
        elements.push_back(fromRuns(b, runs));
      }
      word = tap(b, g, distance, elements);
    }
    return {word, unsigned(llvm::find(order, c) - order.begin())};
  };
  SmallVector<Value> views;
  for (auto &plan : plans) {
    auto reg = plan.reg;
    auto width = unsigned(hw::getBitWidth(reg.getType()));
    SmallVector<std::tuple<Value, unsigned, unsigned>> runs;
    Value zero;
    unsigned o = 0;
    for (unsigned bit = 0; bit < width; ++bit) {
      auto at = chosen(reg, bit);
      if (!at) {
        addBit(runs, plan.otherReg, o++);
        continue;
      }
      auto [c, k] = *at;
      unsigned distance = chains[c].depth() - 1 - k;
      if (!llvm::is_contained(reads[c], distance)) {
        if (!zero)
          zero = hw::ConstantOp::create(b, b.getIntegerType(width), 0);
        addBit(runs, zero, bit);
        continue;
      }
      auto [v, i] = keepAll ? tapped(c, distance) : bitValue(*at);
      addBit(runs, v, i);
    }
    Value view = fromRuns(b, runs);
    if (view.getType() != reg.getType())
      view = b.createOrFold<hw::BitcastOp>(reg.getType(), view);
    views.push_back(view);
  }
  SmallVector<Value> dead;
  for (auto [plan, view] : llvm::zip(plans, views)) {
    plan.reg.getResult().replaceAllUsesWith(view);
    dead.push_back(plan.reg.getNext());
    if (plan.reg.getReset()) {
      dead.push_back(plan.reg.getReset());
      dead.push_back(plan.reg.getResetValue());
    }
  }
  for (auto &plan : plans)
    plan.reg.erase();
  // The old updates' logic, where nothing else reads it.
  while (!dead.empty()) {
    auto *op = dead.pop_back_val().getDefiningOp();
    if (!op || !op->use_empty() || !transparent(op) ||
        isa<hw::ConstantOp>(op))
      continue;
    for (auto operand : op->getOperands())
      dead.push_back(operand);
    op->erase();
  }
}

//===----------------------------------------------------------------------===//
// Run-time depths
//===----------------------------------------------------------------------===//

LogicalResult foldsim::moveChains(hw::HWModuleOp model, ChainAnalysis &chains,
                                  ArrayRef<ChainMove> moves,
                                  std::unique_ptr<ChainTaps> &out) {
  if (moves.empty())
    return success();
  auto reads = chains.reads();
  SmallVector<char> selected(chains.groups.size(), 0);
  // The least tap of each, checked against the elements read.
  for (auto &move : moves) {
    auto &group = chains.groups[move.group];
    selected[move.group] = 1;
    int least = int(move.least) + move.offset;
    if (least < 0)
      return model.emitError(move.what)
             << " (" << group.depth << " deep) is no element at "
             << move.input << " " << move.least;
    for (auto c : group.chains)
      for (auto distance : reads[c])
        if (int(distance) > least) {
          auto &chain = chains.chains[c];
          auto &e = chain.elements[chain.depth() - 1 - distance];
          return model.emitError(move.what)
                 << " (" << group.depth << " deep): its element "
                 << chain.depth() - distance << " ('" << e.reg.getName() << "["
                 << e.bit << "]') is read, " << distance
                 << " from its end, which it has not at " << move.input << " "
                 << move.least << " (" << least + 1 << " deep)";
        }
  }
  out = std::make_unique<ChainTaps>();
  out->builder = std::make_unique<OpBuilder>(model.getBodyBlock()->getTerminator());
  out->edges = std::make_unique<BackedgeBuilder>(*out->builder, model.getLoc());
  DenseMap<unsigned, unsigned> tapOf;
  for (auto &move : moves) {
    auto &group = chains.groups[move.group];
    ChainTap tap;
    tap.group = move.group;
    tap.depth = group.depth;
    tap.fold = move.fold;
    tap.spec = move.spec;
    tap.offset = move.offset;
    tap.last = out->edges->get(
        out->builder->getIntegerType(llvm::Log2_32_Ceil(group.depth)));
    tapOf[move.group] = out->taps.size();
    out->taps.push_back(tap);
  }
  // Element `tap - distance` of each: an array of the elements, read at it.
  chains.rebuild(selected, reads, /*keepAll=*/true,
                 [&](ImplicitLocOpBuilder &b, unsigned g, unsigned distance,
                     ArrayRef<Value> elements) -> Value {
                   Value last = out->taps[tapOf[g]].last;
                   Value at = distance
                                  ? b.createOrFold<comb::SubOp>(
                                        last, hw::ConstantOp::create(
                                                  b, last.getType(), distance))
                                  : last;
                   SmallVector<Value> high(llvm::reverse(elements));
                   Value array = hw::ArrayCreateOp::create(b, high);
                   return hw::ArrayGetOp::create(b, array, at);
                 });
  return success();
}
