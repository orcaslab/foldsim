//===- GeneralizeSizes.cpp - a model at every value of a size parameter ----===//
//
// Part of the foldsim project, under the Apache License v2.0 with LLVM Exceptions.
// See https://llvm.org/LICENSE.txt for license information.
// SPDX-License-Identifier: Apache-2.0 WITH LLVM-exception
//
//===----------------------------------------------------------------------===//
//
// foldsim-generalize-sizes (FoldScout): one model for a range of a size
// parameter (a queue's depth, a table's entries), from the model as the
// design elaborates it at each value. The elaborations are the same logic up
// to constants that follow the parameter (a wrap value, a full compare) and
// widths that follow it (a pointer of $clog2(DEPTH) bits, a memory's depth, a
// tag's bits). The pass anti-unifies them: it walks them together from the
// outputs, one node per tuple of values (one of each elaboration) that it
// finds in the same place, and builds the node once, at the widest of the
// tuple's widths. The model that results has the parameter's constants as
// run-time inputs (`foldsim.runtime_inputs`, which foldsim-fold-static feeds
// from the simulator's input `param_<name>`: a table from the parameter's
// value to each constant, in registers).
//
// The relation. Write n for a value of the elaboration at parameter value v,
// of w(v) bits, and N for its node in the model, of W = max over v of w(v)
// bits, the model's run-time inputs at their values for v. Then, cycle for
// cycle from a state that starts so,
//
//     N = zext(n):  the low w(v) bits are n's, the bits above are zero.
//
// It holds of the outputs, and is taken of the inputs: a port whose bits
// follow the parameter (an identifier of $clog2(N) bits between the instances
// a count keeps) is the base's, the widest, and what proves that an input's
// bits above w(v) are zero is its producer's check (foldsim-fit-ports). A
// port may also have another name at another value (`ports`: the model of
// the netlist that holds counted instances names its ports for them, and a
// count moves the instances it reads), two of the base's then being one
// there. It holds of a constant (the input's value at v is the
// constant zero-extended; a constant that is the same number at every v
// stays a constant), of a register (it starts at 0 or its preset, the same
// number at every v, and its next value is a node), and of a memory row by
// row: the model's memory has the deepest elaboration's rows and the widest
// one's bits, row a of the elaboration is row zext(a) of the model's -- an
// address is a node like any other, so the map is the same on every port and
// injective -- and each row holds the zero-extended data. A depth that is not
// a power of two leaves rows that the elaboration has not: an address past
// the depth is undefined in the design and a row of its own here. A memory whose
// bits follow the parameter is cleared at every apply of a configuration
// (foldsim-fold-static's sweep at the simulator's reset): no row holds bits
// above the value's, from the first cycle on, so its reads are not masked
// (`foldsim.cleared`; the check takes the memory to start at zero, as a
// register does).
//
// Each operation keeps the relation, given it of its operands:
//
//   and, or, xor, mux, shru, divu, modu, parity, icmp (eq, ne, unsigned):
//     the same operation at W (the operands zero-extended);
//   add, sub, mul, shl: the same at W, then AND a mask of w(v) ones (a
//     run-time input) where w follows the parameter: the wrap at w(v) bits;
//   sub from all ones: an XOR with the mask (no carry to cut);
//   extract [low +: w]: at one low bit an extract of W bits; at a low bit
//     that follows the parameter (a field boundary: where an index ends and
//     a tag begins) a shift right by a run-time amount; masked where bits of
//     the operand lie above the field at some v;
//   concat: each operand zero-extended to W and shifted to its offset (a
//     constant, or a run-time amount where the fields below it move), ORed;
//     a concat with zeros above (a zero extension) is its operand;
//   replicate of one bit: W copies, masked;
//   a register: W bits; a memory: its ports' addresses and data
//     zero-extended; a read of read latency one or more is state as a
//     register is (its data the row of a cycle before's address): the walk
//     ends at it and takes its address after;
//   anything else (a signed compare or shift, an instance, an array): the
//     same operation where no width at it follows the parameter, refused
//     where one does.
//
// What is not the same logic at some value -- another operation, another
// number of operands, a constant where the others have logic (the import
// folds a compare against 0 or a one-bit pointer its own way: a generate
// threshold) -- is refused, with the value and the two operations. The pass
// does not prove the result: foldsim-bind-sizes puts a value's constants back
// and foldsim-narrow-widths and foldsim-same-model (ValidateSizes.cpp) check
// the model against that value's elaboration before a simulator is built.
//
// foldsim-bind-sizes: the model at one value of the parameter, its run-time
// inputs the constants of that value and no longer ports; or (`inputs`) a
// model with the inputs named tied to the constants given, for the check of
// a bound that a design takes on an input.
//
//===----------------------------------------------------------------------===//

#include "SplitWords.h"
#include "foldsim/Passes.h"
#ifdef FOLDSIM_PROFILE
#include "foldsim/Observers.h"
#include "llvm/ADT/StringSet.h"
#endif
#include "circt/Dialect/Comb/CombOps.h"
#include "circt/Dialect/HW/HWOps.h"
#include "circt/Dialect/HW/HWTypes.h"
#include "circt/Dialect/SV/SVDialect.h"
#include "circt/Dialect/Seq/SeqOps.h"
#include "mlir/IR/ImplicitLocOpBuilder.h"
#include "mlir/Parser/Parser.h"
#include "mlir/Interfaces/SideEffectInterfaces.h"
#include "mlir/IR/OperationSupport.h"
#include "mlir/Pass/Pass.h"
#include "llvm/ADT/MapVector.h"
#include "llvm/ADT/StringExtras.h"
#include <deque>
#include <set>
#include "llvm/Support/FileSystem.h"
#include "llvm/Support/JSON.h"
#include "llvm/Support/raw_ostream.h"
#include <map>

namespace foldsim {
#define GEN_PASS_DEF_GENERALIZESIZES
#define GEN_PASS_DEF_BINDSIZES
#define GEN_PASS_DEF_MAPINPUT
#define GEN_PASS_DEF_INDEXEDREADS
#define GEN_PASS_DEF_ONEHOTREADS
#define GEN_PASS_DEF_PACKARRAYS
#include "foldsim/Passes.h.inc"
} // namespace foldsim

using namespace mlir;
using namespace circt;

namespace {

/// A memory cleared at every apply: each value's bits (foldsim-bind-sizes:
/// `foldsim.cleared_bits`, the bound value's).
static constexpr llvm::StringLiteral kCleared = "foldsim.cleared";

/// One value of each elaboration, found in the same place.
using Tuple = SmallVector<Value, 4>;

/// The base's inputs that foldsim-widen-ports widened (a port of more bits
/// at another value than at the largest), each with its bits at the largest
/// value; set while a model is generalized.
static thread_local const DenseMap<Value, unsigned> *widenedInputs = nullptr;

/// A value without the zeros concatenated above it: under the relation a
/// zero extension is its operand. And the low bits that the base reads of an
/// input widened for the other values (foldsim-widen-ports left that
/// extract, of the input's bits at the largest value): the input, whose
/// bits above are zero at the largest value as at any (its producer's
/// check).
Value peel(Value v) {
  if (!v)
    return v;
  while (auto concat = v.getDefiningOp<comb::ConcatOp>()) {
    if (concat.getNumOperands() != 2)
      break;
    auto zeros = concat.getOperand(0).getDefiningOp<hw::ConstantOp>();
    if (!zeros || !zeros.getValue().isZero())
      break;
    v = concat.getOperand(1);
  }
  if (widenedInputs)
    if (auto low = v.getDefiningOp<comb::ExtractOp>(); low && low.getLowBit() == 0)
      if (auto it = widenedInputs->find(low.getInput());
          it != widenedInputs->end() && low.getType().getIntOrFloatBitWidth() == it->second)
        return low.getInput();
  return v;
}

/// An integer's bits; -1 for another type.
int widthOf(Value v) {
  auto type = dyn_cast<IntegerType>(v.getType());
  return type ? int(type.getWidth()) : -1;
}

std::string show(Value v) {
  std::string text;
  llvm::raw_string_ostream os(text);
  if (auto arg = dyn_cast<BlockArgument>(v)) {
    os << "input " << arg.getArgNumber();
    if (auto module = dyn_cast<hw::HWModuleOp>(arg.getOwner()->getParentOp()))
      os << " (" << module.getInputName(arg.getArgNumber()) << ")";
    return text;
  }
  v.getDefiningOp()->print(os, OpPrintingFlags().useLocalScope());
  StringRef line = StringRef(text).trim();
  line = line.take_front(line.find('\n'));
  return ("`" + line.take_front(160) + "`").str();
}

/// Whether `module`'s logic, a read of a memory taken as logic, has a cycle
/// (registers, memories and their writes cut it): one through a read of
/// read latency one or more and back into its address.
bool loopsThroughReads(hw::HWModuleOp module) {
  DenseMap<Operation *, int> state; // 1: on the path, 2: done
  for (auto &first : module.getBodyBlock()->without_terminator()) {
    if (state.lookup(&first))
      continue;
    SmallVector<std::pair<Operation *, unsigned>> stack{{&first, 0}};
    state[&first] = 1;
    while (!stack.empty()) {
      auto &[op, next] = stack.back();
      bool cut = isa<seq::FirRegOp, seq::FirMemOp, seq::FirMemWriteOp>(op);
      if (cut || next >= op->getNumOperands()) {
        state[op] = 2;
        stack.pop_back();
        continue;
      }
      Operation *def = op->getOperand(next++).getDefiningOp();
      if (!def)
        continue;
      int at = state.lookup(def);
      if (at == 1)
        return true;
      if (!at) {
        state[def] = 1;
        stack.push_back({def, 0});
      }
    }
  }
  return false;
}

/// foldsim-pack-arrays: every aggregate value of a module (an array, a
/// packed struct) as its list of elements (an array's elements, element 0
/// first; a struct's fields), and as an integer of the same bits (as a
/// bitcast has it: element 0 lowest, field 0 highest) where something reads
/// it as bits; an aggregate register of bits a register an element. The
/// operations on aggregates become operations on the elements; a union is
/// its bits, a member read at its offset; an aggregate that enters or leaves
/// by something else (a port, an instance, an operation not known here)
/// passes a bitcast.
struct ArrayPacker {
  explicit ArrayPacker(hw::HWModuleOp module) : module(module) {}
  hw::HWModuleOp module;
  /// The word of each aggregate value.
  DenseMap<Value, Value> words;
  /// The element registers made (their names).
  std::vector<std::string> elementNames;
  SmallVector<Operation *> dead;

  static bool isArray(Type type) {
    return hw::type_isa<hw::ArrayType>(type) && hw::getBitWidth(type) > 0;
  }
  static bool isStruct(Type type) {
    return hw::type_isa<hw::StructType>(type) && hw::getBitWidth(type) > 0;
  }
  static bool isAgg(Type type) { return isArray(type) || isStruct(type); }
  static bool isUnion(Type type) {
    return hw::type_isa<hw::UnionType>(type) && hw::getBitWidth(type) > 0;
  }
  static unsigned bitsOf(Type type) { return unsigned(hw::getBitWidth(type)); }
  static Value constant(ImplicitLocOpBuilder &b, const APInt &value) {
    return hw::ConstantOp::create(b, value);
  }
  static hw::ArrayType arrayType(Type type) { return hw::type_cast<hw::ArrayType>(type); }
  static hw::StructType structType(Type type) { return hw::type_cast<hw::StructType>(type); }
  /// An aggregate's number of elements, the type of element i and its
  /// lowest bit in the aggregate's bits.
  static unsigned count(Type type) {
    return isArray(type) ? unsigned(arrayType(type).getNumElements())
                         : unsigned(structType(type).getElements().size());
  }
  static Type typeAt(Type type, unsigned i) {
    return isArray(type) ? arrayType(type).getElementType() : structType(type).getElements()[i].type;
  }
  static unsigned offsetAt(Type type, unsigned i) {
    if (isArray(type))
      return i * bitsOf(arrayType(type).getElementType());
    unsigned at = 0;
    auto fields = structType(type).getElements();
    for (unsigned j = i + 1; j < fields.size(); ++j)
      at += bitsOf(fields[j].type);
    return at;
  }
  /// An aggregate constant's bits.
  static bool flatten(Attribute attr, Type type, APInt &bits) {
    if (auto integer = dyn_cast<IntegerAttr>(attr)) {
      bits = integer.getValue().zextOrTrunc(bitsOf(type));
      return true;
    }
    auto list = dyn_cast<ArrayAttr>(attr);
    if (!isAgg(type) || !list || list.size() != count(type))
      return false;
    bits = APInt::getZero(bitsOf(type));
    // (An array lists its last element first; a struct its fields in order.)
    for (unsigned i = 0; i < list.size(); ++i) {
      unsigned e = isArray(type) ? unsigned(list.size()) - 1 - i : i;
      APInt element;
      if (!flatten(list[i], typeAt(type, e), element))
        return false;
      if (bitsOf(typeAt(type, e)))
        bits.insertBits(element, offsetAt(type, e));
    }
    return true;
  }
  /// Any value as bits.
  Value bits(Value v) {
    if (isa<IntegerType>(v.getType()))
      return v;
    if (isAgg(v.getType()))
      return word(v);
    ImplicitLocOpBuilder b(module.getLoc(), module.getBodyBlock()->getTerminator());
    if (auto cast = v.getDefiningOp<hw::BitcastOp>(); cast && isa<IntegerType>(cast.getInput().getType()))
      return cast.getInput();
    if (auto cast = v.getDefiningOp<hw::BitcastOp>(); cast && isAgg(cast.getInput().getType()))
      return word(cast.getInput());
    if (auto create = v.getDefiningOp<hw::UnionCreateOp>(); create && isUnion(v.getType())) {
      // (The member at its offset, zeros elsewhere.)
      auto field = hw::type_cast<hw::UnionType>(v.getType()).getElements()[create.getFieldIndex()];
      Value in = bits(create.getInput());
      unsigned total = bitsOf(v.getType()), w = bitsOf(in.getType()), at = unsigned(field.offset);
      SmallVector<Value> parts;
      if (total > w + at)
        parts.push_back(constant(b, APInt::getZero(total - w - at)));
      parts.push_back(in);
      if (at)
        parts.push_back(constant(b, APInt::getZero(at)));
      return b.createOrFold<comb::ConcatOp>(parts);
    }
    // (One of two unions: one of their bits.)
    if (auto mux = v.getDefiningOp<comb::MuxOp>(); mux && isUnion(v.getType()))
      return comb::MuxOp::create(b, mux.getCond(), bits(mux.getTrueValue()), bits(mux.getFalseValue()),
                                 mux.getTwoState());
    return hw::BitcastOp::create(b, b.getIntegerType(bitsOf(v.getType())), v);
  }
  // Elements. An aggregate register whose elements are of bits, at any
  // depth of arrays and structs, is a register an element (`<name>[i]`,
  // `<name>.<field>`, `<name>[i].<field>`; an element that is a union, a
  // register of the union's bits), and the aggregates made of it
  // are lists of their elements: an element read or written at a constant
  // index or a field is that element, at whatever bits the aggregate packs
  // them. (A word puts element i at i times the element's bits: where the
  // elements' bits follow the parameter, every element at its own run-time
  // offset -- a shift of the whole word to read or write one, at each
  // value's offsets.) A word is made where something reads the aggregate as
  // bits, of the elements concatenated.
  DenseMap<Value, SmallVector<Value>> elementsOf;
  /// Registers split into elements: the old register and each element's
  /// path of indices and register, their operands set once all is made.
  SmallVector<std::pair<seq::FirRegOp, SmallVector<std::pair<SmallVector<unsigned>, seq::FirRegOp>>>>
      splits;

  /// Whether every element of `type`, at any depth of aggregates, is of bits
  /// (a union is its bits: one element).
  static bool ofBits(Type type) {
    if (isa<IntegerType>(type))
      return bitsOf(type) > 0;
    if (isUnion(type))
      return true;
    if (!isAgg(type))
      return false;
    for (unsigned i = 0; i < count(type); ++i)
      if (!ofBits(typeAt(type, i)))
        return false;
    return true;
  }
  /// A value of `type` from bits.
  Value as(ImplicitLocOpBuilder &b, Value bits, Type type) {
    return bits.getType() == type ? bits : hw::BitcastOp::create(b, type, bits).getResult();
  }
  /// The elements of an aggregate that `w`, its word, holds.
  SmallVector<Value> fromWord(ImplicitLocOpBuilder &b, Value w, Type type) {
    SmallVector<Value> out;
    for (unsigned i = 0; i < count(type); ++i) {
      Type et = typeAt(type, i);
      out.push_back(bitsOf(et) ? as(b, b.createOrFold<comb::ExtractOp>(b.getIntegerType(bitsOf(et)), w,
                                                                       offsetAt(type, i)),
                                   et)
                               : as(b, constant(b, APInt(1u, 0u).trunc(0)), et));
    }
    return out;
  }
  /// An aggregate of `type` made of `list`.
  Value make(ImplicitLocOpBuilder &b, Type type, ArrayRef<Value> list) {
    Value made;
    if (isArray(type)) {
      // (Element 0 is the array_create's last operand.)
      SmallVector<Value> operands(list.rbegin(), list.rend());
      made = hw::ArrayCreateOp::create(b, operands);
    } else {
      made = hw::StructCreateOp::create(b, type, list);
    }
    elementsOf[made] = SmallVector<Value>(list);
    return made;
  }
  /// The element at `path` of `v`.
  Value at(Value v, ArrayRef<unsigned> path) {
    for (unsigned i : path)
      v = elements(v)[i];
    return v;
  }
  /// A register of the aggregate type `type` from its element registers
  /// (made here, at `path`, named `name` and the path), as a list of them.
  Value split(ImplicitLocOpBuilder &b, seq::FirRegOp reg, Type type, const std::string &name,
              SmallVector<unsigned> &path, SmallVector<std::pair<SmallVector<unsigned>, seq::FirRegOp>> &made) {
    if (!isAgg(type)) {
      Value zero = constant(b, APInt::getZero(bitsOf(type)));
      auto nameAttr = b.getStringAttr(name);
      seq::FirRegOp fresh =
          reg.getReset() ? seq::FirRegOp::create(b, zero, reg.getClk(), nameAttr, reg.getReset(), zero,
                                                 hw::InnerSymAttr(), reg.getIsAsync())
                         : seq::FirRegOp::create(b, zero, reg.getClk(), nameAttr);
      made.push_back({path, fresh});
      // (A union element: a register of its bits, read as the union.)
      return as(b, fresh, type);
    }
    SmallVector<Value> list;
    for (unsigned i = 0; i < count(type); ++i) {
      path.push_back(i);
      std::string sub = isArray(type) ? name + "[" + std::to_string(i) + "]"
                                      : name + "." + structType(type).getElements()[i].name.str();
      list.push_back(split(b, reg, typeAt(type, i), sub, path, made));
      path.pop_back();
    }
    return make(b, type, list);
  }
  /// One of `list` by a run-time index: each where the index equals its
  /// number, ORed (an index past the list reads zeros).
  Value pick(ImplicitLocOpBuilder &b, Value index, ArrayRef<Value> list, Type type) {
    unsigned ib = bitsOf(index.getType()), each = bitsOf(type);
    Value zero = constant(b, APInt::getZero(each));
    SmallVector<Value> terms;
    for (unsigned i = 0; i < list.size() && (ib >= 32 || i < (1u << ib)); ++i) {
      Value is = comb::ICmpOp::create(b, comb::ICmpPredicate::eq, index, constant(b, APInt(ib, i)));
      terms.push_back(comb::MuxOp::create(b, is, bits(list[i]), zero));
    }
    Value made = terms.empty()      ? zero
                 : terms.size() == 1 ? terms[0]
                                     : comb::OrOp::create(b, ValueRange(terms), false).getResult();
    return as(b, made, type);
  }
  /// A union member's bits: at its offset of the union's.
  Value member(ImplicitLocOpBuilder &b, hw::UnionExtractOp op) {
    auto field = hw::type_cast<hw::UnionType>(op.getInput().getType()).getElements()[op.getFieldIndex()];
    Value from = bits(op.getInput());
    unsigned w = bitsOf(op.getType()), total = bitsOf(from.getType()), at = unsigned(field.offset);
    if (!w)
      return as(b, constant(b, APInt(1u, 0u).trunc(0)), op.getType());
    Value got = at + w <= total ? b.createOrFold<comb::ExtractOp>(b.getIntegerType(w), from, at)
                                : constant(b, APInt::getZero(w));
    return as(b, got, op.getType());
  }
  /// `v`, or the element it reads where it is a field of a struct (a read
  /// this pass replaces by that element, perhaps only later: what is kept
  /// here is the element).
  Value read(Value v) {
    while (auto extract = v.getDefiningOp<hw::StructExtractOp>()) {
      if (!isStruct(extract.getInput().getType()))
        break;
      v = elements(extract.getInput())[extract.getFieldIndex()];
    }
    return v;
  }
  /// The elements of the aggregate `v`.
  SmallVector<Value> elements(Value v) {
    if (auto it = elementsOf.find(v); it != elementsOf.end())
      return it->second;
    auto *op = v.getDefiningOp();
    ImplicitLocOpBuilder b(op ? op->getLoc() : module.getLoc(), module.getBodyBlock()->getTerminator());
    Type type = v.getType();
    unsigned n = count(type);
    Type et = isArray(type) ? typeAt(type, 0) : Type();
    auto fixedIndex = [](Value index, uint64_t &k) {
      if (!bitsOf(index.getType())) {
        k = 0;
        return true;
      }
      auto c = index.getDefiningOp<hw::ConstantOp>();
      if (c)
        k = c.getValue().getZExtValue();
      return bool(c);
    };
    SmallVector<Value> list;
    uint64_t k = 0;
    if (!op) {
    } else if (auto reg = dyn_cast<seq::FirRegOp>(op); reg && !reg.getPresetAttr() && ofBits(type)) {
      SmallVector<std::pair<SmallVector<unsigned>, seq::FirRegOp>> made;
      SmallVector<unsigned> path;
      Value whole = split(b, reg, type, reg.getName().str(), path, made);
      list = elementsOf[whole];
      splits.push_back({reg, std::move(made)});
      dead.push_back(op);
    } else if (auto create = dyn_cast<hw::ArrayCreateOp>(op)) {
      for (Value input : llvm::reverse(create.getInputs()))
        list.push_back(read(input));
    } else if (auto create = dyn_cast<hw::StructCreateOp>(op)) {
      for (Value input : create.getInput())
        list.push_back(read(input));
    } else if (auto concat = dyn_cast<hw::ArrayConcatOp>(op)) {
      for (Value input : llvm::reverse(concat.getInputs()))
        llvm::append_range(list, elements(input));
    } else if (auto get = dyn_cast<hw::ArrayGetOp>(op); get && fixedIndex(get.getIndex(), k)) {
      auto from = elements(get.getInput());
      if (k < from.size())
        llvm::append_range(list, elements(from[k]));
    } else if (auto get = dyn_cast<hw::ArrayGetOp>(op)) {
      SmallVector<Value> from(elements(get.getInput()));
      list = fromWord(b, pick(b, get.getIndex(), from, b.getIntegerType(bitsOf(type))), type);
    } else if (auto extract = dyn_cast<hw::StructExtractOp>(op)) {
      Value field = elements(extract.getInput())[extract.getFieldIndex()];
      list = elements(field);
    } else if (auto extract = dyn_cast<hw::UnionExtractOp>(op)) {
      list = fromWord(b, bits(member(b, extract)), type);
    } else if (auto slice = dyn_cast<hw::ArraySliceOp>(op); slice && fixedIndex(slice.getLowIndex(), k)) {
      auto from = elements(slice.getInput());
      for (unsigned i = 0; i < n; ++i)
        list.push_back(k + i < from.size() ? from[k + i] : as(b, constant(b, APInt::getZero(bitsOf(et))), et));
    } else if (auto slice = dyn_cast<hw::ArraySliceOp>(op)) {
      // (At a run-time low index: each element picked at the index plus
      // its number.)
      SmallVector<Value> from(elements(slice.getInput()));
      Value low = slice.getLowIndex();
      unsigned ib = bitsOf(low.getType()) + llvm::Log2_32_Ceil(n + 1);
      Value wide = b.createOrFold<comb::ConcatOp>(constant(b, APInt::getZero(ib - bitsOf(low.getType()))), low);
      for (unsigned i = 0; i < n; ++i)
        list.push_back(pick(b, i ? comb::AddOp::create(b, wide, constant(b, APInt(ib, i))).getResult() : wide,
                            from, et));
    } else if (auto inject = dyn_cast<hw::ArrayInjectOp>(op)) {
      list = elements(inject.getInput());
      Value index = inject.getIndex();
      if (fixedIndex(index, k)) {
        if (k < list.size())
          list[k] = inject.getElement();
      } else {
        // (At a run-time index: each element where the index is its number.)
        unsigned ib = bitsOf(index.getType());
        for (unsigned i = 0; i < list.size() && (ib >= 32 || i < (1u << ib)); ++i)
          list[i] = comb::MuxOp::create(
              b, comb::ICmpOp::create(b, comb::ICmpPredicate::eq, index, constant(b, APInt(ib, i))),
              inject.getElement(), list[i]);
      }
    } else if (auto inject = dyn_cast<hw::StructInjectOp>(op)) {
      list = elements(inject.getInput());
      list[inject.getFieldIndex()] = inject.getNewValue();
    } else if (auto mux = dyn_cast<comb::MuxOp>(op)) {
      auto t = elements(mux.getTrueValue());
      SmallVector<Value> f(elements(mux.getFalseValue()));
      for (unsigned i = 0; i < n; ++i)
        list.push_back(comb::MuxOp::create(b, mux.getCond(), t[i], f[i], mux.getTwoState()));
    } else if (auto cast = dyn_cast<hw::BitcastOp>(op);
               cast && (isa<IntegerType>(cast.getInput().getType()) || isAgg(cast.getInput().getType()) ||
                        isUnion(cast.getInput().getType()))) {
      list = fromWord(b, bits(cast.getInput()), type);
    } else if (auto aggregate = dyn_cast<hw::AggregateConstantOp>(op)) {
      APInt value;
      if (flatten(aggregate.getFields(), type, value))
        list = fromWord(b, constant(b, value), type);
    }
    if (list.size() == n && op && !isa<seq::FirRegOp>(op))
      dead.push_back(op);
    if (list.size() != n) {
      // (Another operation, a port: its bits.)
      Value w = hw::BitcastOp::create(b, b.getIntegerType(bitsOf(type)), v);
      words[v] = w;
      list = fromWord(b, w, type);
    }
    elementsOf[v] = list;
    return list;
  }

  /// The word of the aggregate `v`: its elements' bits, as a bitcast has
  /// them.
  Value word(Value v) {
    if (auto it = words.find(v); it != words.end())
      return it->second;
    auto list = elements(v);
    // (Another operation's, a port's: read through a bitcast.)
    if (auto it = words.find(v); it != words.end())
      return it->second;
    auto *op = v.getDefiningOp();
    ImplicitLocOpBuilder b(op ? op->getLoc() : module.getLoc(), module.getBodyBlock()->getTerminator());
    SmallVector<Value> parts;
    if (isArray(v.getType())) {
      for (Value e : llvm::reverse(list))
        parts.push_back(bits(e));
    } else {
      for (Value e : list)
        if (bitsOf(e.getType()))
          parts.push_back(bits(e));
    }
    return words[v] = b.createOrFold<comb::ConcatOp>(parts);
  }

