//===- ProfileEvents.cpp - events of the RTL become observers ------------===//
//
// Part of the foldsim project, under the Apache License v2.0 with LLVM Exceptions.
// See https://llvm.org/LICENSE.txt for license information.
// SPDX-License-Identifier: Apache-2.0 WITH LLVM-exception
//
//===----------------------------------------------------------------------===//
//
// FOLDSIM_PROFILE, C1 (docs/profiling.md). Two passes, run by the
// driver only when events are asked for (--events / --profile):
//
// foldsim-profile-events-import, right after circt-verilog --ir-hw: every
// event of the RTL becomes a tap, an `hw.wire` with an inner symbol (so that
// flattening, canonicalisation and CSE keep it and name it by its instance
// path) and the `foldsim.event` dictionary {label, kind, origin, src, width}.
// The sources:
//  - a net or register with the SV attribute `foldsim_event = "label"` (and
//    optionally `foldsim_kind = "accumulate|identity|max|min|histogram:N"`),
//    which also covers the nets the driver adds for a tap file;
//  - `cover property (@(posedge clk) [disable iff (r)] e)` with a one-cycle
//    (boolean) property: the tap is `e & !r`;
//  - an immediate `cover (e)` in a process clocked on one posedge
//    (always_ff / always @(posedge clk)), or in always_comb: the tap is `e`
//    and the condition under which the process reaches the cover, sampled
//    once per target cycle.
// circt-verilog drops cover labels; with --mlir-print-debuginfo the cover's
// location starts at its label, which this pass reads from the source text.
// Shapes that cannot be counted exactly as one value per target cycle are
// refused by name (a sequence, a negedge, a process that is not one posedge,
// a loop). Covers are removed; a process left with nothing but control flow
// is removed with them.
//
// foldsim-profile-events, on the flat design (each tap now in a class module
// or the top, both clocked): each tap becomes the observer of its kind
// (foldsim/Observers.h), named by the tap's path, and is removed; the
// observers' metadata is appended to profile_events.json.
//
//===----------------------------------------------------------------------===//

#include "foldsim/Observers.h"
#include "foldsim/Passes.h"
#include "foldsim/TrackBits.h"
#include "circt/Conversion/ImportVerilog.h"
#include "circt/Conversion/MooreToCore.h"
#include "circt/Dialect/Comb/CombOps.h"
#include "circt/Dialect/Moore/MooreDialect.h"
#include "circt/Dialect/Moore/MooreOps.h"
#include "circt/Dialect/HW/HWOps.h"
#include "circt/Dialect/HW/InnerSymbolNamespace.h"
#include "circt/Dialect/LLHD/LLHDOps.h"
#include "circt/Dialect/LTL/LTLTypes.h"
#include "circt/Dialect/SV/SVAttributes.h"
#include "circt/Dialect/SV/SVDialect.h"
#include "circt/Dialect/Seq/SeqOps.h"
#include "circt/Dialect/Sim/SimOps.h"
#include "circt/Dialect/Verif/VerifOps.h"
#include "mlir/Dialect/ControlFlow/IR/ControlFlowOps.h"
#include "mlir/IR/Builders.h"
#include "mlir/IR/IRMapping.h"
#include "mlir/IR/Matchers.h"
#include "mlir/Pass/PassInstrumentation.h"
#include "mlir/Interfaces/SideEffectInterfaces.h"
#include "mlir/Pass/Pass.h"
#include "mlir/Pass/PassManager.h"
#include "llvm/ADT/DenseMap.h"
#include "llvm/ADT/StringExtras.h"
#include "llvm/ADT/StringMap.h"
#include "llvm/ADT/StringSet.h"
#include "llvm/Support/FormatVariadic.h"
#include "llvm/Support/JSON.h"
#include "llvm/Support/MemoryBuffer.h"
#include "llvm/Support/raw_ostream.h"
#include "llvm/Support/xxhash.h"
#include <map>
#include <type_traits>
#include <utility>
#include <mutex>

namespace foldsim {
#define GEN_PASS_DEF_PROFILECOVERS
#define GEN_PASS_DEF_MOORETOHW
#define GEN_PASS_DEF_PROFILEEVENTSIMPORT
#define GEN_PASS_DEF_PROFILEEVENTS
#define GEN_PASS_DEF_SIMCHECKS
#define GEN_PASS_DEF_SIMCHECKSCALLS
#include "foldsim/Passes.h.inc"
} // namespace foldsim

using namespace mlir;
using namespace circt;

/// foldsim-profile-covers{drop}, in every build: covers, asserts, assumes,
/// $display and the severity tasks erased in Moore IR, so the design folds as
/// it would without them (verification only: what they read is dead logic
/// the lowering and foldsim-remove-dead-state take away). C9: an $error's
/// message is a print (the branch to it is left empty); $fflush flushes only
/// what those prints wrote; a DPI call that returns nothing and is given text
/// ($sformatf's string, a format) prints through C, as $display does.
static void dropVerification(ModuleOp module) {
  SmallVector<Operation *> covers;
  auto isDpiPrint = [](Operation *op) {
    auto call = dyn_cast<moore::FuncDPICallOp>(op);
    return call && call->getNumResults() == 0 &&
           llvm::any_of(call.getInputs(), [](Value v) {
             return isa<moore::StringType, moore::FormatStringType>(v.getType());
           });
  };
  module.walk([&](Operation *op) {
    if (isa<moore::CoverOp, verif::ClockedCoverOp, verif::CoverOp, moore::AssertOp,
            moore::AssumeOp, verif::ClockedAssertOp, verif::ClockedAssumeOp,
            verif::AssertOp, verif::AssumeOp, moore::SeverityBIOp, moore::DisplayBIOp,
            moore::FDisplayBIOp, moore::FFlushBIOp>(op) || isDpiPrint(op))
      covers.push_back(op);
  });
  for (Operation *op : covers)
    op->erase();
}

// foldsim-moore-to-hw is in every build: the import in two steps (Moore IR,
// then circt-verilog's own lowering) with what the lowering loses recorded
// on the way (sv-ports: discovery's boundaries) is not profiling. Only its
// parts-report (C10, --snapshot) is FOLDSIM_PROFILE's.
namespace {

/// Whether the CIRCT Foldsim is built on has hw-dedup at the end of
/// populateLlhdToCorePipeline (LlhdToCorePipelineOptions::dedup); a CIRCT
/// without it builds Foldsim too, its import never deduplicating.
template <typename T, typename = void>
struct HasDedupOption : std::false_type {};
template <typename T>
struct HasDedupOption<T, std::void_t<decltype(std::declval<T &>().dedup)>>
    : std::true_type {};
static constexpr bool kImportDedups =
    HasDedupOption<LlhdToCorePipelineOptions>::value;

template <typename T>
static void setImportDedup(T &options, bool dedup) {
  if constexpr (HasDedupOption<T>::value)
    options.dedup = dedup;
}

/// foldsim-moore-to-hw: circt-verilog's own lowering after --ir-moore
/// (populateMooreToCorePipeline, populateLlhdToCorePipeline), so that
/// `--ir-moore`, a Moore pass, then this is `--ir-hw` with the pass between.
struct MooreToHWPass : public foldsim::impl::MooreToHWBase<MooreToHWPass> {
  using MooreToHWBase::MooreToHWBase;

  void build(OpPassManager &pm) const {
    ConvertMooreToCoreOptions mooreOptions;
    mooreOptions.preserveUnpackedPorts = preserveUnpackedPorts;
    populateMooreToCorePipeline(pm, mooreOptions);
    LlhdToCorePipelineOptions options;
    options.detectMemories = detectMemories;
    options.maxUnrollTripCount = maxUnrollTripCount;
    // (Off unless asked for: a class named by module would lose its name to
    // the module it merges into.)
    setImportDedup(options, dedup);
    populateLlhdToCorePipeline(pm, options);
  }
  void getDependentDialects(DialectRegistry &registry) const override {
    OpPassManager pm("builtin.module");
    build(pm);
    pm.getDependentDialects(registry);
  }
  void runOnOperation() override {
    if (dedup && !kImportDedups) {
      getOperation().emitError(
          "foldsim-moore-to-hw: dedup=true, but the CIRCT this foldsim-opt "
          "is built on has no hw-dedup in its import");
      return signalPassFailure();
    }
    if (svPorts)
      recordPorts();
    if (!partsReport.empty())
      return runNamingParts();
    OpPassManager pm("builtin.module");
    build(pm);
    if (failed(runPipeline(pm, getOperation())))
      signalPassFailure();
  }

  /// `sv-ports`: each module's ports as written (an interface's signals one
  /// port each, a struct port one port), before the lowering splits ports
  /// into fields or parts, as `foldsim.sv_ports` on the top module
  /// ({module: [names]}) for foldsim-discovery-stats.
  void recordPorts() {
    auto *ctx = &getContext();
    SmallVector<NamedAttribute> mods;
    for (auto mod : getOperation().getOps<moore::SVModuleOp>()) {
      SmallVector<Attribute> names;
      for (auto &port : mod.getModuleType().getPorts())
        names.push_back(port.name);
      mods.push_back(
          NamedAttribute(mod.getSymNameAttr(), ArrayAttr::get(ctx, names)));
    }
    getOperation()->setAttr("foldsim.sv_ports", DictionaryAttr::get(ctx, mods));
  }

  /// `parts-report` (C10): the same pipelines, run by a pass manager of their
  /// own that names, after each llhd-deseq, a register made of a part of a
  /// signal after the part. Nothing else differs: a name changes no pass.
  /// (FOLDSIM_PROFILE's.)
  void runNamingParts();
};

} // namespace

namespace {

// Shared by foldsim-profile-covers (FOLDSIM_PROFILE) and foldsim-sim-checks (every build).

struct Source {
  std::string file;
  unsigned line = 0, col = 0;
  std::string str() const {
    return file.empty() ? std::string("?")
                        : file + ":" + std::to_string(line) + ":" +
                              std::to_string(col);
  }
};

Source sourceOf(Location loc) {
  Source s;
  loc->walk([&](Location l) {
    if (auto f = dyn_cast<FileLineColRange>(l)) {
      s.file = f.getFilename().str();
      s.line = f.getStartLine();
      s.col = f.getStartColumn();
      return WalkResult::interrupt();
    }
    return WalkResult::advance();
  });
  return s;
}

/// The SV label of the statement at `s` (`label: cover ...`), or "";
/// `files` caches the sources read (\0: unreadable).
[[maybe_unused]] std::string sourceLabel(llvm::StringMap<std::string> &files, const Source &s) {
  if (s.file.empty())
    return "";
  auto it = files.find(s.file);
  if (it == files.end()) {
    auto buf = llvm::MemoryBuffer::getFile(s.file);
    it = files.try_emplace(s.file, buf ? (*buf)->getBuffer().str()
                                       : std::string(1, '\0')).first;
  }
  if (it->second == std::string(1, '\0'))
    return "";
  StringRef text = it->second;
  for (unsigned l = 1; l < s.line && !text.empty(); ++l)
    text = text.split('\n').second;
  StringRef line = text.split('\n').first;
  if (s.col == 0 || s.col > line.size())
    return "";
  StringRef rest = line.drop_front(s.col - 1);
  size_t n = 0;
  while (n < rest.size() && (isalnum(rest[n]) || rest[n] == '_'))
    ++n;
  StringRef ident = rest.take_front(n);
  StringRef after = rest.drop_front(n).ltrim();
  if (ident.empty() || isdigit(ident[0]) || !after.starts_with(":") ||
      after.starts_with("::"))
    return "";
  if (ident == "cover" || ident == "assert" || ident == "assume")
    return "";
  return ident.str();
}

/// A procedure clocked on one posedge (always_ff / always, its first op the
/// wait for it): its wait, or null.
moore::WaitEventOp clockedWait(moore::ProcedureOp proc) {
  auto kind = proc.getKind();
  if (kind != moore::ProcedureKind::AlwaysFF && kind != moore::ProcedureKind::Always)
    return {};
  Block &body = proc.getBody().front();
  auto wait = body.empty() ? nullptr : dyn_cast<moore::WaitEventOp>(body.front());
  SmallVector<moore::DetectEventOp> edges;
  if (wait)
    wait.walk([&](moore::DetectEventOp d) { edges.push_back(d); });
  if (!wait || edges.size() != 1 || edges[0].getEdge() != moore::Edge::PosEdge ||
      edges[0].getCondition())
    return {};
  return wait;
}

/// C9: the specifiers (`%05d`, `%m`, ...; not `%%`) of the format string
/// literal at `loc` (the import gives a format op the literal's range), in
/// order; none if the source cannot be read.
struct FormatSpecs {
  llvm::StringMap<std::string> files; // (\0: unreadable)
  llvm::StringMap<SmallVector<std::string>> specs;
  llvm::StringMap<unsigned> next;

  /// The next specifier of the literal at `loc` if it is one of `letters`
  /// (the op's conversion), or "" if unknown: no source range, a format from
  /// a macro, a location fused from two literals (an op shared by two
  /// prints), or a specifier that is not the op's.
  std::string take(Location loc, StringRef letters) {
    FileLineColRange r;
    unsigned ranges = 0;
    loc->walk([&](Location l) {
      if (auto f = dyn_cast<FileLineColRange>(l)) {
        if (!ranges++ || f != r)
          r = f;
        else
          --ranges;
      }
      return WalkResult::advance();
    });
    if (ranges != 1)
      return "";
    std::string key = (r.getFilename().str() + ":" + Twine(r.getStartLine()) + ":" +
                       Twine(r.getStartColumn()) + ":" + Twine(r.getEndLine()) + ":" +
                       Twine(r.getEndColumn()))
                          .str();
    auto it = specs.find(key);
    if (it == specs.end())
      it = specs.try_emplace(key, read(r)).first;
    unsigned &k = next[key];
    if (k >= it->second.size())
      return "";
    std::string spec = it->second[k++];
    return letters.contains(char(tolower(spec.back()))) ? spec : std::string();
  }

