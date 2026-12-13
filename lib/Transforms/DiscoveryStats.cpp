//===- DiscoveryStats.cpp - what class discovery reads of the design ------===//
//
// Part of the foldsim project, under the Apache License v2.0 with LLVM Exceptions.
// See https://llvm.org/LICENSE.txt for license information.
// SPDX-License-Identifier: Apache-2.0 WITH LLVM-exception
//
//===----------------------------------------------------------------------===//
//
// foldsim-discovery-stats: per hw.module, what the driver's class discovery
// (foldsim_discover.py) chooses classes from, written as JSON. The design is
// the import's, its modules deduplicated (hw-dedup): one module per group of
// instances whose logic is the same. Per module: its instances (instance
// name, module), its own size (ops), whether it holds state of its own, its
// ports and how many of its outputs follow its inputs in the same cycle
// (Mealy outputs). The IR is left as it is.
//
//===----------------------------------------------------------------------===//

#include "Pipelines.h"
#include "foldsim/Passes.h"
#include "circt/Dialect/HW/HWOps.h"
#include "circt/Dialect/HW/HWTypes.h"
#include "circt/Dialect/Seq/SeqOps.h"
#include "mlir/IR/Location.h"
#include "llvm/ADT/BitVector.h"
#include "llvm/ADT/DenseMap.h"
#include "llvm/ADT/StringMap.h"
#include "llvm/ADT/StringSet.h"
#include "llvm/Support/FormatVariadic.h"
#include "llvm/Support/JSON.h"
#include "llvm/Support/raw_ostream.h"
#include <vector>

namespace foldsim {
#define GEN_PASS_DEF_DISCOVERYSTATS
#include "foldsim/Passes.h.inc"
} // namespace foldsim

using namespace mlir;
using namespace circt;
using llvm::BitVector;

