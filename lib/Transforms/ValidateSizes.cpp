//===- ValidateSizes.cpp - a generalized model against an elaboration ------===//
//
// Part of the foldsim project, under the Apache License v2.0 with LLVM Exceptions.
// See https://llvm.org/LICENSE.txt for license information.
// SPDX-License-Identifier: Apache-2.0 WITH LLVM-exception
//
//===----------------------------------------------------------------------===//
//
// FoldScout's check of a size parameter (translation validation). The model
// foldsim-generalize-sizes makes is not trusted: at each value of the
// parameter its run-time inputs are replaced by that value's constants
// (foldsim-bind-sizes) and it is compared with the model the design
// elaborates at that value. The two differ in widths -- the generalized
// model's registers, memories and operations are the widest value's -- so
// both are first brought to the width their values need, by a rewrite that
// rests on nothing the generalization claims:
//
// foldsim-narrow-widths. For every value of bits v of a module:
//
//   eff(v): v < 2^eff(v) in every cycle. Forward: a constant's active bits,
//     an AND's least operand, an OR's or a mux's greatest, an extract's and a
//     concat's by position, a sum's a bit more than its greatest operand, a
//     register's the greatest of its start (0, or its preset), its reset
//     value and its next value -- the least fixed point, an induction over
//     the cycles from the state the simulator starts in (registers at 0 or
//     their preset; raised to the full width after a few rounds). A memory's
//     read data, an input and an instance's result have their full width
//     (nothing is assumed of what a memory holds), but for a memory cleared
//     at every apply (`foldsim.cleared_bits`, foldsim-bind-sizes: a memory
//     whose bits follow a size, which the simulator clears): it starts at
//     zero, so where every write's data is within its bits, its reads are,
//     by the same induction (and the memory has no more bits than those);
//   dem(v): the module's behaviour depends on the low dem(v) bits of v
//     alone. Backward from the outputs (all their bits): the low n bits of
//     an AND, OR, XOR, sum, difference, product, mux or left shift depend on
//     the low n bits of its operands; a compare, a right shift's operand and
//     an address are read whole; an extract reads up to its field; a
//     register passes its own demand to its next value, a memory the widest
//     demand of its reads to its written data.
//
// Each value v is then replaced by one of n = min(eff, dem) bits, N(v), with
// v's low dem(v) bits = zext(N(v)), each operation rebuilt on its operands'
// narrow values (zero-extended where it reads bits above an operand's eff,
// cut where it reads fewer), a register by one of n bits, a memory by one of
// the demanded bits and of the rows its addresses can reach (2^eff of the
// widest address; never more than it has). All ones less x becomes x XOR all
// ones, and an OR of fields that do not meet (each operand's bits lie
// between its low zeros and its eff, apart from the others') the fields side
// by side: a concat, as the design has it where the generalized model
// shifts each field to an offset that follows the parameter. The rewrite keeps the module's behaviour from the starting
// state, bit for bit on its outputs; it is run on both models, and the
// canonicalizer after it.
//
// A bound that rests on an invariant is checked the same way. A table with a
// valid bit and a comparator an entry, which takes on an input the entries
// it may use, is at 8 entries with 4 usable the table of 4 entries only
// because no entry past the fourth is ever valid. Nothing states that
// invariant: with the input tied, the register bound finds the valid bits
// past the bound zero in every cycle (their next value is zero if they are),
// the canonicalizer then folds what those bits gate, and a second round
// finds the keys of those entries unread and drops them. foldscout runs
// three rounds on the largest value's model and on each value's, and
// requires the two to be the same; where the invariant does not hold (a put
// that can reach an entry past the bound) they are not, and it refuses.
//
// foldsim-same-model. The model of this module and the one of the same name
// in another file are the same circuit: walked together from the outputs,
// each pair the same operation with the same attributes and types on paired
// operands (a commutative operation's operands and a memory's write ports in
// the order of a structural hash, so that the order they were built in does
// not matter), every register, memory and instance of one paired with one of
// the other, and every operation without results (a write port, anything
// else) reached; two generalized models also list the same values for their
// run-time inputs (`foldsim.runtime_inputs`). Memories are compared with their depth rounded up to a power of
// two: a design's memory of 6 rows addressed by 3 bits against 8 rows, the
// two rows past the depth being undefined in the design. That the design
// never addresses them is not checked: the pass warns of each such memory,
// and what it then establishes is conditional on it. Names of values are
// not compared; names of registers and memories are. The first differences
// are reported and the pass fails: no simulator is built from a model that
// has not passed at every value.
//
//===----------------------------------------------------------------------===//

#include "foldsim/Passes.h"
#include "circt/Dialect/Comb/CombOps.h"
#include "circt/Dialect/HW/HWOps.h"
#include "circt/Dialect/HW/HWTypes.h"
#include "circt/Dialect/SV/SVDialect.h"
#include "circt/Dialect/Seq/SeqOps.h"
#include "mlir/IR/ImplicitLocOpBuilder.h"
#include "mlir/Parser/Parser.h"
#include "mlir/Pass/Pass.h"
#include "mlir/IR/Dominance.h"
#include "mlir/Transforms/CSE.h"
#include "mlir/Transforms/GreedyPatternRewriteDriver.h"
#include "llvm/ADT/Hashing.h"
#include "llvm/ADT/MapVector.h"
#include "llvm/ADT/StringMap.h"
#include "llvm/Support/raw_ostream.h"

namespace foldsim {
#define GEN_PASS_DEF_NARROWWIDTHS
#define GEN_PASS_DEF_SAMEMODEL
#define GEN_PASS_DEF_FITPORTS
#include "foldsim/Passes.h.inc"
} // namespace foldsim

using namespace mlir;
using namespace circt;

namespace {

int bitsOf(Value v) {
  auto type = dyn_cast<IntegerType>(v.getType());
  return type && type.getWidth() ? int(type.getWidth()) : -1;
}

hw::HWModuleOp findModule(ModuleOp top, StringRef name) {
  for (auto module : top.getOps<hw::HWModuleOp>())
    if (module.getModuleName() == name)
      return module;
  return {};
}

/// A read of a memory of read latency 1 or more: its data is the row of an
/// address of a cycle before, so its address is next cycle's, as a
/// register's next value is.
bool registeredRead(Operation *op) {
  auto read = dyn_cast<seq::FirMemReadOp>(op);
  if (!read)
    return false;
  auto mem = read.getMemory().getDefiningOp<seq::FirMemOp>();
  return mem && mem.getReadLatency() > 0;
}

/// The module's operations, operands first; a register's, a memory's and a
/// registered read's operands are not followed (they are next cycle's).
SmallVector<Operation *> operandsFirst(Block *body) {
  SmallVector<Operation *> order;
  DenseSet<Operation *> done, open;
  for (auto &first : *body) {
    SmallVector<std::pair<Operation *, bool>> stack{{&first, false}};
    while (!stack.empty()) {
      auto [op, expanded] = stack.pop_back_val();
      if (expanded) {
        if (done.insert(op).second)
          order.push_back(op);
        continue;
      }
      if (done.count(op) || !open.insert(op).second)
        continue;
      stack.push_back({op, true});
      if (isa<seq::FirRegOp, seq::FirMemWriteOp>(op) || registeredRead(op))
        continue;
      for (auto operand : op->getOperands())
        if (auto *def = operand.getDefiningOp())
          if (!done.count(def))
            stack.push_back({def, false});
    }
  }
  return order;
}

//===----------------------------------------------------------------------===//
// foldsim-narrow-widths
//===----------------------------------------------------------------------===//

struct Narrower {
  Narrower(hw::HWModuleOp module)
      : module(module), body(module.getBodyBlock()),
        b(module.getLoc(), body->getTerminator()) {}
  hw::HWModuleOp module;
  Block *body;
  ImplicitLocOpBuilder b;
  SmallVector<Operation *> order;
  DenseMap<Value, unsigned> eff, dem;
  /// The low bits of a value that are zero in every cycle (a forward bound:
  /// constants, concats, shifts; nothing assumed of state).
  DenseMap<Value, unsigned> lowZeros;
  unsigned lowOf(Value v) const { return lowZeros.lookup(v); }
  /// The bits of a value that may be one in some cycle (the others are zero
  /// in every cycle): a constant's, a concat's and an extract's by position,
  /// an AND's where every operand's may, an OR's where any's may; of
  /// anything else, those from its low zeros up to its bound.
  DenseMap<Value, APInt> mayBits;
  APInt mayOf(Value v) const {
    auto it = mayBits.find(v);
    if (it != mayBits.end())
      return it->second;
    unsigned W = unsigned(std::max(bitsOf(v), 0));
    return APInt::getBitsSet(W, std::min(lowOf(v), W), std::min(W, std::max(lowOf(v), effOf(v))));
  }
  /// A memory's demanded data bits and the bits its addresses take.
  DenseMap<Operation *, unsigned> memBits, memAddress;
  /// A memory that starts at zero (`foldsim.cleared_bits`: cleared at every
  /// apply of a configuration) and whose every write is within those bits:
  /// its reads are too, by induction over the cycles as a register's value.
  DenseMap<Operation *, unsigned> cleared;
  /// A read of a memory of `cleared`: its bound.
  std::optional<unsigned> clearedRead(Operation *op) const {
    auto read = dyn_cast<seq::FirMemReadOp>(op);
    if (!read)
      return std::nullopt;
    auto it = cleared.find(read.getMemory().getDefiningOp());
    if (it == cleared.end())
      return std::nullopt;
    return it->second;
  }
  DenseMap<Value, Value> narrow;
  /// Each output's bound (eff), for foldsim-fit-ports.
  SmallVector<unsigned> outputEff;

  unsigned effOf(Value v) const {
    auto it = eff.find(v);
    return it == eff.end() ? unsigned(std::max(bitsOf(v), 0)) : it->second;
  }
  unsigned demOf(Value v) const { return dem.lookup(v); }
  /// The bits of v's replacement (0: not read).
  unsigned bits(Value v) const {
    unsigned d = demOf(v);
    return d ? std::max(1u, std::min(d, effOf(v))) : 0;
  }
  /// A value read whole: as many bits as it can have.
  unsigned whole(Value v) const { return std::max(1u, effOf(v)); }

  /// The elements an hw.array_get of bits may pick, where its array is put
  /// together here (hw.array_create): the pick is one of them in every
  /// cycle, whatever the index. (None for another array.)
  static std::optional<OperandRange> pickedFrom(Operation *op) {
    auto get = dyn_cast<hw::ArrayGetOp>(op);
    auto create = get ? get.getInput().getDefiningOp<hw::ArrayCreateOp>() : hw::ArrayCreateOp();
    if (!create || !create.getNumOperands() || !isa<IntegerType>(get.getType()))
      return std::nullopt;
    return create.getOperands();
  }
  void computeEff(Operation *op);
  void forward();
  void forwardRounds();
  /// (Registers that kept growing in forward(): their bound before.)
  llvm::MapVector<seq::FirRegOp, unsigned> widened;
  void tighten();
  bool raise(Value v, unsigned to) {
    if (bitsOf(v) < 0)
      return false;
    to = std::min(to, unsigned(bitsOf(v)));
    auto &d = dem[v];
    if (d >= to)
      return false;
    d = to;
    return true;
  }
  bool demand(Operation *op);
  void backward();

