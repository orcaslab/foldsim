//===- SplitWords.h - A carried word as the fields it is put together of ---===//
//
// FoldScout's run-time widths: a word a model only carries (muxes, registers,
// memories) rebuilt a field at a time. See SplitWords.cpp.
//
//===----------------------------------------------------------------------===//

#ifndef FOLDSIM_SPLITWORDS_H
#define FOLDSIM_SPLITWORDS_H

#include "circt/Dialect/HW/HWOps.h"
#include <string>
#include <vector>

namespace foldsim {

/// A network of carried words that can be split: its key (the first name of
/// its registers and memories), all their names, and its number of fields.
struct WordNetwork {
  std::string key, members;
  unsigned fields;
  /// The number of fields once each run of neighbouring fields of one
  /// width is one field (a piece an instance, as many as a parameter).
  unsigned runs;
  /// Its fields' widths, low first.
  std::vector<unsigned> sizes;
};

/// Splits the carried words of `model` into their fields (bit for bit the
/// same module); `report`: prints what it split.
void splitWords(circt::hw::HWModuleOp model, bool report = false);

/// The same for the models of one logic at several values of a parameter:
/// only the networks that every model has with the same registers and
/// memories and the same number of fields are split, so that a field is the
/// same register at every value. Returns what was split (`<key>=<fields>` a
/// network), for splitWordsAs; `fields`: the registers and memories made.
std::vector<std::string> splitWordsAlike(llvm::ArrayRef<circt::hw::HWModuleOp> models,
                                         std::vector<std::string> &fields);

/// Once the models' aggregates are words (foldsim-pack-arrays: a record's
/// field nothing reads is then read by nothing): takes out the fields of
/// `fields` that nothing reads at any value, with the logic that only feeds
/// them. Returns them (`-<name>` each), for sweepFieldsAs.
std::vector<std::string> sweepFieldsAlike(llvm::ArrayRef<circt::hw::HWModuleOp> models,
                                          llvm::ArrayRef<std::string> fields);

/// Splits `model` as splitWordsAlike split the models it returned `spec`
/// of, and takes out the fields sweepFieldsAlike did (where nothing reads
/// them here).
void splitWordsAs(circt::hw::HWModuleOp model, llvm::ArrayRef<std::string> spec);
void sweepFieldsAs(circt::hw::HWModuleOp model, llvm::ArrayRef<std::string> spec);

/// Once a split model's aggregates are words: each extract of a
/// concatenation reads the operands it covers (a field read at its own
/// place, where it was read through a word put back together of the fields:
/// a record re-headed, read as a struct). The same at every value.
void foldFieldReads(circt::hw::HWModuleOp model);

} // namespace foldsim

#endif // FOLDSIM_SPLITWORDS_H