namespace {

/// The ports hw-dedup adds for constants only prints and assertions read:
/// debug inputs, constant at every instance, never a logic dependency.
static bool isDebugConstPort(StringRef name) {
  return name.starts_with("dedup_const");
}

static bool isClock(Type type) { return isa<seq::ClockType>(type); }

/// What a module shows its parents: per output, the inputs it follows in the
/// same cycle.
struct Summary {
  std::vector<BitVector> outDeps;
};

struct DiscoveryStatsPass
    : public foldsim::impl::DiscoveryStatsBase<DiscoveryStatsPass> {
  using DiscoveryStatsBase::DiscoveryStatsBase;
  void runOnOperation() override;

  llvm::StringMap<Operation *> modules;
  llvm::StringMap<Summary> summaries;
  llvm::json::Object report;

  const Summary &summarize(Operation *module);
  void analyze(hw::HWModuleOp module, Summary &summary);
};

/// Whether an op is state: clocked (a register, a memory port, a clocked
/// call), a memory, or behaviour the import left unlowered (LLHD).
static bool isState(Operation *op) {
  if (isa<seq::FirMemOp, seq::HLMemOp>(op))
    return true;
  if (op->getName().getDialectNamespace() == "llhd")
    return true;
  if (llvm::any_of(op->getResultTypes(), isClock))
    return false; // (a clock gate or mux: a clock, not state)
  return llvm::any_of(op->getOperandTypes(), isClock);
}

void DiscoveryStatsPass::analyze(hw::HWModuleOp module, Summary &summary) {
  Block *body = module.getBodyBlock();
  unsigned numIn = body->getNumArguments();
  SmallVector<bool> debugIn(numIn, false);
  for (auto [i, name] : llvm::enumerate(module.getInputNames()))
    debugIn[i] = isDebugConstPort(cast<StringAttr>(name).getValue());

  // Each value's inputs (an index into `pool`; 0: none). Values that follow
  // the same inputs share an entry where one of their sources has it.
  std::vector<BitVector> pool{BitVector(numIn)};
  DenseMap<Value, unsigned> deps;
  DenseMap<Value, char> visiting;

  // The values `v` follows in the same cycle.
  auto sources = [&](Value v, SmallVectorImpl<Value> &out) {
    auto *op = v.getDefiningOp();
    if (!op)
      return; // (a block argument of a nested region: its op's operands cover it)
    if (auto inst = dyn_cast<hw::InstanceOp>(op)) {
      auto *child = modules.lookup(inst.getModuleNameAttr().getValue());
      unsigned j = cast<OpResult>(v).getResultNumber();
      if (!child) {
        out.append(op->operand_begin(), op->operand_end());
        return;
      }
      const Summary &s = summarize(child);
      if (j >= s.outDeps.size())
        return;
      for (unsigned i : s.outDeps[j].set_bits())
        if (i < op->getNumOperands())
          out.push_back(op->getOperand(i));
      return;
    }
    if (auto read = dyn_cast<seq::FirMemReadOp>(op)) {
      auto mem = read.getMemory().getDefiningOp<seq::FirMemOp>();
      if (mem && mem.getReadLatency() == 0) {
        out.push_back(read.getAddress());
        if (read.getEnable())
          out.push_back(read.getEnable());
      }
      return;
    }
    if (auto rw = dyn_cast<seq::FirMemReadWriteOp>(op)) {
      auto mem = rw.getMemory().getDefiningOp<seq::FirMemOp>();
      if (mem && mem.getReadLatency() == 0) {
        out.push_back(rw.getAddress());
        if (rw.getEnable())
          out.push_back(rw.getEnable());
        out.push_back(rw.getMode());
      }
      return;
    }
    if (isa<seq::FirMemOp, seq::HLMemOp>(op))
      return;
    if (isState(op) && op->getName().getDialectNamespace() != "llhd")
      return; // registered: no input reaches it in the same cycle
    for (Value x : op->getOperands())
      if (!isClock(x.getType()))
        out.push_back(x);
    // A signal: what is driven into it (unlowered LLHD).
    if (op->getName().getStringRef() == "llhd.sig")
      for (Operation *user : v.getUsers())
        if (user->getName().getStringRef() == "llhd.drv")
          out.append(user->operand_begin(), user->operand_end());
    // An op with regions: the values its regions read from outside.
    for (Region &region : op->getRegions())
      region.walk([&](Operation *inner) {
        for (Value x : inner->getOperands())
          if (!op->isProperAncestor(x.getParentRegion()->getParentOp()) &&
              x.getParentRegion()->getParentOp() != op && !isClock(x.getType()))
            out.push_back(x);
      });
  };

  for (auto [i, arg] : llvm::enumerate(body->getArguments())) {
    if (debugIn[i] || isClock(arg.getType())) {
      deps[arg] = 0;
      continue;
    }
    BitVector bits(numIn);
    bits.set(i);
    deps[arg] = pool.size();
    pool.push_back(std::move(bits));
  }

  // Iterative depth-first walk (the logic between registers can be deep).
  auto depsOf = [&](Value root) -> unsigned {
    if (auto it = deps.find(root); it != deps.end())
      return it->second;
    struct Frame {
      Value v;
      SmallVector<Value, 4> srcs;
      unsigned next = 0;
    };
    SmallVector<Frame> stack;
    auto push = [&](Value v) {
      Frame f{v, {}, 0};
      sources(v, f.srcs);
      visiting[v] = 1;
      stack.push_back(std::move(f));
    };
    push(root);
    while (!stack.empty()) {
      Frame &f = stack.back();
      if (f.next < f.srcs.size()) {
        Value s = f.srcs[f.next++];
        if (!deps.count(s) && !visiting.count(s))
          push(s);
        continue;
      }
      // All sources done (a source still being visited is a loop: none).
      unsigned only = 0;
      bool mixed = false;
      for (Value s : f.srcs) {
        auto it = deps.find(s);
        unsigned d = it == deps.end() ? 0 : it->second;
        if (!d || d == only)
          continue;
        if (!only)
          only = d;
        else
          mixed = true;
      }
      unsigned d = only;
      if (mixed) {
        BitVector bits(numIn);
        for (Value s : f.srcs) {
          auto it = deps.find(s);
          if (it != deps.end() && it->second)
            bits |= pool[it->second];
        }
        d = pool.size();
        pool.push_back(std::move(bits));
      }
      Value v = f.v;
      visiting.erase(v);
      deps[v] = d;
      stack.pop_back();
    }
    return deps.lookup(root);
  };

  auto output = cast<hw::OutputOp>(body->getTerminator());
  for (Value x : output.getOperands())
    summary.outDeps.push_back(pool[depsOf(x)]);
}

const Summary &DiscoveryStatsPass::summarize(Operation *op) {
  auto name = cast<hw::HWModuleLike>(op).getModuleName();
  if (auto it = summaries.find(name); it != summaries.end())
    return it->second;
  Summary summary;
  auto moduleLike = cast<hw::HWModuleLike>(op);
  unsigned numIn = moduleLike.getNumInputPorts();
  unsigned numOut = moduleLike.getNumOutputPorts();
  // (Placed first: a recursive instance, which the IR does not allow, finds
  // no dependency rather than looping.)
  summaries[name] = Summary{std::vector<BitVector>(numOut, BitVector(numIn))};
  auto module = dyn_cast<hw::HWModuleOp>(op);
  if (module && !foldsim::isBlackBox(op)) {
    analyze(module, summary);
  } else {
    // An external module: each output may follow every input.
    BitVector all(numIn, true);
    for (auto &port : moduleLike.getPortList())
      if (port.isInput() && isClock(port.type))
        all.reset(port.argNum);
    summary.outDeps.assign(numOut, all);
  }
  summaries[name] = std::move(summary);
  return summaries[name];
}

void DiscoveryStatsPass::runOnOperation() {
  auto top = getOperation();
  for (auto &op : *top.getBody())
    if (auto m = dyn_cast<hw::HWModuleLike>(&op))
      if (isa<hw::HWModuleOp, hw::HWModuleExternOp>(&op))
        modules[m.getModuleName()] = &op;

  // The ports as written, where foldsim-moore-to-hw{sv-ports} recorded them:
  // the lowering may split a port (a struct into its fields, a vector driven
  // by parts into its parts, `<port>_<suffix>`) or add an input for an
  // output it reads back (`<port>_in`); each counts as the port it came from.
  auto svPorts = top->getAttrOfType<DictionaryAttr>("foldsim.sv_ports");
  if (svPorts)
    top->removeAttr("foldsim.sv_ports");
  auto signalOf = [&](StringRef module, StringRef port) -> StringRef {
    auto names = svPorts ? svPorts.getAs<ArrayAttr>(module) : ArrayAttr();
    if (!names)
      return port;
    StringRef best = port;
    size_t bestLen = 0;
    for (auto name : names.getAsValueRange<StringAttr>()) {
      if (name == port)
        return name;
      if (name.size() > bestLen && port.size() > name.size() + 1 &&
          port.starts_with(name) && port[name.size()] == '_') {
        best = name;
        bestLen = name.size();
      }
    }
    return best;
  };

  llvm::json::Object all;
  for (auto &op : *top.getBody()) {
    if (!isa<hw::HWModuleOp, hw::HWModuleExternOp>(&op))
      continue;
    auto m = cast<hw::HWModuleLike>(&op);
    llvm::json::Object o;
    if (auto file = op.getLoc()->findInstanceOf<FileLineColLoc>())
      o["loc"] = llvm::formatv("{0}:{1}:{2}", file.getFilename().getValue(),
                               file.getLine(), file.getColumn())
                     .str();
    // Per port as written: whether a port of it is an output (it is an
    // output then, else an input).
    llvm::StringMap<bool> isOut;
    SmallVector<StringRef> outSignal, inSignal;
    bool inout = false;
    for (auto &port : m.getPortList()) {
      // (An inout port: hw.inout, or the reference the import leaves of one.)
      if (isa<hw::InOutType>(port.type) ||
          port.type.getDialect().getNamespace() == "llhd")
        inout = true;
      StringRef signal = signalOf(m.getModuleName(), port.getName());
      if (port.isOutput()) {
        isOut[signal] = true;
        outSignal.push_back(signal);
      } else {
        inSignal.push_back(signal);
        if (!isDebugConstPort(port.getName()))
          isOut.try_emplace(signal, false);
      }
    }
    int64_t outs = llvm::count_if(isOut, [](auto &e) { return e.second; });
    o["ins"] = static_cast<int64_t>(isOut.size()) - outs;
    o["outs"] = outs;
    // Mealy outputs: those that follow an input in the same cycle. An input
    // of an output's port as written is the lowering's read-back of that
    // output (`<port>_in`, which the parent ties to it): an output that
    // follows it is Mealy only if that output is.
    const Summary &s = summarize(&op);
    llvm::StringSet<> mealySignals;
    auto readBack = [&](unsigned i) {
      return i < inSignal.size() && isOut.lookup(inSignal[i]);
    };
    for (bool changed = true; changed;) {
      changed = false;
      for (auto [k, deps] : llvm::enumerate(s.outDeps)) {
        if (k >= outSignal.size() || mealySignals.contains(outSignal[k]))
          continue;
        for (unsigned i : deps.set_bits())
          if (!readBack(i) || mealySignals.contains(inSignal[i])) {
            mealySignals.insert(outSignal[k]);
            changed = true;
            break;
          }
      }
    }
    o["inout"] = inout;
    o["public"] = cast<SymbolOpInterface>(&op).isPublic();
    o["mealy"] = static_cast<int64_t>(mealySignals.size());
    // An external module, or a black box (a core the synthesis flow
    // provides: foldsim-black-boxes makes it external): no logic to share.
    if (isa<hw::HWModuleExternOp>(&op) || foldsim::isBlackBox(&op)) {
      o["extern"] = true;
      o["ops"] = 0;
      o["consts"] = 0;
      o["state"] = true; // (unknown: may hold state)
      o["insts"] = llvm::json::Array();
      all[m.getModuleName()] = std::move(o);
      continue;
    }
    int64_t ops = 0, consts = 0, dpi = 0;
    bool state = false;
    llvm::json::Array insts;
    op.walk([&](Operation *inner) {
      if (inner == &op || isa<hw::OutputOp>(inner))
        return;
      ++ops;
      if (isa<hw::ConstantOp>(inner))
        ++consts;
      // A DPI call of its combinational logic (no clock): run again at every
      // evaluation of its unit.
      if (inner->getName().getStringRef() == "sim.func.dpi.call" &&
          !llvm::any_of(inner->getOperandTypes(), isClock))
        ++dpi;
      if (auto inst = dyn_cast<hw::InstanceOp>(inner))
        insts.push_back(llvm::json::Array{inst.getInstanceName(),
                                          inst.getModuleName()});
      else if (!state && isState(inner))
        state = true;
    });
    o["ops"] = ops;
    o["consts"] = consts;
    o["dpi"] = dpi;
    o["state"] = state;
    o["insts"] = std::move(insts);
    all[m.getModuleName()] = std::move(o);
  }
  report["modules"] = std::move(all);

  std::error_code ec;
  llvm::raw_fd_ostream os(reportPath, ec);
  if (ec) {
    top.emitError("foldsim-discovery-stats: cannot write '")
        << reportPath << "': " << ec.message();
    return signalPassFailure();
  }
  os << llvm::formatv("{0:1}", llvm::json::Value(std::move(report))) << "\n";
}

} // namespace