  SmallVector<std::string> read(FileLineColRange r) {
    SmallVector<std::string> out;
    std::string file = r.getFilename().str();
    auto f = files.find(file);
    if (f == files.end()) {
      auto buf = llvm::MemoryBuffer::getFile(file);
      f = files.try_emplace(file, buf ? (*buf)->getBuffer().str() : std::string(1, '\0')).first;
    }
    if (f->second == std::string(1, '\0'))
      return out;
    SmallVector<StringRef> lines;
    StringRef(f->second).split(lines, '\n');
    unsigned l0 = r.getStartLine(), l1 = r.getEndLine();
    if (l0 == 0 || l1 < l0 || l1 > lines.size())
      return out;
    std::string text;
    for (unsigned l = l0; l <= l1; ++l) {
      StringRef line = lines[l - 1];
      size_t from = l == l0 ? r.getStartColumn() - 1 : 0;
      size_t to = l == l1 ? std::min<size_t>(r.getEndColumn() - 1, line.size()) : line.size();
      if (from <= to)
        text += line.slice(from, to).str();
    }
    // One string literal, quotes included.
    if (text.size() < 2 || text.front() != '"' || text.back() != '"')
      return out;
    for (size_t i = 1; i + 1 < text.size(); ++i) {
      if (text[i] == '\\') {
        ++i;
        continue;
      }
      if (text[i] != '%')
        continue;
      if (text[i + 1] == '%') {
        ++i;
        continue;
      }
      size_t j = i + 1;
      while (j + 1 < text.size() && !isalpha(text[j]))
        ++j;
      out.push_back(text.substr(i, j - i + 1));
      i = j;
    }
    return out;
  }
};

/// How printPieces takes a message apart. The print records of
/// foldsim-profile-covers (a fold: target cycles, no time) refuse what they
/// cannot carry; foldsim-sim-checks (fsim: the host runs the simulation and
/// has its time) takes `$time` as the host's time and, `lenient`, leaves a
/// `?` for a piece it cannot carry (counted in `unsupported`) and pads a
/// decimal whose specifier it cannot read with spaces (Verilator's `%<n>d`).
struct PrintOptions {
  bool time = false;
  bool lenient = false;
  unsigned unsupported = 0;
};

/// C9 (c): a print's message, taken apart for the host: its pieces in order,
/// a literal or an argument's format (`args`: the values, in that order).
/// Returns why not, or "".
std::string printPieces(Value msg, llvm::json::Array &pieces, SmallVectorImpl<Value> &args,
                        FormatSpecs &specs, PrintOptions &opts) {
  Operation *op = msg.getDefiningOp();
  if (auto lit = dyn_cast_or_null<moore::FormatLiteralOp>(op)) {
    pieces.push_back(llvm::json::Object{{"lit", lit.getLiteral().str()}});
    return "";
  }
  if (auto cat = dyn_cast_or_null<moore::FormatConcatOp>(op)) {
    for (Value v : cat.getInputs())
      if (std::string why = printPieces(v, pieces, args, specs, opts); !why.empty())
        return why;
    return "";
  }
  // A constant string (`%s` of a literal or a localparam): its text.
  if (auto str = dyn_cast_or_null<moore::FormatStringOp>(op)) {
    if (auto conv = str->getOperand(0).getDefiningOp<moore::IntToStringOp>())
      if (auto cs = conv->getOperand(0).getDefiningOp<moore::ConstantStringOp>()) {
        pieces.push_back(llvm::json::Object{{"lit", cs.getValue().str()}});
        return "";
      }
  }
  auto timeIn = [](Value v) {
    // ($time, $realtime, ...: no target time in a fold; refused.)
    SmallVector<Value> work{v};
    DenseSet<Operation *> seen;
    while (!work.empty()) {
      Operation *d = work.pop_back_val().getDefiningOp();
      if (!d || !seen.insert(d).second)
        continue;
      if (d->getName().getStringRef().contains("time"))
        return true;
      for (Value o : d->getOperands())
        work.push_back(o);
    }
    return false;
  };
  if (auto h = dyn_cast_or_null<moore::FormatHierPathOp>(op)) {
    // %m: the instance's path, which the host knows (C9).
    // (A `-` here holds for the fields after it in Verilator, as anywhere.)
    pieces.push_back(llvm::json::Object{
        {"hier", true}, {"left", StringRef(specs.take(op->getLoc(), "m")).contains('-')}});
    return "";
  }
  if (auto i = dyn_cast_or_null<moore::FormatIntOp>(op)) {
    bool time = timeIn(i.getValue());
    if (time && !opts.time)
      return "an argument of $time (a fold has target cycles, no time)";
    // The import gives %05d and %5d alike (pad space, width 5); Verilator pads
    // a decimal with zeros when its specifier starts `%0`: read from the
    // format literal (the op's location), else refused.
    static const char *letters[] = {"d", "b", "o", "hx", "hx"};
    std::string spec = specs.take(op->getLoc(), letters[unsigned(i.getFormat())]);
    bool zero = i.getPadding() == moore::IntPadding::Zero;
    if (i.getFormat() == moore::IntFormat::Decimal) {
      auto w = i.getSpecifierWidth();
      if (!spec.empty())
        zero = spec.size() > 1 && spec[1] == '0';
      else if (w && *w >= 2 && !opts.lenient)
        return "a decimal with a width (%" + std::to_string(*w) +
               "d) whose specifier is not in one string literal: the import does not say whether it is "
               "zero padded (%0" + std::to_string(*w) + "d)";
    }
    static const char *radix[] = {"d", "b", "o", "h", "H"};
    llvm::json::Object piece{{"arg", int64_t(args.size())},
                             {"fmt", radix[unsigned(i.getFormat())]},
                             {"bits", int64_t(cast<moore::IntType>(i.getValue().getType()).getWidth())},
                             {"left", i.getAlignment() == moore::IntAlign::Left ||
                                          StringRef(spec).contains('-')},
                             {"zero", zero},
                             {"signed", bool(i.getIsSigned())}};
    if (auto w = i.getSpecifierWidth())
      piece["width"] = int64_t(*w);
    if (time) {
      // ($time: the host's, when the record fires; no argument.)
      piece.erase("arg");
      piece["time"] = true;
      pieces.push_back(std::move(piece));
      return "";
    }
    pieces.push_back(std::move(piece));
    args.push_back(i.getValue());
    return "";
  }
  if (auto c = dyn_cast_or_null<moore::FormatCharOp>(op)) {
    bool left = StringRef(specs.take(op->getLoc(), "c")).contains('-');
    if (timeIn(c->getOperand(0)))
      return "an argument of $time (a fold has target cycles, no time)";
    pieces.push_back(
        llvm::json::Object{{"arg", int64_t(args.size())}, {"fmt", "c"}, {"left", left}});
    args.push_back(c->getOperand(0));
    return "";
  }
  if (opts.lenient) {
    ++opts.unsupported;
    pieces.push_back(llvm::json::Object{{"lit", "?"}});
    return "";
  }
  return op ? "a format of '" + op->getName().getStringRef().str() +
                  "' (a real or a string: not in a print record)"
            : std::string("a format that is a block argument");
}

} // namespace


namespace {

/// foldsim-sim-checks (Moore IR, every build; fsim): Passes.td.
/// The value of a 2-state integer expression of constants (parameters, after
/// elaboration), or none: an op it does not know, an X or Z bit, a value read
/// from the design.
std::optional<APInt> constValue(Value v, unsigned depth = 0) {
  Operation *op = v.getDefiningOp();
  if (!op || depth > 64)
    return std::nullopt;
  unsigned width;
  if (auto it = dyn_cast<moore::IntType>(v.getType()))
    width = it.getWidth();
  else if (auto it = dyn_cast<IntegerType>(v.getType()))
    width = it.getWidth();
  else
    return std::nullopt;
  if (auto c = dyn_cast<moore::ConstantOp>(op)) {
    if (c.getValue().hasUnknown())
      return std::nullopt;
    return c.getValue().toAPInt(false);
  }
  if (auto c = dyn_cast<hw::ConstantOp>(op))
    return c.getValue();
  if (auto cond = dyn_cast<moore::ConditionalOp>(op)) {
    // (A constant condition: the value its region yields.)
    auto c = constValue(cond.getCondition(), depth + 1);
    if (!c)
      return std::nullopt;
    Region &r = c->isZero() ? cond.getFalseRegion() : cond.getTrueRegion();
    auto y = dyn_cast<moore::YieldOp>(r.front().getTerminator());
    if (!y || y->getNumOperands() != 1)
      return std::nullopt;
    return constValue(y->getOperand(0), depth + 1);
  }
  if (auto cmp = dyn_cast<moore::StringCmpOp>(op)) {
    // (Two constant strings: string parameters compared.)
    auto text = [](Value s) -> std::optional<std::string> {
      if (auto conv = s.getDefiningOp<moore::IntToStringOp>())
        if (auto cs = conv->getOperand(0).getDefiningOp<moore::ConstantStringOp>())
          return cs.getValue().str();
      return std::nullopt;
    };
    auto a = text(cmp.getLhs()), b = text(cmp.getRhs());
    if (!a || !b)
      return std::nullopt;
    int c = a->compare(*b);
    bool r = false;
    switch (cmp.getPredicate()) {
    case moore::StringCmpPredicate::eq: r = c == 0; break;
    case moore::StringCmpPredicate::ne: r = c != 0; break;
    case moore::StringCmpPredicate::lt: r = c < 0; break;
    case moore::StringCmpPredicate::le: r = c <= 0; break;
    case moore::StringCmpPredicate::gt: r = c > 0; break;
    case moore::StringCmpPredicate::ge: r = c >= 0; break;
    }
    return APInt(width, r ? 1 : 0);
  }
  SmallVector<APInt> in;
  for (Value o : op->getOperands()) {
    auto x = constValue(o, depth + 1);
    if (!x)
      return std::nullopt;
    in.push_back(*x);
  }
  auto bit = [&](bool b) { return APInt(width, b ? 1 : 0); };
  StringRef n = op->getName().getStringRef();
  if (!n.consume_front("moore."))
    return std::nullopt;
  if (in.size() == 1) {
    APInt a = in[0];
    if (n == "logic_to_int" || n == "int_to_logic" || n == "to_builtin_int" || n == "from_builtin_int" ||
        n == "conversion" || n == "trunc" || n == "zext")
      return a.zextOrTrunc(width);
    if (n == "sext")
      return a.sextOrTrunc(width);
    if (n == "not")
      return ~a;
    if (n == "neg")
      return -a;
    if (n == "bool_cast" || n == "reduce_or")
      return bit(!a.isZero());
    if (n == "reduce_and")
      return bit(a.isAllOnes());
    if (n == "reduce_xor")
      return bit(a.popcount() & 1);
    if (n == "builtin.clog2")
      return APInt(width, a.isZero() ? 0 : (a - 1).getActiveBits());
    if (auto e = dyn_cast<moore::ExtractOp>(op)) {
      unsigned lo = e.getLowBit();
      if (lo + width > a.getBitWidth())
        return std::nullopt;
      return a.extractBits(width, lo);
    }
    return std::nullopt;
  }
  if (n == "concat") {
    APInt r(width, 0);
    unsigned at = width;
    for (APInt &x : in) {
      at -= x.getBitWidth();
      r.insertBits(x, at);
    }
    return r;
  }
  if (in.size() != 2)
    return std::nullopt;
  APInt a = in[0], b = in[1];
  if (n == "eq" || n == "case_eq" || n == "wildcard_eq")
    return bit(a == b);
  if (n == "ne" || n == "case_ne" || n == "wildcard_ne")
    return bit(a != b);
  if (n == "ult") return bit(a.ult(b));
  if (n == "ule") return bit(a.ule(b));
  if (n == "ugt") return bit(a.ugt(b));
  if (n == "uge") return bit(a.uge(b));
  if (n == "slt") return bit(a.slt(b));
  if (n == "sle") return bit(a.sle(b));
  if (n == "sgt") return bit(a.sgt(b));
  if (n == "sge") return bit(a.sge(b));
  if (a.getBitWidth() != width)
    return std::nullopt;
  if (n == "and") return a & b;
  if (n == "or") return a | b;
  if (n == "xor") return a ^ b;
  if (n == "add") return a + b;
  if (n == "sub") return a - b;
  if (n == "mul") return a * b;
  // (A zero divisor gives X: not a constant.)
  if ((n == "divu" || n == "divs" || n == "modu" || n == "mods") && b.isZero())
    return std::nullopt;
  if (n == "divu") return a.udiv(b);
  if (n == "divs") return a.sdiv(b);
  if (n == "modu") return a.urem(b);
  if (n == "mods") return a.srem(b);
  if (n == "powu") {
    if (b.getActiveBits() > 32)
      return std::nullopt;
    APInt r(width, 1);
    for (uint64_t i = 0, e = b.getZExtValue(); i < e && !r.isZero(); ++i)
      r *= a;
    return r;
  }
  auto amount = [&]() { return b.getActiveBits() > 32 ? width : std::min<uint64_t>(b.getZExtValue(), width); };
  if (n == "shl") return a.shl(amount());
  if (n == "shr") return a.lshr(amount());
  if (n == "ashr") return a.ashr(amount());
  return std::nullopt;
}

/// The events an initial procedure reaches, in order, where its branches are
/// decided by constants (a parameter check); false if one is not.
bool initialEvents(moore::ProcedureOp proc, SmallVectorImpl<Operation *> &out) {
  Block *b = &proc.getBody().front();
  for (unsigned steps = 0; b && steps < 100000; ++steps) {
    for (Operation &op : *b)
      if (isa<moore::DisplayBIOp, moore::SeverityBIOp, moore::AssertOp, moore::AssumeOp>(op))
        out.push_back(&op);
    Operation *t = b->getTerminator();
    if (auto br = dyn_cast<cf::BranchOp>(t)) {
      if (br.getNumOperands())
        return false;
      b = br.getDest();
    } else if (auto br = dyn_cast<cf::CondBranchOp>(t)) {
      auto c = constValue(br.getCondition());
      if (!c || br.getNumOperands() != 1)
        return false;
      b = c->isZero() ? br.getFalseDest() : br.getTrueDest();
    } else {
      return isa<moore::ReturnOp, moore::UnreachableOp>(t);
    }
  }
  return false;
}

struct SimChecksPass : public foldsim::impl::SimChecksBase<SimChecksPass> {
  using SimChecksBase::SimChecksBase;

  void getDependentDialects(DialectRegistry &registry) const override {
    registry.insert<moore::MooreDialect>();
  }

