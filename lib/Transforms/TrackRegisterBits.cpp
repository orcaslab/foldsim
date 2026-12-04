//===- TrackRegisterBits.cpp - Where each register bit of a design goes ---===//
//
// `foldsim-track-register-bits` (state snapshot, C10; an analysis, never part
// of a simulator). The driver's own passes narrow a register under its name
// (seq-reg-const-prop keeps the bits that vary) or remove it (a constant, or
// state nothing reads), and the models keep no record of which bits are left.
// This pass, put before and after each of those passes in a run of the same
// pipeline on the same design, follows every register: `step=start` tags each
// with a location of its own (locations change no pass and are not printed);
// `step=after pass=<name>` accounts, after that pass, for each tagged
// register: unchanged, narrowed (seq-reg-const-prop: the bits it keeps and
// the constants of the others, read from the value it leaves in the
// register's place), removed as state nothing reads (foldsim-remove-dead-
// state; symbol-dce, a module nothing instantiates; any pass that removes a
// register the step before found unread by remove-dead-state's rule, as a
// pass's canonicalization removes one that only feeds itself), or cut into a
// class's model (foldsim-extract-models) or a memory's read (seq-retime-firmem-reads;
// a copy, as hw-flatten-modules makes of a module's registers, is followed
// alone, under the name it has where it is); anything else
// a pass did to a register makes its bits unknown (refused by name later).
// `step=reparse` prints the design and reads it again (as between two tools:
// some passes follow the order of a value's uses, which reading sets).
// `step=canonicalize` is the canonicalizer itself (as `canonicalize` runs it)
// with a listener that records what a register is replaced with: its constant
// (a register that only holds one) or nothing (unread). `step=end report=F`
// writes, for each register left, the bits of the design's register it
// holds, and for each register of the design the constants of its removed
// bits (JSON).
//
//===----------------------------------------------------------------------===//

#include "foldsim/Passes.h"
#include "foldsim/TrackBits.h"
#include "circt/Dialect/Comb/CombOps.h"
#include "circt/Dialect/HW/HWOps.h"
#include "circt/Dialect/Seq/SeqOps.h"
#include "mlir/IR/Matchers.h"
#include "mlir/Parser/Parser.h"
#include "mlir/IR/PatternMatch.h"
#include "mlir/Pass/Pass.h"
#include "mlir/Pass/PassManager.h"
#include "mlir/Rewrite/FrozenRewritePatternSet.h"
#include "mlir/Transforms/GreedyPatternRewriteDriver.h"
#include "mlir/Transforms/Passes.h"
#include "llvm/ADT/DenseMap.h"
#include "llvm/ADT/DenseSet.h"
#include "llvm/ADT/SmallPtrSet.h"
#include "llvm/Support/FormatVariadic.h"
#include "llvm/Support/JSON.h"
#include "llvm/Support/raw_ostream.h"
#include <map>
#include <memory>
#include <mutex>

namespace foldsim {
#define GEN_PASS_DEF_TRACKREGISTERBITS
#include "foldsim/Passes.h.inc"
/// The ops of `module` foldsim-remove-dead-state keeps (RemoveDeadState.cpp).
void deadStateLive(circt::hw::HWModuleOp module, bool keepObservers,
                   llvm::DenseSet<mlir::Operation *> &live);
} // namespace foldsim

using namespace mlir;
using namespace circt;

