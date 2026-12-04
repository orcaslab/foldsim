// REQUIRES: foldscout
// RUN: foldsim-opt %S/Inputs/same-model-forms-design.mlir --pass-pipeline='builtin.module(foldsim-narrow-widths{model=M},canonicalize,foldsim-sort,cse)' -o %t.ref.mlir
// RUN: foldsim-opt %s --pass-pipeline='builtin.module(foldsim-narrow-widths{model=M},canonicalize,foldsim-sort,cse,foldsim-same-model{model=M with=%t.ref.mlir})' | FileCheck %s

// The forms a generalized model and the design's may take of one circuit
// (Vortex's socket at 5 and 6 cores): its ports the inputs and then the
// outputs, as the run-time inputs were added and taken away, against the
// design's with an output between the inputs (the same inputs in order,
// the same outputs in order); an array's element read as bits of the
// array's bitcast against the element read, which the narrowing reads as
// the element.

// CHECK-LABEL: hw.module @M(
// CHECK: hw.array_get %a[%false]
// CHECK: hw.array_get %a[%true]
// CHECK-NOT: hw.bitcast
// CHECK: hw.output
hw.module @M(in %clk : !seq.clock, in %a : !hw.array<2xi8>, in %s : i1, out y : i8, out z : i8) {
  %b = hw.bitcast %a : (!hw.array<2xi8>) -> i16
  %0 = comb.extract %b from 0 : (i16) -> i8
  %1 = comb.extract %b from 8 : (i16) -> i8
  %2 = comb.mux %s, %0, %1 : i8
  %r = seq.firreg %2 clock %clk : i8
  %3 = comb.xor %r, %0 : i8
  hw.output %r, %3 : i8, i8
}