  void runOnOperation() override {
    ModuleOp top = getOperation();
    llvm::json::Array records;
    std::map<std::string, int64_t> dropped;
    FormatSpecs specs;
    PrintOptions popts;
    popts.time = true;
    popts.lenient = true;
    // Each instance's path and module, the hierarchy in preorder (an initial
    // procedure runs once per instance).
    llvm::StringMap<SmallVector<std::pair<std::string, StringRef>>> children;
    llvm::StringSet<> instantiated;
    for (auto module : top.getOps<moore::SVModuleOp>())
      module.walk([&](moore::InstanceOp inst) {
        children[module.getSymName()].push_back({inst.getInstanceName().str(), inst.getModuleName()});
        instantiated.insert(inst.getModuleName());
      });
    std::vector<std::pair<std::string, StringRef>> preorder;
    std::function<void(const std::string &, StringRef, unsigned)> visit = [&](const std::string &path, StringRef m,
                                                                            unsigned depth) {
      preorder.push_back({path, m});
      if (depth < 256)
        for (auto &[name, child] : children[m])
          visit(path + "." + name, child, depth + 1);
    };
    for (auto module : top.getOps<moore::SVModuleOp>())
      if (!instantiated.contains(module.getSymName()))
        visit(module.getSymName().str(), module.getSymName(), 0);
    llvm::StringMap<std::vector<llvm::json::Object>> initialOf;
    llvm::json::Array initial;
    for (auto module : top.getOps<moore::SVModuleOp>()) {
      // Initial procedures: the events they reach, the branches decided by
      // constants (parameter checks), with their arguments' values, run at
      // the start (each instance's); one whose branches read the design is
      // not evaluated.
      SmallVector<moore::ProcedureOp> inits;
      module.walk([&](moore::ProcedureOp proc) {
        if (proc.getKind() == moore::ProcedureKind::Initial)
          inits.push_back(proc);
      });
      for (auto proc : inits) {
        SmallVector<Operation *> all, reached;
        proc.walk([&](Operation *op) {
          if (isa<moore::DisplayBIOp, moore::SeverityBIOp, moore::AssertOp, moore::AssumeOp>(op))
            all.push_back(op);
        });
        if (all.empty())
          continue;
        auto taskOf = [](Operation *op) -> std::string {
          if (isa<moore::DisplayBIOp>(op))
            return "display";
          if (auto sev = dyn_cast<moore::SeverityBIOp>(op))
            switch (sev.getSeverity()) {
            case moore::Severity::Info: return "info";
            case moore::Severity::Warning: return "warning";
            case moore::Severity::Error: return "error";
            case moore::Severity::Fatal: return "fatal";
            }
          return isa<moore::AssertOp>(op) ? "assert" : "assume";
        };
        if (!initialEvents(proc, reached)) {
          for (Operation *op : all) {
            ++dropped[taskOf(op) + " (initial, not decided by constants)"];
            op->erase();
          }
          continue;
        }
        for (Operation *op : reached) {
          std::string task = taskOf(op);
          Value msg;
          if (auto d = dyn_cast<moore::DisplayBIOp>(op))
            msg = d.getMessage();
          else if (auto sev = dyn_cast<moore::SeverityBIOp>(op))
            msg = sev.getMessage();
          else if (auto c = constValue(op->getOperand(0)); !c) {
            ++dropped[task + " (initial, not decided by constants)"];
            continue;
          } else if (!c->isZero()) {
            continue; // (holds)
          }
          llvm::json::Array pieces, widths, words;
          SmallVector<Value> args;
          if (msg) {
            if (std::string why = printPieces(msg, pieces, args, specs, popts); !why.empty()) {
              ++dropped[task + " (" + why + ")"];
              continue;
            }
          }
          bool known = true;
          for (Value a : args) {
            auto x = constValue(a);
            if (!x) {
              known = false;
              break;
            }
            widths.push_back(int64_t(x->getBitWidth()));
            for (unsigned lo = 0; lo < x->getBitWidth(); lo += 64)
              words.push_back(llvm::utohexstr(
                  x->extractBits(std::min(64u, x->getBitWidth() - lo), lo).getZExtValue()));
          }
          if (!known) {
            ++dropped[task + " (initial, an argument not a constant)"];
            continue;
          }
          Source src = sourceOf(op->getLoc());
          initialOf[module.getSymName()].push_back(llvm::json::Object{{"module", module.getSymName().str()},
                                               {"task", task},
                                               {"file", src.file},
                                               {"line", int64_t(src.line)},
                                               {"col", int64_t(src.col)},
                                               {"pieces", std::move(pieces)},
                                               {"widths", std::move(widths)},
                                               {"words", std::move(words)}});
        }
        for (Operation *op : all)
          op->erase();
      }
      SmallVector<std::pair<moore::ProcedureOp, Operation *>> found;
      module.walk([&](Operation *op) {
        bool event = isa<moore::DisplayBIOp, moore::SeverityBIOp>(op);
        if (auto a = dyn_cast<moore::AssertOp>(op))
          event = a.getDefer() == moore::DeferAssert::Immediate;
        if (auto a = dyn_cast<moore::AssumeOp>(op))
          event = a.getDefer() == moore::DeferAssert::Immediate;
        if (event)
          if (auto proc = op->getParentOfType<moore::ProcedureOp>())
            found.push_back({proc, op});
      });
      llvm::StringSet<> names;
      module.walk([&](moore::VariableOp v) {
        if (auto nm = v.getName())
          names.insert(*nm);
      });
      // Each event of a clocked procedure, in order: the procedure's records
      // (one group: one call, its records fired in the procedure's order).
      struct Event {
        Operation *op;
        std::string task, key;
        Value cond;
        Source src;
        llvm::json::Array pieces;
        SmallVector<Value> args;
      };
      llvm::MapVector<Operation *, std::vector<Event>> groups;
      for (auto [proc, op] : found) {
        Event e;
        e.op = op;
        Value msg;
        if (auto d = dyn_cast<moore::DisplayBIOp>(op)) {
          e.task = "display", msg = d.getMessage();
        } else if (auto sev = dyn_cast<moore::SeverityBIOp>(op)) {
          switch (sev.getSeverity()) {
          case moore::Severity::Info: e.task = "info"; break;
          case moore::Severity::Warning: e.task = "warning"; break;
          case moore::Severity::Error: e.task = "error"; break;
          case moore::Severity::Fatal: e.task = "fatal"; break;
          }
          msg = sev.getMessage();
        } else {
          e.task = isa<moore::AssertOp>(op) ? "assert" : "assume";
          e.cond = op->getOperand(0);
        }
        if (!clockedWait(proc)) {
          // (Once, or not on a clock: not a record. Erased as without fsim's
          // checks; a $fatal's $finish stays, as it does there.)
          auto kind = proc.getKind();
          std::string where = kind == moore::ProcedureKind::Final ? "final"
                              : kind == moore::ProcedureKind::AlwaysComb ||
                                        kind == moore::ProcedureKind::AlwaysLatch
                                  ? "combinational"
                                  : "not clocked on one posedge";
          ++dropped[e.task + " (" + where + ")"];
          op->erase();
          continue;
        }
        if (msg) {
          if (std::string why = printPieces(msg, e.pieces, e.args, specs, popts); !why.empty()) {
            // (lenient: only a shape no record carries)
            ++dropped[e.task + " (" + why + ")"];
            op->erase();
            continue;
          }
        }
        e.src = sourceOf(op->getLoc());
        // A record's identity: its source, task and arguments' widths, not
        // its text (a constant only the message reads must not tell two
        // modules the import's dedup merges apart).
        e.key = e.src.str() + "|" + e.task;
        for (Value v : e.args)
          e.key += "|" + std::to_string(cast<moore::IntType>(v.getType()).getWidth());
        groups[proc].push_back(std::move(e));
      }
      for (auto &[procOp, events] : groups) {
        auto proc = cast<moore::ProcedureOp>(procOp);
        auto wait = clockedWait(proc);
        std::string gkey;
        for (auto &e : events)
          gkey += e.key + ";";
        std::string base = llvm::formatv("{0:x-}", llvm::xxh3_64bits(gkey)).str();
        std::string group = base;
        for (unsigned k = 1; names.contains("fsim_chk_v_" + group + "_0"); ++k)
          group = base + "x" + std::to_string(k);
        llvm::json::Array recs;
        for (auto [i, e] : llvm::enumerate(events)) {
          Operation *op = e.op;
          std::string rec = group + "_" + std::to_string(i);
          Location loc = op->getLoc();
          OpBuilder mb(module.getContext());
          mb.setInsertionPointToStart(module.getBody());
          OpBuilder start(wait->getContext());
          start.setInsertionPointAfter(wait);
          OpBuilder at(op);
          auto variable = [&](const std::string &name, moore::IntType type, Value value) {
            Value zero = moore::ConstantOp::create(mb, loc, type, 0);
            auto var = moore::VariableOp::create(mb, loc, moore::RefType::get(type),
                                                 mb.getStringAttr(name), zero);
            names.insert(name);
            Value cleared = moore::ConstantOp::create(start, loc, type, 0);
            moore::NonBlockingAssignOp::create(start, loc, var, cleared);
            moore::NonBlockingAssignOp::create(at, loc, var, value);
          };
          if (e.cond) {
            auto type = cast<moore::IntType>(e.cond.getType());
            variable("fsim_chk_v_" + rec, type, moore::NotOp::create(at, loc, e.cond));
          } else {
            auto bit = moore::IntType::getInt(&getContext(), 1);
            variable("fsim_chk_v_" + rec, bit, moore::ConstantOp::create(at, loc, bit, APInt(1, 1)));
          }
          llvm::json::Array widths;
          for (auto [k, v] : llvm::enumerate(e.args)) {
            auto type = cast<moore::IntType>(v.getType());
            widths.push_back(int64_t(type.getWidth()));
            variable("fsim_chk_f_" + rec + "_" + std::to_string(k), type, v);
          }
          if (e.task == "fatal") {
            // ($fatal's own end: the host ends the run when the record fires,
            // as on an $error. The import ends the $fatal's block unreachable
            // after its $finish; a block entered from a branch continues where
            // the branch's other way does, so that the procedure lowers.)
            for (Operation *next = op->getNextNode(); next && !next->hasTrait<OpTrait::IsTerminator>();) {
              Operation *n = next->getNextNode();
              if (isa<moore::FinishMessageBIOp, moore::FinishBIOp>(next))
                next->erase();
              next = n;
            }
            Block *blk = op->getBlock();
            if (auto un = dyn_cast<moore::UnreachableOp>(blk->getTerminator()))
              if (Block *pred = blk->getSinglePredecessor())
                if (auto br = dyn_cast<cf::CondBranchOp>(pred->getTerminator())) {
                  bool onTrue = br.getTrueDest() == blk;
                  Block *other = onTrue ? br.getFalseDest() : br.getTrueDest();
                  ValueRange otherArgs = onTrue ? br.getFalseDestOperands() : br.getTrueDestOperands();
                  // (The branch's operands dominate its only successor's end too.)
                  if (other != blk) {
                    OpBuilder ub(un);
                    cf::BranchOp::create(ub, un.getLoc(), other, otherArgs);
                    un.erase();
                  }
                }
          }
          recs.push_back(llvm::json::Object{
              {"task", e.task},
              {"file", e.src.file},
              {"line", int64_t(e.src.line)},
              {"col", int64_t(e.src.col)},
              {"pieces", std::move(e.pieces)},
              {"widths", std::move(widths)}});
          op->erase();
        }
        records.push_back(llvm::json::Object{
            {"group", group}, {"module", module.getSymName().str()}, {"records", std::move(recs)}});
      }
    }
    // The initial records, per instance in the hierarchy's preorder.
    for (auto &[path, m] : preorder)
      if (auto it = initialOf.find(m); it != initialOf.end())
        for (auto &r : it->second) {
          llvm::json::Object copy = r;
          copy["scope"] = path;
          initial.push_back(std::move(copy));
        }
    // What fsim does not evaluate, erased as foldsim-profile-covers{drop}
    // erases it, by kind.
    SmallVector<Operation *> rest;
    top.walk([&](Operation *op) {
      if (isa<moore::CoverOp, verif::ClockedCoverOp, verif::CoverOp>(op))
        ++dropped["cover"], rest.push_back(op);
      else if (isa<moore::AssertOp, moore::AssumeOp, verif::ClockedAssertOp,
                   verif::ClockedAssumeOp, verif::AssertOp, verif::AssumeOp>(op))
        ++dropped["assertion (deferred, concurrent or outside a procedure)"], rest.push_back(op);
      else if (isa<moore::SeverityBIOp, moore::DisplayBIOp>(op))
        ++dropped["print (outside a procedure)"], rest.push_back(op);
      else if (isa<moore::FDisplayBIOp, moore::FFlushBIOp>(op))
        ++dropped["$fwrite / $fflush"], rest.push_back(op);
      else if (auto call = dyn_cast<moore::FuncDPICallOp>(op))
        if (call->getNumResults() == 0 &&
            llvm::any_of(call.getInputs(), [](Value v) {
              return isa<moore::StringType, moore::FormatStringType>(v.getType());
            }))
          ++dropped["DPI call given text"], rest.push_back(op);
    });
    for (Operation *op : rest)
      op->erase();
    if (!report.empty()) {
      llvm::json::Object drops;
      for (auto &[k, n] : dropped)
        drops[k] = n;
      std::error_code ec;
      llvm::raw_fd_ostream os(report, ec);
      if (ec) {
        top.emitError("foldsim-sim-checks: cannot write ") << report;
        return signalPassFailure();
      }
      os << llvm::formatv("{0:2}", llvm::json::Value(llvm::json::Object{
                                       {"groups", std::move(records)},
                                       {"initial", std::move(initial)},
                                       {"dropped", std::move(drops)},
                                       {"unsupported_pieces", int64_t(popts.unsupported)}}))
         << "\n";
    }
  }
};

/// foldsim-sim-checks-calls (every build; fsim): Passes.td.
struct SimChecksCallsPass
    : public foldsim::impl::SimChecksCallsBase<SimChecksCallsPass> {
  using SimChecksCallsBase::SimChecksCallsBase;

  void getDependentDialects(DialectRegistry &registry) const override {
    registry.insert<sim::SimDialect, comb::CombDialect, hw::HWDialect>();
  }

  void runOnOperation() override {
    ModuleOp top = getOperation();
    auto *ctx = &getContext();
    llvm::StringMap<sim::DPIFuncOp> funcs;
    OpBuilder tb(ctx);
    tb.setInsertionPointToStart(top.getBody());
    auto i64 = IntegerType::get(ctx, 64);
    for (auto module : top.getOps<hw::HWModuleOp>()) {
      // A group's records (its registers by record and argument), in order.
      struct Rec {
        seq::FirRegOp valid;
        std::map<unsigned, seq::FirRegOp> fields;
      };
      llvm::MapVector<StringRef, std::map<unsigned, Rec>> groups;
      SmallVector<seq::FirRegOp> all;
      module.walk([&](seq::FirRegOp reg) {
        StringRef n = reg.getName();
        bool valid = n.consume_front("fsim_chk_v_");
        if (!valid && !n.consume_front("fsim_chk_f_"))
          return;
        SmallVector<StringRef> parts;
        n.split(parts, '_');
        unsigned i, k = 0;
        if (parts.size() != (valid ? 2u : 3u) || parts[1].getAsInteger(10, i) ||
            (!valid && parts[2].getAsInteger(10, k)))
          return;
        all.push_back(reg);
        if (valid)
          groups[parts[0]][i].valid = reg;
        else
          groups[parts[0]][i].fields[k] = reg;
      });
      for (auto &[name, recs] : groups) {
        // The call's place: the first record's register; its clock.
        seq::FirRegOp first;
        for (auto &[i, rec] : recs)
          if (rec.valid) {
            first = rec.valid;
            break;
          }
        if (!first)
          continue; // (no record of the group ever fires)
        Location loc = first.getLoc();
        OpBuilder b(first);
        auto intOf = [&](Value v) -> Value {
          if (!v.getType().isInteger())
            v = hw::BitcastOp::create(b, loc, b.getIntegerType(hw::getBitWidth(v.getType())), v);
          return v;
        };
        auto words = [&](Value v, SmallVectorImpl<Value> &out) {
          v = intOf(v);
          unsigned w = hw::getBitWidth(v.getType());
          for (unsigned lsb = 0; lsb < w; lsb += 64) {
            unsigned n = std::min(64u, w - lsb);
            Value part = n == w ? v : Value(comb::ExtractOp::create(b, loc, v, lsb, n));
            if (n < 64)
              part = comb::ConcatOp::create(b, loc, hw::ConstantOp::create(b, loc, APInt(64 - n, 0)), part);
            out.push_back(part);
          }
        };
        // Each record: its fires word, then its arguments' words; the call is
        // made when any record fires.
        SmallVector<Value> args;
        Value any;
        unsigned nrec = recs.empty() ? 0 : recs.rbegin()->first + 1;
        for (unsigned i = 0; i < nrec; ++i) {
          auto it = recs.find(i);
          Value fires;
          if (it == recs.end() || !it->second.valid) {
            fires = hw::ConstantOp::create(b, loc, APInt(1, 0)); // (never fires)
          } else {
            auto reg = it->second.valid;
            if (reg.getClk() != first.getClk()) {
              reg.emitError("foldsim-sim-checks-calls: group ") << name << ": records on two clocks";
              return signalPassFailure();
            }
            fires = intOf(reg.getNext());
            if (reg.hasReset())
              fires = comb::MuxOp::create(b, loc, reg.getReset(), intOf(reg.getResetValue()), fires);
            any = any ? Value(comb::OrOp::create(b, loc, any, fires)) : fires;
          }
          words(fires, args);
          if (it == recs.end())
            continue;
          auto &fields = it->second.fields;
          unsigned nf = fields.empty() ? 0 : fields.rbegin()->first + 1;
          for (unsigned k = 0; k < nf; ++k) {
            auto f = fields.find(k);
            if (f == fields.end()) {
              first.emitError("foldsim-sim-checks-calls: record ") << name << "_" << i << ": argument " << k
                                                                     << " has no register";
              return signalPassFailure();
            }
            words(f->second.getNext(), args);
          }
        }
        std::string fname = ("fsim_chk_" + name).str();
        auto [fit, fresh] = funcs.try_emplace(fname);
        if (fresh) {
          SmallVector<StringAttr> argNames;
          SmallVector<Type> argTypes;
          SmallVector<sim::DPIDirection> dirs;
          for (unsigned k = 0; k < args.size(); ++k) {
            argNames.push_back(tb.getStringAttr("w" + std::to_string(k)));
            argTypes.push_back(i64);
            dirs.push_back(sim::DPIDirection::Input);
          }
          fit->second = sim::DPIFuncOp::create(tb, loc, tb.getStringAttr(fname), argNames, argTypes, dirs,
                                               ArrayAttr(), StringAttr());
        } else if (fit->second.getDpiFunctionType().getNumArguments() != args.size()) {
          first.emitError("foldsim-sim-checks-calls: group ") << name << ": two prototypes";
          return signalPassFailure();
        }
        sim::DPICallOp::create(b, loc, TypeRange{}, SymbolRefAttr::get(ctx, fname), first.getClk(), any, args);
      }
      for (auto reg : all)
        if (reg->use_empty())
          reg.erase();
    }
  }
};

} // namespace

