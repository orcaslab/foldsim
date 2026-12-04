//===- SnapshotPort.cpp - Read a held simulator's state out ---------------===//
//
// `foldsim-snapshot-port` (state snapshot, C10): a sweep engine in the static
// fold's simulator that reads every store of target state out as 64-bit
// words, in a fixed order. The stores are the ones the fold's snapshot map
// names (`foldsim-fold-static snapshot-map`): per class copy its registers'
// memories, plain registers, rings, model memories, read registers and folded
// pipelines' stores and slots. The simulator must be held between frames (no
// input token offered, or `advance` low) while the sweep runs: the engine
// takes the stores' read addresses.
//
// A copy's module gains `snap_on`, `snap_sel`, `snap_addr`, `snap_word` and
// `snap_data[64]`: with `snap_on` each of its memories is read at
// `snap_addr` (its first read port's address, behind a select; with
// `own-ports`, a read port of its own: no select on the simulator's read
// paths, a second port's area; a memory read only through a register is
// refused), and word `snap_word` of element
// `snap_sel` is registered onto `snap_data`. The top gains `snap_start`,
// `snap_valid` / `snap_ready` / `snap_bits[64]` and `snap_done`: from a pulse
// on `snap_start` it walks every element, address and word, holding each
// `hold` host cycles before it offers the word (the paths from the engine's
// counters through a memory to `snap_data` are multicycle paths of `hold`).
// The order is written as JSON (`layout`): the host turns the words into the
// stores' contents by name.
//
// With the fold's profile report (`profile`) and a simulator that has a
// profile stream (FOLDSIM_PROFILE's drain: prof_valid / prof_ready /
// prof_bits), the words go on that stream instead (C10, kind 6), so that a
// host takes a snapshot through the kernel's profile path (its FIFO or its
// ring): a record is a header {kind 6, source = the next id after the
// report's, [47:28] the record's number in the sweep, [27:20] its words (at
// most kStreamChunk), [19:0] the frames the simulator has started
// (hold_at_frames, foldsim-fold-static hold-at; else 0)} and that many words
// in the sweep's order. The snapshot takes the stream only between two of
// the drain's records (its `prof_word` at 0) and gives it back after each of
// its own, so neither splits the other's records. snap_valid / snap_ready /
// snap_bits are then the engine's own (no ports); snap_start and snap_done
// stay.
//
//===----------------------------------------------------------------------===//

#include "foldsim/Passes.h"
#include "circt/Dialect/Comb/CombOps.h"
#include "circt/Dialect/HW/HWOps.h"
#include "circt/Dialect/Seq/SeqOps.h"
#include "circt/Support/BackedgeBuilder.h"
#include "mlir/Pass/Pass.h"
#include "llvm/ADT/StringMap.h"
#include "llvm/Support/FormatVariadic.h"
#include "llvm/Support/JSON.h"
#include "llvm/Support/MathExtras.h"
#include "llvm/Support/MemoryBuffer.h"
#include "llvm/Support/raw_ostream.h"

namespace foldsim {
#define GEN_PASS_DEF_SNAPSHOTPORT
#define GEN_PASS_DEF_SNAPSHOTRESTORE
#include "foldsim/Passes.h.inc"
} // namespace foldsim

using namespace mlir;
using namespace circt;

namespace {

struct Element {
  std::string name;
  Operation *op;
  uint64_t bits, depth; // depth 0: a register
};

struct Copy {
  hw::HWModuleOp module;
  std::string instance;
  SmallVector<Element> elements;
  unsigned addrBits = 1, selBits = 1, wordBits = 1;
};

struct SnapshotPortPass
    : public foldsim::impl::SnapshotPortBase<SnapshotPortPass> {
  using SnapshotPortBase::SnapshotPortBase;
  void runOnOperation() override;
};

struct SnapshotRestorePass
    : public foldsim::impl::SnapshotRestoreBase<SnapshotRestorePass> {
  using SnapshotRestoreBase::SnapshotRestoreBase;
  void runOnOperation() override;
};

} // namespace

/// The words of a kind-6 record at most (the header's 8-bit count, below the
/// 128 of a trace record's).
static constexpr unsigned kStreamChunk = 64;

static unsigned bitsFor(uint64_t count) {
  return std::max<unsigned>(1, llvm::Log2_64_Ceil(std::max<uint64_t>(count, 2)));
}