  void run() {
    auto *body = module.getBodyBlock();
    SmallVector<Operation *> ops;
    for (auto &op : *body)
      ops.push_back(&op);
    // Each reader of an array that is not itself a word: an element read is
    // bits of the word, anything else reads the word through a bitcast.
    for (auto *op : ops) {
      bool makes = llvm::any_of(op->getResultTypes(), isAgg);
      bool known = isa<hw::ArrayCreateOp, hw::ArrayConcatOp, hw::ArrayGetOp, hw::ArraySliceOp,
                       hw::ArrayInjectOp, hw::AggregateConstantOp, hw::StructCreateOp, hw::StructInjectOp>(op) ||
                   (isa<hw::StructExtractOp>(op) && isStruct(op->getOperand(0).getType())) ||
                   (isa<hw::UnionExtractOp>(op) && isUnion(op->getOperand(0).getType())) ||
                   (isa<comb::MuxOp>(op) && makes) ||
                   (isa<seq::FirRegOp>(op) && makes && !cast<seq::FirRegOp>(op).getPresetAttr()) ||
                   (isa<hw::BitcastOp>(op) && makes &&
                    (isa<IntegerType>(op->getOperand(0).getType()) || isAgg(op->getOperand(0).getType()) ||
                     isUnion(op->getOperand(0).getType())));
      if (known && makes && op->getNumResults() == 1)
        continue;
      ImplicitLocOpBuilder b(op->getLoc(), op);
      // (A read of a field, a member, the fields of a struct: the elements.)
      auto replace = [&](Value from, Value made) {
        if (auto name = op->getAttr("sv.namehint"))
          if (auto *fresh = made.getDefiningOp(); fresh && !fresh->hasAttr("sv.namehint") &&
                                                  !isa<hw::ConstantOp>(fresh))
            fresh->setAttr("sv.namehint", name);
        from.replaceAllUsesWith(made);
      };
      if (auto extract = dyn_cast<hw::StructExtractOp>(op); extract && isStruct(extract.getInput().getType())) {
        replace(extract, elements(extract.getInput())[extract.getFieldIndex()]);
        dead.push_back(op);
        continue;
      }
      if (auto explode = dyn_cast<hw::StructExplodeOp>(op); explode && isStruct(explode.getInput().getType())) {
        auto list = elements(explode.getInput());
        for (unsigned i = 0; i < explode.getNumResults(); ++i)
          explode->getResult(i).replaceAllUsesWith(list[i]);
        dead.push_back(op);
        continue;
      }
      if (auto extract = dyn_cast<hw::UnionExtractOp>(op); extract && isUnion(extract.getInput().getType())) {
        replace(extract, member(b, extract));
        dead.push_back(op);
        continue;
      }
      if (auto get = dyn_cast<hw::ArrayGetOp>(op); get && isArray(get.getInput().getType())) {
        Value input = get.getInput();
        SmallVector<Value> list(elements(input));
        Value index = get.getIndex();
        auto fixed = index.getDefiningOp<hw::ConstantOp>();
        uint64_t k = !bitsOf(index.getType()) ? 0 : fixed ? fixed.getValue().getZExtValue() : ~0ull;
        Value made = k == ~0ull       ? pick(b, index, list, get.getType())
                     : k < list.size() ? list[k]
                                       : as(b, constant(b, APInt::getZero(bitsOf(get.getType()))),
                                            get.getType());
        if (auto name = op->getAttr("sv.namehint"))
          if (auto *fresh = made.getDefiningOp(); fresh && !fresh->hasAttr("sv.namehint") &&
                                                  !isa<hw::ConstantOp>(fresh))
            fresh->setAttr("sv.namehint", name);
        get.replaceAllUsesWith(made);
        dead.push_back(op);
        continue;
      }
      if (auto cast = dyn_cast<hw::BitcastOp>(op);
          cast && isa<IntegerType>(cast.getType()) && isAgg(cast.getInput().getType())) {
        cast.replaceAllUsesWith(word(cast.getInput()));
        dead.push_back(op);
        continue;
      }
      for (auto &operand : op->getOpOperands()) {
        Value v = operand.get();
        if (!isAgg(v.getType()))
          continue;
        // (An array this pass leaves as it is: read as it is.)
        auto *def = v.getDefiningOp();
        if (!def || (words.count(v) && isa<hw::BitcastOp>(words[v].getDefiningOp()) &&
                     words[v].getDefiningOp()->getOperand(0) == v))
          continue;
        Value w = word(v);
        if (auto back = w.getDefiningOp<hw::BitcastOp>(); back && back.getInput() == v)
          continue;
        operand.set(hw::BitcastOp::create(b, v.getType(), w));
      }
    }
    for (unsigned i = 0; i < splits.size(); ++i)
      for (auto &[path, fresh] : splits[i].second) {
        fresh->setOperand(0, bits(at(splits[i].first.getNext(), path)));
        if (splits[i].first.getReset())
          fresh->setOperand(3, bits(at(splits[i].first.getResetValue(), path)));
      }
    // What is left of the arrays: what only the arrays themselves read (a
    // register through its own next value).
    llvm::SmallPtrSet<Operation *, 16> gone(dead.begin(), dead.end());
    bool changed = true;
    while (changed) {
      changed = false;
      for (auto *op : dead)
        if (gone.count(op) &&
            llvm::any_of(op->getUsers(), [&](Operation *user) { return !gone.count(user); })) {
          gone.erase(op);
          changed = true;
        }
    }
    for (auto *op : gone)
      op->dropAllReferences();
    for (auto *op : gone)
      op->erase();
    // Element registers that no output, effect or other state reads (an
    // element that every later stage writes before it reads it: the stage
    // registers of a chain that the rest pass through) cannot change what
    // the model does: gone, with the logic that only they read.
    llvm::DenseSet<Operation *> mine, live;
    for (auto &split : splits)
      for (auto &[path, fresh] : split.second) {
        mine.insert(fresh);
        elementNames.push_back(fresh.getName().str());
      }
    SmallVector<Operation *> todo;
    for (auto &op : *body)
      if (!mine.count(&op) &&
          !(isMemoryEffectFree(&op) && op.getNumResults() > 0 &&
            !isa<seq::FirRegOp, seq::FirMemOp, seq::FirMemReadOp, hw::InstanceOp>(op)))
        todo.push_back(&op);
#ifdef FOLDSIM_PROFILE
    // (FOLDSIM_PROFILE: a sampled observer's element -- a lifted counter of
    // a struct type, a field each -- is the profile's, whatever reads it.)
    for (auto *op : mine)
      if (auto obs = foldsim::observerOf(op); obs && obs->sampled())
        todo.push_back(op);
#endif
    for (auto *op : todo)
      live.insert(op);
    while (!todo.empty()) {
      auto *op = todo.pop_back_val();
      for (Value v : op->getOperands())
        if (auto *def = v.getDefiningOp(); def && live.insert(def).second)
          todo.push_back(def);
    }
    if (llvm::any_of(mine, [&](Operation *op) { return !live.count(op); })) {
      SmallVector<Operation *> unread;
      for (auto &op : *body)
        if (!live.count(&op))
          unread.push_back(&op);
      for (auto *op : unread)
        op->dropAllReferences();
      for (auto *op : unread)
        op->erase();
    }
    // (Arrays made here that nothing reads: lists of elements read one by one.)
    for (bool more = true; more;) {
      more = false;
      for (auto &op : llvm::make_early_inc_range(llvm::reverse(*body)))
        if (op.use_empty() &&
            llvm::any_of(op.getResultTypes(), [](Type t) { return isAgg(t) || isUnion(t); }) &&
            isa<hw::ArrayCreateOp, hw::ArrayConcatOp, hw::ArrayGetOp, hw::ArraySliceOp, hw::ArrayInjectOp,
                hw::AggregateConstantOp, hw::BitcastOp, comb::MuxOp, hw::StructCreateOp, hw::StructInjectOp,
                hw::StructExtractOp, hw::UnionExtractOp, hw::UnionCreateOp>(op)) {
          op.erase();
          more = true;
        }
    }
  }

  /// The module's arrays and structs on its ports as words, and every
  /// instance of it in `holder` cast at its ports (a bitcast: the same bits).
  /// A port is then bits as an integer port is: an entry or a field whose
  /// bits follow the parameter (an index of $clog2(N) bits in each of K
  /// entries, a tag's field), or an entry of one bit that a value writes as
  /// a plain bit, is a word of fewer bits
  /// there, its relation to the widest the word's (the low bits the value's,
  /// zeros above) -- which the model's own reads of the entries keep, being
  /// reads of the word at offsets that follow the parameter, as any field's.
  void ports(ModuleOp holder) {
    auto *ctx = module.getContext();
    auto *body = module.getBodyBlock();
    auto modTy = module.getHWModuleType();
    SmallVector<hw::ModulePort> all(modTy.getPorts().begin(), modTy.getPorts().end());
    bool any = false;
    unsigned argNo = 0, resultNo = 0;
    auto output = cast<hw::OutputOp>(body->getTerminator());
    for (auto &port : all) {
      bool out = port.dir == hw::ModulePort::Direction::Output;
      unsigned at = out ? resultNo++ : argNo++;
      if (!isAgg(port.type))
        continue;
      any = true;
      Type array = port.type;
      auto word = IntegerType::get(ctx, bitsOf(array));
      port.type = word;
      if (out) {
        ImplicitLocOpBuilder b(output.getLoc(), output);
        Value v = output.getOperand(at);
        auto cast = v.getDefiningOp<hw::BitcastOp>();
        output.setOperand(at, cast && cast.getInput().getType() == word
                                  ? cast.getInput()
                                  : hw::BitcastOp::create(b, word, v).getResult());
        continue;
      }
      BlockArgument arg = body->getArgument(at);
      SmallVector<OpOperand *> uses;
      for (auto &use : arg.getUses())
        uses.push_back(&use);
      arg.setType(word);
      ImplicitLocOpBuilder b(module.getLoc(), body, body->begin());
      Value back;
      for (auto *use : uses) {
        if (auto cast = dyn_cast<hw::BitcastOp>(use->getOwner()); cast && cast.getType() == word) {
          cast.replaceAllUsesWith(Value(arg));
          cast.erase();
          continue;
        }
        if (!back)
          back = hw::BitcastOp::create(b, array, arg);
        use->set(back);
      }
    }
    if (!any)
      return;
    module.setHWModuleType(hw::ModuleType::get(ctx, all));
    SmallVector<hw::InstanceOp> instances;
    holder.walk([&](hw::InstanceOp instance) {
      if (instance.getModuleName() == module.getModuleName())
        instances.push_back(instance);
    });
    for (auto old : instances) {
      ImplicitLocOpBuilder b(old.getLoc(), old);
      SmallVector<Value> operands;
      for (auto v : old.getOperands())
        operands.push_back(isAgg(v.getType())
                               ? hw::BitcastOp::create(b, b.getIntegerType(bitsOf(v.getType())), v)
                                     .getResult()
                               : v);
      auto fresh = hw::InstanceOp::create(b, module, old.getInstanceNameAttr(), operands,
                                          old.getParametersAttr(), old.getInnerSymAttr());
      fresh->setDiscardableAttrs(old->getDiscardableAttrDictionary());
      for (unsigned r = 0; r < old.getNumResults(); ++r) {
        Value v = fresh.getResult(r);
        if (old.getResult(r).getType() != v.getType())
          v = hw::BitcastOp::create(b, old.getResult(r).getType(), v);
        old.getResult(r).replaceAllUsesWith(v);
      }
      old.erase();
    }
  }
};

struct Generalizer {
  Generalizer(hw::HWModuleOp base, StringRef param, StringRef port)
      : base(base), param(param), port(port),
        b(base.getLoc(), base.getBodyBlock()->getTerminator()) {}

  hw::HWModuleOp base;
  StringRef param, port;
  ImplicitLocOpBuilder b;
  /// Whether a read of read latency one or more ends the walk (and its
  /// address is taken after): where an elaboration's logic loops through
  /// such a read's data back into its address (`loopsThroughReads`). Else
  /// the walk goes through it as through logic, in the order the run-time
  /// inputs have always been numbered in.
  bool deferReads = false;
  /// The elaborations (0: `base`, rewritten in place) and the parameter's
  /// value at each.
  SmallVector<hw::HWModuleOp> mods;
  SmallVector<uint64_t> keys;
  unsigned E() const { return mods.size(); }

  /// The first refusal.
  std::string error;
  /// What is being generated (an output, a register's next value), for it.
  std::string root;
  bool fail(const Twine &why) {
    if (error.empty())
      error = (why + " (from " + root + ")").str();
    return false;
  }
  /// `select`: where the elaborations are not one logic, each class of them
  /// its own, chosen by a run-time flag.
  bool select = false;
  /// The elaborations of the node being made (a tuple under `select` may be
  /// of some of them: the others' entries null), and the node's values there.
  SmallVector<unsigned> at;
  /// `t` (of the elaborations `at`) differs at its entry `e`.
  bool differs(const Tuple &t, unsigned e, const Twine &how = "") {
    return fail(param + "=" + Twine(keys[at[e]]) + ": " + show(t[e]) + " where " + param +
                "=" + Twine(keys[at[0]]) + " has " + show(t[0]) + how);
  }

  /// The node of each tuple (by its peeled values).
  using Key = std::vector<const void *>;
  std::map<Key, Value> memo;
  std::set<Key> open;
  static Tuple peeled(const Tuple &t) {
    Tuple out;
    for (auto v : t)
      out.push_back(peel(v));
    return out;
  }
  static Key keyOf(const Tuple &t) {
    Key key;
    for (auto v : t)
      key.push_back(peel(v).getAsOpaquePointer());
    return key;
  }
  /// The entries of `t` that are (the elaborations in `es`).
  static Tuple present(const Tuple &t, SmallVectorImpl<unsigned> *es = nullptr) {
    Tuple out;
    for (auto [e, v] : llvm::enumerate(t))
      if (v) {
        out.push_back(v);
        if (es)
          es->push_back(unsigned(e));
      }
    return out;
  }

  /// The run-time inputs, by their values at the elaborations.
  struct Input {
    std::string name;
    SmallVector<APInt> values;
    Value arg;
    unsigned uses = 0;
    std::string role;
    /// The elaborations at which a node reads it (elsewhere: any number).
    llvm::BitVector known;
  };
  std::vector<Input> inputs;
  /// What follows the parameter, for the report.
  llvm::json::Array moved;
  unsigned masks = 0, shifts = 0, wraps = 0, selects = 0, signs = 0;

  /// The state of each elaboration that a tuple holds, and its tuple: a
  /// register or a memory is one node's.
  SmallVector<DenseMap<Operation *, Key>> stateOf;
  /// The registers and memory writes whose operands are still to generate.
  struct Pending {
    /// A register's tuple (or a read's of latency 1 or more, `made` the
    /// read), or each elaboration's write port.
    Tuple regs;
    SmallVector<Operation *> writes;
    Operation *made;
    /// The elaborations the state is of (`writes` by them).
    SmallVector<unsigned> es;
    /// A write's memory.
    Tuple mem = {};
  };
  std::vector<Pending> pending;

  // -- Building blocks ------------------------------------------------------

  Value constant(const APInt &value) { return hw::ConstantOp::create(b, value); }
  Value zext(Value v, unsigned width) {
    unsigned w = unsigned(widthOf(v));
    if (w == width)
      return v;
    // (A node of more bits than its reader has at the reader's values: state
    // or an input that classes of the values share, zeros above their bits.)
    if (w > width) {
      assert(select && "a node wider than its use");
      return b.createOrFold<comb::ExtractOp>(b.getIntegerType(width), v, 0);
    }
    return b.createOrFold<comb::ConcatOp>(constant(APInt::getZero(width - w)), v);
  }
  /// The node of `t`, at `width` bits (for another type, as it is).
  Value val(const Tuple &t, int width) {
    Key key = keyOf(t);
    Value v = memo.at(key);
    if (dry && !quiet)
      whole(t);
    // (A word kept in a layout, read as a number: low-packed, made once.)
    if (const Layout *l = layoutOf(key)) {
      auto [it, fresh] = packedOf.try_emplace(key);
      if (fresh)
        packedOf[key] = relaid(t, v, l, nullptr);
      v = packedOf[key];
    }
    return width < 0 ? v : zext(v, unsigned(width));
  }
  /// Each elaboration's bits of `t` as it stands, and without its zeros.
  SmallVector<int> widths(const Tuple &t) {
    SmallVector<int> out;
    for (auto v : t)
      if (v)
        out.push_back(widthOf(v));
    return out;
  }
  static bool varies(ArrayRef<int> w) {
    return llvm::any_of(w, [&](int x) { return x != w[0]; });
  }
  static int most(ArrayRef<int> w) { return *llvm::max_element(w); }

  /// A number that is `values[e]` at elaboration e, at `width` bits: a
  /// constant if they are one number, else a run-time input.
  Value runtime(ArrayRef<APInt> values, unsigned width, StringRef role) {
    unsigned active = 1;
    for (auto &v : values)
      active = std::max(active, v.getActiveBits());
    SmallVector<APInt> numbers;
    for (auto &v : values)
      numbers.push_back(v.zextOrTrunc(active));
    if (llvm::all_of(numbers, [&](const APInt &v) { return v == numbers[0]; }))
      return constant(values[0].zextOrTrunc(width));
    // (The node's elaborations alone: at another value nothing reads the
    // number, and an input that agrees where it is read serves.)
    assert(numbers.size() == at.size());
    // (FOLDSIM_LAYOUT_ROLES, for pricing only: an input a role, and the
    // selects' roles by what they select.)
    static bool apart = ::getenv("FOLDSIM_LAYOUT_ROLES");
    auto agrees = [&](Input &in) {
      if (in.values[0].getBitWidth() != active || (apart && in.role != role))
        return false;
      for (unsigned i = 0; i < at.size(); ++i)
        if (in.known.test(at[i]) && in.values[at[i]] != numbers[i])
          return false;
      return true;
    };
    auto found = llvm::find_if(inputs, [&](Input &in) {
      return agrees(in) && llvm::all_of(at, [&](unsigned e) { return in.known.test(e); });
    });
    if (found == inputs.end())
      found = llvm::find_if(inputs, agrees);
    if (found != inputs.end()) {
      for (unsigned i = 0; i < at.size(); ++i) {
        found->values[at[i]] = numbers[i];
        found->known.set(at[i]);
      }
    } else {
      Input in;
      in.name = (param + "_k" + Twine(inputs.size())).str();
      in.values.assign(E(), numbers[0]);
      in.known.resize(E());
      for (unsigned i = 0; i < at.size(); ++i) {
        in.values[at[i]] = numbers[i];
        in.known.set(at[i]);
      }
      in.arg = base.appendInput(in.name, b.getIntegerType(active)).second;
      in.role = role.str();
      inputs.push_back(std::move(in));
      found = std::prev(inputs.end());
    }
    ++found->uses;
    return zext(found->arg, width);
  }
  /// As `runtime`, the bits that are one number at every elaboration
  /// constants and each run of the others a run-time input of its own: an
  /// AND or a select with it is logic at those bits alone. (With `select`:
  /// without it a held-out value gives each input a whole number.)
  Value runtimeBits(ArrayRef<APInt> values, unsigned width, StringRef role) {
    if (!select)
      return runtime(values, width, role);
    APInt differ = APInt::getZero(width);
    for (auto &v : values)
      differ |= v.zextOrTrunc(width) ^ values[0].zextOrTrunc(width);
    if (differ.isZero())
      return constant(values[0].zextOrTrunc(width));
    SmallVector<Value> parts;
    for (unsigned high = width; high > 0;) {
      bool varying = differ[high - 1];
      unsigned low = high - 1;
      while (low > 0 && differ[low - 1] == varying)
        --low;
      if (!varying) {
        parts.push_back(constant(values[0].zextOrTrunc(width).extractBits(high - low, low)));
      } else {
        SmallVector<APInt> piece;
        for (auto &v : values)
          piece.push_back(v.zextOrTrunc(width).extractBits(high - low, low));
        parts.push_back(runtime(piece, high - low, role));
      }
      high = low;
    }
    return b.createOrFold<comb::ConcatOp>(parts);
  }
  /// `v` of w[e] bits (zeros above) with its top bit extended over the bits
  /// above: (v XOR s) - s, s the top bit's weight at the value.
  Value signExtended(Value v, ArrayRef<int> w) {
    if (!varies(w))
      return v;
    unsigned width = unsigned(widthOf(v));
    ++signs;
    Value top = runtime(signTops(w, width), width, "sign");
    return comb::SubOp::create(b, comb::XorOp::create(b, v, top), top);
  }
  /// The weight of the top bit of w[e] bits, at `width` bits.
  static SmallVector<APInt> signTops(ArrayRef<int> w, unsigned width) {
    SmallVector<APInt> tops;
    for (int x : w)
      tops.push_back(APInt::getOneBitSet(width, unsigned(x) - 1));
    return tops;
  }
  /// A signed predicate's unsigned one.
  static comb::ICmpPredicate unsignedOf(comb::ICmpPredicate p) {
    switch (p) {
    case comb::ICmpPredicate::slt:
      return comb::ICmpPredicate::ult;
    case comb::ICmpPredicate::sle:
      return comb::ICmpPredicate::ule;
    case comb::ICmpPredicate::sgt:
      return comb::ICmpPredicate::ugt;
    case comb::ICmpPredicate::sge:
      return comb::ICmpPredicate::uge;
    default:
      return p;
    }
  }
  /// `v` AND a mask of w[e] ones, if w follows the parameter.
  Value masked(Value v, ArrayRef<int> w) {
    if (!varies(w))
      return v;
    unsigned width = unsigned(widthOf(v));
    // (The mask's bits below the fewest of w are ones at every value and
    // those above the most zeros: constants. The run-time number is the bits
    // between alone, so the AND is logic at those and wiring at the rest.
    // With `select` only: without it a value held out of the range gives its
    // own mask, a whole number, which may have fewer bits than these.)
    unsigned low = select ? std::min(width, unsigned(*llvm::min_element(w))) : 0;
    unsigned high = select ? std::min(width, unsigned(most(w))) : width;
    SmallVector<APInt> ones;
    for (int x : w)
      ones.push_back(APInt::getLowBitsSet(high - low, std::min(width, unsigned(x)) - low));
    ++masks;
    SmallVector<Value> parts;
    if (high < width)
      parts.push_back(constant(APInt::getZero(width - high)));
    parts.push_back(runtime(ones, high - low, "mask"));
    if (low)
      parts.push_back(constant(APInt::getAllOnes(low)));
    return b.createOrFold<comb::AndOp>(v, b.createOrFold<comb::ConcatOp>(parts));
  }

  /// `x` shifted (`left`, else right, logically) by `amounts[e]` at the
  /// node's elaboration e. Where the amounts are few numbers -- no more
  /// than the shifter's stages, the bits of the largest -- a select among
  /// the shifts by each number (each a constant shift: wiring), one
  /// run-time bit a number but the last, in place of a shifter by a
  /// run-time amount (a stage of W muxes per bit of the amount): the same
  /// value at each e, fewer levels and LUTs. With `select` only, where the
  /// values' logic is selected by the value anyway: a range's held-out
  /// value takes an amount guessed from the others' (linear in $clog2 of
  /// the parameter), which a bit a number does not give.
  Value shiftBy(Value x, ArrayRef<APInt> amounts, bool left) {
    unsigned width = unsigned(widthOf(x));
    SmallVector<uint64_t> distinct;
    for (auto &a : amounts) {
      uint64_t n = a.getLimitedValue(width);
      if (!llvm::is_contained(distinct, n))
        distinct.push_back(n);
    }
    unsigned stages = 1;
    for (auto &a : amounts)
      stages = std::max(stages, a.getActiveBits());
    auto by = [&](uint64_t n) -> Value {
      Value amount = constant(APInt(width, std::min<uint64_t>(n, width)));
      return left ? b.createOrFold<comb::ShlOp>(x, amount) : b.createOrFold<comb::ShrUOp>(x, amount);
    };
    if (!select || distinct.size() > stages) {
      Value amount = runtime(amounts, width, "shift");
      return left ? Value(comb::ShlOp::create(b, x, amount)) : Value(comb::ShrUOp::create(b, x, amount));
    }
    if (!dry && distinct.size() > 1 && ::getenv("FOLDSIM_LAYOUT_DEBUG"))
      llvm::errs() << "shift: " << (left ? "left " : "right ") << width << " bits, "
                   << distinct.size() << " amounts, for " << root << " of " << shiftNote << "\n";
    Value made = by(distinct.back());
    for (uint64_t n : llvm::reverse(ArrayRef<uint64_t>(distinct).drop_back())) {
      SmallVector<APInt> flags;
      for (auto &a : amounts)
        flags.push_back(APInt(1, a.getLimitedValue(width) == n));
      made = marked(comb::MuxOp::create(b, runtime(flags, 1, roleOf("select", "shifted")), by(n), made),
                    left ? "SHL" : "SHR");
      bitsShifted += width;
    }
    return made;
  }

  // -- The walk -------------------------------------------------------------

  /// Operand `i` of each elaboration's operation.
  static Tuple operand(const Tuple &t, unsigned i) {
    Tuple out;
    for (auto v : t)
      out.push_back(v ? v.getDefiningOp()->getOperand(i) : Value());
    return out;
  }
  template <class Op>
  static bool allOf(const Tuple &t) {
    return llvm::all_of(t, [](Value v) { return !v || bool(v.getDefiningOp<Op>()); });
  }
  /// The state `op` of elaboration `e` is tuple `key`'s alone.
  bool claim(unsigned e, Operation *op, const Key &key, const Tuple &t) {
    auto [it, fresh] = stateOf[at[e]].try_emplace(op, key);
    if (!fresh && it->second != key)
      return differs(t, e, " (state that two different places of the other read)");
    return true;
  }

  /// The node of tuple `t` (peeled): with `build`, made from its operands'
  /// nodes (in `memo`); without, its operand tuples into `need` -- or, for
  /// state, made at once with its operands pending (the walk ends at it).
  /// False on a refusal.
  bool node(const Tuple &t, bool build, SmallVectorImpl<Tuple> &need);
  bool nodeOf(const Tuple &t, bool build, SmallVectorImpl<Tuple> &need);
  /// Generates the node of `t` and all it reads.
  bool generate(const Tuple &root);
  /// A tuple where one value has a compare of a value with a constant
  /// (`x == c`) and another a bit that is no compare: the import writes the
  /// compare of a one-bit value as the bit (`x == 1`) or its inverse
  /// (`x == 0`), the form of no other value. Each such bit is written as the
  /// compare it is (made once, beside it in its elaboration): the same
  /// function, the tuple then one operation. Else `t`.
  Tuple asCompares(const Tuple &t);
  DenseMap<Value, Value> compareOf;
  /// `select`: operand lists of other lengths at the node's elaborations
  /// (`lists[i]` at `at[i]`) put in the places of the longest: a shorter
  /// list is the longest's first or its last places (`back`: the last,
  /// where neither fits better by what the operands are), in order. A
  /// tuple a place, null where the value has no operand there.
  std::vector<Tuple> aligned(ArrayRef<SmallVector<Value>> lists, bool back);
  /// A run-time bit: whether `place` has an operand at the value (null: at
  /// every one of the node's).
  Value presentAt(const Tuple &place);
  /// Whether the node of `place` is zero at each of the node's values that
  /// has no operand there (a register's bits above that value's), so that
  /// a place whose identity is zero needs no gate.
  bool zeroWhereAbsent(const Tuple &place, unsigned depth = 0);
  /// `v` where `flag`, else `otherwise` (0, all ones or 1: the identity of
  /// the operation that reads the place).
  Value gated(Value v, Value flag, const APInt &otherwise) {
    if (!flag)
      return v;
    return comb::MuxOp::create(b, flag, v, constant(otherwise));
  }
  unsigned gates = 0;
  /// Where the values part into classes, for the report.
  llvm::json::Array parted;
  /// `select`: the classes of one shape that the elaborations of `t` fall
  /// into (`fine`: of one shape and the same bits), in the tuple's order.
  std::vector<Tuple> classes(const Tuple &t, bool fine);
  /// `select`: `t` with the entries it lacks, where it is state or an input
  /// (one at every value) or a tuple already made holds it.
  Tuple complete(const Tuple &t);
  /// The tuples a tuple was split into, and each made tuple by its entries.
  std::map<Key, std::vector<Tuple>> splitOf;
  DenseMap<const void *, std::vector<Key>> tuplesOf;
  /// Per elaboration: the registers and memories by name (a name of one).
  SmallVector<llvm::StringMap<Operation *>> stateNamed;
  /// Per elaboration: each register's and memory's key in `stateNamed`.
  SmallVector<DenseMap<Operation *, std::string>> stateKey;
  /// Per elaboration: the base's input that each argument is.
  SmallVector<DenseMap<unsigned, unsigned>> baseInput;
  Value select2(const Tuple &t);
  bool finishPending();
  bool run();

  /// `ports`: by (elaboration's value, the base's port), the port's name
  /// there where it is another.
  std::map<std::pair<uint64_t, std::string>, std::string> renamed;
  /// `absent`: by (elaboration's value, the base's input), an input that
  /// value's model does not have (inputOf: `kAbsent` there).
  std::set<std::pair<uint64_t, std::string>> absent;
  static constexpr unsigned kAbsent = ~0u;
  /// Per elaboration: the input (its argument) and the output of it that
  /// each of the base's is.
  SmallVector<SmallVector<unsigned>> inputOf, outputOf;
  bool pairPorts();