#ifdef FOLDSIM_PROFILE

namespace {

/// The upper bounds of a `histogram:B1,B2,...` kind (increasing), or none.
std::optional<SmallVector<uint64_t>> histogramBounds(StringRef kind) {
  if (!kind.consume_front("histogram:"))
    return std::nullopt;
  SmallVector<uint64_t> bounds;
  SmallVector<StringRef> parts;
  kind.split(parts, ',');
  for (StringRef p : parts) {
    uint64_t v;
    if (p.trim().getAsInteger(10, v) || (!bounds.empty() && v <= bounds.back()))
      return std::nullopt;
    bounds.push_back(v);
  }
  return bounds;
}

/// A trace record's kinds (C6): `trace` (the record's valid, one bit; the
/// label is the record's name) and `field:<record>` (a field of it; the label
/// is the field's name). They become observer wires, not registers.
bool traceKind(StringRef kind) {
  if (kind == "trace")
    return true;
  return kind.consume_front("field:") && !kind.empty() &&
         llvm::all_of(kind, [](char c) { return isalnum(c) || c == '_'; });
}

/// Kinds of event a tap may carry (C1).
bool validKind(StringRef kind) {
  return kind == "accumulate" || kind == "identity" || kind == "max" ||
         kind == "min" || histogramBounds(kind).has_value() || traceKind(kind);
}

/// foldsim-profile-covers (Moore IR): an immediate cover in a procedure
/// clocked on one posedge becomes a counter of its own, `foldsim_cov_<label>
/// <= foldsim_cov_<label> + cond` where it was, which the lowering then makes
/// a register as any other of the procedure (a cover left there would keep
/// the whole procedure from being lowered).
struct ProfileCoversPass
    : public foldsim::impl::ProfileCoversBase<ProfileCoversPass> {
  using ProfileCoversBase::ProfileCoversBase;

  void getDependentDialects(DialectRegistry &registry) const override {
    registry.insert<moore::MooreDialect>();
  }

  void runOnOperation() override {
    if (width < 1 || width > 64) {
      getOperation().emitError("foldsim-profile-covers: width is 1 to 64");
      return signalPassFailure();
    }
    if (drop) {
      dropVerification(getOperation());
      return;
    }
    llvm::StringMap<std::string> files;
    bool failed = false;
    // C9 (c), `prints`: each $display / $write / $fwrite in a procedure
    // clocked on one posedge becomes a print record (a C6 trace record of
    // the module): `foldsim_prv_<r>`, set where the print is and cleared at
    // the procedure's start, and `foldsim_prf_<r>_<field>`, each argument
    // (`a<k>`; $fwrite's descriptor `fd`) likewise: their next values are the
    // print's condition and arguments in the target cycle, which
    // foldsim-profile-events makes the record's valid and fields. The message
    // (literals, and each argument's format) goes to `prints-report` for the
    // host, which formats the text (%m: the host's path of the instance).
    // Refused by name: a print elsewhere, a format of a real or a string, an
    // argument of $time, a decimal with a width whose specifier is not read,
    // a left-aligned field with another print after it in its procedure.
    llvm::json::Array printRecords;
    // (Records are numbered across the design: a module flattened into the
    // top's model keeps no name of its own there, so the record names the
    // print, C9.)
    unsigned n = 0;
    if (prints) {
      for (auto module : getOperation().getOps<moore::SVModuleOp>()) {
        SmallVector<std::pair<moore::ProcedureOp, Operation *>> found;
        module.walk([&](Operation *op) {
          if (isa<moore::DisplayBIOp, moore::FDisplayBIOp>(op))
            if (auto proc = op->getParentOfType<moore::ProcedureOp>())
              found.push_back({proc, op});
        });
        llvm::StringSet<> names;
        module.walk([&](moore::VariableOp v) {
          if (auto nm = v.getName())
            names.insert(*nm);
        });
        for (auto [k, found_] : llvm::enumerate(found)) {
          auto [proc, op] = found_;
          Source s = sourceOf(op->getLoc());
          std::string what = "print at " + s.str();
          auto wait = clockedWait(proc);
          if (!wait) {
            if (proc.getKind() == moore::ProcedureKind::Initial ||
                proc.getKind() == moore::ProcedureKind::Final)
              continue; // (Once, not a target cycle's: dropped below.)
            op->emitError("foldsim-profile-covers: ")
                << what << ": a print record is made in a procedure clocked on one posedge only";
            failed = true;
            continue;
          }
          auto fd = dyn_cast<moore::FDisplayBIOp>(op);
          Value msg = fd ? fd.getMessage() : cast<moore::DisplayBIOp>(op).getMessage();
          llvm::json::Array pieces;
          SmallVector<Value> args;
          FormatSpecs specs;
          PrintOptions popts;
          if (std::string why = printPieces(msg, pieces, args, specs, popts); !why.empty()) {
            op->emitError("foldsim-profile-covers: ") << what << ": " << why;
            failed = true;
            continue;
          }
          // Verilator keeps a `-` for the fields after it (the host's
          // formatter does, in one print), and joins a print with the next of
          // its procedure into one call, so the `-` reaches that print's
          // fields too, which one record cannot know: refused.
          bool left = llvm::any_of(pieces, [](const llvm::json::Value &p) {
            return p.getAsObject()->getBoolean("left").value_or(false);
          });
          if (left && llvm::any_of(llvm::drop_begin(found, k + 1),
                                   [&](auto &f) { return f.first == proc; })) {
            op->emitError("foldsim-profile-covers: ")
                << what << ": a left-aligned field (%-) with another print after it in the procedure: Verilator "
                           "joins the two and keeps the '-' for the later print's fields";
            failed = true;
            continue;
          }
          std::string record = "prt" + std::to_string(n++);
          while (names.contains("foldsim_prv_" + record))
            record = "prt" + std::to_string(n++);
          SmallVector<std::pair<std::string, Value>> fields;
          for (auto [k, v] : llvm::enumerate(args))
            fields.push_back({"a" + std::to_string(k), v});
          if (fd)
            fields.push_back({"fd", fd.getFd()});
          Location loc = op->getLoc();
          OpBuilder mb(module.getContext());
          mb.setInsertionPointToStart(module.getBody());
          OpBuilder start(wait->getContext());
          start.setInsertionPointAfter(wait);
          OpBuilder at(op);
          auto bit = moore::IntType::getInt(&getContext(), 1);
          auto variable = [&](const std::string &name, moore::UnpackedType type, Value value) {
            Value zero = moore::ConstantOp::create(mb, loc, cast<moore::IntType>(type), 0);
            auto var = moore::VariableOp::create(mb, loc, moore::RefType::get(type),
                                                 mb.getStringAttr(name), zero);
            names.insert(name);
            Value cleared = moore::ConstantOp::create(start, loc, cast<moore::IntType>(type), 0);
            moore::NonBlockingAssignOp::create(start, loc, var, cleared);
            moore::NonBlockingAssignOp::create(at, loc, var, value);
          };
          variable("foldsim_prv_" + record, bit,
                   moore::ConstantOp::create(at, loc, bit, APInt(1, 1)));
          llvm::json::Array names_;
          for (auto &[f, v] : fields) {
            variable("foldsim_prf_" + record + "_" + f, cast<moore::UnpackedType>(v.getType()), v);
            names_.push_back(f);
          }
          printRecords.push_back(llvm::json::Object{
              {"module", module.getSymName().str()},
              {"record", record},
              {"task", fd ? "fwrite" : "display"},
              {"src", s.str()},
              {"pieces", std::move(pieces)},
              {"fields", std::move(names_)}});
          op->erase();
        }
      }
      if (!printsReport.empty()) {
        std::error_code ec;
        llvm::raw_fd_ostream os(printsReport, ec);
        if (ec) {
          getOperation().emitError("foldsim-profile-covers: cannot write ") << printsReport;
          return signalPassFailure();
        }
        os << llvm::formatv("{0:2}", llvm::json::Value(std::move(printRecords))) << "\n";
      }
    }
    // C9: an $error or $fatal in a procedure is a failing assertion where it
    // is (`assert (c) else $error(...)` imports as a branch to the $error):
    // an immediate assert of false there, at the branch's location (the
    // assert statement, with its label), or the task's own. Until print
    // records, the other prints ($display, $info, $warning) are dropped.
    {
      SmallVector<Operation *> tasks;
      getOperation().walk([&](Operation *op) {
        if (isa<moore::SeverityBIOp, moore::DisplayBIOp, moore::FDisplayBIOp>(op) &&
            op->getParentOfType<moore::ProcedureOp>())
          tasks.push_back(op);
      });
      for (Operation *op : tasks) {
        auto sev = dyn_cast<moore::SeverityBIOp>(op);
        if (sev && (sev.getSeverity() == moore::Severity::Error ||
                    sev.getSeverity() == moore::Severity::Fatal)) {
          Location loc = op->getLoc();
          if (Block *pred = op->getBlock()->getSinglePredecessor())
            if (isa<cf::CondBranchOp>(pred->getTerminator()))
              loc = pred->getTerminator()->getLoc();
          OpBuilder b(op);
          Value f = moore::ConstantOp::create(
              b, loc, moore::IntType::get(&getContext(), 1, moore::Domain::FourValued), 0);
          moore::AssertOp::create(b, loc, moore::DeferAssert::Immediate, f, StringAttr());
          if (sev.getSeverity() == moore::Severity::Fatal) {
            // ($fatal's own end of the simulation: --profile-assert-stop.)
            for (Operation *next = op->getNextNode(); next && !next->hasTrait<OpTrait::IsTerminator>();) {
              Operation *n = next->getNextNode();
              if (isa<moore::FinishMessageBIOp, moore::FinishBIOp>(next))
                next->erase();
              next = n;
            }
          }
        }
        op->erase();
      }
    }
    for (auto module : getOperation().getOps<moore::SVModuleOp>()) {
      llvm::StringSet<> names;
      module.walk([&](moore::VariableOp v) {
        if (auto n = v.getName())
          names.insert(*n);
      });
      // Covers, and (C9) asserts and assumes: a counter of the cycles each
      // holds (a cover) or fails (an assert or assume) in.
      SmallVector<std::pair<moore::ProcedureOp, Operation *>> covers;
      module.walk([&](Operation *c) {
        if (isa<moore::CoverOp, moore::AssertOp, moore::AssumeOp>(c))
          if (auto proc = c->getParentOfType<moore::ProcedureOp>())
            covers.push_back({proc, c});
      });
      for (auto [proc, c] : covers) {
        StringRef what0 = isa<moore::CoverOp>(c) ? "cover" : isa<moore::AssertOp>(c) ? "assert" : "assume";
        Source s = sourceOf(c->getLoc());
        std::string label = sourceLabel(files, s);
        std::string what = label.empty() ? what0.str() + " at " + s.str()
                                         : what0.str() + " '" + label + "'";
        // The procedure: always_ff / always, its first op the wait for one
        // posedge. (always_comb's covers go on to foldsim-profile-events-
        // import; anything else is refused there.)
        auto kind = proc.getKind();
        if (kind != moore::ProcedureKind::AlwaysFF &&
            kind != moore::ProcedureKind::Always)
          continue;
        Block &body = proc.getBody().front();
        auto wait = body.empty() ? nullptr : dyn_cast<moore::WaitEventOp>(body.front());
        SmallVector<moore::DetectEventOp> edges;
        if (wait)
          wait.walk([&](moore::DetectEventOp d) { edges.push_back(d); });
        if (!wait || edges.size() != 1 ||
            edges[0].getEdge() != moore::Edge::PosEdge || edges[0].getCondition()) {
          c->emitError("foldsim-profile-covers: ")
              << what
              << ": counted in a procedure clocked on one posedge only "
                 "(@(posedge clk), no other event: an asynchronous reset's "
                 "process is refused)";
          failed = true;
          continue;
        }
        auto defer = cast<moore::DeferAssertAttr>(c->getAttr("defer")).getValue();
        Value cond = c->getOperand(0);
        if (defer != moore::DeferAssert::Immediate) {
          c->emitError("foldsim-profile-covers: ")
              << what << ": a deferred " << what0 << " is not counted";
          failed = true;
          continue;
        }
        // (`foldsim_cov_`: a cover's count; `foldsim_asr_` / `foldsim_asm_`:
        // an assert's / assume's failures, foldsim-profile-events.)
        std::string prefix = isa<moore::CoverOp>(c) ? "foldsim_cov_"
                             : isa<moore::AssertOp>(c) ? "foldsim_asr_" : "foldsim_asm_";
        std::string base = label.empty() ? "l" + std::to_string(s.line) : label;
        std::string name = prefix + base;
        for (unsigned n = 1; names.contains(name); ++n)
          name = prefix + base + "_" + std::to_string(n);
        names.insert(name);
        auto condType = cast<moore::IntType>(cond.getType());
        auto type = moore::IntType::get(&getContext(), width, condType.getDomain());
        OpBuilder mb(module.getContext());
        mb.setInsertionPointToStart(module.getBody());
        Location loc = c->getLoc();
        Value zero = moore::ConstantOp::create(mb, loc, type, 0);
        auto var = moore::VariableOp::create(
            mb, loc, moore::RefType::get(type), mb.getStringAttr(name), zero);
        OpBuilder b(c);
        if (!isa<moore::CoverOp>(c))
          cond = moore::NotOp::create(b, loc, cond);
        Value old = moore::ReadOp::create(b, loc, var);
        Value inc = width == 1 ? cond
                               : Value(moore::ZExtOp::create(b, loc, type, cond));
        Value next = moore::AddOp::create(b, loc, old, inc);
        moore::NonBlockingAssignOp::create(b, loc, var, next);
        c->erase();
      }
    }
    if (failed)
      signalPassFailure();
  }
};


/// A register Deseq made, as the import follows it: of which signal it is
/// (a part from lsb, or the whole), and, if a later pass of the import
/// removes it, its constant ('0'/'1' bits, the last one bit 0), unread ('d'),
/// or why that is not known.
struct ImportedRegister {
  std::string module, name, signal;
  int64_t lsb = 0, bits = 0, signalBits = 0;
  bool part = false, removed = false;
  std::string value, unknown;
};

constexpr llvm::StringLiteral kImportTag = "foldsim-import:";

static SmallVector<int64_t, 1> importTagsOf(Operation *op) {
  SmallVector<int64_t, 1> out;
  op->getLoc()->walk([&](Location loc) {
    if (auto fused = dyn_cast<FusedLoc>(loc))
      if (auto s = dyn_cast_or_null<StringAttr>(fused.getMetadata()))
        if (s.getValue().starts_with(kImportTag)) {
          int64_t id;
          if (!s.getValue().drop_front(kImportTag.size()).getAsInteger(10, id))
            out.push_back(id);
        }
    return WalkResult::advance();
  });
  return out;
}

/// The import's registers followed (foldsim-moore-to-hw{parts-report}).
/// After each llhd-deseq: a register it made whose drive is of a part of a
/// named signal (bits, elements or a field, at constant positions) is named
/// `<signal>__part<lsb>`; every register it made is tagged in its location.
/// After each later pass, a tagged register gone is accounted for: by a
/// canonicalize, the canonicalizer is run again on a copy of what it ran on
/// (taken before it) with a listener for what the register became, and the
/// copy must come out as the real one did; made a memory
/// (seq-reg-of-vec-to-mem): its name is the memory's; else not known.
struct FollowImportedRegisters : public PassInstrumentation {
  std::vector<ImportedRegister> &regs;
  std::mutex lock;
  DenseMap<Operation *, DenseSet<int64_t>> before;
  DenseMap<Operation *, std::pair<OwningOpRef<ModuleOp>, Operation *>> copies;
  explicit FollowImportedRegisters(std::vector<ImportedRegister> &regs)
      : regs(regs) {}