/// Each class copy's stores of target state the fold's map names, in the
/// map's order (the readout's and the restore's order alike): a store is the
/// memory or register of its name, or that memory in banks of its depth
/// (`_b<k>`), in parts of its word (`_p<i>`) or in 64-bit columns (`_c<i>`),
/// or a ring (`_ring<k>`). False (after `fail`) when one is missing.
static bool collectCopies(llvm::json::Object *top, llvm::StringMap<hw::HWModuleOp> &modules,
                          std::vector<Copy> &copies,
                          llvm::function_ref<void(const Twine &)> failWith) {
  auto fail = [&](const Twine &why) {
    failWith(why);
    return false;
  };
  for (auto &c : *top->getArray("classes")) {
    auto *cls = c.getAsObject();
    auto it = modules.find(cls->getString("module").value_or(""));
    if (it == modules.end())
      return fail("no module '" + cls->getString("module").value_or("") + "' (class " +
                  cls->getString("class").value_or("") + ")");
    Copy copy;
    copy.module = it->second;
    copy.instance = cls->getString("instance").value_or("").str();
    // The stores' names; a store is the memory or register of its name, or
    // that memory in banks of its depth (`_b<k>`), in parts of its word
    // (`_p<i>`) or in 64-bit columns (`_c<i>`), or a ring (`_ring<k>`).
    llvm::StringMap<bool> wanted;
    // The on-chip side of the other forms (C10-D): a register's rows or
    // pages (`pieces`: their memories; off chip, the registers that hold the
    // last pass's pages until they are written, <reg>_writeback under
    // <prefix>_writeback_valid / _write_inst and <reg>_wen), a virtual
    // memory's read buffer, and a folded pipeline's store in device memory:
    // its landing buffer, or its landing ring (_lmeta, _landing and _lvalid,
    // or _lcnt and _lprimed). Device memory itself the host reads.
    llvm::StringMap<bool> optional;
    for (auto &s : *cls->getArray("stores")) {
      auto *store = s.getAsObject();
      if (auto *pieces = store->getArray("pieces")) {
        bool offchip = store->getBoolean("offchip").value_or(false);
        for (auto &pv : *pieces) {
          auto *piece = pv.getAsObject();
          if (!offchip) {
            wanted[piece->getString("store").value_or("")] = false;
            continue;
          }
          for (auto key : {"pending", "pending_inst"})
            if (auto n = piece->getString(key))
              wanted[*n] = false;
        }
        if (offchip) {
          if (auto n = store->getString("writeback"))
            wanted[*n] = false;
          if (auto n = store->getString("writeback_enable"))
            wanted[*n] = false;
        }
      }
      if (store->getString("form").value_or("") == "virtual")
        if (auto n = store->getString("read_buffer"))
          optional[*n] = false;
    }
    if (auto *pipes = cls->getArray("pipelines"))
      for (auto &pv : *pipes) {
        auto *p = pv.getAsObject();
        if (!p->getBoolean("hbm").value_or(false))
          continue;
        std::string st = p->getString("store").value_or("").str();
        for (auto suffix : {"_landing", "_lmeta", "_lvalid", "_lcnt", "_lprimed"})
          optional[st + suffix] = false;
      }
    for (auto &s : *cls->getArray("stores")) {
      auto *store = s.getAsObject();
      auto form = store->getString("form").value_or("");
      // (Not `shared`: a register no instance writes holds what it starts with, and the simulator's
      // canonicalization makes it a constant, no store to read.)
      if (form != "register" && form != "memory" && form != "ring" && form != "fold-store")
        continue;
      if (!store->getInteger("bits").value_or(0))
        continue;
      // (`sim`: the register's own name in the copy where the design's is a
      // port's, foldsim-fold-static.)
      std::string name = store->getString("sim").value_or(store->getString("name").value_or("")).str();
      if (store->getString("kind").value_or("") == "read-register")
        name += "_rdata";
      wanted[name] = false;
    }
    auto strip = [](StringRef name, StringRef sep) -> StringRef {
      auto at = name.rfind(sep);
      if (at == StringRef::npos || at + sep.size() >= name.size())
        return name;
      auto digits = name.substr(at + sep.size());
      if (!llvm::all_of(digits, [](char c) { return c >= '0' && c <= '9'; }))
        return name;
      return name.substr(0, at);
    };
    auto take = [&](StringRef base, StringRef name, Operation *op) {
      auto it = wanted.find(base);
      if (it == wanted.end()) {
        it = optional.find(base);
        if (it == optional.end())
          return false;
      }
      it->second = true;
      if (auto m = dyn_cast<seq::FirMemOp>(op))
        copy.elements.push_back({name.str(), op, m.getType().getWidth(), m.getType().getDepth()});
      else
        copy.elements.push_back({name.str(), op, uint64_t(hw::getBitWidth(op->getResult(0).getType())), 0});
      return true;
    };
    for (auto &op : *copy.module.getBodyBlock()) {
      if (auto m = dyn_cast<seq::FirMemOp>(&op)) {
        StringRef name = m.getName().value_or("");
        StringRef word = strip(strip(name, "_p"), "_c");
        take(name, name, &op) || take(word, name, &op) || take(strip(word, "_b"), name, &op) ||
            take(strip(name, "_b"), name, &op);
      } else if (auto r = dyn_cast<seq::FirRegOp>(&op)) {
        StringRef name = r.getName();
        take(name, name, &op) || take(strip(name, "_ring"), name, &op);
      }
    }
    for (auto &w : wanted)
      if (!w.second)
        return fail("class " + cls->getString("class").value_or("") + ": no store '" + w.first() +
                    "' in module " + copy.module.getName());
    if (!copy.elements.empty())
      copies.push_back(std::move(copy));
  }
  return true;
}