namespace {

/// A register of the design as the run follows it.
struct Track {
  std::string module, name; // where it was tagged
  int64_t width = 0;
  std::string reset;            // its reset value's bits, the last one bit 0
  std::vector<int64_t> bits;    // the design's bit each of its bits is
  std::map<int64_t, char> gone; // a removed bit: '0', '1', 'd' (unread)
  std::string unknown;          // why its bits are not known
  bool live = true, merged = false;
  bool unread = false; // nothing live reads it (as the last step left it)
  std::string atModule, atName; // where it is now (or was last)
};

/// The run's registers, by tag (one foldsim-opt run: the pass instances of
/// one pipeline share it).
std::vector<Track> &tracks() {
  static std::vector<Track> all;
  return all;
}

constexpr llvm::StringLiteral kTag = "foldsim-track:";

/// The tags in an op's location.
SmallVector<int64_t, 1> tagsOf(Operation *op) {
  SmallVector<int64_t, 1> out;
  op->getLoc()->walk([&](Location loc) {
    if (auto fused = dyn_cast<FusedLoc>(loc))
      if (auto s = dyn_cast_or_null<StringAttr>(fused.getMetadata()))
        if (s.getValue().starts_with(kTag)) {
          int64_t id;
          if (!s.getValue().drop_front(kTag.size()).getAsInteger(10, id))
            out.push_back(id);
        }
    return WalkResult::advance();
  });
  return out;
}

void setTag(Operation *op, int64_t id) {
  auto *ctx = op->getContext();
  Location base = op->getLoc();
  // (A copy's tag replaces the one it was copied with.)
  if (auto fused = dyn_cast<FusedLoc>(base))
    if (auto s = dyn_cast_or_null<StringAttr>(fused.getMetadata()))
      if (s.getValue().starts_with(kTag) && fused.getLocations().size() == 1)
        base = fused.getLocations()[0];
  op->setLoc(FusedLoc::get(ctx, {base},
                           StringAttr::get(ctx, (kTag + Twine(id)).str())));
}

std::optional<APInt> constantOf(Value value) {
  return foldsim::constantBits(value);
}

void markUnknown(Track &t, const Twine &why) {
  if (t.unknown.empty())
    t.unknown = why.str();
  t.live = false;
}

/// Its bits all removed: as constants (`value`) or unread.
void removeAll(Track &t, std::optional<APInt> value) {
  if (value && value->getBitWidth() != t.bits.size())
    return markUnknown(t, "replaced by a constant of another width");
  for (size_t j = 0; j < t.bits.size(); ++j)
    t.gone[t.bits[j]] = value ? ((*value)[j] ? '1' : '0') : 'd';
  t.bits.clear();
  t.live = false;
}

/// What the canonicalizer replaces or erases a register with (`removed`).
struct Listener : public RewriterBase::Listener {
  llvm::function_ref<void(seq::FirRegOp, Value)> removed;
  llvm::SmallPtrSet<Operation *, 8> replaced;
  explicit Listener(llvm::function_ref<void(seq::FirRegOp, Value)> removed)
      : removed(removed) {}
  void notifyOperationReplaced(Operation *op, ValueRange values) override {
    auto reg = dyn_cast<seq::FirRegOp>(op);
    if (!reg)
      return;
    replaced.insert(op);
    // (The register remade, as a reset of 0 dropped: no removal.)
    if (values.size() == 1 && values[0].getDefiningOp<seq::FirRegOp>())
      return;
    removed(reg, values.size() == 1 ? values[0] : Value());
  }
  void notifyOperationErased(Operation *op) override {
    auto reg = dyn_cast<seq::FirRegOp>(op);
    if (!reg || replaced.erase(op))
      return;
    removed(reg, Value());
  }
};

/// `canonicalize`'s patterns: those of the dialects loaded and of the ops
/// registered (Canonicalizer::initialize), once per context.
const FrozenRewritePatternSet &canonicalPatterns(MLIRContext *context) {
  static std::mutex lock;
  static DenseMap<MLIRContext *, std::unique_ptr<FrozenRewritePatternSet>> sets;
  std::lock_guard<std::mutex> guard(lock);
  auto &set = sets[context];
  if (!set) {
    RewritePatternSet patterns(context);
    for (auto *dialect : context->getLoadedDialects())
      dialect->getCanonicalizationPatterns(patterns);
    for (RegisteredOperationName op : context->getRegisteredOperations())
      op.getCanonicalizationPatterns(patterns, context);
    set = std::make_unique<FrozenRewritePatternSet>(std::move(patterns));
  }
  return *set;
}

struct TrackRegisterBitsPass
    : public foldsim::impl::TrackRegisterBitsBase<TrackRegisterBitsPass> {
  using TrackRegisterBitsBase::TrackRegisterBitsBase;
  void runOnOperation() override;
  void start();
  void after();
  void canonicalize();
  void reparse();
  void end();
};

/// Which registers nothing live reads, in the design as this step leaves it
/// (foldsim-remove-dead-state's own rule, observers kept): a pass that then
/// removes one (another pass's canonicalization, as a register that only
/// feeds itself) removes it as dead state.
static void markUnread(ModuleOp top) {
  auto &all = tracks();
  for (auto &t : all)
    t.unread = false;
  for (auto module : top.getOps<hw::HWModuleOp>()) {
    llvm::DenseSet<Operation *> live;
    foldsim::deadStateLive(module, /*keepObservers=*/true, live);
    for (auto reg : module.getBodyBlock()->getOps<seq::FirRegOp>())
      if (!live.contains(reg))
        for (auto id : tagsOf(reg))
          if (id < int64_t(all.size()) && all[id].live)
            all[id].unread = true;
  }
}

void TrackRegisterBitsPass::start() {
  auto &all = tracks();
  all.clear();
  for (auto module : getOperation().getOps<hw::HWModuleOp>())
    module.walk([&](seq::FirRegOp reg) {
      int64_t width = hw::getBitWidth(reg.getType());
      if (width < 1)
        return;
      Track t;
      t.module = t.atModule = module.getModuleName().str();
      t.name = t.atName = reg.getNameAttr().getValue().str();
      t.width = width;
      t.reset = std::string(width, 'x');
      if (reg.getReset())
        if (auto c = constantOf(reg.getResetValue());
            c && c->getBitWidth() == width)
          for (int64_t i = 0; i < width; ++i)
            t.reset[width - 1 - i] = (*c)[i] ? '1' : '0';
      for (int64_t i = 0; i < width; ++i)
        t.bits.push_back(i);
      setTag(reg, all.size());
      all.push_back(std::move(t));
    });
}

/// seq-reg-const-prop leaves in a register's place, at its location, the
/// concatenation (low bits last) of constants and extracts of the narrowed
/// register (or one constant): which of the old bits each kept bit is.
static bool readNarrowing(Track &t, seq::FirRegOp narrow,
                          ArrayRef<Operation *> atTag) {
  int64_t width = t.bits.size();
  int64_t kept = narrow ? hw::getBitWidth(narrow.getType()) : 0;
  std::optional<std::pair<std::vector<int64_t>, std::map<int64_t, char>>> found;
  unsigned candidates = 0;
  for (auto *op : atTag) {
    if (op->getNumResults() != 1 || !op->getResult(0).getType().isInteger(width))
      continue;
    SmallVector<Value> parts;
    if (auto concat = dyn_cast<comb::ConcatOp>(op))
      parts.append(concat.getInputs().begin(), concat.getInputs().end());
    else if (isa<hw::ConstantOp>(op) && !narrow)
      parts.push_back(op->getResult(0));
    else
      continue;
    std::vector<int64_t> bits(kept, -1);
    std::map<int64_t, char> gone;
    int64_t at = 0; // (the old bit, from the low end)
    bool ok = true;
    for (auto part : llvm::reverse(parts)) {
      int64_t n = hw::getBitWidth(part.getType());
      if (auto c = constantOf(part)) {
        for (int64_t i = 0; i < n; ++i)
          gone[t.bits[at + i]] = (*c)[i] ? '1' : '0';
      } else {
        int64_t from = -1;
        if (narrow && part == narrow.getResult())
          from = 0;
        else if (auto e = part.getDefiningOp<comb::ExtractOp>();
                 e && narrow && e.getInput() == narrow.getResult())
          from = e.getLowBit();
        if (from < 0) {
          ok = false;
          break;
        }
        for (int64_t i = 0; i < n; ++i) {
          if (bits[from + i] != -1)
            ok = false;
          bits[from + i] = t.bits[at + i];
        }
      }
      at += n;
    }
    if (!ok || at != width || llvm::is_contained(bits, -1))
      continue;
    ++candidates;
    found = {std::move(bits), std::move(gone)};
  }
  if (candidates != 1)
    return false;
  t.bits = std::move(found->first);
  for (auto &[bit, v] : found->second)
    t.gone[bit] = v;
  return true;
}

void TrackRegisterBitsPass::after() {
  auto &all = tracks();
  // Each tag's registers now, and the ops a pass made at a tag's location.
  DenseMap<int64_t, SmallVector<std::pair<seq::FirRegOp, hw::HWModuleOp>, 1>>
      regs;
  DenseMap<int64_t, SmallVector<Operation *>> atTag;
  bool constProp = pass == "seq-reg-const-prop";
  for (auto module : getOperation().getOps<hw::HWModuleOp>())
    module.walk([&](Operation *op) {
      auto tags = tagsOf(op);
      if (auto reg = dyn_cast<seq::FirRegOp>(op)) {
        if (tags.size() > 1) {
          for (auto id : tags)
            markUnknown(all[id], "merged with another register by " + pass);
          return;
        }
        if (tags.size() == 1)
          regs[tags[0]].push_back({reg, module});
        return;
      }
      if (constProp)
        for (auto id : tags)
          atTag[id].push_back(op);
    });
  size_t count = all.size(), copies = 0;
  for (auto &[id, here] : regs)
    copies += here.size() - 1;
  all.reserve(count + copies); // (references into it stay good)
  for (size_t id = 0; id < count; ++id) {
    auto &t = all[id];
    auto it = regs.find(id);
    if (!t.live) {
      if (it != regs.end() && t.unknown.empty() && !t.merged)
        markUnknown(t, "a register removed came back after " + pass);
      continue;
    }
    if (it == regs.end()) {
      // Gone: what the pass does with a register it removes.
      if (pass == "foldsim-remove-dead-state" || pass == "symbol-dce") {
        // (symbol-dce: a module nothing instantiates, its registers no state
        // of the design.)
        removeAll(t, std::nullopt);
      } else if (pass == "foldsim-extract-models" ||
                 pass == "seq-retime-firmem-reads") {
        // (seq-retime-firmem-reads: a memory's read address register, now
        // the memory's own read; the snapshot has it from the memory.)
        // (Another instance's register is the class model's.)
        t.merged = true;
        t.live = false;
      } else if (constProp && readNarrowing(t, {}, atTag.lookup(id)))
        t.live = false;
      else if (t.unread)
        // (Nothing live read it before this pass: removed as dead state, as
        // foldsim-remove-dead-state would.)
        removeAll(t, std::nullopt);
      else
        markUnknown(t, "removed by " + pass);
      continue;
    }
    // Copies (a register moved into several models): each followed alone.
    auto &here = it->second;
    for (size_t k = 0; k < here.size(); ++k) {
      Track *u = &t;
      if (k) {
        all.push_back(all[id]);
        u = &all.back();
        setTag(here[k].first, all.size() - 1);
      }
      auto reg = here[k].first;
      u->atModule = here[k].second.getModuleName().str();
      u->atName = reg.getNameAttr().getValue().str();
      int64_t width = hw::getBitWidth(reg.getType());
      if (width == int64_t(u->bits.size()))
        continue; // (the same bits: a type of the same width is a bitcast)
      if (constProp && width < int64_t(u->bits.size()) &&
          readNarrowing(*u, reg, atTag.lookup(id)))
        continue;
      markUnknown(*u, "its width changed in " + pass);
    }
  }
}

void TrackRegisterBitsPass::canonicalize() {
  auto &all = tracks();
  auto removed = [&](seq::FirRegOp reg, Value value) {
    auto tags = tagsOf(reg);
    if (tags.size() != 1 || !all[tags[0]].live)
      return;
    auto &t = all[tags[0]];
    if (!value)
      return removeAll(t, std::nullopt);
    if (auto c = constantOf(value))
      return removeAll(t, c);
    markUnknown(t, "replaced by a value that is not a constant");
  };
  // (Erased with a value: notifyOperationReplaced said what; erased alone:
  // nothing read it.)
  if (failed(foldsim::canonicalizeTracked(getOperation(), removed)))
    return signalPassFailure();
}

void TrackRegisterBitsPass::end() {
  auto &all = tracks();
  llvm::json::Object models;
  for (auto module : getOperation().getOps<hw::HWModuleOp>()) {
    llvm::json::Object regs;
    module.walk([&](seq::FirRegOp reg) {
      auto tags = tagsOf(reg);
      if (tags.size() != 1)
        return;
      regs[reg.getNameAttr().getValue()] = tags[0];
      // (The run's output is the design's models: no tag left in it.)
      if (auto fused = dyn_cast<FusedLoc>(reg.getLoc()))
        if (fused.getLocations().size() == 1)
          reg->setLoc(fused.getLocations()[0]);
    });
    if (!regs.empty())
      models[module.getModuleName()] = std::move(regs);
  }
  llvm::json::Array tagged;
  for (auto &t : all) {
    llvm::json::Object gone;
    for (auto &[bit, v] : t.gone)
      gone[std::to_string(bit)] = std::string(1, v);
    llvm::json::Array bits;
    for (auto b : t.bits)
      bits.push_back(b);
    tagged.push_back(llvm::json::Object{
        {"module", t.module}, {"name", t.name}, {"width", t.width},
        {"reset", t.reset}, {"kept", std::move(bits)}, {"gone", std::move(gone)},
        {"unknown", t.unknown}, {"live", t.live}, {"merged", t.merged},
        {"at_module", t.atModule}, {"at_name", t.atName}});
  }
  std::error_code ec;
  llvm::raw_fd_ostream os(report, ec);
  if (ec) {
    getOperation().emitError("foldsim-track-register-bits: cannot write '")
        << report << "'";
    return signalPassFailure();
  }
  os << llvm::formatv("{0}",
                      llvm::json::Value(llvm::json::Object{
                          {"registers", std::move(models)},
                          {"tracks", std::move(tagged)}}))
     << "\n";
}

void TrackRegisterBitsPass::reparse() {
  // (With the locations: the tags are in them.)
  ModuleOp module = getOperation();
  std::string text;
  llvm::raw_string_ostream os(text);
  module.print(os, OpPrintingFlags().enableDebugInfo());
  os.flush();
  ParserConfig config(module.getContext());
  OwningOpRef<ModuleOp> again = parseSourceString<ModuleOp>(text, config);
  if (!again) {
    module.emitError("foldsim-track-register-bits: the design does not read "
                     "again as it is printed");
    return signalPassFailure();
  }
  Block *body = module.getBody();
  for (auto &op : *body)
    op.dropAllReferences();
  body->clear();
  body->getOperations().splice(body->end(), again->getBody()->getOperations());
}

void TrackRegisterBitsPass::runOnOperation() {
  if (step == "end")
    return end();
  if (step == "start")
    start();
  else if (step == "after")
    after();
  else if (step == "canonicalize")
    canonicalize();
  else if (step == "reparse")
    reparse();
  else {
    getOperation().emitError("foldsim-track-register-bits: step '")
        << step << "' is none of start, after, canonicalize, reparse, end";
    return signalPassFailure();
  }
  markUnread(getOperation());
}
} // namespace

