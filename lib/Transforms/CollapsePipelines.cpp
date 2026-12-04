//===- CollapsePipelines.cpp - a model without its pipelines' latency ------===//
//
// Part of the foldsim project, under the Apache License v2.0 with LLVM Exceptions.
// See https://llvm.org/LICENSE.txt for license information.
// SPDX-License-Identifier: Apache-2.0 WITH LLVM-exception
//
//===----------------------------------------------------------------------===//
//
// foldsim-collapse-pipelines (FoldScout): rewrites each model with every
// register bit of its fixed-latency pipelines (Pipelines.h) taken out: the
// bit's value is its next value, so that a pipeline of L layers is the
// function of its inputs it computes, with no latency. A pipeline is feed
// forward and written on one enable, so two models that differ only in how
// many layers a pipeline has, and where its logic sits among them, collapse
// to the same module: that the collapsed modules are the same is the proof
// that one is the other with stages of delay added. Reports each pipeline's
// layers, which is what then tells them apart.
//
// A gated pipeline (each stage written when the valid of its stage is set)
// is collapsed but for its last layer, which stays a register written on its
// enable and gate, where the gate is an element of a reset shift chain
// (Chains.h). Each chain then becomes the elements of it that are read, from
// the farthest from its end, the first of them taking the chain's input: two
// models whose chains differ only in depth, and whose reads are as far from
// their ends, collapse to the same module. A chain read in the middle at a
// place that does not keep its distance from the end does not.
//
// A register of bits in several layers (a shift register in one packed
// variable) is replaced bit run by bit run: each run of one layer by those
// bits of the register's data, which reads the runs of the layer before. As
// words that is a cycle of the register's replacement through its own data;
// as bits it is not, and the canonicalizer's folding of extracts of
// concatenations (after hw-aggregate-to-comb and hw-convert-bitcasts) undoes
// it layer by layer.
//
//===----------------------------------------------------------------------===//

#include "Chains.h"
#include "Pipelines.h"
#include "foldsim/Passes.h"
#include "circt/Dialect/Comb/CombOps.h"
#include "circt/Dialect/HW/HWOps.h"
#include "circt/Dialect/HW/HWTypes.h"
#include "circt/Dialect/Seq/SeqOps.h"
#include "mlir/IR/ImplicitLocOpBuilder.h"
#include "mlir/Pass/Pass.h"
#include "llvm/Support/FileSystem.h"
#include "llvm/Support/raw_ostream.h"

namespace foldsim {
#define GEN_PASS_DEF_COLLAPSEPIPELINES
#define GEN_PASS_DEF_CANONICALORDER
#include "foldsim/Passes.h.inc"
} // namespace foldsim

using namespace mlir;
using namespace circt;

namespace {
struct CollapsePipelinesPass
    : public foldsim::impl::CollapsePipelinesBase<CollapsePipelinesPass> {
  using CollapsePipelinesBase::CollapsePipelinesBase;
  void runOnOperation() override;
};
struct CanonicalOrderPass
    : public foldsim::impl::CanonicalOrderBase<CanonicalOrderPass> {
  void runOnOperation() override;
};
} // namespace

void CanonicalOrderPass::runOnOperation() {
  auto top = getOperation();
#ifndef FOLDSCOUT_ENABLE
  top.emitError("foldsim-canonical-order is FoldScout's, which this foldsim "
                "is built without (cmake -DFOLDSCOUT_ENABLE=ON)");
  return signalPassFailure();
#endif
  for (auto module : top.getOps<hw::HWModuleOp>()) {
    if (module->hasAttr("foldsim.netlist"))
      continue;
    auto *body = module.getBodyBlock();
    auto *terminator = body->getTerminator();
    DenseSet<Operation *> seen;
    SmallVector<Operation *> order;
    // Post order, without recursion: (op, next operand).
    auto walk = [&](Operation *root) {
      if (!root || root->getBlock() != body || !seen.insert(root).second)
        return;
      SmallVector<std::pair<Operation *, unsigned>> stack{{root, 0}};
      while (!stack.empty()) {
        auto &[op, next] = stack.back();
        if (next < op->getNumOperands()) {
          auto *def = op->getOperand(next++).getDefiningOp();
          if (def && def->getBlock() == body && seen.insert(def).second)
            stack.push_back({def, 0});
          continue;
        }
        order.push_back(op);
        stack.pop_back();
      }
    };
    for (auto operand : terminator->getOperands())
      walk(operand.getDefiningOp());
    // Then from each op of no result (a memory's write), so that the logic
    // only a write reads is ordered by the walk too, not by where it happened
    // to be built: the writes of the memory the walks found first first (in
    // the body's order among one memory's), again while that finds more,
    // then the others in the body's order.
    SmallVector<Operation *> sinks;
    for (auto &op : body->without_terminator())
      if (op.getNumResults() == 0)
        sinks.push_back(&op);
    DenseSet<Operation *> walked;
    for (bool more = true; more;) {
      more = false;
      DenseMap<Operation *, unsigned> at;
      for (auto [i, op] : llvm::enumerate(order))
        at[op] = i;
      SmallVector<std::pair<unsigned, Operation *>> found;
      for (auto *op : sinks) {
        if (walked.contains(op) || op->getNumOperands() == 0)
          continue;
        auto it = at.find(op->getOperand(0).getDefiningOp());
        if (it != at.end())
          found.push_back({it->second, op});
      }
      llvm::stable_sort(found, [](auto &x, auto &y) { return x.first < y.first; });
      for (auto &[i, op] : found) {
        walked.insert(op);
        walk(op);
        more = true;
      }
    }
    for (auto *op : sinks)
      walk(op);
    SmallVector<Operation *> rest;
    for (auto &op : body->without_terminator())
      rest.push_back(&op);
    for (auto *op : rest)
      walk(op);
    for (auto *op : order)
      if (op != terminator)
        op->moveBefore(terminator);
  }
}

