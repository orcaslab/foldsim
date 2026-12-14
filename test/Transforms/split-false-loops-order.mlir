// The pass's output does not depend on where the ops sit in memory: it pushes
// a round's extracts in the block's order. On this module (many extracts on
// one cycle, pushes that change what the next one sees) visiting them in the
// order of a set of op addresses gave 5 different outputs in 6 runs.
// RUN: foldsim-opt %S/Inputs/split-false-loops-order.mlir --pass-pipeline='builtin.module(hw.module(foldsim-split-false-loops))' -o %t.1
// RUN: foldsim-opt %S/Inputs/split-false-loops-order.mlir --pass-pipeline='builtin.module(hw.module(foldsim-split-false-loops))' -o %t.2
// RUN: foldsim-opt %S/Inputs/split-false-loops-order.mlir --pass-pipeline='builtin.module(hw.module(foldsim-split-false-loops))' -o %t.3
// RUN: foldsim-opt %S/Inputs/split-false-loops-order.mlir --pass-pipeline='builtin.module(hw.module(foldsim-split-false-loops))' -o %t.4
// RUN: cmp %t.1 %t.2
// RUN: cmp %t.1 %t.3
// RUN: cmp %t.1 %t.4