  // -- Layouts (`layout`) ---------------------------------------------------
  //
  // Low-packed (N = zext(n)), a field above one whose bits follow the
  // parameter is at another offset at each value: put together, stored,
  // switched and taken apart it is a select among shifts at every step. A
  // LAYOUT keeps such a word spread instead: its bits in FIELDS, each field
  // at one place of the model's word at every value where its readers and
  // writers allow, zeros between the fields where a value has fewer bits.
  // The relation of a word laid out so is
  //
  //     N = spread(n): bit i of n, in field f at the value, is bit
  //     pos_f(v) + (i - start_f(v)) of N; every other bit of N is zero.
  //
  // It is decided for whole words before anything is built, on what the
  // walk finds (a first, dry run of it: the same tuples): the words that
  // must be laid out alike are a CLASS (a register, its next and reset
  // values; a mux's arms and result; the operands and the result of AND, OR
  // and XOR; the classes of a parted tuple), and what puts a class's words
  // together, takes them apart, or reads or makes one as a number are its
  // ATTACHMENTS (a concat's operand, an extract, anything else: the whole
  // word). Attachments that meet and keep one distance at every value are
  // one rigid field; one that cannot be rigid with the fields it meets is
  // converted where it is, by the select among shifts it is today. A class
  // is laid out only where that is cheaper than low-packed, by the bits
  // selected. Bitwise operations, muxes, registers and compares for
  // equality are the same on spread words (the map is one to one and the
  // bits between are zero on both sides); everything else reads the word
  // low-packed (`val`), so nothing rests on the analysis but the cost.
  struct Layout {
    /// The model's bits of a word laid out so.
    unsigned bits = 0;
    /// Per field, from the low end, and per elaboration: the field's first
    /// bit in the value's word, its bits there (0: none) and its first bit
    /// in the model's word. The fields of a value are side by side, from
    /// bit 0 up; their places in the model do not meet at any two values.
    std::vector<SmallVector<int, 4>> start, len, pos;
    unsigned fields() const { return unsigned(start.size()); }
  };
  struct Plan {
    std::deque<Layout> layouts;
    std::map<Key, const Layout *> of;
    /// The memories whose rows are in a layout.
    std::map<Key, const Layout *> rows;
    llvm::json::Array report;
  };
  bool layout = false;
  /// The run that only finds the classes and attachments (nothing it builds
  /// is kept), and the plan made of it for the run that builds.
  bool dry = false;
  Plan *plan = nullptr;
  /// Words whose plan could not be kept (a register with a preset).
  std::set<Key> unlaid;
  const Layout *layoutOf(const Key &key) {
    if (!plan || unlaid.count(key))
      return nullptr;
    auto it = plan->of.find(key);
    return it == plan->of.end() ? nullptr : it->second;
  }
  const Layout *layoutOf(const Tuple &t) { return layoutOf(keyOf(t)); }
  const Layout *rowsOf(Operation *mem) { return rowsOf(memoryKey.lookup(mem)); }
  const Layout *rowsOf(const Key &key) {
    if (!plan || unlaid.count(key))
      return nullptr;
    auto it = plan->rows.find(key);
    return it == plan->rows.end() ? nullptr : it->second;
  }
  /// The nodes built in their layout (the dry run: by a rule that would).
  std::set<Key> aware, settled;
  /// The nodes made low-packed and spread after: each with its spread form.
  std::map<Key, std::pair<Value, Value>> spreadOf;
  /// What the dry run records: the words, their classes (a union-find) and
  /// the attachments.
  struct Attach {
    unsigned word;
    /// Per elaboration: the first bit in the word and the bits (0: none).
    SmallVector<int, 4> off, len;
    /// The word attached (a concat's operand, an extract's result); -1 where
    /// the whole word is read or made as a number.
    int other;
  };
  std::vector<Attach> attaches;
  /// Two words compared for equality: read as they are where they are of
  /// one class, as numbers where not.
  std::vector<std::pair<unsigned, unsigned>> compared;
  /// The memories, each with a word of its rows' class (what its ports read
  /// and write: one class), and those not laid out (written by lanes).
  std::map<Key, Tuple> memoryWord;
  std::set<Key> memoryPinned;
  /// The memories made, each by the tuple it was made of (a port may reach
  /// it by another: a tuple of some of the values).
  DenseMap<Operation *, Key> memoryKey;
  /// Whether memories' rows are laid out: not by default
  /// (FOLDSIM_LAYOUT_MEMORIES) -- on design D the rows gain little, and the
  /// check of a memory whose rows are spread (no bit set between the fields,
  /// by every write) does not go through where a row is written from what
  /// another memory reads. A memory is else read and written low-packed.
  bool rowsLaid = ::getenv("FOLDSIM_LAYOUT_MEMORIES");
  /// (Dry.) `data` is read from or written to the memory `mem` (made).
  void rowOf(Operation *mem, const Tuple &data) {
    if (!dry || !rowsLaid || !isWord(data) || isConstant(data))
      return;
    auto [it, fresh] = memoryWord.try_emplace(memoryKey.lookup(mem), data);
    if (!fresh)
      join(it->second, data);
    else
      wordOf(data);
  }
  std::map<Key, unsigned> wordIds;
  std::vector<Key> wordKeys;
  std::vector<SmallVector<int, 4>> wordBits;
  std::vector<unsigned> wordParent;
  std::vector<bool> wordPinned;
  std::vector<std::string> wordNames;
  bool quiet = false;
  unsigned wired = 0, converted = 0;
  /// The bits selected by run-time flags, by what selects them: a shift by
  /// an amount of few numbers, a field moved between two words, a word
  /// moved between layouts, the values' classes of logic.
  uint64_t bitsShifted = 0, bitsMoved = 0, bitsRelaid = 0, bitsParted = 0;
  std::string shiftNote;
  static StringRef roleOf(StringRef role, StringRef fine) {
    static bool apart = ::getenv("FOLDSIM_LAYOUT_ROLES");
    return apart ? fine : role;
  }
  /// (FOLDSIM_LAYOUT_DEBUG: each select marked with what made it and for
  /// what, for a census of the model.)
  Value marked(Value mux, StringRef what) {
    static bool on = ::getenv("FOLDSIM_LAYOUT_DEBUG");
    if (on)
      if (auto *op = mux.getDefiningOp())
        op->setAttr("sv.namehint", b.getStringAttr((what + "|" + root).str()));
    return mux;
  }
  static bool isConstant(const Tuple &t) {
    bool any = false;
    for (Value v : t)
      if (v) {
        if (!peel(v).getDefiningOp<hw::ConstantOp>())
          return false;
        any = true;
      }
    return any;
  }
  /// Copies of one bit at every value.
  static bool isUniform(const Tuple &t) {
    bool any = false;
    for (Value v : t)
      if (v) {
        auto rep = peel(v).getDefiningOp<comb::ReplicateOp>();
        if (!rep || widthOf(rep.getInput()) != 1)
          return false;
        any = true;
      }
    return any;
  }
  unsigned wordOf(const Tuple &t) {
    Key key = keyOf(t);
    auto [it, fresh] = wordIds.try_emplace(key, unsigned(wordKeys.size()));
    if (fresh) {
      wordKeys.push_back(key);
      SmallVector<int, 4> bits;
      for (Value v : t)
        bits.push_back(v ? std::max(widthOf(peel(v)), 0) : 0);
      wordBits.push_back(bits);
      wordParent.push_back(it->second);
      wordPinned.push_back(false);
      wordNames.push_back("");
    }
    return it->second;
  }
  unsigned classOf(unsigned x) {
    while (wordParent[x] != x)
      x = wordParent[x] = wordParent[wordParent[x]];
    return x;
  }
  static bool isWord(const Tuple &t) {
    for (Value v : t)
      if (v && widthOf(peel(v)) > 1)
        return true;
    return false;
  }
  /// (Dry.) `a` and `b` are laid out alike.
  void join(const Tuple &a, const Tuple &b) {
    if (!dry || !isWord(a) || !isWord(b) || isConstant(a) || isConstant(b) || isUniform(a) ||
        isUniform(b))
      return;
    unsigned x = classOf(wordOf(a)), y = classOf(wordOf(b));
    if (x != y)
      wordParent[x] = y;
  }
  /// (Dry.) `t` is read or made whole, as a number.
  void whole(const Tuple &t) {
    if (!dry || !isWord(t) || isConstant(t))
      return;
    unsigned word = wordOf(t);
    attaches.push_back({word, SmallVector<int, 4>(E(), 0), wordBits[word], -1});
  }
  /// (Dry.) `other` is bits [off, off + len) of `word` at each elaboration.
  void attach(const Tuple &word, ArrayRef<int> off, ArrayRef<int> len, const Tuple &other) {
    if (!dry || !isWord(word))
      return;
    unsigned id = wordOf(word);
    attaches.push_back({id, SmallVector<int, 4>(off.begin(), off.end()),
                        SmallVector<int, 4>(len.begin(), len.end()),
                        isConstant(other) ? -1 : int(wordOf(other))});
  }
  void planLayouts(Plan &out);
  bool layoutFrom(ArrayRef<int> total, ArrayRef<SmallVector<int, 4>> off,
                  ArrayRef<SmallVector<int, 4>> len, ArrayRef<SmallVector<int, 4>> eff,
                  ArrayRef<uint64_t> weight, ArrayRef<unsigned> order, Layout &l);

