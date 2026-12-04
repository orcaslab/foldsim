//===- TrackBits.h - what the compiler does to a register ---------*- C++ -*-===//
//
// Part of the foldsim project, under the Apache License v2.0 with LLVM Exceptions.
// See https://llvm.org/LICENSE.txt for license information.
// SPDX-License-Identifier: Apache-2.0 WITH LLVM-exception
//
//===----------------------------------------------------------------------===//
//
// State snapshot (C10): helpers to follow the registers of a design through
// the passes that remove them (foldsim-track-register-bits, and the import's
// foldsim-moore-to-hw{parts-report}).
//
//===----------------------------------------------------------------------===//

#ifndef FOLDSIM_TRACKBITS_H
#define FOLDSIM_TRACKBITS_H

#include "circt/Dialect/Seq/SeqOps.h"
#include "mlir/IR/Operation.h"
#include "llvm/ADT/APInt.h"
#include "llvm/ADT/STLFunctionalExtras.h"
#include <optional>

namespace foldsim {

/// The bits of `value` (bit 0 first) if it is a constant: an integer
/// constant, or a bitcast of one.
std::optional<llvm::APInt> constantBits(mlir::Value value);

/// The canonicalizer on `op` with `canonicalize`'s own patterns and defaults
/// (mlir/Transforms/Passes.td), telling for each seq.firreg it replaces what
/// with (`removed(reg, value)`), or that it erases it unread (`value` null),
/// before the register is gone.
mlir::LogicalResult canonicalizeTracked(
    mlir::Operation *op,
    llvm::function_ref<void(circt::seq::FirRegOp, mlir::Value)> removed);

} // namespace foldsim

#endif // FOLDSIM_TRACKBITS_H