  Value constant(unsigned width, uint64_t value) {
    return hw::ConstantOp::create(b, APInt(width, value));
  }
  /// The low `width` bits of what `v` was, from its replacement (`width` at
  /// most its demand).
  Value fit(Value v, unsigned width) {
    Value n = narrow.lookup(v);
    assert(n && "an operand not rebuilt");
    unsigned have = unsigned(bitsOf(n));
    if (have == width)
      return n;
    if (have > width)
      return b.createOrFold<comb::ExtractOp>(b.getIntegerType(width), n, 0);
    return b.createOrFold<comb::ConcatOp>(constant(width - have, 0), n);
  }
  /// What `v` was, at its own bits (it was read whole).
  Value restore(Value v) { return bitsOf(v) < 0 ? narrow.lookup(v) : fit(v, unsigned(bitsOf(v))); }
  /// An OR (its low `n` bits) whose operands' bits that may be one do not
  /// meet, as the runs of bits of each side by side (a field and a constant
  /// that the canonicalizer put in one operand's concat are not one
  /// interval); null where two operands meet.
  Value orAsConcat(Operation *op, unsigned n) {
    SmallVector<APInt> may;
    APInt seen = APInt::getZero(n);
    for (auto operand : op->getOperands()) {
      may.push_back(mayOf(operand).trunc(n));
      if (seen.intersects(may.back()))
        return {};
      seen |= may.back();
    }
    // Each bit's owner (-1: zero), then the runs, from the top.
    SmallVector<Value> parts;
    auto owner = [&](unsigned bit) {
      for (unsigned i = 0; i < may.size(); ++i)
        if (may[i][bit])
          return int(i);
      return -1;
    };
    for (unsigned high = n; high > 0;) {
      int who = owner(high - 1);
      unsigned low = high - 1;
      while (low > 0 && owner(low - 1) == who)
        --low;
      // (A run of zeros between two runs of one operand is that operand's.)
      parts.push_back(who < 0 ? constant(high - low, 0)
                              : Value(b.createOrFold<comb::ExtractOp>(
                                    b.getIntegerType(high - low), fit(op->getOperand(who), high),
                                    low)));
      high = low;
    }
    return parts.size() == 1 ? parts[0] : Value(b.createOrFold<comb::ConcatOp>(parts));
  }
  void rebuild(Operation *op);
  /// Registered reads, made in the sweep, their address and enable after it.
  SmallVector<std::pair<seq::FirMemReadOp, seq::FirMemReadOp>> laterReads;
  void run();
};

void Narrower::computeEff(Operation *op) {
  if (op->getNumResults() != 1 || bitsOf(op->getResult(0)) < 0)
    return;
  Value r = op->getResult(0);
  unsigned W = unsigned(bitsOf(r)), e = W;
  auto of = [&](unsigned i) { return effOf(op->getOperand(i)); };
  if (auto c = dyn_cast<hw::ConstantOp>(op)) {
    e = c.getValue().getActiveBits();
  } else if (isa<comb::AndOp>(op)) {
    for (unsigned i = 0; i < op->getNumOperands(); ++i)
      e = std::min(e, of(i));
  } else if (isa<comb::OrOp, comb::XorOp>(op)) {
    e = 0;
    for (unsigned i = 0; i < op->getNumOperands(); ++i)
      e = std::max(e, of(i));
  } else if (isa<comb::AddOp>(op)) {
    e = 0;
    for (unsigned i = 0; i < op->getNumOperands(); ++i)
      e = std::max(e, of(i));
    e = std::min(W, e + llvm::Log2_32_Ceil(std::max(1u, op->getNumOperands())));
  } else if (isa<comb::MulOp>(op)) {
    e = 0;
    bool zero = false;
    for (unsigned i = 0; i < op->getNumOperands(); ++i) {
      zero |= !of(i);
      e += of(i);
    }
    e = zero ? 0 : std::min(W, e);
  } else if (isa<comb::MuxOp>(op)) {
    e = std::max(of(1), of(2));
  } else if (auto x = dyn_cast<comb::ExtractOp>(op)) {
    unsigned in = of(0), low = x.getLowBit();
    e = std::min(W, in > low ? in - low : 0);
  } else if (isa<comb::ConcatOp>(op)) {
    e = 0;
    unsigned at = 0;
    for (unsigned i = op->getNumOperands(); i-- > 0;) {
      if (of(i))
        e = at + of(i);
      at += unsigned(bitsOf(op->getOperand(i)));
    }
  } else if (isa<comb::ShrUOp, comb::DivUOp>(op)) {
    e = of(0);
  } else if (isa<comb::ModUOp>(op)) {
    e = std::min(of(0), of(1));
  } else if (isa<comb::ICmpOp, comb::ParityOp>(op)) {
    e = 1;
  } else if (auto elements = pickedFrom(op)) {
    // (An element picked by a run-time index from an array put together
    // here: as many bits as the widest element.)
    e = 0;
    for (auto element : *elements)
      e = std::max(e, effOf(element));
  } else if (isa<seq::FirRegOp>(op)) {
    return;
  } else if (auto bound = clearedRead(op)) {
    e = *bound;
  }
  eff[r] = std::min(e, W);
  unsigned z = 0;
  auto lowAt = [&](unsigned i) { return lowOf(op->getOperand(i)); };
  if (auto c = dyn_cast<hw::ConstantOp>(op)) {
    z = c.getValue().countr_zero();
  } else if (isa<comb::AndOp>(op)) {
    for (unsigned i = 0; i < op->getNumOperands(); ++i)
      z = std::max(z, lowAt(i));
  } else if (isa<comb::OrOp, comb::XorOp, comb::AddOp>(op)) {
    z = W;
    for (unsigned i = 0; i < op->getNumOperands(); ++i)
      z = std::min(z, lowAt(i));
  } else if (isa<comb::MuxOp>(op)) {
    z = std::min(lowAt(1), lowAt(2));
  } else if (auto x = dyn_cast<comb::ExtractOp>(op)) {
    z = lowAt(0) > x.getLowBit() ? lowAt(0) - x.getLowBit() : 0;
  } else if (isa<comb::ConcatOp>(op)) {
    for (unsigned i = op->getNumOperands(); i-- > 0;) {
      z += lowAt(i);
      if (lowAt(i) < unsigned(bitsOf(op->getOperand(i))))
        break;
    }
  } else if (isa<comb::ShlOp>(op)) {
    z = lowAt(0);
  } else if (auto elements = pickedFrom(op)) {
    z = W;
    for (auto element : *elements)
      z = std::min(z, lowOf(element));
  }
  lowZeros[r] = std::min(z, W);
  APInt may = APInt::getBitsSet(W, std::min(z, W), std::max(std::min(z, W), std::min(e, W)));
  if (auto c = dyn_cast<hw::ConstantOp>(op)) {
    may = c.getValue();
  } else if (isa<comb::AndOp>(op)) {
    for (auto operand : op->getOperands())
      may &= mayOf(operand);
  } else if (isa<comb::OrOp, comb::XorOp>(op)) {
    APInt any = APInt::getZero(W);
    for (auto operand : op->getOperands())
      any |= mayOf(operand);
    may &= any;
  } else if (isa<comb::MuxOp>(op)) {
    may &= mayOf(op->getOperand(1)) | mayOf(op->getOperand(2));
  } else if (auto x = dyn_cast<comb::ExtractOp>(op)) {
    may &= mayOf(op->getOperand(0)).extractBits(W, x.getLowBit());
  } else if (isa<comb::ConcatOp>(op)) {
    APInt parts = APInt::getZero(W);
    unsigned at = 0;
    for (unsigned i = op->getNumOperands(); i-- > 0;) {
      unsigned w = unsigned(std::max(bitsOf(op->getOperand(i)), 0));
      if (w)
        parts.insertBits(mayOf(op->getOperand(i)), at);
      at += w;
    }
    may &= parts;
  } else if (auto elements = pickedFrom(op)) {
    APInt any = APInt::getZero(W);
    for (auto element : *elements)
      any |= mayOf(element);
    may &= any;
  }
  mayBits[r] = may;
}

void Narrower::forward() {
  // (A memory of `foldsim.cleared_bits` is taken to hold its bits; where a
  // write is found not to be within them, the memory is dropped from
  // `cleared` and the rounds start again: what it holds is then its width.)
  cleared.clear();
  for (auto *op : order)
    if (auto mem = dyn_cast<seq::FirMemOp>(op))
      if (auto bits = mem->getAttrOfType<IntegerAttr>("foldsim.cleared_bits"))
        cleared[op] = unsigned(bits.getInt());
  for (;;) {
    forwardRounds();
    SmallVector<Operation *> wrong;
    for (auto [mem, bound] : cleared)
      for (auto *user : mem->getUsers())
        if (auto write = dyn_cast<seq::FirMemWriteOp>(user))
          if (effOf(write.getData()) > bound)
            wrong.push_back(mem);
    if (wrong.empty())
      return;
    for (auto *mem : wrong)
      cleared.erase(mem);
    eff.clear();
    lowZeros.clear();
    mayBits.clear();
    widened.clear();
  }
}

void Narrower::forwardRounds() {
  SmallVector<seq::FirRegOp> regs;
  for (auto *op : order)
    if (auto reg = dyn_cast<seq::FirRegOp>(op))
      if (bitsOf(reg) >= 0) {
        regs.push_back(reg);
        eff[reg] = reg.getPresetAttr() ? reg.getPresetAttr().getValue().getActiveBits() : 0;
      }
  // (Each register's growths: a register a deep pipeline of registers
  // reaches only after as many rounds, which is not growing.)
  DenseMap<Operation *, unsigned> grew;
  for (unsigned round = 0;; ++round) {
    for (auto *op : order)
      computeEff(op);
    bool changed = false;
    for (auto reg : regs) {
      unsigned e = effOf(reg.getNext());
      if (reg.getReset())
        e = std::max(e, effOf(reg.getResetValue()));
      if (e > eff[reg]) {
        // (A register that keeps growing -- grown in more than 4 rounds, or
        // still growing after 64: its full width, which always holds; then
        // the least bound that holds by induction, below.)
        bool keeps = ++grew[reg] > 4 || round >= 64;
        if (keeps)
          widened.try_emplace(reg, eff[reg]);
        eff[reg] = keeps ? unsigned(bitsOf(reg)) : e;
        changed = true;
      }
    }
    if (!changed)
      break;
  }
  tighten();
}

/// The registers widened to their full width (a count that grows a bit a
/// round: a counter of k bits kept in a register of more bits, the largest
/// value's) each given the least bound that holds by induction, found by
/// bisection: with every such register at its bound, each one's next value
/// (and reset value) within it. A bound that holds so holds in every cycle
/// from a start within it (zero, or a preset within it), as the rounds
/// above assume of every register.
void Narrower::tighten() {
  if (widened.empty())
    return;
  struct Range {
    seq::FirRegOp reg;
    unsigned lo, hi; // the bound in (lo, hi]; hi holds
  };
  SmallVector<Range> ranges;
  for (auto &[reg, last] : widened)
    ranges.push_back({reg, last, unsigned(bitsOf(reg))});
  auto holds = [&](seq::FirRegOp reg) {
    unsigned e = effOf(reg.getNext());
    if (reg.getReset())
      e = std::max(e, effOf(reg.getResetValue()));
    return e <= eff[reg];
  };
  // (Each step tries the middle of every range at once: where the next value
  // stays within it, the range's top comes down, else its bottom goes up.
  // The tops together are then checked again: a register whose top does
  // not hold with the others' goes back to its full width.)
  for (unsigned step = 0; step < 16; ++step) {
    bool open = false;
    for (auto &r : ranges) {
      eff[r.reg] = r.lo + 1 < r.hi ? (r.lo + r.hi) / 2 : r.hi;
      open |= r.lo + 1 < r.hi;
    }
    if (!open)
      break;
    for (auto *op : order)
      computeEff(op);
    for (auto &r : ranges)
      if (r.lo + 1 < r.hi) {
        if (holds(r.reg))
          r.hi = eff[r.reg];
        else
          r.lo = eff[r.reg];
      }
  }
  // (A top that does not hold with the others' -- a word of fields put
  // together from registers whose own ranges were still open when its
  // middle was tried -- is raised to what its next value takes with the
  // others at their tops, a few rounds; then to its full width.)
  auto needs = [&](seq::FirRegOp reg) {
    unsigned e = effOf(reg.getNext());
    if (reg.getReset())
      e = std::max(e, effOf(reg.getResetValue()));
    return std::min(e, unsigned(bitsOf(reg)));
  };
  unsigned round = 0;
  for (bool again = true; again; ++round) {
    for (auto &r : ranges)
      eff[r.reg] = r.hi;
    for (auto *op : order)
      computeEff(op);
    again = false;
    for (auto &r : ranges)
      if (!holds(r.reg)) {
        r.hi = round < 8 ? needs(r.reg) : unsigned(bitsOf(r.reg));
        again = true;
      }
  }
}

/// The bits of the word that one bit of a memory's write mask covers, where
/// the mask has several bits that cover the word evenly (a word of lanes
/// written by lane: narrowed by whole lanes); 0 for another memory.
static unsigned laneBits(seq::FirMemType type) {
  auto mask = type.getMaskWidth();
  return mask && *mask > 1 && type.getWidth() % *mask == 0 ? type.getWidth() / *mask : 0;
}
/// The bits of a memory of lanes that holds `bits` bits: whole lanes.
static unsigned wholeLanes(seq::FirMemType type, unsigned bits) {
  unsigned each = laneBits(type);
  return std::min<unsigned>(type.getWidth(), (std::max(1u, bits) + each - 1) / each * each);
}

/// Raises the demands of `op`'s operands from its own; whether any rose.
bool Narrower::demand(Operation *op) {
  bool rose = false;
  auto all = [&]() {
    for (auto operand : op->getOperands())
      rose |= raise(operand, ~0u);
  };
  if (op->getNumResults() != 1 || bitsOf(op->getResult(0)) < 0) {
    if (auto write = dyn_cast<seq::FirMemWriteOp>(op)) {
      auto *mem = write.getMemory().getDefiningOp();
      auto type = cast<seq::FirMemType>(write.getMemory().getType());
      bool lanes = type.getMaskWidth() && *type.getMaskWidth() != 1;
      unsigned each = laneBits(type);
      rose |= raise(write.getAddress(), ~0u);
      if (write.getEnable())
        rose |= raise(write.getEnable(), 1);
      if (write.getMask())
        rose |= raise(write.getMask(), each ? wholeLanes(type, memBits.lookup(mem)) / each : ~0u);
      // (A memory nothing reads keeps one bit, as run() makes it: its
      // writes' data that bit.)
      rose |= raise(write.getData(), each ? wholeLanes(type, memBits.lookup(mem))
                                          : lanes ? ~0u : std::max(1u, memBits.lookup(mem)));
      return rose;
    }
    all();
    return rose;
  }
  Value r = op->getResult(0);
  unsigned n = bits(r);
  if (auto reg = dyn_cast<seq::FirRegOp>(op)) {
    rose |= raise(reg.getNext(), n);
    if (reg.getReset()) {
      rose |= raise(reg.getReset(), n ? 1 : 0);
      rose |= raise(reg.getResetValue(), n);
    }
    return rose;
  }
  if (auto read = dyn_cast<seq::FirMemReadOp>(op)) {
    auto *mem = read.getMemory().getDefiningOp();
    auto type = cast<seq::FirMemType>(read.getMemory().getType());
    bool lanes = type.getMaskWidth() && *type.getMaskWidth() != 1;
    unsigned want = laneBits(type) ? demOf(r) : lanes ? type.getWidth() : demOf(r);
    // (A memory that holds no more than its bound: the bound's rows' bits.)
    if (auto bound = clearedRead(op))
      want = std::min(want, std::max(1u, *bound));
    if (want > memBits.lookup(mem)) {
      memBits[mem] = want;
      rose = true;
    }
    if (n) {
      rose |= raise(read.getAddress(), ~0u);
      if (read.getEnable())
        rose |= raise(read.getEnable(), 1);
    }
    return rose;
  }
  if (!n)
    return false;
  if (isa<comb::AndOp, comb::OrOp, comb::XorOp, comb::AddOp, comb::SubOp, comb::MulOp>(op)) {
    for (auto operand : op->getOperands())
      rose |= raise(operand, n);
  } else if (isa<comb::MuxOp>(op)) {
    rose |= raise(op->getOperand(0), 1);
    rose |= raise(op->getOperand(1), n);
    rose |= raise(op->getOperand(2), n);
  } else if (auto x = dyn_cast<comb::ExtractOp>(op)) {
    rose |= raise(op->getOperand(0), x.getLowBit() + n);
  } else if (isa<comb::ConcatOp>(op)) {
    unsigned at = 0;
    for (unsigned i = op->getNumOperands(); i-- > 0;) {
      if (at < n)
        rose |= raise(op->getOperand(i), n - at);
      at += unsigned(std::max(bitsOf(op->getOperand(i)), 0));
    }
  } else if (isa<comb::ShlOp>(op)) {
    rose |= raise(op->getOperand(1), ~0u);
    rose |= raise(op->getOperand(0), std::max(n, whole(op->getOperand(1))));
  } else {
    all();
  }
  return rose;
}

void Narrower::backward() {
  for (auto operand : body->getTerminator()->getOperands())
    raise(operand, ~0u);
  for (bool rose = true; rose;) {
    rose = false;
    for (auto *op : llvm::reverse(order))
      rose |= demand(op);
  }
}

void Narrower::rebuild(Operation *op) {
  // State is made before the sweep, written after it.
  if (isa<seq::FirRegOp, seq::FirMemOp, seq::FirMemWriteOp>(op))
    return;
  auto keepHint = [&](Value made) {
    if (auto *fresh = made.getDefiningOp())
      if (auto name = op->getAttr("sv.namehint"))
        if (fresh->getName() == op->getName())
          fresh->setAttr("sv.namehint", name);
    return made;
  };
  if (auto read = dyn_cast<seq::FirMemReadOp>(op)) {
    Value r = read.getResult();
    unsigned n = bits(r);
    if (!n)
      return;
    Value mem = narrow.lookup(read.getMemory());
    auto type = cast<seq::FirMemType>(mem.getType());
    unsigned aw = std::max(1u, llvm::Log2_64_Ceil(type.getDepth()));
    // (A registered read: its address and enable, next cycle's, after the
    // sweep, as a register's next value.)
    bool later = registeredRead(op);
    auto made = seq::FirMemReadOp::create(
        b, mem, later ? constant(aw, 0) : fit(read.getAddress(), aw), narrow.lookup(read.getClk()),
        read.getEnable() ? (later ? constant(1, 0) : fit(read.getEnable(), 1)) : Value());
    if (later)
      laterReads.push_back({read, made});
    Value data = made;
    narrow[r] = n == type.getWidth()
                    ? data
                    : Value(b.createOrFold<comb::ExtractOp>(b.getIntegerType(n), data, 0));
    return;
  }
  // Anything else: as it was, its operands at their own bits.
  auto asItWas = [&]() {
    auto *clone = b.clone(*op);
    for (unsigned i = 0; i < op->getNumOperands(); ++i)
      clone->setOperand(i, restore(op->getOperand(i)));
    for (unsigned k = 0; k < op->getNumResults(); ++k) {
      Value made = clone->getResult(k);
      unsigned want = bits(op->getResult(k));
      if (bitsOf(made) >= 0 && want && want < unsigned(bitsOf(made)))
        made = b.createOrFold<comb::ExtractOp>(b.getIntegerType(want), made, 0);
      narrow[op->getResult(k)] = made;
    }
  };
  bool known = op->getNumResults() == 1 && bitsOf(op->getResult(0)) >= 0;
  // A result that is not a number of bits -- a struct or an array a mux
  // selects, or a value of no bits (the index of a one-element array) -- is
  // made as it was: what reads it reads it whole.
  if (!known)
    return asItWas();
  unsigned n = bits(op->getResult(0));
  if (!n && !isa<hw::InstanceOp>(op))
    return;
  Value r = op->getResult(0);
  auto low = [&](unsigned i) { return fit(op->getOperand(i), n); };
  auto lowAll = [&]() {
    SmallVector<Value> operands;
    for (unsigned i = 0; i < op->getNumOperands(); ++i)
      operands.push_back(low(i));
    return operands;
  };
  if (auto c = dyn_cast<hw::ConstantOp>(op)) {
    narrow[r] = hw::ConstantOp::create(b, c.getValue().trunc(n));
  } else if (auto x = dyn_cast<comb::AndOp>(op)) {
    narrow[r] = keepHint(comb::AndOp::create(b, lowAll(), x.getTwoState()));
  } else if (auto x = dyn_cast<comb::OrOp>(op)) {
    // Fields that do not meet (each operand's bits from its low zeros up to
    // its bound, apart from the others'): side by side, a concat.
    SmallVector<std::tuple<unsigned, unsigned, Value>> fields;
    for (auto operand : op->getOperands()) {
      unsigned high = std::min(effOf(operand), n), lowBit = lowOf(operand);
      if (high > lowBit)
        fields.push_back({lowBit, high, operand});
    }
    llvm::sort(fields, [](auto &f, auto &g) { return std::get<0>(f) < std::get<0>(g); });
    bool apart = fields.size() >= 2;
    for (unsigned i = 1; apart && i < fields.size(); ++i)
      apart = std::get<1>(fields[i - 1]) <= std::get<0>(fields[i]);
    if (apart) {
      SmallVector<Value> parts;
      unsigned at = n;
      for (auto &[lowBit, high, operand] : llvm::reverse(fields)) {
        if (at > high)
          parts.push_back(constant(at - high, 0));
        parts.push_back(b.createOrFold<comb::ExtractOp>(b.getIntegerType(high - lowBit),
                                                        fit(operand, high), lowBit));
        at = lowBit;
      }
      if (at)
        parts.push_back(constant(at, 0));
      narrow[r] = b.createOrFold<comb::ConcatOp>(parts);
    } else if (Value sideBySide = orAsConcat(op, n)) {
      narrow[r] = sideBySide;
    } else {
      narrow[r] = keepHint(comb::OrOp::create(b, lowAll(), x.getTwoState()));
    }
  } else if (auto x = dyn_cast<comb::XorOp>(op)) {
    narrow[r] = keepHint(comb::XorOp::create(b, lowAll(), x.getTwoState()));
  } else if (auto x = dyn_cast<comb::AddOp>(op)) {
    narrow[r] = keepHint(comb::AddOp::create(b, lowAll(), x.getTwoState()));
  } else if (auto x = dyn_cast<comb::MulOp>(op)) {
    narrow[r] = keepHint(comb::MulOp::create(b, lowAll(), x.getTwoState()));
  } else if (auto x = dyn_cast<comb::SubOp>(op)) {
    // All ones less x: x with its bits inverted.
    auto ones = op->getOperand(0).getDefiningOp<hw::ConstantOp>();
    if (ones && ones.getValue().isAllOnes())
      narrow[r] = keepHint(comb::XorOp::create(b, low(1), low(0), x.getTwoState()));
    else
      narrow[r] = keepHint(comb::SubOp::create(b, low(0), low(1), x.getTwoState()));
  } else if (auto x = dyn_cast<comb::MuxOp>(op)) {
    narrow[r] = keepHint(
        comb::MuxOp::create(b, fit(op->getOperand(0), 1), low(1), low(2), x.getTwoState()));
  } else if (auto x = dyn_cast<comb::ExtractOp>(op)) {
    Value from = narrow.lookup(op->getOperand(0));
    unsigned have = unsigned(bitsOf(from)), lowBit = x.getLowBit();
    if (have <= lowBit) {
      narrow[r] = constant(n, 0);
    } else {
      unsigned take = std::min(n, have - lowBit);
      Value field =
          keepHint(b.createOrFold<comb::ExtractOp>(b.getIntegerType(take), from, lowBit));
      narrow[r] = take == n ? field
                            : Value(b.createOrFold<comb::ConcatOp>(constant(n - take, 0), field));
    }
  } else if (isa<comb::ConcatOp>(op)) {
    SmallVector<Value> parts;
    unsigned at = 0;
    for (unsigned i = op->getNumOperands(); i-- > 0 && at < n;) {
      unsigned w = unsigned(bitsOf(op->getOperand(i)));
      parts.push_back(fit(op->getOperand(i), std::min(w, n - at)));
      at += w;
    }
    std::reverse(parts.begin(), parts.end());
    narrow[r] = parts.size() == 1 ? parts[0] : keepHint(b.createOrFold<comb::ConcatOp>(parts));
  } else if (auto x = dyn_cast<comb::ShlOp>(op)) {
    unsigned m = std::min(unsigned(bitsOf(r)), std::max(n, whole(op->getOperand(1))));
    Value made = keepHint(comb::ShlOp::create(b, fit(op->getOperand(0), m),
                                              fit(op->getOperand(1), m), x.getTwoState()));
    narrow[r] = m == n ? made : Value(b.createOrFold<comb::ExtractOp>(b.getIntegerType(n), made, 0));
  } else if (isa<comb::ShrUOp, comb::DivUOp, comb::ModUOp>(op) ||
             (isa<comb::ICmpOp>(op) &&
              !comb::ICmpOp::isPredicateSigned(cast<comb::ICmpOp>(op).getPredicate()))) {
    // Operands read whole, as numbers: at the bits the wider of them takes.
    unsigned m = std::max(whole(op->getOperand(0)), whole(op->getOperand(1)));
    if (!isa<comb::ICmpOp>(op))
      m = std::min(unsigned(bitsOf(r)), std::max(m, n));
    Value a = fit(op->getOperand(0), m), c = fit(op->getOperand(1), m), made;
    if (auto x = dyn_cast<comb::ICmpOp>(op))
      made = comb::ICmpOp::create(b, x.getPredicate(), a, c, x.getTwoState());
    else if (auto x = dyn_cast<comb::ShrUOp>(op))
      made = comb::ShrUOp::create(b, a, c, x.getTwoState());
    else if (auto pow2 = [&]() -> std::optional<APInt> {
               // (By a constant power of two: a shift, a mask -- the form
               // foldsim-generalize-sizes gives a divisor that is a power
               // of two at every value.)
               auto k = c.getDefiningOp<hw::ConstantOp>();
               if (k && k.getValue().isPowerOf2())
                 return k.getValue();
               return std::nullopt;
             }())
      made = isa<comb::DivUOp>(op)
                 ? comb::ShrUOp::create(b, a, constant(m, pow2->logBase2()), false).getResult()
                 : Value(b.createOrFold<comb::AndOp>(
                       a, hw::ConstantOp::create(b, *pow2 - 1).getResult(), false));
    else if (auto x = dyn_cast<comb::DivUOp>(op))
      made = comb::DivUOp::create(b, a, c, x.getTwoState());
    else
      made = comb::ModUOp::create(b, a, c, cast<comb::ModUOp>(op).getTwoState());
    keepHint(made);
    unsigned have = unsigned(bitsOf(made));
    narrow[r] = have == n   ? made
                : have > n ? Value(b.createOrFold<comb::ExtractOp>(b.getIntegerType(n), made, 0))
                           : Value(b.createOrFold<comb::ConcatOp>(constant(n - have, 0), made));
  } else {
    asItWas();
  }
}

void Narrower::run() {
  order = operandsFirst(body);
  llvm::erase(order, body->getTerminator());
  forward();
  for (auto operand : body->getTerminator()->getOperands())
    outputEff.push_back(effOf(operand));
  backward();
  // The inputs, then the state (its operands after the sweep).
  for (auto arg : body->getArguments()) {
    unsigned n = bits(arg);
    narrow[arg] = bitsOf(arg) < 0 || !n || n == unsigned(bitsOf(arg))
                      ? Value(arg)
                      : Value(comb::ExtractOp::create(b, arg, 0, n));
  }
  SmallVector<std::pair<seq::FirRegOp, Operation *>> regs;
  for (auto *op : order) {
    if (auto reg = dyn_cast<seq::FirRegOp>(op)) {
      unsigned n = bits(reg);
      if (bitsOf(reg) < 0) {
        auto *clone = b.clone(*op);
        narrow[reg] = clone->getResult(0);
        regs.push_back({reg, clone});
        continue;
      }
      if (!n)
        continue;
      Value zero = constant(n, 0);
      auto preset = reg.getPresetAttr()
                        ? b.getIntegerAttr(zero.getType(), reg.getPresetAttr().getValue().trunc(n))
                        : IntegerAttr();
      Value made;
      if (reg.getReset())
        made = seq::FirRegOp::create(b, zero, reg.getClk(), reg.getNameAttr(), reg.getReset(),
                                     zero, reg.getInnerSymAttr(), reg.getIsAsync(), preset);
      else if (preset)
        made = seq::FirRegOp::create(b, zero, reg.getClk(), reg.getNameAttr(),
                                     reg.getInnerSymAttr(), preset);
      else
        made = seq::FirRegOp::create(b, zero, reg.getClk(), reg.getNameAttr());
      narrow[reg] = made;
      regs.push_back({reg, made.getDefiningOp()});
    } else if (auto mem = dyn_cast<seq::FirMemOp>(op)) {
      auto type = mem.getType();
      bool lanes = type.getMaskWidth() && *type.getMaskWidth() != 1;
      unsigned address = 0;
      for (auto *user : op->getUsers()) {
        if (auto read = dyn_cast<seq::FirMemReadOp>(user))
          address = std::max(address, bits(read.getResult()) ? whole(read.getAddress()) : 0);
        else if (auto write = dyn_cast<seq::FirMemWriteOp>(user))
          address = std::max(address, whole(write.getAddress()));
        else
          address = 64;
      }
      uint64_t depth = address >= 63 ? type.getDepth()
                                     : std::min<uint64_t>(type.getDepth(), uint64_t(1) << address);
      unsigned each = laneBits(type);
      unsigned width = each ? wholeLanes(type, memBits.lookup(op))
                            : lanes ? type.getWidth() : std::max(1u, memBits.lookup(op));
      auto narrowType = seq::FirMemType::get(
          b.getContext(), depth, width,
          each ? std::optional<uint32_t>(width / each) : type.getMaskWidth());
      Value made = type == narrowType
                       ? Value(b.clone(*op)->getResult(0))
                       : Value(seq::FirMemOp::create(
                             b, narrowType, mem.getReadLatency(), mem.getWriteLatency(),
                             mem.getRuw(), mem.getWuw(), mem.getNameAttr(), mem.getInnerSymAttr(),
                             seq::FirMemInitAttr(), mem.getPrefixAttr(), mem.getOutputFileAttr()));
      // (Its hints, such as sv.attributes, kept: the models compare them.)
      made.getDefiningOp()->setDiscardableAttrs(op->getDiscardableAttrDictionary());
      narrow[mem.getResult()] = made;
    }
  }
  for (auto *op : order)
    rebuild(op);
  for (auto [reg, made] : regs) {
    bool whole = bitsOf(reg) < 0;
    unsigned n = whole ? 0 : unsigned(bitsOf(made->getResult(0)));
    made->setOperand(0, whole ? narrow.lookup(reg.getNext()) : fit(reg.getNext(), n));
    made->setOperand(1, narrow.lookup(reg.getClk()));
    if (reg.getReset()) {
      made->setOperand(2, fit(reg.getReset(), 1));
      made->setOperand(3, whole ? narrow.lookup(reg.getResetValue()) : fit(reg.getResetValue(), n));
    }
  }
  for (auto [read, made] : laterReads) {
    auto type = cast<seq::FirMemType>(made.getMemory().getType());
    made.getAddressMutable().assign(
        fit(read.getAddress(), std::max(1u, llvm::Log2_64_Ceil(type.getDepth()))));
    if (read.getEnable())
      made.getEnableMutable().assign(fit(read.getEnable(), 1));
  }
  for (auto *op : order)
    if (auto write = dyn_cast<seq::FirMemWriteOp>(op)) {
      Value mem = narrow.lookup(write.getMemory());
      auto type = cast<seq::FirMemType>(mem.getType());
      unsigned aw = std::max(1u, llvm::Log2_64_Ceil(type.getDepth()));
      seq::FirMemWriteOp::create(b, mem, fit(write.getAddress(), aw),
                                 narrow.lookup(write.getClk()),
                                 write.getEnable() ? fit(write.getEnable(), 1) : Value(),
                                 fit(write.getData(), type.getWidth()),
                                 !write.getMask()               ? Value()
                                 : type.getMaskWidth() != cast<seq::FirMemType>(write.getMemory().getType())
                                                              .getMaskWidth()
                                     ? fit(write.getMask(), *type.getMaskWidth())
                                     : restore(write.getMask()));
    }
  auto *output = body->getTerminator();
  for (unsigned o = 0; o < output->getNumOperands(); ++o)
    output->setOperand(o, restore(output->getOperand(o)));
  for (auto *op : order)
    op->dropAllReferences();
  for (auto *op : order)
    op->erase();
}

//===----------------------------------------------------------------------===//
// foldsim-narrow-widths: registers without the bits that are zero in every cycle
//===----------------------------------------------------------------------===//

/// A register's bits that are zero in every cycle from the state the
/// simulator starts in, between bits that may be one, taken out of it: the
/// register keeps the others side by side, and its readers read zeros at the
/// bits taken out. foldsim-generalize-sizes `layout` keeps a word whose
/// fields move with the parameter spread, each field at one place of the
/// model's word at every value (element i of N whose bits follow N, a header
/// above N lanes), so at a smaller value the bits between the fields are
/// zero; the design's register holds the fields side by side. The same of a
/// memory whose rows are kept spread: it starts at zero
/// (`foldsim.cleared_bits`: cleared at every apply) and the generalization
/// names the bits its fields are at the value (`foldsim.spread_bits`); that
/// no write sets another bit, the rows read within those, is shown here (an
/// induction over the cycles), and the others are then taken out. Only
/// those: a bit of the design's that is zero as long as the memory starts
/// at zero stays, as the design's memory, which starts at anything, has it.
/// Rests on
/// nothing the generalization claims: the bits that may be one are found
/// here, a least fixed point from the start state (registers at 0 or their
/// preset), as eff is.
struct Gaps {
  explicit Gaps(hw::HWModuleOp module) : module(module), body(module.getBodyBlock()) {}
  hw::HWModuleOp module;
  Block *body;
  DenseMap<Value, APInt> may;
  /// The memories that start at zero, by what their rows may hold.
  llvm::MapVector<Operation *, APInt> rows;
  SmallVector<seq::FirRegOp> regs;