  /// `at` set to the elaborations `t` has (restored after).
  struct AtOf {
    Generalizer &g;
    SmallVector<unsigned> saved;
    AtOf(Generalizer &g, const Tuple &t) : g(g), saved(g.at) {
      g.at.clear();
      present(t, &g.at);
    }
    ~AtOf() { g.at = saved; }
  };
  /// Bits of a word moved from one node to another, at the node's
  /// elaborations (`at`; the arguments by them): bit srcOff + j of the word
  /// that `src` holds in the layout `from` (null: low-packed, of srcBits
  /// bits) is bit dstOff + j of a word in the layout `to`, for j < n (n 0:
  /// `src` is zero at the value). A term for each pair of a field of one and
  /// a field of the other that meet: the source's field moved by the
  /// distance of the two places -- wiring where that is one number at every
  /// value, else a select among the moves -- and ANDed with the bits it
  /// lands on at the value where other bits of the source would land beside.
  struct Term {
    unsigned lo, hi;
    Value v;
  };
  void pieces(Value src, const Layout *from, const Layout *to, ArrayRef<int> srcOff,
              ArrayRef<int> dstOff, ArrayRef<int> n, ArrayRef<int> srcBits, unsigned dstBits,
              SmallVectorImpl<Term> &terms);
  /// The terms as one word of `bits` bits: side by side where they do not
  /// meet, ORed where they do.
  Value assemble(SmallVectorImpl<Term> &terms, unsigned bits);
  SmallVector<int> offsetsAt(int number) { return SmallVector<int>(at.size(), number); }
  SmallVector<int> bitsAt(const Tuple &t) {
    SmallVector<int> out;
    for (unsigned e : at)
      out.push_back(t[e] ? std::max(widthOf(peel(t[e])), 0) : 0);
    return out;
  }
  /// The node of `t`, a word in the layout `from` (null: low-packed), in
  /// the layout `to`.
  Value relaid(const Tuple &t, Value node, const Layout *from, const Layout *to) {
    AtOf scope(*this, t);
    auto n = bitsAt(t);
    unsigned bits = to ? to->bits : unsigned(*llvm::max_element(n));
    SmallVector<Term> terms;
    pieces(node, from, to, offsetsAt(0), offsetsAt(0), n, n, bits, terms);
    return assemble(terms, bits);
  }
  std::map<Key, Value> packedOf;
  std::map<std::pair<Key, const Layout *>, Value> relaidOf;
  /// A number that is values[e] (low-packed) at the node's elaboration e,
  /// in the layout `l`.
  Value laidNumber(ArrayRef<APInt> values, const Layout *l, StringRef role) {
    SmallVector<APInt> laid;
    for (auto [k, value] : llvm::enumerate(values)) {
      APInt out = APInt::getZero(l->bits);
      for (unsigned f = 0; f < l->fields(); ++f) {
        int s = l->start[f][at[k]], n = l->len[f][at[k]], p = l->pos[f][at[k]];
        for (int i = 0; i < n; ++i)
          if (unsigned(s + i) < value.getBitWidth() && value[unsigned(s + i)])
            out.setBit(unsigned(p + i));
      }
      laid.push_back(out);
    }
    return runtimeBits(laid, l->bits, role);
  }
  /// The node of `t` in the layout `l` (null: low-packed, as it is).
  Value raw(const Tuple &t, const Layout *l) {
    Key key = keyOf(t);
    if (!l)
      return val(t, -1);
    auto [it, fresh] = relaidOf.try_emplace({key, l});
    if (!fresh)
      return it->second;
    Value made;
    if (isConstant(t)) {
      AtOf scope(*this, t);
      SmallVector<APInt> values;
      for (unsigned e : at)
        values.push_back(peel(t[e]).getDefiningOp<hw::ConstantOp>().getValue());
      made = laidNumber(values, l, "constant");
    } else if (isUniform(t)) {
      // (Copies of a bit: as many as the layout has, under its ones.)
      AtOf scope(*this, t);
      Value bit = b.createOrFold<comb::ExtractOp>(b.getIntegerType(1), memo.at(key), 0);
      SmallVector<APInt> ones;
      for (int n : bitsAt(t))
        ones.push_back(APInt::getAllOnes(unsigned(std::max(n, 1))));
      made = b.createOrFold<comb::AndOp>(
          b.createOrFold<comb::ReplicateOp>(b.getIntegerType(l->bits), bit),
          laidNumber(ones, l, "mask"));
    } else {
      const Layout *have = layoutOf(key);
      made = have == l ? memo.at(key) : relaid(t, memo.at(key), have, l);
    }
    return relaidOf[{key, l}] = made;
  }
  /// An operand of a node that is the same operation on words laid out: in
  /// the node's layout `l`, or (no layout; the dry run) low-packed at
  /// `width` bits, not counted as read as a number.
  Value in(const Tuple &t, int width, const Layout *l) {
    if (l)
      return raw(t, l);
    bool was = quiet;
    quiet = true;
    Value v = val(t, width);
    quiet = was;
    return v;
  }
  /// Whether the two layouts (null: low-packed) put every bit of the node's
  /// elaborations at one place.
  bool sameCoords(const Layout *x, const Layout *y) {
    if (x == y)
      return true;
    auto runs = [&](const Layout *l, unsigned e) {
      SmallVector<std::array<int, 3>> out;
      if (!l)
        return out;
      for (unsigned f = 0; f < l->fields(); ++f)
        if (l->len[f][e] > 0) {
          // (Fields that are one run of bits there: one.)
          if (!out.empty() && out.back()[0] + out.back()[1] == l->start[f][e] &&
              out.back()[2] + out.back()[1] == l->pos[f][e])
            out.back()[1] += l->len[f][e];
          else
            out.push_back({l->start[f][e], l->len[f][e], l->pos[f][e]});
        }
      return out;
    };
    if (!x || !y)
      return false;
    for (unsigned e : at)
      if (runs(x, e) != runs(y, e))
        return false;
    return true;
  }
};

/// Each port of the base found at every value: by its name (or the one
/// `ports` gives it there), the same direction, the same type or fewer bits.
bool Generalizer::pairPorts() {
  inputOf.assign(E(), {});
  outputOf.assign(E(), {});
  auto ports = base.getPortList();
  for (unsigned e = 0; e < E(); ++e) {
    auto other = mods[e].getPortList();
    llvm::BitVector used(other.size());
    auto at = [&](const Twine &what) {
      error = (param + "=" + Twine(keys[e]) + ": " + what).str();
      return false;
    };
    for (auto &port : ports) {
      std::string name = port.name.getValue().str();
      if (auto it = renamed.find({keys[e], name}); e && it != renamed.end())
        name = it->second;
      auto found = llvm::find_if(other, [&](const hw::PortInfo &p) {
        return p.name.getValue() == name && p.dir == port.dir;
      });
      // (A port the value's model does not have, as `absent` says: no
      // entry there. What reads such an input is gated off at that value,
      // and the check (fit-ports' `left`) refuses a bound model still
      // reading it; such an output is no one's there.)
      if (found == other.end() && e && absent.count({keys[e], port.name.getValue().str()})) {
        (port.isOutput() ? outputOf : inputOf)[e].push_back(kAbsent);
        continue;
      }
      if (found == other.end())
        return at("the model has no port '" + name + "' (port '" + port.name.getValue() +
                  "' of " + param + "=" + Twine(keys[0]) +
                  ": a port that follows the parameter: not supported)");
      if (found->type != port.type) {
        auto wide = dyn_cast<IntegerType>(port.type), narrow = dyn_cast<IntegerType>(found->type);
        if (!wide || !narrow)
          return at("port '" + name + "' is of another type (not of bits: not supported)");
        if (narrow.getWidth() > wide.getWidth())
          return at("port '" + name + "' has " + Twine(narrow.getWidth()) + " bits, more than its " +
                    Twine(wide.getWidth()) + " at " + param + "=" + Twine(keys[0]) +
                    " (a port is the largest value's: not supported)");
      }
      used.set(unsigned(found - other.begin()));
      (port.isOutput() ? outputOf : inputOf)[e].push_back(unsigned(found->argNum));
    }
    if (!used.all())
      return at("port '" + other[unsigned(used.find_first_unset())].name.getValue() +
                "' is no port of " + param + "=" + Twine(keys[0]) +
                " (a port that follows the parameter: not supported)");
  }
  return true;
}

/// The shape of a value: what a class of elaborations has alike at a place.
static std::string shapeOf(Value v, bool fine) {
  std::string text;
  llvm::raw_string_ostream os(text);
  if (isa<BlockArgument>(v))
    return "input";
  auto *op = v.getDefiningOp();
  if (isa<hw::ConstantOp>(op))
    return "constant";
  os << op->getName().getStringRef() << '#' << cast<OpResult>(v).getResultNumber();
  if (auto reg = dyn_cast<seq::FirRegOp>(op)) {
    os << ' ' << reg.getName();
    return text;
  }
  if (auto mem = dyn_cast<seq::FirMemOp>(op)) {
    os << ' ' << mem.getName().value_or("");
    return text;
  }
  // (The fields of a concat and the operands of an operation of any number
  // are put in the places of the value with most: no number in the shape.)
  if (!isa<comb::ConcatOp, comb::AndOp, comb::OrOp, comb::XorOp, comb::AddOp, comb::MulOp>(op))
    os << '/' << op->getNumOperands();
  if (auto icmp = dyn_cast<comb::ICmpOp>(op))
    os << ' ' << unsigned(icmp.getPredicate());
  if (fine) {
    os << ' ' << v.getType();
    for (auto operand : op->getOperands())
      os << ' ' << operand.getType();
    os << ' ' << op->getAttrDictionary();
  }
  return text;
}

/// What a value is, a few operations deep, without its bits: for putting
/// operands of lists of other lengths side by side.
/// (`inputs`: the elaboration's arguments as the base's inputs, so that the
/// same input is alike at every value, whatever its argument's number.)
static llvm::hash_code likeness(Value v, unsigned depth,
                                const DenseMap<unsigned, unsigned> *inputs = nullptr) {
  if (auto arg = dyn_cast<BlockArgument>(v)) {
    if (inputs)
      if (auto it = inputs->find(arg.getArgNumber()); it != inputs->end())
        return llvm::hash_combine(4, it->second);
    return llvm::hash_combine(1, arg.getArgNumber());
  }
  auto *op = v.getDefiningOp();
  if (auto c = dyn_cast<hw::ConstantOp>(op))
    return llvm::hash_combine(2, c.getValue().getActiveBits() <= 64 ? c.getValue().getZExtValue() : 0);
  auto h = llvm::hash_combine(3, op->getName().getStringRef());
  if (auto reg = dyn_cast<seq::FirRegOp>(op))
    return llvm::hash_combine(h, reg.getName());
  if (auto ex = dyn_cast<comb::ExtractOp>(op))
    h = llvm::hash_combine(h, ex.getLowBit());
  if (auto icmp = dyn_cast<comb::ICmpOp>(op))
    h = llvm::hash_combine(h, unsigned(icmp.getPredicate()));
  if (depth)
    for (auto operand : op->getOperands())
      h = llvm::hash_combine(h, likeness(operand, depth - 1, inputs));
  return h;
}

std::vector<Tuple> Generalizer::aligned(ArrayRef<SmallVector<Value>> lists, bool back) {
  unsigned longest = 0;
  for (unsigned i = 1; i < lists.size(); ++i)
    if (lists[i].size() > lists[longest].size())
      longest = i;
  unsigned places = unsigned(lists[longest].size());
  SmallVector<llvm::hash_code> like;
  for (auto v : lists[longest])
    like.push_back(likeness(v, 3, &baseInput[at[longest]]));
  std::vector<Tuple> out(places, Tuple(E()));
  for (unsigned i = 0; i < lists.size(); ++i) {
    unsigned n = unsigned(lists[i].size()), shift = places - n;
    unsigned front = 0, rear = 0;
    for (unsigned k = 0; shift && k < n; ++k) {
      auto h = likeness(lists[i][k], 3, &baseInput[at[i]]);
      front += h == like[k];
      rear += h == like[shift + k];
    }
    unsigned first = rear > front || (rear == front && back) ? shift : 0;
    for (unsigned k = 0; k < n; ++k)
      out[first + k][at[i]] = lists[i][k];
  }
  return out;
}

Value Generalizer::presentAt(const Tuple &place) {
  SmallVector<APInt> flags;
  bool every = true;
  for (unsigned e : at) {
    flags.push_back(APInt(1, bool(place[e])));
    every &= bool(place[e]);
  }
  if (every)
    return {};
  ++gates;
  return runtime(flags, 1, "present");
}

bool Generalizer::zeroWhereAbsent(const Tuple &place, unsigned depth) {
  SmallVector<unsigned> es;
  Tuple p = present(place, &es);
  if (p.empty() || depth > 4)
    return false;
  // Fields side by side: each that is not zeros is zero there.
  if (allOf<comb::ConcatOp>(place)) {
    unsigned n = p[0].getDefiningOp()->getNumOperands();
    if (llvm::any_of(p, [&](Value v) { return v.getDefiningOp()->getNumOperands() != n; }))
      return false;
    for (unsigned i = 0; i < n; ++i) {
      Tuple field = operand(place, i);
      if (llvm::all_of(present(field), [](Value v) {
            auto c = v.getDefiningOp<hw::ConstantOp>();
            return c && c.getValue().isZero();
          }))
        continue;
      if (!zeroWhereAbsent(field, depth + 1))
        return false;
    }
    return true;
  }
  // Bits of a register at one low bit: at a value whose register has no
  // bits there, zeros (its bits above the value's are never written: the
  // check's narrowing proves it per value, from the state it starts in).
  if (allOf<comb::ExtractOp>(place)) {
    unsigned low = cast<comb::ExtractOp>(p[0].getDefiningOp()).getLowBit();
    if (llvm::any_of(p, [&](Value v) {
          return cast<comb::ExtractOp>(v.getDefiningOp()).getLowBit() != low;
        }))
      return false;
    Tuple from = complete(operand(place, 0));
    // (A register in a layout holds other bits there at such a value.)
    if (layoutOf(from))
      return false;
    for (unsigned e : at)
      if (!place[e] && (!from[e] || !from[e].getDefiningOp<seq::FirRegOp>() ||
                        int(low) < widthOf(from[e])))
        return false;
    return true;
  }
  return false;
}

std::vector<Tuple> Generalizer::classes(const Tuple &t, bool fine) {
  std::vector<Tuple> out;
  std::vector<std::string> shapes;
  for (unsigned e = 0; e < E(); ++e) {
    if (!t[e])
      continue;
    std::string shape = shapeOf(t[e], fine);
    unsigned k = unsigned(llvm::find(shapes, shape) - shapes.begin());
    if (k == shapes.size()) {
      shapes.push_back(shape);
      out.push_back(Tuple(E()));
    }
    out[k][e] = t[e];
  }
  return out;
}

Tuple Generalizer::complete(const Tuple &t) {
  SmallVector<unsigned> es;
  Tuple p = present(t, &es);
  if (es.size() == E())
    return t;
  auto ofKey = [](const Key &key) {
    Tuple out;
    for (auto *pointer : key)
      out.push_back(Value::getFromOpaquePointer(pointer));
    return out;
  };
  auto holds = [&](const Key &key) {
    for (unsigned i = 0; i < es.size(); ++i)
      if (key[es[i]] != p[i].getAsOpaquePointer())
        return false;
    return true;
  };
  Tuple out = t;
  // An input: the port it is at every value.
  if (llvm::all_of(p, [](Value v) { return isa<BlockArgument>(v); })) {
    auto first = baseInput[es[0]].find(cast<BlockArgument>(p[0]).getArgNumber());
    if (first == baseInput[es[0]].end())
      return t;
    for (unsigned i = 0; i < es.size(); ++i) {
      auto it = baseInput[es[i]].find(cast<BlockArgument>(p[i]).getArgNumber());
      if (it == baseInput[es[i]].end() || it->second != first->second)
        return t;
    }
    for (unsigned e = 0; e < E(); ++e)
      out[e] = inputOf[e][first->second] == kAbsent
                   ? Value()
                   : mods[e].getBodyBlock()->getArgument(inputOf[e][first->second]);
    return out;
  }
  // State: the tuple it is in already, or the state of its name at the
  // other values.
  bool regs = allOf<seq::FirRegOp>(t), mems = allOf<seq::FirMemOp>(t);
  if (regs || mems) {
    for (unsigned i = 0; i < es.size(); ++i)
      if (auto it = stateOf[es[i]].find(p[i].getDefiningOp()); it != stateOf[es[i]].end())
        return holds(it->second) ? ofKey(it->second) : t;
    auto name = [&](Operation *op) {
      return regs ? cast<seq::FirRegOp>(op).getName().str()
                  : cast<seq::FirMemOp>(op).getName().value_or("").str();
    };
    std::string mine = name(p[0].getDefiningOp());
    if (auto k = stateKey[es[0]].find(p[0].getDefiningOp()); k != stateKey[es[0]].end())
      mine = k->second;
    for (unsigned e = 0; e < E(); ++e) {
      if (out[e])
        continue;
      auto it = stateNamed[e].find(mine);
      if (it == stateNamed[e].end() || !it->second || stateOf[e].count(it->second) ||
          isa<seq::FirRegOp>(it->second) != regs)
        continue;
      out[e] = it->second->getResult(0);
    }
    return out;
  }
  // Logic: a tuple made of more of the values that has these entries.
  if (auto it = tuplesOf.find(p[0].getAsOpaquePointer()); it != tuplesOf.end()) {
    const Key *best = nullptr;
    unsigned most = es.size();
    for (auto &key : it->second) {
      unsigned count = unsigned(llvm::count_if(key, [](const void *x) { return x != nullptr; }));
      if (count > most && holds(key)) {
        best = &key;
        most = count;
      }
    }
    if (best)
      return ofKey(*best);
  }
  return t;
}

/// The node of a tuple that was split: the class's of the value, by flags.
Value Generalizer::select2(const Tuple &t) {
  auto &parts = splitOf.at(keyOf(t));
  int W = most(widths(t));
  // (Of words in a layout: the classes' nodes in it.)
  const Layout *l = layoutOf(t);
  for (auto &part : parts)
    join(t, part);
  aware.insert(keyOf(t));
  settled.insert(keyOf(t));
  Value made = in(parts.back(), W, l);
  for (unsigned j = unsigned(parts.size()) - 1; j-- > 0;) {
    at.clear();
    present(t, &at);
    SmallVector<APInt> flags;
    for (unsigned e : at)
      flags.push_back(APInt(1, bool(parts[j][e])));
    ++selects;
    Value flag = runtime(flags, 1, roleOf("select", "parted"));
    Value arm = in(parts[j], W, l);
    made = marked(comb::MuxOp::create(b, flag, arm, made), "PARTED");
    bitsParted += uint64_t(widthOf(made));
  }
  return made;
}

Tuple Generalizer::asCompares(const Tuple &t) {
  auto isCompare = [](Value v) {
    auto icmp = v.getDefiningOp<comb::ICmpOp>();
    return icmp && icmp.getPredicate() == comb::ICmpPredicate::eq &&
           icmp.getRhs().getDefiningOp<hw::ConstantOp>();
  };
  bool compare = false, bit = false;
  for (Value v : t)
    if (v) {
      if (isCompare(v))
        compare = true;
      else if (widthOf(v) == 1 && !v.getDefiningOp<hw::ConstantOp>())
        bit = true;
    }
  if (!compare || !bit)
    return t;
  Tuple out;
  for (Value v : t) {
    if (!v || isCompare(v) || widthOf(v) != 1 || v.getDefiningOp<hw::ConstantOp>()) {
      out.push_back(v);
      continue;
    }
    auto &made = compareOf[v];
    if (!made) {
      // (The inverse of a bit, `x ^ 1`: x == 0.)
      Value x = v;
      bool one = true;
      if (auto xorOp = v.getDefiningOp<comb::XorOp>(); xorOp && xorOp.getNumOperands() == 2)
        if (auto c = xorOp.getOperand(1).getDefiningOp<hw::ConstantOp>(); c && c.getValue().isOne()) {
          x = xorOp.getOperand(0);
          one = false;
        }
      OpBuilder ob(v.getContext());
      if (auto *d = v.getDefiningOp())
        ob.setInsertionPointAfter(d);
      else
        ob.setInsertionPointToStart(cast<BlockArgument>(v).getOwner());
      auto loc = v.getLoc();
      made = comb::ICmpOp::create(ob, loc, comb::ICmpPredicate::eq, x,
                                  hw::ConstantOp::create(ob, loc, APInt(1, one ? 1 : 0)),
                                  false);
    }
    out.push_back(made);
  }
  return out;
}

void Generalizer::pieces(Value src, const Layout *from, const Layout *to, ArrayRef<int> srcOff,
                         ArrayRef<int> dstOff, ArrayRef<int> n, ArrayRef<int> srcBits,
                         unsigned dstBits, SmallVectorImpl<Term> &terms) {
  const unsigned K = unsigned(at.size());
  const int far = 1 << 28, sw = widthOf(src);
  unsigned SF = from ? from->fields() : 1, DF = to ? to->fields() : 1;
  auto sStart = [&](unsigned f, unsigned k) { return from ? from->start[f][at[k]] : 0; };
  auto sLen = [&](unsigned f, unsigned k) { return from ? from->len[f][at[k]] : srcBits[k]; };
  auto sPos = [&](unsigned f, unsigned k) { return from ? from->pos[f][at[k]] : 0; };
  auto dStart = [&](unsigned f, unsigned k) { return to ? to->start[f][at[k]] : 0; };
  auto dLen = [&](unsigned f, unsigned k) { return to ? to->len[f][at[k]] : far; };
  auto dPos = [&](unsigned f, unsigned k) { return to ? to->pos[f][at[k]] : 0; };
  // (Every bit moved has a place in the layout it goes to.)
  if (to)
    for (unsigned k = 0; k < K; ++k) {
      int total = 0;
      for (unsigned f = 0; f < DF; ++f)
        total += dLen(f, k);
      if (n[k] > 0 && dstOff[k] + n[k] > total && error.empty())
        error = "internal: a word of more bits than its layout at " + param.str() + "=" +
                std::to_string(keys[at[k]]);
    }
  struct Seg {
    bool has = false, kill = false;
    int delta = 0, lo = 0, len = 0;
  };
  for (unsigned i = 0; i < SF; ++i) {
    // The field's bits of the source's node, at any value.
    int p0 = far, p1 = 0;
    for (unsigned k = 0; k < K; ++k)
      if (n[k] > 0 && sLen(i, k) > 0) {
        p0 = std::min(p0, sPos(i, k));
        p1 = std::max(p1, sPos(i, k) + sLen(i, k));
      }
    p1 = std::min(p1, sw);
    if (p0 >= p1)
      continue;
    Value piece = p0 == 0 && p1 == sw
                      ? src
                      : b.createOrFold<comb::ExtractOp>(b.getIntegerType(unsigned(p1 - p0)), src,
                                                        unsigned(p0));
    const int pw = p1 - p0;
    for (unsigned j = 0; j < DF; ++j) {
      SmallVector<Seg> segs(K);
      bool any = false, kill = false;
      for (unsigned k = 0; k < K; ++k) {
        if (n[k] <= 0)
          continue;
        // (A field the source has not at the value: zeros there, by what
        // the source's layout keeps -- masked, so that the bound model has
        // them zero by its text, whatever its state is known to hold.)
        if (sLen(i, k) <= 0) {
          segs[k].kill = kill = true;
          continue;
        }
        int low = std::max(0, std::max(sStart(i, k) - srcOff[k], dStart(j, k) - dstOff[k]));
        int high = std::min(n[k], std::min(sStart(i, k) + sLen(i, k) - srcOff[k],
                                           dStart(j, k) + dLen(j, k) - dstOff[k]));
        if (low >= high) {
          segs[k].kill = kill = true;
          continue;
        }
        int sp = sPos(i, k) + (low + srcOff[k] - sStart(i, k));
        int dp = dPos(j, k) + (low + dstOff[k] - dStart(j, k));
        segs[k].has = any = true;
        segs[k].delta = dp - sp;
        segs[k].lo = dp;
        segs[k].len = high - low;
      }
      if (!any)
        continue;
      // Where the field's bits land at each value, and whether any lands
      // beside the bits moved (then, or where none is moved: the AND).
      bool mask = kill;
      int lo = far, hi = 0, wlo = far, whi = 0;
      SmallVector<int> deltas;
      for (unsigned k = 0; k < K; ++k) {
        if (!segs[k].has)
          continue;
        if (!llvm::is_contained(deltas, segs[k].delta))
          deltas.push_back(segs[k].delta);
        int a = std::max(0, sPos(i, k) + segs[k].delta);
        int c = std::min(int(dstBits), std::min(sPos(i, k) + sLen(i, k), sw) + segs[k].delta);
        if (a < c && (a < segs[k].lo || c > segs[k].lo + segs[k].len))
          mask = true;
        lo = std::min(lo, a);
        hi = std::max(hi, c);
        wlo = std::min(wlo, segs[k].lo);
        whi = std::max(whi, segs[k].lo + segs[k].len);
      }
      if (mask) {
        lo = wlo;
        hi = whi;
      }
      hi = std::min(hi, int(dstBits));
      if (lo >= hi)
        continue;
      const int wd = hi - lo;
      auto zeros = [&](int bits) { return constant(APInt::getZero(unsigned(bits))); };
      // (The piece moved by `m`: bits [lo, hi) of the word it goes to.)
      auto by = [&](int m) -> Value {
        int q = lo - m - p0;
        if (q >= pw || -q >= wd)
          return zeros(wd);
        SmallVector<Value> parts;
        int below = q < 0 ? -q : 0, first = q < 0 ? 0 : q;
        int take = std::min(pw - first, wd - below);
        if (wd - below - take > 0)
          parts.push_back(zeros(wd - below - take));
        parts.push_back(b.createOrFold<comb::ExtractOp>(b.getIntegerType(unsigned(take)), piece,
                                                        unsigned(first)));
        if (below)
          parts.push_back(zeros(below));
        return b.createOrFold<comb::ConcatOp>(parts);
      };
      Value made = by(deltas.back());
      for (int m : llvm::reverse(ArrayRef<int>(deltas).drop_back())) {
        SmallVector<APInt> flags;
        for (unsigned k = 0; k < K; ++k)
          flags.push_back(APInt(1, segs[k].has && segs[k].delta == m));
        made = marked(comb::MuxOp::create(b, runtime(flags, 1, roleOf("select", "relaid")), by(m), made), "RELAID");
        bitsRelaid += uint64_t(wd);
      }
      if (mask) {
        SmallVector<APInt> windows;
        std::optional<APInt> first;
        for (unsigned k = 0; k < K; ++k) {
          APInt w = APInt::getZero(unsigned(wd));
          if (segs[k].has) {
            w = APInt::getBitsSet(unsigned(wd), unsigned(segs[k].lo - lo),
                                  unsigned(std::min(segs[k].lo + segs[k].len, hi) - lo));
            if (!first)
              first = w;
          }
          windows.push_back(w);
        }
        // (A value at which the source is zero: any window, the first's.)
        for (unsigned k = 0; k < K; ++k)
          if (!segs[k].has && !segs[k].kill)
            windows[k] = *first;
        made = b.createOrFold<comb::AndOp>(made, runtimeBits(windows, unsigned(wd), roleOf("mask", "window")));
      }
      if (deltas.size() > 1 || mask) {
        ++converted;
        if (deltas.size() > 1)
          ++shifts;
        if (mask)
          ++masks;
      } else {
        ++wired;
      }
      terms.push_back({unsigned(lo), unsigned(hi), made});
    }
  }
}

Value Generalizer::assemble(SmallVectorImpl<Term> &terms, unsigned bits) {
  llvm::stable_sort(terms, [](const Term &x, const Term &y) { return x.lo < y.lo; });
  SmallVector<Value> parts;
  unsigned cur = 0;
  for (unsigned i = 0; i < terms.size();) {
    unsigned lo = terms[i].lo, hi = terms[i].hi, j = i + 1;
    while (j < terms.size() && terms[j].lo < hi)
      hi = std::max(hi, terms[j++].hi);
    if (lo > cur)
      parts.push_back(constant(APInt::getZero(lo - cur)));
    if (j == i + 1) {
      parts.push_back(terms[i].v);
    } else {
      SmallVector<Value> ored;
      for (unsigned k = i; k < j; ++k) {
        SmallVector<Value> wide;
        if (hi > terms[k].hi)
          wide.push_back(constant(APInt::getZero(hi - terms[k].hi)));
        wide.push_back(terms[k].v);
        if (terms[k].lo > lo)
          wide.push_back(constant(APInt::getZero(terms[k].lo - lo)));
        ored.push_back(b.createOrFold<comb::ConcatOp>(wide));
      }
      parts.push_back(comb::OrOp::create(b, ored, true));
    }
    cur = hi;
    i = j;
  }
  if (cur < bits)
    parts.push_back(constant(APInt::getZero(bits - cur)));
  std::reverse(parts.begin(), parts.end());
  return b.createOrFold<comb::ConcatOp>(parts);
}

/// A layout of a class from its attachments (each a run of bits of the word
/// at every elaboration: off, len; `eff`: the bit of the word that bit 0 of
/// the attached node is), taken in `order`: an attachment joins the fields
/// it meets where it keeps one distance to each at every value, and is left
/// out where it does not (converted where it is). False where no layout
/// other than low-packed results.
bool Generalizer::layoutFrom(ArrayRef<int> total, ArrayRef<SmallVector<int, 4>> off,
                             ArrayRef<SmallVector<int, 4>> len,
                             ArrayRef<SmallVector<int, 4>> eff, ArrayRef<uint64_t> weight,
                             ArrayRef<unsigned> order, Layout &l) {
  const unsigned EE = E();
  const int undef = INT_MIN;
  struct Group {
    /// The bit of the word that the group's bit 0 is, where it is known;
    /// the group's first bit and the bit past its last (-1: none there).
    SmallVector<int, 4> g, lo, hi;
    bool alive = true;
    uint64_t weight = 0;
  };
  std::vector<Group> groups;
  for (unsigned idx : order) {
    auto &o = off[idx], &n = len[idx], &f = eff[idx];
    SmallVector<std::pair<unsigned, int>> met;
    bool rigid = true;
    for (unsigned gi = 0; gi < groups.size() && rigid; ++gi) {
      auto &group = groups[gi];
      if (!group.alive)
        continue;
      bool meets = false;
      for (unsigned e = 0; e < EE && !meets; ++e)
        meets = n[e] > 0 && group.lo[e] >= 0 && o[e] < group.hi[e] && group.lo[e] < o[e] + n[e];
      if (!meets)
        continue;
      std::optional<int> d;
      for (unsigned e = 0; e < EE; ++e)
        if (n[e] > 0 && group.g[e] != undef) {
          if (d && *d != f[e] - group.g[e])
            rigid = false;
          d = f[e] - group.g[e];
        }
      if (!d)
        rigid = false;
      else
        met.push_back({gi, *d});
    }
    // (The groups it would make one: at one distance of each other too.)
    for (unsigned x = 0; x < met.size() && rigid; ++x)
      for (unsigned y = x + 1; y < met.size() && rigid; ++y)
        for (unsigned e = 0; e < EE; ++e) {
          auto &gx = groups[met[x].first], &gy = groups[met[y].first];
          if (gx.g[e] != undef && gy.g[e] != undef &&
              gx.g[e] + met[x].second != gy.g[e] + met[y].second)
            rigid = false;
        }
    if (!rigid)
      continue;
    if (met.empty()) {
      Group fresh;
      fresh.g.assign(EE, undef);
      fresh.lo.assign(EE, -1);
      fresh.hi.assign(EE, -1);
      groups.push_back(fresh);
      met.push_back({unsigned(groups.size() - 1), 0});
    }
    auto &into = groups[met[0].first];
    int d0 = met[0].second;
    auto cover = [&](unsigned e, int lo, int hi) {
      into.lo[e] = into.lo[e] < 0 ? lo : std::min(into.lo[e], lo);
      into.hi[e] = std::max(into.hi[e], hi);
    };
    for (unsigned e = 0; e < EE; ++e)
      if (n[e] > 0) {
        if (into.g[e] == undef)
          into.g[e] = f[e] - d0;
        cover(e, o[e], o[e] + n[e]);
      }
    into.weight += weight[idx] * uint64_t(*llvm::max_element(n));
    for (unsigned x = 1; x < met.size(); ++x) {
      auto &other = groups[met[x].first];
      for (unsigned e = 0; e < EE; ++e) {
        if (other.g[e] != undef && into.g[e] == undef)
          into.g[e] = other.g[e] + met[x].second - d0;
        if (other.lo[e] >= 0)
          cover(e, other.lo[e], other.hi[e]);
      }
      into.weight += other.weight;
      other.alive = false;
    }
  }
  // The groups apart at every value and in one order: of two that are not,
  // the lighter is left out.
  SmallVector<unsigned> alive;
  auto refresh = [&]() {
    alive.clear();
    for (unsigned gi = 0; gi < groups.size(); ++gi)
      if (groups[gi].alive)
        alive.push_back(gi);
  };
  refresh();
  if (alive.size() > 4096)
    return false;
  for (bool again = true; again;) {
    again = false;
    for (unsigned x = 0; x < alive.size() && !again; ++x)
      for (unsigned y = x + 1; y < alive.size() && !again; ++y) {
        auto &gx = groups[alive[x]], &gy = groups[alive[y]];
        int side = 0;
        bool clash = false;
        for (unsigned e = 0; e < EE && !clash; ++e) {
          if (gx.lo[e] < 0 || gy.lo[e] < 0)
            continue;
          if (gx.lo[e] < gy.hi[e] && gy.lo[e] < gx.hi[e])
            clash = true;
          int now = gx.lo[e] < gy.lo[e] ? -1 : 1;
          clash |= side && side != now;
          side = now;
        }
        if (clash) {
          (gx.weight < gy.weight ? gx : gy).alive = false;
          again = true;
        }
      }
    if (again)
      refresh();
  }
  if (alive.size() < 2)
    return false;
  // One order of all: a group below another wherever both are.
  unsigned G = unsigned(alive.size());
  std::vector<std::vector<char>> below(G, std::vector<char>(G, 0));
  std::vector<unsigned> waits(G, 0);
  for (unsigned x = 0; x < G; ++x)
    for (unsigned y = 0; y < G; ++y) {
      if (x == y)
        continue;
      auto &gx = groups[alive[x]], &gy = groups[alive[y]];
      for (unsigned e = 0; e < EE; ++e)
        if (gx.lo[e] >= 0 && gy.lo[e] >= 0 && gx.lo[e] < gy.lo[e]) {
          below[x][y] = 1;
          ++waits[y];
          break;
        }
    }
  SmallVector<unsigned> sorted;
  std::vector<char> done(G, 0);
  // (Of those free, the lowest at the first value that has it.)
  auto rank = [&](unsigned x) {
    auto &gx = groups[alive[x]];
    for (unsigned e = 0; e < EE; ++e)
      if (gx.lo[e] >= 0)
        return std::make_pair(e, gx.lo[e]);
    return std::make_pair(EE, 0);
  };
  while (sorted.size() < G) {
    int best = -1;
    for (unsigned x = 0; x < G; ++x)
      if (!done[x] && !waits[x] && (best < 0 || rank(x) < rank(unsigned(best))))
        best = int(x);
    if (best < 0)
      return false;
    done[unsigned(best)] = 1;
    sorted.push_back(unsigned(best));
    for (unsigned y = 0; y < G; ++y)
      if (below[unsigned(best)][y])
        --waits[y];
  }
  // The fields: each group with the bits below it that no group has; the
  // last of a value with the bits above.
  l = Layout();
  l.start.assign(G, SmallVector<int, 4>(EE, 0));
  l.len.assign(G, SmallVector<int, 4>(EE, 0));
  l.pos.assign(G, SmallVector<int, 4>(EE, 0));
  std::vector<SmallVector<int, 4>> origin(G);
  for (unsigned s = 0; s < G; ++s)
    origin[s] = groups[alive[sorted[s]]].g;
  for (unsigned e = 0; e < EE; ++e) {
    int cur = 0, last = -1;
    for (unsigned s = 0; s < G; ++s) {
      auto &group = groups[alive[sorted[s]]];
      if (group.lo[e] < 0 || group.hi[e] <= cur)
        continue;
      l.start[s][e] = cur;
      l.len[s][e] = std::min(group.hi[e], total[e]) - cur;
      cur += l.len[s][e];
      last = int(s);
    }
    if (cur < total[e]) {
      // (No group there: the first field's, at its lowest place.)
      if (last < 0) {
        last = 0;
        l.start[0][e] = 0;
        origin[0][e] = undef;
      }
      l.len[unsigned(last)][e] += total[e] - cur;
    }
  }
  int place = 0;
  bool spread = false;
  for (unsigned s = 0; s < G; ++s) {
    int low = INT_MAX, high = INT_MIN;
    for (unsigned e = 0; e < EE; ++e)
      if (l.len[s][e] > 0 && origin[s][e] != undef) {
        low = std::min(low, l.start[s][e] - origin[s][e]);
        high = std::max(high, l.start[s][e] + l.len[s][e] - origin[s][e]);
      }
    if (low == INT_MAX)
      low = high = 0;
    for (unsigned e = 0; e < EE; ++e)
      if (l.len[s][e] > 0 && origin[s][e] == undef) {
        origin[s][e] = l.start[s][e] - low;
        high = std::max(high, low + l.len[s][e]);
      }
    for (unsigned e = 0; e < EE; ++e) {
      l.pos[s][e] = place + (l.len[s][e] > 0 ? l.start[s][e] - origin[s][e] - low : 0);
      spread |= l.len[s][e] > 0 && l.pos[s][e] != l.start[s][e];
    }
    place += high - low;
  }
  l.bits = unsigned(place);
  return spread;
}

void Generalizer::planLayouts(Plan &out) {
  const unsigned EE = E(), W = unsigned(wordKeys.size());
  using Row = SmallVector<int, 4>;
  /// A run of bits of a class's words: where it is at each elaboration
  /// (off, len) and the bit of the word that bit 0 of the node it is wired
  /// to would be (eff).
  struct Runs {
    std::map<std::vector<int>, unsigned> seen;
    std::vector<Row> off, len, eff;
    std::vector<uint64_t> weight;
    void clear() {
      seen.clear();
      off.clear();
      len.clear();
      eff.clear();
      weight.clear();
    }
    bool add(ArrayRef<int> total, Row o, Row n, Row f, uint64_t w) {
      bool any = false;
      for (unsigned e = 0; e < o.size(); ++e) {
        if (o[e] < 0) {
          n[e] += o[e];
          f[e] -= o[e];
          o[e] = 0;
        }
        n[e] = std::min(n[e], total[e] - o[e]);
        if (n[e] <= 0)
          n[e] = o[e] = f[e] = 0;
        any |= n[e] > 0;
      }
      if (!any)
        return false;
      std::vector<int> key(o.begin(), o.end());
      key.insert(key.end(), n.begin(), n.end());
      key.insert(key.end(), f.begin(), f.end());
      auto [it, fresh] = seen.try_emplace(key, unsigned(off.size()));
      if (fresh) {
        off.push_back(o);
        len.push_back(n);
        eff.push_back(f);
        weight.push_back(0);
      }
      weight[it->second] += w;
      return fresh;
    }
  };
  struct Class {
    std::vector<unsigned> words, attaches, embedded;
    Row total;
    bool pinned = false, laid = false;
    Layout l;
    /// The attachment by which it is laid out as bits of a host (-1: a
    /// root), the classes laid out as bits of it, and its root.
    int parent = -1;
    std::vector<Class *> children;
    Class *root = nullptr;
    bool isRoot = false;
    unsigned id = 0, cuts = 0;
    uint64_t before = 0, after = 0;
  };
  std::map<unsigned, Class> classes;
  for (unsigned w = 0; w < W; ++w) {
    auto &c = classes[classOf(w)];
    c.words.push_back(w);
    c.pinned = c.pinned || wordPinned[w];
    if (c.total.empty())
      c.total.assign(EE, 0);
    for (unsigned e = 0; e < EE; ++e)
      c.total[e] = std::max(c.total[e], wordBits[w][e]);
  }
  for (auto [x, y] : compared)
    if (classOf(x) != classOf(y))
      for (unsigned word : {x, y})
        attaches.push_back({word, Row(EE, 0), wordBits[word], -1});
  for (auto &[mem, word] : memoryWord)
    if (memoryPinned.count(mem))
      classes[classOf(wordOf(word))].pinned = true;
  auto hostOf = [&](const Attach &x) -> Class & { return classes[classOf(x.word)]; };
  auto otherOf = [&](const Attach &x) -> Class * {
    return x.other < 0 ? nullptr : &classes[classOf(unsigned(x.other))];
  };
  for (unsigned a = 0; a < attaches.size(); ++a) {
    auto &x = attaches[a];
    hostOf(x).attaches.push_back(a);
    if (auto *o = otherOf(x); o && o != &hostOf(x))
      o->embedded.push_back(a);
  }
  // (FOLDSIM_LAYOUT_DEBUG: the classes and their costs, to stderr.
  // FOLDSIM_LAYOUT_FORCE: every class that has a layout laid out, cheaper
  // or not -- the conversions under test.)
  int debug = 0;
  if (const char *env = ::getenv("FOLDSIM_LAYOUT_DEBUG"))
    debug = atoi(env);
  bool force = ::getenv("FOLDSIM_LAYOUT_FORCE");
  uint64_t widerPercent = 100;
  if (const char *env = ::getenv("FOLDSIM_LAYOUT_WIDER"))
    widerPercent = uint64_t(atoi(env));

  // Families. A word put whole in another (a concat's operand), or taken
  // whole out of one (an extract), is laid out as the bits it is of that
  // other: the host's layout, cut to where the word lies in it -- the two
  // are then wiring at that place, whatever moves inside. Each class takes
  // one such host, the widest (a tree: the host wider, or as wide and
  // later); a class without one is a root, laid out from the attachments of
  // all the classes below it, each at its place in the root.
  const int away = INT_MIN;
  auto rank = [&](Class &c) { return std::make_pair(*llvm::max_element(c.total), c.id); };
  for (auto &[id, c] : classes) {
    c.id = id;
    c.root = &c;
  }
  for (auto &[id, c] : classes) {
    if (c.pinned)
      continue;
    for (unsigned a : c.embedded) {
      auto &h = hostOf(attaches[a]);
      if (h.pinned || rank(h) <= rank(c))
        continue;
      if (c.parent < 0 || rank(h) > rank(hostOf(attaches[unsigned(c.parent)])))
        c.parent = int(a);
    }
  }
  for (auto &[id, c] : classes)
    if (c.parent >= 0)
      hostOf(attaches[unsigned(c.parent)]).children.push_back(&c);
  if (debug > 1)
    for (auto &[id, c] : classes)
      if (*llvm::max_element(c.total) >= 256) {
        llvm::errs() << "layout: class " << id << " of " << *llvm::max_element(c.total) << " bits, "
                     << c.words.size() << " words, " << c.attaches.size() << " + " << c.embedded.size()
                     << " attachments" << (c.pinned ? ", pinned" : "") << ", in "
                     << (c.parent < 0 ? -1 : int(hostOf(attaches[unsigned(c.parent)]).id)) << ":";
        for (unsigned e = 0; e < EE; ++e)
          llvm::errs() << " " << c.total[e];
        for (unsigned w : c.words)
          if (!wordNames[w].empty())
            llvm::errs() << " " << StringRef(wordNames[w]).take_back(60);
        llvm::errs() << "\n";
      }
  // A root's family, each class with the bit of the root's word that its
  // bit 0 is at each elaboration (`away`: not in it there).
  auto family = [&](Class &root) {
    std::vector<std::pair<Class *, Row>> out{{&root, Row(EE, 0)}};
    for (unsigned k = 0; k < out.size(); ++k)
      for (Class *child : out[k].first->children) {
        if (child->isRoot)
          continue;
        auto &x = attaches[unsigned(child->parent)];
        Row at(EE, away);
        for (unsigned e = 0; e < EE; ++e)
          if (out[k].second[e] != away && x.len[e] > 0)
            at[e] = out[k].second[e] + x.off[e];
        out.push_back({child, at});
      }
    return out;
  };
  // A class's layout as the bits [off, off + len) of a host's (null: none).
  // Where the word lies far from where it lies at most values (the fields
  // of two values put in one place that are not one field: a header where
  // another value has an element), or is not attached, the class is
  // low-packed at that value: its bits there in the fields by their places.
  auto restricted = [&](const Layout *lp, const Attach &x, const Row &total, Layout &l) {
    l = Layout();
    if (!lp)
      return false;
    int widest = *llvm::max_element(total);
    // Where the word's bits are in the host's model at each value.
    Row from(EE, INT_MAX), to(EE, 0);
    auto each = [&](unsigned e, llvm::function_ref<void(unsigned, int, int, int)> fn) {
      for (unsigned f = 0; f < lp->fields(); ++f) {
        int a = std::max(lp->start[f][e], x.off[e]);
        int c = std::min(lp->start[f][e] + lp->len[f][e], x.off[e] + std::min(x.len[e], total[e]));
        if (a < c)
          fn(f, a - x.off[e], c - a, lp->pos[f][e] + (a - lp->start[f][e]));
      }
    };
    for (unsigned e = 0; e < EE; ++e)
      if (x.len[e] > 0)
        each(e, [&](unsigned, int, int n, int p) {
          from[e] = std::min(from[e], p);
          to[e] = std::max(to[e], p + n);
        });
    int low = 0, best = -1;
    for (unsigned k = 0; k < EE; ++k) {
      if (from[k] == INT_MAX)
        continue;
      int count = 0;
      for (unsigned e = 0; e < EE; ++e)
        count += from[e] != INT_MAX && from[e] >= from[k] && to[e] <= from[k] + 2 * widest;
      if (count > best || (count == best && from[k] < low)) {
        best = count;
        low = from[k];
      }
    }
    if (best < 0)
      return false;
    llvm::BitVector kept(EE);
    for (unsigned e = 0; e < EE; ++e)
      if (from[e] != INT_MAX && from[e] >= low && to[e] <= low + 2 * widest)
        kept.set(e);
    std::map<unsigned, unsigned> fieldOf;
    int high = 0;
    for (unsigned e = 0; e < EE; ++e)
      if (kept.test(e))
        each(e, [&](unsigned f, int s, int n, int p) {
          auto [it, fresh] = fieldOf.try_emplace(f, l.fields());
          if (fresh) {
            l.start.push_back(Row(EE, 0));
            l.len.push_back(Row(EE, 0));
            l.pos.push_back(Row(EE, 0));
          }
          l.start[it->second][e] = s;
          l.len[it->second][e] = n;
          l.pos[it->second][e] = p - low;
          high = std::max(high, p - low + n);
        });
    // (The host's fields in their order: fieldOf's by the host's number.)
    {
      std::vector<unsigned> order;
      for (auto &[f, mine] : fieldOf)
        order.push_back(mine);
      Layout sorted;
      for (unsigned mine : order) {
        sorted.start.push_back(l.start[mine]);
        sorted.len.push_back(l.len[mine]);
        sorted.pos.push_back(l.pos[mine]);
      }
      l = sorted;
    }
    if (!l.fields())
      return false;
    // (Nothing moves in it: low-packed, whatever its words have besides.)
    bool spread = false;
    for (unsigned f = 0; f < l.fields(); ++f)
      for (unsigned e = 0; e < EE; ++e)
        spread |= l.len[f][e] > 0 && l.pos[f][e] != l.start[f][e];
    if (!spread)
      return false;
    // The bits of the class's words past the word attached: a field above.
    {
      Row s(EE, 0), n(EE, 0);
      bool tail = false;
      for (unsigned e = 0; e < EE; ++e) {
        int covered = std::max(0, std::min(x.len[e], total[e]));
        if (kept.test(e) && total[e] > covered) {
          s[e] = covered;
          n[e] = total[e] - covered;
          tail = true;
        }
      }
      if (tail) {
        l.start.push_back(s);
        l.len.push_back(n);
        l.pos.push_back(Row(EE, high));
        high += *llvm::max_element(n);
      }
    }
    // The values at which it is low-packed: each field with the bits of
    // the word that are at its place in the model (from its lowest place to
    // the next field's: the fields' places then meet at no two values).
    SmallVector<int> lowest;
    for (unsigned f = 0; f < l.fields(); ++f) {
      int least = INT_MAX;
      for (unsigned e = 0; e < EE; ++e)
        if (l.len[f][e] > 0)
          least = std::min(least, l.pos[f][e]);
      lowest.push_back(f ? least : 0);
    }
    for (unsigned e = 0; e < EE; ++e) {
      if (kept.test(e) || total[e] <= 0)
        continue;
      for (unsigned f = 0; f < l.fields(); ++f) {
        int a = lowest[f], c = f + 1 < l.fields() ? lowest[f + 1] : INT_MAX;
        c = std::min(c, total[e]);
        if (a < c) {
          l.start[f][e] = l.pos[f][e] = a;
          l.len[f][e] = c - a;
        }
      }
      high = std::max(high, total[e]);
    }
    l.bits = unsigned(high);
    return true;
  };
  // A root's layout: its fields from the attachments of its family, the
  // narrowest first (the fields from the inside out; a word attached whole
  // joins the fields inside it only where nothing moves in it); and each
  // class's below, cut out of its host's.
  auto layOut = [&](Class &root) {
    root.isRoot = true;
    root.root = &root;
    auto members = family(root);
    Runs runs;
    for (auto &[c, at] : members)
      for (unsigned a : c->attaches) {
        auto &x = attaches[a];
        Row off(EE, 0), len(EE, 0);
        for (unsigned e = 0; e < EE; ++e)
          if (at[e] != away && x.len[e] > 0) {
            off[e] = at[e] + x.off[e];
            len[e] = x.len[e];
          }
        runs.add(root.total, off, len, off, 1);
      }
    bool moves = false;
    for (unsigned i = 0; i < runs.off.size() && !moves; ++i) {
      std::optional<int> first;
      for (unsigned e = 0; e < EE; ++e)
        if (runs.len[i][e] > 0) {
          moves |= first && *first != runs.off[i][e];
          first = runs.off[i][e];
        }
    }
    root.laid = false;
    root.cuts = unsigned(runs.off.size());
    if (moves && !root.pinned) {
      std::vector<unsigned> order(runs.off.size());
      for (unsigned i = 0; i < order.size(); ++i)
        order[i] = i;
      auto bits = [&](unsigned i) { return *llvm::max_element(runs.len[i]); };
      llvm::stable_sort(order, [&](unsigned x, unsigned y) {
        return bits(x) != bits(y) ? bits(x) < bits(y) : runs.weight[x] > runs.weight[y];
      });
      root.laid = layoutFrom(root.total, runs.off, runs.len, runs.eff, runs.weight, order, root.l);
    }
    for (unsigned k = 1; k < members.size(); ++k) {
      Class &c = *members[k].first;
      auto &x = attaches[unsigned(c.parent)];
      Class &h = hostOf(x);
      c.root = &root;
      c.laid = !c.pinned && restricted(h.laid ? &h.l : nullptr, x, c.total, c.l);
    }
  };
  // What an attachment costs between two layouts (null: low-packed): the
  // bits selected, a level of selects for each place but one that a run of
  // its bits takes among the values, and the bits masked where a run meets
  // several fields.
  auto runCost = [&](const Row &off, const Row &len, const Row &eff, const Layout *l) {
    unsigned F = l ? l->fields() : 1, touched = 0;
    uint64_t sum = 0;
    for (unsigned fi = 0; fi < F; ++fi) {
      SmallVector<int> deltas;
      int widest = 0;
      for (unsigned e = 0; e < EE; ++e) {
        if (len[e] <= 0)
          continue;
        int low = l ? std::max(off[e], l->start[fi][e]) : off[e];
        int high = l ? std::min(off[e] + len[e], l->start[fi][e] + l->len[fi][e]) : off[e] + len[e];
        if (low >= high)
          continue;
        int delta = (l ? l->pos[fi][e] - l->start[fi][e] : 0) + eff[e];
        if (!llvm::is_contained(deltas, delta))
          deltas.push_back(delta);
        widest = std::max(widest, high - low);
      }
      if (deltas.empty())
        continue;
      ++touched;
      sum += uint64_t(deltas.size() - 1) * uint64_t(widest);
    }
    if (touched > 1)
      sum += uint64_t(*llvm::max_element(len));
    return sum;
  };
  auto cost = [&](const Attach &x, const Layout *lh, const Layout *lo) {
    if (!lo)
      return runCost(x.off, x.len, x.off, lh);
    uint64_t sum = 0;
    for (unsigned fi = 0; fi < lo->fields(); ++fi) {
      Row o(EE, 0), n(EE, 0), f(EE, 0);
      bool any = false;
      for (unsigned e = 0; e < EE; ++e) {
        if (x.len[e] <= 0 || lo->len[fi][e] <= 0)
          continue;
        int low = lo->start[fi][e], high = std::min(x.len[e], low + lo->len[fi][e]);
        if (low >= high)
          continue;
        o[e] = x.off[e] + low;
        n[e] = high - low;
        f[e] = o[e] - lo->pos[fi][e];
        any = true;
      }
      if (any)
        sum += runCost(o, n, f, lh);
    }
    return sum;
  };
  auto layoutOfClass = [&](Class *c) -> const Layout * { return c && c->laid ? &c->l : nullptr; };
  // Every family laid out that has a layout; then, until none changes, the
  // families low-packed again that are cheaper so, the others as they are
  // -- the classes below such a root then roots themselves.
  std::vector<Class *> roots;
  for (auto &[id, c] : classes)
    if (c.parent < 0 && (!c.attaches.empty() || !c.children.empty()))
      roots.push_back(&c);
  for (Class *root : roots)
    layOut(*root);
  llvm::SmallPtrSet<Class *, 16> tried;
  for (unsigned round = 0; round < 64; ++round) {
    bool changed = false;
    for (unsigned r = 0; r < roots.size(); ++r) {
      Class &root = *roots[r];
      auto members = family(root);
      if (llvm::none_of(members, [](auto &m) { return m.first->laid; }))
        continue;
      uint64_t with = 0, without = 0, wider = 0;
      auto mine = [&](Class *c) { return c && c->root == &root; };
      for (auto &[c, at] : members) {
        auto count = [&](const Attach &x) {
          Class *h = &hostOf(x), *o = otherOf(x);
          uint64_t a = cost(x, layoutOfClass(h), layoutOfClass(o));
          uint64_t z = cost(x, mine(h) ? nullptr : layoutOfClass(h), mine(o) ? nullptr : layoutOfClass(o));
          with += a;
          without += z;
          if (debug > 1 && a > z) {
            llvm::errs() << "    dearer: " << a << " for " << z << ", class " << h->id << (h->laid ? " laid" : "")
                         << " other " << (o ? int(o->id) : -1) << (o && o->laid ? " laid" : "") << ":";
            for (unsigned e = 0; e < EE; ++e)
              llvm::errs() << " " << x.off[e] << "+" << x.len[e];
            llvm::errs() << "\n";
          }
        };
        for (unsigned a : c->attaches)
          count(attaches[a]);
        for (unsigned a : c->embedded)
          if (!mine(&hostOf(attaches[a])))
            count(attaches[a]);
        if (c->laid)
          wider += uint64_t(std::max(0, int(c->l.bits) - *llvm::max_element(c->total))) * c->words.size() *
                   widerPercent / 100;
        if (c->laid && debug > 1 && int(c->l.bits) > *llvm::max_element(c->total)) {
          llvm::errs() << "    wider: class " << c->id << ", " << c->words.size() << " words, " << c->l.bits
                       << " bits for " << *llvm::max_element(c->total) << ":";
          for (unsigned f = 0; f < c->l.fields(); ++f) {
            llvm::errs() << " |";
            for (unsigned e = 0; e < EE; ++e)
              llvm::errs() << " " << c->l.start[f][e] << "+" << c->l.len[f][e] << "@" << c->l.pos[f][e];
          }
          llvm::errs() << "\n";
        }
      }
      with += wider;
      root.before = without;
      root.after = with;
      if (debug)
        llvm::errs() << "layout: round " << round << " root " << root.id << ": " << members.size()
                     << " classes, " << root.words.size() << " words, " << root.cuts
                     << " runs, low-packed " << without << ", laid out " << with << " (" << wider
                     << " of wider words; "
                     << (root.laid ? root.l.fields() : 0) << " fields, " << root.l.bits << " bits)\n";
      if (with >= without && !force) {
        for (auto &[c, at] : members)
          c->laid = false;
        for (Class *child : root.children)
          if (!child->isRoot) {
            layOut(*child);
            roots.push_back(child);
          }
        changed = true;
        continue;
      }
      if (force)
        continue;
      // A class below the root whose own attachments, and those of the
      // classes below it, are dearer in the family's layout than low-packed
      // (a word whose fields do not move, laid out as the bits it is of a
      // host whose fields do: every read of it then a conversion): taken out
      // of the family, a root of its own (laid out by its own attachments or
      // low-packed, as the rounds find), where the classes of the family
      // together are cheaper so; the dearest first, each tried once.
      auto planned = [&](const std::vector<std::pair<Class *, Row>> &set) {
        llvm::SmallPtrSet<Class *, 16> in;
        for (auto &[c, at] : set)
          in.insert(c);
        uint64_t sum = 0;
        for (auto &[c, at] : set) {
          for (unsigned a : c->attaches)
            sum += cost(attaches[a], layoutOfClass(&hostOf(attaches[a])), layoutOfClass(otherOf(attaches[a])));
          for (unsigned a : c->embedded)
            if (!in.count(&hostOf(attaches[a])))
              sum += cost(attaches[a], layoutOfClass(&hostOf(attaches[a])), layoutOfClass(otherOf(attaches[a])));
          if (c->laid)
            sum += uint64_t(std::max(0, int(c->l.bits) - *llvm::max_element(c->total))) * c->words.size() *
                   widerPercent / 100;
        }
        return sum;
      };
      Class *dearest = nullptr;
      uint64_t most = 0;
      for (unsigned k = 1; k < members.size(); ++k) {
        Class *c = members[k].first;
        if (!c->laid || tried.count(c))
          continue;
        // (The class and those below it in the family.)
        std::vector<Class *> below{c};
        for (unsigned i = 0; i < below.size(); ++i)
          for (Class *child : below[i]->children)
            if (!child->isRoot)
              below.push_back(child);
        uint64_t a = 0, z = 0;
        for (Class *m : below)
          for (unsigned at : m->attaches) {
            auto &x = attaches[at];
            Class *h = &hostOf(x), *o = otherOf(x);
            a += cost(x, layoutOfClass(h), layoutOfClass(o));
            z += cost(x, mine(h) ? nullptr : layoutOfClass(h), mine(o) ? nullptr : layoutOfClass(o));
          }
        if (a > z && a - z > most) {
          most = a - z;
          dearest = c;
        }
      }
      if (dearest) {
        tried.insert(dearest);
        uint64_t before = planned(members);
        layOut(*dearest);
        layOut(root);
        uint64_t after = planned(members);
        if (debug)
          llvm::errs() << "layout: round " << round << " root " << root.id << ": class " << dearest->id
                       << " dearer by " << most << " in the family; apart " << after << " for " << before << "\n";
        if (after < before) {
          roots.push_back(dearest);
          changed = true;
        } else {
          dearest->isRoot = false;
          layOut(root);
        }
      }
    }
    if (!changed)
      break;
  }
  uint64_t sumLow = 0, sumNow = 0;
  for (auto &x : attaches) {
    sumLow += cost(x, nullptr, nullptr);
    sumNow += cost(x, layoutOfClass(&hostOf(x)), layoutOfClass(otherOf(x)));
  }
  if (debug) {
    llvm::errs() << "layout: all low-packed " << sumLow << ", as planned " << sumNow << "\n";
    for (auto &[id, c] : classes) {
      uint64_t mine = 0;
      for (unsigned a : c.attaches)
        mine += cost(attaches[a], layoutOfClass(&c), layoutOfClass(otherOf(attaches[a])));
      if (!mine)
        continue;
      llvm::errs() << "layout: left " << mine << " class " << id << (c.laid ? " laid" : " low") << ": "
                   << c.words.size() << " words, " << c.attaches.size() << " + " << c.embedded.size()
                   << " attachments, root " << c.root->id << "\n";
      for (unsigned w : c.words)
        if (!wordNames[w].empty() && debug > 1)
          llvm::errs() << "    register " << wordNames[w] << "\n";
      for (unsigned a : c.attaches) {
        auto &x = attaches[a];
        uint64_t one = cost(x, layoutOfClass(&c), layoutOfClass(otherOf(x)));
        if (!one || debug < 2)
          continue;
        llvm::errs() << "    costs " << one << " other " << (x.other < 0 ? -1 : int(classOf(unsigned(x.other))))
                     << (layoutOfClass(otherOf(x)) ? " laid" : "") << ":";
        for (unsigned e = 0; e < EE; ++e)
          llvm::errs() << " " << x.off[e] << "+" << x.len[e];
        llvm::errs() << "\n";
      }
    }
  }
  std::map<unsigned, const Layout *> made;
  // (FOLDSIM_LAYOUT_ONLY=k: the k-th layout alone, to tell layouts apart.)
  int only = ::getenv("FOLDSIM_LAYOUT_ONLY") ? atoi(::getenv("FOLDSIM_LAYOUT_ONLY")) : -1, nth = 0;
  for (auto &[id, c] : classes) {
    if (!c.laid)
      continue;
    if (only >= 0 && nth++ != only)
      continue;
    // (FOLDSIM_LAYOUT_SKIP=a,b: all but the layouts listed.)
    if (const char *skip = ::getenv("FOLDSIM_LAYOUT_SKIP"))
      if (only < 0 && (std::string(",") + skip + ",").find("," + std::to_string(nth++) + ",") != std::string::npos)
        continue;
    out.layouts.push_back(c.l);
    made[id] = &out.layouts.back();
    llvm::json::Array names;
    for (unsigned w : c.words) {
      out.of[wordKeys[w]] = &out.layouts.back();
      if (!wordNames[w].empty() && names.size() < 6)
        names.push_back(wordNames[w]);
    }
    out.report.push_back(llvm::json::Object{{"words", int64_t(c.words.size())},
                                            {"fields", int64_t(c.l.fields())},
                                            {"bits", int64_t(c.l.bits)},
                                            {"most", int64_t(*llvm::max_element(c.total))},
                                            {"low_packed", int64_t(c.before)},
                                            {"laid_out", int64_t(c.after)},
                                            {"registers", std::move(names)}});
  }
  // (A memory of rows in a layout: by its own tuple.)
  for (auto &[mem, word] : memoryWord)
    if (auto it = made.find(classOf(wordOf(word))); it != made.end())
      out.rows[mem] = it->second;
}

bool Generalizer::generate(const Tuple &rootTuple) {
  SmallVector<std::pair<Tuple, bool>> stack{{peeled(rootTuple), false}};
  SmallVector<Tuple> need;
  auto isState = [](Value v) {
    return isa<BlockArgument>(v) || isa<seq::FirRegOp, seq::FirMemOp>(v.getDefiningOp());
  };
  while (!stack.empty()) {
    auto [t, expanded] = stack.pop_back_val();
    auto key = keyOf(t);
    if (memo.count(key))
      continue;
    need.clear();
    // (A bit where another value has a compare: the compare's node.)
    if (!expanded) {
      Tuple c = asCompares(t);
      auto cKey = keyOf(c);
      if (cKey != key) {
        if (auto it = memo.find(cKey); it != memo.end()) {
          memo[key] = it->second;
          continue;
        }
        if (open.count(cKey))
          return fail("a cycle of logic through " + show(present(t)[0]));
        stack.push_back({t, false});
        stack.push_back({c, false});
        continue;
      }
    }
    if (expanded) {
      if (splitOf.count(key))
        memo[key] = select2(t);
      else if (!node(t, true, need))
        return false;
      open.erase(key);
      // (A word kept in a layout has the layout's bits.)
      if (const Layout *l = layoutOf(key); l && widthOf(memo[key]) != int(l->bits))
        return fail("internal: " + show(present(t)[0]) + " is not in its layout");
      continue;
    }
    if (select) {
      // (A tuple of some of the values that is state, an input or a tuple
      // made: that one's node.)
      Tuple whole = complete(t);
      auto wholeKey = keyOf(whole);
      if (wholeKey != key) {
        if (auto it = memo.find(wholeKey); it != memo.end()) {
          // (One node: one class, one layout.)
          join(t, whole);
          aware.insert(key);
          settled.insert(key);
          const Layout *l = layoutOf(key);
          memo[key] = l == layoutOf(wholeKey) ? it->second : l ? raw(whole, l) : val(whole, -1);
          continue;
        }
        if (open.count(wholeKey))
          return fail("a cycle of logic through " + show(present(t)[0]));
        stack.push_back({t, false});
        stack.push_back({whole, false});
        continue;
      }
    }
    if (open.count(key))
      return fail("a cycle of logic through " + show(present(t)[0]));
    bool split = false;
    if (select) {
      Tuple p = present(t);
      auto parts = classes(t, false);
      bool bits = widthOf(p[0]) >= 0 && !llvm::any_of(p, isState);
      // (Inputs that are other inputs at other values -- a lane dealt to a
      // group whose members follow the parameter, a channel's lane j being
      // lane c * R + j for an R of each value -- are a class each, the
      // input a value reads selected by a run-time flag.)
      // (Beside lanes' ports absent at some value -- a model reading the
      // lanes one by one -- and wherever the values' logic reads its inputs
      // in another order: a table of fields read at an index whose bits
      // follow the parameter. Each value's bound model is checked after.)
      bool inputs = llvm::all_of(p, [](Value v) { return isa<BlockArgument>(v); });
      if (parts.size() == 1 && inputs && !node(t, false, need)) {
        std::map<unsigned, unsigned> classOf;
        std::vector<Tuple> byInput;
        for (unsigned e = 0; e < E(); ++e) {
          if (!t[e])
            continue;
          auto it = baseInput[e].find(cast<BlockArgument>(t[e]).getArgNumber());
          if (it == baseInput[e].end())
            return false;
          auto [c, fresh] = classOf.try_emplace(it->second, unsigned(byInput.size()));
          if (fresh)
            byInput.push_back(Tuple(E()));
          byInput[c->second][e] = t[e];
        }
        if (byInput.size() < 2)
          return false;
        parts = std::move(byInput);
        error.clear();
        need.clear();
      } else if (parts.size() == 1 && !node(t, false, need)) {
        if (!bits)
          return false;
        parts = classes(t, true);
        if (parts.size() == 1)
          return false;
        error.clear();
        need.clear();
      }
      if (parts.size() > 1) {
        if (widthOf(p[0]) < 0) {
          at.clear();
          present(t, &at);
          return differs(p, 1, " (not the same at every value, and not of bits)");
        }
        splitOf[key] = parts;
        // (For the report: where the values part, and into what.)
        llvm::json::Array into;
        for (auto &part : parts) {
          need.push_back(part);
          llvm::json::Array values;
          Value one;
          for (unsigned e = 0; e < E(); ++e)
            if (part[e]) {
              values.push_back(int64_t(keys[e]));
              one = part[e];
            }
          into.push_back(llvm::json::Object{{"values", std::move(values)}, {"logic", show(one)}});
        }
        parted.push_back(llvm::json::Object{{"from", root}, {"classes", std::move(into)}});
        split = true;
      }
    } else if (!node(t, false, need)) {
      return false;
    }
    if (memo.count(key))
      continue;
    if (select && !split)
      for (auto *pointer : key)
        if (pointer)
          tuplesOf[pointer].push_back(key);
    open.insert(key);
    stack.push_back({t, true});
    for (auto &o : need)
      if (!memo.count(keyOf(o)))
        stack.push_back({peeled(o), false});
  }
  return true;
}

bool Generalizer::node(const Tuple &whole, bool build, SmallVectorImpl<Tuple> &need) {
  if (!nodeOf(whole, build, need))
    return false;
  // A node made low-packed (an input, an operation on numbers) of a word
  // that is kept in a layout: spread, once (a node made again -- an input
  // tried in two ways -- is the same one).
  auto key = keyOf(whole);
  if (!memo.count(key) || aware.count(key))
    return true;
  if (dry) {
    if (settled.insert(key).second)
      this->whole(whole);
    return true;
  }
  if (const Layout *l = layoutOf(key)) {
    Value now = memo[key];
    auto [it, fresh] = spreadOf.try_emplace(key);
    if (!fresh && it->second.second == now)
      return true;
    if (fresh || it->second.first != now)
      spreadOf[key] = {now, relaid(whole, now, nullptr, l)};
    memo[key] = spreadOf[key].second;
  }
  return true;
}

bool Generalizer::nodeOf(const Tuple &whole, bool build, SmallVectorImpl<Tuple> &need) {
  auto key = keyOf(whole);
  const Layout *L = layoutOf(key);
  // (The elaborations the tuple is of; `t`, `w` and the loops below by them.)
  at.clear();
  Tuple t = present(whole, &at);
  const unsigned E = t.size();
  auto operand = [&](const Tuple &, unsigned i) { return Generalizer::operand(whole, i); };
  auto w = widths(t);
  int W = most(w);
  for (unsigned e = 1; e < E; ++e)
    if ((w[e] < 0) != (w[0] < 0) ||
        (w[0] < 0 && t[e].getType() != t[0].getType() && !isa<seq::FirMemType>(t[0].getType())))
      return differs(t, e, " (another type)");

  // An input: the same one (the base's, of the most bits: pairPorts).
  if (isa<BlockArgument>(t[0])) {
    unsigned arg = cast<BlockArgument>(t[0]).getArgNumber();
    for (unsigned e = 1; e < E; ++e)
      if (!isa<BlockArgument>(t[e]) || arg >= inputOf[at[e]].size() ||
          cast<BlockArgument>(t[e]).getArgNumber() != inputOf[at[e]][arg])
        return differs(t, e);
    memo[key] = t[0];
    return true;
  }
  for (unsigned e = 1; e < E; ++e)
    if (isa<BlockArgument>(t[e]) ||
        t[e].getDefiningOp()->getName() != t[0].getDefiningOp()->getName() ||
        cast<OpResult>(t[e]).getResultNumber() != cast<OpResult>(t[0]).getResultNumber())
      return differs(t, e);
  auto *op0 = t[0].getDefiningOp();
  auto sameOperands = [&]() {
    for (unsigned e = 1; e < E; ++e)
      if (t[e].getDefiningOp()->getNumOperands() != op0->getNumOperands())
        return differs(t, e, " (another number of operands)");
    return true;
  };
  auto hint = [&](Value made) {
    if (auto *op = made.getDefiningOp())
      if (auto name = op0->getAttr("sv.namehint"))
        op->setAttr("sv.namehint", name);
    return made;
  };

  // A constant: its number at each value.
  if (allOf<hw::ConstantOp>(t)) {
    SmallVector<APInt> values;
    for (auto v : t)
      values.push_back(v.getDefiningOp<hw::ConstantOp>().getValue().zext(unsigned(W)));
    aware.insert(key);
    memo[key] = L ? laidNumber(values, L, "constant") : runtime(values, unsigned(W), "constant");
    return true;
  }

  // A register: made at once, its operands pending.
  if (auto reg0 = dyn_cast<seq::FirRegOp>(op0)) {
    std::optional<APInt> preset;
    for (unsigned e = 0; e < E; ++e) {
      auto reg = cast<seq::FirRegOp>(t[e].getDefiningOp());
      std::optional<APInt> p;
      if (auto attr = reg.getPresetAttr()) {
        if (W < 0)
          return fail("the register " + show(t[0]) + " has a preset and is not of bits");
        p = attr.getValue().zext(unsigned(W));
      }
      if (!e)
        preset = p;
      if (bool(reg.getReset()) != bool(reg0.getReset()) ||
          reg.getIsAsync() != reg0.getIsAsync() || p != preset)
        return differs(t, e, " (another reset or preset)");
      if (!claim(e, reg, key, t))
        return false;
    }
    // (A preset is one number at every value: not spread.)
    if (preset && !preset->isZero()) {
      if (dry)
        wordPinned[wordOf(whole)] = true;
      if (L) {
        unlaid.insert(key);
        L = nullptr;
      }
    }
    if (dry) {
      wordOf(whole);
      wordNames[wordOf(whole)] = reg0.getName().str();
    }
    aware.insert(key);
    if (L && preset)
      preset = preset->zextOrTrunc(L->bits);
    bool same = w[0] == W && !L;
    Value next = same ? reg0.getNext() : constant(APInt::getZero(L ? L->bits : unsigned(W)));
    Value made;
    if (reg0.getReset())
      made = seq::FirRegOp::create(
          b, next, reg0.getClk(), reg0.getNameAttr(), reg0.getReset(),
          same ? reg0.getResetValue() : next, reg0.getInnerSymAttr(), reg0.getIsAsync(),
          preset ? b.getIntegerAttr(next.getType(), *preset) : IntegerAttr());
    else if (preset)
      made = seq::FirRegOp::create(b, next, reg0.getClk(), reg0.getNameAttr(),
                                   reg0.getInnerSymAttr(),
                                   b.getIntegerAttr(next.getType(), *preset));
    else
      made = seq::FirRegOp::create(b, next, reg0.getClk(), reg0.getNameAttr());
    memo[key] = made;
    pending.push_back({whole, {}, made.getDefiningOp(), at});
    if (varies(w)) {
      llvm::json::Object bits;
      for (unsigned e = 0; e < E; ++e)
        bits[std::to_string(keys[at[e]])] = w[e];
      moved.push_back(llvm::json::Object{{"register", reg0.getName().str()},
                                         {"bits", std::move(bits)}});
    }
    return true;
  }

  // A memory: the deepest's rows and the widest's bits; its writes pending.
  // A write mask of several bits whose number follows the parameter with
  // the word (a word of N lanes written by lane) is the widest's: a mask bit
  // must cover the same bits of the word at every value, so that the value's
  // mask and word are the low bits of the widest's.
  if (auto mem0 = dyn_cast<seq::FirMemOp>(op0)) {
    uint64_t depth = 0;
    uint32_t bits = 0, maskBits = 0;
    bool moves = false, sameCover = true;
    auto cover = [](seq::FirMemType type) -> uint64_t {
      auto mask = type.getMaskWidth();
      if (!mask)
        return 0;
      return *mask && type.getWidth() % *mask == 0 ? type.getWidth() / *mask : ~0ull;
    };
    SmallVector<SmallVector<Operation *>> writes(E);
    for (unsigned e = 0; e < E; ++e) {
      auto mem = cast<seq::FirMemOp>(t[e].getDefiningOp());
      auto type = mem.getType(), type0 = mem0.getType();
      moves |= type != type0;
      depth = std::max(depth, type.getDepth());
      bits = std::max(bits, type.getWidth());
      maskBits = std::max(maskBits, type.getMaskWidth().value_or(0));
      sameCover &= cover(type) == cover(type0) && cover(type) != ~0ull;
      if (mem.getReadLatency() != mem0.getReadLatency() ||
          mem.getWriteLatency() != mem0.getWriteLatency() || mem.getRuw() != mem0.getRuw() ||
          mem.getWuw() != mem0.getWuw() || mem.getInit() != mem0.getInit() ||
          bool(type.getMaskWidth()) != bool(type0.getMaskWidth()) ||
          (type.getMaskWidth() != type0.getMaskWidth() && cover(type) != cover(type0)) || mem.getInit())
        return differs(t, e, " (another kind of memory, or one with initial contents)");
      if (!claim(e, mem, key, t))
        return false;
      for (auto *user : mem->getUsers()) {
        if (isa<seq::FirMemWriteOp>(user))
          writes[e].push_back(user);
        else if (!isa<seq::FirMemReadOp>(user))
          return differs(t, e, " (a memory with a port that reads and writes: not supported)");
      }
      llvm::sort(writes[e], [](Operation *a, Operation *c) { return a->isBeforeInBlock(c); });
      if (writes[e].size() != writes[0].size())
        return differs(t, e, " (another number of write ports)");
    }
    auto type0 = mem0.getType();
    if (moves && type0.getMaskWidth() && maskBits != 1 && !sameCover)
      return fail("the memory " + show(t[0]) + " follows " + param +
                  " and is written by lanes (a mask of several bits, a bit of which covers other bits of "
                  "the word at another value: not supported)");
    // (Rows in a layout: the layout's bits. Not where lanes are written.)
    L = rowsOf(key);
    if (maskBits > 1) {
      if (dry)
        memoryPinned.insert(key);
      if (L) {
        unlaid.insert(key);
        L = nullptr;
      }
    }
    if (L)
      bits = L->bits;
    auto type = seq::FirMemType::get(b.getContext(), depth, bits,
                                     type0.getMaskWidth() ? std::optional<uint32_t>(maskBits) : std::nullopt);
    Value made = seq::FirMemOp::create(b, type, mem0.getReadLatency(), mem0.getWriteLatency(),
                                       mem0.getRuw(), mem0.getWuw(), mem0.getNameAttr(),
                                       mem0.getInnerSymAttr(), seq::FirMemInitAttr(),
                                       mem0.getPrefixAttr(), mem0.getOutputFileAttr());
    // (The design's hints on the memory, such as sv.attributes, kept.)
    made.getDefiningOp()->setDiscardableAttrs(mem0->getDiscardableAttrDictionary());
    // A memory whose bits follow the parameter is cleared at every apply of
    // a configuration (the simulator's own sweep, foldsim-fold-static): its
    // rows hold zeros above the value's bits from the target's first cycle,
    // so its reads are not masked. `foldsim.cleared`: each value's bits,
    // which foldsim-bind-sizes gives the check (foldsim-narrow-widths: a
    // memory that starts at zero, as a register does).
    {
      SmallVector<NamedAttribute> each;
      bool varies = false;
      for (unsigned e = 0; e < E; ++e) {
        unsigned w = cast<seq::FirMemOp>(t[e].getDefiningOp()).getType().getWidth();
        varies |= w != bits;
        each.push_back(b.getNamedAttr(std::to_string(keys[at[e]]), b.getI64IntegerAttr(w)));
      }
      // (Rows in a layout: cleared whole -- the bits between the fields of
      // one value are a field's at another -- and each value's bits those
      // up to its highest field.)
      if (L) {
        each.clear();
        for (unsigned e = 0; e < E; ++e) {
          int top = 0;
          for (unsigned f = 0; f < L->fields(); ++f)
            if (L->len[f][at[e]] > 0)
              top = std::max(top, L->pos[f][at[e]] + L->len[f][at[e]]);
          each.push_back(b.getNamedAttr(std::to_string(keys[at[e]]), b.getI64IntegerAttr(top)));
        }
        each.push_back(b.getNamedAttr("spread", b.getI64IntegerAttr(0)));
        // (And the bits of a row that the fields of each value are: what the
        // check takes the others zero by -- `foldsim.spread`, the bound
        // value's `foldsim.spread_bits`, proved there of every write.)
        SmallVector<NamedAttribute> used;
        for (unsigned e = 0; e < E; ++e) {
          APInt bitsUsed = APInt::getZero(L->bits);
          for (unsigned f = 0; f < L->fields(); ++f)
            if (L->len[f][at[e]] > 0)
              bitsUsed.setBits(unsigned(L->pos[f][at[e]]),
                               unsigned(L->pos[f][at[e]] + L->len[f][at[e]]));
          used.push_back(b.getNamedAttr(std::to_string(keys[at[e]]),
                                        b.getIntegerAttr(b.getIntegerType(L->bits), bitsUsed)));
        }
        made.getDefiningOp()->setAttr("foldsim.spread", b.getDictionaryAttr(used));
      }
      if (varies || L)
        made.getDefiningOp()->setAttr(kCleared, b.getDictionaryAttr(each));
    }
    memo[key] = made;
    memoryKey[made.getDefiningOp()] = key;
    for (unsigned k = 0; k < writes[0].size(); ++k) {
      Pending p{{}, {}, made.getDefiningOp(), at, whole};
      for (unsigned e = 0; e < E; ++e) {
        p.writes.push_back(writes[e][k]);
        stateOf[at[e]].try_emplace(writes[e][k], key);
      }
      pending.push_back(std::move(p));
    }
    if (moves) {
      llvm::json::Object rows, width;
      for (unsigned e = 0; e < E; ++e) {
        auto type = cast<seq::FirMemOp>(t[e].getDefiningOp()).getType();
        rows[std::to_string(keys[at[e]])] = int64_t(type.getDepth());
        width[std::to_string(keys[at[e]])] = int64_t(type.getWidth());
      }
      moved.push_back(llvm::json::Object{{"memory", mem0.getName().value_or("").str()},
                                         {"depth", std::move(rows)},
                                         {"bits", std::move(width)}});
    }
    return true;
  }

  // (Under `select` a concat's zeros are no fields, and the operands of an
  // operation of any number are put in places: see below.)
  bool ragged = select &&
                isa<comb::ConcatOp, comb::AndOp, comb::OrOp, comb::XorOp, comb::AddOp,
                    comb::MulOp>(op0) &&
                llvm::any_of(t, [&](Value v) {
                  return v.getDefiningOp()->getNumOperands() != op0->getNumOperands();
                });
  if (!ragged && !sameOperands())
    return false;
  auto all = [&]() {
    for (unsigned i = 0; i < op0->getNumOperands(); ++i)
      need.push_back(operand(t, i));
  };

  // A memory's read: the address zero-extended, the data as the row holds
  // it (a memory whose bits follow the parameter is cleared at every apply:
  // no row has bits above the value's).
  if (auto read0 = dyn_cast<seq::FirMemReadOp>(op0)) {
    // A read of a memory of read latency 1 or more is state: its data is
    // the row of an address of a cycle before, so (as a register) it is made
    // once its memory is, its address, clock and enable pending, and the
    // walk ends at it. (Walked through, a read whose address follows from
    // its own data, a cycle later, would be a cycle of logic.)
    auto mem0 = read0.getMemory().getDefiningOp<seq::FirMemOp>();
    if (deferReads && mem0 && mem0.getReadLatency() > 0) {
      if (!build) {
        need.push_back(operand(t, 0));
        return true;
      }
      Value mem = val(operand(t, 0), -1);
      auto type = cast<seq::FirMemType>(mem.getType());
      unsigned aw = std::max(1u, llvm::Log2_64_Ceil(type.getDepth()));
      auto data = seq::FirMemReadOp::create(
          b, mem, constant(APInt::getZero(aw)), read0.getClk(),
          read0.getEnable() ? constant(APInt::getZero(1)) : Value());
      memo[key] = mem.getDefiningOp()->hasAttr(kCleared) ? Value(data) : masked(data, w);
      rowOf(mem.getDefiningOp(), whole);
      if (const Layout *lm = rowsOf(mem.getDefiningOp()); (dry && rowsLaid) || lm) {
        // (A row in a layout: read as it is.)
        aware.insert(key);
        if (lm && lm != L)
          memo[key] = relaid(whole, data, lm, L);
      }
      // (The whole tuple, a place each value: a read some values have not
      // has its operands' tuples as a register's are.)
      pending.push_back({whole, {}, data.getOperation(), at});
      return true;
    }
    all();
    if (!build)
      return true;
    Value mem = val(operand(t, 0), -1);
    auto type = cast<seq::FirMemType>(mem.getType());
    unsigned aw = std::max(1u, llvm::Log2_64_Ceil(type.getDepth()));
    Value enable = read0.getEnable() ? val(operand(t, 3), 1) : Value();
    Value data = seq::FirMemReadOp::create(b, mem, val(operand(t, 1), int(aw)),
                                           val(operand(t, 2), -1), enable);
    memo[key] = mem.getDefiningOp()->hasAttr(kCleared) ? data : masked(data, w);
    rowOf(mem.getDefiningOp(), whole);
    if (const Layout *lm = rowsOf(mem.getDefiningOp()); (dry && rowsLaid) || lm) {
      aware.insert(key);
      if (lm && lm != L)
        memo[key] = relaid(whole, data, lm, L);
    }
    return true;
  }

  // Bitwise and arithmetic operations of any number of operands.
  auto nary = [&](auto base, bool wraps) {
    // (`select`: more operands at some values than at others -- a reduction
    // over N terms: each in its place, the first places where a value has
    // fewer; a place that a value has no operand in is the operation's
    // identity there, by a run-time bit.)
    if (ragged) {
      SmallVector<SmallVector<Value>> lists(E);
      for (unsigned e = 0; e < E; ++e)
        for (auto o : t[e].getDefiningOp()->getOperands())
          lists[e].push_back(o);
      auto places = aligned(lists, false);
      // (Of words in a layout: AND, OR, XOR as they are, on the operands in
      // the layout; a constant operand spread here, not a node.)
      const Layout *l = wraps || isa<comb::MulOp>(op0) ? nullptr : L;
      bool bitwise = !wraps && !isa<comb::MulOp>(op0);
      for (auto &place : places)
        if (!l || !isConstant(place))
          need.push_back(place);
      if (!build)
        return true;
      unsigned bits = l ? l->bits : unsigned(W);
      APInt identity = isa<comb::AndOp>(op0)   ? APInt::getAllOnes(bits)
                       : isa<comb::MulOp>(op0) ? APInt(bits, 1)
                                               : APInt::getZero(bits);
      SmallVector<Value> operands;
      for (auto &place : places) {
        if (bitwise)
          join(whole, place);
        Value v = bitwise ? in(place, W, l) : val(place, W);
        at.clear();
        present(whole, &at);
        operands.push_back(gated(v,
                                 identity.isZero() && zeroWhereAbsent(place) ? Value()
                                                                             : presentAt(place),
                                 identity));
      }
      if (bitwise)
        aware.insert(key);
      using Op = decltype(base);
      Value made = hint(Op::create(b, operands, base.getTwoState()));
      memo[key] = wraps ? masked(made, w) : made;
      return true;
    }
    const Layout *l = wraps || isa<comb::MulOp>(op0) ? nullptr : L;
    bool bitwise = !wraps && !isa<comb::MulOp>(op0);
    for (unsigned i = 0; i < op0->getNumOperands(); ++i)
      if (!l || !isConstant(operand(t, i)))
        need.push_back(operand(t, i));
    if (!build)
      return true;
    SmallVector<Value> operands;
    for (unsigned i = 0; i < op0->getNumOperands(); ++i) {
      if (bitwise)
        join(whole, operand(t, i));
      operands.push_back(bitwise ? in(operand(t, i), W, l) : val(operand(t, i), W));
    }
    if (bitwise)
      aware.insert(key);
    using Op = decltype(base);
    Value made = hint(Op::create(b, operands, base.getTwoState()));
    memo[key] = wraps ? masked(made, w) : made;
    return true;
  };
  if (auto x = dyn_cast<comb::AndOp>(op0))
    return nary(x, false);
  if (auto x = dyn_cast<comb::OrOp>(op0))
    return nary(x, false);
  if (auto x = dyn_cast<comb::XorOp>(op0))
    return nary(x, false);
  if (auto x = dyn_cast<comb::AddOp>(op0))
    return nary(x, true);
  if (auto x = dyn_cast<comb::MulOp>(op0))
    return nary(x, true);

  auto binary = [&](auto base, bool wraps) {
    all();
    if (!build)
      return true;
    using Op = decltype(base);
    Value made = hint(Op::create(b, val(operand(t, 0), W), val(operand(t, 1), W),
                                 base.getTwoState()));
    memo[key] = wraps ? masked(made, w) : made;
    return true;
  };
  if (auto sub = dyn_cast<comb::SubOp>(op0)) {
    // All ones less x is x with its bits inverted, at any width.
    bool inverts = llvm::all_of(t, [](Value v) {
      auto c = v.getDefiningOp()->getOperand(0).getDefiningOp<hw::ConstantOp>();
      return c && c.getValue().isAllOnes();
    });
    if (!inverts)
      return binary(sub, true);
    all();
    if (!build)
      return true;
    memo[key] = hint(comb::XorOp::create(b, val(operand(t, 1), W), val(operand(t, 0), W),
                                         sub.getTwoState()));
    return true;
  }
  if (auto x = dyn_cast<comb::ShlOp>(op0))
    return binary(x, true);
  if (auto x = dyn_cast<comb::ShrUOp>(op0))
    return binary(x, false);
  // A signed shift right of bits that follow the parameter: the operand
  // sign-extended from the value's top bit, the result its bits.
  if (auto shrs = dyn_cast<comb::ShrSOp>(op0); shrs && select && varies(w)) {
    all();
    if (!build)
      return true;
    memo[key] = masked(hint(comb::ShrSOp::create(b, signExtended(val(operand(t, 0), W), w),
                                                 val(operand(t, 1), W), shrs.getTwoState())),
                       w);
    return true;
  }
  // A division or a modulus by a constant that is a power of two at every
  // value (not the same one): a shift by its run-time exponent, a mask of
  // its run-time number less one -- no divider by a run-time number.
  if (isa<comb::DivUOp, comb::ModUOp>(op0)) {
    SmallVector<APInt> divisors;
    for (Value v : t) {
      auto c = v.getDefiningOp()->getOperand(1).getDefiningOp<hw::ConstantOp>();
      if (c && c.getValue().isPowerOf2())
        divisors.push_back(c.getValue().zextOrTrunc(unsigned(W)));
    }
    if (divisors.size() == t.size() &&
        llvm::any_of(divisors, [&](const APInt &d) { return d != divisors[0]; })) {
      need.push_back(operand(t, 0));
      if (!build)
        return true;
      SmallVector<APInt> numbers;
      for (auto &d : divisors)
        numbers.push_back(isa<comb::DivUOp>(op0) ? APInt(unsigned(W), d.logBase2()) : d - 1);
      Value x = val(operand(t, 0), W);
      memo[key] = isa<comb::DivUOp>(op0)
                      ? hint(shiftBy(x, numbers, false))
                      : hint(b.createOrFold<comb::AndOp>(x, runtime(numbers, unsigned(W), "mask")));
      return true;
    }
  }
  if (auto x = dyn_cast<comb::DivUOp>(op0))
    return binary(x, false);
  if (auto x = dyn_cast<comb::ModUOp>(op0))
    return binary(x, false);

  if (auto mux = dyn_cast<comb::MuxOp>(op0)) {
    for (unsigned i = 0; i < 3; ++i)
      if (!L || !i || !isConstant(operand(t, i)))
        need.push_back(operand(t, i));
    if (!build)
      return true;
    // (Of words in a layout: the mux as it is, on the arms in the layout.)
    join(whole, operand(t, 1));
    join(whole, operand(t, 2));
    aware.insert(key);
    Value cond = val(operand(t, 0), 1);
    Value high = in(operand(t, 1), W, L), low = in(operand(t, 2), W, L);
    memo[key] = hint(comb::MuxOp::create(b, cond, high, low, mux.getTwoState()));
    return true;
  }

  if (auto icmp = dyn_cast<comb::ICmpOp>(op0)) {
    auto ow = widths(operand(t, 0));
    for (unsigned e = 1; e < E; ++e)
      if (cast<comb::ICmpOp>(t[e].getDefiningOp()).getPredicate() != icmp.getPredicate())
        return differs(t, e, " (another compare)");
    bool sign = varies(ow) && comb::ICmpOp::isPredicateSigned(icmp.getPredicate());
    if (sign && !select)
      return fail("the signed compare " + show(t[0]) + " is of bits that follow " + param +
                  " (not supported)");
    // (Equal or not, of two words in one layout, or of one and a constant:
    // compared as they are -- the layout is one to one, and zero between.)
    bool equality = icmp.getPredicate() == comb::ICmpPredicate::eq ||
                    icmp.getPredicate() == comb::ICmpPredicate::ne;
    const Layout *l0 = layoutOf(operand(t, 0)), *l1 = layoutOf(operand(t, 1));
    bool c0 = isConstant(operand(t, 0)), c1 = isConstant(operand(t, 1));
    const Layout *spread = !equality ? nullptr
                           : c1      ? l0
                           : c0      ? l1
                           : l0 && l1 && sameCoords(l0, l1) ? l0
                                                            : nullptr;
    for (unsigned i = 0; i < 2; ++i)
      if (!spread || !(i ? c1 : c0))
        need.push_back(operand(t, i));
    if (!build)
      return true;
    if (spread) {
      Value lhs = raw(operand(t, 0), c0 ? spread : l0), rhs = raw(operand(t, 1), c1 ? spread : l1);
      unsigned bits = unsigned(std::max(widthOf(lhs), widthOf(rhs)));
      memo[key] = hint(comb::ICmpOp::create(b, icmp.getPredicate(), zext(lhs, bits),
                                            zext(rhs, bits), icmp.getTwoState()));
      return true;
    }
    bool was = quiet;
    quiet = quiet || equality;
    if (dry && equality && !c0 && !c1 && isWord(operand(t, 0)) && isWord(operand(t, 1)))
      compared.push_back({wordOf(operand(t, 0)), wordOf(operand(t, 1))});
    Value lhs = val(operand(t, 0), most(ow)), rhs = val(operand(t, 1), most(ow));
    quiet = was;
    auto predicate = icmp.getPredicate();
    if (sign) {
      // (Both of w[e] bits, zeros above: with the top bit at the value
      // inverted, the unsigned order is the signed one -- an xor before the
      // compare, not a carry chain to extend the sign.)
      ++signs;
      Value top = runtime(signTops(ow, unsigned(most(ow))), unsigned(most(ow)), "sign");
      lhs = comb::XorOp::create(b, lhs, top);
      rhs = b.createOrFold<comb::XorOp>(rhs, top);
      predicate = unsignedOf(predicate);
    }
    memo[key] = hint(comb::ICmpOp::create(b, predicate, lhs, rhs, icmp.getTwoState()));
    return true;
  }

  if (auto parity = dyn_cast<comb::ParityOp>(op0)) {
    all();
    if (!build)
      return true;
    // (Of a word in a layout: its bits wherever they are.)
    Value input = layoutOf(operand(t, 0))
                      ? memo.at(keyOf(operand(t, 0)))
                      : in(operand(t, 0), most(widths(operand(t, 0))), nullptr);
    memo[key] = hint(comb::ParityOp::create(b, input, parity.getTwoState()));
    return true;
  }

  // A part read back out of the word it was concatenated in (an element of a
  // packed array, read where the array is read as bits): at every value the
  // same part, counted from the low end, and the whole of it. The part
  // itself, at whatever offset each value packs it -- no field at a low bit
  // that follows the parameter.
  if (isa<comb::ExtractOp>(op0)) {
    // (By every elaboration, as an operand tuple is: none where the tuple
    // has none.)
    Tuple part(whole.size(), Value());
    std::optional<unsigned> place;
    unsigned found = 0;
    for (unsigned e = 0; e < E; ++e) {
      auto extract = cast<comb::ExtractOp>(t[e].getDefiningOp());
      auto concat = extract.getInput().getDefiningOp<comb::ConcatOp>();
      if (!concat)
        break;
      unsigned low = extract.getLowBit(), bits = unsigned(w[e]), offset = 0;
      for (unsigned i = concat.getNumOperands(); i-- > 0 && offset <= low;) {
        Value operand = concat.getOperand(i);
        unsigned n = unsigned(widthOf(operand)), index = concat.getNumOperands() - 1 - i;
        if (offset == low && n == bits && place.value_or(index) == index) {
          place = index;
          part[at[e]] = operand;
          ++found;
        }
        offset += n;
      }
      if (found != e + 1)
        break;
    }
    if (found == E) {
      need.push_back(part);
      if (!build)
        return true;
      // (The part's word: of its class, and in its layout.)
      join(whole, part);
      if (dry || (L && L == layoutOf(part))) {
        aware.insert(key);
        memo[key] = L ? memo.at(keyOf(part)) : in(part, W, nullptr);
        return true;
      }
      memo[key] = val(part, W);
      return true;
    }
  }

  // A field: at a fixed low bit, or at one that follows the parameter.
  if (isa<comb::ExtractOp>(op0)) {
    Tuple from = peeled(operand(t, 0));
    auto fw = widths(from);
    SmallVector<APInt> lows;
    bool mask = false;
    unsigned low = 0;
    for (unsigned e = 0; e < E; ++e) {
      unsigned l = cast<comb::ExtractOp>(t[e].getDefiningOp()).getLowBit();
      low = std::max(low, l);
      lows.push_back(APInt(32, l));
      // Bits of the operand above the field, which a wider extract takes.
      mask |= int(l) + w[e] < fw[e] && w[e] < W;
    }
    need.push_back(from);
    if (!build)
      return true;
    // (Of a word in a layout, or into one: the bits moved from their places
    // to their places -- wiring where the field keeps its distance.)
    if (dry) {
      SmallVector<int> off(this->E(), 0), len(this->E(), 0);
      for (unsigned e = 0; e < E; ++e) {
        off[at[e]] = int(lows[e].getZExtValue());
        len[at[e]] = w[e];
      }
      attach(from, off, len, whole);
      aware.insert(key);
    }
    if (const Layout *lf = layoutOf(from); lf || L) {
      SmallVector<int> off, len(w.begin(), w.end());
      for (auto &l : lows)
        off.push_back(int(l.getZExtValue()));
      unsigned bits = L ? L->bits : unsigned(W);
      SmallVector<Term> terms;
      pieces(memo.at(keyOf(from)), lf, L, off, offsetsAt(0), len, fw, bits, terms);
      aware.insert(key);
      memo[key] = hint(assemble(terms, bits));
      return true;
    }
    bool was = quiet;
    quiet = true;
    bool moves = llvm::any_of(lows, [&](const APInt &l) { return l != lows[0]; });
    unsigned width = unsigned(std::max(most(fw), int(moves ? 0 : low) + W));
    Value input = val(from, int(width));
    if (moves) {
      ++shifts;
      if (::getenv("FOLDSIM_LAYOUT_DEBUG"))
      {
        std::string text = show(present(from)[0]);
        shiftNote = "..." + text.substr(text.size() > 100 ? text.size() - 100 : 0) + " at";
        for (unsigned e = 0; e < E; ++e)
          shiftNote += " " + std::to_string(lows[e].getZExtValue()) + "+" + std::to_string(w[e]) + "/" +
                       std::to_string(fw[e]);
        shiftNote += layoutOf(from) ? " (laid)" : "";
      }
      input = shiftBy(input, lows, false);
      low = 0;
    }
    quiet = was;
    Value made = hint(b.createOrFold<comb::ExtractOp>(b.getIntegerType(unsigned(W)), input, low));
    memo[key] = mask ? masked(made, w) : made;
    return true;
  }

  // Fields side by side: each at its offset, a constant or one that follows
  // the parameter.
  // (`select`: with zeros between the fields at some values -- a field
  // zero-extended where it has fewer bits -- or more fields at some than at
  // others -- a word of N elements -- the fields that are not zeros, each
  // in its place (the last places where a value has fewer: element 0 is the
  // lowest) and at its offset; a place that a value has no field in is
  // zeros there, by a run-time bit.)
  if (ragged && isa<comb::ConcatOp>(op0)) {
    SmallVector<SmallVector<Value>> lists(E);
    SmallVector<SmallVector<unsigned>> offsetsOf(E);
    for (unsigned e = 0; e < E; ++e) {
      auto *op = t[e].getDefiningOp();
      unsigned offset = unsigned(w[e]);
      for (unsigned i = 0; i < op->getNumOperands(); ++i) {
        offset -= unsigned(widthOf(op->getOperand(i)));
        auto c = op->getOperand(i).getDefiningOp<hw::ConstantOp>();
        if (!c || !c.getValue().isZero()) {
          lists[e].push_back(op->getOperand(i));
          offsetsOf[e].push_back(offset);
        }
      }
    }
    auto places = aligned(lists, true);
    for (auto &place : places)
      need.push_back(place);
    if (!build)
      return true;
    // (A value's fields are places in a row: the place of its first.)
    SmallVector<unsigned> start(E, 0);
    for (unsigned e = 0; e < E; ++e)
      while (start[e] < places.size() && !places[start[e]][at[e]])
        ++start[e];
    // (A word in a layout, or of fields that are: each field's bits moved
    // from their places to their places.)
    bool laid = bool(L);
    for (auto &place : places)
      laid |= bool(layoutOf(place));
    if (dry || laid) {
      SmallVector<Term> moved;
      unsigned bits = L ? L->bits : unsigned(W);
      for (auto [p, place] : llvm::enumerate(places)) {
        SmallVector<int> off(E, 0), len(E, 0);
        for (unsigned e = 0; e < E; ++e)
          if (place[at[e]]) {
            off[e] = int(offsetsOf[e][p - start[e]]);
            len[e] = widthOf(place[at[e]]);
          }
        if (dry) {
          SmallVector<int> offs(this->E(), 0), lens(this->E(), 0);
          for (unsigned e = 0; e < E; ++e) {
            offs[at[e]] = off[e];
            lens[at[e]] = len[e];
          }
          attach(whole, offs, lens, place);
          continue;
        }
        const Layout *lp = layoutOf(place);
        Value part = lp ? memo.at(keyOf(place)) : val(place, -1);
        part = gated(part, zeroWhereAbsent(place) ? Value() : presentAt(place),
                     APInt::getZero(unsigned(widthOf(part))));
        pieces(part, lp, L, offsetsAt(0), off, len, len, bits, moved);
      }
      aware.insert(key);
      if (!dry) {
        memo[key] = hint(assemble(moved, bits));
        return true;
      }
    }
    bool was = quiet;
    quiet = true;
    SmallVector<Value> terms;
    for (auto [p, place] : llvm::enumerate(places)) {
      // (Its offset at a value that has it; elsewhere, where nothing reads
      // it, the first one's.)
      SmallVector<APInt> offsets;
      std::optional<unsigned> first;
      for (unsigned e = 0; e < E; ++e) {
        std::optional<unsigned> offset;
        if (place[at[e]])
          offset = offsetsOf[e][p - start[e]];
        if (offset && !first)
          first = offset;
        offsets.push_back(APInt(32, offset.value_or(~0u)));
      }
      for (auto &o : offsets)
        if (o == APInt(32, ~0u))
          o = APInt(32, *first);
      Value part = gated(val(place, W), zeroWhereAbsent(place) ? Value() : presentAt(place),
                         APInt::getZero(unsigned(W)));
      bool movesAt = llvm::any_of(offsets, [&](const APInt &o) { return o != offsets[0]; });
      unsigned low = unsigned(offsets[0].getZExtValue());
      if (movesAt) {
        ++shifts;
        part = shiftBy(part, offsets, true);
      } else if (low) {
        part = b.createOrFold<comb::ConcatOp>(
            b.createOrFold<comb::ExtractOp>(b.getIntegerType(unsigned(W) - low), part, 0),
            constant(APInt::getZero(low)));
      }
      terms.push_back(part);
    }
    quiet = was;
    memo[key] = terms.empty()      ? constant(APInt::getZero(unsigned(W)))
                : terms.size() == 1 ? terms[0]
                                    : hint(comb::OrOp::create(b, terms, true));
    return true;
  }
  if (isa<comb::ConcatOp>(op0)) {
    unsigned n = op0->getNumOperands();
    // (`select`) A field taken out of one word and put in another -- an
    // operand that is bits of a source at a low bit, here at an offset, one
    // of which follows the parameter: the source's bits themselves, moved by
    // the offset less the low bit and ANDed with the field's window. Where
    // that difference is one number at every value (the fields below it in
    // both words grow alike: a record passed on under a tag that widens)
    // the move is wiring and the AND logic at the window's edges alone; else
    // one select among the moves. In place of the field taken (a select of
    // the source at each value's low bit) and then placed (another).
    SmallVector<Tuple> sources(n);
    bool fixed = true;
    for (unsigned i = 0; i < n; ++i)
      fixed &= !varies(widths(operand(t, i)));
    if (select && !fixed && !dry) {
      SmallVector<unsigned> offsets(E, 0);
      for (unsigned i = n; i-- > 0;) {
        Tuple opnd = operand(t, i);
        Tuple source(whole.size(), Value());
        bool taken = true, moves = false;
        for (unsigned e = 0; e < E && taken; ++e) {
          auto extract = opnd[at[e]].getDefiningOp<comb::ExtractOp>();
          taken = bool(extract);
          if (!taken)
            break;
          source[at[e]] = extract.getInput();
          moves |= extract.getLowBit() != cast<comb::ExtractOp>(opnd[at[0]].getDefiningOp()).getLowBit() ||
                   offsets[e] != offsets[0];
        }
        if (taken && moves)
          sources[i] = source;
        for (unsigned e = 0; e < E; ++e)
          offsets[e] += unsigned(widthOf(opnd[at[e]]));
      }
    }
    // (A word in a layout, of fields that are, or of a source that is: the
    // fields as they are, each moved from its places to its places.)
    bool laid = bool(L);
    for (unsigned i = 0; i < n && plan; ++i)
      laid |= bool(layoutOf(operand(t, i))) || (!sources[i].empty() && layoutOf(sources[i]));
    if (laid)
      sources.assign(n, Tuple());
    for (unsigned i = 0; i < n; ++i)
      need.push_back(sources[i].empty() ? operand(t, i) : sources[i]);
    if (!build)
      return true;
    if (dry || laid) {
      SmallVector<Term> moved;
      unsigned bits = L ? L->bits : unsigned(W);
      SmallVector<int> off(E, 0);
      for (unsigned i = n; i-- > 0;) {
        Tuple opnd = operand(t, i);
        SmallVector<int> len;
        for (unsigned e = 0; e < E; ++e)
          len.push_back(widthOf(opnd[at[e]]));
        bool zeros = llvm::all_of(present(opnd), [](Value v) {
          auto c = v.getDefiningOp<hw::ConstantOp>();
          return c && c.getValue().isZero();
        });
        if (dry && !zeros) {
          SmallVector<int> offs(this->E(), 0), lens(this->E(), 0);
          for (unsigned e = 0; e < E; ++e) {
            offs[at[e]] = off[e];
            lens[at[e]] = len[e];
          }
          attach(whole, offs, lens, opnd);
        } else if (!zeros) {
          const Layout *lo = layoutOf(opnd);
          pieces(lo ? memo.at(keyOf(opnd)) : val(opnd, -1), lo, L, offsetsAt(0), off, len,
                 len, bits, moved);
        }
        for (unsigned e = 0; e < E; ++e)
          off[e] += len[e];
      }
      aware.insert(key);
      if (!dry) {
        memo[key] = hint(assemble(moved, bits));
        return true;
      }
    }
    bool was = quiet;
    quiet = true;
    // (Fields that neither move nor change their bits: a concat as it was.)
    if (fixed) {
      SmallVector<Value> parts;
      for (unsigned i = 0; i < n; ++i)
        parts.push_back(val(operand(t, i), widthOf(op0->getOperand(i))));
      quiet = was;
      memo[key] = hint(b.createOrFold<comb::ConcatOp>(parts));
      return true;
    }
    SmallVector<APInt> offsets(E, APInt(32, 0));
    SmallVector<Value> terms;
    for (unsigned i = n; i-- > 0;) {
      Tuple part = present(operand(t, i));
      bool zeros = llvm::all_of(part, [](Value v) {
        auto c = v.getDefiningOp<hw::ConstantOp>();
        return c && c.getValue().isZero();
      });
      if (!zeros && !sources[i].empty()) {
        // (The source at the bits of both words; each value's move, left
        // or right; the word's bits of it under the field's window.)
        Tuple opnd = operand(t, i);
        unsigned wide = std::max(unsigned(W), unsigned(most(widths(sources[i]))));
        Value source = val(sources[i], int(wide));
        SmallVector<int64_t> moves;
        SmallVector<APInt> windows;
        for (unsigned e = 0; e < E; ++e) {
          auto extract = cast<comb::ExtractOp>(opnd[this->at[e]].getDefiningOp());
          moves.push_back(int64_t(offsets[e].getZExtValue()) - int64_t(extract.getLowBit()));
          windows.push_back(APInt::getBitsSet(unsigned(W), unsigned(offsets[e].getZExtValue()),
                                              unsigned(offsets[e].getZExtValue()) + unsigned(widthOf(part[e]))));
        }
        auto moved = [&](int64_t by) -> Value {
          Value amount = constant(APInt(wide, std::min<uint64_t>(uint64_t(by < 0 ? -by : by), wide)));
          return by < 0 ? b.createOrFold<comb::ShrUOp>(source, amount) : b.createOrFold<comb::ShlOp>(source, amount);
        };
        SmallVector<int64_t> distinct;
        for (int64_t m : moves)
          if (!llvm::is_contained(distinct, m))
            distinct.push_back(m);
        Value field = moved(distinct.back());
        for (int64_t m : llvm::reverse(ArrayRef<int64_t>(distinct).drop_back())) {
          SmallVector<APInt> flags;
          for (int64_t x : moves)
            flags.push_back(APInt(1, x == m));
          field = marked(comb::MuxOp::create(b, runtime(flags, 1, roleOf("select", "moved")), moved(m), field), "MOVED");
          bitsMoved += wide;
        }
        ++shifts;
        field = b.createOrFold<comb::ExtractOp>(b.getIntegerType(unsigned(W)), field, 0);
        terms.push_back(b.createOrFold<comb::AndOp>(field, runtimeBits(windows, unsigned(W), "mask")));
      } else if (!zeros) {
        Value field = val(operand(t, i), W);
        bool movesAt = llvm::any_of(offsets, [&](const APInt &o) { return o != offsets[0]; });
        unsigned at = unsigned(offsets[0].getZExtValue());
        if (movesAt) {
          ++shifts;
          field = shiftBy(field, offsets, true);
        } else if (at) {
          field = b.createOrFold<comb::ConcatOp>(
              b.createOrFold<comb::ExtractOp>(b.getIntegerType(unsigned(W) - at), field, 0),
              constant(APInt::getZero(at)));
        }
        terms.push_back(field);
      }
      for (unsigned e = 0; e < E; ++e)
        offsets[e] += unsigned(widthOf(part[e]));
    }
    quiet = was;
    memo[key] = terms.empty()      ? constant(APInt::getZero(unsigned(W)))
                : terms.size() == 1 ? terms[0]
                                    : hint(comb::OrOp::create(b, terms, true));
    return true;
  }

  // Copies of one bit.
  if (isa<comb::ReplicateOp>(op0) && !varies(widths(operand(t, 0))) &&
      widths(operand(t, 0))[0] == 1 && varies(w)) {
    all();
    if (!build)
      return true;
    memo[key] = masked(
        comb::ReplicateOp::create(b, b.getIntegerType(unsigned(W)), val(operand(t, 0), 1)), w);
    return true;
  }

  // Anything else: the same operation, where nothing at it follows the
  // parameter.
  if (op0->getNumRegions() || op0->getNumSuccessors())
    return fail(show(t[0]) + ": not supported");
  if (E != this->E() && (isa<hw::InstanceOp>(op0) || op0->getNumResults() == 0))
    return fail(show(t[0]) + " is at some values of " + param +
                " only (an instance or an effect that a flag would select: not supported)");
  for (unsigned i = 0; i < op0->getNumOperands(); ++i)
    if (varies(widths(operand(t, i))))
      return fail("an operand of " + show(t[0]) + " has bits that follow " + param +
                  " (not supported for this operation)");
  for (unsigned e = 1; e < E; ++e) {
    auto *op = t[e].getDefiningOp();
    if (op->getAttrDictionary() != op0->getAttrDictionary() ||
        !std::equal(op->result_type_begin(), op->result_type_end(), op0->result_type_begin(),
                    op0->result_type_end()))
      return differs(t, e, " (other attributes or result types)");
  }
  all();
  if (!build)
    return true;
  for (unsigned e = 0; e < E; ++e)
    if (isa<hw::InstanceOp>(op0) && !claim(e, t[e].getDefiningOp(), key, t))
      return false;
  auto *clone = b.clone(*op0);
  for (unsigned i = 0; i < op0->getNumOperands(); ++i)
    clone->setOperand(i, val(operand(t, i), widthOf(op0->getOperand(i))));
  for (unsigned r = 0; r < op0->getNumResults(); ++r) {
    Tuple results;
    for (auto v : whole)
      results.push_back(v ? v.getDefiningOp()->getResult(r) : Value());
    auto resultKey = keyOf(results);
    memo[resultKey] = clone->getResult(r);
    // (Another result than the one asked for, of a word kept in a layout.)
    if (resultKey != key) {
      if (dry) {
        if (settled.insert(resultKey).second)
          this->whole(results);
      } else if (const Layout *l = layoutOf(resultKey)) {
        spreadOf[resultKey] = {memo[resultKey], relaid(results, memo[resultKey], nullptr, l)};
        memo[resultKey] = spreadOf[resultKey].second;
      }
    }
  }
  return true;
}

bool Generalizer::finishPending() {
  // (Generating one's operands may add others.)
  for (size_t k = 0; k < pending.size(); ++k) {
    auto p = pending[k];
    if (auto read = dyn_cast<seq::FirMemReadOp>(p.made)) {
      // A read of latency 1 or more: its address, clock and enable.
      auto mem = read.getMemory().getDefiningOp<seq::FirMemOp>();
      root = ("a read of memory '" + mem.getName().value_or("") + "'").str();
      unsigned aw = std::max(1u, llvm::Log2_64_Ceil(mem.getType().getDepth()));
      unsigned operands = read.getEnable() ? 4 : 3;
      for (unsigned i = 1; i < operands; ++i) {
        Tuple t = operand(p.regs, i);
        if (!generate(t))
          return false;
        p.made->setOperand(i, val(t, i == 1 ? int(aw) : i == 2 ? -1 : 1));
      }
      continue;
    }
    if (p.writes.empty()) {
      // (The register of the first value that has it: state may be at
      // smaller values only -- an element a stage computes there that the
      // largest computes later.)
      Tuple regs = present(p.regs);
      auto reg0 = cast<seq::FirRegOp>(regs[0].getDefiningOp());
      auto w = widths(regs);
      root = ("register '" + reg0.getName() + "'").str();
      unsigned operands = reg0.getReset() ? 4 : 2;
      for (unsigned i = 0; i < operands; ++i) {
        Tuple t = operand(p.regs, i);
        if (!generate(t))
          return false;
        if (i == 1 || i == 2) {
          p.made->setOperand(i, val(t, i == 1 ? -1 : 1));
          continue;
        }
        // (Its next and reset values: words of its class, in its layout.)
        join(p.regs, t);
        at.clear();
        present(p.regs, &at);
        p.made->setOperand(i, in(t, most(w), layoutOf(p.regs)));
      }
      continue;
    }
    SmallVector<seq::FirMemWriteOp> writes;
    for (auto *op : p.writes)
      writes.push_back(cast<seq::FirMemWriteOp>(op));
    auto mem = cast<seq::FirMemOp>(p.made);
    root = ("a write of memory '" + mem.getName().value_or("") + "'").str();
    auto type = mem.getType();
    unsigned aw = std::max(1u, llvm::Log2_64_Ceil(type.getDepth()));
    auto part = [&](auto get, int width) -> Value {
      Tuple t(E());
      for (auto [i, write] : llvm::enumerate(writes)) {
        if (bool(get(write)) != bool(get(writes[0]))) {
          fail("a write port with another enable or mask");
          return {};
        }
        if (!get(write))
          return {};
        t[p.es[i]] = get(write);
      }
      return generate(t) ? val(t, width) : Value();
    };
    Value address = part([](seq::FirMemWriteOp o) { return o.getAddress(); }, int(aw));
    Value clock = part([](seq::FirMemWriteOp o) { return o.getClk(); }, -1);
    Value enable = part([](seq::FirMemWriteOp o) { return o.getEnable(); }, 1);
    // (A row in a layout: written in it.)
    const Layout *lm = rowsOf(p.made);
    Value data;
    {
      Tuple t(E());
      for (auto [i, write] : llvm::enumerate(writes))
        t[p.es[i]] = write.getData();
      if (generate(t)) {
        rowOf(p.made, peeled(t));
        at.clear();
        present(t, &at);
        data = lm ? raw(t, lm) : dry && !rowsLaid ? val(t, int(type.getWidth()))
                                                  : in(t, int(type.getWidth()), nullptr);
      }
    }
    Value mask = part([](seq::FirMemWriteOp o) { return o.getMask(); },
                      type.getMaskWidth() ? int(*type.getMaskWidth()) : 1);
    if (!error.empty())
      return false;
    seq::FirMemWriteOp::create(b, mem, address, clock, enable, data, mask);
  }
  return true;
}

bool Generalizer::run() {
  stateOf.resize(E());
  // The same ports at every value, each of the base's bits at most.
  if (!pairPorts())
    return false;
  stateNamed.resize(E());
  stateKey.resize(E());
  baseInput.resize(E());
  for (unsigned e = 0; e < E(); ++e) {
    for (auto [a, arg] : llvm::enumerate(inputOf[e]))
      if (arg != kAbsent)
        baseInput[e].try_emplace(arg, unsigned(a));
    for (auto &op : *mods[e].getBodyBlock()) {
      std::string name;
      if (auto reg = dyn_cast<seq::FirRegOp>(&op))
        name = reg.getName().str();
      else if (auto mem = dyn_cast<seq::FirMemOp>(&op))
        name = mem.getName().value_or("").str();
      else
        continue;
      // (A name of several -- an unpacked array's registers, each named
      // the array -- is told apart by its order among them: the k-th of
      // the name at each value. A pairing so made is checked as any.)
      std::string key = name;
      for (unsigned k = 1; stateNamed[e].count(key); ++k)
        key = name + "#" + std::to_string(k);
      stateNamed[e].try_emplace(key, &op);
      stateKey[e][&op] = key;
    }
  }
  auto *body = base.getBodyBlock();
  auto *output = body->getTerminator();
  // (Each elaboration's operations, before any is made here.)
  SmallVector<SmallVector<Operation *>> ops(E());
  for (unsigned e = 0; e < E(); ++e)
    for (auto &op : mods[e].getBodyBlock()->without_terminator())
      ops[e].push_back(&op);
  auto &old = ops[0];
  SmallVector<Value> results;
  for (unsigned o = 0; o < output->getNumOperands(); ++o) {
    root = ("output '" + base.getOutputName(o) + "'").str();
    Tuple t;
    for (unsigned e = 0; e < E(); ++e)
      t.push_back(outputOf[e][o] == kAbsent
                      ? Value()
                      : mods[e].getBodyBlock()->getTerminator()->getOperand(outputOf[e][o]));
    if (!generate(t))
      return false;
    Value made = val(t, widthOf(output->getOperand(o)));
    // (An output absent at a value -- a port of an array whose length
    // follows the parameter, past the value's length -- is zero there: what
    // the netlist makes of it beside the ports kept (a word of every
    // element's bit, the value's narrower word zero-extended) is then the
    // value's.)
    if (llvm::any_of(t, [](Value v) { return !v; })) {
      at.clear();
      SmallVector<APInt> flags;
      for (unsigned e = 0; e < E(); ++e) {
        at.push_back(e);
        flags.push_back(APInt(1, bool(t[e])));
      }
      ++gates;
      Value flag = runtime(flags, 1, "present");
      if (widthOf(made) > 0) {
        made = gated(made, flag, APInt::getZero(unsigned(widthOf(made))));
      } else if (int64_t bits = hw::getBitWidth(made.getType()); bits > 0) {
        Type type = made.getType();
        Value word = hw::BitcastOp::create(b, b.getIntegerType(unsigned(bits)), made);
        made = hw::BitcastOp::create(b, type, gated(word, flag, APInt::getZero(unsigned(bits))));
      }
    }
    results.push_back(made);
  }
#ifdef FOLDSIM_PROFILE
  // FOLDSIM_PROFILE: an observer (foldsim/Observers.h) is state no output
  // reads, by definition: each is a root as an output is, the register of
  // its name at the values that have it. A value whose model has observers
  // (its target-cycle counter: it was built with them) but not this one --
  // logic a generate keeps at other sizes only, or a register the value's
  // passes made a constant: an event that never happens there -- counts
  // nothing: with `select` (a node of some values), a sampled observer is
  // held at zero there (its next and reset values `present ? v : 0`,
  // `present` a run-time bit); without, refused by name. A value's model
  // with no observers at all (built without them) is refused by name.
  SmallVector<Tuple> heldAt;
  {
    auto observer = [](Operation *op) {
      auto name = foldsim::observerOf(op);
      return isa<seq::FirRegOp>(op) && name && name->kind != "tick";
    };
    SmallVector<bool> profiled;
    for (unsigned e = 0; e < E(); ++e)
      profiled.push_back(e == 0 || llvm::any_of(ops[e], [](Operation *op) {
                           auto name = foldsim::observerOf(op);
                           return name && name->kind == "tick";
                         }));
    llvm::StringSet<> seen;
    SmallVector<std::string> names;
    // (A model built without its observers -- the build's check of a
    // profile build -- takes none of the values' models': see below.)
    for (unsigned e = 0; e < E() && llvm::any_of(ops[0], foldsim::isObserver); ++e)
      for (auto *op : ops[e])
        // (A target-cycle counter: the base's, where it has one -- a value's
        // own is made afresh by foldsim-observers once generalized.)
        if ((observer(op) || (e == 0 && foldsim::isObserver(op) && isa<seq::FirRegOp>(op))) &&
            !stateOf[e].count(op) && seen.insert(stateKey[e][op]).second)
          names.push_back(stateKey[e][op]);
    for (auto &key : names) {
      root = "observer '" + key + "'";
      Tuple t;
      bool some = false;
      for (unsigned e = 0; e < E(); ++e) {
        auto it = stateNamed[e].find(key);
        if (it == stateNamed[e].end() || !it->second || !foldsim::isObserver(it->second)) {
          // (Without `select` a node is of every value: it is refused.)
          if (!profiled[e] || !select)
            return fail(param + "=" + Twine(keys[e]) + ": no observer '" + key + "' (an observer of a "
                        "model with run-time sizes must be at every value" +
                        (profiled[e] ? "; with select, held at zero there)" : ")"));
          t.push_back(Value());
          some = true;
          continue;
        }
        t.push_back(it->second->getResult(0));
      }
      if (!generate(t))
        return false;
      if (some && foldsim::observerOf(peel(present(t)[0]).getDefiningOp())->sampled())
        heldAt.push_back(t);
    }
  }
#endif
  if (!finishPending())
    return false;
#ifdef FOLDSIM_PROFILE
  for (auto &t : heldAt) {
    auto reg = memo.at(keyOf(t)).getDefiningOp<seq::FirRegOp>();
    if (!reg)
      return fail("an observer held at zero at some values is no register once generalized");
    at.clear();
    SmallVector<APInt> flags;
    for (unsigned e = 0; e < E(); ++e) {
      at.push_back(e);
      flags.push_back(APInt(1, bool(t[e])));
    }
    ++gates;
    OpBuilder::InsertionGuard guard(b);
    b.setInsertionPoint(output);
    Value flag = runtime(flags, 1, "present");
    auto bits = unsigned(hw::getBitWidth(reg.getType()));
    Value zero = constant(APInt::getZero(bits));
    if (zero.getType() != reg.getType())
      zero = hw::BitcastOp::create(b, reg.getType(), zero);
    reg.getNextMutable().assign(comb::MuxOp::create(b, flag, reg.getNext(), zero));
    if (reg.getResetValue())
      reg.getResetValueMutable().assign(comb::MuxOp::create(b, flag, reg.getResetValue(), zero));
  }
#endif
  // State that no output reads through the same places: the elaborations
  // differ in it.
  for (unsigned e = 0; e < E(); ++e)
    for (auto *op : ops[e])
      if ((isa<seq::FirRegOp, seq::FirMemOp, seq::FirMemWriteOp, hw::InstanceOp>(op) ||
           op->getNumResults() == 0) &&
          !stateOf[e].count(op)) {
#ifdef FOLDSIM_PROFILE
        // (A value's model as it was folded alone has its target-cycle
        // counter; this one gets its own once it is generalized:
        // foldsim-observers.)
        if (auto name = foldsim::observerOf(op); name && name->kind == "tick" && e > 0)
          continue;
        // (And a model built without its observers -- the build's check of
        // a profile build, plain foldsim-remove-dead-state -- is compared
        // with the values' models less theirs.)
        if (e > 0 && foldsim::isObserver(op) && llvm::none_of(ops[0], foldsim::isObserver))
          continue;
#endif
        root = "the outputs";
        std::string text;
        llvm::raw_string_ostream os(text);
        op->print(os, OpPrintingFlags().useLocalScope());
        return fail(param + "=" + Twine(keys[e]) + ": `" + StringRef(text).trim().take_front(160) +
                    "` has no counterpart at the other values");
      }
  if (!error.empty())
    return false;
  // (The compares written beside a bit of an elaboration (asCompares): read
  // by no one, erased with their constants.)
  for (auto &[bit, made] : compareOf)
    if (auto *op = made.getDefiningOp(); op && op->use_empty()) {
      auto *one = op->getOperand(1).getDefiningOp();
      op->erase();
      if (one && one->use_empty())
        one->erase();
    }
  compareOf.clear();
  // The dry run: what it built and the inputs it added, gone; the
  // elaborations as they were.
  if (dry) {
    llvm::SmallPtrSet<Operation *, 16> kept(old.begin(), old.end());
    SmallVector<Operation *> built;
    for (auto &op : body->without_terminator())
      if (!kept.count(&op))
        built.push_back(&op);
    for (auto *op : built)
      op->dropAllReferences();
    for (auto *op : built)
      op->erase();
    SmallVector<unsigned> added;
    for (unsigned i = base.getNumInputPorts() - unsigned(inputs.size()); i < base.getNumInputPorts(); ++i)
      added.push_back(i);
    base.modifyPorts({}, {}, added, {});
    for (unsigned i : llvm::reverse(added))
      body->eraseArgument(i);
    return true;
  }
  output->setOperands(results);
  for (auto *op : old)
    op->dropAllReferences();
  for (auto *op : old) {
    if (!op->use_empty()) {
      error = "internal: an operation of the largest elaboration is still read";
      return false;
    }
    op->erase();
  }
  return true;
}

/// Masks that a later mask makes moot: a mask (an AND with low ones at every
/// value, a constant or a run-time input) on an operand of an operation whose
/// low bits are of its operands' low bits alone (add, sub, mul, or, xor),
/// where every reader of that operation masks it again with no ones beyond
/// the first's at any value. The operand unmasked gives the same bits there;
/// a mask is a level of logic on its path, and wrapping operations in a row
/// keep only their last. `values` numbers of each input are known.
static void dropMootMasks(hw::HWModuleOp module, ArrayRef<Generalizer::Input> inputs,
                          unsigned values) {
  // The number at each value of a constant or a run-time input.
  auto numbers = [&](Value v, SmallVectorImpl<APInt> &out) {
    out.clear();
    if (auto c = v.getDefiningOp<hw::ConstantOp>()) {
      out.assign(values, c.getValue());
      return true;
    }
    auto in = llvm::find_if(inputs, [&](auto &i) { return i.arg == v; });
    if (in == inputs.end() || in->values.size() < values)
      return false;
    out.append(in->values.begin(), in->values.begin() + values);
    return true;
  };
  // `op` as (operand, low-ones masks), if it is a mask.
  auto maskOf = [&](Operation *op, Value &operand, SmallVectorImpl<APInt> &ones) {
    auto andOp = dyn_cast_or_null<comb::AndOp>(op);
    if (!andOp || andOp.getNumOperands() != 2)
      return false;
    for (unsigned i = 0; i < 2; ++i)
      if (numbers(andOp.getOperand(1 - i), ones) &&
          llvm::all_of(ones, [](const APInt &m) { return m.isZero() || m.isMask(); })) {
        operand = andOp.getOperand(i);
        return true;
      }
    return false;
  };
  bool changed = true;
  while (changed) {
    changed = false;
    SmallVector<comb::AndOp> ands(module.getBodyBlock()->getOps<comb::AndOp>());
    for (auto inner : ands) {
      Value x;
      SmallVector<APInt> first, second;
      if (!maskOf(inner, x, first))
        continue;
      for (auto &use : llvm::make_early_inc_range(inner->getUses())) {
        Operation *user = use.getOwner();
        if (!isa<comb::AddOp, comb::SubOp, comb::MulOp, comb::OrOp, comb::XorOp>(user) ||
            user->getResult(0).getType() != inner.getType() || user->use_empty())
          continue;
        bool moot = llvm::all_of(user->getUsers(), [&](Operation *reader) {
          Value y;
          if (!maskOf(reader, y, second) || y != user->getResult(0))
            return false;
          for (unsigned e = 0; e < values; ++e)
            if (!(second[e] & ~first[e]).isZero())
              return false;
          return true;
        });
        if (moot) {
          use.set(x);
          changed = true;
        }
      }
      if (inner->use_empty())
        inner->erase();
    }
  }
}

/// Reads by a run-time index built one-hot, made indexed selects: an OR of
/// terms `mux(g AND x == c, d, 0)` over one index x and distinct constants
/// c (g: whatever else gates the term, none or several bits ANDed; an
/// element present at some values only is gated by a run-time flag) is the
/// element at x of an array whose entry c is `mux(g, d, 0)` (d where there
/// is no g) and whose other entries are zero. At most one compare holds, so
/// the OR is the one term whose c is x, or zero: the array's entry at x.
/// Where the constants need fewer bits than x, the array is indexed by the
/// low bits and read as zero where the bits above are not. Applied where
/// the array is dense -- no more entries than twice the terms -- and the
/// terms are read by the OR alone: a select tree of the entries (a LUT a
/// bit for each four) in place of a compare and an AND a term and an OR of
/// all. (ArrayPacker's `pick` builds such reads, which the generalization
/// keeps: the terms of the elements present at some values are gated.)
static void indexedReads(hw::HWModuleOp module) {
  // (One index, however many times the generalization built it: the same
  // logic of the same values, compared by structure. The model's text stays
  // as the generalization made it; cse merges them after.)
  std::map<std::pair<const void *, const void *>, bool> seen;
  std::function<bool(Value, Value)> same = [&](Value x, Value y) {
    if (x == y)
      return true;
    auto *a = x.getDefiningOp(), *b = y.getDefiningOp();
    if (!a || !b || cast<OpResult>(x).getResultNumber() != cast<OpResult>(y).getResultNumber() ||
        a->getName() != b->getName() || !isa<comb::CombDialect, hw::HWDialect>(a->getDialect()) ||
        a->getNumRegions())
      return false;
    auto pair = std::make_pair(x.getAsOpaquePointer(), y.getAsOpaquePointer());
    if (auto it = seen.find(pair); it != seen.end())
      return it->second;
    seen[pair] = false;
    bool equal = OperationEquivalence::isEquivalentTo(
        a, b, [&](Value l, Value r) { return success(same(l, r)); }, nullptr,
        OperationEquivalence::IgnoreLocations);
    return seen[pair] = equal;
  };
  SmallVector<Value> indices;
  auto indexOf = [&](Value x) {
    for (Value known : indices)
      if (same(known, x))
        return known;
    indices.push_back(x);
    return x;
  };
  SmallVector<comb::OrOp> ors(module.getBodyBlock()->getOps<comb::OrOp>());
  for (auto orOp : ors) {
    auto type = dyn_cast<IntegerType>(orOp.getType());
    if (!type || type.getWidth() < 2 || orOp.getNumOperands() < 2)
      continue;
    struct Term {
      unsigned operand;
      Value data;
      SmallVector<Value> gates;
      uint64_t number;
    };
    // (The terms by their index.)
    llvm::MapVector<Value, SmallVector<Term>> byIndex;
    for (auto [i, v] : llvm::enumerate(orOp.getOperands())) {
      // (A term gated again -- mux(g, mux(x == c, d, 0), 0), as the
      // generalization gates an element present at some values -- is one
      // term of every condition.)
      SmallVector<Value> conds;
      Value data = v;
      for (;;) {
        auto mux = data.getDefiningOp<comb::MuxOp>();
        auto zero = mux ? mux.getFalseValue().getDefiningOp<hw::ConstantOp>() : hw::ConstantOp();
        if (!mux || !zero || !zero.getValue().isZero() || !mux->hasOneUse())
          break;
        if (auto both = mux.getCond().getDefiningOp<comb::AndOp>())
          llvm::append_range(conds, both.getInputs());
        else
          conds.push_back(mux.getCond());
        data = mux.getTrueValue();
      }
      if (conds.empty())
        continue;
      std::optional<std::pair<Value, uint64_t>> compare;
      SmallVector<Value> gates;
      for (Value c : conds) {
        auto icmp = c.getDefiningOp<comb::ICmpOp>();
        auto number = icmp && icmp.getPredicate() == comb::ICmpPredicate::eq
                          ? icmp.getRhs().getDefiningOp<hw::ConstantOp>()
                          : hw::ConstantOp();
        if (!compare && number && number.getValue().getActiveBits() <= 32 &&
            !icmp.getLhs().getDefiningOp<hw::ConstantOp>())
          compare = {icmp.getLhs(), number.getValue().getZExtValue()};
        else
          gates.push_back(c);
      }
      if (compare)
        byIndex[indexOf(compare->first)].push_back({unsigned(i), data, gates, compare->second});
    }
    // (Terms gated by g read at x are terms at x' = mux(g, x, y): where g
    // holds, x' is x. The generalization builds such an x' where the index
    // is other logic at other values, and reads the elements present at
    // some values only at x.)
    for (auto &[index, terms] : byIndex) {
      auto pick = index.getDefiningOp<comb::MuxOp>();
      if (!pick || !byIndex.count(indexOf(pick.getTrueValue())))
        continue;
      auto &at = byIndex[indexOf(pick.getTrueValue())];
      // (Where their numbers are other numbers: one select of all.)
      auto other = [&](const Term &term) {
        return llvm::none_of(terms, [&](const Term &mine) { return mine.number == term.number; });
      };
      if (llvm::all_of(at, [&](const Term &term) {
            return llvm::is_contained(term.gates, pick.getCond()) && other(term);
          })) {
        llvm::append_range(terms, at);
        at.clear();
      }
    }
    for (auto &[index, terms] : byIndex) {
      if (terms.size() < 2)
        continue;
      uint64_t most = 0;
      llvm::SmallDenseSet<uint64_t> numbers;
      for (auto &term : terms) {
        most = std::max(most, term.number);
        numbers.insert(term.number);
      }
      unsigned ib = unsigned(hw::getBitWidth(index.getType()));
      unsigned k = std::max(1u, unsigned(llvm::Log2_64_Ceil(most + 1)));
      if (numbers.size() != terms.size() || k > ib || (uint64_t(1) << k) > 2 * terms.size())
        continue;
      ImplicitLocOpBuilder b(orOp.getLoc(), orOp);
      Value zero = hw::ConstantOp::create(b, APInt::getZero(type.getWidth()));
      SmallVector<Value> entries(size_t(1) << k, zero);
      for (auto &term : terms) {
        Value entry = term.data;
        if (!term.gates.empty()) {
          Value gate = term.gates.size() == 1 ? term.gates[0]
                                              : comb::AndOp::create(b, term.gates, true).getResult();
          auto gated = comb::MuxOp::create(b, gate, entry, zero);
          // (Marked: the term's own gates, for foldsim-one-hot-reads to put
          // back with its compare -- an entry that is a mux of its own is not.)
          gated->setAttr("foldsim.gated", b.getUnitAttr());
          entry = gated;
        }
        entries[term.number] = entry;
      }
      // (array_create's first operand is the last element.)
      std::reverse(entries.begin(), entries.end());
      Value array = hw::ArrayCreateOp::create(b, entries);
      Value low = k == ib ? index : b.createOrFold<comb::ExtractOp>(b.getIntegerType(k), index, 0);
      Value read = hw::ArrayGetOp::create(b, array, low);
      if (k < ib) {
        Value above = b.createOrFold<comb::ExtractOp>(b.getIntegerType(ib - k), index, k);
        Value inRange = comb::ICmpOp::create(b, comb::ICmpPredicate::eq, above,
                                             hw::ConstantOp::create(b, APInt::getZero(ib - k)));
        read = comb::MuxOp::create(b, inRange, read, zero);
      }
      SmallVector<Value> rest;
      llvm::SmallDenseSet<unsigned> taken;
      for (auto &term : terms)
        taken.insert(term.operand);
      SmallVector<Operation *> gone;
      for (auto [i, v] : llvm::enumerate(orOp.getOperands()))
        if (taken.count(unsigned(i)))
          gone.push_back(v.getDefiningOp());
        else
          rest.push_back(v);
      rest.push_back(read);
      orOp->setOperands(rest);
      // (Each term's muxes, read by it alone.)
      for (auto *op : gone)
        while (op && op->use_empty()) {
          auto inner = cast<comb::MuxOp>(op).getTrueValue().getDefiningOp<comb::MuxOp>();
          op->erase();
          op = inner;
        }
      break;
    }
    if (orOp.getNumOperands() == 1) {
      orOp.getResult().replaceAllUsesWith(orOp.getOperand(0));
      orOp.erase();
    }
  }
}

/// The module `name` of `top`, or null.
hw::HWModuleOp moduleNamed(ModuleOp top, StringRef name) {
  for (auto module : top.getOps<hw::HWModuleOp>())
    if (module.getModuleName() == name)
      return module;
  return {};
}

/// Each instance of `model` in `top` rebuilt with `operands` of the old one
/// (by index) and `added` constants after them.
void rebuildInstances(ModuleOp top, hw::HWModuleOp model, ArrayRef<unsigned> kept,
                      ArrayRef<APInt> added) {
  SmallVector<hw::InstanceOp> instances;
  top.walk([&](hw::InstanceOp instance) {
    if (instance.getModuleName() == model.getModuleName())
      instances.push_back(instance);
  });
  for (auto old : instances) {
    ImplicitLocOpBuilder b(old.getLoc(), old);
    SmallVector<Value> operands;
    for (unsigned i : kept)
      operands.push_back(old.getOperand(i));
    for (auto &value : added)
      operands.push_back(hw::ConstantOp::create(b, value));
    auto fresh = hw::InstanceOp::create(b, model, old.getInstanceNameAttr(), operands,
                                        old.getParametersAttr(), old.getInnerSymAttr());
    fresh->setDiscardableAttrs(old->getDiscardableAttrDictionary());
    for (unsigned r = 0; r < old.getNumResults(); ++r)
      old.getResult(r).replaceAllUsesWith(fresh.getResult(r));
    old.erase();
  }
}

struct GeneralizeSizesPass
    : public foldsim::impl::GeneralizeSizesBase<GeneralizeSizesPass> {
  using GeneralizeSizesBase::GeneralizeSizesBase;
  void runOnOperation() override;
};

struct BindSizesPass : public foldsim::impl::BindSizesBase<BindSizesPass> {
  using BindSizesBase::BindSizesBase;
  void runOnOperation() override;
};

/// A model's input that the netlist ties to a constant of each instance, and
/// to another at another value of a parameter (an identifier computed from a
/// count): the instances stay tied to the largest value's constants, and the
/// model reads the input through a map from those to the value's -- a choice,
/// by the constant the instance is tied to, among run-time inputs, one a
/// constant of the largest value (`<input>_at<constant>`, listed by the
/// parameter's value on `port` as foldsim-generalize-sizes lists its own).
/// What makes the map the design's at a value (every instance the value
/// keeps, tied there to what its row lists) is the caller's check.
/// The inverse of indexedReads, each step the definition of a pick: an
/// element at x of an array put together here is the OR of its nonzero
/// entries, each where x is its number.
static void oneHotReads(hw::HWModuleOp module) {
  auto isZero = [](Value v) {
    auto c = v.getDefiningOp<hw::ConstantOp>();
    return c && c.getValue().isZero();
  };
  SmallVector<hw::ArrayGetOp> gets(module.getBodyBlock()->getOps<hw::ArrayGetOp>());
  for (auto get : gets) {
    auto create = get.getInput().getDefiningOp<hw::ArrayCreateOp>();
    auto type = dyn_cast<IntegerType>(get.getType());
    auto itype = dyn_cast<IntegerType>(get.getIndex().getType());
    if (!create || !type || !itype || itype.getWidth() >= 32)
      continue;
    // The index and what the read stands for: the pick, or a mux of it
    // where x's high bits are zero (x's low bits the pick's index).
    Value x = get.getIndex();
    Operation *whole = get;
    if (get->hasOneUse())
      if (auto mux = dyn_cast<comb::MuxOp>(*get->user_begin()))
        if (mux.getTrueValue() == get.getResult() && isZero(mux.getFalseValue()))
          if (auto low = get.getIndex().getDefiningOp<comb::ExtractOp>(); low && low.getLowBit() == 0)
            if (auto cmp = mux.getCond().getDefiningOp<comb::ICmpOp>())
              if (auto high = cmp.getLhs().getDefiningOp<comb::ExtractOp>())
                if (cmp.getPredicate() == comb::ICmpPredicate::eq && isZero(cmp.getRhs()) &&
                    high.getInput() == low.getInput() && high.getLowBit() == itype.getWidth() &&
                    high.getLowBit() + hw::getBitWidth(high.getType()) ==
                        hw::getBitWidth(low.getInput().getType())) {
                  x = low.getInput();
                  whole = mux;
                }
    unsigned ib = unsigned(hw::getBitWidth(x.getType()));
    ImplicitLocOpBuilder b(get.getLoc(), whole);
    Value zero = hw::ConstantOp::create(b, APInt::getZero(type.getWidth()));
    SmallVector<Value> terms;
    unsigned n = create.getNumOperands();
    for (unsigned c = 0; c < n; ++c) {
      // (array_create's first operand is the last element.)
      Value e = create.getOperand(n - 1 - c);
      if (isZero(e))
        continue;
      Value eq = comb::ICmpOp::create(b, comb::ICmpPredicate::eq, x, hw::ConstantOp::create(b, APInt(ib, c)));
      SmallVector<Value> conds;
      Value data = e;
      if (auto m = e.getDefiningOp<comb::MuxOp>(); m && isZero(m.getFalseValue()) && m->hasAttr("foldsim.gated")) {
        if (auto all = m.getCond().getDefiningOp<comb::AndOp>())
          conds.append(all.getInputs().begin(), all.getInputs().end());
        else
          conds.push_back(m.getCond());
        data = m.getTrueValue();
      }
      conds.push_back(eq);
      Value cond = conds.size() == 1 ? conds[0] : comb::AndOp::create(b, conds, true).getResult();
      terms.push_back(comb::MuxOp::create(b, cond, data, zero));
    }
    // (Read by an OR alone, as indexedReads leaves it: the terms its
    // operands again.)
    Value result = whole->getResult(0);
    if (result.hasOneUse() && isa<comb::OrOp>(*result.user_begin()) && !terms.empty()) {
      auto orOp = cast<comb::OrOp>(*result.user_begin());
      SmallVector<Value> operands;
      for (Value v : orOp.getOperands())
        if (v == result)
          operands.append(terms.begin(), terms.end());
        else
          operands.push_back(v);
      orOp->setOperands(operands);
    } else {
      Value made = terms.empty() ? zero : terms.size() == 1 ? terms[0] : comb::OrOp::create(b, terms, true).getResult();
      result.replaceAllUsesWith(made);
    }
    whole->erase();
    if (whole != get.getOperation() && get->use_empty())
      get->erase();
  }
  // (What the picks read and nothing else does -- the arrays, their gated
  // entries, the index's high bits -- taken out, as the canonicalizer would.)
  for (bool again = true; again;) {
    again = false;
    for (auto &op : llvm::make_early_inc_range(llvm::reverse(*module.getBodyBlock())))
      if (isOpTriviallyDead(&op)) {
        op.erase();
        again = true;
      }
  }
}

struct IndexedReadsPass : public foldsim::impl::IndexedReadsBase<IndexedReadsPass> {
  using IndexedReadsBase::IndexedReadsBase;
  void runOnOperation() override {
    auto model = moduleNamed(getOperation(), modelName);
    if (!model) {
      getOperation().emitError("foldsim-indexed-reads: no model '") << modelName << "'";
      return signalPassFailure();
    }
    indexedReads(model);
  }
};

struct OneHotReadsPass : public foldsim::impl::OneHotReadsBase<OneHotReadsPass> {
  using OneHotReadsBase::OneHotReadsBase;
  void runOnOperation() override {
    auto model = moduleNamed(getOperation(), modelName);
    if (!model) {
      getOperation().emitError("foldsim-one-hot-reads: no model '") << modelName << "'";
      return signalPassFailure();
    }
    oneHotReads(model);
  }
};

struct MapInputPass : public foldsim::impl::MapInputBase<MapInputPass> {
  using MapInputBase::MapInputBase;
  void runOnOperation() override {
    auto top = getOperation();
#ifndef FOLDSCOUT_ENABLE
    top.emitError("foldsim-map-input is FoldScout's, which this foldsim is built without "
                  "(cmake -DFOLDSCOUT_ENABLE=ON)");
    return signalPassFailure();
#endif
    auto model = moduleNamed(top, modelName);
    std::optional<unsigned> at;
    if (model)
      for (unsigned i = 0; i < model.getNumInputPorts(); ++i)
        if (model.getInputName(i) == input)
          at = i;
    if (!at || widthOf(model.getBodyBlock()->getArgument(*at)) <= 0 || port.empty()) {
      top.emitError("foldsim-map-input: no model '")
          << modelName << "' with an input '" << input << "' of bits (and a port)";
      return signalPassFailure();
    }
    auto *body = model.getBodyBlock();
    Value arg = body->getArgument(*at);
    unsigned width = unsigned(widthOf(arg));
    // Each row: the largest value's constant, and what it is at each value.
    struct Row {
      APInt from, first;
      std::string table;
    };
    SmallVector<Row> rows;
    std::string keys;
    for (auto &entry : values) {
      auto [from, table] = StringRef(entry).split('@');
      Row row;
      SmallVector<StringRef> cells;
      table.split(cells, '/');
      std::string mine;
      bool bad = from.empty() || table.empty() || from.getAsInteger(0, row.from) ||
                 row.from.getActiveBits() > width;
      for (auto [k, cell] : llvm::enumerate(cells)) {
        auto [key, text] = cell.split('=');
        uint64_t number = 0;
        APInt v;
        bad = bad || key.getAsInteger(10, number) || text.empty() || text.getAsInteger(0, v) ||
              v.getActiveBits() > width;
        if (bad)
          break;
        if (!k)
          row.first = v.zextOrTrunc(width);
        mine += (key + "/").str();
      }
      row.from = bad ? row.from : row.from.zextOrTrunc(width);
      if (bad || (!rows.empty() && mine != keys) ||
          llvm::any_of(rows, [&](Row &other) { return other.from == row.from; })) {
        top.emitError("foldsim-map-input: values: '")
            << entry << "' is not <constant>@<key>=<value>/..., of at most " << width
            << " bits, each constant once and the same keys in every entry";
        return signalPassFailure();
      }
      keys = mine;
      row.table = table.str();
      rows.push_back(std::move(row));
    }
    if (rows.empty()) {
      top.emitError("foldsim-map-input: no values");
      return signalPassFailure();
    }
    SmallVector<Attribute> entries;
    if (auto own = model->getAttrOfType<ArrayAttr>("foldsim.runtime_inputs"))
      entries.append(own.begin(), own.end());
    SmallVector<unsigned> kept;
    for (unsigned i = 0; i < model.getNumInputPorts(); ++i)
      kept.push_back(i);
    SmallVector<Operation *> readers;
    for (auto &use : arg.getUses())
      readers.push_back(use.getOwner());
    SmallVector<Value> fresh;
    SmallVector<APInt> tied;
    for (auto &row : rows) {
      std::string name = input + "_at" + llvm::toString(row.from, 10, false);
      fresh.push_back(model.appendInput(name, IntegerType::get(&getContext(), width)).second);
      entries.push_back(StringAttr::get(&getContext(), name + "=" + port + "@" + row.table));
      tied.push_back(row.first);
    }
    ImplicitLocOpBuilder b(model.getLoc(), body, body->begin());
    Value mapped = arg;
    for (unsigned r = rows.size(); r-- > 0;)
      mapped = comb::MuxOp::create(
          b,
          comb::ICmpOp::create(b, comb::ICmpPredicate::eq, arg,
                               hw::ConstantOp::create(b, rows[r].from)),
          fresh[r], mapped);
    for (auto *reader : readers)
      reader->replaceUsesOfWith(arg, mapped);
    model->setAttr("foldsim.runtime_inputs", ArrayAttr::get(&getContext(), entries));
    rebuildInstances(top, model, kept, tied);
  }
};

} // namespace

