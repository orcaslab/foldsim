// REQUIRES: foldscout
// RUN: foldsim-opt %s --pass-pipeline='builtin.module(foldsim-narrow-widths{model=M},canonicalize)' | FileCheck %s

// Values that are not a number of bits are made as they were, read whole:
// a one-element array read at an index of no bits (a bus of one port, as
// Vortex's caches have), and a mux that selects a struct (a memory-order
// field). The numbers around them are narrowed to the bits demanded.

// CHECK-LABEL: hw.module @M
// CHECK-DAG: %[[I:.+]] = hw.constant 0 : i0
// CHECK-DAG: hw.array_get %a[%[[I]]] : !hw.array<1xi8>, i0
// CHECK-DAG: seq.firreg %{{.+}} clock %clk : i4
// CHECK-DAG: comb.mux %s, %{{.+}}, %{{.+}} : !hw.struct<io: i1, sys: i1>
// CHECK: hw.output
hw.module @M(in %clk : !seq.clock, in %a : !hw.array<1xi8>, in %s : i1,
             in %t : !hw.struct<io: i1, sys: i1>, out y : i4, out z : i1) {
  %c0_i0 = hw.constant 0 : i0
  %0 = hw.array_get %a[%c0_i0] : !hw.array<1xi8>, i0
  %r = seq.firreg %0 clock %clk : i8
  %1 = comb.extract %r from 0 : (i8) -> i4
  %k = hw.aggregate_constant [true, false] : !hw.struct<io: i1, sys: i1>
  %m = comb.mux %s, %k, %t : !hw.struct<io: i1, sys: i1>
  %f = hw.struct_extract %m["sys"] : !hw.struct<io: i1, sys: i1>
  hw.output %1, %f : i4, i1
}