void SnapshotPortPass::runOnOperation() {
  auto root = getOperation();
  auto fail = [&](const Twine &why) {
    root.emitError("foldsim-snapshot-port: ") << why;
    signalPassFailure();
  };
  auto file = llvm::MemoryBuffer::getFile(map);
  if (!file)
    return fail("cannot read the fold's snapshot map '" + map + "'");
  auto parsed = llvm::json::parse((*file)->getBuffer());
  if (!parsed) {
    llvm::consumeError(parsed.takeError());
    return fail("'" + map + "' is not JSON");
  }
  auto *top = parsed->getAsObject();
  if (top->getBoolean("slr_groups").value_or(false))
    return fail("a simulator in SLR groups (its copies are inside the groups' modules)");
  llvm::StringMap<hw::HWModuleOp> modules;
  for (auto m : root.getOps<hw::HWModuleOp>())
    modules[m.getName()] = m;
  auto simIt = modules.find(sim);
  if (simIt == modules.end())
    return fail("no module '" + sim + "'");
  hw::HWModuleOp simModule = simIt->second;
  auto *ctx = &getContext();
  auto intType = [&](unsigned w) { return IntegerType::get(ctx, w); };
  if (hold < 1)
    return fail("hold: at least one host cycle");

  std::vector<Copy> copies;
  if (!collectCopies(top, modules, copies, fail))
    return;
  if (copies.empty())
    return fail("no store to read");

  // The copies' modules: the read addresses behind a select, the data out.
  llvm::json::Array layout;
  for (auto &copy : copies) {
    uint64_t maxDepth = 1, maxWords = 1;
    for (auto &e : copy.elements) {
      maxDepth = std::max(maxDepth, e.depth);
      maxWords = std::max<uint64_t>(maxWords, llvm::divideCeil(e.bits, 64));
    }
    copy.addrBits = bitsFor(maxDepth);
    copy.selBits = bitsFor(copy.elements.size());
    copy.wordBits = bitsFor(maxWords);
    auto module = copy.module;
    Value on = module.appendInput("snap_on", intType(1)).second;
    Value sel = module.appendInput("snap_sel", intType(copy.selBits)).second;
    Value addr = module.appendInput("snap_addr", intType(copy.addrBits)).second;
    Value word = module.appendInput("snap_word", intType(copy.wordBits)).second;
    ImplicitLocOpBuilder b(module.getLoc(), module.getBodyBlock()->getTerminator());
    auto fit = [&](Value v, unsigned width) -> Value {
      unsigned have = v.getType().getIntOrFloatBitWidth();
      if (have == width)
        return v;
      if (have > width)
        return b.createOrFold<comb::ExtractOp>(intType(width), v, 0);
      return b.createOrFold<comb::ConcatOp>(
          Value(hw::ConstantOp::create(b, intType(width - have), 0)), v);
    };
    // Entry `index` of some values of one type (an array padded to a power of two).
    auto pick = [&](SmallVector<Value> values, Value index) -> Value {
      if (values.size() == 1)
        return values[0];
      unsigned w = llvm::Log2_64_Ceil(values.size());
      while (values.size() < (1u << w))
        values.push_back(values.back());
      std::reverse(values.begin(), values.end());
      return hw::ArrayGetOp::create(b, hw::ArrayCreateOp::create(b, values), fit(index, w));
    };
    Value clock;
    SmallVector<Value> datas;
    for (auto &e : copy.elements) {
      Value data;
      if (auto mem = dyn_cast<seq::FirMemOp>(e.op)) {
        // (Read through a register, the word is there a host cycle later:
        // the copy has taken its own read by the time it is held.)
        if (mem.getReadLatency() > 1 || (mem.getReadLatency() == 1 && hold < 2))
          return fail("memory '" + e.name + "' of " + module.getName() +
                      " is read through " + Twine(mem.getReadLatency()) +
                      " registers (hold: more host cycles)");
        seq::FirMemReadOp port;
        for (auto *user : mem->getUsers())
          if (auto r = dyn_cast<seq::FirMemReadOp>(user)) {
            port = r;
            break;
          }
        unsigned aw = std::max<unsigned>(1, llvm::Log2_64_Ceil(e.depth));
        if (!port || ownPorts) {
          Value clk;
          for (auto *user : mem->getUsers())
            if (auto w = dyn_cast<seq::FirMemWriteOp>(user))
              clk = w.getClk();
          if (port)
            clk = port.getClk();
          if (!clk)
            return fail("memory '" + e.name + "' of " + module.getName() + " has no port");
          data = seq::FirMemReadOp::create(b, mem, fit(addr, aw), clk, Value());
          clock = clk;
        } else {
          Value old = port.getAddress();
          Value mux = comb::MuxOp::create(b, on, fit(addr, old.getType().getIntOrFloatBitWidth()), old);
          port.getAddressMutable().assign(mux);
          if (port.getEnable())
            port.getEnableMutable().assign(comb::OrOp::create(b, port.getEnable(), on));
          data = port.getData();
          clock = port.getClk();
        }
      } else {
        auto reg = cast<seq::FirRegOp>(e.op);
        data = reg.getResult();
        clock = reg.getClk();
        if (!data.getType().isInteger())
          data = hw::BitcastOp::create(b, intType(e.bits), data);
      }
      unsigned words = std::max<uint64_t>(1, llvm::divideCeil(e.bits, 64));
      data = fit(data, words * 64);
      SmallVector<Value> parts;
      for (unsigned w = 0; w < words; ++w)
        parts.push_back(b.createOrFold<comb::ExtractOp>(intType(64), data, w * 64));
      datas.push_back(pick(parts, word));
      layout.push_back(llvm::json::Object{
          {"instance", copy.instance}, {"module", module.getName()}, {"name", e.name},
          {"kind", e.depth ? "M" : "R"}, {"bits", int64_t(e.bits)},
          {"depth", int64_t(e.depth)}});
    }
    Value out = seq::FirRegOp::create(b, pick(datas, sel), clock, b.getStringAttr("snap_data_r"));
    module.appendOutputs({{b.getStringAttr("snap_data"), out}});
  }

  // The engine, in the top.
  auto *body = simModule.getBodyBlock();
  Value hostClock, hostReset;
  for (auto port : simModule.getPortList()) {
    if (!port.isInput())
      continue;
    if (port.getName() == "hostClock")
      hostClock = body->getArgument(port.argNum);
    else if (port.getName() == "hostReset")
      hostReset = body->getArgument(port.argNum);
  }
  if (!hostClock || !hostReset)
    return fail("no hostClock / hostReset on " + sim);
  // The profile stream (`profile`): its ports, the drain's record position,
  // and the source id of the snapshot's records.
  bool stream = false;
  int64_t streamId = -1;
  Value profReady;
  int profValidOut = -1, profBitsOut = -1, framesOut = -1;
  seq::FirRegOp profWord;
  if (!profile.empty()) {
    auto pfile = llvm::MemoryBuffer::getFile(profile);
    if (!pfile)
      return fail("cannot read the fold's profile sources '" + profile + "'");
    auto pj = llvm::json::parse((*pfile)->getBuffer());
    if (!pj) {
      llvm::consumeError(pj.takeError());
      return fail("'" + profile + "' is not JSON");
    }
    auto *po = pj->getAsObject();
    int64_t most = -1;
    for (StringRef key : {"sources", "traces"})
      if (auto *list = po->getArray(key))
        for (auto &e : *list)
          if (auto *o = e.getAsObject())
            most = std::max(most, o->getInteger("id").value_or(-1));
    if (auto *self = po->getObject("self"))
      most = std::max(most, self->getInteger("id").value_or(-1));
    streamId = most + 1;
    if (streamId > 4095)
      return fail("the profile stream has 4096 sources: no id left for the snapshot's records");
    for (auto port : simModule.getPortList()) {
      if (port.isInput() && port.getName() == "prof_ready")
        profReady = body->getArgument(port.argNum);
      if (port.isOutput() && port.getName() == "prof_valid")
        profValidOut = int(port.argNum);
      if (port.isOutput() && port.getName() == "prof_bits")
        profBitsOut = int(port.argNum);
      if (port.isOutput() && port.getName() == "hold_at_frames")
        framesOut = int(port.argNum);
    }
    for (auto r : body->getOps<seq::FirRegOp>())
      if (r.getName() == "prof_word")
        profWord = r;
    if (!profReady || profValidOut < 0 || profBitsOut < 0 || !profWord)
      return fail("profile: " + sim + " has no profile stream (prof_valid / prof_ready / "
                  "prof_bits and the drain's prof_word)");
    stream = true;
  }
  Value start = simModule.appendInput("snap_start", intType(1)).second;
  ImplicitLocOpBuilder b(simModule.getLoc(), body->getTerminator());
  BackedgeBuilder edges(b, simModule.getLoc());
  std::optional<Backedge> streamReady;
  Value ready;
  if (stream) {
    streamReady = edges.get(intType(1));
    ready = *streamReady;
  } else {
    ready = simModule.appendInput("snap_ready", intType(1)).second;
  }
  struct Row { unsigned copy, sel; uint64_t depth, words; };
  std::vector<Row> rows;
  uint64_t maxDepth = 1, maxWords = 1, total = 0;
  for (auto [ci, copy] : llvm::enumerate(copies))
    for (auto [ei, e] : llvm::enumerate(copy.elements)) {
      uint64_t words = std::max<uint64_t>(1, llvm::divideCeil(e.bits, 64));
      rows.push_back({unsigned(ci), unsigned(ei), std::max<uint64_t>(e.depth, 1), words});
      maxDepth = std::max(maxDepth, rows.back().depth);
      maxWords = std::max(maxWords, words);
      total += rows.back().depth * words;
    }
  unsigned gw = bitsFor(rows.size()), aw = bitsFor(maxDepth), ww = bitsFor(maxWords),
           pw = bitsFor(uint64_t(hold) + 1), cw = bitsFor(copies.size());
  auto constant = [&](unsigned w, uint64_t v) -> Value {
    return hw::ConstantOp::create(b, intType(w), v);
  };
  auto state = [&](unsigned w, const Twine &name) {
    auto next = edges.get(intType(w));
    Value reg = seq::FirRegOp::create(
        b, next, hostClock, b.getStringAttr(name), hostReset, constant(w, 0),
        hw::InnerSymAttr{}, /*isAsync=*/false, b.getIntegerAttr(intType(w), 0));
    return std::make_pair(reg, next);
  };
  auto [busy, busyNext] = state(1, "snap_busy");
  auto [done, doneNext] = state(1, "snap_done_r");
  auto gState = state(gw, "snap_element");
  Value g = gState.first;
  auto gNext = gState.second;
  auto [a, aNext] = state(aw, "snap_address");
  auto [w, wNext] = state(ww, "snap_word_r");
  auto [phase, phaseNext] = state(pw, "snap_phase");
  auto table = [&](unsigned width, llvm::function_ref<uint64_t(const Row &)> of) -> Value {
    SmallVector<Value> values;
    for (auto &r : rows)
      values.push_back(constant(width, of(r)));
    if (values.size() == 1)
      return values[0];
    while (values.size() < (1u << gw))
      values.push_back(values.back());
    std::reverse(values.begin(), values.end());
    return hw::ArrayGetOp::create(b, hw::ArrayCreateOp::create(b, values), g);
  };
  Value lastAddr = table(aw, [](const Row &r) { return r.depth - 1; });
  Value lastWord = table(ww, [](const Row &r) { return r.words - 1; });
  Value copyOf = table(cw, [](const Row &r) { return uint64_t(r.copy); });
  unsigned sw = 1;
  for (auto &copy : copies)
    sw = std::max(sw, copy.selBits);
  Value selOf = table(sw, [](const Row &r) { return uint64_t(r.sel); });
  auto eq = [&](Value x, Value y) -> Value {
    return comb::ICmpOp::create(b, comb::ICmpPredicate::eq, x, y);
  };
  auto mux = [&](Value c, Value t, Value f) -> Value { return comb::MuxOp::create(b, c, t, f); };
  auto inc = [&](Value v) -> Value {
    return comb::AddOp::create(b, v, constant(v.getType().getIntOrFloatBitWidth(), 1));
  };
  Value settled = eq(phase, constant(pw, hold));
  Value valid = comb::AndOp::create(b, busy, settled);
  Value step = comb::AndOp::create(b, valid, ready);
  Value wordEnd = eq(w, lastWord), addrEnd = eq(a, lastAddr),
        rowEnd = eq(g, constant(gw, rows.size() - 1));
  Value finish = comb::AndOp::create(b, comb::AndOp::create(b, step, wordEnd),
                                     comb::AndOp::create(b, addrEnd, rowEnd));
  phaseNext.setValue(mux(start, constant(pw, 0),
                         mux(step, constant(pw, 0), mux(settled, phase, mux(busy, inc(phase), phase)))));
  wNext.setValue(mux(start, constant(ww, 0), mux(step, mux(wordEnd, constant(ww, 0), inc(w)), w)));
  Value nextAddr = comb::AndOp::create(b, step, wordEnd);
  aNext.setValue(mux(start, constant(aw, 0), mux(nextAddr, mux(addrEnd, constant(aw, 0), inc(a)), a)));
  Value nextRow = comb::AndOp::create(b, nextAddr, addrEnd);
  gNext.setValue(mux(start, constant(gw, 0), mux(nextRow, mux(rowEnd, g, inc(g)), g)));
  busyNext.setValue(mux(start, constant(1, 1), mux(finish, constant(1, 0), busy)));
  doneNext.setValue(mux(start, constant(1, 0), mux(finish, constant(1, 1), done)));

  auto low = [&](Value v, unsigned width) -> Value {
    unsigned have = v.getType().getIntOrFloatBitWidth();
    if (have == width)
      return v;
    if (have > width)
      return b.createOrFold<comb::ExtractOp>(intType(width), v, 0);
    return b.createOrFold<comb::ConcatOp>(constant(width - have, 0), v);
  };
  SmallVector<Value> datas;
  for (auto [ci, copy] : llvm::enumerate(copies)) {
    hw::InstanceOp old;
    for (auto inst : body->getOps<hw::InstanceOp>())
      if (inst.getInstanceName() == copy.instance &&
          inst.getModuleName() == copy.module.getName())
        old = inst;
    if (!old)
      return fail("no instance '" + copy.instance + "' of " + copy.module.getName() + " in " + sim);
    Value on = comb::AndOp::create(b, busy, eq(copyOf, constant(cw, ci)));
    SmallVector<Value> operands(old.getOperands());
    operands.push_back(on);
    operands.push_back(low(selOf, copy.selBits));
    operands.push_back(low(a, copy.addrBits));
    operands.push_back(low(w, copy.wordBits));
    ImplicitLocOpBuilder ib(old.getLoc(), body->getTerminator());
    auto fresh = hw::InstanceOp::create(ib, copy.module, old.getInstanceNameAttr(), operands,
                                        old.getParametersAttr(), old.getInnerSymAttr());
    fresh->setDiscardableAttrs(old->getDiscardableAttrDictionary());
    for (unsigned j = 0; j < old.getNumResults(); ++j)
      old.getResult(j).replaceAllUsesWith(fresh.getResult(j));
    // (The instance's results are read by ops above the engine: it stays in
    // its place, the engine's values it reads move before it.)
    fresh->moveBefore(old);
    old.erase();
    datas.push_back(fresh.getResult(fresh.getNumResults() - 1));
  }
  Value bits = datas[0];
  if (datas.size() > 1) {
    SmallVector<Value> values(datas.begin(), datas.end());
    while (values.size() < (1u << cw))
      values.push_back(values.back());
    std::reverse(values.begin(), values.end());
    bits = hw::ArrayGetOp::create(b, hw::ArrayCreateOp::create(b, values), copyOf);
  }
  if (!stream) {
    simModule.appendOutputs({{b.getStringAttr("snap_valid"), valid},
                             {b.getStringAttr("snap_bits"), bits},
                             {b.getStringAttr("snap_done"), done}});
  } else {
    // The profile stream's turn: the drain's, or the snapshot's from a
    // boundary of the drain's records (its word position's next is 0) while
    // the engine has a word, for one record: the header, then its words as
    // the engine offers them; the drain sees no ready meanwhile, so it stays
    // at its boundary.
    auto *term = body->getTerminator();
    Value drainValid = term->getOperand(profValidOut);
    Value drainBits = term->getOperand(profBitsOut);
    unsigned nw = bitsFor(total + 1);
    auto [turn, turnNext] = state(1, "snap_turn");
    auto [header, headerNext] = state(1, "snap_header");
    auto [left, leftNext] = state(8, "snap_left");
    auto [sent, sentNext] = state(nw, "snap_sent");
    Value one1 = constant(1, 1);
    auto notOf = [&](Value v) -> Value { return comb::XorOp::create(b, v, one1); };
    auto andOf = [&](Value x, Value y) -> Value { return comb::AndOp::create(b, x, y); };
    // (The drain's ready: the kernel's while it is the drain's turn.)
    Value drainReady = andOf(profReady, notOf(turn));
    profReady.replaceAllUsesExcept(drainReady, drainReady.getDefiningOp());
    Value wordNext = profWord.getNext();
    Value atBoundary = eq(wordNext, constant(wordNext.getType().getIntOrFloatBitWidth(), 0));
    Value take = andOf(andOf(notOf(turn), valid), atBoundary);
    Value headerMoved = andOf(andOf(turn, header), profReady);
    Value wordReady = andOf(andOf(turn, notOf(header)), profReady);
    streamReady->setValue(wordReady);
    Value wordMoved = andOf(wordReady, valid);
    // The record's words: the sweep's left, at most kStreamChunk.
    Value rest = comb::SubOp::create(b, constant(nw, total), sent);
    // (A sweep of fewer words than a record's: one record, all of them.)
    Value full = total < kStreamChunk
                     ? constant(1, 0)
                     : Value(comb::ICmpOp::create(b, comb::ICmpPredicate::uge, rest,
                                                  constant(nw, kStreamChunk)));
    Value len = mux(full, constant(8, kStreamChunk), low(rest, 8));
    Value lastWord = andOf(wordMoved, eq(left, constant(8, 1)));
    turnNext.setValue(mux(take, one1, mux(lastWord, constant(1, 0), turn)));
    headerNext.setValue(mux(take, one1, mux(headerMoved, constant(1, 0), header)));
    leftNext.setValue(mux(headerMoved, len,
                          mux(wordMoved, comb::SubOp::create(b, left, constant(8, 1)), left)));
    sentNext.setValue(mux(start, constant(nw, 0), mux(wordMoved, inc(sent), sent)));
    // {kind 6, source, record number, words, frames started}.
    unsigned chunkBits = llvm::Log2_32(kStreamChunk);
    Value number = nw > chunkBits
                       ? low(b.createOrFold<comb::ExtractOp>(intType(nw - chunkBits), sent, chunkBits), 20)
                       : constant(20, 0);
    Value tick = framesOut >= 0 ? low(term->getOperand(framesOut), 20) : constant(20, 0);
    Value head = b.createOrFold<comb::ConcatOp>(
        ValueRange{constant(4, 6), constant(12, uint64_t(streamId)), number, len, tick});
    Value outValid = mux(turn, mux(header, one1, valid), drainValid);
    Value outBits = mux(turn, mux(header, head, bits), drainBits);
    term->setOperand(profValidOut, outValid);
    term->setOperand(profBitsOut, outBits);
    simModule.appendOutputs({{b.getStringAttr("snap_done"), done}});
  }

  if (!layoutFile.empty()) {
    std::error_code ec;
    llvm::raw_fd_ostream os(layoutFile, ec);
    if (ec)
      return fail("cannot write '" + layoutFile + "'");
    llvm::json::Object o{{"version", 1}, {"hold", int64_t(hold)}, {"words", int64_t(total)},
                         {"elements", std::move(layout)}};
    if (stream)
      o["stream"] = llvm::json::Object{{"id", streamId}, {"kind", 6},
                                       {"chunk", int64_t(kStreamChunk)},
                                       {"frames", framesOut >= 0}};
    os << llvm::formatv("{0:1}", llvm::json::Value(std::move(o))) << "\n";
  }
  llvm::errs() << "foldsim-snapshot-port: " << rows.size() << " stores of " << copies.size()
               << " copies, " << total << " words of 64 bits, " << hold
               << " host cycles a word"
               << (stream ? ", on the profile stream (kind 6, source " + std::to_string(streamId) + ")"
                          : std::string())
               << "\n";
}