void GeneralizeSizesPass::runOnOperation() {
  auto top = getOperation();
#ifndef FOLDSCOUT_ENABLE
  top.emitError("foldsim-generalize-sizes is FoldScout's, which this foldsim is built "
                "without (cmake -DFOLDSCOUT_ENABLE=ON)");
  return signalPassFailure();
#endif
  auto base = moduleNamed(top, modelName);
  if (!base) {
    top.emitError("foldsim-generalize-sizes: no model '") << modelName << "'";
    return signalPassFailure();
  }
  std::string portName = port.empty() ? "param_" + param : std::string(port);
  // A model may already take run-time inputs of another port (a run-time
  // enable's selected value): they are inputs as any other here, and kept
  // beside this parameter's. One size a model for now.
  SmallVector<Attribute> prior;
  if (auto own = base->getAttrOfType<ArrayAttr>("foldsim.runtime_inputs"))
    for (auto entry : own.getAsValueRange<StringAttr>()) {
      if (entry.split('@').first.split('=').second == portName ||
          base->hasAttr("foldsim.sized_inputs")) {
        base.emitError("foldsim-generalize-sizes: '")
            << modelName << "' already follows a size parameter (one a model for now)";
        return signalPassFailure();
      }
      prior.push_back(StringAttr::get(&getContext(), entry));
    }
  Generalizer g(base, param, portName);
  g.select = select;
  g.layout = layout && select;
  g.mods.push_back(base);
  g.keys.push_back(value);
  // The other elaborations, each parsed into a module of its own.
  std::vector<OwningOpRef<ModuleOp>> others;
  for (auto &entry : variants) {
    auto [key, path] = StringRef(entry).split('=');
    uint64_t k = 0;
    if (key.getAsInteger(10, k) || path.empty() || llvm::is_contained(g.keys, k)) {
      top.emitError("foldsim-generalize-sizes: variants: '")
          << entry << "' is not <value>=<file>, each value once";
      return signalPassFailure();
    }
    auto other = parseSourceFile<ModuleOp>(path, ParserConfig(&getContext()));
    if (!other) {
      top.emitError("foldsim-generalize-sizes: cannot read '") << path << "'";
      return signalPassFailure();
    }
    auto module = moduleNamed(other.get(), modelName);
    if (!module) {
      top.emitError("foldsim-generalize-sizes: no model '")
          << modelName << "' at " << param << "=" << k << " (" << path << ")";
      return signalPassFailure();
    }
    g.mods.push_back(module);
    g.keys.push_back(k);
    others.push_back(std::move(other));
  }
  if (select) {
    // (A carried word as its fields, before its arrays are words: a field
    // keeps its place where another grows, SplitWords.cpp. Only the words
    // that have the same fields at every value, which the values together
    // tell: what was split is kept on the model, `foldsim.split_words`, for
    // what the generalization is checked against -- foldsim-pack-arrays
    // `like`.)
    std::vector<std::string> fields;
    auto words = foldsim::splitWordsAlike(g.mods, fields);
    for (auto [i, module] : llvm::enumerate(g.mods)) {
      ArrayPacker packer(module);
      packer.run();
      packer.ports(i ? others[i - 1].get() : top);
      if (!words.empty())
        foldsim::foldFieldReads(module);
      // (An element register and a field may be read by each other alone:
      // let go together.)
      if (!fields.empty())
        fields.insert(fields.end(), packer.elementNames.begin(), packer.elementNames.end());
    }
    SmallVector<Attribute> split;
    for (auto &entry : words)
      split.push_back(StringAttr::get(&getContext(), entry));
    for (auto &entry : foldsim::sweepFieldsAlike(g.mods, fields))
      split.push_back(StringAttr::get(&getContext(), entry));
    if (!split.empty())
      base->setAttr("foldsim.split_words", ArrayAttr::get(&getContext(), split));
  }
  for (auto &entry : absent) {
    auto [key, name] = StringRef(entry).split(':');
    uint64_t k = 0;
    if (!select || key.getAsInteger(10, k) || name.empty()) {
      top.emitError("foldsim-generalize-sizes: absent: '")
          << entry << "' is not <value>:<input> (and needs `select`)";
      return signalPassFailure();
    }
    g.absent.insert({k, name.str()});
  }
  for (auto &entry : ports) {
    auto [key, names] = StringRef(entry).split(':');
    auto [from, to] = names.split('=');
    uint64_t k = 0;
    if (key.getAsInteger(10, k) || from.empty() || to.empty() ||
        !g.renamed.insert({{k, from.str()}, to.str()}).second) {
      top.emitError("foldsim-generalize-sizes: ports: '")
          << entry << "' is not <value>:<port>=<its name at the value>, each once";
      return signalPassFailure();
    }
  }
  for (auto mod : g.mods)
    g.deferReads |= loopsThroughReads(mod);
  // (Inputs that foldsim-widen-ports widened: what the base reads of each,
  // its bits at the largest value, is the input -- peel.)
  DenseMap<Value, unsigned> widened;
  if (auto wide = base->getAttrOfType<ArrayAttr>("foldsim.widened_inputs")) {
    for (auto entry : wide.getAsValueRange<StringAttr>()) {
      auto [name, bits] = entry.rsplit('=');
      unsigned w = 0;
      bits.getAsInteger(10, w);
      unsigned argNo = 0;
      for (auto &port : base.getPortList()) {
        if (port.isOutput())
          continue;
        if (port.name.getValue() == name && w)
          widened[base.getBodyBlock()->getArgument(argNo)] = w;
        ++argNo;
      }
    }
    base->removeAttr("foldsim.widened_inputs");
  }
  widenedInputs = &widened;
  // (`layout`: the words' layouts, from a dry run of the same walk.)
  Generalizer::Plan plan;
  if (g.layout) {
    Generalizer first(base, param, portName);
    first.select = true;
    first.dry = true;
    first.mods = g.mods;
    first.keys = g.keys;
    first.absent = g.absent;
    first.renamed = g.renamed;
    first.deferReads = g.deferReads;
    if (!first.run()) {
      widenedInputs = nullptr;
      base.emitError("foldsim-generalize-sizes: '")
          << modelName << "' is not the same logic at every " << param << ": " << first.error;
      return signalPassFailure();
    }
    first.planLayouts(plan);
    g.plan = &plan;
  }
  bool made = g.run();
  widenedInputs = nullptr;
  if (!made) {
    base.emitError("foldsim-generalize-sizes: '")
        << modelName << "' is not the same logic at every " << param << ": " << g.error;
    return signalPassFailure();
  }
  // `extra`: values of the parameter at which the design was not elaborated
  // into this model (or not as the same logic) and each input's number
  // there, as given: for the check to try (foldscout's guess from the other
  // values is a simulator's input only once the check passes at it).
  llvm::json::Array extras;
  for (auto &entry : extra) {
    auto [key, rest] = StringRef(entry).split(':');
    auto [name, text] = rest.split('=');
    uint64_t k = 0;
    APInt v;
    auto in = llvm::find_if(g.inputs, [&](auto &i) { return i.name == name; });
    if (key.getAsInteger(10, k) || text.getAsInteger(10, v) || in == g.inputs.end() ||
        v.getActiveBits() > in->values[0].getBitWidth()) {
      top.emitError("foldsim-generalize-sizes: extra: '")
          << entry << "' is not <value>:<input>=<number>, a run-time input of '" << modelName
          << "' and a number of its bits";
      return signalPassFailure();
    }
    if (!llvm::is_contained(g.keys, k)) {
      g.keys.push_back(k);
      extras.push_back(int64_t(k));
    }
    in->values.resize(g.keys.size(), APInt::getZero(in->values[0].getBitWidth()));
    in->values.back() = v.zextOrTrunc(in->values[0].getBitWidth());
  }
  for (auto &in : g.inputs)
    if (in.values.size() != g.keys.size()) {
      top.emitError("foldsim-generalize-sizes: extra: no number for '")
          << in.name << "' at one of the values";
      return signalPassFailure();
    }
  dropMootMasks(base, g.inputs, unsigned(g.keys.size()));
  if (indexed)
    indexedReads(base);
#ifdef FOLDSIM_PROFILE
  // FOLDSIM_PROFILE: a sampled observer or watched register the generalized
  // logic shows a constant -- a counter whose event no value of the range
  // has, which each value's model kept as the register -- is the register
  // still, so that its field is in the row (zero) as at each value: an
  // inner symbol keeps it from the canonicalizer until foldsim-observers
  // takes the symbol off (foldsim::kObserverPin).
  {
    unsigned n = 0;
    base.walk([&](seq::FirRegOp reg) {
      auto obs = foldsim::observerOf(reg);
      if (reg.getInnerSymAttr() || !((obs && obs->sampled()) || foldsim::watchedOf(reg)))
        return;
      reg.setInnerSymAttr(hw::InnerSymAttr::get(
          StringAttr::get(&getContext(), (foldsim::kObserverPin + Twine(n++)).str())));
    });
  }
#endif
  unsigned elaborated = g.E();
  // The inputs' tables, for the fold; the instances tied to this value's.
  SmallVector<Attribute> entries;
  SmallVector<APInt> tied;
  llvm::json::Array inputs;
  for (auto &in : g.inputs) {
    std::string entry = in.name + "=" + portName + "@";
    llvm::json::Object values;
    for (unsigned e = 0; e < g.keys.size(); ++e) {
      std::string v = llvm::toString(in.values[e], 10, false);
      entry += (e ? "/" : "") + std::to_string(g.keys[e]) + "=" + v;
      values[std::to_string(g.keys[e])] = v;
    }
    entries.push_back(StringAttr::get(&getContext(), entry));
    tied.push_back(in.values[0]);
    inputs.push_back(llvm::json::Object{{"name", in.name},
                                        {"bits", int64_t(in.values[0].getBitWidth())},
                                        {"role", in.role},
                                        {"uses", int64_t(in.uses)},
                                        {"values", std::move(values)}});
  }
  // (Which of them are this parameter's: foldsim-bind-sizes binds those.)
  SmallVector<Attribute> sized;
  for (auto &in : g.inputs)
    sized.push_back(StringAttr::get(&getContext(), in.name));
  if (!prior.empty())
    base->setAttr("foldsim.sized_inputs", ArrayAttr::get(&getContext(), sized));
  entries.insert(entries.begin(), prior.begin(), prior.end());
  base->setAttr("foldsim.runtime_inputs", ArrayAttr::get(&getContext(), entries));
  // (`absent` inputs: what reads them is gated off where they are absent,
  // so the simulator may give them anything there -- foldsim-fold-static's
  // runtime counts let such an input read a lane the count leaves out.)
  std::set<std::string> gaps;
  for (auto &[k, name] : g.absent)
    for (auto &port : base.getPortList())
      if (!port.isOutput() && port.name.getValue() == name)
        gaps.insert(name);
  if (!gaps.empty()) {
    SmallVector<Attribute> names;
    for (auto &name : gaps)
      names.push_back(StringAttr::get(&getContext(), name));
    base->setAttr("foldsim.absent_inputs", ArrayAttr::get(&getContext(), names));
  }
  SmallVector<unsigned> kept;
  for (unsigned i = 0; i < base.getNumInputPorts() - g.inputs.size(); ++i)
    kept.push_back(i);
  rebuildInstances(top, base, kept, tied);
  if (!report.empty()) {
    llvm::json::Array keys;
    for (auto k : ArrayRef(g.keys).take_front(elaborated))
      keys.push_back(int64_t(k));
    llvm::json::Object out{{"model", std::string(modelName)},
                           {"param", std::string(param)},
                           {"port", portName},
                           {"values", std::move(keys)},
                           {"extra", std::move(extras)},
                           {"inputs", std::move(inputs)},
                           {"moved", std::move(g.moved)},
                           {"masks", int64_t(g.masks)},
                           {"shifts", int64_t(g.shifts)},
                           {"selects", int64_t(g.selects)},
                           {"gates", int64_t(g.gates)},
                           {"parted", std::move(g.parted)},
                           {"layouts", std::move(plan.report)},
                           {"wired", int64_t(g.wired)},
                           {"bits_shifted", int64_t(g.bitsShifted)},
                           {"bits_moved", int64_t(g.bitsMoved)},
                           {"bits_relaid", int64_t(g.bitsRelaid)},
                           {"bits_parted", int64_t(g.bitsParted)},
                           {"converted", int64_t(g.converted)},
                           {"signs", int64_t(g.signs)}};
    std::error_code ec;
    llvm::raw_fd_ostream file(report, ec);
    if (ec) {
      top.emitError("report: ") << ec.message();
      return signalPassFailure();
    }
    file << llvm::formatv("{0:2}\n", llvm::json::Value(std::move(out)));
  }
}