  APInt mayOf(Value v) {
    auto it = may.find(v);
    if (it != may.end())
      return it->second;
    return APInt::getAllOnes(unsigned(std::max(bitsOf(v), 1)));
  }
  void transfer(Operation *op) {
    if (op->getNumResults() != 1 || bitsOf(op->getResult(0)) <= 0 || isa<seq::FirRegOp>(op))
      return;
    Value r = op->getResult(0);
    unsigned W = unsigned(bitsOf(r));
    auto of = [&](unsigned i) { return mayOf(op->getOperand(i)); };
    // (The bits from the low zeros all operands share up to the highest
    // that may be one: what a sum or a product can set.)
    auto upTo = [&](unsigned high, unsigned low) {
      high = std::min(high, W);
      return low >= high ? APInt::getZero(W) : APInt::getBitsSet(W, low, high);
    };
    APInt m = APInt::getAllOnes(W);
    if (auto c = dyn_cast<hw::ConstantOp>(op)) {
      m = c.getValue();
    } else if (isa<comb::AndOp>(op)) {
      for (unsigned i = 0; i < op->getNumOperands(); ++i)
        m &= of(i);
    } else if (isa<comb::OrOp, comb::XorOp>(op)) {
      m = APInt::getZero(W);
      for (unsigned i = 0; i < op->getNumOperands(); ++i)
        m |= of(i);
    } else if (isa<comb::MuxOp>(op)) {
      m = of(1) | of(2);
    } else if (auto x = dyn_cast<comb::ExtractOp>(op)) {
      m = of(0).extractBits(W, x.getLowBit());
    } else if (isa<comb::ConcatOp>(op)) {
      unsigned at = 0;
      for (unsigned i = op->getNumOperands(); i-- > 0;) {
        unsigned w = unsigned(std::max(bitsOf(op->getOperand(i)), 0));
        if (w)
          m.insertBits(of(i), at);
        at += w;
      }
    } else if (isa<comb::ReplicateOp>(op)) {
      if (of(0).isZero())
        m = APInt::getZero(W);
    } else if (isa<comb::ShlOp, comb::ShrUOp>(op)) {
      if (auto k = op->getOperand(1).getDefiningOp<hw::ConstantOp>()) {
        uint64_t n = k.getValue().getLimitedValue(W);
        m = isa<comb::ShlOp>(op) ? of(0).shl(unsigned(n)) : of(0).lshr(unsigned(n));
      }
    } else if (isa<comb::AddOp>(op)) {
      unsigned high = 0, low = W;
      for (unsigned i = 0; i < op->getNumOperands(); ++i) {
        high = std::max(high, of(i).getActiveBits());
        low = std::min(low, of(i).countr_zero());
      }
      m = upTo(high + llvm::Log2_32_Ceil(std::max(1u, op->getNumOperands())), low);
    } else if (isa<comb::MulOp>(op)) {
      unsigned high = 0, low = 0;
      for (unsigned i = 0; i < op->getNumOperands(); ++i) {
        high += of(i).getActiveBits();
        low += of(i).countr_zero();
      }
      m = upTo(high, low);
    } else if (auto read = dyn_cast<seq::FirMemReadOp>(op)) {
      if (auto it = rows.find(read.getMemory().getDefiningOp()); it != rows.end())
        m = it->second;
    } else if (auto get = dyn_cast<hw::ArrayGetOp>(op)) {
      if (auto create = get.getInput().getDefiningOp<hw::ArrayCreateOp>();
          create && create.getNumOperands()) {
        m = APInt::getZero(W);
        for (auto element : create.getOperands())
          m |= mayOf(element);
      }
    }
    may[r] = m;
  }
  /// Takes the zero bits out of each register that has some between bits
  /// that may be one; whether any was.
  /// The bits each value may have (`may`, `rows`), found alone: nothing is
  /// rewritten, and the memories keep the bits they name (`consume` unset).
  /// For fit-ports: an output read by wiring out of a word of fields has
  /// zeros above its bits at the value by the state's gaps only.
  bool analyze(bool consume, SmallVectorImpl<Operation *> &order) {
    order = operandsFirst(body);
    for (auto *op : order)
      if (auto reg = dyn_cast<seq::FirRegOp>(op))
        if (bitsOf(reg) > 0) {
          regs.push_back(reg);
          unsigned W = unsigned(bitsOf(reg));
          may[reg] = reg.getPresetAttr() ? reg.getPresetAttr().getValue() : APInt::getZero(W);
        }
    for (auto *op : order)
      if (auto mem = dyn_cast<seq::FirMemOp>(op)) {
        auto used = mem->getAttrOfType<IntegerAttr>("foldsim.spread_bits");
        if (consume)
          mem->removeAttr("foldsim.spread_bits");
        auto cleared = mem->getAttrOfType<IntegerAttr>("foldsim.cleared_bits");
        if (!cleared || mem.getType().getWidth() == 0 ||
            mem.getType().getMaskWidth().value_or(1) != 1 ||
            !llvm::all_of(mem->getUsers(), [](Operation *user) {
              return isa<seq::FirMemReadOp, seq::FirMemWriteOp>(user);
            }))
          continue;
        // (A cleared memory whose rows are low-packed: its bits at the value
        // are the hypothesis, as eff has it. Without it a register's bit
        // between two fields that passes through such a memory and back --
        // memory, register, memory -- is not shown zero, and the memory
        // keeps the bits of the widest value.)
        unsigned W = unsigned(mem.getType().getWidth());
        rows[op] = used ? used.getValue().zextOrTrunc(W)
                        : APInt::getLowBitsSet(W, unsigned(std::min<uint64_t>(cleared.getInt(), W)));
      }
    if (regs.empty() && rows.empty())
      return false;
    // (The least fixed point: a register's bits are those its start, its
    // next value and its reset value may have. A register still growing
    // after many rounds: all its bits, which always holds.)
    for (unsigned round = 0;; ++round) {
      for (auto *op : order)
        transfer(op);
      bool changed = false;
      for (auto reg : regs) {
        APInt m = may[reg] | mayOf(reg.getNext());
        if (reg.getReset())
          m |= mayOf(reg.getResetValue());
        if (round >= 256 && m != may[reg])
          m = APInt::getAllOnes(m.getBitWidth());
        if (m != may[reg]) {
          may[reg] = m;
          changed = true;
        }
      }
      if (changed)
        continue;
      // (The rows' bits, as named: where a write may set another, nothing is
      // known of the memory, and the rounds go on with that.)
      for (auto &[mem, held] : rows) {
        if (held.isAllOnes())
          continue;
        for (auto *user : mem->getUsers())
          if (auto write = dyn_cast<seq::FirMemWriteOp>(user))
            if (!mayOf(write.getData()).isSubsetOf(held)) {
              held = APInt::getAllOnes(held.getBitWidth());
              changed = true;
            }
      }
      if (!changed)
        break;
    }
    return true;
  }
  bool run() {
    SmallVector<Operation *> order;
    if (!analyze(true, order))
      return false;
    bool any = false;
    // The runs of bits kept and of bits taken out, from the low end; the
    // bits kept of a value side by side, and a value of them spread again.
    using Runs = SmallVector<std::tuple<unsigned, unsigned, bool>>;
    auto runsOf = [](const APInt &kept) {
      Runs runs;
      for (unsigned low = 0, W = kept.getBitWidth(); low < W;) {
        bool k = kept[low];
        unsigned high = low + 1;
        while (high < W && kept[high] == k)
          ++high;
        runs.push_back({low, high, k});
        low = high;
      }
      return runs;
    };
    auto gathered = [](OpBuilder &b, Location loc, const Runs &runs, Value v) -> Value {
      SmallVector<Value> parts;
      for (auto &[low, high, k] : llvm::reverse(runs))
        if (k)
          parts.push_back(b.createOrFold<comb::ExtractOp>(loc, b.getIntegerType(high - low), v, low));
      return parts.size() == 1 ? parts[0] : b.createOrFold<comb::ConcatOp>(loc, parts);
    };
    auto spreadOut = [](OpBuilder &b, Location loc, const Runs &runs, Value v, unsigned n) -> Value {
      SmallVector<Value> parts;
      unsigned at = n;
      for (auto &[low, high, k] : llvm::reverse(runs)) {
        if (k) {
          at -= high - low;
          parts.push_back(b.createOrFold<comb::ExtractOp>(loc, b.getIntegerType(high - low), v, at));
        } else {
          parts.push_back(hw::ConstantOp::create(b, loc, APInt::getZero(high - low)));
        }
      }
      return parts.size() == 1 ? parts[0] : b.createOrFold<comb::ConcatOp>(loc, parts);
    };
    // A mux or a bitwise operation whose result has such bits: the operation
    // on its operands' other bits, side by side, the result spread again --
    // so that what lies between a register's read (spread) and its next
    // value (gathered) is the operation at the register's bits, as the
    // design has it, and the wiring around it folds.
    // (`order` names the operations as they were: those replaced are gone.)
    llvm::SmallPtrSet<Operation *, 16> gone;
    for (auto *op : order) {
      if (!isa<comb::MuxOp, comb::AndOp, comb::OrOp, comb::XorOp>(op) || bitsOf(op->getResult(0)) <= 1)
        continue;
      APInt m = mayOf(op->getResult(0));
      unsigned W = m.getBitWidth(), top = m.getActiveBits();
      if (!top || m.popcount() == top)
        continue;
      APInt kept = m | APInt::getBitsSetFrom(W, top);
      unsigned n = kept.popcount();
      Runs runs = runsOf(kept);
      OpBuilder b(op);
      Location loc = op->getLoc();
      Value made;
      if (auto mux = dyn_cast<comb::MuxOp>(op)) {
        made = comb::MuxOp::create(b, loc, mux.getCond(), gathered(b, loc, runs, mux.getTrueValue()),
                                   gathered(b, loc, runs, mux.getFalseValue()), mux.getTwoState());
      } else {
        SmallVector<Value> operands;
        for (Value v : op->getOperands())
          operands.push_back(gathered(b, loc, runs, v));
        made = isa<comb::AndOp>(op)   ? Value(comb::AndOp::create(b, loc, operands, false))
               : isa<comb::OrOp>(op) ? Value(comb::OrOp::create(b, loc, operands, false))
                                     : Value(comb::XorOp::create(b, loc, operands, false));
      }
      Value spread = spreadOut(b, loc, runs, made, n);
      may[spread] = m;
      op->getResult(0).replaceAllUsesWith(spread);
      gone.insert(op);
      op->erase();
      any = true;
    }
    // (Two words compared for equality, and a parity: of the bits that may
    // be one alone.)
    for (auto *op : order) {
      if (gone.count(op))
        continue;
      auto icmp = dyn_cast<comb::ICmpOp>(op);
      if (icmp && icmp.getPredicate() != comb::ICmpPredicate::eq &&
          icmp.getPredicate() != comb::ICmpPredicate::ne)
        continue;
      if ((!icmp && !isa<comb::ParityOp>(op)) || bitsOf(op->getOperand(0)) <= 1)
        continue;
      APInt m = mayOf(op->getOperand(0));
      if (icmp)
        m |= mayOf(op->getOperand(1));
      unsigned W = m.getBitWidth(), top = m.getActiveBits();
      if (!top || m.popcount() == top)
        continue;
      Runs runs = runsOf(m | APInt::getBitsSetFrom(W, top));
      OpBuilder b(op);
      for (auto &operand : op->getOpOperands())
        operand.set(gathered(b, op->getLoc(), runs, operand.get()));
      any = true;
    }
    for (auto &[op, held] : rows) {
      auto mem = cast<seq::FirMemOp>(op);
      unsigned W = held.getBitWidth(), top = held.getActiveBits();
      if (!top || held.popcount() == top)
        continue;
      APInt kept = held | APInt::getBitsSetFrom(W, top);
      unsigned n = kept.popcount();
      Runs runs = runsOf(kept);
      OpBuilder b(op);
      Location loc = op->getLoc();
      auto type = mem.getType();
      Value made = seq::FirMemOp::create(
          b, loc, seq::FirMemType::get(b.getContext(), type.getDepth(), n, type.getMaskWidth()),
          mem.getReadLatency(), mem.getWriteLatency(), mem.getRuw(), mem.getWuw(), mem.getNameAttr(),
          mem.getInnerSymAttr(), seq::FirMemInitAttr(), mem.getPrefixAttr(), mem.getOutputFileAttr());
      made.getDefiningOp()->setDiscardableAttrs(op->getDiscardableAttrDictionary());
      made.getDefiningOp()->setAttr("foldsim.cleared_bits",
                                    b.getI64IntegerAttr(int64_t(held.popcount())));
      SmallVector<Operation *> users(op->getUsers().begin(), op->getUsers().end());
      llvm::sort(users);
      users.erase(std::unique(users.begin(), users.end()), users.end());
      llvm::sort(users, [](Operation *x, Operation *y) { return x->isBeforeInBlock(y); });
      for (auto *user : users) {
        b.setInsertionPoint(user);
        if (auto read = dyn_cast<seq::FirMemReadOp>(user)) {
          Value data = seq::FirMemReadOp::create(b, loc, made, read.getAddress(), read.getClk(),
                                                 read.getEnable());
          read.getResult().replaceAllUsesWith(spreadOut(b, loc, runs, data, n));
        } else {
          auto write = cast<seq::FirMemWriteOp>(user);
          seq::FirMemWriteOp::create(b, loc, made, write.getAddress(), write.getClk(),
                                     write.getEnable(), gathered(b, loc, runs, write.getData()),
                                     write.getMask());
        }
        user->erase();
      }
      op->erase();
      any = true;
    }
    for (auto reg : regs) {
      APInt m = may[reg];
      unsigned W = m.getBitWidth(), top = m.getActiveBits();
      // (Zero bits below the highest that may be one: the bits above are
      // narrow-widths' own.)
      if (!top || m.popcount() == top)
        continue;
      APInt kept = m | APInt::getBitsSetFrom(W, top);
      unsigned n = kept.popcount();
      // The runs of bits kept and of bits taken out, from the low end.
      SmallVector<std::tuple<unsigned, unsigned, bool>> runs;
      for (unsigned low = 0; low < W;) {
        bool k = kept[low];
        unsigned high = low + 1;
        while (high < W && kept[high] == k)
          ++high;
        runs.push_back({low, high, k});
        low = high;
      }
      OpBuilder b(reg);
      Location loc = reg.getLoc();
      auto gather = [&](Value v) -> Value {
        SmallVector<Value> parts;
        for (auto &[low, high, k] : llvm::reverse(runs))
          if (k)
            parts.push_back(b.createOrFold<comb::ExtractOp>(loc, b.getIntegerType(high - low), v, low));
        return parts.size() == 1 ? parts[0] : b.createOrFold<comb::ConcatOp>(loc, parts);
      };
      Value zero = hw::ConstantOp::create(b, loc, APInt::getZero(n));
      IntegerAttr preset;
      if (auto attr = reg.getPresetAttr()) {
        APInt p = APInt::getZero(n);
        unsigned at = 0;
        for (auto &[low, high, k] : runs)
          if (k) {
            p.insertBits(attr.getValue().extractBits(high - low, low), at);
            at += high - low;
          }
        preset = b.getIntegerAttr(b.getIntegerType(n), p);
      }
      seq::FirRegOp made;
      if (reg.getReset())
        made = seq::FirRegOp::create(b, loc, zero, reg.getClk(), reg.getNameAttr(), reg.getReset(),
                                     zero, reg.getInnerSymAttr(), reg.getIsAsync(), preset);
      else if (preset)
        made = seq::FirRegOp::create(b, loc, zero, reg.getClk(), reg.getNameAttr(),
                                     reg.getInnerSymAttr(), preset);
      else
        made = seq::FirRegOp::create(b, loc, zero, reg.getClk(), reg.getNameAttr());
      SmallVector<Value> parts;
      unsigned at = n;
      for (auto &[low, high, k] : llvm::reverse(runs)) {
        if (k) {
          at -= high - low;
          parts.push_back(b.createOrFold<comb::ExtractOp>(loc, b.getIntegerType(high - low),
                                                          made.getResult(), at));
        } else {
          parts.push_back(hw::ConstantOp::create(b, loc, APInt::getZero(high - low)));
        }
      }
      Value spread = parts.size() == 1 ? parts[0] : b.createOrFold<comb::ConcatOp>(loc, parts);
      reg.getResult().replaceAllUsesWith(spread);
      b.setInsertionPoint(body->getTerminator());
      made.getNextMutable().assign(gather(reg.getNext()));
      if (reg.getReset())
        made.getResetValueMutable().assign(gather(reg.getResetValue()));
      reg.erase();
      any = true;
    }
    return any;
  }
};


struct NarrowWidthsPass : public foldsim::impl::NarrowWidthsBase<NarrowWidthsPass> {
  using NarrowWidthsBase::NarrowWidthsBase;
  void runOnOperation() override {
    auto top = getOperation();
#ifndef FOLDSCOUT_ENABLE
    top.emitError("foldsim-narrow-widths is FoldScout's, which this foldsim is built "
                  "without (cmake -DFOLDSCOUT_ENABLE=ON)");
    return signalPassFailure();
#endif
    auto module = findModule(top, modelName);
    if (!module) {
      top.emitError("foldsim-narrow-widths: no model '") << modelName << "'";
      return signalPassFailure();
    }
    // To a fixed point, the canonicalizer and CSE between: a value narrowed can
    // show another value narrower (a mux of constants' high bits, folded),
    // and the generalized model and the design's, which reach this in other
    // forms, must come to the same circuit.
    MLIRContext *ctx = &getContext();
    RewritePatternSet set(ctx);
    for (auto *dialect : ctx->getLoadedDialects())
      dialect->getCanonicalizationPatterns(set);
    for (RegisteredOperationName op : ctx->getRegisteredOperations())
      op.getCanonicalizationPatterns(set, ctx);
    FrozenRewritePatternSet patterns(std::move(set));
    auto text = [&] {
      std::string str;
      llvm::raw_string_ostream os(str);
      module->print(os, OpPrintingFlags().printGenericOpForm());
      return str;
    };
    // (An element of an array read as bits of the array's bitcast, one
    // form of an element read, is read as the element: the canonicalizer
    // makes either form of the other depending on the readers.)
    auto elements = [&] {
      SmallVector<comb::ExtractOp> reads;
      module.walk([&](comb::ExtractOp ex) {
        auto cast = ex.getInput().getDefiningOp<hw::BitcastOp>();
        auto arr = cast ? dyn_cast<hw::ArrayType>(cast.getInput().getType()) : hw::ArrayType();
        auto elem = arr ? dyn_cast<IntegerType>(arr.getElementType()) : IntegerType();
        if (elem && elem.getWidth() > 0 && ex.getType().getIntOrFloatBitWidth() == elem.getWidth() &&
            ex.getLowBit() % elem.getWidth() == 0)
          reads.push_back(ex);
      });
      for (auto ex : reads) {
        auto cast = ex.getInput().getDefiningOp<hw::BitcastOp>();
        auto arr = cast_if_present<hw::ArrayType>(cast.getInput().getType());
        uint64_t n = arr.getNumElements();
        unsigned iw = llvm::Log2_64_Ceil(n);
        OpBuilder b(ex);
        Value idx = hw::ConstantOp::create(b, ex.getLoc(), APInt(iw, ex.getLowBit() / arr.getElementType().getIntOrFloatBitWidth()));
        Value get = hw::ArrayGetOp::create(b, ex.getLoc(), cast.getInput(), idx);
        ex.getResult().replaceAllUsesWith(get);
        ex.erase();
      }
    };
    // (Names are dropped: two equal operations, one named, are one value to
    // CSE then.)
    module.walk([](Operation *op) { op->removeAttr("sv.namehint"); });
    // (A signed compare as the unsigned one of its operands with the top
    // bit inverted: the form foldsim-generalize-sizes gives a compare whose
    // bits follow the parameter, so that both sides reach one form.)
    SmallVector<comb::ICmpOp> signedCompares;
    module.walk([&](comb::ICmpOp cmp) {
      if (comb::ICmpOp::isPredicateSigned(cmp.getPredicate()) &&
          cmp.getLhs().getType().getIntOrFloatBitWidth() > 0)
        signedCompares.push_back(cmp);
    });
    for (auto cmp : signedCompares) {
      OpBuilder b(cmp);
      unsigned width = cmp.getLhs().getType().getIntOrFloatBitWidth();
      Value top = hw::ConstantOp::create(b, cmp.getLoc(), APInt::getSignMask(width));
      auto flip = [&](Value v) { return comb::XorOp::create(b, cmp.getLoc(), v, top).getResult(); };
      comb::ICmpPredicate p = cmp.getPredicate();
      p = p == comb::ICmpPredicate::slt   ? comb::ICmpPredicate::ult
          : p == comb::ICmpPredicate::sle ? comb::ICmpPredicate::ule
          : p == comb::ICmpPredicate::sgt ? comb::ICmpPredicate::ugt
                                          : comb::ICmpPredicate::uge;
      Value made = comb::ICmpOp::create(b, cmp.getLoc(), p, flip(cmp.getLhs()), flip(cmp.getRhs()),
                                        cmp.getTwoState());
      cmp.getResult().replaceAllUsesWith(made);
      cmp.erase();
    }
    elements();
    (void)applyPatternsGreedily(module, patterns);
    std::string before = text();
    for (int round = 0; round < 8; ++round) {
      Narrower(module).run();
      Gaps(module).run();
      if (round == 7)
        break;
      elements();
      (void)applyPatternsGreedily(module, patterns);
      {
        IRRewriter rewriter(ctx);
        DominanceInfo dom(module);
        eliminateCommonSubExpressions(rewriter, dom, module.getOperation());
      }
      (void)applyPatternsGreedily(module, patterns);
      std::string after = text();
      if (after == before)
        break;
      before = std::move(after);
    }
  }
};

//===----------------------------------------------------------------------===//
// foldsim-fit-ports
//===----------------------------------------------------------------------===//

/// A model whose ports are the widest value's (a generalized model with a
/// value's constants bound) at the ports the design gives it at that value:
/// those of the model of the same name in `with`. In two steps, the
/// canonicalizer between them.
///
/// Inputs (the default): each input becomes the other model's of the same
/// name (or the one `ports` names), of the same type or of fewer bits, read
/// with zeros above. That the bits above are zero is not shown here: it is
/// what the step `outputs` shows of the port's producer, and what a netlist's
/// constant of the same number gives. Two inputs may become one (the first
/// instance and the last, which a count makes the same one).
///
/// Outputs (`outputs`): each output of more bits than the other model's must
/// be bounded by them in every cycle -- the narrowing's forward bound (eff),
/// from the state the simulator starts in and the inputs as the first step
/// left them -- and is then cut to them; refused by name where the bound is
/// not found. The module is narrowed as foldsim-narrow-widths does.
///
/// The netlists, whose instances no longer fit, are dropped: what is left is
/// for foldsim-same-model.
struct FitPortsPass : public foldsim::impl::FitPortsBase<FitPortsPass> {
  using FitPortsBase::FitPortsBase;
  void runOnOperation() override {
    auto top = getOperation();
#ifndef FOLDSCOUT_ENABLE
    top.emitError("foldsim-fit-ports is FoldScout's, which this foldsim is built without "
                  "(cmake -DFOLDSCOUT_ENABLE=ON)");
    return signalPassFailure();
#endif
    auto other = parseSourceFile<ModuleOp>(with, ParserConfig(&getContext()));
    auto mine = findModule(top, modelName);
    auto theirs = other ? findModule(other.get(), modelName) : hw::HWModuleOp();
    if (!mine || !theirs) {
      top.emitError("foldsim-fit-ports: no model '")
          << modelName << "' here or in '" << with << "'";
      return signalPassFailure();
    }
    llvm::StringMap<std::string> renamed;
    for (auto &entry : ports) {
      auto [from, to] = StringRef(entry).split('=');
      if (from.empty() || to.empty() || !renamed.insert({from, to.str()}).second) {
        top.emitError("foldsim-fit-ports: ports: '")
            << entry << "' is not <port>=<its name in the other model>, each once";
        return signalPassFailure();
      }
    }
    auto fail = [&](const Twine &why) {
      mine.emitError("foldsim-fit-ports: '") << modelName << "': " << why;
      signalPassFailure();
    };
    auto *body = mine.getBodyBlock();
    auto *output = body->getTerminator();
    auto pa = mine.getPortList(), pb = theirs.getPortList();
    bool isOutput = outputs;
    // (A model whose arrays and structs are packed into words, ports too --
    // run-time widths, foldsim-pack-arrays: the other model's on its ports are
    // their words, the same bits; its own logic is packed alike before
    // foldsim-same-model compares.)
    auto isArray = [](Type type) {
      return (hw::type_isa<hw::ArrayType>(type) || hw::type_isa<hw::StructType>(type)) &&
             hw::getBitWidth(type) > 0;
    };
    if (llvm::none_of(pa, [&](const hw::PortInfo &p) { return isArray(p.type); }))
      for (auto &port : pb)
        if (isArray(port.type))
          port.type = IntegerType::get(&getContext(), unsigned(hw::getBitWidth(port.type)));
    // (`left`: outputs to instances the count leaves out at this value. The
    // other model has no such port, nothing reads them there: dropped.)
    llvm::StringSet<> gone;
    for (auto &name : left)
      gone.insert(name);
    const unsigned none = ~0u;
    // Each port's counterpart (an index in `pb`). (At the outputs, the
    // inputs have their names there already.)
    SmallVector<unsigned> counterpart;
    for (auto &port : pa) {
      StringRef name = port.name.getValue();
      if (port.isOutput() && gone.count(name)) {
        counterpart.push_back(none);
        continue;
      }
      // (An input in `left`: one the design's model at this value does not
      // have (a lane's port the count leaves out there). The bound model
      // must not read it where an output kept here or the state shows it:
      // the simulator's value there is another lane's stale link.)
      if (!port.isOutput() && gone.count(name)) {
        if (!isOutput) {
          auto arg = body->getArgument(unsigned(port.argNum));
          if (liveArgs(mine, gone).contains(arg))
            return fail("input '" + name + "' is read at this value, which has no such port "
                        "(a lane's port that the count leaves out)");
          // (Read only by outputs dropped here: any value will do.)
          if (!arg.use_empty()) {
            auto type = dyn_cast<IntegerType>(arg.getType());
            if (!type)
              return fail("input '" + name + "' is no port here and not of bits (not supported)");
            ImplicitLocOpBuilder b(mine.getLoc(), body, body->begin());
            arg.replaceAllUsesWith(hw::ConstantOp::create(b, APInt::getZero(type.getWidth())));
          }
        }
        counterpart.push_back(none);
        continue;
      }
      if (auto it = renamed.find(name); it != renamed.end() && (port.isOutput() || !isOutput))
        name = it->second;
      auto found = llvm::find_if(
          pb, [&](const hw::PortInfo &p) { return p.name.getValue() == name && p.dir == port.dir; });
      if (found == pb.end())
        return fail("no port '" + name + "' in the other model");
      if (found->type != port.type &&
          (!isa<IntegerType>(port.type) || !isa<IntegerType>(found->type) ||
           cast<IntegerType>(found->type).getWidth() > cast<IntegerType>(port.type).getWidth()))
        return fail("port '" + name + "' is of another type in the other model, not of fewer bits");
      counterpart.push_back(unsigned(found - pb.begin()));
    }
    for (unsigned j = 0; j < pb.size(); ++j)
      if (!llvm::is_contained(counterpart, j))
        return fail("the other model's port '" + pb[j].name.getValue() + "' is no port here");
    for (auto &module : llvm::make_early_inc_range(*top.getBody()))
      if (module.hasAttr("foldsim.netlist"))
        module.erase();
    SmallVector<std::pair<unsigned, hw::PortInfo>> inserted;
    SmallVector<unsigned> erased;
    for (auto &port : pb)
      if (port.isOutput() == isOutput) {
        hw::PortInfo fresh;
        fresh.name = port.name;
        fresh.type = port.type;
        fresh.dir = port.dir;
        inserted.push_back({isOutput ? mine.getNumOutputPorts() : mine.getNumInputPorts(), fresh});
      }
    if (!isOutput) {
      ImplicitLocOpBuilder b(mine.getLoc(), body, body->begin());
      unsigned old = body->getNumArguments();
      DenseMap<unsigned, Value> made;
      for (auto &port : pb)
        if (!port.isOutput())
          made[unsigned(&port - pb.begin())] = body->addArgument(port.type, mine.getLoc());
      for (auto [i, port] : llvm::enumerate(pa)) {
        if (port.isOutput() || counterpart[i] == none)
          continue;
        Value arg = body->getArgument(unsigned(port.argNum)), fresh = made[counterpart[i]];
        if (fresh.getType() != arg.getType())
          fresh = comb::ConcatOp::create(
              b, hw::ConstantOp::create(b, APInt::getZero(unsigned(bitsOfOrZero(arg)) -
                                                          unsigned(bitsOfOrZero(fresh)))),
              fresh);
        arg.replaceAllUsesWith(fresh);
      }
      for (unsigned i = 0; i < old; ++i)
        erased.push_back(i);
      mine.modifyPorts(inserted, {}, erased, {});
      for (unsigned i = old; i-- > 0;)
        body->eraseArgument(i);
      return;
    }
    // Outputs: narrowed, each bounded by the bits it is cut to.
    Narrower narrower(mine);
    narrower.run();
    ImplicitLocOpBuilder b(mine.getLoc(), output);
    SmallVector<Value> results(pb.size());
    SmallVector<bool> given(pb.size(), false);
    std::optional<Gaps> gaps;
    unsigned count = 0;
    for (auto [i, port] : llvm::enumerate(pa)) {
      if (!port.isOutput())
        continue;
      unsigned j = counterpart[i];
      if (j == none)
        continue;
      if (given[j])
        return fail("outputs '" + port.name.getValue() + "' and another are one port ('" +
                    pb[j].name.getValue() + "') of the other model (not supported)");
      given[j] = true;
      ++count;
      Value value = output->getOperand(unsigned(port.argNum));
      if (pb[j].type != port.type) {
        unsigned to = cast<IntegerType>(pb[j].type).getWidth();
        // (An output wired out of a word of fields: the bits above its own
        // are zero by the gaps of the state it reads, found as
        // narrow-widths finds them -- from the start state, resting on
        // nothing the generalization claims.)
        auto zeroByGaps = [&]() {
          if (!gaps) {
            gaps.emplace(mine);
            SmallVector<Operation *> order;
            gaps->analyze(false, order);
          }
          return gaps->mayOf(value).getActiveBits() <= to;
        };
        if (narrower.outputEff[unsigned(port.argNum)] > to && !zeroByGaps())
          return fail("output '" + port.name.getValue() + "' is of " + Twine(to) +
                      " bits in the other model, and its bits above them are not shown zero "
                      "here (bounded by " +
                      Twine(narrower.outputEff[unsigned(port.argNum)]) + " bits)");
        value = to ? Value(b.createOrFold<comb::ExtractOp>(b.getIntegerType(to), value, 0))
                   : Value(hw::ConstantOp::create(b, APInt::getZero(0)));
      }
      results[pb[j].argNum] = value;
    }
    results.resize(count);
    for (unsigned o = 0; o < output->getNumOperands(); ++o)
      erased.push_back(o);
    mine.modifyPorts({}, inserted, {}, erased);
    output->setOperands(results);
  }
  /// The inputs that an output not in `gone` reads, through any logic and
  /// state (a memory through its writes).
  static DenseSet<Value> liveArgs(hw::HWModuleOp mod, const llvm::StringSet<> &gone) {
    DenseSet<Value> out;
    DenseSet<Operation *> seen;
    SmallVector<Value> work;
    auto *terminator = mod.getBodyBlock()->getTerminator();
    unsigned o = 0;
    for (auto &port : mod.getPortList())
      if (port.isOutput()) {
        if (!gone.count(port.name.getValue()))
          work.push_back(terminator->getOperand(o));
        ++o;
      }
    while (!work.empty()) {
      Value v = work.pop_back_val();
      if (isa<BlockArgument>(v)) {
        out.insert(v);
        continue;
      }
      auto *op = v.getDefiningOp();
      if (!op || !seen.insert(op).second)
        continue;
      for (Value operand : op->getOperands())
        work.push_back(operand);
      for (Value result : op->getResults())
        for (auto *user : result.getUsers())
          if (user->getNumResults() == 0 && user != terminator && seen.insert(user).second)
            for (Value operand : user->getOperands())
              work.push_back(operand);
    }
    return out;
  }
  static int bitsOfOrZero(Value v) {
    auto type = dyn_cast<IntegerType>(v.getType());
    return type ? int(type.getWidth()) : 0;
  }
};

//===----------------------------------------------------------------------===//
// foldsim-same-model
//===----------------------------------------------------------------------===//

/// A module's values by structure: the same number for the same operation on
/// the same operands, whatever the order they were built in. State is hashed
/// by its name and type (its operands are next cycle's).
struct Shape {
  DenseMap<Value, uint64_t> hash;
  DenseMap<Operation *, uint64_t> opHash;
  static bool commutes(Operation *op) {
    return isa<comb::AndOp, comb::OrOp, comb::XorOp, comb::AddOp, comb::MulOp>(op);
  }
  /// The attributes compared: all but a value's name hint and the mark that
  /// an operation may be emitted two-state (`bin`: its values are the same);
  /// a memory's type with its depth rounded up to a power of two.
  static std::string attributes(Operation *op) {
    std::string text;
    llvm::raw_string_ostream os(text);
    for (auto attr : op->getAttrDictionary())
      if (attr.getName() != "sv.namehint" && attr.getName() != "twoState" &&
          attr.getName() != "foldsim.cleared_bits")
        os << attr.getName().getValue() << "=" << attr.getValue() << ";";
    for (auto result : op->getResults())
      os << typeText(result.getType()) << ";";
    for (auto operand : op->getOperands())
      if (isa<seq::FirMemType>(operand.getType()))
        os << typeText(operand.getType()) << ";";
    return text;
  }
  static std::string typeText(Type type) {
    std::string text;
    llvm::raw_string_ostream os(text);
    if (auto mem = dyn_cast<seq::FirMemType>(type))
      os << "firmem<" << llvm::PowerOf2Ceil(mem.getDepth()) << " x " << mem.getWidth() << " mask "
         << mem.getMaskWidth().value_or(0) << ">";
    else
      os << type;
    return text;
  }
  uint64_t of(Value v) const {
    if (auto arg = dyn_cast<BlockArgument>(v))
      return llvm::hash_combine(17, arg.getArgNumber());
    return hash.lookup(v);
  }
  /// `op`'s operands in the order compared.
  SmallVector<Value> operands(Operation *op) const {
    SmallVector<Value> out(op->operand_begin(), op->operand_end());
    if (commutes(op))
      llvm::stable_sort(out, [&](Value a, Value c) { return of(a) < of(c); });
    return out;
  }
  void run(Block *body) {
    for (auto *op : operandsFirst(body)) {
      uint64_t h = llvm::hash_combine(op->getName().getStringRef(), attributes(op));
      if (!isa<seq::FirRegOp, seq::FirMemWriteOp>(op))
        for (auto operand : operands(op))
          h = llvm::hash_combine(h, of(operand));
      opHash[op] = h;
      for (auto result : op->getResults())
        hash[result] = llvm::hash_combine(h, cast<OpResult>(result).getResultNumber());
    }
    // (A write port, by what it writes where: after every value has a hash.)
    for (auto &op : *body)
      if (isa<seq::FirMemWriteOp>(op)) {
        uint64_t h = opHash[&op];
        for (auto operand : op.getOperands())
          h = llvm::hash_combine(h, of(operand));
        opHash[&op] = h;
      }
  }
  /// A memory's write ports, in the order compared.
  SmallVector<Operation *> writes(Operation *mem) const {
    SmallVector<Operation *> out;
    for (auto *user : mem->getUsers())
      if (isa<seq::FirMemWriteOp>(user))
        out.push_back(user);
    llvm::sort(out, [&](Operation *a, Operation *c) {
      return opHash.lookup(a) != opHash.lookup(c) ? opHash.lookup(a) < opHash.lookup(c)
                                                 : a->isBeforeInBlock(c);
    });
    return out;
  }
};

std::string showOp(Operation *op) {
  std::string text;
  llvm::raw_string_ostream os(text);
  op->print(os, OpPrintingFlags().useLocalScope());
  StringRef line = StringRef(text).trim();
  return ("`" + line.take_front(line.find('\n')).take_front(160) + "`").str();
}

struct SameModelPass : public foldsim::impl::SameModelBase<SameModelPass> {
  using SameModelBase::SameModelBase;
  void runOnOperation() override {
    auto top = getOperation();
#ifndef FOLDSCOUT_ENABLE
    top.emitError("foldsim-same-model is FoldScout's, which this foldsim is built without "
                  "(cmake -DFOLDSCOUT_ENABLE=ON)");
    return signalPassFailure();
#endif
    auto other = parseSourceFile<ModuleOp>(with, ParserConfig(&getContext()));
    auto mine = findModule(top, modelName);
    auto theirs = other ? findModule(other.get(), modelName) : hw::HWModuleOp();
    if (!mine || !theirs) {
      top.emitError("foldsim-same-model: no model '")
          << modelName << "' here or in '" << with << "'";
      return signalPassFailure();
    }
    pending.clear();
    SmallVector<std::string> diffs;
    auto differ = [&](const Twine &what) {
      if (diffs.size() < 8)
        diffs.push_back(what.str());
    };
    // (The inputs in their order and the outputs in theirs: a generalized
    // model's ports are its inputs and then its outputs, as its run-time
    // inputs were added and taken away, where a design's may interleave them.
    // Below, inputs pair by number and outputs by number.)
    auto pa = mine.getPortList(), pb = theirs.getPortList();
    bool ports = pa.size() == pb.size();
    for (auto dir : {hw::ModulePort::Input, hw::ModulePort::Output}) {
      SmallVector<std::pair<StringAttr, Type>> la, lb;
      for (auto &p : pa)
        if (p.dir == dir)
          la.push_back({p.name, p.type});
      for (auto &p : pb)
        if (p.dir == dir)
          lb.push_back({p.name, p.type});
      ports &= la == lb;
    }
    if (!ports)
      differ("the ports differ");
    // (Two generalized models: the values their run-time inputs take at
    // each value of the parameter, which no operation shows, are the same.)
    auto listOf = [](hw::HWModuleOp m) { return m->getAttr("foldsim.runtime_inputs"); };
    if (listOf(mine) != listOf(theirs)) {
      std::string text;
      llvm::raw_string_ostream os(text);
      os << "the run-time inputs' values differ: ";
      if (auto a = listOf(mine))
        os << a;
      else
        os << "none";
      os << " against ";
      if (auto a = listOf(theirs))
        os << a;
      else
        os << "none";
      differ(text);
    }
    Shape sa, sb;
    sa.run(mine.getBodyBlock());
    sb.run(theirs.getBodyBlock());
    DenseMap<Value, Value> pairOf, pairBack;
    DenseMap<Operation *, Operation *> opPair, opBack;
    SmallVector<std::pair<Value, Value>> work;
    auto pairOps = [&](Operation *a, Operation *c) {
      auto [it, fresh] = opPair.try_emplace(a, c);
      auto [back, freshBack] = opBack.try_emplace(c, a);
      if (it->second != c || back->second != a) {
        differ(showOp(a) + " is paired with two operations of the other");
        return false;
      }
      if (!fresh)
        return false;
      if (a->getName() != c->getName() || Shape::attributes(a) != Shape::attributes(c) ||
          a->getNumOperands() != c->getNumOperands()) {
        differ(showOp(a) + " against " + showOp(c));
        return false;
      }
      auto oa = sa.operands(a), ob = sb.operands(c);
      for (unsigned i = 0; i < oa.size(); ++i)
        work.push_back({oa[i], ob[i]});
      if (isa<seq::FirMemOp>(a)) {
        // Rows that one has and the other has not: the same only while no
        // address reaches them, which is not checked here. Said, so that
        // who relies on the result knows its condition.
        uint64_t da = cast<seq::FirMemOp>(a).getType().getDepth(),
                 dc = cast<seq::FirMemOp>(c).getType().getDepth();
        if (da != dc)
          mlir::emitWarning(a->getLoc())
              << "foldsim-same-model: memory '" << cast<seq::FirMemOp>(a).getName().value_or("")
              << "' of '" << modelName << "': " << std::min(da, dc) << " rows against "
              << std::max(da, dc) << ", the same if no address is past row "
              << std::min(da, dc) - 1;
        auto wa = sa.writes(a), wb = sb.writes(c);
        if (wa.size() != wb.size())
          differ(showOp(a) + ": another number of write ports");
        else
          for (unsigned i = 0; i < wa.size(); ++i)
            pending.push_back({wa[i], wb[i]});
      }
      return true;
    };
    auto *oa = mine.getBodyBlock()->getTerminator(), *ob = theirs.getBodyBlock()->getTerminator();
    for (unsigned o = 0; ports && o < oa->getNumOperands(); ++o)
      work.push_back({oa->getOperand(o), ob->getOperand(o)});
    while ((!work.empty() || !pending.empty()) && diffs.size() < 8) {
      if (work.empty()) {
        auto [a, c] = pending.pop_back_val();
        pairOps(a, c);
        continue;
      }
      auto [a, c] = work.pop_back_val();
      if (!a)
        continue;
      auto [it, fresh] = pairOf.try_emplace(a, c);
      auto [back, freshBack] = pairBack.try_emplace(c, a);
      if (it->second != c || back->second != a) {
        differ((isa<BlockArgument>(a) ? Twine("an input") : Twine(showOp(a.getDefiningOp()))) +
               " is in the place of two different values of the other");
        continue;
      }
      if (!fresh)
        continue;
      if (isa<BlockArgument>(a) || isa<BlockArgument>(c)) {
        if (!isa<BlockArgument>(a) || !isa<BlockArgument>(c) ||
            cast<BlockArgument>(a).getArgNumber() != cast<BlockArgument>(c).getArgNumber())
          differ("an input against another input, or against logic");
        continue;
      }
      if (cast<OpResult>(a).getResultNumber() != cast<OpResult>(c).getResultNumber()) {
        differ(showOp(a.getDefiningOp()) + ": another result");
        continue;
      }
      pairOps(a.getDefiningOp(), c.getDefiningOp());
    }
    // State of one that the walk did not pair, and anything with an effect
    // and no result (no output reads it: the walk does not reach it).
    auto unpaired = [&](hw::HWModuleOp module, auto &paired, StringRef whose) {
      for (auto &op : module.getBodyBlock()->without_terminator())
        if ((isa<seq::FirRegOp, seq::FirMemOp, seq::FirMemWriteOp, hw::InstanceOp>(op) ||
             op.getNumResults() == 0) &&
            !paired.count(&op))
          differ(showOp(&op) + " (" + whose + ") has no counterpart");
    };
    if (diffs.empty()) {
      unpaired(mine, opPair, "this model's");
      unpaired(theirs, opBack, "the other's");
    }
    if (diffs.empty())
      return;
    auto diag = mine.emitError("foldsim-same-model: '")
                << modelName << "' is not the model of '" << with << "':";
    for (auto &d : diffs)
      diag.attachNote() << d;
    signalPassFailure();
  }
  SmallVector<std::pair<Operation *, Operation *>> pending;
};

} // namespace
