//===- Observers.h - observers of the target ---------------------*- C++ -*-===//
//
// Part of the foldsim project, under the Apache License v2.0 with LLVM Exceptions.
// See https://llvm.org/LICENSE.txt for license information.
// SPDX-License-Identifier: Apache-2.0 WITH LLVM-exception
//
//===----------------------------------------------------------------------===//
//
// FOLDSIM_PROFILE. An observer is a register or a wire of the target's own IR
// that the target cannot read: a counter of an event, a sampled value, a
// monitor's state. It sits in the module whose signals it watches and is
// folded with that module's class as its state is (the logic once a copy,
// the state an instance, written at the instance's state pass), so it counts
// target cycles whatever the fold. It is marked by its name alone, which every
// pass keeps: the last component of the name (components are separated by
// `/`, as flattening leaves them, or `.`, as the import joins a generate
// scope to a name declared in it) is
//
//     foldsim_obs_<kind>__<label>      kind: [a-z0-9]+   label: [A-Za-z0-9_]+
//
// (A register a pass splits from an aggregate observer is named by its
// element after the label, `[i]` or `.field`: an observer of the kind.)
//
// The kinds, and who reads them (docs/profiling.md, "Observers"):
//   acc     a register: an accumulator of an event's value, wrapping
//   val     a register: a signal's value of the cycle before
//   max min a register: an unsigned signal's high or low water mark
//   hist<k> a register: bin k of a histogram (an accumulator)
//   tick    a register: the model's target cycle (foldsim-observers makes it)
//   aux     a register: private state of an observer, not sampled
//   cnt     a register: a counter of the design's own, lifted (its value, as
//           the design resets and clears it)
//   reg     a register of the TARGET's (no observer: the target reads it),
//           sampled with the observers: `watchedOf`
//   trv trf a wire: a trace record's valid, and a field of it
//   trg     a wire: a trigger's condition
//   gin     a wire: a global trigger's state the simulator gives (C7 v2b)
//   asf     a wire: an assert fails in this target cycle (C9, with
//           --profile-assert-stop: the simulator holds itself)
//   hin     a wire: a value the host sets (C7 host windows); its operand is a
//           placeholder, which the fold replaces by a simulator input
// The passes that make observers use the helpers below, never the names.
//
//===----------------------------------------------------------------------===//

#ifndef FOLDSIM_OBSERVERS_H
#define FOLDSIM_OBSERVERS_H

#include "circt/Dialect/HW/HWOps.h"
#include "mlir/IR/Builders.h"
#include "llvm/ADT/StringRef.h"
#include <optional>
#include <string>

namespace foldsim {

inline constexpr llvm::StringLiteral kObserverPrefix = "foldsim_obs_";
/// The inner symbol's prefix that keeps an observer register from the
/// canonicalizer between foldsim-generalize-sizes and foldsim-observers,
/// which takes it off.
inline constexpr llvm::StringLiteral kObserverPin = "foldsim_obs_pin";
/// The attribute an observer wire carries, so that no pass folds it away.
inline constexpr llvm::StringLiteral kObserverWireAttr = "foldsim_obs";

/// An observer's name, taken apart: the path before its last component (empty
/// at the module's top), its kind and its label.
struct ObserverName {
  std::string path, kind, label;
  /// In a sample row: every register kind but `aux` and `tick`.
  bool sampled() const { return kind != "aux" && kind != "tick" && !wire(); }
  /// A wire kind (the live tap).
  bool wire() const {
    return kind == "trv" || kind == "trf" || kind == "trg" || kind == "hin" ||
           kind == "gin" || kind == "asf";
  }
};
std::optional<ObserverName> parseObserver(llvm::StringRef name);
/// A register or a wire named like an observer (its last component has
/// `foldsim_obs_`) whose name does not follow the rule: its name, which the passes that keep
/// observers refuse (never dropped as dead state unnoticed).
std::optional<llvm::StringRef> misnamedObserver(mlir::Operation *op);
/// The name of an observer of `kind` labelled `label`.
std::string observerName(llvm::StringRef kind, llvm::StringRef label);

/// The observer `op` is, if it is one: a `seq.firreg` or an `hw.wire` so
/// named.
std::optional<ObserverName> observerOf(mlir::Operation *op);
inline bool isObserver(mlir::Operation *op) { return bool(observerOf(op)); }
/// A watched register, if `op` is one (kind `reg`, foldsim-lift-counters): the
/// target's own register, which the target reads as before; no observer, but
/// sampled with the observers of its module.
std::optional<ObserverName> watchedOf(mlir::Operation *op);

/// An accumulator of `event` (any width; zero-extended, or its low bits),
/// `width` bits, wrapping: `r <= r + event` at every edge of `clock`. Zero at
/// the simulator's reset. Returns the register.
mlir::Value addAccumulator(mlir::OpBuilder &b, mlir::Location loc, mlir::Value clock,
                           mlir::Value event, llvm::StringRef label, unsigned width,
                           llvm::StringRef kind = "acc");
/// `signal`'s value, registered: a sample holds the value of the cycle before
/// it.
mlir::Value addValue(mlir::OpBuilder &b, mlir::Location loc, mlir::Value clock,
                     mlir::Value signal, llvm::StringRef label);
/// The largest (`max`) or smallest value `signal`, unsigned, has had since
/// the simulator's reset (the smallest is kept inverted, so that it too
/// starts at zero: the sampled bits are `~min`).
mlir::Value addExtreme(mlir::OpBuilder &b, mlir::Location loc, mlir::Value clock,
                       mlir::Value signal, llvm::StringRef label, bool max);
/// A histogram of `signal`, unsigned: bin k counts the cycles `valid` is set
/// and `signal` is at most `upperBounds[k]` and above the bound before; a
/// last bin counts those above every bound. Kinds `hist0`, `hist1`, ...
void addHistogram(mlir::OpBuilder &b, mlir::Location loc, mlir::Value clock,
                  mlir::Value signal, mlir::Value valid,
                  llvm::ArrayRef<uint64_t> upperBounds, llvm::StringRef label,
                  unsigned width);
/// Private state of an observer: a register of `type` whose next value is set
/// through the returned backedge-free pair: the register, and the op to give
/// its next value with `setAuxNext`. Zero at the simulator's reset.
mlir::Value addAux(mlir::OpBuilder &b, mlir::Location loc, mlir::Value clock,
                   mlir::Type type, llvm::StringRef label);
void setAuxNext(mlir::Value aux, mlir::Value next);
/// An observer wire of `kind` (`trv`, `trf`, `trg`) carrying `v`.
mlir::Value addObserverWire(mlir::OpBuilder &b, mlir::Location loc, mlir::Value v,
                            llvm::StringRef kind, llvm::StringRef label);

/// A value of `type` the host sets while the target runs (kind `hin`): a wire
/// of a zero placeholder, which the fold replaces by the simulator's input
/// (unfolded, it stays zero unless a bench forces it).
mlir::Value addHostInput(mlir::OpBuilder &b, mlir::Location loc, mlir::Type type,
                         llvm::StringRef label);

/// What of `module` reads an observer and is none (nor logic only observers
/// read): the target must read no observer. Returns the first such op and
/// the observer it reads, or null.
std::pair<mlir::Operation *, mlir::Operation *> observerReader(circt::hw::HWModuleOp module);

} // namespace foldsim

#endif // FOLDSIM_OBSERVERS_H