void CollapsePipelinesPass::runOnOperation() {
  auto top = getOperation();
#ifndef FOLDSCOUT_ENABLE
  top.emitError("foldsim-collapse-pipelines is FoldScout's, which this foldsim "
                "is built without (cmake -DFOLDSCOUT_ENABLE=ON)");
  return signalPassFailure();
#endif
  std::string text;
  llvm::raw_string_ostream os(text);
  SmallVector<hw::HWModuleOp> modules;
  for (auto module : top.getOps<hw::HWModuleOp>())
    if (!module->hasAttr("foldsim.netlist") &&
        !module.getBodyBlock()->getOps<seq::FirRegOp>().empty())
      modules.push_back(module);
  for (auto module : modules) {
    auto *body = module.getBodyBlock();
    ImplicitLocOpBuilder b(module.getLoc(), body->getTerminator());
    // The chains, numbered as the static fold numbers them (before it).
    foldsim::ChainAnalysis before(module);
    before.run();
    foldsim::PipelineAnalysis analysis(module);
    // (Of two layers on: a threaded copy's least depth is not the check's.)
    analysis.minDepth = 1;
    if (failed(analysis.run(b)))
      return signalPassFailure();
    // A gated pipeline's last layer stays a register, gated by an element
    // of its valid chain; one whose gate is no chain's, and one with a black
    // box (not a register), is left as it is.
    SmallVector<bool> collapse(analysis.pipelines.size(), false);
    SmallVector<std::string> gates;
    for (auto [k, p] : llvm::enumerate(analysis.pipelines)) {
      std::optional<unsigned> gate;
      if (p.gated) {
        SmallVector<Value> enables;
        for (auto ri : p.registers) {
          auto &pr = analysis.registers[ri];
          for (auto [bit, layer] : llvm::enumerate(pr.layer))
            if (layer == p.layers && pr.pipeline[bit] == k && pr.enable) {
              enables.push_back(pr.enable);
              break;
            }
        }
        gate = before.gateGroup(enables);
      }
      collapse[k] = p.boxes.empty() && (!p.gated || gate);
      os << module.getModuleName() << " " << k << " " << p.layers << " "
         << (p.lastLayerStored ? "stored" : "kept") << " "
         << (!p.boxes.empty() ? "boxes"
             : p.gated        ? (gate ? "gated" : "left-gated")
                              : "collapsed")
         << "\n";
      if (gate && collapse[k])
        gates.push_back(("gate " + module.getModuleName() + " " + Twine(k) +
                         " " + Twine(*gate) + "\n")
                            .str());
    }
    for (auto &line : gates)
      os << line;
    // A bit of a gated pipeline's last layer: kept, as a register.
    auto keptLayer = [&](const foldsim::PipelineRegister &pr, int64_t bit) {
      auto &p = analysis.pipelines[pr.pipeline[bit]];
      return p.gated && pr.layer[bit] == p.layers;
    };
    SmallVector<std::tuple<seq::FirRegOp, Value, DenseSet<Operation *>>> replaced;
    for (auto &pr : analysis.registers) {
      auto reg = pr.reg;
      int64_t width = hw::getBitWidth(reg.getType());
      if (width <= 0)
        continue;
      auto intType = b.getIntegerType(unsigned(width));
      bool any = false;
      for (int64_t bit = 0; bit < width; ++bit)
        any |= pr.layer[bit] && collapse[pr.pipeline[bit]];
      if (!any)
        continue;
      auto asInt = [&](Value v) -> Value {
        return v.getType() == intType ? v
                                      : Value(hw::BitcastOp::create(b, intType, v));
      };
      // The register's readers, before its own bits (of a layer no pipeline
      // has, or of one left as it is) are read below.
      DenseSet<Operation *> readers;
      for (auto *user : reg.getResult().getUsers())
        readers.insert(user);
      Value data = asInt(pr.data), kept;
      // A gated pipeline's last layer: a register of those bits alone,
      // written on the enable and gate.
      Value gatedReg;
      SmallVector<int64_t> gatedBits;
      for (int64_t bit = 0; bit < width; ++bit)
        if (pr.layer[bit] && collapse[pr.pipeline[bit]] && keptLayer(pr, bit))
          gatedBits.push_back(bit);
      if (!gatedBits.empty()) {
        SmallVector<Value> pieces;
        for (auto bit : llvm::reverse(gatedBits))
          pieces.push_back(b.createOrFold<comb::ExtractOp>(b.getI1Type(), data,
                                                           unsigned(bit)));
        Value gatedData = pieces.size() == 1
                              ? pieces[0]
                              : Value(b.createOrFold<comb::ConcatOp>(pieces));
        BackedgeBuilder edges(b, reg.getLoc());
        auto next = edges.get(gatedData.getType());
        gatedReg = seq::FirRegOp::create(b, next, reg.getClk(), reg.getNameAttr());
        next.setValue(b.createOrFold<comb::MuxOp>(pr.enable, gatedData, gatedReg));
      }
      // Runs of bits of one pipeline and layer, high bits first.
      SmallVector<Value> runs;
      auto key = [&](int64_t bit) {
        return pr.layer[bit] && collapse[pr.pipeline[bit]]
                   ? std::pair<unsigned, unsigned>(pr.pipeline[bit] + 1, pr.layer[bit])
                   : std::pair<unsigned, unsigned>(0, 0);
      };
      for (int64_t hi = width; hi > 0;) {
        int64_t lo = hi - 1;
        while (lo > 0 && key(lo - 1) == key(hi - 1))
          --lo;
        Value from = data;
        unsigned at = unsigned(lo);
        if (!key(lo).first) {
          if (!kept)
            kept = asInt(reg.getResult());
          from = kept;
        } else if (keptLayer(pr, lo)) {
          from = gatedReg;
          at = unsigned(llvm::find(gatedBits, lo) - gatedBits.begin());
        }
        runs.push_back(b.createOrFold<comb::ExtractOp>(
            b.getIntegerType(unsigned(hi - lo)), from, at));
        hi = lo;
      }
      Value value = runs.size() == 1 ? runs[0]
                                     : Value(b.createOrFold<comb::ConcatOp>(runs));
      if (value.getType() != reg.getType())
        value = hw::BitcastOp::create(b, reg.getType(), value);
      // (The readers are moved once every register's value is built: a
      // register's data may be another's, a stage a register of its own.)
      DenseSet<Operation *> own;
      for (auto *user : reg.getResult().getUsers())
        if (!readers.contains(user))
          own.insert(user);
      replaced.push_back({reg, value, std::move(own)});
    }
    // (A value read another register, replaced before or after it: its
    // readers move on again, a link of such a chain a round.)
    bool moved = true;
    for (size_t round = 0; moved && round <= replaced.size(); ++round) {
      moved = false;
      for (auto &[reg, value, own] : replaced)
        reg.getResult().replaceUsesWithIf(value, [&](OpOperand &use) {
          bool move = !own.contains(use.getOwner());
          moved |= move;
          return move;
        });
    }
    for (auto &[reg, value, own] : replaced)
      if (reg.getResult().use_empty())
        reg.erase();
    // The chains, each its elements read from the farthest on.
    foldsim::ChainAnalysis chains(module);
    chains.run();
    if (chains.signature() != before.signature()) {
      module.emitError("foldsim-collapse-pipelines: ")
          << module.getModuleName()
          << ": collapsing its pipelines changes its chains (a register of a "
          << "chain is in a pipeline)";
      return signalPassFailure();
    }
    auto reads = chains.reads();
    for (auto [c, chain] : llvm::enumerate(chains.chains)) {
      auto last = chain.elements.back();
      os << "chain " << module.getModuleName() << " " << c << " " << chain.group
         << " " << chain.depth() << " ";
      if (reads[c].empty())
        os << "-";
      else
        os << reads[c].back();
      os << " " << last.reg.getName() << "\n";
    }
    SmallVector<char> all(chains.groups.size(), 1);
    chains.rebuild(all, reads, /*keepAll=*/false);
  }
  if (!report.empty()) {
    std::error_code ec;
    llvm::raw_fd_ostream file(report, ec);
    if (ec) {
      top.emitError("report: ") << ec.message();
      return signalPassFailure();
    }
    file << os.str();
  } else {
    llvm::errs() << os.str();
  }
}