namespace {
struct PackArraysPass : public foldsim::impl::PackArraysBase<PackArraysPass> {
  using PackArraysBase::PackArraysBase;
  void runOnOperation() override {
    auto top = getOperation();
#ifndef FOLDSCOUT_ENABLE
    top.emitError("foldsim-pack-arrays is FoldScout's, which this foldsim is built without "
                  "(cmake -DFOLDSCOUT_ENABLE=ON)");
    return signalPassFailure();
#endif
    auto model = moduleNamed(top, modelName);
    if (!model) {
      top.emitError("foldsim-pack-arrays: no model '") << modelName << "'";
      return signalPassFailure();
    }
    // (And its carried words as their fields, as the generalization has
    // them: SplitWords.cpp, the words `like`'s model lists.)
    std::vector<std::string> spec;
    if (!like.empty()) {
      auto other = parseSourceFile<ModuleOp>(like, ParserConfig(&getContext()));
      auto sized = other ? moduleNamed(other.get(), modelName) : hw::HWModuleOp();
      if (!sized) {
        top.emitError("foldsim-pack-arrays: like: no model '") << modelName << "' in " << like;
        return signalPassFailure();
      }
      if (auto split = sized->getAttrOfType<ArrayAttr>("foldsim.split_words"))
        for (auto entry : split.getAsValueRange<StringAttr>())
          spec.push_back(entry.str());
      foldsim::splitWordsAs(model, spec);
    }
    ArrayPacker packer(model);
    packer.run();
    packer.ports(top);
    if (!spec.empty())
      foldsim::foldFieldReads(model);
    // (`fields`: every field kept -- what holds each word's pieces, all of
    // them, for the check of this form against the model as elaborated.)
    if (!fields)
      foldsim::sweepFieldsAs(model, spec);
  }
};
} // namespace

