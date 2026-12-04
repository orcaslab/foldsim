//===- RuntimeStarts.h - First values that follow a run-time key ----------===//
//
// FoldScout, a first step of foldsim-fold-static: an early output whose first
// value follows a run-time key is written XOR that value and read XORed back
// by the key, so it stays early. See RuntimeStarts.cpp.
//
//===----------------------------------------------------------------------===//

#ifndef FOLDSIM_RUNTIMESTARTS_H
#define FOLDSIM_RUNTIMESTARTS_H

#include "mlir/IR/BuiltinOps.h"
#include "llvm/ADT/ArrayRef.h"
#include <string>

namespace foldsim {

/// Rewrites every such output of the models of `top` and its readers; the
/// number of outputs rewritten. `specs`: the fold's `runtime-inputs` entries
/// (<model>:<input>...), beside each model's own (`foldsim.runtime_inputs`).
unsigned keyedStartOutputs(mlir::ModuleOp top, llvm::ArrayRef<std::string> specs);

} // namespace foldsim

#endif // FOLDSIM_RUNTIMESTARTS_H