//===----------------------------------------------------------------------===//
// foldsim-snapshot-restore: the write path (C10 restore).
//
// The same stores, in the same order, written from 64-bit words the host
// offers while the simulator is held. A copy's module gains `restore_on`,
// `restore_sel`, `restore_addr`, `restore_we` and `restore_data`: with
// `restore_we`, element `restore_sel` takes `restore_data` (its low bits) --
// a memory at `restore_addr` through its first write port (address, data and
// enable behind a select, its mask all on; its other write ports are off
// while `restore_on`), a register as its next value. The top gains
// `restore_start`, `restore_valid` / `restore_ready` / `restore_bits[64]` and
// `restore_done`: from a pulse on `restore_start` it takes every element's
// rows (a row of `bits` bits as ceil(bits / 64) words, the low word first),
// gathers a row's words and writes the row the host cycle after its last
// word; `restore_done` once the last row is written. The order is written as
// JSON (`layout`), the readout's (foldsim-snapshot-port) format and order.
//
// The stores alone are not all a simulator keeps from frame to frame (early
// links, early output tokens: functions of the state): the design is built
// with a hold input (foldsim-restore-prime), and the host runs one target
// cycle with it at 1 after the restore, discarding that cycle's outputs.
//===----------------------------------------------------------------------===//

