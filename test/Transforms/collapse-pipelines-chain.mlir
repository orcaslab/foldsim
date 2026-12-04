// REQUIRES: foldscout
// RUN: foldsim-opt %s --pass-pipeline='builtin.module(foldsim-collapse-pipelines,canonicalize,cse)' 2>&1 | FileCheck %s

// A shift chain whose registers read each other directly: each register is
// replaced after the one it reads, which must be read through its
// replacement, not the erased register (Vortex's FPU tag chains).

// CHECK: Unit 0 3 kept collapsed
// CHECK-LABEL: hw.module @Unit
// CHECK-NEXT: %[[P:.+]] = comb.mul %a, %b : i8
// CHECK-NEXT: hw.output %[[P]] : i8
hw.module @Unit(in %clk : !seq.clock, in %a : i8, in %b : i8, out y : i8) {
  %p = comb.mul %a, %b : i8
  %r1 = seq.firreg %p clock %clk : i8
  %r2 = seq.firreg %r1 clock %clk : i8
  %r3 = seq.firreg %r2 clock %clk : i8
  hw.output %r3 : i8
}
