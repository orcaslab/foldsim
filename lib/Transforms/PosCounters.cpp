//===- PosCounters.cpp - The frame position's quotient and remainder ------===//
//
// A frame's position steps by one, holds (a bubble), or jumps to 0 (the next
// frame) or to `ii` (idle). Its quotient and remainder of a period D step the
// same way: the remainder by one, wrapping to 0 and carrying into the
// quotient at D; a jump loads the jump's own quotient and remainder. So a
// register of them beside each position register stays equal to the
// position's divmod at every host cycle, at the cost of a small counter, and
// a slot table can test a residue and scale a quotient instead of dividing.
//
// runtime-counts: at a combination of counts that leaves positions out, the
// position before a run of them steps to the one after it. That position is
// a constant of the combination, so its quotient, remainder, rank and
// ahead value are too: tables of the combination (registers), which the
// counters load where the position jumps (withSkips).
//
//===----------------------------------------------------------------------===//

#include "PosCounters.h"

#include "circt/Dialect/Comb/CombOps.h"
#include "circt/Dialect/HW/HWOps.h"
#include "circt/Dialect/Seq/SeqOps.h"
#include "llvm/Support/MathExtras.h"

using namespace mlir;
using namespace circt;

namespace foldsim {

PosCounters *&currentPosCounters() {
  static PosCounters *current = nullptr;
  return current;
}

void PosCounters::begin(unsigned ii_, unsigned posWidth_, Value clock_,
                        Value reset_, Value go_, Value advance_) {
  on = true;
  ii = ii_;
  posWidth = posWidth_;
  clock = clock_;
  reset = reset_;
  go = go_;
  advance = advance_;
  known.clear();
  cache.clear();
  rankCache.clear();
  aheadCache.clear();
  skipCache.clear();
  hitSets.clear();
  skipTo.clear();
  countTable = nullptr;
  aheadCount = 0;
}

void PosCounters::setSkips(ArrayRef<SmallVector<uint64_t, 0>> to, CountTable table) {
  skipTo.assign(to.begin(), to.end());
  countTable = std::move(table);
}

Value PosCounters::withSkips(ImplicitLocOpBuilder &b, const Node &n, Value step,
                             unsigned width, const std::string &key,
                             function_ref<uint64_t(uint64_t)> at) {
  if (n.hits < 0)
    return step;
  auto &hits = hitSets[n.hits];
  for (unsigned r = 0; r < hits.size() && r < skipTo.size(); ++r) {
    Value &value = skipCache[{r, key}];
    if (!value) {
      SmallVector<uint64_t> rows;
      for (uint64_t to : skipTo[r])
        rows.push_back(at(to));
      value = countTable(rows, width, "count_skip" + std::to_string(r) + "_" + key);
    }
    step = comb::MuxOp::create(b, hits[r], value, step);
  }
  return step;
}

void PosCounters::addReg(Value reg, Value next) {
  if (on)
    known[reg] = {Reg, next, Value(), -1};
}
void PosCounters::addNext(Value v, Value pos, ArrayRef<Value> hits) {
  if (!on)
    return;
  int set = -1;
  if (!hits.empty() && countTable) {
    set = int(hitSets.size());
    hitSets.emplace_back(hits.begin(), hits.end());
  }
  known[v] = {Next, pos, Value(), set};
}
void PosCounters::addNextFree(Value v, Value pos, ArrayRef<Value> hits) {
  if (!on)
    return;
  addNext(v, pos, hits);
  known[v].kind = NextFree;
}
void PosCounters::addShown(Value v, Value pos, Value bubble) {
  if (on)
    known[v] = {Shown, pos, bubble, -1};
}

std::pair<Value, Value> PosCounters::divmod(ImplicitLocOpBuilder &b, Value v,
                                            unsigned d) {
  auto key = std::make_pair(v.getAsOpaquePointer(), d);
  auto it = cache.find(key);
  if (it != cache.end())
    return it->second;
  unsigned rw = std::max(1u, llvm::Log2_32_Ceil(d));
  auto qType = b.getIntegerType(posWidth), rType = b.getIntegerType(rw);
  auto cq = [&](uint64_t x) -> Value { return hw::ConstantOp::create(b, qType, x); };
  auto cr = [&](uint64_t x) -> Value { return hw::ConstantOp::create(b, rType, x); };
  auto eqc = [&](Value x, uint64_t k) -> Value {
    return comb::ICmpOp::create(b, comb::ICmpPredicate::eq, x,
                                hw::ConstantOp::create(b, x.getType(), k));
  };
  auto mux = [&](Value c, std::pair<Value, Value> t, std::pair<Value, Value> f) {
    return std::make_pair(Value(comb::MuxOp::create(b, c, t.first, f.first)),
                          Value(comb::MuxOp::create(b, c, t.second, f.second)));
  };
  auto idle = std::make_pair(cq(ii / d), cr(ii % d));
  auto zero = std::make_pair(cq(0), cr(0));
  auto inc = [&](std::pair<Value, Value> qr) {
    Value wrap = eqc(qr.second, d - 1);
    return std::make_pair(
        Value(comb::MuxOp::create(b, wrap,
                                  comb::AddOp::create(b, qr.first, cq(1)),
                                  qr.first)),
        Value(comb::MuxOp::create(b, wrap, cr(0),
                                  comb::AddOp::create(b, qr.second, cr(1)))));
  };
  auto node = known.find(v);
  assert(node != known.end() && "a position the counters do not know");
  Node n = node->second;
  std::pair<Value, Value> out;
  switch (n.kind) {
  case Reg: {
    // Registers first (the position's next may read this one), then their
    // next values.
    auto rq = seq::FirRegOp::create(b, cq(ii / d), clock,
                                    b.getStringAttr("posq" + std::to_string(d)),
                                    reset, cq(ii / d), hw::InnerSymAttr{},
                                    /*isAsync=*/false,
                                    b.getIntegerAttr(qType, ii / d));
    auto rr = seq::FirRegOp::create(b, cr(ii % d), clock,
                                    b.getStringAttr("posr" + std::to_string(d)),
                                    reset, cr(ii % d), hw::InnerSymAttr{},
                                    /*isAsync=*/false,
                                    b.getIntegerAttr(rType, ii % d));
    out = {rq, rr};
    cache[key] = out;
    auto next = divmod(b, n.a, d);
    rq.getNextMutable().assign(next.first);
    rr.getNextMutable().assign(next.second);
    return out;
  }
  case Next: {
    auto p = divmod(b, n.a, d);
    Value end = comb::OrOp::create(b, eqc(n.a, ii - 1), eqc(n.a, ii));
    auto over = inc(p);
    std::string name = std::to_string(d);
    over.first = withSkips(b, n, over.first, posWidth, "q" + name,
                           [&](uint64_t to) { return to / d; });
    over.second = withSkips(b, n, over.second, rw, "r" + name,
                            [&](uint64_t to) { return to % d; });
    auto step = mux(end, mux(go, zero, idle), over);
    out = advance ? mux(advance, step, p) : step;
    break;
  }
  case NextFree: {
    auto p = divmod(b, n.a, d);
    Value end = comb::OrOp::create(b, eqc(n.a, ii - 1), eqc(n.a, ii));
    auto over = inc(p);
    std::string name = std::to_string(d);
    over.first = withSkips(b, n, over.first, posWidth, "q" + name,
                           [&](uint64_t to) { return to / d; });
    over.second = withSkips(b, n, over.second, rw, "r" + name,
                            [&](uint64_t to) { return to % d; });
    out = mux(end, zero, over);
    break;
  }
  case Shown:
    out = mux(n.bubble, idle, divmod(b, n.a, d));
    break;
  }
  cache[key] = out;
  return out;
}

Value PosCounters::rank(ImplicitLocOpBuilder &b, Value v, ArrayRef<uint64_t> set,
                        uint64_t key, function_ref<Value(Value)> inSet) {
  auto ck = std::make_pair(v.getAsOpaquePointer(), key);
  auto it = rankCache.find(ck);
  if (it != rankCache.end())
    return it->second;
  uint64_t total = 0;
  for (unsigned p = 0; p < ii && p < set.size(); ++p)
    total += set[p] ? 1 : 0;
  unsigned w = std::max(1u, unsigned(llvm::Log2_64_Ceil(total + 1)));
  auto type = b.getIntegerType(w);
  uint64_t mask = w >= 64 ? ~uint64_t(0) : (uint64_t(1) << w) - 1;
  auto c = [&](uint64_t x) -> Value { return hw::ConstantOp::create(b, type, x & mask); };
  auto eqc = [&](Value x, uint64_t k) -> Value {
    return comb::ICmpOp::create(b, comb::ICmpPredicate::eq, x,
                                hw::ConstantOp::create(b, x.getType(), k));
  };
  // The rank after `pos` stepped once: its own, and one more where `pos`
  // is in the set.
  auto stepped = [&](Value pos) -> Value {
    Value r = rank(b, pos, set, key, inSet);
    Value bit = inSet(pos);
    Value inc = w > 1 ? b.createOrFold<comb::ConcatOp>(
                            hw::ConstantOp::create(b, b.getIntegerType(w - 1), 0), bit)
                      : bit;
    return comb::AddOp::create(b, r, inc);
  };
  // (Over a run of positions left out: the rank of the position after it,
  // those of the set before it, left out or not.)
  auto before = [&](uint64_t to) {
    uint64_t rank = 0;
    for (uint64_t p = 0; p < to && p < ii && p < set.size(); ++p)
      rank += set[p] ? 1 : 0;
    return rank & mask;
  };
  auto node = known.find(v);
  assert(node != known.end() && "a position the counters do not know");
  Node n = node->second;
  Value out;
  switch (n.kind) {
  case Reg: {
    auto reg = seq::FirRegOp::create(b, c(total), clock,
                                     b.getStringAttr("posrank" + std::to_string(key % 100000)),
                                     reset, c(total), hw::InnerSymAttr{},
                                     /*isAsync=*/false, b.getIntegerAttr(type, total));
    rankCache[ck] = reg;
    reg.getNextMutable().assign(rank(b, n.a, set, key, inSet));
    return reg;
  }
  case Next: {
    Value end = comb::OrOp::create(b, eqc(n.a, ii - 1), eqc(n.a, ii));
    Value over = withSkips(b, n, stepped(n.a), w, "rank" + std::to_string(key), before);
    Value step = comb::MuxOp::create(b, end, comb::MuxOp::create(b, go, c(0), c(total)),
                                     over);
    out = advance ? Value(comb::MuxOp::create(b, advance, step,
                                              rank(b, n.a, set, key, inSet)))
                  : step;
    break;
  }
  case NextFree: {
    Value end = comb::OrOp::create(b, eqc(n.a, ii - 1), eqc(n.a, ii));
    out = comb::MuxOp::create(b, end, c(0), withSkips(b, n, stepped(n.a), w,
                                                      "rank" + std::to_string(key), before));
    break;
  }
  case Shown:
    out = comb::MuxOp::create(b, n.bubble, c(total), rank(b, n.a, set, key, inSet));
    break;
  }
  rankCache[ck] = out;
  return out;
}

bool PosCounters::sameAssuming(
    Value x, Value y, SmallVectorImpl<std::pair<Value, Value>> &assumed) {
  if (x == y)
    return true;
  auto ix = known.find(x), iy = known.find(y);
  if (ix == known.end() || iy == known.end())
    return false;
  Node nx = ix->second, ny = iy->second;
  if (nx.kind != ny.kind)
    return false;
  switch (nx.kind) {
  case Reg:
    // (Coinductive: equal resets, equal next values under the assumption.)
    for (auto &[a, c] : assumed)
      if ((a == x && c == y) || (a == y && c == x))
        return true;
    assumed.push_back({x, y});
    return sameAssuming(nx.a, ny.a, assumed);
  case Next:
  case NextFree:
    return sameAssuming(nx.a, ny.a, assumed);
  case Shown:
    return nx.bubble == ny.bubble && sameAssuming(nx.a, ny.a, assumed);
  }
  return false;
}

bool PosCounters::same(Value x, Value y) {
  SmallVector<std::pair<Value, Value>> assumed;
  return sameAssuming(x, y, assumed);
}

Value PosCounters::ahead(
    ImplicitLocOpBuilder &b, Value v, ArrayRef<uint64_t> rows, unsigned width,
    uint64_t key,
    function_ref<Value(Value, ArrayRef<uint64_t>, ArrayRef<uint8_t>)> decode,
    ArrayRef<uint8_t> care) {
  auto ck = std::make_pair(v.getAsOpaquePointer(), key);
  auto it = aheadCache.find(ck);
  if (it != aheadCache.end())
    return it->second;
  width = std::max(1u, width);
  auto type = b.getIntegerType(width);
  uint64_t mask = width >= 64 ? ~uint64_t(0) : (uint64_t(1) << width) - 1;
  auto row = [&](uint64_t p) -> uint64_t {
    return p < rows.size() ? rows[p] & mask : 0;
  };
  auto c = [&](uint64_t x) -> Value { return hw::ConstantOp::create(b, type, x); };
  auto eqc = [&](Value x, uint64_t k) -> Value {
    return comb::ICmpOp::create(b, comb::ICmpPredicate::eq, x,
                                hw::ConstantOp::create(b, x.getType(), k));
  };
  // The table at `pos` + 1 within the frame, read at `pos` (its last two
  // rows, a frame's end, never read: the end's constants are).
  auto stepped = [&](Value pos) -> Value {
    SmallVector<uint64_t> shifted(ii + 1, 0);
    SmallVector<uint8_t> read(ii + 1, 0);
    for (unsigned p = 0; p + 1 < ii; ++p) {
      shifted[p] = row(p + 1);
      read[p] = care.empty() || (p + 1 < care.size() && care[p + 1]);
    }
    return decode(pos, shifted, read);
  };
  // The table at a Next node of `pos`: held (`hold`), stepped, or a frame's
  // end's 0 (the next frame starting) or `ii`.
  auto atNext = [&](Value pos, Value hold, const Node &next) -> Value {
    Value end = comb::OrOp::create(b, eqc(pos, ii - 1), eqc(pos, ii));
    // (Over a run of positions left out: the row of the position after it.)
    Value over = withSkips(b, next, stepped(pos), width, "ahead" + std::to_string(key),
                           [&](uint64_t to) { return row(to); });
    Value step = comb::MuxOp::create(
        b, end, comb::MuxOp::create(b, go, c(row(0)), c(row(ii))), over);
    return advance ? Value(comb::MuxOp::create(b, advance, step, hold)) : step;
  };
  auto node = known.find(v);
  assert(node != known.end() && "a position the counters do not know");
  Node n = node->second;
  Value out;
  switch (n.kind) {
  case Reg: {
    auto reg = seq::FirRegOp::create(
        b, c(row(ii)), clock, b.getStringAttr("slotahead" + std::to_string(aheadCount++)),
        reset, c(row(ii)), hw::InnerSymAttr{}, /*isAsync=*/false,
        b.getIntegerAttr(type, row(ii)));
    aheadCache[ck] = reg;
    // Its next: the table at the register's next. Where that is the next of
    // a position equal to this register (the decision's register's own
    // next, a sequencer's parent's), a hold keeps this register.
    Value next;
    auto nn = known.find(n.a);
    assert(nn != known.end() && "a position register loaded with an unknown value");
    if (nn->second.kind == Next && same(nn->second.a, v))
      next = atNext(nn->second.a, reg, nn->second);
    else
      next = ahead(b, n.a, rows, width, key, decode, care);
    reg.getNextMutable().assign(next);
    return reg;
  }
  case Next:
    out = atNext(n.a, advance ? ahead(b, n.a, rows, width, key, decode, care) : Value(), n);
    break;
  case NextFree: {
    Value end = comb::OrOp::create(b, eqc(n.a, ii - 1), eqc(n.a, ii));
    out = comb::MuxOp::create(
        b, end, c(row(0)),
        withSkips(b, n, stepped(n.a), width, "ahead" + std::to_string(key),
                  [&](uint64_t to) { return row(to); }));
    break;
  }
  case Shown:
    out = comb::MuxOp::create(b, n.bubble, c(row(ii)),
                              ahead(b, n.a, rows, width, key, decode, care));
    break;
  }
  aheadCache[ck] = out;
  return out;
}

} // namespace foldsim