void SnapshotRestorePass::runOnOperation() {
  auto root = getOperation();
  auto fail = [&](const Twine &why) {
    root.emitError("foldsim-snapshot-restore: ") << why;
    signalPassFailure();
  };
  auto file = llvm::MemoryBuffer::getFile(map);
  if (!file)
    return fail("cannot read the fold's snapshot map '" + map + "'");
  auto parsed = llvm::json::parse((*file)->getBuffer());
  if (!parsed) {
    llvm::consumeError(parsed.takeError());
    return fail("'" + map + "' is not JSON");
  }
  auto *top = parsed->getAsObject();
  if (top->getBoolean("slr_groups").value_or(false))
    return fail("a simulator in SLR groups (its copies are inside the groups' modules)");
  llvm::StringMap<hw::HWModuleOp> modules;
  for (auto m : root.getOps<hw::HWModuleOp>())
    modules[m.getName()] = m;
  auto simIt = modules.find(sim);
  if (simIt == modules.end())
    return fail("no module '" + sim + "'");
  hw::HWModuleOp simModule = simIt->second;
  auto *ctx = &getContext();
  auto intType = [&](unsigned w) { return IntegerType::get(ctx, w); };
  // FoldScout's sweep of the memories cleared at every apply (StaticFold's
  // clearMemories) runs after the simulator's reset, over stores a restore
  // writes.
  for (auto reg : simModule.getOps<seq::FirRegOp>())
    if (reg.getName() == "foldscout_clearing")
      return fail("memories swept to zero after the reset (FoldScout's cleared memories): the sweep "
                  "would overwrite the restored stores");

  std::vector<Copy> copies;
  if (!collectCopies(top, modules, copies, fail))
    return;
  if (copies.empty())
    return fail("no store to write");

  // The copies' modules: each store's write behind a select.
  llvm::json::Array layout;
  SmallVector<unsigned> dataBits;
  for (auto &copy : copies) {
    uint64_t maxDepth = 1, maxBits = 1;
    for (auto &e : copy.elements) {
      maxDepth = std::max(maxDepth, e.depth);
      maxBits = std::max(maxBits, e.bits);
    }
    copy.addrBits = bitsFor(maxDepth);
    copy.selBits = bitsFor(copy.elements.size());
    dataBits.push_back(unsigned(maxBits));
    auto module = copy.module;
    Value on = module.appendInput("restore_on", intType(1)).second;
    Value sel = module.appendInput("restore_sel", intType(copy.selBits)).second;
    Value addr = module.appendInput("restore_addr", intType(copy.addrBits)).second;
    Value we = module.appendInput("restore_we", intType(1)).second;
    Value data = module.appendInput("restore_data", intType(maxBits)).second;
    ImplicitLocOpBuilder b(module.getLoc(), module.getBodyBlock()->getTerminator());
    auto fit = [&](Value v, unsigned width) -> Value {
      unsigned have = v.getType().getIntOrFloatBitWidth();
      if (have == width)
        return v;
      if (have > width)
        return b.createOrFold<comb::ExtractOp>(intType(width), v, 0);
      return b.createOrFold<comb::ConcatOp>(
          Value(hw::ConstantOp::create(b, intType(width - have), 0)), v);
    };
    Value off = comb::XorOp::create(b, on, hw::ConstantOp::create(b, intType(1), 1));
    for (auto [ei, e] : llvm::enumerate(copy.elements)) {
      Value mine = comb::AndOp::create(
          b, we,
          comb::ICmpOp::create(b, comb::ICmpPredicate::eq, sel,
                               hw::ConstantOp::create(b, intType(copy.selBits), ei)));
      if (auto mem = dyn_cast<seq::FirMemOp>(e.op)) {
        SmallVector<seq::FirMemWriteOp> writes;
        for (auto *user : mem->getUsers()) {
          if (auto w = dyn_cast<seq::FirMemWriteOp>(user))
            writes.push_back(w);
          else if (isa<seq::FirMemReadWriteOp>(user))
            return fail("memory '" + e.name + "' of " + module.getName() +
                        " has a read-write port (not built)");
        }
        if (writes.empty())
          return fail("memory '" + e.name + "' of " + module.getName() +
                      " has no write port");
        // (The first port takes the restore; the others are off meanwhile.)
        for (auto [k, port] : llvm::enumerate(writes)) {
          b.setInsertionPoint(port);
          Value enable = port.getEnable() ? port.getEnable()
                                          : Value(hw::ConstantOp::create(b, intType(1), 1));
          if (k) {
            port.getEnableMutable().assign(comb::AndOp::create(b, enable, off));
            continue;
          }
          Value address = port.getAddress();
          port.getAddressMutable().assign(comb::MuxOp::create(
              b, mine, fit(addr, address.getType().getIntOrFloatBitWidth()), address));
          port.getDataMutable().assign(comb::MuxOp::create(b, mine, fit(data, e.bits), port.getData()));
          port.getEnableMutable().assign(comb::MuxOp::create(b, on, mine, enable));
          if (Value mask = port.getMask()) {
            unsigned mw = mask.getType().getIntOrFloatBitWidth();
            port.getMaskMutable().assign(comb::MuxOp::create(
                b, mine, hw::ConstantOp::create(b, APInt::getAllOnes(mw)), mask));
          }
        }
        b.setInsertionPoint(module.getBodyBlock()->getTerminator());
      } else {
        auto reg = cast<seq::FirRegOp>(e.op);
        b.setInsertionPoint(reg);
        Value value = fit(data, e.bits);
        if (value.getType() != reg.getType())
          value = hw::BitcastOp::create(b, reg.getType(), value);
        reg.getNextMutable().assign(comb::MuxOp::create(b, mine, value, reg.getNext()));
        b.setInsertionPoint(module.getBodyBlock()->getTerminator());
      }
      layout.push_back(llvm::json::Object{
          {"instance", copy.instance}, {"module", module.getName()}, {"name", e.name},
          {"kind", e.depth ? "M" : "R"}, {"bits", int64_t(e.bits)},
          {"depth", int64_t(e.depth)}});
    }
  }

  // The engine, in the top.
  auto *body = simModule.getBodyBlock();
  Value hostClock, hostReset;
  for (auto port : simModule.getPortList()) {
    if (!port.isInput())
      continue;
    if (port.getName() == "hostClock")
      hostClock = body->getArgument(port.argNum);
    else if (port.getName() == "hostReset")
      hostReset = body->getArgument(port.argNum);
  }
  if (!hostClock || !hostReset)
    return fail("no hostClock / hostReset on " + sim);
  Value start = simModule.appendInput("restore_start", intType(1)).second;
  Value valid = simModule.appendInput("restore_valid", intType(1)).second;
  Value bitsIn = simModule.appendInput("restore_bits", intType(64)).second;
  ImplicitLocOpBuilder b(simModule.getLoc(), body->getTerminator());
  BackedgeBuilder edges(b, simModule.getLoc());
  struct Row { unsigned copy, sel; uint64_t depth, words; };
  std::vector<Row> rows;
  uint64_t maxDepth = 1, maxWords = 1, total = 0;
  for (auto [ci, copy] : llvm::enumerate(copies))
    for (auto [ei, e] : llvm::enumerate(copy.elements)) {
      uint64_t words = std::max<uint64_t>(1, llvm::divideCeil(e.bits, 64));
      rows.push_back({unsigned(ci), unsigned(ei), std::max<uint64_t>(e.depth, 1), words});
      maxDepth = std::max(maxDepth, rows.back().depth);
      maxWords = std::max(maxWords, words);
      total += rows.back().depth * words;
    }
  // --hold-at's count of the frames started since the reset (hold_at_frames):
  // the last word, the target cycles before the hold cycle (F - 1 for a
  // state after F cycles), so that the hold cycle's frame makes it F and
  // hold_at_cycle is a cycle of the unbroken run.
  seq::FirRegOp framesReg;
  for (auto reg : simModule.getOps<seq::FirRegOp>())
    if (reg.getName() == "hold_at_frames_q")
      framesReg = reg;
  if (framesReg) {
    if (hw::getBitWidth(framesReg.getType()) > 64)
      return fail("hold_at_frames of more than 64 bits");
    rows.push_back({unsigned(copies.size()), 0, 1, 1});
    total += 1;
    layout.push_back(llvm::json::Object{
        {"instance", ""}, {"module", simModule.getName()}, {"name", "hold_at_frames"},
        {"kind", "frames"}, {"bits", int64_t(hw::getBitWidth(framesReg.getType()))},
        {"depth", int64_t(0)}});
  }
  unsigned gw = bitsFor(rows.size()), aw = bitsFor(maxDepth), ww = bitsFor(maxWords),
           cw = bitsFor(copies.size() + (framesReg ? 1 : 0));
  auto constant = [&](unsigned w, uint64_t v) -> Value {
    return hw::ConstantOp::create(b, intType(w), v);
  };
  auto state = [&](unsigned w, const Twine &name) {
    auto next = edges.get(intType(w));
    Value reg = seq::FirRegOp::create(
        b, next, hostClock, b.getStringAttr(name), hostReset, constant(w, 0),
        hw::InnerSymAttr{}, /*isAsync=*/false, b.getIntegerAttr(intType(w), 0));
    return std::make_pair(reg, next);
  };
  auto [busy, busyNext] = state(1, "restore_busy");
  auto [done, doneNext] = state(1, "restore_done_r");
  auto gState = state(gw, "restore_element");
  Value g = gState.first;
  auto gNext = gState.second;
  auto [a, aNext] = state(aw, "restore_address");
  auto [w, wNext] = state(ww, "restore_word");
  // The row written in this host cycle (its words all taken in the one before).
  auto [pending, pendingNext] = state(1, "restore_write");
  auto [last, lastNext] = state(1, "restore_write_last");
  auto table = [&](Value index, unsigned width,
                   llvm::function_ref<uint64_t(const Row &)> of) -> Value {
    SmallVector<Value> values;
    for (auto &r : rows)
      values.push_back(constant(width, of(r)));
    if (values.size() == 1)
      return values[0];
    while (values.size() < (1u << gw))
      values.push_back(values.back());
    std::reverse(values.begin(), values.end());
    return hw::ArrayGetOp::create(b, hw::ArrayCreateOp::create(b, values), index);
  };
  auto eq = [&](Value x, Value y) -> Value {
    return comb::ICmpOp::create(b, comb::ICmpPredicate::eq, x, y);
  };
  auto mux = [&](Value c, Value t, Value f) -> Value { return comb::MuxOp::create(b, c, t, f); };
  auto inc = [&](Value v) -> Value {
    return comb::AddOp::create(b, v, constant(v.getType().getIntOrFloatBitWidth(), 1));
  };
  Value lastAddr = table(g, aw, [](const Row &r) { return r.depth - 1; });
  Value lastWord = table(g, ww, [](const Row &r) { return r.words - 1; });
  Value take = comb::AndOp::create(b, busy, valid);
  Value wordEnd = eq(w, lastWord), addrEnd = eq(a, lastAddr),
        rowEnd = eq(g, constant(gw, rows.size() - 1));
  Value rowTaken = comb::AndOp::create(b, take, wordEnd);
  Value finish = comb::AndOp::create(b, rowTaken, comb::AndOp::create(b, addrEnd, rowEnd));
  wNext.setValue(mux(start, constant(ww, 0), mux(take, mux(wordEnd, constant(ww, 0), inc(w)), w)));
  aNext.setValue(mux(start, constant(aw, 0), mux(rowTaken, mux(addrEnd, constant(aw, 0), inc(a)), a)));
  Value nextRow = comb::AndOp::create(b, rowTaken, addrEnd);
  gNext.setValue(mux(start, constant(gw, 0), mux(nextRow, mux(rowEnd, g, inc(g)), g)));
  busyNext.setValue(mux(start, constant(1, 1), mux(finish, constant(1, 0), busy)));
  pendingNext.setValue(comb::AndOp::create(b, rowTaken, comb::XorOp::create(b, start, constant(1, 1))));
  lastNext.setValue(finish);
  doneNext.setValue(mux(start, constant(1, 0), comb::OrOp::create(b, done, comb::AndOp::create(b, pending, last))));
  // The row's words as they come (word k at bits [64k, 64k + 64)), and the
  // element and address of the row being written.
  SmallVector<Value> words;
  for (unsigned k = 0; k < maxWords; ++k) {
    auto next = edges.get(intType(64));
    Value reg = seq::FirRegOp::create(b, next, hostClock,
                                      b.getStringAttr("restore_buffer" + Twine(k)));
    next.setValue(mux(comb::AndOp::create(b, take, eq(w, constant(ww, k))), bitsIn, reg));
    words.push_back(reg);
  }
  std::reverse(words.begin(), words.end());
  Value row = words.size() == 1 ? words[0] : Value(comb::ConcatOp::create(b, words));
  auto registered = [&](Value v, const Twine &name) -> Value {
    return seq::FirRegOp::create(b, v, hostClock, b.getStringAttr(name));
  };
  Value wg = registered(g, "restore_write_element");
  Value wa = registered(a, "restore_write_address");
  Value copyOf = table(wg, cw, [](const Row &r) { return uint64_t(r.copy); });
  unsigned sw = 1;
  for (auto &copy : copies)
    sw = std::max(sw, copy.selBits);
  Value selOf = table(wg, sw, [](const Row &r) { return uint64_t(r.sel); });
  Value engaged = comb::OrOp::create(b, busy, pending);

  auto low = [&](Value v, unsigned width) -> Value {
    unsigned have = v.getType().getIntOrFloatBitWidth();
    if (have == width)
      return v;
    if (have > width)
      return b.createOrFold<comb::ExtractOp>(intType(width), v, 0);
    return b.createOrFold<comb::ConcatOp>(constant(width - have, 0), v);
  };
  for (auto [ci, copy] : llvm::enumerate(copies)) {
    hw::InstanceOp old;
    for (auto inst : body->getOps<hw::InstanceOp>())
      if (inst.getInstanceName() == copy.instance &&
          inst.getModuleName() == copy.module.getName())
        old = inst;
    if (!old)
      return fail("no instance '" + copy.instance + "' of " + copy.module.getName() + " in " + sim);
    SmallVector<Value> operands(old.getOperands());
    operands.push_back(engaged);
    operands.push_back(low(selOf, copy.selBits));
    operands.push_back(low(wa, copy.addrBits));
    operands.push_back(comb::AndOp::create(b, pending, eq(copyOf, constant(cw, ci))));
    operands.push_back(low(row, dataBits[ci]));
    ImplicitLocOpBuilder ib(old.getLoc(), body->getTerminator());
    auto fresh = hw::InstanceOp::create(ib, copy.module, old.getInstanceNameAttr(), operands,
                                        old.getParametersAttr(), old.getInnerSymAttr());
    fresh->setDiscardableAttrs(old->getDiscardableAttrDictionary());
    for (unsigned j = 0; j < old.getNumResults(); ++j)
      old.getResult(j).replaceAllUsesWith(fresh.getResult(j));
    fresh->moveBefore(old);
    old.erase();
  }
  if (framesReg) {
    Value mine = comb::AndOp::create(b, pending, eq(copyOf, constant(cw, copies.size())));
    Value value = low(row, hw::getBitWidth(framesReg.getType()));
    if (value.getType() != framesReg.getType())
      value = hw::BitcastOp::create(b, framesReg.getType(), value);
    framesReg.getNextMutable().assign(comb::MuxOp::create(b, mine, value, framesReg.getNext()));
  }
  simModule.appendOutputs({{b.getStringAttr("restore_ready"), busy},
                           {b.getStringAttr("restore_done"), done}});

  if (!layoutFile.empty()) {
    std::error_code ec;
    llvm::raw_fd_ostream os(layoutFile, ec);
    if (ec)
      return fail("cannot write '" + layoutFile + "'");
    llvm::json::Object o{{"version", 1}, {"words", int64_t(total)},
                         {"elements", std::move(layout)}};
    os << llvm::formatv("{0:1}", llvm::json::Value(std::move(o))) << "\n";
  }
  llvm::errs() << "foldsim-snapshot-restore: " << rows.size() << " stores of " << copies.size()
               << " copies, " << total << " words of 64 bits\n";
}