void BindSizesPass::runOnOperation() {
  auto top = getOperation();
#ifndef FOLDSCOUT_ENABLE
  top.emitError("foldsim-bind-sizes is FoldScout's, which this foldsim is built without "
                "(cmake -DFOLDSCOUT_ENABLE=ON)");
  return signalPassFailure();
#endif
  auto model = moduleNamed(top, modelName);
  // What to bind: the inputs named (`inputs`: <name>=<value>), or the model's
  // run-time inputs at `value`.
  SmallVector<std::pair<std::string, APInt>> binds;
  SmallVector<Attribute> others;
  auto entries = model ? model->getAttrOfType<ArrayAttr>("foldsim.runtime_inputs") : ArrayAttr();
  if (model && !inputs.empty()) {
    for (auto &entry : inputs) {
      auto [name, text] = StringRef(entry).split('=');
      APInt v;
      if (name.empty() || text.empty() || text.getAsInteger(0, v)) {
        top.emitError("foldsim-bind-sizes: inputs: '") << entry << "' is not <input>=<value>";
        return signalPassFailure();
      }
      binds.push_back({name.str(), v});
    }
  } else if (entries) {
    // (Where the model takes run-time inputs of another port too, only
    // those foldsim-generalize-sizes made: `foldsim.sized_inputs`.)
    auto sized = model->getAttrOfType<ArrayAttr>("foldsim.sized_inputs");
    for (auto entry : entries.getAsValueRange<StringAttr>()) {
      auto [head, table] = entry.split('@');
      if (sized && !llvm::is_contained(sized, StringAttr::get(&getContext(),
                                                              head.split('=').first))) {
        others.push_back(StringAttr::get(&getContext(), entry));
        continue;
      }
      std::optional<APInt> number;
      SmallVector<StringRef> rows;
      table.split(rows, '/');
      for (auto row : rows) {
        auto [key, text] = row.split('=');
        uint64_t k = 0;
        APInt v;
        if (!key.getAsInteger(10, k) && k == value && !text.getAsInteger(10, v))
          number = v;
      }
      if (!number) {
        model.emitError("foldsim-bind-sizes: '") << entry << "': no value for " << value;
        return signalPassFailure();
      }
      binds.push_back({head.split('=').first.str(), *number});
    }
  } else {
    top.emitError("foldsim-bind-sizes: no model '")
        << modelName << "' with run-time inputs (foldsim-generalize-sizes), and no inputs named";
    return signalPassFailure();
  }
  auto *body = model.getBodyBlock();
  ImplicitLocOpBuilder b(model.getLoc(), body, body->begin());
  llvm::BitVector bound(model.getNumInputPorts());
  for (auto &[name, number] : binds) {
    std::optional<unsigned> at;
    for (unsigned i = 0; i < model.getNumInputPorts(); ++i)
      if (model.getInputName(i) == name)
        at = i;
    if (!at || widthOf(body->getArgument(*at)) < int(number.getActiveBits())) {
      model.emitError("foldsim-bind-sizes: no input '")
          << name << "' of '" << modelName << "' that holds " << llvm::toString(number, 10, false);
      return signalPassFailure();
    }
    Value arg = body->getArgument(*at);
    arg.replaceAllUsesWith(hw::ConstantOp::create(b, number.zextOrTrunc(unsigned(widthOf(arg)))));
    bound.set(*at);
  }
  SmallVector<unsigned> kept, erased;
  for (unsigned i = 0; i < model.getNumInputPorts(); ++i)
    (bound.test(i) ? erased : kept).push_back(i);
  model.modifyPorts({}, {}, erased, {});
  for (unsigned i : llvm::reverse(erased))
    body->eraseArgument(i);
  model->removeAttr("foldsim.runtime_inputs");
  model->removeAttr("foldsim.sized_inputs");
  if (!others.empty())
    model->setAttr("foldsim.runtime_inputs", ArrayAttr::get(&getContext(), others));
  // (A memory cleared at every apply: its bits at the value bound, which the
  // check takes it to hold from a start at zero -- none at a value it does
  // not list.)
  if (inputs.empty())
    model.walk([&](seq::FirMemOp mem) {
      auto each = mem->getAttrOfType<DictionaryAttr>(kCleared);
      if (!each)
        return;
      if (auto bits = each.getAs<IntegerAttr>(std::to_string(value)))
        mem->setAttr("foldsim.cleared_bits", bits);
      mem->removeAttr(kCleared);
      if (auto spread = mem->getAttrOfType<DictionaryAttr>("foldsim.spread")) {
        if (auto used = spread.getAs<IntegerAttr>(std::to_string(value)))
          mem->setAttr("foldsim.spread_bits", used);
        mem->removeAttr("foldsim.spread");
      }
    });
  rebuildInstances(top, model, kept, {});
}