  /// The lsb of `ref` in the signal it is a part of (the signal's bits as an
  /// integer: array element 0 and a struct's last field in the low bits).
  static std::optional<int64_t> offsetIn(Value ref, llhd::SignalOp &root) {
    int64_t at = 0;
    auto constant = [](Value v) -> std::optional<int64_t> {
      APInt c;
      if (matchPattern(v, m_ConstantInt(&c)))
        return c.getZExtValue();
      return std::nullopt;
    };
    while (auto *op = ref.getDefiningOp()) {
      if (auto sig = dyn_cast<llhd::SignalOp>(op)) {
        root = sig;
        return at;
      }
      if (auto e = dyn_cast<llhd::SigExtractOp>(op)) {
        auto lsb = constant(e.getLowBit());
        if (!lsb)
          return std::nullopt;
        at += *lsb;
        ref = e.getInput();
      } else if (auto g = dyn_cast<llhd::SigArrayGetOp>(op)) {
        auto index = constant(g.getIndex());
        auto type = hw::type_cast<hw::ArrayType>(
            cast<llhd::RefType>(g.getInput().getType()).getNestedType());
        if (!index || *index >= int64_t(type.getNumElements()))
          return std::nullopt;
        at += *index * hw::getBitWidth(type.getElementType());
        ref = g.getInput();
      } else if (auto s = dyn_cast<llhd::SigArraySliceOp>(op)) {
        auto index = constant(s.getLowIndex());
        auto type = hw::type_cast<hw::ArrayType>(
            cast<llhd::RefType>(s.getInput().getType()).getNestedType());
        if (!index)
          return std::nullopt;
        at += *index * hw::getBitWidth(type.getElementType());
        ref = s.getInput();
      } else if (auto f = dyn_cast<llhd::SigStructExtractOp>(op)) {
        auto type = hw::type_dyn_cast<hw::StructType>(
            cast<llhd::RefType>(f.getInput().getType()).getNestedType());
        if (!type)
          return std::nullopt; // (a union's fields share their bits)
        auto index = type.getFieldIndex(f.getFieldAttr());
        if (!index)
          return std::nullopt;
        auto elements = type.getElements();
        for (unsigned i = *index + 1; i < elements.size(); ++i)
          at += hw::getBitWidth(elements[i].type);
        ref = f.getInput();
      } else {
        return std::nullopt;
      }
    }
    return std::nullopt;
  }

  /// The tags of the registers in `op`.
  static DenseSet<int64_t> tagsIn(Operation *op) {
    DenseSet<int64_t> out;
    op->walk([&](seq::FirRegOp reg) {
      for (auto id : importTagsOf(reg))
        out.insert(id);
    });
    return out;
  }

  static std::string text(Operation *op) {
    std::string s;
    llvm::raw_string_ostream os(s);
    // (The copy alone does not verify: what it instantiates is not beside
    // it. Both printed as they are.)
    op->print(os, OpPrintingFlags().assumeVerified());
    return s;
  }

  void afterDeseq(hw::HWModuleOp module) {
    llvm::StringSet<> names;
    module.walk([&](Operation *o) {
      if (auto n = o->getAttrOfType<StringAttr>("name"))
        names.insert(n.getValue());
    });
    std::vector<std::pair<seq::FirRegOp, ImportedRegister>> found;
    module.walk([&](seq::FirRegOp reg) {
      if (!importTagsOf(reg).empty())
        return;
      ImportedRegister r;
      r.module = module.getModuleName().str();
      r.name = reg.getNameAttr().getValue().str();
      r.bits = hw::getBitWidth(reg.getType());
      for (auto *user : reg->getUsers()) {
        // (Deseq drives the signal with the register: llhd.drv, or
        // llhd.assign once the drive is out of the process.)
        Value signal;
        if (auto drive = dyn_cast<llhd::DriveOp>(user);
            drive && drive.getValue() == reg.getResult())
          signal = drive.getSignal();
        if (auto assign = dyn_cast<llhd::AssignOp>(user);
            assign && assign.getValue() == reg.getResult() &&
            !assign.getEnable())
          signal = assign.getSignal();
        if (!signal)
          continue;
        llhd::SignalOp root;
        auto lsb = offsetIn(signal, root);
        if (!lsb || !root || !root.getNameAttr() ||
            root.getNameAttr().getValue().empty() ||
            reg.getNameAttr().getValue() != root.getNameAttr().getValue())
          break;
        r.signal = root.getNameAttr().getValue().str();
        r.signalBits = hw::getBitWidth(
            cast<llhd::RefType>(root.getResult().getType()).getNestedType());
        if (root.getResult() == signal)
          break;
        std::string name = (r.signal + "__part" + Twine(*lsb)).str();
        for (unsigned k = 1; names.contains(name); ++k)
          name = (r.signal + "__part" + Twine(*lsb) + "_" + Twine(k)).str();
        names.insert(name);
        reg.setNameAttr(StringAttr::get(reg.getContext(), name));
        r.name = name;
        r.lsb = *lsb;
        r.part = true;
        break;
      }
      found.push_back({reg, std::move(r)});
    });
    std::lock_guard<std::mutex> guard(lock);
    for (auto &[reg, r] : found) {
      auto *ctx = reg.getContext();
      reg->setLoc(FusedLoc::get(
          ctx, {reg.getLoc()},
          StringAttr::get(ctx, (kImportTag + Twine(regs.size())).str())));
      regs.push_back(std::move(r));
    }
  }

  // (A pass manager of nested passes, which have no argument, brackets
  // them: they account for what they remove.)
  void runBeforePass(Pass *pass, Operation *op) override {
    if (pass->getArgument().empty())
      return;
    auto tags = tagsIn(op);
    std::lock_guard<std::mutex> guard(lock);
    before[op] = std::move(tags);
    if (pass->getArgument() == "canonicalize" && !before[op].empty()) {
      // (A copy of what the canonicalizer runs on, in a module of its own.)
      OpBuilder b(op->getContext());
      OwningOpRef<ModuleOp> holder = ModuleOp::create(op->getLoc());
      Operation *copy = isa<ModuleOp>(op) ? nullptr : op->clone();
      if (copy)
        holder->getBody()->push_back(copy);
      else
        holder = cast<ModuleOp>(op->clone());
      copies[op] = {std::move(holder), copy};
    }
  }

  void runAfterPass(Pass *pass, Operation *op) override {
    if (pass->getArgument() == "llhd-deseq")
      if (auto module = dyn_cast<hw::HWModuleOp>(op))
        afterDeseq(module);
    if (pass->getArgument().empty())
      return;
    DenseSet<int64_t> was, now = tagsIn(op);
    std::pair<OwningOpRef<ModuleOp>, Operation *> copy;
    {
      std::lock_guard<std::mutex> guard(lock);
      was = std::move(before[op]);
      before.erase(op);
      auto it = copies.find(op);
      if (it != copies.end()) {
        copy = std::move(it->second);
        copies.erase(it);
      }
    }
    SmallVector<int64_t> gone;
    for (auto id : was)
      if (!now.contains(id))
        gone.push_back(id);
    if (gone.empty())
      return;
    StringRef name = pass->getArgument();
    std::map<int64_t, std::pair<std::string, std::string>> what; // value, why
    if (name == "canonicalize" && copy.first) {
      Operation *ran = copy.second ? copy.second : copy.first->getOperation();
      (void)foldsim::canonicalizeTracked(ran, [&](seq::FirRegOp reg, Value v) {
        for (auto id : importTagsOf(reg)) {
          if (!v) {
            what[id] = {"d", ""};
          } else if (auto c = foldsim::constantBits(v)) {
            std::string bits(c->getBitWidth(), '0');
            for (unsigned i = 0; i < c->getBitWidth(); ++i)
              bits[c->getBitWidth() - 1 - i] = (*c)[i] ? '1' : '0';
            what[id] = {bits, ""};
          } else {
            what[id] = {"", "replaced by a value that is not a constant"};
          }
        }
      });
      if (text(ran) != text(op))
        what.clear(); // (not the run it was: nothing of it is used)
    }
    std::lock_guard<std::mutex> guard(lock);
    for (auto id : gone) {
      auto &r = regs[id];
      if (name == "seq-reg-of-vec-to-mem" || r.removed)
        continue; // (a memory now, of its name)
      r.removed = true;
      auto it = what.find(id);
      if (it == what.end())
        r.unknown = ("removed by " + name + " in the import").str();
      else if (!it->second.second.empty())
        r.unknown = it->second.second;
      else if (it->second.first != "d" &&
               int64_t(it->second.first.size()) != r.bits)
        r.unknown = "replaced by a constant of another width";
      else
        r.value = it->second.first;
    }
  }
};

void MooreToHWPass::runNamingParts() {
  std::vector<ImportedRegister> regs;
  PassManager pm(&getContext(), "builtin.module");
  build(pm);
  pm.addInstrumentation(std::make_unique<FollowImportedRegisters>(regs));
  if (failed(pm.run(getOperation())))
    return signalPassFailure();
  // The parts left, by module; the registers removed (unread ones aside).
  llvm::json::Object all, removed;
  DenseSet<int64_t> left;
  getOperation().walk([&](seq::FirRegOp reg) {
    auto tags = importTagsOf(reg);
    for (auto id : tags)
      left.insert(id);
    if (auto fused = dyn_cast<FusedLoc>(reg.getLoc()))
      if (fused.getLocations().size() == 1 && tags.size() == 1)
        reg->setLoc(fused.getLocations()[0]);
  });
  for (auto [id, r] : llvm::enumerate(regs)) {
    auto describe = [&]() {
      return llvm::json::Object{{"signal", r.signal.empty() ? r.name : r.signal},
                                {"lsb", r.lsb},
                                {"bits", r.bits},
                                {"signal_bits", r.signalBits ? r.signalBits : r.bits},
                                {"part", r.part}};
    };
    if (r.removed) {
      if (r.unknown.empty() && r.value == "d")
        continue;
      auto o = describe();
      if (!r.unknown.empty())
        o["unknown"] = r.unknown;
      else
        o["value"] = r.value;
      if (!removed.getObject(r.module))
        removed[r.module] = llvm::json::Object();
      (*removed.getObject(r.module))[r.name] = std::move(o);
    } else if (r.part && left.contains(id)) {
      if (!all.getObject(r.module))
        all[r.module] = llvm::json::Object();
      (*all.getObject(r.module))[r.name] = describe();
    }
  }
  all["#removed"] = std::move(removed);
  std::error_code ec;
  llvm::raw_fd_ostream os(partsReport, ec);
  if (ec) {
    getOperation().emitError("foldsim-moore-to-hw: cannot write '")
        << partsReport << "'";
    return signalPassFailure();
  }
  os << llvm::formatv("{0}", llvm::json::Value(std::move(all))) << "\n";
}

struct ProfileEventsImportPass
    : public foldsim::impl::ProfileEventsImportBase<ProfileEventsImportPass> {
  using ProfileEventsImportBase::ProfileEventsImportBase;
  void runOnOperation() override;

  llvm::StringMap<std::string> files; // (\0: unreadable)
  llvm::json::Array records;
  bool failed_ = false;

  std::string labelAt(const Source &s) { return sourceLabel(files, s); }

  void refuse(Operation *op, const Twine &what) {
    op->emitError("foldsim-profile-events-import: ") << what;
    failed_ = true;
  }
};

/// One module's taps.
struct ModuleEvents {
  ProfileEventsImportPass &pass;
  hw::HWModuleOp module;
  hw::InnerSymbolNamespace ns;
  llvm::StringMap<unsigned> labels;

  ModuleEvents(ProfileEventsImportPass &pass, hw::HWModuleOp module)
      : pass(pass), module(module), ns(module) {}

  /// A label unique in the module; a trace record's field (kind
  /// `field:<record>`) only in its record: its observer is
  /// foldsim_obs_trf__<record>_<field>, and the decoded trace and the RTL's
  /// net (foldsim_trc_<record>_<field>) name it as the tap file or attribute
  /// does, whatever other records of the module call their fields.
  std::string uniqueLabel(StringRef label, StringRef kind = "") {
    std::string scope = kind.starts_with("field:") ? (kind + "/").str() : "";
    std::string l = label.str();
    for (unsigned n = 1; labels.count(scope + l); ++n)
      l = (label + "_" + Twine(n)).str();
    labels[scope + l] = 1;
    return l;
  }

  /// A tap of `value` placed after `after` (or at the end of the body).
  void tap(OpBuilder &b, Location loc, Value value, StringRef label,
           StringRef kind, StringRef origin, unsigned width = 0,
           ArrayRef<std::pair<std::string, std::string>> extra = {}) {
    auto *ctx = b.getContext();
    std::string l = uniqueLabel(label, kind);
    std::string id = "foldsim_ev_" +
                     (kind.starts_with("field:") ? (kind.substr(6) + "_").str() : "") + l;
    for (char &ch : id)
      if (!isalnum(ch) && ch != '_')
        ch = '_';
    auto sym = hw::InnerSymAttr::get(StringAttr::get(ctx, ns.newName(id)));
    auto wire = hw::WireOp::create(b, loc, value, StringAttr::get(ctx, id), sym);
    Source s = sourceOf(loc);
    NamedAttrList d;
    d.append("label", StringAttr::get(ctx, l));
    d.append("kind", StringAttr::get(ctx, kind));
    d.append("origin", StringAttr::get(ctx, origin));
    d.append("src", StringAttr::get(ctx, s.str()));
    if (width)
      d.append("width", IntegerAttr::get(IntegerType::get(ctx, 32), width));
    for (auto &[k, v] : extra)
      d.append(k, StringAttr::get(ctx, v));
    wire->setAttr("foldsim.event", d.getDictionary(ctx));
    pass.records.push_back(llvm::json::Object{
        {"module", module.getModuleName().str()},
        {"label", l},
        {"kind", kind.str()},
        {"origin", origin.str()},
        {"width", hw::getBitWidth(value.getType())},
        {"sym", sym.getSymName().getValue().str()},
        {"src", s.str()}});
  }