/// The bits of an aggregate constant's fields (the first field, or array
/// element, in the high bits, as hw.array_create and hw.struct_create).
static std::optional<APInt> aggregateBits(Attribute attr, Type type) {
  if (auto i = dyn_cast<IntegerAttr>(attr))
    return i.getValue();
  auto fields = dyn_cast<ArrayAttr>(attr);
  if (!fields)
    return std::nullopt;
  SmallVector<Type> types;
  if (auto array = hw::type_dyn_cast<hw::ArrayType>(type))
    types.assign(array.getNumElements(), array.getElementType());
  else if (auto st = hw::type_dyn_cast<hw::StructType>(type))
    for (auto &e : st.getElements())
      types.push_back(e.type);
  else
    return std::nullopt;
  if (types.size() != fields.size())
    return std::nullopt;
  std::optional<APInt> out;
  for (auto [field, t] : llvm::zip(fields, types)) {
    auto bits = aggregateBits(field, t);
    if (!bits || int64_t(bits->getBitWidth()) != hw::getBitWidth(t))
      return std::nullopt;
    out = out ? out->concat(*bits) : *bits;
  }
  return out;
}

std::optional<APInt> foldsim::constantBits(Value value) {
  APInt c;
  if (matchPattern(value, m_ConstantInt(&c)))
    return c;
  if (auto cast = value.getDefiningOp<hw::BitcastOp>())
    return constantBits(cast.getInput());
  if (auto agg = value.getDefiningOp<hw::AggregateConstantOp>())
    return aggregateBits(agg.getFieldsAttr(), agg.getType());
  return std::nullopt;
}

LogicalResult foldsim::canonicalizeTracked(
    Operation *op, llvm::function_ref<void(seq::FirRegOp, Value)> removed) {
  Listener listener(removed);
  GreedyRewriteConfig config;
  // (`canonicalize`'s own defaults: mlir/Transforms/Passes.td.)
  config.setUseTopDownTraversal(true);
  config.setRegionSimplificationLevel(GreedySimplifyRegionLevel::Normal);
  config.setMaxIterations(10);
  config.setMaxNumRewrites(GreedyRewriteConfig::kNoLimit);
  config.setListener(&listener);
  // (Canonicalization is best-effort: not converging is no failure.)
  (void)applyPatternsGreedily(op, canonicalPatterns(op->getContext()), config);
  return success();
}
