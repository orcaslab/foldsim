//===- Chains.h - reset shift chains of a model -----------------*- C++ -*-===//
//
// Part of the foldsim project, under the Apache License v2.0 with LLVM Exceptions.
// See https://llvm.org/LICENSE.txt for license information.
// SPDX-License-Identifier: Apache-2.0 WITH LLVM-exception
//
//===----------------------------------------------------------------------===//
//
// FoldScout: the reset shift chains of a flat model, the valid bits and tags
// a pipeline carries beside its data. A chain is a run of register bits e_1
// .. e_D written on the same update: each takes the one before (e_1 the
// chain's input), keeps itself or takes a constant (its reset), on the same
// controls. Its first l elements then behave as a chain of l elements does,
// in every cycle, the reset's included: a chain built D deep and read at
// element l, l - 1, ... is the chain l deep read at its end, l, l - 1, ....
// That is how a chain's depth becomes a run-time input (`runtime-chains`, and
// the valid chain of a gated pipeline with `runtime-latencies`), and how
// `foldsim-collapse-pipelines` takes it out (a chain becomes its last
// elements read, fed by its input).
//
//===----------------------------------------------------------------------===//

#ifndef FOLDSIM_LIB_TRANSFORMS_CHAINS_H
#define FOLDSIM_LIB_TRANSFORMS_CHAINS_H

#include "circt/Dialect/HW/HWOps.h"
#include "circt/Dialect/Seq/SeqOps.h"
#include "circt/Support/BackedgeBuilder.h"
#include "mlir/IR/ImplicitLocOpBuilder.h"
#include <memory>
#include <optional>
#include <string>
#include <vector>

namespace foldsim {

/// A bit of a register.
struct ChainBit {
  circt::seq::FirRegOp reg;
  unsigned bit = 0;
};

/// The chain of one bit: its elements, e_1 (which takes the input) first.
struct BitChain {
  llvm::SmallVector<ChainBit> elements;
  /// The input e_1 takes: bit `inputBit` of `input`.
  mlir::Value input;
  unsigned inputBit = 0;
  /// Its update (an index of the analysis' shapes) and group.
  unsigned shape = 0, group = 0;
  unsigned depth() const { return elements.size(); }
};

/// The chains of one depth and the same update but for its constants (a
/// valid bit and the tags beside it): what moves together.
struct ChainGroup {
  unsigned depth = 0;
  llvm::SmallVector<unsigned> chains;
};

/// Finds the reset shift chains of the flat module `model`.
class ChainAnalysis {
public:
  explicit ChainAnalysis(circt::hw::HWModuleOp model);
  ~ChainAnalysis();
  void run();

  /// In the order of their last element (its register's in the body, then
  /// its bit); the groups in the order of their first chain.
  std::vector<BitChain> chains;
  std::vector<ChainGroup> groups;

  /// The chain and element (from 0) bit `bit` of `value` is, if a register's
  /// bit in a chain.
  std::optional<std::pair<unsigned, unsigned>> elementOf(mlir::Value value,
                                                         unsigned bit) const;
  /// A line per chain (its group, depth and elements' registers and bits),
  /// to tell whether two analyses found the same chains.
  std::string signature() const;
  /// Of each chain, the distances from its end (0: e_D) of the elements read
  /// other than by the chains' own updates, increasing: a bit of a register
  /// any bit of which the model's state, outputs or instances may depend on
  /// (the chains' inputs and controls included).
  std::vector<llvm::SmallVector<unsigned>> reads();
  /// The group of the gates of a gated pipeline's last layer: each enable an
  /// `and` one factor of which (only) is an element of a chain, the same
  /// group for all. None otherwise.
  std::optional<unsigned> gateGroup(llvm::ArrayRef<mlir::Value> enables) const;

  /// Rebuilds the registers of the chains of the groups `selected` (by
  /// group): each a new register of the elements kept, updated as before
  /// from the one before (the first kept from the chain's input), and every
  /// other read of a chain's register reads, for an element `reads` has at
  /// distance j from its end, `tap`(group, j, the words of its elements: of
  /// the group's chains read at j, element k of each) with `keepAll`, else
  /// the element itself, those from the farthest read on kept (a chain read
  /// nowhere none). The register's other bits stay a register of their own.
  using TapFn = llvm::function_ref<mlir::Value(
      mlir::ImplicitLocOpBuilder &b, unsigned group, unsigned distance,
      llvm::ArrayRef<mlir::Value> elements)>;
  void rebuild(llvm::ArrayRef<char> selected,
               llvm::ArrayRef<llvm::SmallVector<unsigned>> reads, bool keepAll,
               TapFn tap = {});

private:
  struct Impl;
  std::unique_ptr<Impl> impl;
};

/// `foldsim-fold-static` with run-time chain depths: the groups of a model
/// whose depth is a run-time input, and the copy's input each one's tap is
/// (the element read as the last: the depth less one), filled when the copy
/// is built.
struct ChainTap {
  unsigned group = 0, depth = 0;
  /// The pipeline whose latency it follows (its valid chain), or -1: its own
  /// input, runtime-chains spec `spec`.
  int fold = -1;
  unsigned spec = 0;
  /// The tap is the input plus `offset`.
  int offset = 0;
  circt::Backedge last;
};
struct ChainTaps {
  std::unique_ptr<mlir::OpBuilder> builder;
  std::unique_ptr<circt::BackedgeBuilder> edges;
  llvm::SmallVector<ChainTap> taps;
};

/// A group to move: its tap is the input plus `offset`, the input at least
/// `least` (`what` names it in an error: "<model> chain <c>" or the like).
struct ChainMove {
  unsigned group = 0;
  int fold = -1;
  unsigned spec = 0;
  int offset = 0;
  unsigned least = 0;
  std::string what, input;
};

/// Rebuilds the groups `moves` of `model` at their depth with a run-time tap
/// (ChainAnalysis::rebuild): fails, with an error, where an element read is
/// one the least depth does not have.
mlir::LogicalResult moveChains(circt::hw::HWModuleOp model,
                               ChainAnalysis &chains,
                               llvm::ArrayRef<ChainMove> moves,
                               std::unique_ptr<ChainTaps> &out);

} // namespace foldsim

#endif // FOLDSIM_LIB_TRANSFORMS_CHAINS_H