  void attributes();
  void clockedCovers();
  void processCovers();
  /// The clock a cover counts on: `seq.from_clock` of a !seq.clock (the
  /// target clock: FoldSim steps one clock); refused otherwise.
  bool isTargetClock(Value clock) {
    auto from = clock.getDefiningOp<seq::FromClockOp>();
    return from != nullptr;
  }
};

void ModuleEvents::attributes() {
  auto *ctx = module.getContext();
  SmallVector<Operation *> ops;
  module.walk([&](Operation *op) {
    if (isa<hw::WireOp, seq::FirRegOp, seq::CompRegOp>(op) &&
        op->hasAttr("sv.attributes"))
      ops.push_back(op);
  });
  for (Operation *op : ops) {
    auto attrs = op->getAttrOfType<ArrayAttr>("sv.attributes");
    std::string label, kind = "accumulate", origin = "attribute";
    unsigned width = 0;
    SmallVector<std::pair<std::string, std::string>> extra;
    bool any = false;
    // C7: a trigger's condition (`foldsim_trigger` with `foldsim_role`), or
    // the trigger an event counts under (`foldsim_trigger` alone).
    std::string trigger, role, cycles, scope;
    SmallVector<Attribute> keep;
    for (Attribute a : attrs) {
      auto sva = dyn_cast<sv::SVAttributeAttr>(a);
      if (!sva || !sva.getName().getValue().starts_with("foldsim_")) {
        keep.push_back(a);
        continue;
      }
      StringRef name = sva.getName().getValue();
      StringRef value = sva.getExpression() ? sva.getExpression().getValue()
                                            : StringRef();
      value = value.trim();
      if (value.size() >= 2 && value.front() == '"' && value.back() == '"')
        value = value.drop_front().drop_back();
      if (name == "foldsim_event") {
        any = true;
        label = value.str();
      } else if (name == "foldsim_kind") {
        kind = value.str();
      } else if (name == "foldsim_width") {
        if (value.getAsInteger(10, width) || width < 1 || width > 64) {
          pass.refuse(op, "foldsim_width \"" + value + "\": not 1 to 64");
          width = 0;
        }
      } else if (name == "foldsim_origin") {
        // (Set by the driver on the nets of a tap file.)
        origin = value.str();
      } else if (name == "foldsim_desc" || name == "foldsim_instances") {
        extra.push_back({name.drop_front(8).str(), value.str()});
      } else if (name == "foldsim_trigger") {
        trigger = value.str();
      } else if (name == "foldsim_role") {
        role = value.str();
      } else if (name == "foldsim_scope") {
        scope = value.str();
      } else if (name == "foldsim_cycles") {
        cycles = value.str();
      } else {
        keep.push_back(a);
      }
    }
    auto ident = [](StringRef l) {
      return !l.empty() && !isdigit(l[0]) &&
             llvm::all_of(l, [](char c) { return isalnum(c) || c == '_'; });
    };
    if (!trigger.empty() && !ident(trigger)) {
      pass.refuse(op, "foldsim_trigger \"" + trigger + "\": not an identifier");
      continue;
    }
    if (!role.empty()) {
      // A trigger's condition: a tap of kind `trigger:<role>`.
      if (any || trigger.empty() ||
          (role != "start" && role != "stop" && role != "cycles")) {
        pass.refuse(op, "foldsim_role \"" + role +
                            "\": start, stop or cycles, of a foldsim_trigger, on "
                            "a net that is no event");
        continue;
      }
      if (role == "cycles") {
        auto [from, to] = StringRef(cycles).split(':');
        uint64_t a, z;
        // (`host`: a window the host sets while the target runs, C7 v2a.)
        if (cycles != "host" &&
            (from.getAsInteger(10, a) || to.getAsInteger(10, z) || a >= z)) {
          pass.refuse(op, "trigger '" + trigger + "': foldsim_cycles \"" +
                              cycles + "\" is not A:B with A < B, nor host");
          continue;
        }
        extra.push_back({"cycles", cycles});
      }
      if (!scope.empty()) {
        // C7 v2b: a trigger whose conditions are ORed over every instance.
        if (scope != "global" && scope != "instance") {
          pass.refuse(op, "trigger '" + trigger + "': foldsim_scope \"" + scope +
                              "\" is not global or instance");
          continue;
        }
        if (scope == "global" && role == "cycles") {
          pass.refuse(op, "trigger '" + trigger +
                              "': a window of cycles is the same in every instance (no "
                              "foldsim_scope)");
          continue;
        }
        if (scope == "global")
          extra.push_back({"scope", "global"});
      }
      if (keep.empty())
        op->removeAttr("sv.attributes");
      else
        op->setAttr("sv.attributes", ArrayAttr::get(ctx, keep));
      OpBuilder b(op->getContext());
      b.setInsertionPointAfter(op);
      Value v = op->getResult(0);
      if (hw::getBitWidth(v.getType()) != 1) {
        // (A condition is its value's OR.)
        Value z = hw::ConstantOp::create(
            b, op->getLoc(), APInt::getZero(hw::getBitWidth(v.getType())));
        if (!isa<IntegerType>(v.getType()))
          v = hw::BitcastOp::create(
              b, op->getLoc(), b.getIntegerType(hw::getBitWidth(v.getType())), v);
        v = comb::ICmpOp::create(b, op->getLoc(), comb::ICmpPredicate::ne, v, z);
      }
      // (A generate scope's trigger is the scope's, as its events are.)
      std::string tlabel = trigger + "__" + role;
      if (auto name = op->getAttrOfType<StringAttr>("name")) {
        auto [scope, leaf] = name.getValue().rsplit('.');
        if (!leaf.empty())
          tlabel = (scope + "." + tlabel).str();
      }
      tap(b, op->getLoc(), v, tlabel, "trigger:" + role,
          origin, 0, extra);
      continue;
    }
    if (!any)
      continue;
    if (!trigger.empty())
      extra.push_back({"trigger", trigger});
    if (label.empty() || isdigit(label[0]) ||
        !llvm::all_of(label, [](char c) { return isalnum(c) || c == '_'; })) {
      pass.refuse(op, "foldsim_event label \"" + label +
                          "\": not an identifier");
      continue;
    }
    if (!validKind(kind)) {
      pass.refuse(op, "event '" + label + "': kind '" + kind +
                          "' is not accumulate, identity, max, min or "
                          "histogram:B1,B2,... (increasing upper bounds)");
      continue;
    }
    // A net of a generate scope (`g_0.e`): the event is the scope's
    // (`g_0.label`), one per scope.
    if (auto name = op->getAttrOfType<StringAttr>("name")) {
      auto [scope, leaf] = name.getValue().rsplit('.');
      if (!leaf.empty())
        label = (scope + "." + label).str();
    }
    if (keep.empty())
      op->removeAttr("sv.attributes");
    else
      op->setAttr("sv.attributes", ArrayAttr::get(ctx, keep));
    OpBuilder b(op->getContext());
    b.setInsertionPointAfter(op);
    tap(b, op->getLoc(), op->getResult(0), label, kind, origin, width, extra);
  }
}

void ModuleEvents::clockedCovers() {
  // Covers, and (C9) asserts and assumes: the tap is the cycles the property
  // holds in (a cover) or fails in (an assert or assume), under its enable
  // (`disable iff`).
  SmallVector<Operation *> covers;
  module.walk([&](Operation *op) {
    if (isa<verif::ClockedCoverOp, verif::ClockedAssertOp, verif::ClockedAssumeOp>(op) &&
        op->getParentOp() == module.getOperation())
      covers.push_back(op);
  });
  for (Operation *op : covers) {
    StringRef what = isa<verif::ClockedCoverOp>(op) ? "cover"
                     : isa<verif::ClockedAssertOp>(op) ? "assert" : "assume";
    Value property, enable, clock;
    verif::ClockEdge edge;
    if (auto c = dyn_cast<verif::ClockedCoverOp>(op))
      property = c.getProperty(), enable = c.getEnable(), clock = c.getClock(), edge = c.getEdge();
    else if (auto c = dyn_cast<verif::ClockedAssertOp>(op))
      property = c.getProperty(), enable = c.getEnable(), clock = c.getClock(), edge = c.getEdge();
    else {
      auto a = cast<verif::ClockedAssumeOp>(op);
      property = a.getProperty(), enable = a.getEnable(), clock = a.getClock(), edge = a.getEdge();
    }
    Source s = sourceOf(op->getLoc());
    std::string label = pass.labelAt(s);
    std::string name = label.empty() ? what.str() + " at " + s.str()
                                     : what.str() + " '" + label + "'";
    if (!property.getType().isInteger(1)) {
      pass.refuse(op, name + ": a sequence or property over several cycles "
                             "is not one event a target cycle (" + what.str() + " a "
                             "boolean, or name the event in a tap file)");
      continue;
    }
    if (edge != verif::ClockEdge::Pos) {
      pass.refuse(op, name + ": counted on a posedge only");
      continue;
    }
    if (!isTargetClock(clock)) {
      pass.refuse(op, name + ": not clocked by a clock of the design");
      continue;
    }
    OpBuilder b(op);
    Value v = property;
    if (what != "cover")
      v = comb::XorOp::create(b, op->getLoc(), v,
                              hw::ConstantOp::create(b, op->getLoc(), b.getI1Type(), 1), true);
    if (enable)
      v = comb::AndOp::create(b, op->getLoc(), v, enable, true);
    tap(b, op->getLoc(), v,
        label.empty() ? what.str() + "_l" + std::to_string(s.line) : label,
        what == "cover" ? "accumulate" : what, what == "cover" ? "cover" : "assert");
    op->erase();
  }
}

/// The condition under which control reaches each block of a process body
/// from `start` (true there), stopping at `stop` blocks; pure ops of the
/// process are copied out before the process. Null when the shape is not
/// one pass a target cycle.
struct PathConditions {
  OpBuilder &b;
  Operation *process;
  Location loc;
  DenseMap<Value, Value> outside;
  DenseMap<Block *, Value> cond;
  std::string why;

  PathConditions(OpBuilder &b, Operation *process)
      : b(b), process(process), loc(process->getLoc()) {}

  Value lift(Value v) {
    if (!process->isAncestor(v.getParentRegion()->getParentOp()) &&
        v.getParentRegion()->getParentOp() != process)
      return v;
    if (auto it = outside.find(v); it != outside.end())
      return it->second;
    Operation *def = v.getDefiningOp();
    if (!def) {
      why = "a value of a block argument inside the process";
      return {};
    }
    if (def->getNumRegions() || !isMemoryEffectFree(def)) {
      why = ("'" + def->getName().getStringRef() + "' inside the process").str();
      return {};
    }
    IRMapping map;
    for (Value o : def->getOperands()) {
      Value l = lift(o);
      if (!l)
        return {};
      map.map(o, l);
    }
    Operation *c = b.clone(*def, map);
    for (auto [r, cr] : llvm::zip(def->getResults(), c->getResults()))
      outside[r] = cr;
    return outside[v];
  }

  Value trueV() { return hw::ConstantOp::create(b, loc, b.getI1Type(), 1); }
  Value andV(Value a, Value c) {
    return comb::AndOp::create(b, loc, a, c, true);
  }
  Value orV(Value a, Value c) {
    return comb::OrOp::create(b, loc, a, c, true);
  }
  Value notV(Value a) {
    return comb::XorOp::create(b, loc, a,
                               hw::ConstantOp::create(b, loc, b.getI1Type(), 1),
                               true);
  }

  /// Forward over the blocks reachable from `start` without entering a
  /// `stop` block, in an order where every predecessor comes first (refused
  /// if there is a loop). `start`'s condition is `startCond` (null: true).
  bool run(Block *start, Value startCond, DenseSet<Block *> stop) {
    // Reachable set and in-degrees.
    SmallVector<Block *> work{start};
    DenseSet<Block *> seen{start};
    while (!work.empty()) {
      Block *bl = work.pop_back_val();
      for (Block *succ : bl->getSuccessors())
        if (!stop.count(succ) && seen.insert(succ).second)
          work.push_back(succ);
    }
    DenseMap<Block *, unsigned> indeg;
    for (Block *bl : seen)
      for (Block *succ : bl->getSuccessors())
        if (seen.count(succ))
          ++indeg[succ];
    if (indeg[start]) {
      why = "a loop in the process";
      return false;
    }
    SmallVector<Block *> ready{start};
    cond[start] = startCond ? startCond : trueV();
    unsigned done = 0;
    DenseMap<Block *, bool> reached;
    reached[start] = true;
    while (!ready.empty()) {
      Block *bl = ready.pop_back_val();
      ++done;
      if (bl != start && bl->getNumArguments()) {
        why = "a block argument inside the process";
        return false;
      }
      Value c = cond[bl];
      Operation *term = bl->getTerminator();
      auto edge = [&](Block *succ, Value e) {
        if (!seen.count(succ))
          return;
        cond[succ] = reached[succ] ? orV(cond[succ], e) : e;
        reached[succ] = true;
        if (--indeg[succ] == 0)
          ready.push_back(succ);
      };
      if (auto br = dyn_cast<cf::BranchOp>(term)) {
        if (!br.getDestOperands().empty() && seen.count(br.getDest())) {
          why = "a branch with operands inside the process";
          return false;
        }
        edge(br.getDest(), c);
      } else if (auto cbr = dyn_cast<cf::CondBranchOp>(term)) {
        Value p = lift(cbr.getCondition());
        if (!p)
          return false;
        if ((!cbr.getTrueDestOperands().empty() &&
             seen.count(cbr.getTrueDest())) ||
            (!cbr.getFalseDestOperands().empty() &&
             seen.count(cbr.getFalseDest()))) {
          why = "a branch with operands inside the process";
          return false;
        }
        edge(cbr.getTrueDest(), andV(c, p));
        edge(cbr.getFalseDest(), andV(c, notV(p)));
      } else if (isa<llhd::YieldOp, llhd::WaitOp, llhd::HaltOp>(term)) {
        // (Leaves the pass.)
      } else {
        why = ("'" + term->getName().getStringRef() + "' in the process").str();
        return false;
      }
    }
    if (done != seen.size()) {
      why = "a loop in the process";
      return false;
    }
    return true;
  }

  /// The condition under which the pass reaches `bl`.
  Value of(Block *bl) { return cond.lookup(bl); }
};

/// `v` is `!old & new` (or `new & !old`): the posedge of `new` given its
/// value `old` before the wait.
static bool isPosedge(Value v, Value old, Value now) {
  auto a = v.getDefiningOp<comb::AndOp>();
  if (!a || a.getNumOperands() != 2)
    return false;
  auto isNot = [&](Value x, Value of) {
    auto xo = x.getDefiningOp<comb::XorOp>();
    if (!xo || xo.getNumOperands() != 2)
      return false;
    for (unsigned i = 0; i < 2; ++i) {
      auto c = xo.getOperand(1 - i).getDefiningOp<hw::ConstantOp>();
      if (xo.getOperand(i) == of && c && c.getValue().isAllOnes())
        return true;
    }
    return false;
  };
  Value x = a.getOperand(0), y = a.getOperand(1);
  return (isNot(x, old) && y == now) || (isNot(y, old) && x == now);
}

void ModuleEvents::processCovers() {
  SmallVector<Operation *> procs;
  for (Operation &op : *module.getBodyBlock())
    if (isa<llhd::ProcessOp, llhd::CombinationalOp>(op))
      procs.push_back(&op);
  for (Operation *proc : procs) {
    // Covers, and (C9) asserts and assumes (the cycles they fail in).
    SmallVector<Operation *> covers;
    proc->walk([&](Operation *c) {
      if (isa<verif::CoverOp, verif::AssertOp, verif::AssumeOp>(c))
        covers.push_back(c);
    });
    if (covers.empty())
      continue;
    auto whatOf = [](Operation *c) -> StringRef {
      return isa<verif::CoverOp>(c) ? "cover" : isa<verif::AssertOp>(c) ? "assert" : "assume";
    };
    auto name = [&](Operation *c, std::string &label) {
      Source s = sourceOf(c->getLoc());
      label = pass.labelAt(s);
      return label.empty() ? whatOf(c).str() + " at " + s.str()
                           : whatOf(c).str() + " '" + label + "'";
    };
    OpBuilder b(proc);
    PathConditions paths(b, proc);
    Region &body = proc->getRegion(0);
    Block *entry = &body.front();
    bool ok = true;
    if (isa<llhd::CombinationalOp>(proc)) {
      ok = paths.run(entry, {}, {});
    } else {
      // entry -> W (llhd.wait observed=[clk], ^C(clk)); C: cond_br posedge,
      // ^body, ^W.
      SmallVector<llhd::WaitOp> waits;
      proc->walk([&](llhd::WaitOp w) { waits.push_back(w); });
      ok = false;
      paths.why = "not a process clocked on one posedge";
      if (waits.size() == 1 && waits[0].getObserved().size() == 1 &&
          waits[0].getDestOperands().size() == 1 &&
          waits[0].getDestOperands()[0] == waits[0].getObserved()[0] &&
          waits[0].getYieldOperands().empty()) {
        auto w = waits[0];
        Value now = w.getObserved()[0];
        Block *c = w.getDest();
        auto cbr = dyn_cast<cf::CondBranchOp>(c->getTerminator());
        auto from = now.getDefiningOp<seq::FromClockOp>();
        if (from && cbr && c->getNumArguments() == 1 &&
            cbr.getFalseDest() == w->getBlock() &&
            isPosedge(cbr.getCondition(), c->getArgument(0), now)) {
          // (The entry block only branches to the wait.)
          auto eb = dyn_cast<cf::BranchOp>(entry->getTerminator());
          if (eb && eb.getDest() == w->getBlock() &&
              entry->getOperations().size() == 1)
            ok = paths.run(cbr.getTrueDest(), {}, {w->getBlock()});
        }
      }
    }
    if (!ok) {
      for (auto c : covers) {
        std::string label;
        pass.refuse(c, name(c, label) + ": " + paths.why);
      }
      continue;
    }
    for (Operation *c : covers) {
      std::string label;
      std::string n = name(c, label);
      StringRef what = whatOf(c);
      // (verif.cover / assert / assume: the property, then the enable.)
      Value prop = c->getOperand(0);
      Value enable = c->getNumOperands() > 1 ? c->getOperand(1) : Value();
      if (!prop.getType().isInteger(1)) {
        pass.refuse(c, n + ": a sequence is not one event a target cycle");
        continue;
      }
      Value p = paths.lift(prop);
      Value en = enable ? paths.lift(enable) : Value();
      if (!p || (enable && !en)) {
        pass.refuse(c, n + ": " + paths.why);
        continue;
      }
      if (what != "cover")
        p = paths.notV(p);
      Value reach = paths.of(c->getBlock());
      Value v = reach ? paths.andV(reach, p) : Value();
      if (en && v)
        v = paths.andV(v, en);
      if (!v) {
        pass.refuse(c, n + ": not reached from the process's start");
        continue;
      }
      Source s = sourceOf(c->getLoc());
      tap(b, c->getLoc(), v,
          label.empty() ? what.str() + "_l" + std::to_string(s.line) : label,
          what == "cover" ? "accumulate" : what, what == "cover" ? "cover" : "assert");
      c->erase();
    }
    // A process that now drives nothing and has no effect goes.
    bool effects = false;
    proc->walk([&](Operation *op) {
      if (op == proc || op->hasTrait<OpTrait::IsTerminator>() ||
          isa<llhd::WaitOp>(op))
        return;
      if (!isMemoryEffectFree(op))
        effects = true;
    });
    if (!effects && proc->getNumResults() == 0)
      proc->erase();
  }
}

void ProfileEventsImportPass::runOnOperation() {
  for (auto module : getOperation().getOps<hw::HWModuleOp>()) {
    ModuleEvents m(*this, module);
    m.attributes();
    m.clockedCovers();
    m.processCovers();
  }
  if (failed_)
    return signalPassFailure();
  if (!report.empty()) {
    std::error_code ec;
    llvm::raw_fd_ostream os(report, ec);
    if (ec) {
      getOperation().emitError("foldsim-profile-events-import: cannot write ")
          << report;
      return signalPassFailure();
    }
    os << llvm::formatv("{0:2}",
                        llvm::json::Value(llvm::json::Object{
                            {"events", std::move(records)}}))
       << "\n";
  }
}

} // namespace

namespace {

/// foldsim-profile-events: the taps of the flat design become observers.
struct ProfileEventsPass
    : public foldsim::impl::ProfileEventsBase<ProfileEventsPass> {
  using ProfileEventsBase::ProfileEventsBase;

  void runOnOperation() override {
    if (width < 1 || width > 64) {
      getOperation().emitError("foldsim-profile-events: width is 1 to 64");
      return signalPassFailure();
    }
    bool failed = false;
    llvm::json::Array added;
    for (auto module : getOperation().getOps<hw::HWModuleOp>()) {
      // The counters of foldsim-profile-covers: already `acc` observers but
      // for their names.
      module.walk([&](seq::FirRegOp reg) {
        auto [path, last] = reg.getName().rsplit('/');
        if (last.empty())
          last = reg.getName(), path = "";
        if (!last.consume_front("foldsim_cov_"))
          return;
        std::string label = last.str();
        std::string name = path.empty() ? foldsim::observerName("acc", label)
                                        : (path + "/" + foldsim::observerName("acc", label)).str();
        reg.setName(name);
        added.push_back(llvm::json::Object{
            {"name", name},
            {"module", module.getModuleName().str()},
            {"label", label},
            {"kind", "acc"},
            {"width", hw::getBitWidth(reg.getType())},
            {"max_inc", 1},
            {"desc", "cover " + label},
            {"source", "cover"}});
      });
      // C9: an assert's (assume's) observers, from `fail` (it fails in this
      // target cycle): `<label>`, its failures (acc, already made for an
      // immediate one in a procedure); `<label>_fired`, set from the first
      // (val); `<label>_first`, the target cycle of the first, from the
      // simulator's reset, modulo 2^tick-bits (val); with assert-stop, an
      // `asf` wire for the fold's live tap, which holds the simulator.
      Value assertCycle;
      auto assertObservers = [&](OpBuilder &b, Location loc, Value clock, Value fail,
                                 const std::string &path, const std::string &label,
                                 StringRef kind, Value count) {
        auto prefixed = [&](StringRef name) {
          return path.empty() ? name.str() : path + "/" + name.str();
        };
        auto tick = b.getIntegerType(tickBits);
        if (!assertCycle) {
          OpBuilder tb(module.getBodyBlock()->getTerminator());
          assertCycle = foldsim::addAux(tb, loc, clock, tick, "assert_cycle");
          foldsim::setAuxNext(assertCycle,
                              comb::AddOp::create(tb, loc, assertCycle,
                                                  hw::ConstantOp::create(tb, loc, tick, 1)));
        }
        if (!count)
          count = foldsim::addAccumulator(b, loc, clock, fail, label, width);
        Value fired = foldsim::addValue(b, loc, clock, fail, label + "_fired");
        foldsim::setAuxNext(fired, comb::OrOp::create(b, loc, fired, fail));
        Value first = foldsim::addValue(b, loc, clock, assertCycle, label + "_first");
        Value t1 = hw::ConstantOp::create(b, loc, b.getI1Type(), 1);
        foldsim::setAuxNext(first, comb::MuxOp::create(
                                       b, loc,
                                       comb::AndOp::create(b, loc, fail,
                                                           comb::XorOp::create(b, loc, fired, t1)),
                                       assertCycle, first));
        std::string desc = (kind + " " + label).str();
        auto record = [&](Value reg, StringRef role, StringRef obsKind, StringRef what) {
          auto op = reg.getDefiningOp<seq::FirRegOp>();
          op.setName(prefixed(op.getName()));
          added.push_back(llvm::json::Object{
              {"name", op.getName().str()},
              {"module", module.getModuleName().str()},
              {"label", foldsim::parseObserver(op.getName())->label},
              {"kind", obsKind.str()},
              {"width", hw::getBitWidth(op.getType())},
              {"desc", (what + " " + desc).str()},
              {"source", "assert"},
              {"assert", label},
              {"assert_kind", kind.str()},
              {"role", role.str()}});
          if (role == "count")
            (*added.back().getAsObject())["max_inc"] = 1;
        };
        record(count, "count", "acc", "failures of");
        record(fired, "fired", "val", "set once a failure of");
        record(first, "first", "val", "target cycle (mod 2^tick-bits) of the first failure of");
        if (assertStop) {
          auto wire = foldsim::addObserverWire(b, loc, fail, "asf", label)
                          .getDefiningOp<hw::WireOp>();
          wire.setName(prefixed(*wire.getName()));
        }
      };
      SmallVector<seq::FirRegOp> assertRegs;
      module.walk([&](seq::FirRegOp reg) {
        StringRef last = reg.getName().rsplit('/').second;
        if (last.empty())
          last = reg.getName();
        if (last.starts_with("foldsim_asr_") || last.starts_with("foldsim_asm_"))
          assertRegs.push_back(reg);
      });
      for (auto reg : assertRegs) {
        auto [path, last] = reg.getName().rsplit('/');
        if (last.empty())
          last = reg.getName(), path = "";
        StringRef kind = last.starts_with("foldsim_asr_") ? "assert" : "assume";
        std::string label = last.drop_front(12).str();
        // (The counter adds one in a failing cycle: it fails where the next
        // value is not the value.)
        OpBuilder b(reg);
        b.setInsertionPointAfter(reg);
        Value fail = comb::ICmpOp::create(b, reg.getLoc(), comb::ICmpPredicate::ne,
                                          reg.getNext(), reg.getResult());
        reg.setName(foldsim::observerName("acc", label));
        assertObservers(b, reg.getLoc(), reg.getClk(), fail, path.str(), label, kind,
                        reg.getResult());
      }
      // C9 (c): the print records of foldsim-profile-covers{prints}: the
      // registers' next values (the print's condition, each argument, in the
      // target cycle) become the C6 record's valid (`trv`) and fields
      // (`trf`); the registers, read by nothing else, go.
      SmallVector<seq::FirRegOp> printRegs;
      module.walk([&](seq::FirRegOp reg) {
        StringRef last = reg.getName().rsplit('/').second;
        if (last.empty())
          last = reg.getName();
        if (last.starts_with("foldsim_prv_") || last.starts_with("foldsim_prf_"))
          printRegs.push_back(reg);
      });
      for (auto reg : printRegs) {
        auto [path, last] = reg.getName().rsplit('/');
        if (last.empty())
          last = reg.getName(), path = "";
        bool valid = last.starts_with("foldsim_prv_");
        StringRef rest = last.drop_front(12);
        auto [record, field] = valid ? std::make_pair(rest, StringRef()) : rest.split('_');
        OpBuilder b(reg);
        b.setInsertionPointAfter(reg);
        Value v = reg.getNext();
        unsigned vw = hw::getBitWidth(v.getType());
        if (!v.getType().isInteger())
          v = hw::BitcastOp::create(b, reg.getLoc(), b.getIntegerType(vw), v);
        std::string label = valid ? record.str() : (record + "_" + field).str();
        auto wire = foldsim::addObserverWire(b, reg.getLoc(), v, valid ? "trv" : "trf", label)
                        .getDefiningOp<hw::WireOp>();
        std::string name = path.empty() ? wire.getName()->str()
                                        : (path + "/" + *wire.getName()).str();
        wire.setName(name);
        llvm::json::Object e{{"name", name},
                             {"module", module.getModuleName().str()},
                             {"label", label},
                             {"kind", valid ? "trv" : "trf"},
                             {"record", record.str()},
                             {"width", vw},
                             {"desc", ("print record " + record).str()},
                             {"source", "print"}};
        if (!valid)
          e["field"] = field.str();
        added.push_back(std::move(e));
        if (reg.use_empty())
          reg.erase();
      }
      SmallVector<hw::WireOp> taps;
      module.walk([&](hw::WireOp w) {
        if (w->hasAttr("foldsim.event"))
          taps.push_back(w);
      });
      if (taps.empty())
        continue;
      // The module's clock: the one target clock FoldSim steps.
      SmallVector<Value> clocks;
      for (Value arg : module.getBodyBlock()->getArguments())
        if (isa<seq::ClockType>(arg.getType()))
          clocks.push_back(arg);
      if (clocks.size() != 1) {
        module.emitError("foldsim-profile-events: ")
            << module.getModuleName() << " has " << clocks.size()
            << " clock inputs: an event counts target cycles of one clock";
        failed = true;
        continue;
      }
      // C7: each trigger of the module (its taps of kind `trigger:<role>`,
      // by path and name) becomes its gate: open in the cycles from one its
      // start holds in to one its stop holds in (that one not), or in the
      // target cycles [A, B) of `cycles = A:B` (from the simulator's start);
      // an `aux` register keeps it open (or counts the cycles). Events naming
      // it count only while it is open.
      struct Trigger {
        Value start, stop, gate;
        std::string cycles, def;
        Location loc;
        bool global = false;
      };
      std::map<std::pair<std::string, std::string>, Trigger> triggers;
      // A tap's path (its instance path in the flat module, then the generate
      // scopes of its label: `g_0.x` is `g_0/`, label `x`) and its label.
      auto pathOf = [](hw::WireOp w, std::string &label) {
        std::string path;
        if (auto name = w.getName()) {
          auto [p, leaf] = name->rsplit('/');
          if (!leaf.empty())
            path = p.str();
        }
        if (auto dot = label.rfind('.'); dot != std::string::npos) {
          std::string scope = label.substr(0, dot);
          std::replace(scope.begin(), scope.end(), '.', '/');
          path = path.empty() ? scope : path + "/" + scope;
          label = label.substr(dot + 1);
        }
        return path;
      };
      auto prefixed = [](const std::string &path, StringRef name) {
        return path.empty() ? name.str() : path + "/" + name.str();
      };
      SmallVector<hw::WireOp> events;
      for (auto w : taps) {
        auto d = w->getAttrOfType<DictionaryAttr>("foldsim.event");
        auto kindA = d.getAs<StringAttr>("kind");
        StringRef kind = kindA ? kindA.getValue() : "";
        if (!kind.starts_with("trigger:")) {
          events.push_back(w);
          continue;
        }
        StringRef role = kind.drop_front(8);
        std::string name = d.getAs<StringAttr>("label").getValue().rsplit("__").first.str();
        std::string path = pathOf(w, name);
        auto &t = triggers.try_emplace({path, name}, Trigger{{}, {}, {}, "", "", w.getLoc()})
                      .first->second;
        if (auto sc = d.getAs<StringAttr>("scope"); sc && sc.getValue() == "global")
          t.global = true;
        if (role == "start")
          t.start = w.getInput();
        else if (role == "stop")
          t.stop = w.getInput();
        else if (auto c = d.getAs<StringAttr>("cycles"))
          t.cycles = c.getValue().str();
      }
      for (auto &[key, t] : triggers) {
        auto &[path, name] = key;
        OpBuilder b(module.getBodyBlock()->getTerminator());
        Location loc = t.loc;
        auto i1 = b.getI1Type();
        const std::string &label = name;
        if (!t.cycles.empty() && (t.start || t.stop)) {
          mlir::emitError(loc, "foldsim-profile-events: trigger '")
              << name << "': cycles, or start and stop, not both";
          failed = true;
          continue;
        }
        if (t.cycles.empty() && !t.start) {
          mlir::emitError(loc, "foldsim-profile-events: trigger '")
              << name << "' has a stop but no start: it would never open";
          failed = true;
          continue;
        }
        if (t.global) {
          // C7 v2b: the gate is the simulator's (`gin`: a ring of W entries
          // {tag, armed} by cycle mod W), from every instance's start/stop
          // (`trg` wires, on the copy's obs_live): in cycle c the armed value
          // of cycle c - (L - 1), L = trigger-latency; `<G>_late` counts the
          // cycles this instance read an entry not yet final (0: exact).
          unsigned w = triggerWindow;
          if (w < 2 || w > 64 || !llvm::isPowerOf2_32(w) || tickBits < 2 || tickBits > 32 ||
              triggerLatency < 1 || triggerLatency >= w || llvm::Log2_32(w) >= tickBits) {
            mlir::emitError(loc, "foldsim-profile-events: trigger-window is a power of two "
                                 "2 to 64 (and below 2^tick-bits), trigger-latency 1 to the "
                                 "window less 1, tick-bits 2 to 32");
            failed = true;
            continue;
          }
          auto name1 = [&, &path = path](Value v) {
            auto wire = v.getDefiningOp<hw::WireOp>();
            wire.setName(prefixed(path, *wire.getName()));
          };
          name1(foldsim::addObserverWire(b, loc, t.start, "trg", label + "_start"));
          if (t.stop)
            name1(foldsim::addObserverWire(b, loc, t.stop, "trg", label + "_stop"));
          auto tick = b.getIntegerType(tickBits);
          Value gin = foldsim::addObserverWire(
              b, loc, hw::ConstantOp::create(b, loc, b.getIntegerType(2 * w), 0),
              "gin", label);
          name1(gin);
          Value c = foldsim::addAux(b, loc, clocks[0], tick, "cyc_" + label);
          auto creg = c.getDefiningOp<seq::FirRegOp>();
          creg.setName(prefixed(path, creg.getName()));
          foldsim::setAuxNext(c, comb::AddOp::create(b, loc, c,
                                                     hw::ConstantOp::create(b, loc, tick, 1)));
          // The entry of cycle x = c - (L - 1) (its armed value is the gate):
          // {tag, armed} at bits 2*(x mod W), tag = bit log2(W) of x. One
          // read gives both, so the gate and its check agree whenever the
          // fold reads the input. A tag that is not x's: the entry is not yet
          // x's (the simulator has not finished cycle x - 1 everywhere): late.
          unsigned ib = llvm::Log2_32(w);
          Value x = comb::SubOp::create(
              b, loc, c, hw::ConstantOp::create(b, loc, tick, triggerLatency - 1));
          Value idx = comb::ExtractOp::create(b, loc, b.getIntegerType(ib), x, 0);
          Value shift = comb::ConcatOp::create(
              b, loc,
              ValueRange{hw::ConstantOp::create(b, loc, b.getIntegerType(2 * w - ib - 1), 0), idx,
                         hw::ConstantOp::create(b, loc, i1, 0)});
          Value entry = comb::ExtractOp::create(b, loc, b.getIntegerType(2), comb::ShrUOp::create(b, loc, gin, shift), 0);
          t.gate = comb::ExtractOp::create(b, loc, i1, entry, 0);
          Value late = comb::XorOp::create(b, loc, comb::ExtractOp::create(b, loc, i1, entry, 1),
                                           comb::ExtractOp::create(b, loc, i1, x, ib));
          Value acc = foldsim::addAccumulator(b, loc, clocks[0], late, label + "_late", width);
          auto lreg = acc.getDefiningOp<seq::FirRegOp>();
          lreg.setName(prefixed(path, lreg.getName()));
          added.push_back(llvm::json::Object{
              {"name", lreg.getName().str()},
              {"module", module.getModuleName().str()},
              {"label", label + "_late"},
              {"kind", "acc"},
              {"width", unsigned(width)},
              {"max_inc", 1},
              {"desc", "cycles this instance read global trigger " + name +
                           " before it was final (0: its counts are exact)"},
              {"source", "trigger"}});
          t.def = "global start/stop";
          continue;
        }
        if (t.cycles == "host") {
          // C7 v2a: [lo, hi) set by the host (`hin` wires, simulator inputs
          // in the fold), over the instance's target cycle modulo 2^tick-bits:
          // open while (c - lo) mod 2^W < (hi - lo) mod 2^W.
          if (tickBits < 2 || tickBits > 32) {
            mlir::emitError(loc, "foldsim-profile-events: tick-bits is 2 to 32");
            failed = true;
            continue;
          }
          auto type = b.getIntegerType(tickBits);
          Value c = foldsim::addAux(b, loc, clocks[0], type, "cyc_" + label);
          auto creg = c.getDefiningOp<seq::FirRegOp>();
          creg.setName(prefixed(path, creg.getName()));
          foldsim::setAuxNext(c, comb::AddOp::create(
                                     b, loc, c, hw::ConstantOp::create(b, loc, type, 1)));
          Value lo = foldsim::addHostInput(b, loc, type, label + "_lo");
          Value hi = foldsim::addHostInput(b, loc, type, label + "_hi");
          for (Value v : {lo, hi}) {
            auto w = v.getDefiningOp<hw::WireOp>();
            w.setName(prefixed(path, *w.getName()));
          }
          t.gate = comb::ICmpOp::create(
              b, loc, comb::ICmpPredicate::ult, comb::SubOp::create(b, loc, c, lo),
              comb::SubOp::create(b, loc, hi, lo));
          t.def = "host window";
          continue;
        }
        if (!t.cycles.empty()) {
          auto [from, to] = StringRef(t.cycles).split(':');
          uint64_t a = 0, z = 0;
          (void)from.getAsInteger(10, a);
          (void)to.getAsInteger(10, z);
          unsigned bits = llvm::Log2_64_Ceil(z + 1);
          auto type = b.getIntegerType(bits);
          // The target cycle, saturating at B.
          Value c = foldsim::addAux(b, loc, clocks[0], type, "cyc_" + label);
          auto creg = c.getDefiningOp<seq::FirRegOp>();
          creg.setName(prefixed(path, creg.getName()));
          Value top = hw::ConstantOp::create(b, loc, APInt(bits, z));
          Value one = hw::ConstantOp::create(b, loc, APInt(bits, 1));
          Value at = comb::ICmpOp::create(b, loc, comb::ICmpPredicate::eq, c, top);
          foldsim::setAuxNext(c, comb::MuxOp::create(
                                     b, loc, at, c, comb::AddOp::create(b, loc, c, one)));
          Value lo = comb::ICmpOp::create(b, loc, comb::ICmpPredicate::uge, c,
                                          hw::ConstantOp::create(b, loc, APInt(bits, a)));
          Value hi = comb::ICmpOp::create(b, loc, comb::ICmpPredicate::ult, c, top);
          t.gate = comb::AndOp::create(b, loc, lo, hi);
        } else {
          Value f = hw::ConstantOp::create(b, loc, i1, 0);
          Value t1 = hw::ConstantOp::create(b, loc, i1, 1);
          Value start = t.start ? t.start : f;
          Value armed = foldsim::addAux(b, loc, clocks[0], i1, "armed_" + label);
          auto areg = armed.getDefiningOp<seq::FirRegOp>();
          areg.setName(prefixed(path, areg.getName()));
          Value open = comb::OrOp::create(b, loc, armed, start);
          if (t.stop)
            open = comb::AndOp::create(b, loc, open,
                                       comb::XorOp::create(b, loc, t.stop, t1));
          foldsim::setAuxNext(armed, open);
          t.gate = open;
        }
        // (v1: no `trg` wire. The gate is the model's own logic, which only
        // observers read; the wire, for the fold's live tap, comes with the
        // global triggers of v2.)
        t.def = t.cycles.empty()
                    ? std::string(t.stop ? "start/stop" : "start")
                    : "cycles " + t.cycles;
      }
      for (auto w : taps)
        if (w->getAttrOfType<DictionaryAttr>("foldsim.event")
                .getAs<StringAttr>("kind")
                .getValue()
                .starts_with("trigger:"))
          w.erase();
      taps = std::move(events);
      for (auto w : taps) {
        auto d = w->getAttrOfType<DictionaryAttr>("foldsim.event");
        auto str = [&](StringRef key) {
          auto a = d ? d.getAs<StringAttr>(key) : StringAttr();
          return a ? a.getValue() : StringRef();
        };
        StringRef kind = str("kind"), origin = str("origin");
        std::string label = str("label").str();
        std::string path = pathOf(w, label);
        // The trigger it counts under: one of the same path (instance and
        // generate scope), else of the nearest enclosing scope of the flat
        // module that defines one of that name (an instance's trigger gates
        // the events of the instances inside it: a core's `busy` window over
        // its pipeline's events). A trigger is never looked for in another
        // class or above the module (refused as undefined).
        Value gate;
        std::string trigDef, trigScope;
        if (!str("trigger").empty()) {
          std::string scope = path;
          auto it = triggers.find({scope, str("trigger").str()});
          while (it == triggers.end() && !scope.empty()) {
            auto slash = scope.rfind('/');
            scope = slash == std::string::npos ? std::string() : scope.substr(0, slash);
            it = triggers.find({scope, str("trigger").str()});
          }
          if (it != triggers.end() && !it->second.gate)
            continue; // (The trigger is refused already.)
          if (it == triggers.end()) {
            w.emitError("foldsim-profile-events: event '")
                << label << "' counts under trigger '" << str("trigger")
                << "', which " << (path.empty() ? std::string("the module")
                                                : "scope " + path)
                << " does not define (nor any scope of "
                << module.getModuleName() << " enclosing it)";
            failed = true;
            continue;
          }
          gate = it->second.gate;
          trigDef = it->second.def;
          if (scope != path)
            trigScope = scope.empty() ? std::string("/") : scope;
        }
        unsigned bits = width;
        if (auto wa = d.getAs<IntegerAttr>("width"))
          bits = wa.getInt();
        Value v = w.getInput();
        unsigned vw = hw::getBitWidth(v.getType());
        OpBuilder b(w);
        Location loc = w.getLoc();
        Operation *mark = w->getPrevNode();
        auto bounds = histogramBounds(kind);
        // Under a trigger, a closed gate leaves the observer as it is: an
        // accumulator adds 0, a value holds, an extreme sees its neutral
        // value, a histogram's sample is not valid.
        auto gated = [&](Value neutral) {
          return gate ? Value(comb::MuxOp::create(b, loc, gate, v, neutral)) : v;
        };
        auto constant = [&](bool ones) {
          return Value(hw::ConstantOp::create(
              b, loc, ones ? APInt::getAllOnes(vw) : APInt::getZero(vw)));
        };
        if (kind == "assert" || kind == "assume") {
          // C9 (a trigger does not gate an assert: it is refused below).
          if (gate) {
            w.emitError("foldsim-profile-events: ")
                << kind << " '" << label << "': an assert is not under a trigger";
            failed = true;
            continue;
          }
          assertObservers(b, loc, clocks[0], v, path, label, kind, Value());
          w.erase();
          continue;
        }
        if (kind == "accumulate")
          foldsim::addAccumulator(b, loc, clocks[0], gate ? gated(constant(false)) : v,
                                  label, bits);
        else if (kind == "identity") {
          Value reg = foldsim::addValue(b, loc, clocks[0], v, label);
          if (gate)
            foldsim::setAuxNext(reg, comb::MuxOp::create(b, loc, gate, v, reg));
        } else if (kind == "max" || kind == "min")
          foldsim::addExtreme(b, loc, clocks[0],
                              gate ? gated(constant(kind == "min")) : v, label,
                              kind == "max");
        else if (bounds)
          foldsim::addHistogram(b, loc, clocks[0], v, gate, *bounds, label,
                                bits);
        else if (traceKind(kind)) {
          // A trace record (C6): its valid (under the trigger, if any) and
          // its fields are observer wires, for the fold's live tap.
          bool field = kind != "trace";
          if (!field && vw != 1) {
            w.emitError("foldsim-profile-events: trace record '")
                << label << "': its valid is " << vw << " bits, not one";
            failed = true;
            continue;
          }
          std::string record = field ? kind.substr(6).str() : label;
          Value carried = !field && gate ? Value(comb::AndOp::create(b, loc, v, gate)) : v;
          if (!carried.getType().isInteger())
            carried = hw::BitcastOp::create(b, loc, b.getIntegerType(vw), carried);
          auto wire = foldsim::addObserverWire(b, loc, carried, field ? "trf" : "trv",
                                               field ? record + "_" + label : record)
                          .getDefiningOp<hw::WireOp>();
          std::string name = path.empty() ? wire.getName()->str()
                                          : path + "/" + wire.getName()->str();
          wire.setName(name);
          llvm::json::Object e{
              {"name", name},
              {"module", module.getModuleName().str()},
              {"label", field ? record + "_" + label : record},
              {"kind", field ? "trf" : "trv"},
              {"record", record},
              {"width", vw},
              {"desc", (origin + " " + str("label") + " at " + str("src")).str()},
              {"source", origin == "attribute" || origin == "tapfile" ? origin.str()
                                                                      : std::string("attribute")}};
          if (field)
            e["field"] = label;
          if (!str("desc").empty())
            e["desc"] = str("desc").str();
          if (!str("trigger").empty()) {
            e["trigger"] = str("trigger").str();
            e["trigger_def"] = trigDef;
            if (!trigScope.empty())
              e["trigger_scope"] = trigScope;
          }
          added.push_back(std::move(e));
        } else {
          w.emitError("foldsim-profile-events: event '")
              << label << "': kind '" << kind << "'";
          failed = true;
          continue;
        }
        // The observers just made: named by the path, and recorded.
        Operation *first = mark ? mark->getNextNode()
                                : &module.getBodyBlock()->front();
        for (Operation *op = first; op && op != w.getOperation();
             op = op->getNextNode()) {
          auto reg = dyn_cast<seq::FirRegOp>(op);
          if (!reg)
            continue;
          auto obs = foldsim::observerOf(reg);
          if (!obs)
            continue;
          std::string name =
              path.empty() ? reg.getName().str() : path + "/" + reg.getName().str();
          reg.setName(name);
          unsigned rw = hw::getBitWidth(reg.getType());
          llvm::json::Object e{
              {"name", name},
              {"module", module.getModuleName().str()},
              {"label", label},
              {"kind", obs->kind},
              {"width", rw},
              {"desc", (origin + " " + str("label") + " at " + str("src")).str()},
              {"source", origin == "attribute" || origin == "cover" ||
                                 origin == "tapfile"
                             ? origin.str()
                             : std::string("attribute")}};
          if (obs->kind == "acc" || obs->kind.rfind("hist", 0) == 0) {
            // The largest increment a target cycle: the event's largest value.
            uint64_t inc = obs->kind == "acc"
                               ? (vw >= 64 ? ~uint64_t(0)
                                           : (uint64_t(1) << std::min(vw, rw)) - 1)
                               : 1;
            e["max_inc"] = inc;
          }
          if (!str("desc").empty())
            e["desc"] = str("desc").str();
          if (!str("instances").empty())
            e["instances"] = str("instances").str();
          if (!str("trigger").empty()) {
            e["trigger"] = str("trigger").str();
            e["trigger_def"] = trigDef;
            if (!trigScope.empty())
              e["trigger_scope"] = trigScope;
          }
          if (bounds) {
            llvm::json::Array bs;
            for (uint64_t x : *bounds)
              bs.push_back(x);
            e["bounds"] = std::move(bs);
          }
          added.push_back(std::move(e));
        }
        if (!w.use_empty())
          w.replaceAllUsesWith(v);
        w.erase();
      }
    }
    if (failed)
      return signalPassFailure();
    if (!report.empty()) {
      // Appended to what the other annotation passes wrote.
      llvm::json::Array all;
      if (auto buf = llvm::MemoryBuffer::getFile(report)) {
        auto parsed = llvm::json::parse((*buf)->getBuffer());
        if (!parsed || !parsed->getAsArray()) {
          getOperation().emitError("foldsim-profile-events: ")
              << report << " is not a JSON list";
          return signalPassFailure();
        }
        all = std::move(*parsed->getAsArray());
      }
      for (auto &e : added)
        all.push_back(std::move(e));
      std::error_code ec;
      llvm::raw_fd_ostream os(report, ec);
      if (ec) {
        getOperation().emitError("foldsim-profile-events: cannot write ")
            << report;
        return signalPassFailure();
      }
      os << llvm::formatv("{0:2}", llvm::json::Value(std::move(all))) << "\n";
    }
  }
};

} // namespace

#else // !FOLDSIM_PROFILE

namespace {
struct ProfileEventsImportPass
    : public foldsim::impl::ProfileEventsImportBase<ProfileEventsImportPass> {
  using ProfileEventsImportBase::ProfileEventsImportBase;
  void runOnOperation() override {
    getOperation().emitError(
        "foldsim-profile-events-import is FOLDSIM_PROFILE's, which this "
        "foldsim is built without (cmake -DFOLDSIM_PROFILE=ON)");
    signalPassFailure();
  }
};
struct ProfileCoversPass
    : public foldsim::impl::ProfileCoversBase<ProfileCoversPass> {
  using ProfileCoversBase::ProfileCoversBase;
  void getDependentDialects(DialectRegistry &registry) const override {
    registry.insert<moore::MooreDialect>();
  }
  void runOnOperation() override {
    // (drop: no profiling, the design folded as without its covers.)
    if (drop) {
      dropVerification(getOperation());
      return;
    }
    getOperation().emitError(
        "foldsim-profile-covers: counters and print records are "
        "FOLDSIM_PROFILE's, which this foldsim is built without (cmake "
        "-DFOLDSIM_PROFILE=ON); only drop=true is in every build");
    signalPassFailure();
  }
};
struct ProfileEventsPass
    : public foldsim::impl::ProfileEventsBase<ProfileEventsPass> {
  using ProfileEventsBase::ProfileEventsBase;
  void runOnOperation() override {
    getOperation().emitError(
        "foldsim-profile-events is FOLDSIM_PROFILE's, which this foldsim is "
        "built without (cmake -DFOLDSIM_PROFILE=ON)");
    signalPassFailure();
  }
};
} // namespace

void MooreToHWPass::runNamingParts() {
  getOperation().emitError(
      "foldsim-moore-to-hw: parts-report is FOLDSIM_PROFILE's, which this "
      "foldsim is built without (cmake -DFOLDSIM_PROFILE=ON)");
  signalPassFailure();
}

#endif // FOLDSIM_PROFILE
